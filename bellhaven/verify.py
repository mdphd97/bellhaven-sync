"""Check the CRM as it is now against the website, the billing SOP and the decisions made. Writes nothing to it.

It compares the records directly. Running the proposal rules again would hide any mistake in those rules.

Two answers, because they are different questions: is the work finished, and is the CRM right?
"""

import argparse
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from bellhaven.config import OPERATOR_PARENT, PARENT_SUFFIX, Limits, limits, settings
from bellhaven.crm import CRM, CRMError
from bellhaven.identity import (
    LINKS,
    billing,
    follow,
    is_po_box,
    is_replaced,
    norm_name,
    norm_street,
    norm_zip,
    same_area,
    same_care,
    same_phone,
    same_town,
    tidy,
)
from bellhaven.match import MatchError, facility_keys, usd
from bellhaven.scrape import Location, ScrapeError, Site, fetch_site, judge
from bellhaven.store import UNFINISHED, Row, Store, now

CHANGED_BY_OTHERS = {"lifetime_revenue", "outstanding_ar", "parent_name", "updated_at"}
FIELDS = {"name": "name", "parent_id": "parent", "status": "status", "billing_city": "city",
          "billing_state": "state", "billing_zip": "zip"}  # fmt: skip

OK, WRONG, WAITING, EXCEPTIONS, UNREADABLE = range(5)
EXIT_CODES = {
    OK: "Everything is decided and the CRM is right.",
    WRONG: "Something is wrong that nobody has accepted: a difference, a lost change, a half-saved change or an SOP breach.",
    WAITING: "Everything wrong already has a proposal, but some still need a decision.",
    EXCEPTIONS: "Only with --strict: differences remain that a reviewer chose to leave.",
    UNREADABLE: "The website or the CRM could not be read completely, so nothing was concluded.",
}


@dataclass
class Finding:
    kind: str  # missing, copies, field, unlisted, link, sop, sop_possible, undone or half_saved
    text: str
    account_id: str = ""
    facility: str = ""
    field: str = ""
    expected: str = ""
    accounts: tuple[str, ...] = ()  # copies: every account in use there
    state: str = "open"  # open, waiting for a decision, or accepted by one


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    info: list[str] = field(default_factory=list)  # differences nobody has to fix
    verified: list[str] = field(default_factory=list)  # facilities with one correct, active account
    facilities: int = 0
    unfinished: list[str] = field(default_factory=list)  # items without a final decision
    reconsider: list[str] = field(default_factory=list)  # decided, but the evidence changed since
    unread: list[str] = field(default_factory=list)  # why the website reading can't be trusted

    def of(self, state: str) -> list[Finding]:
        return [f for f in self.findings if f.state == state]

    @property
    def workflow(self) -> str:
        return "INCOMPLETE" if self.unfinished or self.reconsider or self.unread else "COMPLETE"

    @property
    def quality(self) -> str:
        if self.of("open") or self.of("waiting"):
            return "FAILED"
        return "WITH EXCEPTIONS" if self.findings else "CLEAN"

    def exit_code(self, strict: bool = False) -> int:
        if self.unread:
            return UNREADABLE
        if self.of("open"):
            return WRONG
        if self.of("waiting") or self.workflow == "INCOMPLETE":
            return WAITING
        return EXCEPTIONS if strict and self.findings else OK


def check(site: Site, accounts: list[dict], contacts: list[dict], store: Store) -> Report:
    accounts = [tidy(a) for a in accounts]
    rows = store.list()
    report = Report(facilities=len(site.locations), unread=list(site.problems))
    owners = [a["account_id"] for a in accounts if a["name"] == OPERATOR_PARENT and not is_replaced(a)]
    if len(owners) != 1:
        raise MatchError(f"Expected exactly one account named {OPERATOR_PARENT!r}, found {len(owners)}")
    correct = _against_site(report, site.locations, accounts, contacts, store, owners[0])
    _links(report, accounts)
    _decisions(report, accounts, store, correct)
    changes = ownership_changes([*store.observations(), (now(), accounts)])
    for c in changes:
        kind = "sop" if c.state == "confirmed" else "sop_possible"
        report.findings.append(Finding(kind, c.text, c.account_id, c.key, "parent_id"))
    for row in rows:
        title = row.proposal.title
        if row.status == "partial":
            text = f"{title}: only partly saved. {row.result}"
            report.findings.append(Finding("half_saved", text, row.created_id or row.proposal.account_id or ""))
        if row.status in UNFINISHED:
            report.unfinished.append(f"{title} ({row.status})")
        elif row.status == "rejected" and row.applies and row.new_evidence:
            report.reconsider.append(f"{title}: {'; '.join(row.new_evidence)}")
    _explain(report, rows)
    return report


