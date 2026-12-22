# Working on this project

- Test first: `uv run pytest`, then `uv run ruff check .`. Tests use saved data and never touch the network.
- `match.py` stays pure. Only `apply.py` may call `CRM.update` or `CRM.create`, and only for an approved proposal.
- Billing SOP: an account with revenue and unpaid AR never changes parent. Keep it as it is, use a new or existing account for the new owner, and set `chow_current_account` on the old one.
- Notes on corrected accounts carry no date or name, so that the same finding always gives the same proposal. Never add one to an account the SOP protects.
- `verify.py` must not call `build_proposals`: it exists to catch mistakes in those rules.
- The CRM has no delete. Anything that creates must be safe to retry.
- `Proposal.fingerprint` decides whether something was already decided. Changing it re-opens every past decision.
- Every decision goes through `Store.finish` or `Store.reopen`, which write the log in the same transaction. The log table refuses edits and deletes.
- Approve all must never include low-confidence items. The server checks this, not only the page.
- Comparisons always put the truth (the website, or the account being kept) on the left and the CRM with its changes on the right.
- On the pages, red strikes out the old value, blue writes in the new one, and yellow means "look again". Keep those meanings.
- The token lives in `.env`. Never print, log or commit it. The CRM browser's address contains it.
