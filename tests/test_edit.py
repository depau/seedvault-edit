import io
import tarfile
from hashlib import sha256
from pathlib import Path

import pytest

from seedvault_edit import archive, crypto
from seedvault_edit.repo import DAY, Backup
from seedvault_edit.snapshot_pb2 import Snapshot

MNEMONIC = "abandon " * 11 + "about"
KEY = crypto.stream_key(MNEMONIC)
PKG = "org.example"
LONG = f"apps/{PKG}/f/" + "long_directory_name/" * 6 + "è.txt"


def test_stream_key_matches_known_answer():
    # from Seednaut, an independent implementation
    expected = "2a29074601b911d8141dc32b3319d1480b20d0ec5dc72c81acb2c1297b33522a"
    assert KEY.hex() == expected


FIRST = crypto.SEGMENT - crypto.HEADER - crypto.TAG
NEXT = crypto.SEGMENT - crypto.TAG


@pytest.mark.parametrize("size", [0, 1, FIRST - 1, FIRST, FIRST + 1, FIRST + NEXT, FIRST + NEXT + 1])
def test_encryption_round_trip_at_segment_boundaries(size):
    plain = bytes(size)
    data = crypto.encrypt(KEY, plain)
    assert crypto.decrypt(KEY, data) == plain
    with pytest.raises(crypto.DecryptError):
        crypto.decrypt(KEY, data[:-1])


def test_decrypt_rejects_missing_last_segment():
    data = crypto.encrypt(KEY, bytes(FIRST + 5))
    with pytest.raises(crypto.DecryptError):
        crypto.decrypt(KEY, data[: crypto.SEGMENT])


def make_archive(files: dict[str, bytes]) -> io.BytesIO:
    out = io.BytesIO()
    for name, content in files.items():
        info = tarfile.TarInfo(name)
        info.size, info.mode = len(content), 0o600
        out.write(info.tobuf(tarfile.PAX_FORMAT) + content + bytes(-len(content) % 512))
    return out


def read_archive(data: io.BytesIO) -> dict[str, bytes]:
    data.seek(0)
    with tarfile.open(fileobj=data) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}


FILES = {
    f"apps/{PKG}/_manifest": b"1\norg.example\n",
    LONG: b"long",
    f"apps/{PKG}/sp/main.xml": b"<map/>" * 200,
    f"apps/{PKG}/f/empty": b"",
}


@pytest.fixture
def unpacked(tmp_path):
    original = make_archive(FILES)
    archive.unpack(original, tmp_path / "files")
    return original, tmp_path / "files"


def test_repack_without_changes_is_identical(unpacked):
    original, tree = unpacked
    out = io.BytesIO()
    assert archive.repack(original, tree, PKG, out) == []
    assert out.getvalue() == original.getvalue()


def test_repack_changes_adds_and_removes(unpacked):
    original, tree = unpacked
    (tree / LONG).write_bytes(b"longer content")
    (tree / f"apps/{PKG}/sp/main.xml").write_bytes(b"")
    (tree / f"apps/{PKG}/sp/new.xml").write_bytes(b"new")
    (tree / f"apps/{PKG}/f/empty").unlink()
    out = io.BytesIO()
    archive.repack(original, tree, PKG, out)
    assert read_archive(out) == {
        f"apps/{PKG}/_manifest": b"1\norg.example\n",
        LONG: b"longer content",
        f"apps/{PKG}/sp/main.xml": b"",
        f"apps/{PKG}/sp/new.xml": b"new",
    }


@pytest.mark.parametrize("name", ["f/short.txt", "f/" + "x" * 90 + "/" + "y" * 101, "f/è.txt"])
def test_android_finds_metadata_in_first_header(unpacked, name):
    """Android reads mode and size from the first header block, and only size from PAX records."""
    original, tree = unpacked
    path = tree / f"apps/{PKG}/{name}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"z" * 1234)
    out = io.BytesIO()
    archive.repack(original, tree, PKG, out)
    with tarfile.open(fileobj=io.BytesIO(out.getvalue())) as tar:
        member = tar.getmember(f"apps/{PKG}/{name}")
    block = out.getvalue()[member.offset :]
    assert int(block[100:107], 8) == 0o660
    if block[156:157] == b"x":
        assert member.pax_headers == {"size": "1234", "path": f"apps/{PKG}/{name}"}
    else:
        assert int(block[124:135], 8) == 1234


def test_repack_rejects_manifest_changes_and_foreign_files(unpacked):
    original, tree = unpacked
    (tree / "apps/org.other/sp").mkdir(parents=True)
    (tree / "apps/org.other/sp/x.xml").write_bytes(b"x")
    with pytest.raises(ValueError, match="org.other"):
        archive.repack(original, tree, PKG, io.BytesIO())
    (tree / f"apps/{PKG}/_manifest").write_bytes(b"2")
    with pytest.raises(ValueError, match="must stay"):
        archive.repack(original, tree, PKG, io.BytesIO())


