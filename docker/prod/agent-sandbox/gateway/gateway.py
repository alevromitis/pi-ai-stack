"""MCP gateway to Debian sandboxes, one per LibreChat conversation.

LibreChat sends X-Conversation-ID with every tool call (librechat.yaml:
'{{LIBRECHAT_BODY_CONVERSATIONID}}', resolved per call). The first call in
a conversation starts a fresh container from SANDBOX_IMAGE; later calls
exec into it. A new chat is a new id, so it always starts clean. A sandbox
is stopped when idle (SANDBOX_IDLE_MINUTES), running too long
(SANDBOX_MAX_HOURS), to make room for a newer one (SANDBOX_MAX_ACTIVE,
least recently used first), and when the gateway stops. Stopped, it keeps
its files and installs (the container's writable layer), and the chat's
next call - minutes or days later - starts it again, with the model told
that nothing is running in it any more. Docker is the only record: a
sandbox is found by its conversation label, so this survives gateway and
host restarts. Kept sandboxes are removed after SANDBOX_KEEP_DAYS unused,
and the least recently used first past SANDBOX_KEEP_MAX of them or
SANDBOX_KEEP_DISK of disk. A sandbox is removed outright over its disk
allowance (SANDBOX_DISK_LIMIT) and on `reset`; that chat's next call gets
a fresh one and is told why. SANDBOX_KEEP_DAYS=0 keeps nothing: every
stop is a removal, as before.

This is the stack's only Docker API client (through the socket proxy), so
it is the privileged piece: it runs nothing itself, commands go into the
sandbox's exec argv untouched, and every sandbox gets the fixed HostConfig
built below from the environment.
"""

import asyncio
import contextlib
import functools
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pathlib import Path
from urllib.parse import quote

import aiodocker
import aiohttp
import uvicorn
from aiodocker.containers import DockerContainer
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from export_reader import BUNDLE_LIMIT, LIMIT as EXPORT_LIMIT, MAX_FILES, archive_entries
from export_reader import parts as export_parts
from starlette.routing import Mount, Route

log = logging.getLogger("sandbox-gateway")


# --- Config ------------------------------------------------------------------


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name) or default
    if not value:
        raise SystemExit(f"{name} is not set")
    return value


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name) or default)


_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?$", re.IGNORECASE)


def env_size(name: str, default: str) -> int:
    """Bytes from Docker-style sizes: 512m, 1g, 4G, 50MiB (binary units)."""
    value = os.environ.get(name) or default
    match = _SIZE.match(value.strip())
    if not match:
        raise SystemExit(f"{name}: can't read size {value!r}")
    power = " kmgt".index(match[2].lower() or " ")
    return int(float(match[1]) * 1024**power)


IMAGE = env("SANDBOX_IMAGE", "agent-sandbox:local")
NETWORK = env("SANDBOX_NETWORK", "agent-sandbox-egress")
# Conversations with these prefixes (the Instagram bot's igout_ runs, set by
# instagram-personal's routing patch) get sandboxes on SANDBOX_TOR_NETWORK
# instead: an internal network whose only way out is the HTTP proxy
# SANDBOX_TOR_PROXY, which sends everything over Tor. Unset network or proxy
# = such conversations get no sandbox at all, never the egress network.
TOR_PREFIXES = tuple(p for p in os.environ.get("SANDBOX_TOR_PREFIXES", "igout_").split(",") if p)
TOR_NETWORK = os.environ.get("SANDBOX_TOR_NETWORK", "")
TOR_PROXY = os.environ.get("SANDBOX_TOR_PROXY", "")
# RAM, and RAM + swap: the difference is what the kernel may page out.
MEMORY = env_size("SANDBOX_MEMORY", "256m")
MEMORY_SWAP = max(env_size("SANDBOX_MEMORY_SWAP", "1g"), MEMORY)
CPUS = float(env("SANDBOX_CPUS", "1"))
CPU_SHARES = env_int("SANDBOX_CPU_SHARES", 256)
PIDS = env_int("SANDBOX_PIDS", 512)
SHM = env_size("SANDBOX_SHM", "64m")
DISK_LIMIT = env_size("SANDBOX_DISK_LIMIT", "4g")
DISK_DEVICE = os.environ.get("SANDBOX_DISK_DEVICE", "").strip()
DISK_WRITE_BPS = env_size("SANDBOX_DISK_WRITE_BPS", "50m")
RUNTIME = os.environ.get("SANDBOX_RUNTIME", "").strip()
MAX_ACTIVE = env_int("SANDBOX_MAX_ACTIVE", 1)
IDLE_SECONDS = env_int("SANDBOX_IDLE_MINUTES", 30) * 60
MAX_AGE_SECONDS = env_int("SANDBOX_MAX_HOURS", 4) * 3600
# Stopped sandboxes kept for their chat to resume. 0 days keeps none.
KEEP_DAYS = env_int("SANDBOX_KEEP_DAYS", 14)
KEEP_MAX = env_int("SANDBOX_KEEP_MAX", 50)
KEEP_DISK = env_size("SANDBOX_KEEP_DISK", "10g")
DEFAULT_TIMEOUT = env_int("SANDBOX_DEFAULT_TIMEOUT", 300)
MAX_TIMEOUT = env_int("SANDBOX_MAX_TIMEOUT", 300)
OUTPUT_LIMIT = env_int("SANDBOX_OUTPUT_LIMIT", 8000)
# write_file goes through exec argv; Linux caps one argument at 128 KiB.
WRITE_LIMIT = 100_000
REAP_INTERVAL = 30
# Kept sandboxes are swept after a stop, and this often for the day limit.
SWEEP_INTERVAL = 3600

LABEL = "agent-sandbox.managed"
WORKDIR = "/work"


def human(size: float) -> str:
    for unit in ("B", "KiB", "MiB"):
        if size < 1024:
            return f"{round(size, 1):g} {unit}"
        size /= 1024
    return f"{round(size, 1):g} GiB"


