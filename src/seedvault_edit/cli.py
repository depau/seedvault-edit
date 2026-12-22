import argparse
import getpass
import json
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import archive, crypto
from .repo import METADATA_PACKAGE, Backup, StoredSnapshot
from .snapshot_pb2 import Snapshot

# contents of the working directory
SOURCE = "source.json"
FILES = "files"
KEY_VALUE_DB = "data.db"


def _token(text: str) -> int:
    return int(text, 16)


def _read_mnemonic() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("Recovery code (hidden): ")
    return sys.stdin.readline()


def _describe(snapshot: StoredSnapshot) -> str:
    when = "edited" if snapshot.edited else f"{datetime.fromtimestamp(snapshot.token / 1000):%F %T}"
    return f"{snapshot.token:x}  {when}  {snapshot.label}"


def cmd_list(backup: Backup, args: argparse.Namespace) -> None:
    if args.token is None:
        for snapshot in backup.snapshots:
            print(_describe(snapshot))
        return
    for package, app in sorted(backup.by_token(args.token).data.apps.items()):
        if app.chunkIds:
            print(f"{Snapshot.BackupType.Name(app.type):4}  {app.size:>12}  {package}  {app.name}")


def cmd_extract(backup: Backup, args: argparse.Namespace) -> None:
    if args.package == METADATA_PACKAGE:
        raise ValueError(f"{METADATA_PACKAGE} is not an app")
    if args.token is None:
        snapshot = backup.latest_with(args.package)
    else:
        snapshot = backup.by_token(args.token)
    if args.package not in snapshot.data.apps:
        raise ValueError(f"no {args.package} in snapshot {snapshot.token:x}")
    args.workdir.mkdir()
    if snapshot.data.apps[args.package].type == Snapshot.KV:
        with (args.workdir / KEY_VALUE_DB).open("wb") as db:
            db.writelines(backup.app_data(snapshot, args.package))
        edit = args.workdir / KEY_VALUE_DB
    else:
        with tempfile.TemporaryFile() as tar:
            tar.writelines(backup.app_data(snapshot, args.package))
            archive.unpack(tar, args.workdir / FILES)
        edit = args.workdir / FILES
    source = {"package": args.package, "snapshot": snapshot.hash}
    (args.workdir / SOURCE).write_text(json.dumps(source, indent=2) + "\n")
    print(f"From {_describe(snapshot)}\nEdit {edit}")


def _check_db(path: Path) -> None:
    if path.with_name(path.name + "-wal").exists():
        raise ValueError(f"{path} is still open in another program")
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError(f"{path} is damaged")
        db.execute("SELECT key, value FROM kv_entry LIMIT 1")


def cmd_create(backup: Backup, args: argparse.Namespace) -> None:
    source = json.loads((args.workdir / SOURCE).read_text())
    package = source["package"]
    snapshot = next((s for s in backup.snapshots if s.hash == source["snapshot"]), None)
    if snapshot is None:
        raise ValueError("the snapshot this data came from is gone, extract again")
    if args.out.exists():
        raise ValueError(f"{args.out} already exists")
    with tempfile.TemporaryFile() as data:
        if snapshot.data.apps[package].type == Snapshot.KV:
            _check_db(args.workdir / KEY_VALUE_DB)
            with (args.workdir / KEY_VALUE_DB).open("rb") as db:
                shutil.copyfileobj(db, data)
        else:
            with tempfile.TemporaryFile() as original:
                original.writelines(backup.app_data(snapshot, package))
                for change in archive.repack(original, args.workdir / FILES, package, data):
                    print(change)
        data.seek(0)
        created = backup.create_edited(snapshot, package, data, args.label, args.out)
    print(f"Created {_describe(created)}")
    for file in sorted(args.out.rglob("*")):
        if file.is_file():
            print(f"  {file.relative_to(args.out)}")
    print("After copying these into the backup folder, restore only this app with:")
    print(f"  adb shell bmgr restore {created.token:x} {package}")


def cmd_removable(backup: Backup, args: argparse.Namespace) -> None:
    for path in backup.removable_files(backup.by_token(args.token)):
        print(path)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="seedvault-edit",
        description="Edit the data of a single app inside a Seedvault backup. The backup folder "
        "is only read; new files go to a separate directory. The recovery code is asked for, or "
        "read from standard input.",
    )
    commands = parser.add_subparsers(required=True)

    def command(run, help: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(run.__name__.removeprefix("cmd_"), help=help, description=help)
        sub.set_defaults(run=run)
        sub.add_argument("backup", type=Path, help="copy of the .SeedVaultAndroidBackup folder")
        return sub

    sub = command(cmd_list, "list the snapshots, or the apps with data in one of them")
    sub.add_argument("token", type=_token, nargs="?")
    sub = command(cmd_extract, "unpack the data of an app into a new directory for editing")
    sub.add_argument("package")
    sub.add_argument("workdir", type=Path)
    sub.add_argument("--token", type=_token, help="default: latest snapshot with data of the app")
    sub = command(cmd_create, "create a snapshot of only that app from the edited directory")
    sub.add_argument("workdir", type=Path)
    sub.add_argument("out", type=Path, help="new directory for the files to add to the backup")
    sub.add_argument("--label", required=True, help="name of the snapshot in the restore list")
    sub = command(cmd_removable, "list the files that only an edited snapshot needs")
    sub.add_argument("token", type=_token)

    args = parser.parse_args()
    try:
        backup = Backup(args.backup, crypto.stream_key(_read_mnemonic()))
        for file in backup.undecryptable:
            print(f"warning: can't decrypt {file}", file=sys.stderr)
        args.run(backup, args)
    except (OSError, ValueError, crypto.DecryptError, sqlite3.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0
