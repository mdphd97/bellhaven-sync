"""The daily command: read the website and CRM, then record proposals. Never writes to the CRM."""

import logging
import os
import sys

import httpx

from bellhaven import lock
from bellhaven.config import Limits, limits, settings
from bellhaven.crm import CRM, CRMError
from bellhaven.match import MatchError, Proposal, build_plan, usd
from bellhaven.scrape import ScrapeError, Site, fetch_site, judge
from bellhaven.store import DAILY_RUN, Store, now
from bellhaven.verify import OwnerChange, ownership_changes

log = logging.getLogger("bellhaven")

PROBLEMS = (ScrapeError, CRMError, MatchError)


def run(
    site: httpx.Client, crm: CRM, store: Store, max_drop: float = Limits.max_drop_percent, actor: str = DAILY_RUN
) -> dict[str, int]:
    """Read everything again and compare."""

    def read() -> tuple[Site, str]:
        at = now()
        reading = fetch_site(site)
        earlier = store.last_complete()
        judge(reading, earlier.site if earlier else None, max_drop)
        return reading, at

    return _logged(store, actor, lambda: _compare(crm, store, *read(), actor=actor))


def refresh(crm: CRM, store: Store) -> None:
    """Compare the CRM as it is now with the website as last read, so that a decision shows its effect at once."""
    if seen := store.latest():
        _compare(crm, store, seen.site, seen.site_at, refreshed=True)


def _owner_question(change: OwnerChange, account: dict) -> Proposal:
    """Someone moved an account that may have had a protected balance. Only a person can find out if that was right."""
    return Proposal(
        kind="question",
        title=f"{change.name}: did it move with bills unpaid?",
        reason=f"{change.text} This tool did not move it. Ask billing whether the balance was paid before the move. If it "
        "was, or the move was agreed, leave it and say so. If not, it has to be put right in the CRM.",
        evidence=[
            {"field": "Parent", "other": change.old or "None", "crm": change.new or "None", "agrees": False},
            {"field": "Last seen", "other": change.seen[:10], "crm": change.found[:10], "agrees": None},
            {"field": "Unpaid", "other": usd(change.unpaid), "crm": usd(account["outstanding_ar"]), "agrees": None},
        ],
        against="Before the move",
        account_id=change.account_id,
        before=account,
        confidence="low",
        basis="A person has to decide this one.",
        facts={"website": {}, "accounts": {}},  # a later payment doesn't change what happened
        place={
            "key": change.key, "name": change.name, "city": account["billing_city"], "state": account["billing_state"],
        },
    )  # fmt: skip


def _logged(store: Store, actor: str, work) -> dict[str, int]:
    try:
        return work()
    except PROBLEMS as error:
        store.log_run("run_failed", str(error), actor)
        raise
    except Exception as error:
        store.log_run("run_failed", f"Unexpected error ({type(error).__name__}). Details are in run.log.", actor)
        raise


def _compare(
    crm: CRM, store: Store, site: Site, site_at: str, *, refreshed: bool = False, actor: str = DAILY_RUN
) -> dict[str, int]:
    # Everything is read before the store changes, so a failed run leaves the queue as it was.
    read_at = now()
    accounts, contacts = crm.accounts(), crm.contacts()
    plan = build_plan(
        site.locations, accounts, contacts, complete=site.complete, news=site.news,
        choices=store.choices(), wrote=store.wrote(), declined=store.declined(), made=store.made(),
    )  # fmt: skip
    present = {a["account_id"]: a for a in accounts}
    moves = ownership_changes([*store.observations(), (read_at, accounts)])
    plan.proposals += [_owner_question(m, present[m.account_id]) for m in moves if m.account_id in present]
    counts = store.sync(plan, read_at)
    changes = store.save_snapshot(site, site_at, accounts, contacts, plan, read_at=read_at, refreshed=refreshed)
    if refreshed:
        return counts
    summary = (
        f"{len(site.locations)} locations, {len(accounts)} accounts, {len(plan.clean)} already right. "
        f"Proposals: {counts['new']} new, {counts['waiting']} still waiting, {counts['superseded']} no longer needed."
    )
    moved = [f"{len(changes[k])} {k}" for k in ("new", "back", "changed", "missing") if changes[k]]
    if moved and not changes["first"]:
        summary += f" On the website since the last complete reading: {', '.join(moved)}."
    if changes["accounts_added"]:
        summary += f" Added to the CRM by someone else: {', '.join(changes['accounts_added'])}."
    if counts["reappeared"]:
        summary += f" {counts['reappeared']} approved fixes look undone in the CRM; someone may have reverted them."
    if counts["again"]:
        summary += f" {counts['again']} approved before and needed again."
    if counts["new_evidence"]:
        summary += f" {counts['new_evidence']} decided items have new evidence."
    if counts["held"]:
        summary += f" {counts['held']} held back until a half-saved change is finished."
    if not site.complete:
        summary += f" The website reading is not complete, so no account was treated as gone: {' '.join(site.problems)}"
    store.log_run("run", summary, actor)
    log.info(summary)
    return counts


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    site_url, token, db_path = settings()
    os.umask(0o077)  # the database and its log are nobody else's business
    held = lock.hold(f"{db_path}.run.lock")
    if not held:
        log.error("Another run is still going, so this one stopped.")
        return 1
    with held:
        try:
            with httpx.Client(base_url=site_url, timeout=30) as site:
                run(site, CRM(site_url, token), Store(db_path), limits().max_drop_percent)
        except PROBLEMS as error:
            log.error("Stopped without changing the queue: %s", error)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
