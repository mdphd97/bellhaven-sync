"""Remembers every proposal, what was decided about it, what each run saw, and a log of who did what."""

# Before Python 3.14, Store.list would otherwise hide the built-in list from the type hints after it.
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from bellhaven.identity import billing
from bellhaven.match import Choice, Plan, Proposal, facility_keys, fact_changes
from bellhaven.scrape import Location, Site

VERSION = 2  # of the tables below. Bump it and add a step to _migrate when they change.

TABLES = """
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending', 'applying', 'approved', 'rejected', 'failed', 'superseded', 'deferred', 'partial', 'answered')),
    payload TEXT NOT NULL,                      -- the proposal as the last run found it
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT '',
    claimed_by TEXT NOT NULL DEFAULT '',        -- who pressed Approve, in case saving is cut off
    applies INTEGER NOT NULL DEFAULT 1,         -- for decided items: did the last run still find this?
    decided_payload TEXT NOT NULL DEFAULT '',   -- the proposal exactly as it was when it was decided
    new_evidence TEXT NOT NULL DEFAULT '[]',    -- facts that changed since a rejection or deferral
    created_id TEXT NOT NULL DEFAULT ''         -- the account a half-finished approval already created
);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN (
        'approved', 'rejected', 'failed', 'reopened', 'run', 'run_failed', 'deferred', 'partial', 'answered',
        'new_evidence')),
    detail TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS choices (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    facility TEXT NOT NULL,
    choice TEXT NOT NULL                        -- '' when the answer was taken back; the newest row counts
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    site_at TEXT NOT NULL,
    crm_at TEXT NOT NULL,
    refreshed INTEGER NOT NULL,                 -- 1 if only the CRM was read again, after a decision
    complete INTEGER NOT NULL,                  -- could the website reading be trusted to be complete?
    site TEXT NOT NULL,
    accounts TEXT NOT NULL,
    contacts TEXT NOT NULL,
    plan TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS facilities (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    first_at TEXT NOT NULL,
    last_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS log_no_edit BEFORE UPDATE ON log
    BEGIN SELECT RAISE(ABORT, 'the log can only be added to'); END;
CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log
    BEGIN SELECT RAISE(ABORT, 'the log can only be added to'); END;
"""

DAILY_RUN = "Daily run"
RESTART = "Review page restart"
KEEP_SNAPSHOTS = 30  # besides the first one, which stays as the baseline

OPEN = ("pending", "failed")  # can be approved, rejected or deferred
RETRYABLE = (*OPEN, "partial")  # can be approved
UNFINISHED = ("pending", "failed", "partial", "applying", "deferred")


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
    applies: bool = True
    new_evidence: list[str] = field(default_factory=list)
    created_id: str = ""
    decided: Proposal | None = None

    @property
    def drifted(self) -> bool:
        """Approved and saved, but the last run found the same difference again: someone undid it."""
        return self.status == "approved" and self.applies

    @property
    def routine(self) -> bool:
        """May be approved together with others. Anything that failed once is looked at on its own."""
        return self.status == "pending" and not self.result and self.proposal.routine


@dataclass
class LogEntry:
    id: int
    at: str
    actor: str
    action: str
    detail: str
    account_id: str  # the account created, or the one changed
    proposal: Proposal | None  # as it was when the decision was made
    version: str = ""


