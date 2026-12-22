"""Unpacking and lossless editing of Android's full backup archives."""

import copy
import shutil
import tarfile
import time
from pathlib import Path
from typing import BinaryIO

# Written by Android, checked on restore: version and signature of the app
MANIFEST = "_manifest"


def _open(archive: BinaryIO) -> tarfile.TarFile:
    archive.seek(0)
    return tarfile.open(fileobj=archive, mode="r:", encoding="utf-8", errors="surrogateescape")


def unpack(archive: BinaryIO, target: Path) -> None:
    target.mkdir()
    with _open(archive) as tar:
        for member in tar:
            if member.isfile() or member.isdir():
                # the app chose modes and owners for Android, they are kept in the archive only
                member.mode = None
                tar.extract(member, target, filter="data")


def _same(archive: BinaryIO, member: tarfile.TarInfo, file: Path) -> bool:
    """Compare contents of the same size."""
    archive.seek(member.offset_data)
    with file.open("rb") as f:
        while block := f.read(1 << 20):
            if archive.read(len(block)) != block:
                return False
    return True


def _header(info: tarfile.TarInfo) -> bytes:
    """Encode a header like Android does.

    For entries with a PAX header, Android takes mode, time and size from there and ignores the
    regular header that follows. tarfile leaves them out, so it can't write those entries.
    """
    info.pax_headers = {}
    try:
        info.name.encode("ascii")
        return info.tobuf(tarfile.USTAR_FORMAT)
    except ValueError:  # not ASCII, or too long
        pass
    records = b""
    for key, value in ("size", str(info.size)), ("path", info.name):
        record = f" {key}={value}\n".encode("utf-8", "surrogateescape")
        length = len(record)
        while length != len(record) + len(str(length)):
            length = len(record) + len(str(length))
        records += str(length).encode() + record
    pax = copy.copy(info)
    pax.name, pax.type, pax.size = "PaxHeader/entry", tarfile.XHDTYPE, len(records)
    entry = copy.copy(info)
    entry.name = "entry"
    padding = bytes(-len(records) % tarfile.BLOCKSIZE)
    return pax.tobuf(tarfile.USTAR_FORMAT) + records + padding + entry.tobuf(tarfile.USTAR_FORMAT)


def _add(out: BinaryIO, info: tarfile.TarInfo, file: Path) -> None:
    info.size = file.stat().st_size
    out.write(_header(info))
    with file.open("rb") as f:
        shutil.copyfileobj(f, out)
    out.write(bytes(-info.size % tarfile.BLOCKSIZE))


def _copy_range(src: BinaryIO, out: BinaryIO, start: int, end: int) -> None:
    src.seek(start)
    while start < end:
        block = src.read(min(1 << 20, end - start))
        out.write(block)
        start += len(block)


def repack(archive: BinaryIO, tree: Path, package: str, out: BinaryIO) -> list[str]:
    """Write the archive with the changes made to its unpacked tree, and describe them.

    Members that did not change are copied byte for byte.
    """
    changes = []
    prefix = f"apps/{package}/"
    with _open(archive) as tar:
        members = tar.getmembers()
    if not members or members[0].name != prefix + MANIFEST:
        raise ValueError("the backup does not start with the app's manifest")

    end = 0
    for member in members:
        start, end = member.offset, member.offset_data
        if member.isfile():
            end += member.size + -member.size % tarfile.BLOCKSIZE
        file = tree / member.name
        if member.isfile() and file.is_file():
            same = file.stat().st_size == member.size and _same(archive, member, file)
        else:
            same = file.is_dir() if member.isdir() else not member.isfile()
        if same:
            _copy_range(archive, out, start, end)
            continue
        if member.name == prefix + MANIFEST:
            raise ValueError(f"{MANIFEST} must stay as it is")
        if file.is_file():
            _add(out, copy.copy(member), file)
            changes.append(f"changed {member.name}")
        else:
            changes.append(f"removed {member.name}")

    known = {m.name for m in members}
    template = next((m for m in members[1:] if m.isfile()), members[0])
    for file in sorted(tree.rglob("*")):
        name = file.relative_to(tree).as_posix()
        if name in known or file.is_dir():
            continue
        # apps/<package>/<domain>/<path>, for example apps/org.example/sp/settings.xml
        if not name.startswith(prefix) or name.count("/") < 3 or not file.is_file():
            raise ValueError(f"{name}: not a file below {prefix}<domain>/")
        info = copy.copy(template)
        info.name, info.mode, info.mtime = name, 0o660, int(time.time())
        _add(out, info, file)
        changes.append(f"added {name}")

    _copy_range(archive, out, end, archive.seek(0, 2))
    return changes
