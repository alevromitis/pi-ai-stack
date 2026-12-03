"""Run inside the conversation's sandbox. Stdout carries file bytes only."""
import os
import stat
import sys
import unicodedata
from zipfile import ZIP_STORED, ZipFile, ZipInfo

ROOT = "/work/exports/"
LIMIT = 50 * 1024 ** 2
BUNDLE_LIMIT = 100 * 1024 ** 2
MAX_FILES = 100


def parts(path):
    if path.startswith(ROOT):
        path = path[len(ROOT):]
    elif path.startswith("exports/"):
        path = path[len("exports/"):]
    else:
        raise ValueError("Use a path under /work/exports")
    components = path.split("/")
    if len(components) > 32 or any(part in {"", ".", ".."} for part in components):
        raise ValueError("Invalid export path")
    return components


def copy(path, destination, budget):
    directories = ["work", "exports"]
    *parents, name = parts(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in directories + parents:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        # NONBLOCK keeps opening a FIFO from hanging before fstat rejects it.
        with os.fdopen(os.open(name, flags | os.O_NONBLOCK, dir_fd=directory), "rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= LIMIT:
                raise ValueError("Use a non-empty regular file no larger than 50 MiB")
            if before.st_size > budget:
                raise ValueError("Bundle exceeds 100 MiB")
            count = 0
            while chunk := source.read(65536):
                count += len(chunk)
                if count > LIMIT or count > before.st_size:
                    raise ValueError("File grew during export")
                destination.write(chunk)
            after = os.fstat(source.fileno())
            if (count, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns
            ):
                raise ValueError("File changed during export")
            return count
    finally:
        os.close(directory)


def archive_entries(paths):
    entries = {}
    for path in paths:
        components = parts(path)
        # Keep paths relative, and reject names that readers on other
        # platforms may interpret as separators, drives or aliases.
        if any(
            component[-1] in " ."
            or any(c in '\\:*?"<>|' or unicodedata.category(c) == "Cc" for c in component)
            or component.split(".")[0].upper() in {
                "CON", "PRN", "AUX", "NUL",
                *(f"COM{i}" for i in "123456789¹²³"),
                *(f"LPT{i}" for i in "123456789¹²³"),
            }
            for component in components
        ):
            raise ValueError("Use portable ZIP entry names")
        name = unicodedata.normalize("NFC", "/".join(components))
        key = tuple(component.casefold() for component in name.split("/"))
        if key in entries:
            raise ValueError("Each ZIP entry must have a unique path")
        entries[key] = (name, path)
    for key in entries:
        if any(key[:i] in entries for i in range(1, len(key))):
            raise ValueError("A ZIP entry cannot be both a directory and a file")
    return [entries[key] for key in sorted(entries)]


def export(paths, destination, *, preview=False):
    if len(paths) == 1 and not preview:
        copy(paths[0], destination, LIMIT)
        return
    if not (1 if preview else 2) <= len(paths) <= (64 if preview else MAX_FILES):
        raise ValueError("Invalid number of files")
    entries = archive_entries(paths)
    remaining = 8 * 1024 ** 2 if preview else BUNDLE_LIMIT
    # Stdout is a pipe. ZipFile writes data descriptors and the central
    # directory as it goes, without staging an archive in the sandbox.
    with ZipFile(destination, "w", compression=ZIP_STORED) as archive:
        for name, path in entries:
            with archive.open(ZipInfo(name), "w") as member:
                remaining -= copy(path, member, remaining)


if __name__ == "__main__":
    try:
        preview = sys.argv[1:2] == ["--preview"]
        export(sys.argv[2 if preview else 1:], sys.stdout.buffer, preview=preview)
        sys.stdout.buffer.flush()
    except (OSError, ValueError):
        sys.exit(1)
