# Working on this project

- Test first: `uv run pytest -n auto`, then `uv run ruff check .`. Tests use saved or made-up data and never touch the network.
- `identity.py` and `match.py` stay pure. Only `apply.py` may call `CRM.update` or `CRM.create`, and only for an approved proposal.
- No rule may name a facility, account, address, person, amount or total from the data. `config.py` holds the operator, the pages and the limits. A test checks this.
- Comparisons answer True, False or None. None means one side is missing, and it is never evidence. Values this tool wrote are None too.
- If the evidence can't settle it, make a `question`. Never break a tie by id, list order or a missing parent. An answer is about the accounts that were shown: a new one, or changed facts, means asking again.
- After changing a rule, run `RANDOM_DAYS=1000 uv run pytest tests/test_random_days.py -n auto`. It invents websites, CRMs, decisions, hand edits and lost connections, and checks every write.
- Billing SOP: an account with revenue and unpaid AR never changes parent. Keep it as it is, use a new or existing account for the new owner, and set `chow_current_account` on the old one. An unreadable amount is not zero.
- Notes on corrected accounts carry no date or name, so that the same finding always gives the same proposal. Never add one to an account the SOP protects.
- `verify.py` must not call `build_plan`: it exists to catch mistakes in those rules. A decision explains only the exact difference it was about.
- The CRM has no delete. Anything that creates must be safe to retry, and a half-saved change must stay visible until it is finished.
- `Proposal.fingerprint` decides whether something was already decided. Changing it re-opens every past decision; `tests/fixtures/fingerprints.json` guards it. Put new facts in `facts` instead.
- Every decision goes through `Store.finish`, `Store.answer` or `Store.reopen`, which write the log in the same transaction. The log table refuses edits and deletes.
- Changing the tables: bump `VERSION` in `store.py`, add a step to `_migrate`, and test it on an old database.
- Only `Proposal.routine` items may be approved in bulk. The server checks this, not only the page.
- Comparisons always put the truth (the website, or the account being kept) on the left and the CRM with its changes on the right.
- On the pages, red strikes out the old value, blue writes in the new one, and yellow means "look again". Keep those meanings.
- The token lives in `.env`. Never print, log or commit it. The CRM browser's address contains it.
