"""Turns proposals into what the pages show. Nothing here reads or writes data."""

from datetime import date, datetime

from bellhaven.identity import norm_street, words
from bellhaven.match import Proposal, usd
from bellhaven.report import KINDS
from bellhaven.store import Row

STATUS_LABELS = {
    "pending": "Waiting", "partial": "Half saved", "failed": "Failed", "deferred": "Deferred", "approved": "Approved",
    "rejected": "Rejected", "answered": "Answered", "superseded": "No longer needed", "applying": "Being saved",
}  # fmt: skip
GROUPS = KINDS
FIELD_LABELS = {
    "name": "Name", "parent_id": "Parent", "billing_street": "Street", "billing_city": "City",
    "billing_state": "State", "billing_zip": "Zip", "care_type": "Care", "status": "Status", "phone": "Phone",
    "note": "Note", "duplicate_of_account": "Duplicate of", "chow_current_account": "Current account",
}  # fmt: skip
ACTIONS = {
    "approved": "Approved", "rejected": "Rejected", "failed": "Failed", "reopened": "Moved back to waiting",
    "deferred": "Put aside", "partial": "Only partly saved", "answered": "Answered",
    "new_evidence": "Found new evidence on a decided item",
    "run": "Checked the website", "run_failed": "Could not finish",
}  # fmt: skip
OPEN_FIRST = ("pending", "partial", "failed")
ACCOUNT_LINKS = {"duplicate_of_account", "chow_current_account"}
OUR_PARENT = "Bellhaven Senior Living"


def record(proposal: Proposal) -> dict:
    """The account this is about, or the website's own details when there isn't one yet."""
    if proposal.kind == "create":
        return proposal.create
    place = proposal.place
    return proposal.before or {"name": place["name"], "billing_city": place["city"], "billing_state": place["state"]}


def facility(proposal: Proposal) -> str:
    return record(proposal)["name"]


def town(proposal: Proposal) -> str:
    return f"{record(proposal)['billing_city']}, {record(proposal)['billing_state']}"


def by_facility(rows: list[Row]) -> dict[str, Row]:
    """The item to open for each facility: one that still needs a decision, if there is any."""
    found: dict[str, Row] = {}
    for row in in_order(rows):
        key = row.proposal.place.get("key", "").split("|billing|")[0]
        if key and row.status != "superseded" and (key not in found or found[key].status not in OPEN_FIRST):
            found[key] = row
    return found


def gist(proposal: Proposal) -> str:
    """A few words that tell similar items apart in the list."""
    if proposal.kind == "update":
        return ", ".join(FIELD_LABELS[k] for k in proposal.changes if k != "note")
    if proposal.kind == "duplicate":
        return proposal.before["parent_name"].replace(" (Parent Account)", "") or "No parent"
    if proposal.kind == "question":
        return f"{len(proposal.options)} accounts" if len(proposal.options) > 1 else ""
    return ""


def changes(proposal: Proposal) -> list[dict]:
    """Each field that approving sets, with its value now and after."""
    before = proposal.before or {}
    rows = []
    for name, value in (proposal.create or proposal.changes).items():
        now = "" if proposal.create else before.get(name, "")
        if name == "parent_id":
            now, value = ("" if proposal.create else before["parent_name"].replace(" (Parent Account)", "")), OUR_PARENT
        rows.append({"field": FIELD_LABELS[name], "now": now, "after": value, "is_account": name in ACCOUNT_LINKS})
    return [r for r in rows if r["now"] or r["after"]]


def sheet(proposal: Proposal) -> list[dict]:
    """The existing account, one row per field, with corrections marked on the CRM's value."""
    if proposal.kind == "create" or proposal.options:
        return []
    todo = {c["field"]: c for c in changes(proposal)} if not proposal.create else {}
    rows = []
    for e in proposal.evidence:
        now = "" if e["crm"] == "None" else e["crm"]
        parts = ["City", "State", "Zip"] if e["field"] == "City, state, zip" else [e["field"]]
        edits = [todo.pop(p) for p in parts if p in todo]
        after = ""
        if edits:
            after = edits[0]["after"]
            if len(parts) > 1:
                new = {**proposal.before, **proposal.changes}
                after = f"{new['billing_city']}, {new['billing_state']} {new['billing_zip']}"
        if edits:
            verdict = "Corrected"
        elif e["other"].startswith("Not "):
            verdict = ""
        elif e["agrees"] is None:
            verdict = "Can't compare"
        elif e["agrees"]:
            verdict = "Matches"
        else:
            verdict = "Differs, left as it is" if proposal.kind in ("update", "address") else "Differs"
        rows.append({
            "field": e["field"], "now": now, "after": after, "kept": e.get("kept", ""), "other": e["other"],
            "verdict": verdict, "is_account": False,
        })  # fmt: skip
    blank = {"kept": "", "other": "", "verdict": ""}
    rows += [{**c, **blank, "verdict": "Added" if not c["now"] else "Changed"} for c in todo.values()]
    return rows


def _haystack(values: list) -> str:
    text = " ".join(str(v) for v in values if v)
    # Both spellings, so "Ln" finds "Lane" and the other way round.
    return " ".join(words(text)) + " " + norm_street(text)


def _found(query: str, haystack: str) -> bool:
    terms = words(query)
    return bool(terms) and all(t in haystack or norm_street(t) in haystack for t in terms)


def matches(row: Row, query: str) -> bool:
    proposal = row.proposal
    # The result holds the id of an account that approving created.
    values = [proposal.account_id, row.created_id, row.result, *(record(proposal).values())]
    for e in proposal.evidence:
        values += [e["other"], e["crm"]]
    for option in proposal.options:
        values += [option["account_id"], *(r["crm"] for r in option["rows"])]
    values += (proposal.create or proposal.changes).values()
    return _found(query, _haystack(values))


def matches_account(details: dict, query: str) -> bool:
    return _found(query, _haystack(list(details.values())))


def in_order(rows: list[Row]) -> list[Row]:
    """The order the list shows them in: by group, then by id."""
    order = list(GROUPS)
    return sorted(rows, key=lambda r: (order.index(r.proposal.kind), r.id))


def local(stamp: str) -> datetime:
    """Times are stored in UTC and shown in this computer's time zone."""
    return datetime.fromisoformat(stamp).astimezone()


def day(value: date) -> str:
    return f"{value.day} {value:%B %Y}"


def when(stamp: str) -> str:
    at = local(stamp)
    return f"{day(at)} at {at:%H:%M}"


def money(amount: object) -> str:
    return usd(amount)