# --- The CRM against the website ----------------------------------------------------------------------------------


def _against_site(
    report: Report, locations: list[Location], accounts: list[dict], contacts: list[dict], store: Store, owner: str
) -> dict[str, Location]:
    """Look up each location's accounts by hand. Returns the location each matched account belongs to."""
    parents = {a["parent_id"] for a in accounts}
    in_use = [
        a for a in accounts
        if not is_replaced(a) and not a["name"].endswith(PARENT_SUFFIX)
        and (a["billing_street"] or a["account_id"] not in parents)
    ]  # fmt: skip
    keys = facility_keys(locations)
    answers = store.choices()
    given = store.made() | {c.account_id: key for key, c in answers.items() if c.account_id}
    given = {account_id: key for account_id, key in given.items() if key in keys}
    people: dict[str, set[str]] = {}
    for c in contacts:
        if c["is_active"] is True:
            people.setdefault(c["account_id"], set()).add(norm_name(c["name"]))
    belongs: dict[str, Location] = {}
    for key, loc in zip(keys, locations, strict=True):
        place = norm_street(loc.street)
        neighbors = {
            norm_name(other.name) for other in locations
            if other is not loc and norm_street(other.street) == place and norm_zip(other.zip) == norm_zip(loc.zip)
        }  # fmt: skip
        separate = answers[key].separate if key in answers else []

        def mine(a: dict, key=key, separate=separate, neighbors=neighbors) -> bool:
            taken = given.get(a["account_id"], key) != key or norm_name(a["name"]) in neighbors
            return a["account_id"] not in separate and not taken

        there = [
            a for a in in_use
            if norm_street(a["billing_street"]) == place and same_area(a, loc.city, loc.state, loc.zip) and mine(a)
        ]  # fmt: skip
        there = there or [
            a for a in in_use
            if norm_name(a["name"]) == norm_name(loc.name) and same_town(a, loc.city, loc.state) and mine(a)
        ]  # fmt: skip
        there = there or [a for a in in_use if given.get(a["account_id"]) == key]
        right = [a for a in there if a["parent_id"] == owner and a["status"] == "Active"]
        belongs |= {a["account_id"]: loc for a in there}
        before = len(report.findings)
        if not there:
            report.findings.append(Finding("missing", f"{loc.name}: no account in use", facility=key))
            continue
        keep = there[0] if len(there) == 1 else right[0] if len(right) == 1 else None
        if not keep:
            ids = ", ".join(a["account_id"] for a in there)
            text = f"{loc.name}: {len(there)} accounts in use, and it is not settled which one counts ({ids})"
            report.findings.append(
                Finding("copies", text, facility=key, accounts=tuple(a["account_id"] for a in there))
            )
            continue
        report.findings += [
            Finding("copies", f"{loc.name}: {a['name']} ({a['account_id']}) is still in use besides {keep['account_id']}",
                    a["account_id"], key)
            for a in there if a is not keep
        ]  # fmt: skip
        report.findings += _wrong_fields(keep, loc, owner, key)
        if len(report.findings) == before:
            report.verified.append(loc.name)
        _informational(report, keep, loc, people.get(keep["account_id"], set()))
    if not report.unread:
        report.findings += [
            Finding("unlisted", f"{a['name']} ({a['account_id']}): active under Bellhaven but not on the website", a["account_id"])
            for a in in_use
            if a["parent_id"] == owner and _open_case(a) and a["account_id"] not in belongs
        ]  # fmt: skip
    return belongs


def _open_case(account: dict) -> bool:
    """In use, or waiting for a review while it has a balance that the SOP keeps in place."""
    return account["status"] == "Active" or (account["status"] == "Needs Review" and billing(account) != "clear")


