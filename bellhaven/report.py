"""The numbers behind the summary on the review page and `python -m bellhaven.report`, defined once for both.

They come from the last comparison and the recorded decisions. Facilities, operations and accounts are different
things and are never added together: a facility has one category, however many proposals it needs.
"""

import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from bellhaven.config import database, limits
from bellhaven.identity import billing, tidy
from bellhaven.match import usd
from bellhaven.store import OPEN, Snapshot, Store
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
DECISIONS = {
    "waiting": "Waiting", "approved": "Approved", "rejected": "Rejected", "deferred": "Deferred",
    "answered": "Answered", "partial": "Half saved",
}  # fmt: skip


@dataclass
class Protected:
    """An account the billing SOP keeps from moving."""

    account_id: str
    name: str
    revenue: object
    unpaid: object
    then: object  # unpaid when it was first proposed
    linked: str  # its replacement, once that is saved


@dataclass
class Summary:
    snapshot: Snapshot | None = None
    first: Snapshot | None = None
    late: str = ""  # why these numbers may be out of date
    report: Report | None = None
    categories: dict[str, int] = field(default_factory=dict)
    categories_first: dict[str, int] = field(default_factory=dict)
    operations: dict[str, Counter] = field(default_factory=dict)  # kind -> decision -> count
    protected: list[Protected] = field(default_factory=list)
    contacts: list[dict] = field(default_factory=list)  # people to move from a closed copy to the kept account

    @property
    def facilities(self) -> int:
        return len(self.snapshot.site.locations) if self.snapshot else 0

    @property
    def unpaid(self) -> str:
        """Each protected account once, however many proposals mention it."""
        known = [p.unpaid for p in self.protected if isinstance(p.unpaid, int | float)]
        unknown = len(self.protected) - len(known)
        return usd(sum(known)) + (f" and {unknown} unknown" if unknown else "")

    def total(self, decision: str) -> int:
        return sum(found[decision] for found in self.operations.values())


def share(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "N/A"


def _categories(snapshot: Snapshot | None) -> dict[str, int]:
    found = Counter(f["category"] for f in snapshot.plan["facilities"]) if snapshot else Counter()
    return {c: found[c] for c in CATEGORIES}


def _late(store: Store, snapshot: Snapshot, max_hours: float) -> str:
    last = store.last_run()
    if last and last.action == "run_failed":
        return f"The last comparison failed, so these numbers are from the one before it. {last.detail}"
    if snapshot.age > timedelta(hours=max_hours):
        return f"The website was last read {int(snapshot.age.total_seconds() // 3600)} hours ago. Compare again before approving."
    decided = [r.decided_at for r in store.list() if r.decided_at and r.status in ("approved", "partial")]
    if decided and max(decided) > snapshot.crm_at:
        return "Something was saved after the CRM was last read. The next comparison will count it."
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
                for c in people.get(a["account_id"], []) if c["name"].casefold() not in there
            ]  # fmt: skip
    return found


def summarize(store: Store, max_hours: float) -> Summary:
    snapshot = store.latest()
    if not snapshot:
        last = store.last_run()
        failed = f" The last attempt failed: {last.detail}" if last else ""
        return Summary(late=f"Nothing has been compared yet.{failed}", categories=_categories(None))
    first = store.baseline()
    accounts = {a["account_id"]: tidy(a) for a in snapshot.accounts}
    operations = {kind: Counter() for kind in KINDS}
    protected: dict[str, Protected] = {}
    for row in store.list():
        if row.status == "superseded":
            continue
        kind, before = row.proposal.kind, row.proposal.before
        operations[kind]["waiting" if row.status in (*OPEN, "applying") else row.status] += 1
        if before and billing(before) == "protected" and kind in ("chow_create", "chow_link", "question"):
            now = accounts.get(row.proposal.account_id, before)
            protected[row.proposal.account_id] = Protected(
                account_id=now["account_id"], name=now["name"], revenue=now["lifetime_revenue"],
                unpaid=now["outstanding_ar"], then=before["outstanding_ar"], linked=now["chow_current_account"],
            )  # fmt: skip
    return Summary(
        snapshot=snapshot,
        first=first,
        late=_late(store, snapshot, max_hours),
        report=check(snapshot.site, snapshot.accounts, snapshot.contacts, store),
        categories=_categories(snapshot),
        categories_first=_categories(first),
        operations=operations,
        protected=list(protected.values()),
        contacts=_follow_ups(accounts, snapshot.contacts),
    )


def lines(s: Summary) -> list[str]:
    if not s.snapshot:
        return [s.late]
    site, report, n = s.snapshot.site, s.report, s.facilities
    stated = (
        f"the website says {site.operator_stated}"
        if site.operator_stated is not None
        else "the website states no total"
    )
    out = [
        f"Website read {s.snapshot.site_at[:16]} UTC, CRM read {s.snapshot.crm_at[:16]} UTC",
        *([f"NOTE: {s.late}"] if s.late else []),
        f"Website: {n} communities found, {stated}" + ("" if site.complete else "  INCOMPLETE"),
        *[f"  {p}" for p in site.problems],
        f"CRM: {len(s.snapshot.accounts)} accounts",
        "",
        f"Communities by what their main account needs (of {n}; first run in brackets)",
        *[f"  {s.categories[c]:4} {share(s.categories[c], n):>6}  {label} [{s.categories_first[c]}]"
          for c, label in CATEGORIES.items()],
        "",
        "Proposals by kind (one community can have several)",
        f"  {'':32}" + "".join(f"{label:>11}" for label in DECISIONS.values()),
        *[f"  {label:32}" + "".join(f"{s.operations[kind][d]:>11}" for d in DECISIONS) for kind, label in KINDS.items()],
        f"  {'Total':32}" + "".join(f"{s.total(d):>11}" for d in DECISIONS),
        "",
        f"Accounts the billing SOP protects: {len(s.protected)}, with {s.unpaid} unpaid",
        *[f"  {p.name} ({p.account_id}): {usd(p.revenue)} revenue, {usd(p.unpaid)} unpaid, "
          f"{f'linked to {p.linked}' if p.linked else 'not linked yet'}" for p in s.protected],
        "",
        f"Contacts to move from a closed copy: {len(s.contacts)}",
        *[f"  {c['name']} ({c['title'] or 'no title'}): {c['from']['account_id']} to {c['to']['account_id']}" for c in s.contacts],
        "",
        f"Workflow: {report.workflow}. Data quality: {report.quality}.",
        f"Verified: {len(report.verified)} of {n} ({share(len(report.verified), n)}) have one correct, active account",
    ]  # fmt: skip
    counts = [(len(report.of("open")), "unexplained"), (len(report.of("waiting")), "waiting"),
              (len(report.of("accepted")), "left by a reviewer"), (len(report.info), "for information")]  # fmt: skip
    return [*out, "Differences: " + ", ".join(f"{count} {label}" for count, label in counts)]


def main() -> int:
    if not Path(database()).exists():
        print(f"{database()} does not exist yet. Run `python -m bellhaven.run` first.")
        return 1
    print("\n".join(lines(summarize(Store(database()), limits().max_evidence_hours))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
