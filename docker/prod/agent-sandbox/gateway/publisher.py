"""Private publisher for completed Instagram sandbox exports."""
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import time
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, unquote

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from export_reader import BUNDLE_LIMIT, LIMIT

ROOT = Path("/exports")
TOTAL = 1024 ** 3
PER_CONVERSATION = BUNDLE_LIMIT
CONVERSATION = re.compile(r"igout_[A-Za-z0-9_-]{20,32}")
EXPORT_ID = re.compile(r"[0-9a-f]{32}")
SHARE_HASH = re.compile(r"[A-Za-z0-9_-]{8}")
PUBLIC = os.environ.get("FILEBROWSER_PUBLIC_URL", "").rstrip("/")
log = logging.getLogger("publisher")


def clean_name(name):
    name = re.sub(r"^[. ]+", "", unicodedata.normalize("NFC", name).strip())
    name = "".join(char if char.isalnum() or char in " ._()-" else "_" for char in name)
    if not name or len(name.encode()) > 200:
        raise ValueError("Use a filename between 1 and 200 UTF-8 bytes")
    return name


def metadata(record):
    shared = record["share"]["hash"]
    return {
        "filename": record["name"],
        "bytes": record["size"],
        "sha256": record["digest"],
        "download_url": f"{PUBLIC}/api/public/dl/{shared}/{quote(record['name'], safe='')}",
        "share_url": f"{PUBLIC}/share/{shared}",
        "expires_at": datetime.fromtimestamp(record["share"]["expire"], UTC).isoformat(),
    }


