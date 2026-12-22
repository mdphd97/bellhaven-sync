"""Remembers every proposal, what was decided about it, and a log of who did what."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from bellhaven.match import Proposal

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'applying', 'approved', 'rejected', 'failed', 'superseded')),
    payload TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS already_right (details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL
        CHECK (action IN ('approved', 'rejected', 'failed', 'reopened', 'run', 'run_failed')),
    detail TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT ''
);
CREATE TRIGGER IF NOT EXISTS log_no_edit BEFORE UPDATE ON log
    BEGIN SELECT RAISE(ABORT, 'the log can only be added to'); END;
CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log
    BEGIN SELECT RAISE(ABORT, 'the log can only be added to'); END;
"""

# Columns added since the first version, so that an existing database keeps working.
ADDED_COLUMNS = {
    "claimed_by": "TEXT NOT NULL DEFAULT ''",  # who pressed Approve, in case saving is cut off
    "applies": "INTEGER NOT NULL DEFAULT 1",  # for rejected items: did the last run still find this?
}

DAILY_RUN = "Daily run"
RESTART = "Review page restart"


class Changed(Exception):
    """The proposal is not the one the reviewer was looking at."""


@dataclass
class Row:
    id: int
    version: str  # changes whenever anything shown to the reviewer changes
    status: str
    proposal: Proposal
    result: str
    created_at: str
    decided_at: str


