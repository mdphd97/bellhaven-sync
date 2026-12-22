"""Remembers every proposal and what was decided about it."""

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
)
"""


@dataclass
class Row:
    id: int
    status: str
    proposal: Proposal
    result: str
    created_at: str
    decided_at: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _row(record: sqlite3.Row) -> Row:
    return Row(
        id=record["id"],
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
            db.execute(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def sync(self, proposals: list[Proposal]) -> dict[str, int]:
        """Add new proposals, refresh waiting ones, and never reopen decided ones."""
        counts = {"new": 0, "waiting": 0, "reappeared": 0, "superseded": 0}
        with closing(self._connect()) as db, db:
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
                elif status == "approved":
                    counts["reappeared"] += 1
            for fingerprint, status in known.items():
                if status in ("pending", "failed") and fingerprint not in current:
                    db.execute(
                        "UPDATE proposals SET status = 'superseded', result = '' WHERE fingerprint = ?", (fingerprint,)
                    )
                    counts["superseded"] += 1
        return counts

    def list(self, status: str | None = None) -> list[Row]:
        with closing(self._connect()) as db:
            records = db.execute("SELECT * FROM proposals WHERE ? IS NULL OR status = ? ORDER BY id", (status, status))
            return [_row(r) for r in records]

    def get(self, proposal_id: int) -> Row | None:
        with closing(self._connect()) as db:
            record = db.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return _row(record) if record else None

    def claim(self, proposal_id: int) -> bool:
        """Take a waiting proposal so that only one request can act on it."""
        with closing(self._connect()) as db, db:
            taken = db.execute(
                "UPDATE proposals SET status = 'applying' WHERE id = ? AND status IN ('pending', 'failed')",
                (proposal_id,),
            )
            return taken.rowcount == 1

    def finish(self, proposal_id: int, status: str, result: str = "") -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposals SET status = ?, result = ?, decided_at = ? WHERE id = ?",
                (status, result, _now(), proposal_id),
            )

    def recover(self) -> None:
        """Call at startup: anything still 'applying' was cut off by a crash."""
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE proposals SET status = 'failed', result = 'Interrupted before it finished. Safe to try again.' "
                "WHERE status = 'applying'"
            )
