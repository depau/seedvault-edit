"""Read-only access to a backup folder, and building of edited snapshots next to it."""

import re
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from . import crypto
from .snapshot_pb2 import Snapshot

METADATA_PACKAGE = "@pm@"
CHUNK = 4 << 20  # Seedvault loads whole blobs into memory; its own are at most 7.5 MiB

# Stored in androidIncremental, which Seedvault doesn't use
EDITED_MARK = "seedvault-edit"

DAY = 24 * 60 * 60 * 1000

_REPO_DIR = re.compile(r"[a-f0-9]{64}")
_SNAPSHOT_FILE = re.compile(r"([a-f0-9]{64})\.snapshot")


@dataclass(frozen=True)
class StoredSnapshot:
    repo: Path
    hash: str
    data: Snapshot

    @property
    def token(self) -> int:
        return self.data.token

    @property
    def edited(self) -> bool:
        return self.data.androidIncremental == EDITED_MARK

    @property
    def label(self) -> str:
        return f"{self.data.name} - {self.data.user}"


class Backup:
    def __init__(self, root: Path, key: bytes):
        self.key = key
        self.undecryptable: list[Path] = []
        self.snapshots: list[StoredSnapshot] = []
        dirs = [root] if _REPO_DIR.fullmatch(root.name) else sorted(root.iterdir())
        for repo in dirs:
            if not (_REPO_DIR.fullmatch(repo.name) and repo.is_dir()):
                continue
            for file in sorted(repo.iterdir()):
                if not (match := _SNAPSHOT_FILE.fullmatch(file.name)):
                    continue
                try:
                    content = crypto.decode(key, file.read_bytes(), match[1])
                except crypto.DecryptError:
                    self.undecryptable.append(file)
                    continue
                self.snapshots.append(StoredSnapshot(repo, match[1], Snapshot.FromString(content)))
        self.snapshots.sort(key=lambda s: s.token, reverse=True)

    def by_token(self, token: int) -> StoredSnapshot:
        matches = [s for s in self.snapshots if s.token == token]
        if len(matches) != 1:
            raise ValueError(f"{len(matches)} snapshots with token {token:x}")
        return matches[0]

    def latest_with(self, package: str) -> StoredSnapshot:
        for snapshot in self.snapshots:
            if package in snapshot.data.apps and snapshot.data.apps[package].chunkIds:
                return snapshot
        raise ValueError(f"no snapshot contains data of {package}")

    def app_data(self, snapshot: StoredSnapshot, package: str) -> Iterator[bytes]:
        for chunk_id in snapshot.data.apps[package].chunkIds:
            blob = snapshot.data.blobs[chunk_id.hex()].id.hex()
            content = crypto.decode(
                self.key, (snapshot.repo / blob[:2] / blob).read_bytes(), blob
            )
            if sha256(content).digest() != chunk_id:
                raise ValueError(f"{blob}: content does not match its chunk ID")
            yield content

    def _edited_token(self, repo: Path) -> int:
        """Find a token that can't affect which backups Seedvault keeps.

        A token is a creation time in ms. Seedvault bases the next backup on the latest snapshot,
        and keeps the latest one of each of some days and weeks, but at least three. So use a time
        before the oldest normal snapshot, but on its day (in UTC): others always come first.

        The time is random, because Seedvault keeps a copy of removed snapshots on the device and
        would restore from that if a new one had the same token.
        """
        oldest = min(s.token for s in self.snapshots if s.repo == repo and not s.edited)
        if oldest % DAY == 0:
            raise ValueError("the oldest snapshot is from midnight, there is no token before it")
        return oldest - 1 - secrets.randbelow(oldest % DAY)

    def create_edited(
        self, source: StoredSnapshot, package: str, data: BinaryIO, label: str, out: Path
    ) -> StoredSnapshot:
        """Write a snapshot with only the given data of the given package.

        Only the new files are written, to a new directory with the layout of the backup folder.
        """
        src = source.data
        new = Snapshot(
            version=crypto.VERSION,
            token=self._edited_token(source.repo),
            name=label,
            user=package,
            androidId=src.androidId,
            sdkInt=src.sdkInt,
            androidIncremental=EDITED_MARK,
            d2d=src.d2d,
        )
        # Android refuses to restore an app without the package manager's metadata
        metadata = new.apps[METADATA_PACKAGE]
        metadata.CopyFrom(src.apps[METADATA_PACKAGE])
        for chunk_id in metadata.chunkIds:
            new.blobs[chunk_id.hex()].CopyFrom(src.blobs[chunk_id.hex()])

        app = new.apps[package]
        app.CopyFrom(src.apps[package])
        app.ClearField("apk")
        app.ClearField("chunkIds")
        app.size = 0

        repo = out / source.repo.name
        repo.mkdir(parents=True)
        while chunk := data.read(CHUNK):
            chunk_id = sha256(chunk)
            app.chunkIds.append(chunk_id.digest())
            app.size += len(chunk)
            if chunk_id.hexdigest() in new.blobs:
                continue
            encoded = crypto.encode(self.key, chunk, pad=True)
            blob_id = sha256(encoded)
            path = repo / blob_id.hexdigest()[:2] / blob_id.hexdigest()
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(encoded)
            blob = new.blobs[chunk_id.hexdigest()]
            blob.id = blob_id.digest()
            blob.length = len(encoded)
            blob.uncompressedLength = len(chunk)

        encoded = crypto.encode(self.key, new.SerializeToString(), pad=False)
        name = sha256(encoded).hexdigest()
        (repo / f"{name}.snapshot").write_bytes(encoded)
        return StoredSnapshot(repo, name, new)

    def removable_files(self, snapshot: StoredSnapshot) -> list[Path]:
        """Files that nothing but the given edited snapshot needs, relative to the backup folder.

        A later normal backup may have reused the snapshot's blobs, so those can't just go.
        """
        if not snapshot.edited:
            raise ValueError(f"{snapshot.token:x} is not an edited snapshot")
        # an unreadable snapshot may need the blobs too
        if any(f.parent == snapshot.repo for f in self.undecryptable):
            raise ValueError("can't tell what is unused: some snapshots can't be decrypted")
        needed = {
            blob.id
            for other in self.snapshots
            if other.repo == snapshot.repo and other.hash != snapshot.hash
            for blob in other.data.blobs.values()
        }
        repo = Path(snapshot.repo.name)
        blobs = {b.id.hex() for b in snapshot.data.blobs.values() if b.id not in needed}
        return [repo / f"{snapshot.hash}.snapshot"] + [repo / b[:2] / b for b in sorted(blobs)]
