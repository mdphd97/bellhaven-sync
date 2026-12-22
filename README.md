# Bellhaven CRM sync

Compares Bellhaven's website with the CRM every day and proposes corrections. A reviewer approves or rejects each one on a local page. Only approved changes are written to the CRM.

## Set up

Needs [uv](https://docs.astral.sh/uv/), which installs Python and the dependencies.

```bash
cp .env.example .env   # then put your API token in CRM_TOKEN
```

## Use

```bash
uv run python -m bellhaven.run
```

Reads the site and the CRM and adds proposals. It is safe to repeat: decided items never come back.

```bash
uv run python -m bellhaven.app
```

Opens the review page at http://127.0.0.1:8000.

- **Your name** is asked for once per browser and saved with every decision. It is a label for a trusted team, not a login.
- **Search** finds a facility by name, address, zip, owner or account id, whatever its status, including ones that need no change.
- **Approve all** works on the whole list, one group, or search results. It asks first, stops at the first failure, and leaves low-confidence items for a person.
- **Move back to waiting** undoes a rejection. An approval can't be undone here, but the log keeps the old values.
- **Log** shows every decision and daily run by date: who, what, and the old and new values. Entries can only be added.

```bash
uv run python -m bellhaven.verify
```

Checks the CRM as it is now against the website, the billing SOP and the approved decisions. It lists anything wrong and anything still waiting, and changes nothing in the CRM.

```bash
uv run pytest
```

Runs the tests against saved copies of the site and CRM. No network or token needed.

To run it daily, see [schedule/crontab](schedule/crontab).

## How it works

| File | Job |
|---|---|
| `bellhaven/scrape.py` | Reads every community from the website. Stops if anything looks incomplete. |
| `bellhaven/match.py` | The rules. Turns locations and accounts into proposals. No network, no writes. |
| `bellhaven/store.py` | Remembers proposals and decisions in SQLite, and keeps the log. |
| `bellhaven/run.py` | The daily command. Cannot write to the CRM. |
| `bellhaven/apply.py` | Carries out a decision. The only file that writes to the CRM. |
| `bellhaven/verify.py` | Checks the final CRM. Compares records directly instead of reusing the proposal rules. |
| `bellhaven/view.py` | Turns a proposal into what the pages show, and does the searching. |
| `bellhaven/app.py` | The review page and the log page. |

### Matching

An account matches a location when the street is the same after expanding abbreviations ("NW Sylvania Ave" is "Northwest Sylvania Avenue"), and the zip or the town agrees. Names are not used here because they change after a sale. If no address matches, the same name, phone and town together count as a match.

| Finding | What approving does |
|---|---|
| Wrong name, address or parent | Corrects those fields and adds a note with the old values |
| On the website, but not `Active` in the CRM | Sets it back to `Active` |
| Wrong parent, with revenue **and** unpaid AR | Keeps the old account, creates one under Bellhaven, and links the old one with `chow_current_account` |
| Several accounts for one facility | Marks the extras `Inactive` and sets `duplicate_of_account` |
| On the website, not in the CRM | Creates the account |
| In the CRM under Bellhaven, not on the website | Sets `Needs Review` with a note. If a new owner already has an account at that address and the SOP applies, links to it instead |

When several accounts share an address, the one to keep is chosen by, in order: active, already under Bellhaven, has revenue, phone matches the website, administrator matches the website. If none of these separates them, the proposal is marked low confidence.

### Safeguards when approving

- The account is read again first. If anything changed since the proposal, nothing is written.
- An account protected by the billing SOP is never moved, even if a proposal asks for it.
- The CRM has no delete, so a retry looks for the account it may already have created.
- Every write is read back to confirm it was saved.

## Known limits

- Decisions live in `bellhaven.db` on one computer. That is why the schedule is cron and not GitHub Actions, where each run starts with an empty disk.
- Reviewer names are typed, not verified. The CRM sees every change as coming from one API token.
- Accounts protected by the billing SOP get no note, because they have to stay as they are. The log has the details.
- `verify` learns about SOP accounts from the approved decisions, so it can't tell if one was moved by hand before that.
- Phone differences are shown as evidence but not corrected.
- Contacts on duplicate accounts are not moved.
- Two communities listed at the same street address would be confused with each other.

The typeface is Atkinson Hyperlegible Next, chosen because it keeps characters such as 0 and O apart in account ids. It is used under the [SIL Open Font License](bellhaven/static/atkinson-LICENSE.txt).