@dataclass
class Snapshot:
    """What one run saw."""

    id: int
    site_at: str
    crm_at: str
    complete: bool
    site: Site
    accounts: list[dict]
    contacts: list[dict]
    plan: dict  # {facilities, clean, suspended, changes}

    @property
    def age(self) -> timedelta:
        return datetime.now(UTC) - datetime.fromisoformat(self.site_at)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _version(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _row(record: sqlite3.Row) -> Row:
    decided = record["decided_payload"]
    return Row(
        id=record["id"],
        version=_version(record["payload"]),
        status=record["status"],
        proposal=Proposal(**json.loads(record["payload"])),
        result=record["result"],
        created_at=record["created_at"],
        decided_at=record["decided_at"],
        applies=bool(record["applies"]),
        new_evidence=json.loads(record["new_evidence"]),
        created_id=record["created_id"],
        decided=Proposal(**json.loads(decided)) if decided else None,
    )


def _snapshot(record: sqlite3.Row) -> Snapshot:
    site = json.loads(record["site"])
    site["locations"] = [Location(**{**loc, "care": tuple(loc["care"])}) for loc in site["locations"]]
    return Snapshot(
        id=record["id"], site_at=record["site_at"], crm_at=record["crm_at"], complete=bool(record["complete"]),
        site=Site(**site), accounts=json.loads(record["accounts"]), contacts=json.loads(record["contacts"]),
        plan=json.loads(record["plan"]),
    )  # fmt: skip


def evidence_changes(old: Proposal, new: Proposal, wrote: dict[str, set[str]]) -> list[str]:
    """The facts that differ between two readings, leaving out the ones this tool changed itself."""
    if not old.facts or not new.facts:
        # Decided before facts were recorded, so compare the account as it was then.
        before, after = old.before or {}, new.before or {}
        ignored = {"updated_at", "note", "parent_name", *wrote.get(new.account_id or "", ())}
        return [
            f"{name.replace('_', ' ')}: {before[name] or 'blank'} is now {after[name] or 'blank'}"
            for name in before
            if name not in ignored and name in after and before[name] != after[name]
        ]
    return fact_changes(old.facts, new.facts, wrote)


class Store:
    def __init__(self, path: str | Path):
        self.path = path
        with closing(self._connect()) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            tables = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if version > VERSION:
            raise SystemExit(
                f"{path} was written by a newer version of this tool. Update the tool, or restore a backup."
            )
        if version < VERSION:
            if "proposals" in tables:
                self.backup(f"{path}-before-v{VERSION}-{datetime.now(UTC):%Y%m%d%H%M%S%f}")
            self._migrate(old="proposals" in tables)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def backup(self, target: str | Path) -> None:
        """Copy the whole database, consistently, even while another program is using it."""
        if Path(target).exists():
            raise FileExistsError(f"{target} already exists")
        with closing(self._connect()) as db, closing(sqlite3.connect(target)) as copy:
            db.backup(copy)

    def _migrate(self, old: bool) -> None:
        """Bring the tables up to date in one transaction, so that an interrupted upgrade leaves the old ones."""
        with closing(self._connect()) as db:
            db.isolation_level = None
            db.execute("BEGIN IMMEDIATE")
            try:
                if db.execute("PRAGMA user_version").fetchone()[0] < VERSION:
                    if old:
                        db.execute("ALTER TABLE proposals RENAME TO old_proposals")
                        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'log'").fetchone():
                            db.execute("DROP TRIGGER IF EXISTS log_no_edit")
                            db.execute("DROP TRIGGER IF EXISTS log_no_delete")
                            db.execute("ALTER TABLE log RENAME TO old_log")
                    for statement in _statements(TABLES):
                        db.execute(statement)
                    if old:
                        _copy_version_1(db)
                    db.execute(f"PRAGMA user_version = {VERSION}")
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    # --- Runs ---------------------------------------------------------------------------------------------------

    def sync(self, plan: Plan, read_at: str = "") -> dict[str, int]:
        """Add new proposals, refresh open ones, and never reopen decided ones.

        `read_at` is when the CRM was read. Anything approved after that can't look undone yet.
        """
        counts = {"new": 0, "waiting": 0, "reappeared": 0, "superseded": 0, "new_evidence": 0, "held": 0, "again": 0}
        wrote = self.wrote()
        with closing(self._connect()) as db, db:
            # Take the write lock before reading, so a decision made meanwhile waits instead of being overwritten.
            db.execute("BEGIN IMMEDIATE")
            known = {r["fingerprint"]: r for r in db.execute("SELECT * FROM proposals")}
            busy = _busy(known.values())
            current: dict[str, Proposal] = {}
            for p in plan.proposals:
                mine = known.get(p.fingerprint)
                if busy & _touches(p) and not (mine and mine["status"] in ("partial", "applying")):
                    counts["held"] += 1  # an approval that is only half saved comes first
                else:
                    current[p.fingerprint] = p
            for fingerprint, proposal in current.items():
                record, payload = known.get(fingerprint), json.dumps(asdict(proposal))
                status = record["status"] if record else None
                if status is None:
                    db.execute(
                        "INSERT INTO proposals (fingerprint, payload, created_at) VALUES (?, ?, ?)",
                        (fingerprint, payload, now()),
                    )
                    counts["new"] += 1
                elif status in (*OPEN, "superseded", "answered"):
                    db.execute(
                        "UPDATE proposals SET payload = ?, status = 'pending' WHERE fingerprint = ?",
                        (payload, fingerprint),
                    )
                    counts["waiting"] += 1
                elif status in ("rejected", "deferred"):
                    changed = evidence_changes(Proposal(**json.loads(record["decided_payload"])), proposal, wrote)
                    db.execute(
                        "UPDATE proposals SET payload = ?, new_evidence = ? WHERE fingerprint = ?",
                        (payload, json.dumps(changed), fingerprint),
                    )
                    if changed:
                        counts["new_evidence"] += 1
                    if changed and json.dumps(changed) != record["new_evidence"]:
                        self._log(db, DAILY_RUN, "new_evidence", "; ".join(changed), payload=payload)
                elif status == "approved" and (reason := _needed_again(db, record)):
                    db.execute(
                        "UPDATE proposals SET payload = ?, status = 'pending', result = '', decided_at = '', created_id = '' "
                        "WHERE fingerprint = ?",
                        (payload, fingerprint),
                    )
                    self._log(db, DAILY_RUN, "reopened", reason, payload=payload)
                    counts["again"] += 1
                elif status == "approved" and not record["decided_at"] >= read_at > "":
                    # Refreshed so that it can be reconsidered. What was approved stays in decided_payload and the log.
                    db.execute("UPDATE proposals SET payload = ? WHERE fingerprint = ?", (payload, fingerprint))
                    counts["reappeared"] += 1
            just_saved = {f for f, r in known.items() if r["status"] == "approved" and r["decided_at"] >= read_at > ""}
            for fingerprint, record in known.items():
                if fingerprint in current:
                    continue
                if not plan.complete:
                    # Not finding something in half a website means nothing, so every item waits as it is.
                    if record["status"] in OPEN:
                        payload = json.loads(record["payload"]) | {
                            "blocked": "The last reading of the website was incomplete, so this can't be judged now."
                        }
                        db.execute(
                            "UPDATE proposals SET payload = ? WHERE fingerprint = ?", (json.dumps(payload), fingerprint)
                        )
                elif record["status"] in (*OPEN, "deferred"):
                    db.execute(
                        "UPDATE proposals SET status = 'superseded', result = '' WHERE fingerprint = ?", (fingerprint,)
                    )
                    counts["superseded"] += 1
            db.executemany(
                "UPDATE proposals SET applies = ? WHERE fingerprint = ?",
                [
                    (f in current and f not in just_saved, f) for f in known if plan.complete or f in current
                ],
            )  # fmt: skip
        return counts

    def save_snapshot(
        self, site: Site, site_at: str, accounts: list[dict], contacts: list[dict], plan: Plan, *,
        read_at: str = "", refreshed: bool = False,
    ) -> dict:  # fmt: skip
        """Keep what this run saw, and return how the facilities differ from the last complete reading."""
        at = read_at or now()
        latest = self.latest()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            seen = {r["key"]: r["last_at"] for r in db.execute("SELECT key, last_at FROM facilities")}
            if refreshed and latest:
                changes = latest.plan["changes"]  # the website was not read again
                changes["ambiguous"] = [f["name"] for f in plan.facilities if f["category"] == "unresolved"]
                db.execute("DELETE FROM snapshots WHERE refreshed AND id <> (SELECT min(id) FROM snapshots)")
            else:
                changes = _facility_changes(self.last_complete(), site, plan, seen)
                changes["first"] = not latest
                changes["accounts_added"] = _added_elsewhere(latest, accounts, db)
            db.execute(
                "INSERT INTO snapshots (refreshed, site_at, crm_at, complete, site, accounts, contacts, plan) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    refreshed, site_at, at, site.complete, json.dumps(asdict(site)), json.dumps(accounts), json.dumps(contacts),
                    json.dumps({
                        "facilities": plan.facilities, "clean": plan.clean, "suspended": plan.suspended,
                        "changes": changes,
                    }),
                ),
            )  # fmt: skip
            db.executemany(
                "INSERT INTO facilities VALUES (?, ?, ?, ?) "
                "ON CONFLICT (key) DO UPDATE SET name = excluded.name, last_at = excluded.last_at",
                [(f["key"], f["name"], at, at) for f in plan.facilities],
            )
            db.execute(
                "DELETE FROM snapshots WHERE id NOT IN (SELECT id FROM snapshots ORDER BY id DESC LIMIT ?) "
                "AND id <> (SELECT min(id) FROM snapshots) "
                "AND id <> COALESCE((SELECT max(id) FROM snapshots WHERE complete), 0)",
                (KEEP_SNAPSHOTS,),
            )
        return changes

    def _one_snapshot(self, which: str) -> Snapshot | None:
        with closing(self._connect()) as db:
            record = db.execute(f"SELECT * FROM snapshots {which} LIMIT 1").fetchone()
            return _snapshot(record) if record else None

    def latest(self) -> Snapshot | None:
        return self._one_snapshot("ORDER BY id DESC")

    def baseline(self) -> Snapshot | None:
        return self._one_snapshot("ORDER BY id")

    def last_billing(self, account_id: str, parent_id: str) -> str:
        """The billing state of an account when a run last saw it under this parent, or an empty string."""
        with closing(self._connect()) as db:
            for r in db.execute("SELECT accounts FROM snapshots ORDER BY id DESC"):
                for a in json.loads(r["accounts"]):
                    if a["account_id"] == account_id and a["parent_id"] == parent_id:
                        return billing(a)
        return ""

    def last_complete(self) -> Snapshot | None:
        return self._one_snapshot("WHERE complete ORDER BY id DESC")

    # --- What past decisions mean for the next comparison ---------------------------------------------------------

    def wrote(self) -> dict[str, set[str]]:
        """The fields this tool saved on each account."""
        fields: dict[str, set[str]] = {}
        for entry in self.log():
            if entry.action == "approved" and entry.proposal and entry.account_id:
                saved = entry.proposal.create or entry.proposal.changes
                fields.setdefault(entry.account_id, set()).update(saved)
        for row in self.list("partial"):
            if row.created_id:
                fields.setdefault(row.created_id, set()).update(row.proposal.create or {})
        return fields

    def made(self) -> dict[str, str]:
        """Which facility each account created by this tool was created for."""
        saved = [(e.account_id, e.proposal) for e in reversed(self.log()) if e.action == "approved" and e.proposal]
        saved += [(r.created_id, r.proposal) for r in self.list("partial")]
        return {account_id: p.place["key"] for account_id, p in saved if account_id and p.create and "key" in p.place}

    def declined(self) -> dict[str, list[dict]]:
        """Corrections that were rejected, per account."""
        found: dict[str, list[dict]] = {}
        for row in self.list("rejected"):
            if row.proposal.kind == "update":
                wanted = {k: v for k, v in row.proposal.changes.items() if k != "note"}
                found.setdefault(row.proposal.account_id, []).append(wanted)
        return found

    def choices(self) -> dict[str, Choice]:
        with closing(self._connect()) as db:
            newest = {}
            for r in db.execute("SELECT * FROM choices ORDER BY id"):
                newest.pop(r["facility"], None)  # so that the oldest answer still in force comes first
                newest[r["facility"]] = r["choice"]
        return {facility: Choice(**json.loads(choice)) for facility, choice in newest.items() if choice}

    # --- Reading the queue ----------------------------------------------------------------------------------------

    def list(self, status: str | None = None) -> list[Row]:
        with closing(self._connect()) as db:
            records = db.execute("SELECT * FROM proposals WHERE ? IS NULL OR status = ? ORDER BY id", (status, status))
            return [_row(r) for r in records]

    def get(self, proposal_id: int) -> Row | None:
        with closing(self._connect()) as db:
            record = db.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return _row(record) if record else None

    def by_fingerprint(self, fingerprint: str) -> Row | None:
        with closing(self._connect()) as db:
            record = db.execute("SELECT * FROM proposals WHERE fingerprint = ?", (fingerprint,)).fetchone()
            return _row(record) if record else None

    # --- Decisions ------------------------------------------------------------------------------------------------

    def claim(self, proposal_id: int, actor: str, version: str | None = None) -> bool:
        """Take a proposal for saving to the CRM, so that only one request can act on it.

        Only approving may do this: an item that was claimed when the program died is treated as half saved.

        With a version, raises Changed if the proposal is no longer what the reviewer saw.
        """
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not self._available(db, proposal_id, version, RETRYABLE):
                return False
            db.execute("UPDATE proposals SET status = 'applying', claimed_by = ? WHERE id = ?", (actor, proposal_id))
            return True

    @staticmethod
    def _available(db: sqlite3.Connection, proposal_id: int, version: str | None, allowed: tuple[str, ...]) -> bool:
        record = db.execute("SELECT status, payload FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        if not record or record["status"] not in allowed:
            return False
        if version is not None and version != _version(record["payload"]):
            raise Changed
        return True

    def created(self, proposal_id: int, account_id: str) -> None:
        """Remember a new account the moment it exists, before anything else can go wrong."""
        with closing(self._connect()) as db, db:
            db.execute("UPDATE proposals SET created_id = ? WHERE id = ?", (account_id, proposal_id))

    def finish(self, proposal_id: int, status: str, result: str = "", *, actor: str, account_id: str = "") -> None:
        """Record the outcome on the proposal and in the log, together."""
        with closing(self._connect()) as db, db:
            self._finish(db, proposal_id, status, result, actor, account_id)

    def _finish(
        self, db: sqlite3.Connection, proposal_id: int, status: str, result: str, actor: str, account_id: str = ""
    ) -> None:
        db.execute(
            "UPDATE proposals SET status = ?, result = ?, decided_at = ?, decided_payload = payload, "
            "new_evidence = '[]', applies = CASE WHEN ? = 'approved' THEN 0 ELSE applies END WHERE id = ?",
            (status, result, now(), status, proposal_id),
        )
        self._log_decision(db, proposal_id, status, actor, result, account_id)

    def set_aside(self, proposal_id: int, status: str, reason: str, actor: str, version: str | None = None) -> bool:
        """Reject or defer. Checked and recorded in one step, so that a crash leaves the item waiting."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not self._available(db, proposal_id, version, OPEN):
                return False
            self._finish(db, proposal_id, status, reason, actor)
            return True

    def answer(self, proposal_id: int, choice: Choice, version: str | None = None) -> bool:
        """Record a reviewer's answer to a question. The next comparison uses it."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not self._available(db, proposal_id, version, OPEN):
                return False
            payload = db.execute("SELECT payload FROM proposals WHERE id = ?", (proposal_id,)).fetchone()["payload"]
            facility = json.loads(payload)["place"]["key"]
            db.execute(
                "INSERT INTO choices (at, facility, choice) VALUES (?, ?, ?)",
                (now(), facility, json.dumps(asdict(_added_up(self.choices().get(facility), choice)))),
            )
            picked = f"Keep {choice.account_id}." if choice.account_id else "None of these accounts."
            separate = f" Separate facility: {', '.join(choice.separate)}." if choice.separate else ""
            result = f"{picked}{separate} {choice.reason}"
            db.execute(
                "UPDATE proposals SET status = 'answered', result = ?, decided_at = ?, decided_payload = payload "
                "WHERE id = ?",
                (result, now(), proposal_id),
            )
            self._forget_open(db, facility)
            self._log_decision(db, proposal_id, "answered", choice.by, result, choice.account_id)
            return True

    @staticmethod
    def _forget_open(db: sqlite3.Connection, facility: str) -> None:
        """Whatever was still waiting for this facility followed from the old answer. The next comparison replaces it."""
        for r in list(
            db.execute("SELECT id, payload FROM proposals WHERE status IN ('pending', 'failed', 'deferred')")
        ):
            if json.loads(r["payload"]).get("place", {}).get("key") == facility:
                db.execute("UPDATE proposals SET status = 'superseded', result = '' WHERE id = ?", (r["id"],))

    def reopen(self, proposal_id: int, actor: str) -> bool:
        """Undo a rejection, deferral or answer. An approval can only be reopened once the CRM no longer has it.

        If the last run no longer found the problem, the item becomes superseded instead of waiting.
        """
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            record = db.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            if not record:
                return False
            row = _row(record)
            if row.status not in ("rejected", "deferred", "answered") and not row.drifted:
                return False
            still = row.applies or row.status == "answered"
            if row.status == "answered":
                facility = row.proposal.place["key"]
                db.execute("INSERT INTO choices (at, facility, choice) VALUES (?, ?, '')", (now(), facility))
                self._forget_open(db, facility)
            db.execute(
                "UPDATE proposals SET status = ?, result = '', decided_at = '', new_evidence = '[]', created_id = '' "
                "WHERE id = ?",
                ("pending" if still else "superseded", proposal_id),
            )
            self._log_decision(db, proposal_id, "reopened", actor)
            return True

    # --- The log --------------------------------------------------------------------------------------------------

    @staticmethod
    def _log(
        db: sqlite3.Connection, actor: str, action: str, detail: str, account_id: str = "", payload: str = ""
    ) -> None:
        db.execute(
            "INSERT INTO log (at, actor, action, detail, account_id, payload) VALUES (?, ?, ?, ?, ?, ?)",
            (
                now(),
                actor,
                action,
                detail,
                account_id or (json.loads(payload)["account_id"] or "" if payload else ""),
                payload,
            ),
        )

    def _log_decision(
        self, db: sqlite3.Connection, proposal_id: int, action: str, actor: str, detail: str = "", account_id: str = ""
    ) -> None:
        payload = db.execute("SELECT payload FROM proposals WHERE id = ?", (proposal_id,)).fetchone()["payload"]
        self._log(db, actor, action, detail, account_id, payload)

    def log_run(self, action: str, detail: str, actor: str = DAILY_RUN) -> None:
        with closing(self._connect()) as db, db:
            self._log(db, actor, action, detail)

    def last_run(self) -> LogEntry | None:
        """The newest attempt to compare, whether or not it worked."""
        return next((e for e in self.log() if e.action in ("run", "run_failed")), None)

    def log(self) -> list[LogEntry]:
        """Every entry, newest first."""
        with closing(self._connect()) as db:
            return [
                LogEntry(
                    id=r["id"], at=r["at"], actor=r["actor"], action=r["action"], detail=r["detail"],
                    account_id=r["account_id"], proposal=Proposal(**json.loads(r["payload"])) if r["payload"] else None,
                    version=_version(r["payload"]) if r["payload"] else "",
                )
                for r in db.execute("SELECT * FROM log ORDER BY id DESC")
            ]  # fmt: skip

    def recover(self) -> None:
        """Call at startup: anything still 'applying' was cut off by a crash, and may be half saved."""
        with closing(self._connect()) as db:
            stuck = list(db.execute("SELECT id, claimed_by, created_id FROM proposals WHERE status = 'applying'"))
        for r in stuck:
            message = (
                "Interrupted while saving. The CRM may already have part of this change. Finishing it checks first."
            )
            self.finish(r["id"], "partial", message, actor=r["claimed_by"] or RESTART, account_id=r["created_id"])


def _statements(script: str) -> list[str]:
    """Split a script so that it can run inside one transaction, which executescript can't do."""
    found, part = [], ""
    for line in script.splitlines():
        part += line + "\n"
        if sqlite3.complete_statement(part):
            found.append(part)
            part = ""
    return found


def _copy_version_1(db: sqlite3.Connection) -> None:
    """The first version had fewer columns, and no log at the very start."""
    has_log = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'old_log'").fetchone()
    if has_log:
        db.execute("INSERT INTO log SELECT id, at, actor, action, detail, account_id, payload FROM old_log")
        db.execute("DROP TABLE old_log")
    columns = {r["name"] for r in db.execute("PRAGMA table_info(old_proposals)")}
    names = ["id", "fingerprint", "status", "payload", "result", "created_at", "decided_at"]
    names += [c for c in ("claimed_by", "applies") if c in columns]
    listed = ", ".join(names)
    db.execute(f"INSERT INTO proposals ({listed}) SELECT {listed} FROM old_proposals")
    db.execute("DROP TABLE old_proposals")
    db.execute("DROP TABLE IF EXISTS already_right")
    # Until the next run says otherwise, an approved change is still in place.
    db.execute("UPDATE proposals SET applies = 0 WHERE status = 'approved'")
    # What the reviewer saw is in the log. Later runs may have refreshed the proposal itself.
    seen = {}
    for r in db.execute("SELECT payload FROM log WHERE action IN ('approved', 'rejected') ORDER BY id"):
        seen[Proposal(**json.loads(r["payload"])).fingerprint] = r["payload"]
    decided = "SELECT id, fingerprint, payload FROM proposals WHERE status IN ('approved', 'rejected')"
    for r in list(db.execute(decided)):
        db.execute(
            "UPDATE proposals SET decided_payload = ? WHERE id = ?", (seen.get(r["fingerprint"], r["payload"]), r["id"])
        )


def _added_up(before: Choice | None, choice: Choice) -> Choice:
    """An answer about some accounts leaves standing what was said earlier about others at the same facility."""
    if not before or not choice.facts:
        return choice
    separate = {*choice.separate, *(i for i in before.separate if i not in choice.offered)} - {choice.account_id}
    return replace(
        choice, separate=sorted(separate), offered=sorted({*before.offered, *choice.offered}),
        facts={**choice.facts, "accounts": {**before.facts.get("accounts", {}), **choice.facts["accounts"]}},
    )  # fmt: skip


def _needed_again(db: sqlite3.Connection, record: sqlite3.Row) -> str:
    """Why an approved change is due a second time, if a later approval is what changed the account in between.

    Without one, somebody undid it in the CRM. That is only reported, and a person decides.
    """
    old = Proposal(**json.loads(record["payload"]))
    mine = {record["created_id"] or old.account_id}
    later = db.execute(
        "SELECT actor, at, payload FROM log WHERE action = 'approved' AND at > ? ORDER BY id DESC",
        (record["decided_at"],),
    )
    for r in later:
        p = Proposal(**json.loads(r["payload"]))
        if (
            p.fingerprint != record["fingerprint"]
            and p.account_id in mine
            and (old.create or p.changes.keys() & old.changes.keys() - {"note"})
        ):
            return f"Needed again. It was approved before, and then \u201c{p.title}\u201d changed the same account."
    return ""


def _touches(proposal: Proposal) -> set[str]:
    return {proposal.account_id, *proposal.facts.get("accounts", {})} - {None, ""}


def _busy(records) -> set[str]:
    """Accounts in the middle of an approval that is only partly saved."""
    busy: set[str] = set()
    for r in records:
        if r["status"] in ("partial", "applying"):
            proposal = Proposal(**json.loads(r["payload"]))
            busy |= {proposal.account_id, r["created_id"]} - {None, ""}
    return busy


def _added_elsewhere(previous: Snapshot | None, accounts: list[dict], db: sqlite3.Connection) -> list[str]:
    """Accounts that appeared in the CRM since the last run without this tool creating them."""
    if not previous:
        return []
    ours = {r["created_id"] for r in db.execute("SELECT created_id FROM proposals")}
    known = {a["account_id"] for a in previous.accounts} | ours
    return [f"{a['name']} ({a['account_id']})" for a in accounts if a["account_id"] not in known]


def _facility_changes(previous: Snapshot | None, site: Site, plan: Plan, seen: dict[str, str]) -> dict[str, list[str]]:
    """Name every facility that is new, back, changed, unchanged or missing since the last complete reading."""
    today = dict(zip(facility_keys(site.locations), site.locations, strict=True))
    before = dict(zip(facility_keys(previous.site.locations), previous.site.locations, strict=True)) if previous else {}
    found: dict[str, list[str]] = {k: [] for k in ("new", "back", "changed", "unchanged", "missing", "ambiguous")}
    for key, loc in today.items():
        kind = (
            ("back" if key in seen else "new") if key not in before
            else "unchanged" if before[key] == loc else "changed"
        )  # fmt: skip
        found[kind].append(loc.name)
    found["missing"] = [loc.name for key, loc in before.items() if key not in today]
    found["ambiguous"] = [f["name"] for f in plan.facilities if f["category"] == "unresolved"]
    return found