def _expected(loc: Location, account: dict, owner: str) -> dict[str, str]:
    """What the website says each field should be. A town or zip only applies to an account billed at the building."""
    wanted = {"parent_id": owner, "status": "Active", "name": loc.name}
    if norm_street(account["billing_street"]) == norm_street(loc.street):
        wanted |= {"billing_city": loc.city, "billing_state": loc.state, "billing_zip": loc.zip}
    return wanted


def _wrong_fields(account: dict, loc: Location, owner: str, key: str) -> list[Finding]:
    alike = {"billing_city": str.lower, "billing_state": str.upper, "billing_zip": norm_zip}
    found = []
    for name, wanted in _expected(loc, account, owner).items():
        same = alike.get(name, str)
        if same(account[name]) == same(wanted):
            continue
        text = (
            "parent is not Bellhaven" if name == "parent_id"
            else f"{FIELDS[name]} is {account[name] or 'blank'}, the website "
            + ("lists it" if name == "status" else f"says {wanted}")
        )  # fmt: skip
        found.append(Finding("field", f"{loc.name}: {text}", account["account_id"], key, name, wanted))
    return found


def _informational(report: Report, account: dict, loc: Location, people: set[str]) -> None:
    street = account["billing_street"]
    if norm_street(street) != norm_street(loc.street):
        kind = "a PO box" if is_po_box(street) else street
        report.info.append(f"{loc.name}: billed at {kind}, not at the building. Left alone.")
    if same_phone(account["phone"], loc.phone) is False:
        report.info.append(f"{loc.name}: phone is {account['phone']}, the website says {loc.phone}")
    if loc.admin and people and norm_name(loc.admin) not in people:
        report.info.append(f"{loc.name}: the website's administrator, {loc.admin}, is not a contact")
    if same_care(account["care_type"], loc.care) is False:
        report.info.append(f"{loc.name}: care type is {account['care_type']}, the website lists {', '.join(loc.care)}")


# --- The CRM against itself and against the decisions -------------------------------------------------------------


def _links(report: Report, accounts: list[dict]) -> None:
    by_id = {a["account_id"]: a for a in accounts}
    for a in accounts:
        who = f"{a['name']} ({a['account_id']})"
        if is_replaced(a):
            end, problem = follow(by_id, a["account_id"])
            if problem and end in by_id and by_id[end]["status"] == "Inactive" and not is_replaced(by_id[end]):
                # The trail is whole. If the website still lists the facility, the closed account is reported by itself.
                report.info.append(f"{who}: replaced by {by_id[end]['name']} ({end}), which has been closed since")
            elif problem:
                shown = ", ".join(f"{link} {a[link]}" for link in LINKS if a[link])
                report.findings.append(Finding("link", f"{who}: {shown}, but {problem}", a["account_id"], field="link"))
        if a["duplicate_of_account"] and a["status"] != "Inactive":
            text = f"{who}: marked as a duplicate but still {a['status']}"
            report.findings.append(Finding("link", text, a["account_id"], field="status"))


