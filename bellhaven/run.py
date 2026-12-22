"""The daily command: read the website and CRM, then record proposals. Never writes to the CRM."""

import logging
import sys

import httpx

from bellhaven.config import settings
from bellhaven.crm import CRM, CRMError
from bellhaven.match import MatchError, build_proposals
from bellhaven.scrape import ScrapeError, fetch_locations
from bellhaven.store import Store

log = logging.getLogger("bellhaven")


def run(site: httpx.Client, crm: CRM, store: Store) -> dict[str, int]:
    # Everything is read before the store changes, so a failed run leaves the queue as it was.
    locations = fetch_locations(site)
    accounts = crm.accounts()
    proposals, clean = build_proposals(locations, accounts, crm.contacts())
    counts = store.sync(proposals)
    log.info(
        "%d locations, %d accounts, %d already right. Proposals: %d new, %d still waiting, %d no longer needed",
        len(locations), len(accounts), len(clean), counts["new"], counts["waiting"], counts["superseded"],
    )  # fmt: skip
    if counts["reappeared"]:
        log.warning("%d approved fixes look undone in the CRM. Someone may have reverted them.", counts["reappeared"])
    return counts


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    site_url, token, db_path = settings()
    try:
        with httpx.Client(base_url=site_url, timeout=30) as site:
            run(site, CRM(site_url, token), Store(db_path))
    except (ScrapeError, CRMError, MatchError) as error:
        log.error("Stopped without changing the queue: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