def add_snapshot(root: Path, token: int, apps: dict[str, bytes]) -> None:
    """Store a snapshot the way Seedvault does, reusing blobs of known chunks."""
    repo = root / ("ab" * 32)
    known = {}
    for file in repo.glob("*.snapshot"):
        content = crypto.decode(KEY, file.read_bytes(), file.stem)
        known.update(Snapshot.FromString(content).blobs)
    snapshot = Snapshot(version=2, token=token, name="Phone", user="Me", d2d=True)
    for package, data in apps.items():
        chunk = sha256(data)
        snapshot.apps[package].chunkIds.append(chunk.digest())
        blob = snapshot.blobs[chunk.hexdigest()]
        if chunk.hexdigest() in known:
            blob.CopyFrom(known[chunk.hexdigest()])
            continue
        encoded = crypto.encode(KEY, data, pad=True)
        blob.id, blob.length = sha256(encoded).digest(), len(encoded)
        path = repo / blob.id.hex()[:2] / blob.id.hex()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encoded)
    encoded = crypto.encode(KEY, snapshot.SerializeToString(), pad=False)
    (repo / f"{sha256(encoded).hexdigest()}.snapshot").write_bytes(encoded)


NOW = 1_797_000_000_000


@pytest.fixture
def with_edit(tmp_path):
    root, out = tmp_path / "backup", tmp_path / "out"
    add_snapshot(root, NOW, {"@pm@": b"metadata", PKG: b"old", "org.other": b"other"})
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    backup = Backup(root, KEY)
    source = backup.latest_with(PKG)
    backup.create_edited(source, PKG, io.BytesIO(b"edited"), "My label", out)
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    for file in out.rglob("*"):
        if file.is_file():
            target = root / file.relative_to(out)
            assert not target.exists()
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(file.read_bytes())
    return root, set(before)


def test_edited_snapshot_has_one_app(with_edit):
    root, _ = with_edit
    backup = Backup(root, KEY)
    edited = backup.snapshots[-1]
    assert (edited.edited, edited.label) == (True, f"My label - {PKG}")
    assert set(edited.data.apps) == {"@pm@", PKG}
    assert b"".join(backup.app_data(edited, PKG)) == b"edited"
    assert b"".join(backup.app_data(edited, "@pm@")) == b"metadata"
    assert backup.latest_with(PKG).token == NOW


def test_edited_snapshots_are_older_than_others_on_the_same_day(with_edit, tmp_path):
    root, _ = with_edit
    add_snapshot(root, NOW + 5 * DAY, {"@pm@": b"metadata", PKG: b"new"})
    backup = Backup(root, KEY)
    source = backup.latest_with(PKG)
    second = backup.create_edited(source, PKG, io.BytesIO(b"x"), "Second", tmp_path / "out2")
    first = next(s for s in backup.snapshots if s.edited)
    assert first.token != second.token
    for edited in first, second:
        assert NOW // DAY * DAY <= edited.token < NOW


def test_no_token_left_on_the_oldest_day(tmp_path):
    root = tmp_path / "backup"
    add_snapshot(root, NOW // DAY * DAY, {"@pm@": b"metadata", PKG: b"old"})
    backup = Backup(root, KEY)
    with pytest.raises(ValueError, match="midnight"):
        backup.create_edited(
            backup.latest_with(PKG), PKG, io.BytesIO(b"x"), "Label", tmp_path / "out"
        )


def remove_edited(root: Path) -> None:
    backup = Backup(root, KEY)
    for path in backup.removable_files(next(s for s in backup.snapshots if s.edited)):
        (root / path).unlink()


def test_removal_restores_the_original_backup(with_edit):
    root, before = with_edit
    remove_edited(root)
    assert {p for p in root.rglob("*") if p.is_file()} == before


def test_removal_keeps_blobs_reused_by_a_later_backup(with_edit):
    root, _ = with_edit
    add_snapshot(root, NOW + 1, {"@pm@": b"metadata 2", PKG: b"edited"})
    remove_edited(root)
    backup = Backup(root, KEY)
    assert b"".join(backup.app_data(backup.latest_with(PKG), PKG)) == b"edited"


def test_normal_snapshots_are_never_removable(with_edit):
    backup = Backup(with_edit[0], KEY)
    with pytest.raises(ValueError, match="not an edited"):
        backup.removable_files(backup.by_token(NOW))


def test_wrong_recovery_code(with_edit):
    backup = Backup(with_edit[0], crypto.stream_key("zoo " * 11 + "wrong"))
    assert backup.snapshots == []
    assert len(backup.undecryptable) == 2
