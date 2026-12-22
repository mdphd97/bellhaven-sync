# Bellhaven CRM sync

Bellhaven's website says which communities it runs. The CRM is supposed to agree, and it drifts. This tool compares the two every day and writes down each difference it finds. A person approves or rejects each one, and only the approved ones are saved.

<picture>
  <source media="(max-width: 500px)" srcset="docs/findings-phone.png">
  <img src="docs/findings.png" width="830" alt="Every Bellhaven community in the CRM, marked up like an edited page. Wrong names are struck out in red with the right name in blue: Sunny Acres Retirement Home becomes Bellhaven Willow Creek. Duplicates are struck out. Alliance, Coldwater, Sandusky and Kettering are marked in yellow for a person to look at.">
</picture>

Red comes out of the CRM, blue goes in, and yellow needs a person to look at it.

## Reviewing a change

<img src="docs/review.png" width="830" alt="The review page. A list of findings on the left; on the right, Cedar Trail of Zanesville with the website's values beside the CRM's, the old name and owner struck out in red and the new ones in blue, above the Approve and Reject buttons.">

The website is on the left and the CRM is on the right, with the change marked where it would land. Each decision is logged with the reviewer's name and the old values. Once an item is decided, later runs don't ask again.

## How do we know two records are the same place?

By the street address. Names change when a building is sold: nothing about "Sunny Acres Retirement Home" suggests it is now Bellhaven Willow Creek, except that both are at the same address. "NW Sylvania Ave" and "Northwest Sylvania Avenue" count as the same street. If no address matches, the name, phone and town all have to agree.

Kettering is the hard one. It has three accounts at one address, and none of them belongs to Bellhaven. The tool keeps the one with no other owner, says it isn't sure, and leaves it out of "Approve all".

## When an account can't be moved

Tiffin belongs to Bellhaven now, but the CRM has it under Cedar Trail, with $84,000 of past revenue and $12,400 unpaid. Moving it would move that debt to the wrong owner. The billing SOP covers this: if an account has both revenue and unpaid bills, leave it exactly as it is, open a new one under the new owner, and link the old one to it.

The tool checks this rule when it writes the proposal and again when someone approves it.

## What approving does

| When the tool finds | Approving it |
|---|---|
| Wrong name, address or owner | Corrects it and leaves a note with the old values |
| Wrong owner, with revenue and unpaid bills | Opens a new account and links the old one to it |
| Two or more accounts for one place | Marks the extras inactive and points them to the one we keep |
| On the website, missing from the CRM | Creates the account |
| On the website, but inactive in the CRM | Makes it active again |
| In the CRM, gone from the website | Asks for a review. If the SOP applies and the new owner already has an account there, links to that instead |

## Run it

You need [uv](https://docs.astral.sh/uv/), which installs everything else.

```bash
cp .env.example .env               # then add your API token as CRM_TOKEN

uv run python -m bellhaven.run     # compare the website and the CRM, queue what differs
uv run python -m bellhaven.app     # review the queue at http://127.0.0.1:8000
uv run python -m bellhaven.verify  # check the CRM against the website, the SOP and past decisions
uv run pytest                      # no token or network needed
```

Only approving something on the review page changes the CRM. To compare every morning at 6, install [schedule/crontab](schedule/crontab).

## What happens when you press Approve

The tool reads the account again first. If anyone has changed it since the proposal was written, nothing is saved. After saving, it reads the account back to make sure the change is there. The CRM has no delete button, so if creating an account fails halfway, the retry looks for that account before making another.

## What it doesn't do

- Your name is typed in, not checked. That suits a small team that trusts each other, and the CRM itself only sees one API token.
- Decisions are kept in a file on one computer, which is why the schedule is cron and not GitHub Actions.
- Different phone numbers are shown but not corrected.
- Contacts stay on the duplicate account.
- Two communities at the same street address would be mixed up.
- Accounts protected by the SOP get no note, because they have to stay as they are. `verify` only knows about them once their proposal is approved.

## Finding your way around the code

```
bellhaven/
  scrape.py   reads every community from the website, and stops if any seem to be missing
  match.py    the rules: what differs, and what to do about it
  store.py    the queue, the decisions and the log
  apply.py    the only file that writes to the CRM
  verify.py   checks the finished CRM record by record
  app.py      the review page
```

[WRITEUP.md](WRITEUP.md) explains the harder calls. The typeface is Atkinson Hyperlegible Next, used under the [SIL Open Font License](bellhaven/static/atkinson-LICENSE.txt). It keeps 0 and O apart, which helps when you're reading account ids.