class Publisher:
    def __init__(self):
        self.internal = os.environ["FILEBROWSER_INTERNAL_URL"].rstrip("/")
        self.credentials = {
            "username": os.environ["FILEBROWSER_USERNAME"],
            "password": os.environ["FILEBROWSER_PASSWORD"],
        }
        self.jwt = ""
        self.lock = asyncio.Lock()
        self.records = {}

    async def lifetime(self, _app):
        for path in ROOT.iterdir():
            if re.fullmatch(r"\.upload-[A-Za-z0-9_]+", path.name) and path.is_file():
                path.unlink()
            manifest = path / ".export.json"
            if EXPORT_ID.fullmatch(path.name) and path.is_dir() and not path.is_symlink():
                if not manifest.exists():
                    # A crash before writing the pending manifest can leave an empty directory.
                    (path / ".manifest.tmp").unlink(missing_ok=True)
                    if not any(path.iterdir()):
                        path.rmdir()
                    continue
                self.records[path.name] = json.loads(manifest.read_text())
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            self.session = session
            task = asyncio.create_task(self.sweep())
            try:
                yield
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def filebrowser(self, method, path, **kwargs):
        for _ in range(2):
            if not self.jwt:
                async with self.session.post(self.internal + "/api/login", json=self.credentials,
                                             allow_redirects=False) as response:
                    if response.status != 200:
                        raise RuntimeError("File Browser login failed")
                    self.jwt = await response.text()
            async with self.session.request(method, self.internal + path,
                                            headers={"X-Auth": self.jwt},
                                            allow_redirects=False, **kwargs) as response:
                if response.status == 401:
                    self.jwt = ""
                    continue
                if method == "DELETE" and response.status in {200, 204, 404}:
                    return None
                if response.status != 200:
                    raise RuntimeError(f"File Browser {method} returned {response.status}")
                return await response.json()
        raise RuntimeError("File Browser authentication failed")

    def save(self, export_id, record):
        folder = ROOT / export_id
        temporary = folder / ".manifest.tmp"
        temporary.write_text(json.dumps(record))
        temporary.replace(folder / ".export.json")
        self.records[export_id] = record

    @staticmethod
    def share_path(export_id, record):
        return f"/api/share/{export_id}/{quote(record['name'], safe='')}"

    async def share(self, export_id, record):
        path = self.share_path(export_id, record)
        # Recover a share made just before a connection failure or restart.
        links = await self.filebrowser("GET", path)
        share = next((item for item in links if item["expire"] > time.time()
                      and not item["hasPassword"]), None)
        if share is None:
            share = await self.filebrowser("POST", path,
                                           json={"password": "", "expires": "24", "unit": "hours"})
        if not SHARE_HASH.fullmatch(share["hash"]) or share["expire"] <= time.time():
            raise RuntimeError("Invalid share returned by File Browser")
        record = {**record, "share": {"hash": share["hash"], "expire": share["expire"]}}
        self.save(export_id, record)
        return metadata(record)

    async def sweep(self):
        while True:
            async with self.lock:
                for export_id, record in list(self.records.items()):
                    expiry = record.get("share", {}).get("expire", record["created"] + 300)
                    if expiry > time.time():
                        continue
                    folder = ROOT / export_id
                    # First remove the bytes. If File Browser is unavailable, the
                    # manifest remains so revocation can be retried later.
                    (folder / clean_name(record["name"])).unlink(missing_ok=True)
                    try:
                        if "share" in record:
                            hashes = [record["share"]["hash"]]
                        else:
                            links = await self.filebrowser("GET", self.share_path(export_id, record))
                            hashes = [link["hash"] for link in links]
                        for share_hash in hashes:
                            if SHARE_HASH.fullmatch(share_hash):
                                await self.filebrowser("DELETE", "/api/share/" + share_hash)
                    except (ClientError, TimeoutError, RuntimeError, ValueError):
                        log.warning("Could not revoke expired export %s", export_id)
                        continue
                    (folder / ".manifest.tmp").unlink(missing_ok=True)
                    (folder / ".export.json").unlink()
                    self.records.pop(export_id)
                    try:
                        folder.rmdir()
                    except OSError:
                        log.warning("Export directory %s contains other files", export_id)
            await asyncio.sleep(60)

    async def publish(self, request):
        conversation = request.match_info["conversation"]
        if not CONVERSATION.fullmatch(conversation):
            raise web.HTTPNotFound()
        try:
            name = clean_name(unquote(request.headers["X-Export-Name"], errors="strict"))
        except (KeyError, ValueError):
            raise web.HTTPBadRequest(text="Invalid export filename") from None
        if self.lock.locked():
            raise web.HTTPServiceUnavailable(text="Publisher busy. Retry export.")
        limit = BUNDLE_LIMIT if request.headers.get("X-Export-Bundle") == "1" else LIMIT
        async with self.lock:
            return await self.receive(request, conversation, name, limit)

    async def receive(self, request, conversation, name, limit):
        size = 0
        digest = hashlib.sha256()
        total = sum(record["size"] for record in self.records.values())
        used = sum(record["size"] for record in self.records.values()
                   if record["conversation"] == conversation)
        with tempfile.NamedTemporaryFile(dir=ROOT, prefix=".upload-") as stream:
            try:
                async with asyncio.timeout(55):
                    async for chunk in request.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > limit:
                            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=size)
                        stream.write(chunk)
                        digest.update(chunk)
            except (ClientError, ConnectionError, TimeoutError):
                raise web.HTTPBadRequest(text="Incomplete transfer") from None
            if not size:
                raise web.HTTPBadRequest(text="Export is empty")
            checksum = digest.hexdigest()
            for export_id, record in self.records.items():
                if (record["conversation"], record["name"], record["digest"]) != (conversation, name, checksum):
                    continue
                if (ROOT / export_id / name).is_file():
                    if "share" not in record or record["share"]["expire"] > time.time():
                        return web.json_response(await self.share(export_id, record))
            if total + size > TOTAL or used + size > PER_CONVERSATION or len(self.records) >= 4096:
                raise web.HTTPInsufficientStorage(text="Export storage quota reached")
            export_id = secrets.token_hex(16)
            folder = ROOT / export_id
            folder.mkdir(mode=0o750)
            record = {"conversation": conversation, "name": name, "size": size,
                      "digest": checksum, "created": time.time()}
            self.save(export_id, record)
            stream.flush()
            os.fsync(stream.fileno())
            # Keep the temporary name until its context exits, including on errors.
            os.link(stream.name, folder / name)
            return web.json_response(await self.share(export_id, record))

    async def lookup(self, request):
        conversation = request.match_info["conversation"]
        if not CONVERSATION.fullmatch(conversation):
            raise web.HTTPNotFound()
        return web.json_response([metadata(record) for record in self.records.values()
                                  if record["conversation"] == conversation and "share" in record
                                  and record["share"]["expire"] > time.time()])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    publisher = Publisher()
    app = web.Application()
    app.cleanup_ctx.append(publisher.lifetime)
    app.router.add_post("/exports/{conversation}", publisher.publish)
    app.router.add_get("/exports/{conversation}", publisher.lookup)
    web.run_app(app, host=os.environ["PUBLISHER_BIND"], port=8080, access_log=None)