def ago(seconds: float) -> str:
    for unit, length in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= length:
            n = int(seconds // length)
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


def stopped_at(info: dict[str, Any]) -> float:
    """When a container last stopped (epoch seconds), from its inspect data;
    year 1 if it never ran, now if Docker's time can't be read."""
    try:
        return datetime.fromisoformat(info["State"]["FinishedAt"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return time.time()


# Asked for its RAM or CPUs, the model reported the host's from `free` and
# `lscpu`; the limits come with the first result instead (the image's free
# and nproc now report them too).
NEW_NOTE = (
    f"[New sandbox: Debian 13, root, cwd /work. Limits: {CPUS:g} CPU, {human(MEMORY)} RAM"
    f" + {human(MEMORY_SWAP - MEMORY)} swap, {human(DISK_LIMIT)} disk (df, lscpu and top show the host's).]"
)


def tor_only(conversation: str) -> bool:
    return bool(TOR_PREFIXES) and conversation.startswith(TOR_PREFIXES)


def sandbox_network(conversation: str) -> str:
    if not tor_only(conversation):
        return NETWORK
    if not (TOR_NETWORK and TOR_PROXY):
        raise ToolError("No sandbox is available for this chat. (Admin: SANDBOX_TOR_NETWORK and SANDBOX_TOR_PROXY are not set.)")
    return TOR_NETWORK


def sandbox_config(conversation: str, user: str) -> dict[str, Any]:
    """The one container spec every sandbox gets. Root inside, Docker's
    default capabilities and seccomp profile minus a few, no mounts, no
    socket, no credentials; limits from the environment. Tor-only
    conversations get the Tor network and its proxy in the environment."""
    network = sandbox_network(conversation)
    host: dict[str, Any] = {
        "Init": True,
        "NetworkMode": network,
        "Memory": MEMORY,
        # RAM + swap (memory.swap.max = MemorySwap - Memory).
        "MemorySwap": MEMORY_SWAP,
        "NanoCpus": int(CPUS * 1e9),
        "CpuShares": CPU_SHARES,
        "PidsLimit": PIDS,
        "ShmSize": SHM,
        "Ulimits": [{"Name": "nofile", "Soft": 8192, "Hard": 8192}],
        # Raw sockets (packet spoofing), device nodes, audit log.
        # ping still works: Docker opens ICMP datagram sockets to all groups.
        "CapDrop": ["NET_RAW", "MKNOD", "AUDIT_WRITE"],
        "SecurityOpt": ["no-new-privileges:true"],
        "RestartPolicy": {"Name": "no"},
        # Exec output comes back to the gateway; PID 1 is `sleep`.
        "LogConfig": {"Type": "none"},
    }
    if DISK_DEVICE:
        host["BlkioDeviceWriteBps"] = [{"Path": DISK_DEVICE, "Rate": DISK_WRITE_BPS}]
    if RUNTIME:
        host["Runtime"] = RUNTIME
    proxy_env = []
    if network != NETWORK:
        proxy_env = [f"{name}={TOR_PROXY}" for name in
                     ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")]
        proxy_env += ["NO_PROXY=localhost,127.0.0.1", "no_proxy=localhost,127.0.0.1"]
    return {
        "Image": IMAGE,
        "Cmd": ["sleep", "infinity"],
        "Hostname": "sandbox",
        "WorkingDir": WORKDIR,
        "Env": proxy_env,
        "Labels": {
            LABEL: "1",
            "agent-sandbox.conversation": conversation,
            "agent-sandbox.user": user,
        },
        "HostConfig": host,
    }


# --- Sandboxes ---------------------------------------------------------------


@dataclass
class Sandbox:
    conversation: str
    container: DockerContainer
    name: str
    # Since this run of the container: created, or resumed.
    started: float = field(default_factory=time.monotonic)
    used: float = field(default_factory=time.monotonic)
    # The last `run` command, if it failed, and its exit code.
    failed: tuple[str, int | None] | None = None


RESUMED_NOTE = (
    "[Resumed this chat's sandbox, stopped {ago}{why}: its files and installs are as they were, but"
    " nothing it ran is running now. Start servers and background jobs again.]"
)


class Sandboxes:
    def __init__(self) -> None:
        self.docker: aiodocker.Docker | None = None
        # Running sandboxes. Stopped ones live only in Docker.
        self.active: dict[str, Sandbox] = {}
        # Why a conversation's sandbox was stopped or removed, for its next call.
        self.why: dict[str, str] = {}
        self.ready = False
        # Kept sandboxes to sweep at the next reap (after a stop), and when last swept.
        self.unswept = True
        self.swept = time.monotonic()
        self.lock = asyncio.Lock()

    async def start(self) -> None:
        self.docker = aiodocker.Docker()  # DOCKER_HOST
        try:
            async with self.lock:
                await self._settle()
        except aiodocker.DockerError as exc:
            # Not fatal: retried before the first sandbox is created.
            log.warning("startup check failed, Docker API unreachable? %s", exc)

    async def stop(self) -> None:
        if self.docker is None:
            return
        with contextlib.suppress(aiodocker.DockerError):
            async with self.lock:
                await asyncio.gather(*(self._drop(c, "the gateway stopped") for c in list(self.active)))
        await self.docker.close()

    async def _list(self, conversation: str = "", status: tuple[str, ...] = ()) -> list[DockerContainer]:
        """Every sandbox, or this conversation's; any state, or these."""
        assert self.docker is not None
        labels = [f"{LABEL}=1"] + ([f"agent-sandbox.conversation={conversation}"] if conversation else [])
        filters = {"label": labels, **({"status": list(status)} if status else {})}
        return await self.docker.containers.list(all="1", filters=json.dumps(filters))

    async def _settle(self) -> None:
        """Stop the sandboxes a previous gateway run left running (it didn't
        get to), or remove them all if nothing is kept."""
        stopped = 0
        for container in await self._list():
            with contextlib.suppress(aiodocker.DockerError):
                if not KEEP_DAYS:
                    await container.delete(force=True)
                    stopped += 1
                elif container["State"] == "running":
                    await container.stop(t=5)
                    stopped += 1
        if stopped:
            log.info("%s %d sandbox(es) left over", "stopped" if KEEP_DAYS else "removed", stopped)
        self.active.clear()
        self.ready = True

    async def get(self, conversation: str, user: str) -> tuple[Sandbox, str]:
        """This conversation's sandbox, resumed or created if need be, and a
        note for the model when it wasn't running."""
        async with self.lock:
            if not self.ready:
                await self._settle()
            box = self.active.get(conversation)
            if box is not None:
                problem = await self._problem(box)
                if problem is None:
                    box.used = time.monotonic()
                    return box, ""
                # Stopped by itself (OOM, Docker restarted): resumed below.
                del self.active[conversation]
                self._remember(conversation, problem)
            box, note = await self._resume(conversation)
            if box is not None:
                return box, note
            box = await self._create(conversation, user)
        reason = self.why.pop(conversation, None)
        if reason:
            return box, f"[Your previous sandbox was removed ({reason}). This is a fresh one: earlier files and installs are gone.]"
        return box, NEW_NOTE

    async def reset(self, conversation: str) -> bool:
        async with self.lock:
            existed = conversation in self.active
            await self._drop(conversation, "reset", remove=True)
            for container in await self._list(conversation):
                existed = True
                with contextlib.suppress(aiodocker.DockerError):
                    await container.delete(force=True)
            self.why.pop(conversation, None)
            return existed

    async def _problem(self, box: Sandbox) -> str | None:
        """None if the container is still running, else what happened to it."""
        try:
            info = await box.container.show()
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                return "it was deleted outside the gateway"
            raise
        state = info["State"]
        if state.get("Running"):
            return None
        if state.get("OOMKilled"):
            return f"it hit the {human(MEMORY_SWAP)} memory limit"
        return f"its container exited with code {state.get('ExitCode')}"

    async def _make_room(self) -> None:
        while len(self.active) >= MAX_ACTIVE:
            oldest = min(self.active.values(), key=lambda b: b.used)
            await self._drop(oldest.conversation, "another chat needed its slot")

    async def _resume(self, conversation: str) -> tuple[Sandbox | None, str]:
        """This conversation's kept sandbox, started again, and the note for
        the model; None if it has none or it won't start."""
        if not KEEP_DAYS:
            return None, ""
        found = sorted(await self._list(conversation), key=lambda c: c["Created"])
        if not found:
            return None, ""
        *older, container = found
        for extra in older:
            with contextlib.suppress(aiodocker.DockerError):
                await extra.delete(force=True)
        try:
            info = await container.show()
            if (info.get("HostConfig") or {}).get("NetworkMode") != sandbox_network(conversation):
                # Made before its network policy changed (e.g. a Tor-only
                # chat's sandbox on the egress network): never start it.
                await container.delete(force=True)
                log.warning("removed %s: not on its conversation's network", container.id[:12])
                return None, ""
            await self._make_room()
            if not info["State"]["Running"]:
                await container.start()
        except aiodocker.DockerError as exc:
            # Its image or network gone, say: the files can't be had.
            with contextlib.suppress(aiodocker.DockerError):
                await container.delete(force=True)
            log.warning("couldn't resume %s: %s", container.id[:12], exc)
            self._remember(conversation, f"it couldn't be started again: {str(exc.message)[:200]}")
            return None, ""
        box = Sandbox(conversation, container, info["Name"].lstrip("/"))
        self.active[conversation] = box
        log.info("resumed %s (%d active)", box.name, len(self.active))
        why = self.why.pop(conversation, None)
        if info["State"]["Running"]:
            # Left running outside this gateway's knowledge; nothing was lost.
            return box, ""
        return box, RESUMED_NOTE.format(ago=ago(max(0, time.time() - stopped_at(info))), why=f" ({why})" if why else "")

    async def _create(self, conversation: str, user: str) -> Sandbox:
        assert self.docker is not None
        await self._make_room()
        name = f"agent-sandbox-{conversation[:8]}-{secrets.token_hex(2)}"
        # create + start, not containers.run(): that pulls on a missing image,
        # which the proxy refuses (403) and which isn't wanted anyway.
        try:
            container = await self.docker.containers.create(sandbox_config(conversation, user), name=name)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise ToolError(f"The sandbox image {IMAGE} is missing. (Admin: `make up` in agent-sandbox builds it.)") from exc
            raise
        try:
            await container.start()
        except aiodocker.DockerError:
            with contextlib.suppress(aiodocker.DockerError):
                await container.delete(force=True)
            raise
        box = Sandbox(conversation, container, name)
        self.active[conversation] = box
        log.info("created %s (%d active)", name, len(self.active))
        return box

    def _remember(self, conversation: str, reason: str) -> None:
        self.why[conversation] = reason
        while len(self.why) > 256:
            self.why.pop(next(iter(self.why)))

    async def _drop(self, conversation: str, reason: str, remove: bool = False) -> None:
        """Stop this conversation's sandbox, kept for it to resume; or
        remove it (remove=True, and always when nothing is kept)."""
        box = self.active.pop(conversation, None)
        if box is None:
            return
        remove = remove or not KEEP_DAYS
        self._remember(conversation, reason)
        with contextlib.suppress(aiodocker.DockerError):
            if remove:
                await box.container.delete(force=True)
            else:
                # PID 1 (docker-init) ends at SIGTERM, and the rest with it.
                await box.container.stop(t=5)
                self.unswept = True
        log.info("%s %s: %s", "removed" if remove else "stopped", box.name, reason)

    async def reap(self) -> None:
        while True:
            await asyncio.sleep(REAP_INTERVAL)
            try:
                await self._reap_once()
            except Exception:
                log.exception("reaper")

    async def _reap_once(self) -> None:
        now = time.monotonic()
        verdicts: list[tuple[Sandbox, str, bool]] = []
        # Disk usage is measured outside the lock: `size` walks the
        # container's whole writable layer and would hold up tool calls.
        for box in list(self.active.values()):
            if now - box.used > IDLE_SECONDS:
                verdicts.append((box, f"idle for over {IDLE_SECONDS // 60} minutes", False))
            elif now - box.started > MAX_AGE_SECONDS:
                verdicts.append((box, f"running for over {MAX_AGE_SECONDS // 3600} hours", False))
            else:
                try:
                    info = await box.container.show(size="1")
                except aiodocker.DockerError:
                    continue
                written = info.get("SizeRw") or 0
                if written > DISK_LIMIT:
                    verdicts.append((box, f"it wrote {human(written)}, over the {human(DISK_LIMIT)} disk limit", True))
        if verdicts:
            async with self.lock:
                for box, reason, remove in verdicts:
                    # Still the same sandbox (not reset and recreated meanwhile)?
                    if self.active.get(box.conversation) is box:
                        await self._drop(box.conversation, reason, remove)
        if KEEP_DAYS and self.ready and (self.unswept or now - self.swept > SWEEP_INTERVAL):
            await self._sweep()

    async def _sweep(self) -> None:
        """Remove kept sandboxes unused for over KEEP_DAYS, then those past
        the KEEP_MAX most recently used, or past KEEP_DISK in all."""
        self.unswept, self.swept = False, time.monotonic()
        # Sizes and stop times are read outside the lock, like the reaper's.
        kept = []
        for container in await self._list(status=("created", "exited", "dead")):
            try:
                info = await container.show(size="1")
            except aiodocker.DockerError:
                continue
            kept.append((stopped_at(info), info.get("SizeRw") or 0, container, info))
        # Most recently stopped first: those are kept while they fit.
        kept.sort(key=lambda k: k[0], reverse=True)
        now, count, total, doomed = time.time(), 0, 0, []
        for stopped, size, container, info in kept:
            if now - stopped > KEEP_DAYS * 86400:
                reason = f"unused for over {KEEP_DAYS} days"
            elif count >= KEEP_MAX:
                reason = f"only the {KEEP_MAX} most recently used sandboxes are kept"
            elif total + size > KEEP_DISK:
                reason = f"kept sandboxes may take {human(KEEP_DISK)} of disk in all"
            else:
                count += 1
                total += size
                continue
            doomed.append((container, info, reason))
        if not doomed:
            return
        async with self.lock:
            # One resumed meanwhile is running: not removed (and without
            # force, Docker refuses to remove a running container anyway).
            running = {box.container.id for box in self.active.values()}
            for container, info, reason in doomed:
                if container.id in running:
                    continue
                try:
                    await container.delete()
                except aiodocker.DockerError:
                    continue
                conversation = (info["Config"].get("Labels") or {}).get("agent-sandbox.conversation", "")
                if conversation:
                    self._remember(conversation, f"it was kept stopped, then removed: {reason}")
                log.info("removed kept %s: %s", info["Name"].lstrip("/"), reason)


sandboxes = Sandboxes()


# --- Exec --------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def clean(raw: bytes) -> str:
    text = _ANSI.sub("", raw.decode("utf-8", "replace"))
    # Progress bars redraw with \r: keep what each line ended up as.
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))


# Stderr lines that report a failure; apt notices, git's "Cloning into" and
# download progress go to stderr too.
_ERRORISH = re.compile(
    r"No such file|not found|cannot|can't|[Ee]rror|ERROR|[Ff]ailed|FAILED|[Dd]enied|[Ii]nvalid"
    r"|[Ff]atal|Traceback|unexpected|[Uu]nable to|not permitted|[Ss]yntax|[Uu]sage:|unrecognized|missing"
)
# What a package's install says in any container, all well: services are
# started by hand here. Counted as errors, it read "but 2 errors ... Earlier
# commands may have failed" after a redis install, and gemma4-e2b said the
# server hadn't started (it had).
_NOT_ERRORS = re.compile(r"invoke-rc\.d: (?:policy-rc\.d denied execution|could not determine current runlevel)")


@dataclass
class Result:
    exit_code: int | None
    output: str
    seconds: float
    hung: bool
    # Lines on stderr that report a failure, and the first of them.
    errors: int = 0
    first_error: str = ""


async def execute(box: Sandbox, argv: list[str], timeout: int, env: dict[str, str] | None = None) -> Result:
    """Run argv in the sandbox; stdout and stderr interleaved as they arrive.
    Keeps the head and tail of long output, within OUTPUT_LIMIT."""
    head_cap = OUTPUT_LIMIT // 4
    tail_cap = OUTPUT_LIMIT - head_cap
    head, tail = bytearray(), bytearray()
    total = 0
    stderr = bytearray()
    started = time.monotonic()
    exe = await box.container.exec(cmd=argv, stdout=True, stderr=True, workdir=WORKDIR, environment=env)

    async def pump(stream: Any) -> None:
        nonlocal total
        while (message := await stream.read_out()) is not None:
            data = message.data
            total += len(data)
            if message.stream == 2 and len(stderr) < 65536:
                stderr.extend(data)
            room = head_cap - len(head)
            if room > 0:
                head.extend(data[:room])
                data = data[room:]
            if data:
                tail.extend(data)
                del tail[:-tail_cap]

    hung = False
    async with exe.start(detach=False) as stream:
        try:
            # `timeout` inside the sandbox ends the command; this catches
            # output held open past it (a background job without a redirect).
            await asyncio.wait_for(pump(stream), timeout + 15)
        except TimeoutError:
            hung = True
    seconds = time.monotonic() - started
    info = await exe.inspect()
    cut = total - len(head) - len(tail)
    output, end = clean(bytes(head)), clean(bytes(tail))
    if cut > 0:
        # Whole lines either side of the cut.
        output = output[: output.rfind("\n") + 1] or output
        end = end[end.find("\n") + 1 :] if "\n" in end else end
        output += f"[... {human(cut)} of output cut ...]\n"
    output += end
    box.used = time.monotonic()
    lines = [
        line.strip() for line in clean(bytes(stderr)).splitlines()
        if _ERRORISH.search(line) and not _NOT_ERRORS.search(line)
    ]
    return Result(
        None if info.get("Running") else info.get("ExitCode"), output.strip("\n"), seconds, hung,
        len(lines), lines[0][:120] if lines else "",
    )


# apt's "Unable to locate package X" and "Package 'X' has no installation
# candidate". gemma4-e2b gave up after the first one every time (2026-10-10:
# openjdk-17-jdk and neofetch, both missing from Debian 13), with or without
# a line about apt-cache search in this tool's description. It follows what
# a result says, so the result lists what the sandbox has instead.
_NO_PACKAGE = re.compile(r"E: (?:Unable to locate package (\S+)|Package '?([^'\s]+?)'? has no installation candidate)")
# Packages whose name or description holds the missing name, else whose
# names hold all its words but the version numbers (openjdk-17-jdk: openjdk,
# jdk). Prints NOLISTS before `apt-get update` has run.
_APT_SEARCH = (
    'ls /var/lib/apt/lists | grep -q Packages || { echo NOLISTS; exit; }\n'
    'r=$(apt-cache search -- "$1" | sort | head -n 10)\n'
    '[ -n "$r" ] || { shift; r=$(apt-cache search --names-only -- "$@" | sort | head -n 10); }\n'
    'printf %s "$r"'
)


# Asked how much disk it had, gemma4-e2b ran df and reported the host's 39 GB
# free, with the limits stated in its first result long gone from view: it
# follows the newest result, so these commands' results restate them.
_HOST_VIEW = re.compile(r"\b(?:df|free|nproc|lscpu|vmstat|top|htop|duf|swapon)\b|/proc/(?:meminfo|cpuinfo|swaps)")
# gemma4-e2b took "Connection refused" from its own unstarted nginx for
# "network restrictions in the sandbox".
_REFUSED = re.compile(r"(?:localhost|127\.0\.0\.1|::1|0\.0\.0\.0)\S*[^\n]*(?:Connection refused|Could not connect)|(?:Connection refused|Couldn't connect to server)[^\n]*(?:localhost|127\.0\.0\.1)")


async def limits_note(box: Sandbox, command: str) -> str:
    """The sandbox's limits, after a command that shows the host's instead."""
    if not _HOST_VIEW.search(command):
        return ""
    try:
        written = (await box.container.show(size="1")).get("SizeRw") or 0
    except aiodocker.DockerError:
        written = None
    disk = f"{human(DISK_LIMIT)} disk" + (f", {human(written)} written so far" if written is not None else "")
    return (
        f"[Figures from /proc or the filesystem are the whole machine's. This sandbox may use only"
        f" {CPUS:g} CPU, {human(MEMORY)} RAM + {human(MEMORY_SWAP - MEMORY)} swap and {disk}:"
        " answer with these.]"
    )


# Folders a failed command needed that aren't there: asked for /data/shop.db,
# gemma4-e2b got "unable to open database file" and quietly used /work.
_ABS_PATH = re.compile(r"(?<![\w.~$/-])/(?:[\w.@+-]+/)+[\w.@+-]+")
_MISSING_DIRS = 'for p in "$@"; do d=$(dirname -- "$p"); [ -e "$d" ] || echo "$d"; done | sort -u | head -n 5'


async def missing_dirs(box: Sandbox, command: str) -> str:
    paths = list(dict.fromkeys(_ABS_PATH.findall(command)))[:20]
    if not paths:
        return ""
    found = (await execute(box, ["sh", "-c", _MISSING_DIRS, "missing", *paths], 10)).output.split()
    if not found:
        return ""
    return f"[These folders don't exist: {', '.join(found)}. Create them (mkdir -p) rather than switching to another path.]"


# Source files a failed command names that are missing or empty: gemma4-e2b
# ran `kotlinc TwoSum.kt` on code it had only in its head, then `cat
# TwoSum.kt > TwoSum.kt` made it an empty file, and it blamed the sandbox.
_SOURCE = re.compile(
    r"(?<![\w./~$-])(/?(?:[\w.@+-]+/)*[\w@+-][\w.@+-]*\.(?:py|java|kt|c|cc|cpp|cxx|h|hpp|go|rs|ts|js|mjs|rb|php"
    r"|lua|hs|swift|scala|cs|ml|exs?|rkt|pl|r|R|jl|dart|sh))(?![\w/])"
)
_EMPTY_SOURCES = 'for p in "$@"; do if [ ! -e "$p" ]; then echo "missing $p"; elif [ -f "$p" ] && [ ! -s "$p" ]; then echo "empty $p"; fi; done | head -n 5'


async def missing_sources(box: Sandbox, command: str) -> str:
    paths = [p for p in dict.fromkeys(_SOURCE.findall(command)) if "://" not in p][:20]
    # Relative paths are relative to /work only while the command stays there.
    if re.search(r"(?:^|[;&|(]\s*)cd\s", command, re.M):
        paths = [p for p in paths if p.startswith("/")]
    if not paths:
        return ""
    found = (await execute(box, ["sh", "-c", _EMPTY_SOURCES, "sources", *paths], 10)).output.split("\n")
    missing = [line[8:] for line in found if line.startswith("missing ")]
    # Not the output of a failed compile: s.js of `tsc s.ts && node s.js`.
    there = {p.rsplit(".", 1)[0] for p in paths if p not in missing}
    missing = [p for p in missing if p.rsplit(".", 1)[0] not in there]
    empty = [line[6:] for line in found if line.startswith("empty ")]
    notes = []
    if missing:
        notes.append(f"{', '.join(missing)} {'does' if len(missing) == 1 else 'do'} not exist")
    if empty:
        notes.append(f"{', '.join(empty)} {'is' if len(empty) == 1 else 'are'} empty")
    if not notes:
        return ""
    return f"[{'; '.join(notes)} (relative paths are in {WORKDIR}). Write the code to the file first (write_file), then compile and run it.]"


# gemma4-e2b ran `apt-get install -y typescript ts-node` with both installed
# (by npm) and read the packages like it as "no TypeScript here".
_INSTALLED = 'command -v "$1" >/dev/null || [ -d "/usr/local/lib/node_modules/$1" ]'


async def apt_alternatives(box: Sandbox, output: str) -> str:
    """For each package apt couldn't find, the ones it has like it."""
    notes = []
    for name in dict.fromkeys(m[1] or m[2] for m in _NO_PACKAGE.finditer(output)):
        if (await execute(box, ["sh", "-c", _INSTALLED, "installed", name], 10)).exit_code == 0:
            notes.append(f"[{name} is already installed here (not from apt): use it as it is.]")
            continue
        words = [w for w in re.split(r"[-_.+:]", name) if w and not w.isdigit()] or [name]
        found = (await execute(box, ["bash", "-c", _APT_SEARCH, "apt-search", name, *words], 30)).output
        if found == "NOLISTS":
            notes.append(f"[No package lists yet: run `apt-get update` before installing {name}.]")
        elif found:
            notes.append(f"[Debian 13 has no package {name}. Packages like it (apt-cache search):\n{found}]")
        else:
            notes.append(f"[Debian 13 has no package {name}, and apt-cache search finds none like it.]")
    return "\n".join(notes)


# "X: command not found" from bash or dash, and from env (the sudo shim):
# which package has X (the image's index of Debian 13's commands). A
# command no package has in PATH comes from another bin folder by an
# alternative (java: openjdk-21-jre-headless) or is a versioned name (php:
# php8.4 in php8.4-cli, lua: lua5.4).
_NOT_FOUND = re.compile(r"(?m)(?:^|(?<!type)(?<!hash): )([\w.+-]+): (?:command )?not found$|^env: [‘'\x22]?([\w.+-]+)[’'\x22]?: No such file or directory$")
_WHICH_PACKAGE = (
    'tsv=/usr/share/sandbox-commands.tsv; [ -s $tsv ] || exit 0\n'
    'for c in "$@"; do command -v "$c" >/dev/null && continue\n'
    '  p=$(awk -F "\t" -v c="$c" \'$1 == c { print $2 ":" $3 }\' $tsv | head -n 8 | paste -sd " ")\n'
    '  [ -n "$p" ] || p=$(awk -F "\t" -v c="$c" \'$3 != 1 && index($1, c) == 1 && substr($1, length(c) + 1) ~ /^-?[0-9][0-9.]*$/ { print $2 ":0" }\' $tsv'
    ' | sort -rVu | head -n 8 | paste -sd " ")\n'
    '  printf "%s\\t%s\\n" "$c" "${p:--}"; done'
)


# Toolchains Debian doesn't have, or has a different program under the name
# (Debian's csc is Chicken Scheme's compiler), and what runs that language here.
_INSTEAD = {
    "dotnet": "C#: Debian has Mono instead: apt-get update && apt-get install -y mono-mcs, then mcs X.cs && mono X.exe",
    "csc": "C#: Debian has Mono instead (its csc is a Scheme compiler): apt-get update && apt-get install -y mono-mcs, then mcs X.cs && mono X.exe",
    "deno": "JavaScript and TypeScript run here with node X.js, tsx X.ts or ts-node X.ts",
    "bun": "JavaScript and TypeScript run here with node X.js, tsx X.ts or ts-node X.ts",
}


async def missing_commands(box: Sandbox, output: str) -> str:
    names = list(dict.fromkeys(m[1] or m[2] for m in _NOT_FOUND.finditer(output)))[:3]
    names = [n for n in names if not n.endswith((".sh", ".py")) and not n.startswith(".")]
    notes = [f"[{n} isn't installed. {_INSTEAD[n]}]" for n in names if n in _INSTEAD]
    names = [n for n in names if n not in _INSTEAD]
    if not names:
        return "\n".join(notes)
    found = (await execute(box, ["bash", "-c", _WHICH_PACKAGE, "which-package", *names], 15)).output
    for line in found.splitlines():
        name, _, packages = line.partition("\t")
        if packages == "-":
            notes.append(f"[No Debian 13 package has a command called {name}: check the name, or install it another way (pip, npm, its own instructions).]")
        elif packages:
            rank: dict[str, int] = {}
            for entry in packages.split():
                package, _, r = entry.rpartition(":")
                rank[package] = min(rank.get(package, 9), int(r or 0))
            names = list(rank)
            # The package named like the command, else in PATH, else the
            # shortest, else the first (the newest version): cron for crontab
            # (not bcron), docker-cli for docker, swiftlang for swift (not
            # python3-swiftclient's swift), lua5.4 for lua.
            first = min(names, key=lambda p: (not (name.startswith(p) or p.startswith(name)), rank[p], len(p), names.index(p)))
            where = f"package {first}" if len(names) == 1 else f"packages {', '.join(names)}"
            notes.append(f"[{name} isn't installed. Debian 13 has it in {where}: apt-get update && apt-get install -y {first}]")
    return "\n".join(notes)


# Programs that ask for a password or a yes on the terminal fail here, with
# messages that don't say so: gpg's "problem with the agent: Inappropriate
# ioctl for device", passwd's "Authentication token manipulation error".
# gemma4-e2b gave up on gpg, and said passwd had set the password.
_NO_TTY = re.compile(
    r"Inappropriate ioctl for device|Authentication token manipulation error|cannot open /dev/tty|"
    r"[Nn]o tty|not a tty|is not a terminal|a terminal is required|[Nn]ot a terminal|Device not configured"
)
NO_TTY_NOTE = (
    "[No terminal here: nothing can ask for a password or a yes. Give it in the command:"
    " gpg --batch --pinentry-mode loopback --passphrase PW ..., echo 'user:PW' | chpasswd,"
    " psql -c \"ALTER USER x PASSWORD 'PW'\", -y or --yes flags.]"
)


# A run command's stdin is /dev/null: a program that reads its input meets
# end of input at once, and each language says so its own way (Python's
# EOFError, Java's Scanner, Rust's unwrap on "", Kotlin's readLine()!!...).
# Coding tasks give input on stdin, and a test run without it fails.
_NO_INPUT = re.compile(
    r"EOFError|NoSuchElementException|ReadAfterEOFException|readLine\(\)[^\n]*is null|Cannot parse null string"
    r"|kind: Empty|cannot parse integer from empty string|<stdin>: \w+: end of file|Unexpectedly found nil while unwrapping"
    r"|ArgumentNullException|for nil(?::NilClass)?\b|on a nil value"
)
NO_INPUT_NOTE = (
    "[Its input was empty: a command here gets nothing on stdin, so give a program its input with a pipe"
    " or a file: printf '3\\n1 2 3\\n' | python3 sol.py, or python3 sol.py < input.txt]"
)


# A Mono .exe or a .jar run as a program: gemma4-e2b ran ./BinarySearch.exe,
# got "Exec format error", and went back to dotnet, which isn't here.
_EXEC_FORMAT = re.compile(r"(\S+\.(exe|jar|class|py|js)): cannot execute binary file: Exec format error")
_RUN_WITH = {"exe": "mono {}", "jar": "java -jar {}", "class": "java {}", "py": "python3 {}", "js": "node {}"}


def exec_format_note(output: str) -> str:
    found = _EXEC_FORMAT.search(output)
    if not found:
        return ""
    path, ext = found[1], found[2]
    target = path.rsplit("/", 1)[-1][:-6] if ext == "class" else path
    return f"[{path} isn't a program for this system; run it with: {_RUN_WITH[ext].format(target)}]"


# `go build` or `go run .` outside a module: gemma4-e2b got "go.mod file not
# found", never reached its compile error, and gave code that didn't build.
GO_MOD_NOTE = (
    "[No go.mod here: build the file itself (go build -o NAME FILE.go, go run FILE.go),"
    " or make a module first (go mod init NAME).]"
)


# Root in a container without kernel privileges: gemma4-e2b took dockerd's
# failure for a PATH problem, and keeps retrying firewall rules.
_NO_PRIVILEGE = re.compile(r"you must be root|Operation not permitted|Read-only file system|permission denied on key")
# It also took an init script's harmless "ulimit: error setting limit
# (Operation not permitted)" for redis not starting: the note says only
# those lines failed, and to check the rest.
NO_PRIVILEGE_NOTE = (
    "[You are root, but this sandbox is a container without kernel privileges: the lines above that say"
    " so failed for that reason (firewalls, Docker, mounts, kernel modules, sysctl and limits can't change"
    " here). Check whether the rest worked; for what can't be done here, say so and give the commands for"
    " a real server.]"
)


# Commands that change modes, owners, users or groups print nothing:
# gemma4-e2b ran `chmod g+w /srv/shared` to give group devs write access,
# left the folder in group root, and said it was done. The result shows what
# they changed, as it is now.
_CHANGES = re.compile(
    r"(?:^|[;&|(]\s*|\bsudo\s+)(chmod|chown|chgrp|setfacl|useradd|adduser|usermod|groupadd|addgroup|gpasswd)\b([^;&|\n]*)", re.M
)
_STATE = (
    'for p; do case "$p" in u:*) id -- "${p#u:}" ;; g:*) getent group -- "${p#g:}" ;;'
    ' *) [ -e "$p" ] && stat -c "%A %U:%G %n" -- "$p" ;; esac; done 2>/dev/null | head -n 10'
)


def changed(command: str) -> list[str]:
    """What the command's mode, owner, user and group changes touched:
    paths, "u:user" and "g:group"."""
    things = []
    for name, rest in _CHANGES.findall(command):
        try:
            words = shlex.split(rest)
        except ValueError:
            words = rest.split()
        args, groups, take = [], [], False
        for w in words:
            if take:
                groups += w.split(",")
                take = False
            elif w in ("-G", "-g", "--groups", "--gid", "--ingroup") or (w.startswith("-") and w.rstrip("G").endswith("a") and w.endswith("G")):
                take = True
            elif not w.startswith("-"):
                args.append(w)
        if name in ("chmod", "chown", "chgrp", "setfacl"):
            things += args[1:]
        elif name in ("groupadd", "addgroup") and args:
            things.append("g:" + args[-1])
        elif name == "gpasswd" and args:
            things += ["g:" + args[-1], *("u:" + a for a in args[:-1])]
        elif args:
            things.append("u:" + args[-1])
        things += ["g:" + g for g in groups if g]
    return list(dict.fromkeys(things))[:8]


async def state_note(box: Sandbox, command: str) -> str:
    things = changed(command)
    if not things:
        return ""
    now = (await execute(box, ["bash", "-c", _STATE, "state", *things], 10)).output
    return f"[Now:\n{now}]" if now else ""


# ShellCheck on the model's shell code: its errors and warnings, and the
# notes that a variable set in a pipeline's subshell is lost (gemma4-e2b's
# duplicate finder reported 0 groups of 53 that way). Not the style and
# quoting advice, nor warnings that don't change what runs.
# $1: a file to check (bash without a shebang), or "-" for the text in $2
# (a run command, as bash).
_SHELLCHECK = (
    'cd /work || exit\n'
    'if [ "$1" = - ]; then f=$(mktemp); printf %s "$2" > "$f"; set -- -s bash "$f"\n'
    'elif [ "$(head -c 2 "$1")" = "#!" ]; then set -- "$1"; else set -- -s bash "$1"; fi\n'
    'shellcheck -f gcc -S info "$@" 2>/dev/null | head -n 40; [ -z "$f" ] || rm -f "$f"'
)
_SC_LINE = re.compile(r"^(?:[^:]*):(\d+):\d+: (error|warning|note): (.*) \[(SC\d+)\]$")
_SC_NOTES = {"SC2030", "SC2031"}
_SC_SKIP = {"SC2034", "SC2148", "SC2155", "SC2164"}


async def shellcheck(box: Sandbox, path: str = "-", text: str = "") -> str:
    found = (await execute(box, ["bash", "-c", _SHELLCHECK, "shellcheck", path, text], 20)).output
    problems = []
    for line in found.splitlines():
        m = _SC_LINE.match(line)
        if m and m[4] not in _SC_SKIP and (m[2] != "note" or m[4] in _SC_NOTES):
            problems.append(f"line {m[1]}: {m[3]} ({m[4]})")
    if not problems:
        return ""
    shown = "\n".join(dict.fromkeys(problems[:6]))
    return f"[ShellCheck finds problems; fix them, then run it:\n{shown}]"


def is_shell(path: str, content: str) -> bool:
    first = content.split("\n", 1)[0]
    return path.endswith((".sh", ".bash")) or bool(re.match(r"#!\s*\S*(?:/|env\s+)(?:ba|da)?sh\b", first))


# --- MCP ---------------------------------------------------------------------

_CONVERSATION = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def caller(ctx: Context) -> tuple[str, str]:
    """(conversation id, user id) from the headers LibreChat fills in."""
    headers = ctx.headers or {}
    conversation = (headers.get("x-conversation-id") or "").strip()
    if not _CONVERSATION.match(conversation):
        # Missing, or the placeholder left unresolved: never fall back to a
        # shared sandbox, which would carry state from chat to chat.
        raise ToolError("This call came without a conversation id, so there is no sandbox for it. (Admin: X-Conversation-ID header in librechat.yaml.)")
    return conversation, (headers.get("x-user-id") or "")[:64]


def _compact(schema: Any) -> Any:
    """Drop what a small model doesn't need: pydantic titles, null branches.
    (Same as agent-connectors' common.py.)"""
    if isinstance(schema, list):
        return [_compact(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: _compact(v) for k, v in schema.items() if k not in ("title", "properties")}
    if "properties" in schema:
        out["properties"] = {name: _compact(prop) for name, prop in schema["properties"].items()}
    return out


mcp = MCPServer("sandbox", log_level="WARNING", warn_on_duplicate_tools=False)


def tool(destructive: bool = False) -> Callable:
    """Register a tool: Docker errors become short messages for the model,
    and one log line per call (tool, conversation prefix, outcome, time;
    never the command, which may carry anything). The docstring is the
    description the model sees, {max_timeout} filled in: keep it short."""

    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> str:
            started = time.monotonic()
            outcome = "ok"
            ctx = kwargs.get("ctx")
            who = ((ctx.headers or {}).get("x-conversation-id") or "-")[:8] if ctx else "-"
            try:
                return await fn(*args, **kwargs)
            except ToolError as exc:
                outcome = f"refused: {exc}"
                raise
            except aiodocker.DockerError as exc:
                outcome = f"Docker {exc.status}"
                raise ToolError(f"The sandbox host answered with an error ({exc.status}: {exc.message}).") from exc
            finally:
                log.info("%s %s %s %.0fms", fn.__name__, who, outcome, (time.monotonic() - started) * 1000)

        wrapper.__doc__ = (fn.__doc__ or "").format(max_timeout=MAX_TIMEOUT)
        mcp.add_tool(
            wrapper,
            structured_output=False,
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=destructive, openWorldHint=True),
        )
        registered = mcp._tool_manager.get_tool(fn.__name__)
        registered.parameters = _compact(registered.parameters)
        return fn

    return decorator


async def still_running(box: Sandbox, timeout: int) -> list[str]:
    """Just before `timeout` stops a command, what it is still running: the
    innermost processes under it."""
    await asyncio.sleep(max(timeout - 2, timeout * 0.8))
    table = (await execute(box, ["ps", "-eo", "pid=,ppid=,args="], 10)).output
    children: dict[str, list[str]] = {}
    args: dict[str, str] = {}
    roots = []
    for line in table.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        pid, ppid, cmd = parts
        children.setdefault(ppid, []).append(pid)
        args[pid] = cmd
        if cmd.startswith(f"timeout --kill-after=5 {timeout} bash -c"):
            roots.append(pid)
    leaves, todo = [], list(roots)
    while todo:
        pid = todo.pop()
        if pid in children:
            todo.extend(children[pid])
        elif pid not in roots:
            leaves.append(" ".join(args[pid].split())[:80])
    return list(dict.fromkeys(leaves))[:3]


# An install the time limit stops leaves dpkg half done ("dpkg was
# interrupted"), and a big one never fits: swiftlang was still unpacking
# after 300 s on the Pi. In the background it has no limit.
_APT_INSTALL = re.compile(r"\b(?:apt-get|apt|aptitude)\b[^\n;&|]*\binstall\b|\bdpkg\s+-i\b")
APT_STOPPED_NOTE = (
    "[The install was stopped part way. First run `dpkg --configure -a`. Then install in the background,"
    " which has no time limit: `nohup apt-get install -y PACKAGE > /tmp/apt.log 2>&1 &`, and check with"
    " `pgrep -x apt-get || tail -n 3 /tmp/apt.log` until apt-get is no longer running.]"
)

# A compile that succeeds prints nothing: gemma4-e2b compiled its islands
# counter, never ran it, and reported output it made up (1 island for a grid
# with 2). After a command that ends with a compile, say nothing ran yet.
_COMPILE = re.compile(
    r"^(?:g\+\+|gcc|cc|c\+\+|clang\+\+|clang|javac|kotlinc|rustc|go\s+build|cargo\s+build|mcs|ghc|swiftc|scalac|tsc|gfortran|fpc)(?=\s|$)"
)


def compiled_only(command: str) -> str:
    parts = [part.strip() for part in re.split(r"&&|\|\||;|\n", command) if part.strip()]
    if not parts or not _COMPILE.match(parts[-1]):
        return ""
    step = parts[-1]
    target = ""
    if m := re.search(r"(?:^|\s)-o\s*(\S+)", step):
        target = m[1] if "/" in m[1] else f"./{m[1]}"
    elif m := re.search(r"-d\s+(\S+\.jar)(?=\s|$)", step):
        target = f"java -jar {m[1]}"
    elif m := re.search(r"([\w-]+)\.java(?=\s|$)", step):
        out = re.search(r"-d\s+(\S+)", step)
        target = f"java -cp {out[1]} {m[1]}" if out else f"java {m[1]}"
    elif m := re.search(r"([\w./-]+)\.ts(?=\s|$)", step):
        target = f"node {m[1]}.js"
    elif m := re.search(r"([\w-]+)\.(?:rs|hs|swift)(?=\s|$)", step):
        target = f"./{m[1]}"
    elif m := re.search(r"([\w-]+)\.cs(?=\s|$)", step):
        target = f"mono {m[1]}.exe"
    elif re.match(r"(?:g\+\+|gcc|cc|c\+\+|clang)", step):
        target = "./a.out"
    run = f": printf 'INPUT' | {target}" if target else ""
    return f"[Compiled; nothing has run yet. Run it on a test input and read its real output before saying what it prints{run}]"


# "." as a path argument: `find .`, `du -sh .`, `ls ./` (not `. ~/.bashrc`).
_HERE = re.compile(r"(?<=[\w-]\s)\.(?:/|\s|$)", re.M)

# The image's bashenv: each command reads ~/.bashrc, with aliases on.
RUN_ENV = {"BASH_ENV": "/etc/sandbox/bashenv"}
# LibreChat shows a tool's result as plain text, but its arguments squeezed
# onto one line behind a second click: a result that starts with the command
# reads like a terminal. Long commands (a heredoc with a whole file) are cut.
SHOWN_COMMAND = 600


def prompt_line(command: str) -> str:
    """The command as a shell prompt line, "$ ls -la"."""
    command = command.strip()
    more = len(command) - SHOWN_COMMAND
    return "$ " + (command if more <= 0 else command[:SHOWN_COMMAND] + f" [... {more} more characters]")


@tool()
async def run(command: str, ctx: Context, timeout: int = DEFAULT_TIMEOUT) -> str:
    """Run a shell command in this chat's own Debian 13 sandbox (root, in /work, with internet; files last for this chat): do the user's task here. Has python3, gcc/g++, java 21, node with tsx, go, rust, ruby, php; install more with `apt-get update && apt-get install -y X`, `pip install X`, `npm i X`. To test a program, use run_code. Long jobs: `nohup CMD > log 2>&1 &`. timeout: seconds, at most {max_timeout}."""
    conversation, user = caller(ctx)
    timeout = max(1, min(timeout, MAX_TIMEOUT))
    box, note = await sandboxes.get(conversation, user)
    watch = asyncio.create_task(still_running(box, timeout))
    try:
        result = await execute(box, ["timeout", "--kill-after=5", str(timeout), "bash", "-c", command], timeout, RUN_ENV)
    finally:
        watch.cancel()
    try:
        running = watch.result() if watch.done() else []
    except (asyncio.CancelledError, aiodocker.DockerError):
        running = []
    if result.hung:
        status = f"[stopped waiting after {timeout}s: something still holds the output open; redirect background jobs: > log 2>&1 &]"
    elif result.exit_code in (124, 137) and result.seconds >= timeout:
        # A program reading input that never comes (gemma4-e2b ran its own
        # number-guessing game bare, then said it awaited a guess), or one
        # that never ends by itself: its CSV monitor called `vmstat 1`, which
        # samples until stopped, and it blamed the sandbox. Naming what was
        # still running points at the cause.
        where = f", still running {', '.join(f'`{a}`' for a in running)}" if running else ""
        status = (
            f"[timed out after {timeout}s and was stopped{where}. A program that waits for input or never"
            " ends by itself needs its input piped in (`printf '5\\n' | CMD`) or a count or limit"
            " (`vmstat 1 5`, `ping -c 3`, `top -b -n 1`). Long jobs: nohup CMD > log 2>&1 &]"
        )
        if _APT_INSTALL.search(command):
            status += "\n" + APT_STOPPED_NOTE
    elif result.exit_code == 137:
        status = f"[killed (exit 137), most likely by the {human(MEMORY_SWAP)} memory limit, {result.seconds:.1f}s]"
    elif result.exit_code == 0 and result.errors:
        # A script whose last command succeeds exits 0 after any number of
        # failures: gemma4-e2b ran its test of a backup script it had never
        # written ("./backup_etc.sh: No such file or directory", exit 0 from
        # the closing rm) and said the test passed.
        lines = "1 error" if result.errors == 1 else f"{result.errors} errors"
        status = (
            f"[exit 0 from the last command, {result.seconds:.1f}s; but {lines} on stderr, the first:"
            f" {result.first_error!r}. Earlier commands may have failed: fix the cause and run it again.]"
        )
    elif result.exit_code:
        # It explained failures instead of fixing them: "the API returned
        # non-JSON data" from its own script's .json() on a text endpoint.
        status = f"[exit {result.exit_code}, {result.seconds:.1f}s: it failed. Fix the cause and run it again, or say why it can't be done.]"
    elif result.output.strip():
        status = f"[exit {result.exit_code}, {result.seconds:.1f}s]"
    else:
        # gemma4-e2b's status check printed nothing (`read` got no newline
        # from curl -w) and it answered with the "UP" it expected.
        status = f"[exit {result.exit_code}, {result.seconds:.1f}s, no output]"
        # Asked for every file over 10MB on the system, it ran `find .` in
        # /work and said there were none.
        if _HERE.search(command):
            status = status[:-1] + f"; . is {WORKDIR}, this chat's work folder, not the whole system]"
    if result.exit_code == 0 and not result.errors:
        status += ("\n" + unrun) if (unrun := compiled_only(command)) else ""
    failed = result.exit_code not in (0, None) or result.errors
    # gemma4-e2b ran a failing `git commit` again unchanged ("Author identity
    # unknown" both times), then reported the failure.
    if failed and box.failed == (command, result.exit_code):
        status += "\n[That is the same command that failed the same way just before: running it again won't change it. Do what the error asks first, then run it.]"
    box.failed = (command, result.exit_code) if failed else None
    alternatives = "" if result.hung else await apt_alternatives(box, result.output)
    commands = "" if result.hung else await missing_commands(box, result.output)
    # Its `[[ a =~ x || [[ b =~ y ]]` failed three times on bash's terse
    # "conditional binary operator expected".
    syntax = await shellcheck(box, text=command) if result.exit_code == 2 and "syntax error" in result.output else ""
    privilege = NO_PRIVILEGE_NOTE if _NO_PRIVILEGE.search(result.output) else ""
    no_tty = NO_TTY_NOTE if _NO_TTY.search(result.output) else ""
    state = "" if result.hung else await state_note(box, command)
    limits = await limits_note(box, command)
    folders = await missing_dirs(box, command) if failed and not result.hung else ""
    sources = await missing_sources(box, command) if failed and not result.hung else ""
    refused = (
        "[Connection refused on the sandbox's own address: nothing listens on that port. Connections"
        " inside the sandbox work; check the server is running and on which port (ss -ltnp, its log).]"
        if _REFUSED.search(result.output) else ""
    )
    exec_format = exec_format_note(result.output) if failed else ""
    go_mod = GO_MOD_NOTE if failed and "go.mod file not found" in result.output else ""
    no_input = NO_INPUT_NOTE if failed and _NO_INPUT.search(result.output) and not re.search(r"[|<]", command) else ""
    return "\n".join(part for part in (note, prompt_line(command), result.output, status, state, syntax, alternatives, commands, folders, sources, exec_format, go_mod, no_tty, no_input, privilege, limits, refused) if part)


# --- run_code --------------------------------------------------------------
#
# gemma4-e2b's coding chats failed between the steps, not in the algorithms:
# it ran a file it never wrote, compiled and never ran, ran a Mono .exe as a
# program, gave a program no input, and reported output it made up. run_code
# is the whole loop in one call: save, install the compiler if need be,
# compile, run on the given input, and compare with the expected output.


@dataclass(frozen=True)
class Language:
    ext: str
    compile: str  # shell in /work, {f} the source file; "" runs from source
    run: str  # shell in /work; {f} the source file, {main} its main class
    command: str  # the compiler or interpreter
    package: str = ""  # Debian package with it, when it isn't in the image


LANGUAGES = {
    "python": Language("py", "", "python3 {f}", "python3"),
    "javascript": Language("js", "", "node {f}", "node"),
    "typescript": Language("ts", "", "tsx {f}", "tsx"),
    "c": Language("c", "gcc -O2 -Wall -o solution {f} -lm", "./solution", "gcc"),
    "cpp": Language("cpp", "g++ -O2 -std=c++20 -Wall -o solution {f}", "./solution", "g++"),
    "java": Language("java", "javac -d . {f}", "java -cp . {main}", "javac"),
    "go": Language("go", "go build -o solution {f}", "./solution", "go"),
    "rust": Language("rs", "rustc --edition 2021 -O -o solution {f}", "./solution", "rustc"),
    "ruby": Language("rb", "", "ruby {f}", "ruby"),
    "php": Language("php", "", "php {f}", "php"),
    "bash": Language("sh", "", "bash {f}", "bash"),
    "perl": Language("pl", "", "perl {f}", "perl"),
    "kotlin": Language("kt", "kotlinc {f} -include-runtime -d solution.jar", "java -jar solution.jar", "kotlinc", "kotlin"),
    "csharp": Language("cs", "mcs -out:solution.exe {f}", "mono solution.exe", "mcs", "mono-mcs"),
    "lua": Language("lua", "", "lua {f}", "lua", "lua5.4"),
    "haskell": Language("hs", "ghc -O -outputdir /tmp/ghc -o solution {f}", "./solution", "ghc", "ghc"),
    "swift": Language("swift", "swiftc -O -o solution {f}", "./solution", "swiftc", "swiftlang"),
    "scala": Language("scala", "scalac -d . {f}", "scala -cp . {main}", "scalac", "scala"),
}
_LANGUAGE_NAMES = {
    "py": "python", "python3": "python", "js": "javascript", "node": "javascript", "nodejs": "javascript",
    "ts": "typescript", "c++": "cpp", "cxx": "cpp", "cc": "cpp", "golang": "go", "rs": "rust",
    "kt": "kotlin", "c#": "csharp", "cs": "csharp", "rb": "ruby", "hs": "haskell", "sh": "bash", "shell": "bash",
}
RUN_SECONDS = 60
_FENCE = re.compile(r"\A\s*```[\w+#-]*[^\n]*\n(.*?)\n?```\s*\Z", re.S)


def main_class(code: str, language: str) -> str | None:
    """The class (Java) or object (Scala) with main: the last one named
    before main."""
    found = re.search(r"static\s+void\s+main\s*\(" if language == "java" else r"def\s+main\s*\(|extends\s+App\b", code)
    if not found:
        return None
    names = re.findall(r"\b(?:class|object|interface|enum|record)\s+(\w+)", code[: found.end()])
    return names[-1] if names else None


def source_name(code: str, language: str, lang: Language) -> str:
    if language == "java" and (public := re.search(r"\bpublic\s+(?:final\s+|abstract\s+)*class\s+(\w+)", code)):
        return f"{public[1]}.java"  # javac wants a public class in a file of its name
    return f"solution.{lang.ext}"


def _lines(text: str) -> list[str]:
    return [line.rstrip() for line in text.strip("\n").split("\n")] if text.strip() else []


def _words(text: str) -> list[str]:
    return re.findall(r"-?\d+(?:\.\d+)?|\w+", text)


# Prompts for a person at a keyboard: gemma4-e2b's Kadane printed "Enter the
# number of elements (N): Element 1: ..." before its answer, got "also prints
# other text", and answered anyway.
_PROMPT = re.compile(r"(?im)^[^\n]{0,40}?\b(?:enter|input|type|give|provide|insert)\b[^\n]{0,60}?[:?>]\s*")
NOT_YET = " Don't answer yet: fix the code and call run_code again until it says PASS."


def find_prompt(output: str, given: str) -> re.Match | None:
    """A prompt in the output, not a label that shows the input's own values:
    gemma4-e2b's LeetCode 128 printed "Input: [100, 4, 200, 1, 3, 2]" over
    its own test results, and was told nobody types here."""
    for prompt in _PROMPT.finditer(output):
        rest = _words(output[prompt.end():].split("\n", 1)[0])
        if not rest or not set(rest) <= set(_words(given)):
            return prompt
    return None


def compare(output: str, expected: str, given: str = "") -> str:
    """PASS, or FAIL with the first difference."""
    got, want = _lines(output), _lines(expected)
    if got == want:
        return "PASS: the output is the expected output."
    if (prompt := find_prompt(output, given)) and not _PROMPT.search(expected):
        return (
            f"FAIL: the program prints prompts ({prompt.group(0).strip()[:60]!r}), but nobody types here: the input"
            " comes from stdin. Remove every prompt and label, and print only the answer." + NOT_YET
        )
    if _words(output) == _words(expected):
        return "FAIL: the same values as expected, but not in the expected format (spacing, brackets, commas). Print exactly the expected format." + NOT_YET
    if _words(expected) and _words(output)[-len(_words(expected)):] == _words(expected):
        return "FAIL: the answer is there, but the program also prints other text. Print only the answer, in the expected format." + NOT_YET
    for i, (g, w) in enumerate(zip(got, want), 1):
        if g != w:
            return f"FAIL: line {i} is {g[:200]!r}, expected {w[:200]!r}. Find the bug." + NOT_YET
    if len(got) < len(want):
        return f"FAIL: the output stops after {len(got)} line(s); {len(want)} expected." + NOT_YET
    return f"FAIL: {len(got) - len(want)} line(s) more than expected." + NOT_YET


@tool()
async def run_code(language: str, code: str, ctx: Context, input: str = "", expected: str = "") -> str:
    """Test a program in one step: it is saved, compiled and run on the input, and its output compared with the expected output. language: python, java, c, cpp, javascript, typescript, go, rust, kotlin, csharp, ruby, php, lua, haskell, swift, scala or bash. code: the whole program; it reads the input from stdin and prints the answer. input: the example's input. expected: the example's correct output. Call it for each example before you answer, and show the code and its real output."""
    conversation, user = caller(ctx)
    name = language.strip().lower()
    name = _LANGUAGE_NAMES.get(name, name)
    lang = LANGUAGES.get(name)
    if not lang:
        raise ToolError(f"run_code doesn't know {language!r}. It knows {', '.join(LANGUAGES)}; for anything else use write_file and run.")
    if fenced := _FENCE.match(code):
        code = fenced[1]
    if len(code.encode()) + len(input.encode()) > WRITE_LIMIT:
        raise ToolError(f"The code and input take up to {human(WRITE_LIMIT)} together.")
    box, note = await sandboxes.get(conversation, user)
    lines = [note] if note else []
    path = f"{WORKDIR}/{source_name(code, name, lang)}"
    main = main_class(code, name) if name in ("java", "scala") else ""
    if main is None:
        return "\n".join(lines + [
            "Nothing ran: no class has `public static void main(String[] args)`." if name == "java" else
            "Nothing ran: no object has `def main(args: Array[String])`.",
            "Add one that reads the input, calls the solution and prints the answer, then call run_code again.",
        ])
    stdin = input if not input or input.endswith("\n") else input + "\n"
    save = 'printf %s "$2" > "$1" && printf %s "$3" > /tmp/run_code.in'
    saved = await execute(box, ["sh", "-c", save, "save", path, code, stdin], 30)
    box.failed = None
    if saved.exit_code != 0:
        raise ToolError(f"Couldn't save {path}: {saved.output or saved.exit_code}")
    lines.append(f"Saved {path}.")

    if lang.package and (await execute(box, ["sh", "-c", f"command -v {lang.command}"], 10)).exit_code != 0:
        install = f"apt-get update -qq && apt-get install -y -qq {lang.package} > /tmp/run_code.apt 2>&1 || tail -n 5 /tmp/run_code.apt"
        installed = await execute(box, ["timeout", "--kill-after=5", str(MAX_TIMEOUT), "bash", "-c", install], MAX_TIMEOUT)
        if installed.exit_code != 0:
            return "\n".join(lines + [f"Installing {lang.package} (for {lang.command}) failed:", installed.output.strip(), APT_STOPPED_NOTE if installed.exit_code in (124, 137) else ""]).strip()
        lines.append(f"Installed {lang.package} ({installed.seconds:.0f} s).")

    file = shlex.quote(path.rsplit("/", 1)[1])
    if lang.compile:
        compile_command = lang.compile.format(f=file)
        built = await execute(box, ["bash", "-c", compile_command], min(MAX_TIMEOUT, 600))
        if built.exit_code != 0:
            return "\n".join(lines + [
                f"Compile error ({lang.compile.split()[0]}, exit {built.exit_code}):",
                built.output.strip()[-3000:],
                "Nothing ran." + NOT_YET,
            ])
        lines.append(f"Compiled with `{compile_command}` ({built.seconds:.1f} s).")

    command = lang.run.format(f=file, main=main)
    ran = await execute(box, ["bash", "-c",
        f"s=$EPOCHREALTIME; timeout --kill-after=2 {RUN_SECONDS} {command} < /tmp/run_code.in > /tmp/run_code.out 2> /tmp/run_code.err;"
        ' rc=$?; e=$EPOCHREALTIME; echo "$rc $s $e"'], RUN_SECONDS + 15)
    rc, _, rest = ran.output.strip().partition(" ")
    start, _, end = rest.partition(" ")
    seconds = float(end) - float(start) if start and end else ran.seconds
    out = (await execute(box, ["head", "-c", "4001", "/tmp/run_code.out"], 10)).output
    err = (await execute(box, ["tail", "-c", "1500", "/tmp/run_code.err"], 10)).output.strip()
    cut = "\n[... cut at 4000 characters]" if len(out) > 4000 else ""
    given = "the input above" if input.strip() else "no input"
    if input.strip():
        shown = input.strip("\n")
        lines.append("Input:\n" + (shown[:1500] + "\n[... cut at 1500 characters]" if len(shown) > 1500 else shown))
    lines.append(f"Ran `{command}` on {given}: exit {rc}, {seconds:.1f} s.")
    lines.append("Output:\n" + (out[:4000].rstrip("\n") + cut if out.strip() else "(nothing)"))
    if err:
        lines.append("Errors (stderr):\n" + err)
    if rc in ("124", "137"):
        lines.append(f"TIMEOUT: still running after {RUN_SECONDS} s: an endless loop, or it waits for more input than given." + NOT_YET)
    elif rc != "0":
        hint = " It read more input than it got: give the whole example in input." if _NO_INPUT.search(err) else ""
        lines.append(f"ERROR: the program crashed (exit {rc}).{hint}" + NOT_YET)
    elif not out.strip():
        lines.append("It printed nothing: the program must read the input, call the solution and print the answer." + NOT_YET)
    elif expected.strip():
        lines.append("Expected:\n" + expected.strip("\n") + "\n" + compare(out, expected, input))
    # A run with no expected output is just reported: "Call run_code again
    # with an example's input" made gemma4-e2b run a hello world a second
    # time on an input it made up, and "work out the right answer" asks a 2B
    # model to compute by hand what the program just computed.
    return "\n".join(lines)


@tool()
async def write_file(path: str, content: str, ctx: Context) -> str:
    """Write a text file in the sandbox (relative paths are under /work), creating folders and replacing any existing file."""
    conversation, user = caller(ctx)
    size = len(content.encode())
    if size > WRITE_LIMIT:
        raise ToolError(f"That's {human(size)}; write_file takes up to {human(WRITE_LIMIT)}. Split it, or fetch the file with `run`.")
    box, note = await sandboxes.get(conversation, user)
    script = 'mkdir -p -- "$(dirname -- "$1")" && printf %s "$2" > "$1" && realpath -- "$1"'
    result = await execute(box, ["sh", "-c", script, "write_file", path, content], 30)
    if result.exit_code != 0:
        raise ToolError(f"Couldn't write {path}: {result.output or f'exit {result.exit_code}'}")
    # The next run of the same command runs what was just written: not the
    # unchanged repeat that the "same command failed" note is about
    # (gemma4-e2b fixed coin_change.rs three times and got that note each time).
    box.failed = None
    checked = await shellcheck(box, result.output) if is_shell(path, content) else ""
    return "\n".join(part for part in (note, f"Wrote {human(size)} to {result.output}.", checked) if part)


_EXPORT_CONVERSATION = re.compile(r"igout_[A-Za-z0-9_-]{20,32}")
_PUBLISHER = os.environ.get("SANDBOX_PUBLISHER_URL", "")
_EXPORT_READER = Path(__file__).with_name("export_reader.py").read_text()
_export_slot = asyncio.Lock()
_PREVIEW_PUBLISHER = os.environ.get("SANDBOX_PREVIEW_URL", "")
_PREVIEW_TOKEN = os.environ.get("IG_PREVIEW_TOKEN", "")
_PREVIEW_LIMIT = 8 * 1024 ** 2 + 128 * 1024
_PREVIEW_TTL = 30 * 60
_preview_slot = asyncio.Lock()


@dataclass
class PreviewGrant:
    user: str
    deadline: float
    attempted: bool = False


_preview_grants: dict[str, PreviewGrant] = {}


async def preview_turn(request: Request) -> JSONResponse:
    conversation = request.path_params["conversation"]
    user = request.headers.get("x-preview-user", "")
    if (not _PREVIEW_PUBLISHER or not _PREVIEW_TOKEN
            or not _EXPORT_CONVERSATION.fullmatch(conversation)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", user)
            or not hmac.compare_digest(request.headers.get("authorization", "").encode(),
                                       f"Bearer {_PREVIEW_TOKEN}".encode())):
        return JSONResponse({}, status_code=404)
    now = time.monotonic()
    for turn, grant in list(_preview_grants.items()):
        if grant.deadline <= now:
            del _preview_grants[turn]
    grant = _preview_grants.get(conversation)
    if request.method == "POST":
        if grant or len(_preview_grants) >= 64:
            return JSONResponse({}, status_code=409)
        _preview_grants[conversation] = PreviewGrant(user, now + _PREVIEW_TTL)
        return JSONResponse({})
    if not grant or grant.user != user:
        return JSONResponse({}, status_code=404)
    del _preview_grants[conversation]
    if not grant.attempted:
        return JSONResponse({"attempted": False, "previews": []})
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
            async with session.get(
                f"{_PREVIEW_PUBLISHER}/previews/{conversation}", allow_redirects=False,
                headers={"Authorization": f"Bearer {_PREVIEW_TOKEN}"},
            ) as response:
                response.raise_for_status()
                return JSONResponse({"attempted": True, "previews": await response.json()})
    except (aiohttp.ClientError, TimeoutError):
        return JSONResponse({}, status_code=503)


@tool()
async def publish_preview(ctx: Context, paths: list[str]) -> str:
    """Publish a static browser app for 24 hours. Pass the full paths of index.html
    and every relative asset directly under /work/exports. Use at most 64 files
    and 8 MiB total. Only available in authorized Instagram turns."""
    conversation, user = caller(ctx)
    grant = _preview_grants.get(conversation)
    if not grant or grant.user != user or grant.deadline <= time.monotonic():
        raise ToolError("Web preview publication is unavailable in this turn.")
    grant.attempted = True
    try:
        if not 1 <= len(paths) <= 64 or any(len(path) > 526 for path in paths):
            raise ValueError
        entries = archive_entries(paths)
        if not any(name == "index.html" for name, _ in entries):
            raise ValueError
    except ValueError as exc:
        raise ToolError("Provide unique paths under /work/exports, including /work/exports/index.html.") from exc
    if _preview_slot.locked():
        raise ToolError("Another preview is being published. Retry shortly.")
    async with _preview_slot:
        box, _ = await sandboxes.get(conversation, user)
        try:
            async with asyncio.timeout(55):
                exe = await box.container.exec(
                    cmd=["/usr/bin/timeout", "--kill-after=2", "45", "/usr/bin/python3",
                         "-I", "-c", _EXPORT_READER, "--preview", *paths],
                    stdout=True, stderr=False, workdir="/",
                )
                payload = bytearray()
                async with exe.start(detach=False) as stream:
                    while (message := await stream.read_out()) is not None:
                        if len(payload) + len(message.data) > _PREVIEW_LIMIT:
                            raise ValueError
                        payload.extend(message.data)
                    info = await exe.inspect()
                    if info.get("Running") or info.get("ExitCode") != 0 or not payload:
                        raise ValueError
                if _preview_grants.get(conversation) is not grant or grant.deadline <= time.monotonic():
                    raise ToolError("Authorization for this preview ended.")
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        f"{_PREVIEW_PUBLISHER}/previews/{conversation}", data=bytes(payload),
                        headers={"Authorization": f"Bearer {_PREVIEW_TOKEN}"},
                        allow_redirects=False,
                    ) as response:
                        if response.status == 507:
                            raise ToolError("The preview storage quota was reached.")
                        if response.status == 409:
                            raise ToolError("This turn already has a preview.")
                        if response.status == 400:
                            raise ValueError
                        if response.status != 200:
                            raise ToolError("The publisher could not confirm the preview.")
                        return json.dumps(await response.json())
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise ToolError(
                "Preview publication failed. Use stable regular files under /work/exports "
                "with simple relative paths, supported web asset types and at most 8 MiB total."
            ) from exc
        finally:
            box.used = time.monotonic()


@tool()
async def export_file(ctx: Context, paths: list[str] | None = None, path: str | None = None) -> str:
    """Publish all requested files from /work/exports in ONE call. Pass paths as a list: one file downloads directly and two or more download as one ZIP. Links are passwordless for 24 hours. Limits: 50 MiB per file and 100 MiB per turn. The legacy path argument accepts one file."""
    conversation, user = caller(ctx)
    if not _PUBLISHER or not _EXPORT_CONVERSATION.fullmatch(conversation):
        raise ToolError("File export is available in eligible Instagram requests.")
    try:
        if (paths is None) == (path is None):
            raise ValueError("Provide paths, or path for one file")
        sources = paths if paths is not None else [path]
        if not 1 <= len(sources) <= MAX_FILES:
            raise ValueError("Select between 1 and 100 files")
        for source in sources:
            basename = export_parts(source)[-1]
            if "\x00" in source or len(source.encode()) > 4096 or len(basename.encode()) > 200:
                raise ValueError("Export path is too long or contains an invalid character")
        if sum(len(source.encode()) for source in sources) > 48 * 1024:
            raise ValueError("Combined export paths are too long")
        bundle = len(sources) > 1
        if bundle:
            archive_entries(sources)
        filename = "files.zip" if bundle else basename
        limit = BUNDLE_LIMIT if bundle else EXPORT_LIMIT
    except ValueError as exc:
        raise ToolError(str(exc)) from exc

    if _export_slot.locked():
        raise ToolError("Another export is in progress. Retry shortly.")
    async with _export_slot:
        box, _ = await sandboxes.get(conversation, user)
        try:
            async with asyncio.timeout(80):
                exe = await box.container.exec(
                    cmd=["/usr/bin/timeout", "--kill-after=2", "45", "/usr/bin/python3",
                         "-I", "-c", _EXPORT_READER, *sources],
                    stdout=True, stderr=False, workdir="/",
                )
                valid_transfer = False
                async with exe.start(detach=False) as stream:
                    async def chunks():
                        nonlocal valid_transfer
                        count = 0
                        while (message := await stream.read_out()) is not None:
                            count += len(message.data)
                            if count > limit:
                                raise ValueError("Export exceeded the file size limit")
                            yield message.data
                        info = await exe.inspect()
                        if info.get("Running") or info.get("ExitCode") != 0 or not count:
                            raise ValueError("Export source was unavailable or changed during transfer")
                        valid_transfer = True

                    async with aiohttp.ClientSession() as session:
                        async with session.post(
                            f"{_PUBLISHER}/exports/{conversation}", data=chunks(),
                            headers={"X-Export-Name": quote(filename, safe=""),
                                     "X-Export-Bundle": "1" if bundle else "0"},
                            allow_redirects=False,
                        ) as response:
                            if response.status == 507:
                                raise ToolError("The export storage quota was reached.")
                            if response.status == 503:
                                raise ToolError("The publisher is busy. Retry shortly.")
                            if response.status != 200 or not valid_transfer:
                                raise ToolError("The publisher could not confirm this export.")
                            return json.dumps(await response.json(), ensure_ascii=False)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise ToolError(
                "Export failed. Use stable, non-empty regular files under /work/exports "
                "without symlinks. Each file is limited to 50 MiB and the download to 100 MiB."
            ) from exc
        finally:
            box.used = time.monotonic()


@tool(destructive=True)
async def reset(ctx: Context) -> str:
    """Throw this chat's sandbox away; the next command starts a fresh one."""
    conversation, _ = caller(ctx)
    if await sandboxes.reset(conversation):
        return "Sandbox removed. The next command starts a fresh one."
    return "There was no sandbox for this chat; the next command starts a fresh one."


# --- HTTP app ----------------------------------------------------------------


def main() -> None:
    # MCPServer already configured the root logger (at WARNING, which keeps
    # the SDK quiet); one INFO line per tool call and lifecycle event is ours.
    log.setLevel(logging.INFO)
    # Requests come only from LibreChat, by container name. The Host
    # allowlist stops DNS rebinding; any Origin (i.e. any browser) is refused.
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[h.strip() for h in env("MCP_ALLOWED_HOSTS").split(",") if h.strip()],
        allowed_origins=[],
    )
    # Stateless: LibreChat opens a connection per call for a server whose
    # headers carry {{LIBRECHAT_BODY_*}} placeholders.
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, transport_security=security, host="0.0.0.0")

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        await sandboxes.start()
        reaper = asyncio.create_task(sandboxes.reap())
        try:
            # The mounted app's own lifespan doesn't run; start its session manager here.
            async with mcp.session_manager.run():
                yield
        finally:
            reaper.cancel()
            await sandboxes.stop()

    async def healthz(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    async def exports(request: Request) -> JSONResponse:
        conversation = request.path_params["conversation"]
        if not _PUBLISHER or not _EXPORT_CONVERSATION.fullmatch(conversation):
            return JSONResponse([], status_code=404)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
                async with session.get(f"{_PUBLISHER}/exports/{conversation}") as response:
                    response.raise_for_status()
                    return JSONResponse(await response.json())
        except (aiohttp.ClientError, TimeoutError):
            return JSONResponse([], status_code=503)

    uvicorn.run(
        Starlette(routes=[Route("/healthz", healthz), Route("/exports/{conversation}", exports),
                          Route("/preview-turns/{conversation}", preview_turn, methods=["POST", "DELETE"]),
                          Mount("/", app=app)], lifespan=lifespan),
        host="0.0.0.0",
        port=env_int("MCP_PORT", 8000),
        log_level="warning",
        server_header=False,
    )


if __name__ == "__main__":
    main()
