"""Check the CRM as it is now against the website, the billing SOP and the decisions made. Writes nothing to it.

It compares the records directly. Running the proposal rules again would hide any mistake in those rules.
"""

import sys

import httpx

from bellhaven.apply import is_current
from bellhaven.config import settings
from bellhaven.crm import CRM, CRMError
from bellhaven.match import (
    Matcher,
    MatchError,
    Proposal,
    candidates,
    is_po_box,
    needs_chow,
    norm_street,
)
from bellhaven.scrape import Location, ScrapeError, fetch_locations
from bellhaven.store import Store

LINKS = ("duplicate_of_account", "chow_current_account")
CHANGED_BY_OTHERS = {"lifetime_revenue", "outstanding_ar", "parent_name", "updated_at"}


def check(locations: list[Location], accounts: list[dict], store: Store) -> tuple[list[str], list[str], list[str]]:
    """Return (problems, items still waiting, items rejected)."""
    rows = store.list()
    waiting = [r.proposal for r in rows if r.status in ("pending", "applying", "failed")]
    rejected = [r.proposal for r in rows if r.status == "rejected"]
    # A difference someone still has to decide on, or chose to keep, is not a problem.
    explained = {_key(p) for p in waiting + rejected}
    problems = [text for keys, text in _differences_from_site(locations, accounts) if not keys & explained]
    problems += _broken_links(accounts) + _lost_decisions(accounts, store)
    return problems, [p.title for p in waiting], [p.title for p in rejected]


def _key(proposal: Proposal) -> str:
    return proposal.account_id or norm_street(proposal.create["billing_street"])


def _differences_from_site(locations: list[Location], accounts: list[dict]) -> list[tuple[set[str], str]]:
    matcher = Matcher(accounts, [])
    found, matched = [], set()
    for loc in locations:
        copies = candidates(loc, matcher.live)
        ids = {a["account_id"] for a in copies}
        matched |= ids
        if not copies:
            found.append(({norm_street(loc.street)}, f"{loc.name}: no account in use"))
        elif len(copies) > 1:
            found.append((ids, f"{loc.name}: {len(copies)} accounts in use ({', '.join(sorted(ids))})"))
        else:
            found += [(ids, f"{loc.name}: {text}") for text in _wrong_fields(copies[0], loc, matcher.parent_id)]
    for a in matcher.live:
        if a["parent_id"] == matcher.parent_id and a["status"] == "Active" and a["account_id"] not in matched:
            found.append(({a["account_id"]}, f"{a['name']}: active under Bellhaven but not on the website"))
    return found


def _wrong_fields(account: dict, loc: Location, parent_id: str) -> list[str]:
    wrong = [] if account["parent_id"] == parent_id else ["parent is not Bellhaven"]
    if account["status"] != "Active":
        wrong.append(f"status is {account['status']}, the website lists it")
    street = account["billing_street"]
    pairs = [
        ("name", account["name"], loc.name),
        ("city", account["billing_city"].lower(), loc.city.lower()),
        ("state", account["billing_state"], loc.state),
        ("zip", account["billing_zip"], loc.zip),
        # A PO Box is left alone on purpose.
        ("street", norm_street(street), norm_street(street if is_po_box(street) else loc.street)),
    ]
    return wrong + [f"{name} is {crm or 'blank'}, the website says {site}" for name, crm, site in pairs if crm != site]


def _broken_links(accounts: list[dict]) -> list[str]:
    by_id = {a["account_id"]: a for a in accounts}
    broken = []
    for a in accounts:
        who = f"{a['name']} ({a['account_id']})"
        for link in LINKS:
            target = by_id.get(a[link])
            if a[link] and not (target and is_current(target)):
                broken.append(f"{who}: {link} points to {a[link]}, which is not in use")
        if a["duplicate_of_account"] and a["status"] != "Inactive":
            broken.append(f"{who}: marked as a duplicate but still {a['status']}")
    return broken


def _lost_decisions(accounts: list[dict], store: Store) -> list[str]:
    """Every approved change must still be there, and accounts the SOP protects must be as they were."""
    by_id = {a["account_id"]: a for a in accounts}
    expected: dict[str, dict] = {}
    parent_before: dict[str, str] = {}
    for entry in reversed(store.log()):
        if entry.action != "approved":
            continue
        p = entry.proposal
        # Notes are left out: people add to them, and a fix made by hand has none.
        changes = {k: v for k, v in (p.create or p.changes).items() if k != "note"}
        if p.kind.startswith("chow"):
            as_it_was = {k: v for k, v in p.before.items() if k not in CHANGED_BY_OTHERS}
            link = entry.account_id if p.create else p.changes["chow_current_account"]
            expected[p.account_id] = {**as_it_was, "chow_current_account": link}
        if p.create or not p.kind.startswith("chow"):
            expected.setdefault(entry.account_id, {}).update(changes)
        if p.before:
            parent_before[p.account_id] = p.before["parent_id"] if needs_chow(p.before) else ""
    lost = []
    for account_id, fields in expected.items():
        account = by_id.get(account_id)
        if not account:
            lost.append(f"{account_id}: approved, but not in the CRM")
            continue
        who = f"{account['name']} ({account_id})"
        lost += [
            f"{who}: {name} is {account[name] or 'blank'}, but {value or 'blank'} was approved"
            for name, value in fields.items() if account[name] != value
        ]  # fmt: skip
        if parent_before.get(account_id, "") not in ("", account["parent_id"]):
            lost.append(f"{who}: Billing SOP: its parent changed although it has revenue and unpaid AR")
    return lost


def report(problems: list[str], waiting: list[str], rejected: list[str]) -> int:
    """Print the result. Returns 0 only when nothing is wrong and nothing is waiting."""
    for heading, items in (
        ("Problems", problems), ("Still waiting for a decision", waiting), ("Rejected, so left as it is", rejected),
    ):  # fmt: skip
        print(f"{heading}: {len(items)}")
        for item in items:
            print(f"  - {item}")
    return 1 if problems or waiting else 0


def main() -> int:
    site_url, token, db_path = settings()
    try:
        with httpx.Client(base_url=site_url, timeout=30) as site:
            locations = fetch_locations(site)
        accounts = CRM(site_url, token).accounts()
        result = check(locations, accounts, Store(db_path))
    except (ScrapeError, CRMError, MatchError) as error:
        print(f"Could not check: {error}")
        return 1
    print(f"Checked {len(locations)} locations against {len(accounts)} accounts.")
    return report(*result)


if __name__ == "__main__":
    sys.exit(main())