def _decisions(report: Report, accounts: list[dict], store: Store, belongs: dict[str, Location]) -> None:
    """Every approved change must still be there, and accounts the SOP protects must be as they were."""
    by_id = {a["account_id"]: a for a in accounts}
    expected: dict[str, dict] = {}
    protected: dict[str, dict] = {}
    before_review: dict[str, str] = {}
    for entry in reversed(store.log()):
        if entry.action != "approved":
            continue
        p = entry.proposal
        # Notes are left out: people add to them, and a fix made by hand has none.
        # So are a new account's phone and care type, which people keep up to date in the CRM.
        kept_by_people = {"note"} if not p.create else {"note", "phone", "care_type"}
        changes = {k: v for k, v in (p.create or p.changes).items() if k not in kept_by_people}
        if p.kind.startswith("chow"):
            as_it_was = {k: v for k, v in p.before.items() if k not in CHANGED_BY_OTHERS}
            link = entry.account_id if p.create else p.changes["chow_current_account"]
            expected[p.account_id] = {**as_it_was, "chow_current_account": link}
            protected[p.account_id] = p.before
        if p.kind == "review":
            before_review[p.account_id] = p.before["parent_id"]
        if p.create or not p.kind.startswith("chow"):
            expected.setdefault(entry.account_id, {}).update(changes)
    for account_id, fields in expected.items():
        account = by_id.get(account_id)
        if not account:
            report.findings.append(Finding("undone", f"{account_id}: approved, but not in the CRM", account_id))
            continue
        who = f"{account['name']} ({account_id})"
        loc = belongs.get(account_id)
        today = _expected(loc, account, fields.get("parent_id", "")) if loc and account_id not in protected else {}
        for name, value in fields.items():
            # A value that was approved and has since been corrected to today's website is not a loss.
            if account.get(name) == value or (name in today and name != "parent_id" and account[name] == today[name]):
                continue
            # Someone closed an account after its facility left the website.
            if name == "status" and value == "Active" and not loc and account_id not in protected:
                continue
            # "Needs Review" asks someone to look into it. Closing the account, or giving it its new owner, is the answer.
            looked_into = account["status"] == "Inactive" or account["parent_id"] != before_review.get(account_id)
            if value == "Needs Review" and looked_into:
                continue
            text = f"{who}: {name} is {account.get(name) or 'blank'}, but {value or 'blank'} was approved"
            report.findings.append(Finding("undone", text, account_id, field=name, expected=str(value)))
        if before := protected.get(account_id):
            for name in ("lifetime_revenue", "outstanding_ar"):
                if account[name] != before[name]:
                    report.info.append(
                        f"{who}: {name.replace('_', ' ')} went from {usd(before[name])} to {usd(account[name])} since the "
                        "approval. This tool never writes amounts, so that is billing activity."
                    )


@dataclass
class OwnerChange:
    """An account that had, or may have had, a protected balance when it moved to another parent."""

    account_id: str
    name: str
    old: str  # parents, by name
    new: str
    seen: str  # when it was last read under the old parent
    found: str  # when it was first read under the new one
    revenue: object
    unpaid: object
    state: str  # confirmed, possible or unknown

    @property
    def key(self) -> str:
        return f"owner|{self.account_id}|{self.found}"

    @property
    def text(self) -> str:
        what = {
            "confirmed": "SOP violation: it moved with the same unpaid balance before and after.",
            "possible": "Possible SOP violation: it had an unpaid balance when last seen, and nothing shows it was paid first.",
            "unknown": "Possible SOP violation: its balance just before the move is not known.",
        }[self.state]
        return (
            f"{self.name} ({self.account_id}): {what} From {self.old or 'no parent'} (last seen {self.seen[:10]}, "
            f"{usd(self.revenue)} revenue, {usd(self.unpaid)} unpaid) to {self.new or 'no parent'} (found {self.found[:10]})."
        )


def ownership_changes(
    observations: Iterable[tuple[str, list[dict]]], max_gap_hours: float = Limits.max_evidence_hours
) -> list[OwnerChange]:
    """Compare every reading of the CRM with the one before, for all accounts, and return each move that needs a look.

    A move is fine if the last reading before it showed that nothing was protected.
    """
    last: dict[str, dict] = {}  # the account as last read, and when
    known: dict[str, dict] = {}  # the last readable amounts under the same parent
    found = []
    for at, accounts in observations:
        for a in accounts:
            account_id, now = a["account_id"], {**a, "at": at}
            before = last.get(account_id)
            if before and before["parent_id"] != a["parent_id"]:
                amounts = known.pop(account_id, {"lifetime_revenue": None, "outstanding_ar": None})
                gap = datetime.fromisoformat(at) - datetime.fromisoformat(before["at"])
                was = billing(before)
                if was == "protected":
                    same = billing(a) == "protected" and a["outstanding_ar"] == before["outstanding_ar"]
                    state = "confirmed" if same else "possible"
                elif was == "unknown" or (gap > timedelta(hours=max_gap_hours) and before["lifetime_revenue"] > 0):
                    state = "unknown"  # unreadable, or nobody looked for long enough that a bill could have come up
                else:
                    state = ""
                if state:
                    found.append(
                        OwnerChange(
                            account_id, before["name"], before["parent_name"], a["parent_name"], before["at"], at,
                            amounts["lifetime_revenue"], amounts["outstanding_ar"], state,
                        )
                    )  # fmt: skip
            last[account_id] = now
            if billing(a) != "unknown":
                known[account_id] = now
    return found


# --- Which differences someone already decided on -----------------------------------------------------------------


