"""Copy the decisions and the log to another file, or put a copy back.

python -m bellhaven.backup                    copy to bellhaven.db-<time>
python -m bellhaven.backup FILE               copy to FILE
python -m bellhaven.backup --restore FILE     put FILE back, after copying the current one
"""

import argparse
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from bellhaven import lock
from bellhaven.config import database
from bellhaven.store import VERSION, Store


def _stamp() -> str:
    return f"{datetime.now(UTC):%Y%m%d%H%M%S%f}"


def check(path: Path) -> None:
    """Refuse a file that is not a sound copy of this tool's database."""
    if not path.is_file():
        raise SystemExit(f"{path} does not exist.")
    try:
        with closing(sqlite3.connect(path)) as db:
            sound = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            version = db.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.DatabaseError:
        sound, tables, version = False, set(), 0
    if not sound or "proposals" not in tables:
        raise SystemExit(f"{path} is not a sound copy of the review database.")
    if version > VERSION:
        raise SystemExit(f"{path} was written by a newer version of this tool.")


def restore(source: Path, target: Path) -> Path | None:
    """Put a copy back. Returns where the replaced database was kept."""
    check(source)
    # Neither the page nor a run may be using the file while it is replaced.
    locks = [lock.hold(f"{target}.lock"), lock.hold(f"{target}.run.lock")]
    try:
        if not all(locks):
            raise SystemExit("Close the review page and wait for any run to finish first.")
        kept = None
        if target.exists():
            kept = target.with_name(f"{target.name}-replaced-{_stamp()}")
            try:
                with closing(sqlite3.connect(target)) as db, closing(sqlite3.connect(kept)) as copy:
                    db.backup(copy)
            except sqlite3.DatabaseError:
                # Too damaged to copy properly, which is when a restore is needed most. Keep the file as it is.
                kept.unlink(missing_ok=True)
                os.replace(target, kept)
        # Unfinished work of the old database must not be played back onto the restored one.
        for leftover in ("-journal", "-wal", "-shm"):
            target.with_name(target.name + leftover).unlink(missing_ok=True)
        fresh = target.with_name(f"{target.name}-restoring")
        shutil.copyfile(source, fresh)
        os.replace(fresh, target)
        return kept
    finally:
        for held in locks:
            if held:
                held.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bellhaven.backup", description="Copy the review database, or put a copy back."
    )
    parser.add_argument("file", nargs="?", type=Path)
    parser.add_argument("--restore", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    current = Path(database())
    if args.restore:
        if not args.file:
            parser.error("--restore needs the file to put back")
        kept = restore(args.file, current)
        print(f"Restored {args.file} to {current}." + (f" The replaced one is {kept}." if kept else ""))
        return 0
    if not current.exists():
        raise SystemExit(f"{current} does not exist yet, so there is nothing to copy.")
    target = args.file or current.with_name(f"{current.name}-{_stamp()}")
    Store(current).backup(target)
    check(target)
    print(f"Copied {current} to {target}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
