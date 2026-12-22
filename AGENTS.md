# Working on this project

- Test first: `uv run pytest`, then `uv run ruff check .`. Tests use saved data and never touch the network.
- `match.py` stays pure. Only `apply.py` may call `CRM.update` or `CRM.create`, and only for an approved proposal.
- Billing SOP: an account with revenue and unpaid AR never changes parent. Keep it as it is, use a new or existing account for the new owner, and set `chow_current_account` on the old one.
- The CRM has no delete. Anything that creates must be safe to retry.
- `Proposal.fingerprint` decides whether something was already decided. Changing it re-opens every past decision.
- The token lives in `.env`. Never print, log or commit it. The CRM browser's address contains it.
