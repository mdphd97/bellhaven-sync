"""The numbers on the review page and in `python -m bellhaven.report`, defined once for both.

Three questions, kept apart: what is the CRM like now, what needs action, and what has been done. A facility has one
category however many proposals it needs, a proposal has one state, and a balance is counted once per account.
"""

import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from bellhaven.config import OPERATOR_PARENT, database, limits
from bellhaven.identity import billing, is_amount, tidy
from bellhaven.match import usd
from bellhaven.store import LogEntry, Row, Snapshot, Store
from bellhaven.verify import Report, check

CATEGORIES = {
    "correct": "correct",
    "correction": "to correct",
    "new owner": "to replace under the SOP",
    "missing": "missing from the CRM",
    "unresolved": "undecided",
}
KINDS = {
    "question": "Questions to answer",
    "update": "Corrections",
    "address": "Billing addresses to confirm",
    "duplicate": "Duplicates",
    "chow_create": "New owner, needs a new account",
    "chow_link": "New owner, account exists",
    "create": "Missing from the CRM",
    "review": "No longer on the website",
}
STATES = {
    "pending": "Waiting", "applying": "Being saved", "failed": "Failed", "partial": "Half saved", "deferred": "Deferred",
}  # fmt: skip


@dataclass
class Balance:
    """Unpaid balances, one per account or transition. Says so when some are missing."""

    amounts: dict[str, object] = field(default_factory=dict)

    @property
    def missing(self) -> int:
        return sum(not is_amount(x) for x in self.amounts.values())

    def __str__(self) -> str:
        known = [x for x in self.amounts.values() if is_amount(x)]
        if self.missing and not known:
            return "unknown"
        gaps = (
            f", without {self.missing} missing {'balance' if self.missing == 1 else 'balances'}" if self.missing else ""
        )
        return usd(sum(known)) + gaps


@dataclass
class Done:
    """An approval that created an account or changed an owner."""

    at: str
    account_id: str  # the account that was created, or the one whose owner changed
    name: str
    now: str  # the current account it was linked to, or the new parent
    unpaid: object  # when it was approved
    seen: bool | None  # True once a later reading of the CRM showed it, None if there hasn't been one


@dataclass
class Summary:
    snapshot: Snapshot | None = None
    first: Snapshot | None = None
    late: str = ""  # why these numbers may be out of date
    # Now
    report: Report | None = None
    categories: dict[str, int] = field(default_factory=dict)
    categories_first: dict[str, int] = field(default_factory=dict)
    unowned: list[str] = field(default_factory=list)  # listed communities without an account under the right owner
    unpaid: Balance = field(default_factory=Balance)  # every account in the CRM
    unpaid_in_review: Balance = field(default_factory=Balance)  # accounts whose owner isn't settled
    contacts: list[dict] = field(default_factory=list)  # people to move from a closed copy to the kept account
    # The queue
    queue: dict[str, Counter] = field(default_factory=dict)  # kind -> state -> count
    new_evidence: int = 0  # set aside before, and the facts have changed since
    undone: int = 0  # approved, but the CRM no longer has it
    awaiting: int = 0  # approved after the CRM was last read
    # History
    since: str = ""
    until: str = ""
    decided: Counter = field(default_factory=Counter)  # approved, rejected and answered
    created: list[Done] = field(default_factory=list)
    transitions: list[Done] = field(default_factory=list)

    @property
    def facilities(self) -> int:
        return len(self.snapshot.site.locations) if self.snapshot else 0

    def total(self, state: str) -> int:
        return sum(found[state] for found in self.queue.values())

    def issues(self, kind: str) -> int:
        """Moves that broke the billing SOP (sop), or may have (sop_possible), and that nobody has settled."""
        return sum(f.kind == kind and f.state != "accepted" for f in self.report.findings) if self.report else 0

    @property
    def unpaid_at_transition(self) -> Balance:
        """What was owed when each verified change of owner was approved. Later payments don't change it."""
        return Balance({f"{d.account_id} {d.at}": d.unpaid for d in self.transitions if d.seen})