def _covers(row: Row, finding: Finding, rows: list[Row]) -> bool:
    """Whether a proposal is about exactly this difference. Being about the same account is not enough."""
    p = row.proposal
    if p.place.get("key", "").startswith("owner|") and not finding.kind.startswith("sop"):
        return False  # about how an account moved, and nothing else
    same_place = p.place.get("key", "").split("|billing|")[0] == finding.facility != ""
    match finding.kind:
        case "field" if p.kind == "update":
            return p.account_id == finding.account_id and p.changes.get(finding.field) == finding.expected
        case "field" if p.kind in ("chow_create", "question"):
            about = p.account_id == finding.account_id or finding.account_id in {o["account_id"] for o in p.options}
            return about and finding.field in ("parent_id", *(["name", "status"] if p.kind == "question" else ["name"]))
        case "missing":
            return p.kind in ("create", "question") and same_place
        case "copies" if finding.account_id:
            return (
                p.account_id == finding.account_id
                and p.kind in ("duplicate", "chow_link")
                or (same_place and p.kind == "question")
            )
        case "copies" if row.status == "rejected" and p.kind != "question":
            # Rejecting one proposal says nothing about the other accounts. All but one must have been turned down too.
            turned_down = {
                r.proposal.account_id for r in rows if r.status == "rejected" and r.proposal.kind in ("duplicate", "chow_link")
            }  # fmt: skip
            return same_place and len(set(finding.accounts) - turned_down) <= 1
        case "copies":
            return same_place and p.kind in ("question", "duplicate", "chow_create", "update", "chow_link")
        case "unlisted":
            return p.account_id == finding.account_id and p.kind in ("review", "chow_link", "question")
        case "sop" | "sop_possible":
            return p.kind == "question" and p.place.get("key") == finding.facility
    return False


def _explain(report: Report, rows: list[Row]) -> None:
    waiting = [r for r in rows if r.status in UNFINISHED or (r.status == "rejected" and r.new_evidence)]
    # An answered question is done with, but what follows from it may still be on its way.
    accepted = [r for r in rows if r.status == "rejected" and not r.new_evidence]
    for finding in report.findings:
        if any(_covers(r, finding, rows) for r in waiting):
            finding.state = "waiting"
        elif any(_covers(r, finding, rows) for r in accepted):
            finding.state = "accepted"


def show(report: Report, strict: bool) -> int:
    print(f"Workflow: {report.workflow}")
    print(f"Data quality: {report.quality}")
    print(f"Verified: {len(report.verified)} of {report.facilities} communities have one correct, active account")
    for heading, items in (
        ("The website could not be read completely", report.unread),
        ("Wrong, and nobody has accepted it", [f.text for f in report.of("open")]),
        ("Wrong, with a proposal waiting", [f.text for f in report.of("waiting")]),
        ("Different, and left that way by a reviewer", [f.text for f in report.of("accepted")]),
        ("Without a final decision", report.unfinished),
        ("Decided, but the evidence has changed since", report.reconsider),
        ("For information", report.info),
    ):  # fmt: skip
        if items or heading.startswith("Wrong, and"):
            print(f"\n{heading}: {len(items)}")
            for item in items:
                print(f"  - {item}")
    code = report.exit_code(strict)
    print(f"\nExit code {code}: {EXIT_CODES[code]}")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bellhaven.verify", description="Check the CRM against the website, the billing SOP and past decisions.",
        epilog="Exit codes: " + " ".join(f"{code}: {text}" for code, text in EXIT_CODES.items()),
    )  # fmt: skip
    parser.add_argument("--strict", action="store_true", help="also fail for differences that a reviewer accepted")
    strict = parser.parse_args(argv).strict
    site_url, token, db_path = settings()
    store = Store(db_path)
    try:
        with httpx.Client(base_url=site_url, timeout=30) as client:
            site = fetch_site(client)
        earlier = store.last_complete()
        judge(site, earlier.site if earlier else None, limits().max_drop_percent)
        crm = CRM(site_url, token)
        report = check(site, crm.accounts(), crm.contacts(), store)
    except (ScrapeError, CRMError, MatchError) as error:
        print(f"Could not check: {error}")
        return UNREADABLE
    return show(report, strict)


if __name__ == "__main__":
    sys.exit(main())