@dataclass
class LogEntry:
    id: int
    at: str
    actor: str
    action: str
    detail: str
    account_id: str  # the account created, or the one changed
    proposal: Proposal | None  # as it was when the decision was made


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _version(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _row(record: sqlite3.Row) -> Row:
    return Row(
        id=record["id"],
        version=_version(record["payload"]),
        status=record["status"],
        proposal=Proposal(**json.loads(record["payload"])),
        result=record["result"],
        created_at=record["created_at"],
        decided_at=record["decided_at"],
    )


class Store:
    def __init__(self, path: str | Path):
        self.path = path
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            existing = {r["name"] for r in db.execute("PRAGMA table_info(proposals)")}
            for name, kind in ADDED_COLUMNS.items():
                if name not in existing:
                    db.execute(f"ALTER TABLE proposals ADD COLUMN {name} {kind}")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def sync(self, proposals: list[Proposal], already_right: list[dict] | None = None) -> dict[str, int]:
        """Add new proposals, refresh waiting ones, and never reopen decided ones."""
        counts = {"new": 0, "waiting": 0, "reappeared": 0, "superseded": 0}
        with closing(self._connect()) as db, db:
            # Take the write lock before reading, so a decision made meanwhile waits instead of being overwritten.
            db.execute("BEGIN IMMEDIATE")
            known = {r["fingerprint"]: r["status"] for r in db.execute("SELECT fingerprint, status FROM proposals")}
            current = {p.fingerprint: json.dumps(asdict(p)) for p in proposals}
            for fingerprint, payload in current.items():
                status = known.get(fingerprint)
                if status is None:
                    db.execute(
                        "INSERT INTO proposals (fingerprint, payload, created_at) VALUES (?, ?, ?)",
                        (fingerprint, payload, _now()),
                    )
                    counts["new"] += 1
                elif status in ("pending", "failed", "superseded"):
                    db.execute(
                        "UPDATE proposals SET payload = ?, status = 'pending' WHERE fingerprint = ?",
                        (payload, fingerprint),
                    )
                    counts["waiting"] += 1
                elif status == "rejected":
                    db.execute("UPDATE proposals SET payload = ? WHERE fingerprint = ?", (payload, fingerprint))
                elif status == "approved":
                    counts["reappeared"] += 1
            for fingerprint, status in known.items():
                if status in ("pending", "failed") and fingerprint not in current:
                    db.execute(
                        "UPDATE proposals SET status = 'superseded', result = '' WHERE fingerprint = ?", (fingerprint,)
                    )
                    counts["superseded"] += 1
            db.executemany(
                "UPDATE proposals SET applies = ? WHERE fingerprint = ?", [(f in current, f) for f in known]
            )
            db.execute("DELETE FROM already_right")
            db.executemany("INSERT INTO already_right VALUES (?)", [(json.dumps(c),) for c in already_right or []])
        return counts

    def already_right(self) -> list[dict]:
        """Accounts the last run found nothing wrong with."""
        with closing(self._connect()) as db:
            return [json.loads(r["details"]) for r in db.execute("SELECT details FROM already_right")]

    def list(self, status: str | None = None) -> list[Row]:
        with closing(self._connect()) as db:
            records = db.execute("SELECT * FROM proposals WHERE ? IS NULL OR status = ? ORDER BY id", (status, status))
            return [_row(r) for r in records]

    def get(self, proposal_id: int) -> Row | None:
        with closing(self._connect()) as db:
            record = db.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return _row(record) if record else None

    def claim(self, proposal_id: int, actor: str, version: str | None = None) -> bool:
        """Take a waiting proposal so that only one request can act on it.

        With a version, raises Changed if the proposal is no longer what the reviewer saw.
        """
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            record = db.execute(
                "SELECT payload FROM proposals WHERE id = ? AND status IN ('pending', 'failed')", (proposal_id,)
            ).fetchone()
            if not record:
                return False
            if version is not None and version != _version(record["payload"]):
                raise Changed
            db.execute("UPDATE proposals SET status = 'applying', claimed_by = ? WHERE id = ?", (actor, proposal_id))
            return True

    def finish(self, proposal_id: int, status: str, result: str = "", *, actor: str, account_id: str = "") -> None:
        """Record the outcome on the proposal and in the log, together."""
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposals SET status = ?, result = ?, decided_at = ? WHERE id = ?",
                (status, result, _now(), proposal_id),
            )
            self._log_decision(db, proposal_id, status, actor, result, account_id)

    def reopen(self, proposal_id: int, actor: str) -> bool:
        """Undo a rejection. Approvals cannot be undone here because the CRM already changed.

        If the last run no longer found the problem, the item becomes superseded instead of waiting.
        """
        with closing(self._connect()) as db, db:
            undone = db.execute(
                "UPDATE proposals SET status = CASE WHEN applies THEN 'pending' ELSE 'superseded' END, "
                "result = '', decided_at = '' "
                "WHERE id = ? AND status = 'rejected'",
                (proposal_id,),
            )
            if undone.rowcount:
                self._log_decision(db, proposal_id, "reopened", actor)
            return undone.rowcount == 1

    @staticmethod
    def _log_decision(
        db: sqlite3.Connection, proposal_id: int, action: str, actor: str, detail: str = "", account_id: str = ""
    ) -> None:
        payload = db.execute("SELECT payload FROM proposals WHERE id = ?", (proposal_id,)).fetchone()["payload"]
        account_id = account_id or json.loads(payload)["account_id"] or ""
        db.execute(
            "INSERT INTO log (at, actor, action, detail, account_id, payload) VALUES (?, ?, ?, ?, ?, ?)",
            (_now(), actor, action, detail, account_id, payload),
        )

    def log_run(self, action: str, detail: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO log (at, actor, action, detail) VALUES (?, ?, ?, ?)", (_now(), DAILY_RUN, action, detail)
            )

    def log(self) -> list[LogEntry]:
        """Every entry, newest first."""
        with closing(self._connect()) as db:
            return [
                LogEntry(
                    id=r["id"], at=r["at"], actor=r["actor"], action=r["action"], detail=r["detail"],
                    account_id=r["account_id"], proposal=Proposal(**json.loads(r["payload"])) if r["payload"] else None,
                )
                for r in db.execute("SELECT * FROM log ORDER BY id DESC")
            ]  # fmt: skip

    def recover(self) -> None:
        """Call at startup: anything still 'applying' was cut off by a crash."""
        with closing(self._connect()) as db:
            stuck = list(db.execute("SELECT id, claimed_by FROM proposals WHERE status = 'applying'"))
        for r in stuck:
            message = "Interrupted while saving. The CRM may already have this change. Trying again checks first."
            self.finish(r["id"], "failed", message, actor=r["claimed_by"] or RESTART)