def share(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "N/A"


def _categories(snapshot: Snapshot | None) -> dict[str, int]:
    found = Counter(f["category"] for f in snapshot.plan["facilities"]) if snapshot else Counter()
    return {c: found[c] for c in CATEGORIES}


def _late(store: Store, snapshot: Snapshot, max_hours: float, awaiting: int) -> str:
    last = store.last_run()
    if last and last.action == "run_failed":
        return f"The last comparison failed, so these numbers are from the one before it. {last.detail}"
    if snapshot.age > timedelta(hours=max_hours):
        hours = int(snapshot.age.total_seconds() // 3600)
        return f"The website was last read {hours} hours ago. Compare again before approving."
    if awaiting:
        saved = "One change was" if awaiting == 1 else f"{awaiting} changes were"
        return f"{saved} saved after the CRM was last read, and will be counted once it is read again."
    return ""


def _follow_ups(accounts: dict[str, dict], contacts: list[dict]) -> list[dict]:
    """Active contacts on accounts closed as duplicates, who the kept account doesn't have."""
    people: dict[str, list[dict]] = {}
    for c in contacts:
        if c["is_active"] is True:
            people.setdefault(c["account_id"], []).append(c)
    found = []
    for a in accounts.values():
        keep = accounts.get(a["duplicate_of_account"])
        if keep:
            there = {c["name"].casefold() for c in people.get(keep["account_id"], [])}
            found += [
                {"name": c["name"], "title": c["title"], "from": a, "to": keep}
                for c in people.get(a["account_id"], [])
                if c["name"].casefold() not in there
            ]
    return found


def _owner_unsettled(rows: list[Row], report: Report, accounts: dict[str, dict]) -> set[str]:
    """Accounts whose owner is wrong, unknown or being decided, each once.

    Refusing to move the account of a listed community doesn't settle who owns it. A second account beside one of ours
    is a question of tidiness, not of ownership.
    """

    def ours(account_id: str) -> bool:
        return accounts.get(account_id, {}).get("parent_name") == OPERATOR_PARENT

    found = {
        r.proposal.account_id
        for r in rows
        if r.status in STATES
        and (r.proposal.kind in ("chow_create", "chow_link", "review") or "parent_id" in r.proposal.changes)
    }
    for f in report.findings:
        if f.kind == "unlisted" or f.kind.startswith("sop"):
            # Ruling out one new owner for an account with a balance to keep doesn't say who the owner is.
            if f.state != "accepted" or (f.kind == "unlisted" and billing(accounts[f.account_id]) != "clear"):
                found.add(f.account_id)
        elif f.field == "parent_id":
            found.add(f.account_id)
        elif f.accounts and not any(map(ours, f.accounts)):
            found.update(f.accounts)
    return found - {None, ""}


def _done(store: Store, approvals: list[LogEntry]) -> tuple[list[Done], list[Done]]:
    """(accounts created, changes of owner), each checked against every later reading of the CRM."""
    readings = [(at, {a["account_id"]: a for a in accounts}) for at, accounts in store.observations()]
    created, transitions = [], []
    for e in approvals:
        p, later = e.proposal, [accounts for at, accounts in readings if at > e.at]

        def shown(account_id: str, name: str, value: str, later: list[dict] = later) -> bool | None:
            return any(accounts.get(account_id, {}).get(name) == value for accounts in later) if later else None

        if p.create:
            seen = shown(e.account_id, "parent_id", p.create["parent_id"])
            created.append(Done(e.at, e.account_id, p.create["name"], "", 0, seen))
        if p.kind.startswith("chow"):
            field_name, value = "chow_current_account", e.account_id if p.create else p.changes["chow_current_account"]
        elif "parent_id" in p.changes:
            field_name, value = "parent_id", p.changes["parent_id"]
        else:
            continue
        # Moving an account again means that it had moved away in between. Putting a link back is the same change of owner.
        linked = value if field_name == "chow_current_account" else ""
        if linked and any((d.account_id, d.now) == (p.account_id, linked) for d in transitions):
            continue
        before, seen = p.before, shown(p.account_id, field_name, value)
        transitions.append(Done(e.at, p.account_id, before["name"], linked, before["outstanding_ar"], seen))
    return created, transitions


def summarize(store: Store, max_hours: float) -> Summary:
    rows, log = store.list(), store.log()
    decisions = [e for e in reversed(log) if e.action in ("approved", "rejected", "answered")]
    s = Summary(
        queue={kind: Counter() for kind in KINDS},
        since=decisions[0].at if decisions else "",
        until=decisions[-1].at if decisions else "",
        decided=Counter(e.action for e in decisions),
    )
    for row in rows:
        if row.status in STATES:
            s.queue[row.proposal.kind][row.status] += 1
        s.new_evidence += bool(row.new_evidence) and row.status in ("rejected", "deferred") and row.applies
        s.undone += row.drifted
    s.created, s.transitions = _done(store, [e for e in decisions if e.action == "approved"])
    s.categories = _categories(None)
    snapshot = store.latest()
    if not snapshot:
        last = store.last_run()
        s.late = "Nothing has been compared yet." + (f" The last attempt failed: {last.detail}" if last else "")
        return s
    accounts = {a["account_id"]: tidy(a) for a in snapshot.accounts}
    s.snapshot, s.first = snapshot, store.baseline()
    s.awaiting = sum(r.decided_at > snapshot.crm_at for r in rows if r.status in ("approved", "partial"))
    s.late = _late(store, snapshot, max_hours, s.awaiting)
    s.report = check(snapshot.site, snapshot.accounts, snapshot.contacts, store)
    s.categories, s.categories_first = _categories(snapshot), _categories(s.first)
    # A leftover copy beside an account of ours is untidy, but the owner is right.
    owner_open = {
        f.facility
        for f in s.report.findings
        if f.kind == "missing"
        or f.field == "parent_id"
        or (f.accounts and not any(accounts[i]["parent_name"] == OPERATOR_PARENT for i in f.accounts))
    }
    s.unowned = [f["name"] for f in snapshot.plan["facilities"] if f["key"] in owner_open]
    s.unpaid = Balance({i: a["outstanding_ar"] for i, a in accounts.items()})
    in_review = _owner_unsettled(rows, s.report, accounts)
    s.unpaid_in_review = Balance({i: accounts[i]["outstanding_ar"] for i in sorted(in_review) if i in accounts})
    s.contacts = _follow_ups(accounts, snapshot.contacts)
    return s


SEEN = {True: "confirmed in the CRM", False: "NOT in the CRM", None: "awaiting the next reading"}


def lines(s: Summary) -> list[str]:
    out = []
    if s.snapshot:
        site, report, n = s.snapshot.site, s.report, s.facilities
        stated = f"the website says {site.operator_stated}" if site.operator_stated is not None else "no stated total"
        first = s.first.site_at[:10]
        out += [
            f"NOW (website read {s.snapshot.site_at[:16]} UTC, CRM read {s.snapshot.crm_at[:16]} UTC)",
            *([f"  NOTE: {s.late}"] if s.late else []),
            f"  Communities on the website: {n} found, {stated}" + ("" if site.complete else ", INCOMPLETE"),
            *[f"    {p}" for p in site.problems],
            f"  Verified: {len(report.verified)} of {n} ({share(len(report.verified), n)}) have one correct, active account",
            f"  Without a correct owner in the CRM: {len(s.unowned)}",
            f"  Billing SOP violations: {s.issues('sop')} confirmed, {s.issues('sop_possible')} possible",
            f"  Workflow {report.workflow}, data quality {report.quality}",
            f"  Accounts in the CRM: {len(s.snapshot.accounts)}, with {s.unpaid} unpaid",
            f"  Of that, on accounts under ownership review: {s.unpaid_in_review}",
            f"  Main account of each community (in brackets: {first}, the first run saved in full)",
            *[
                f"    {s.categories[c]:4} {share(s.categories[c], n):>6}  {label} [{s.categories_first[c]}]"
                for c, label in CATEGORIES.items()
            ],
            f"  Contacts to move from a closed copy: {len(s.contacts)}",
            *[
                f"    {c['name']} ({c['title'] or 'no title'}): {c['from']['account_id']} to {c['to']['account_id']}"
                for c in s.contacts
            ],
        ]
    else:
        out += [f"NOW: unknown. {s.late}"]
    out += [
        "",
        "TO DO",
        f"  {'':32}" + "".join(f"{label:>12}" for label in STATES.values()),
        *[
            f"  {label:32}" + "".join(f"{s.queue[kind][state]:>12}" for state in STATES)
            for kind, label in KINDS.items()
        ],
        f"  {'Total':32}" + "".join(f"{s.total(state):>12}" for state in STATES),
        f"  Set aside before, with new evidence since: {s.new_evidence}",
        f"  Approved before, but undone in the CRM: {s.undone}",
        "",
        f"DONE ({s.since[:10]} to {s.until[:10]})" if s.since else "DONE: nothing has been decided yet",
    ]
    if s.since:
        out += [
            "  Decisions: " + ", ".join(f"{s.decided[k]} {k}" for k in ("approved", "rejected", "answered")),
            f"  Accounts created: {sum(d.seen is True for d in s.created)} confirmed of {len(s.created)}",
            *[f"    {d.name} ({d.account_id}): {SEEN[d.seen]}" for d in s.created],
            f"  Changes of owner: {sum(d.seen is True for d in s.transitions)} confirmed of {len(s.transitions)}",
            *[f"    {d.name} ({d.account_id}), {usd(d.unpaid)} unpaid then: {SEEN[d.seen]}" for d in s.transitions],
            f"  Unpaid when those confirmed changes were approved: {s.unpaid_at_transition}",
        ]
    return [*out, "", "The unpaid figures overlap. Don't add them up, and none of them is money saved or collected."]


def main() -> int:
    if not Path(database()).exists():
        print(f"{database()} does not exist yet. Run `python -m bellhaven.run` first.")
        return 1
    print("\n".join(lines(summarize(Store(database()), limits().max_evidence_hours))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
