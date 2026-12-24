# Bellhaven CRM sync

Bellhaven's website says which communities it runs. The CRM is supposed to agree, and it drifts. This tool compares the two every day and writes down each difference it finds. A person approves or rejects each one, and only the approved ones are saved.

<picture>
  <source media="(max-width: 500px)" srcset="docs/findings-phone.png">
  <img src="docs/findings.png" width="830" alt="Every Bellhaven community in the CRM on Dec 22, 2026, marked up like an edited page. Wrong names are struck out in red with the right name in blue: Sunny Acres Retirement Home becomes Bellhaven Willow Creek. Duplicates are struck out. Alliance, Coldwater, Sandusky and Kettering are marked in yellow for a person to look at.">
</picture>

Red comes out of the CRM, blue goes in, and yellow needs a person to look at it.

## Reviewing a change

<img src="docs/review.png" width="830" alt="The review page. A line of totals across the top; a list of findings on the left; on the right, Cedar Trail of Zanesville with the website's values beside the CRM's, the old name and owner struck out in red and the new ones in blue, above the Approve, Reject and Decide later buttons.">

The website is on the left and the CRM is on the right, with the change marked where it would land. Each item says how sure the tool is, why, and what it would cost to be wrong. Rejecting needs a reason. Each decision is logged with the reviewer's name, the evidence at the time and the old values, and later runs don't ask again. If the facts change after a rejection, the item is flagged but stays rejected until someone reopens it.

Only respelled names and a zip that everything else confirms can be approved together. Everything else is one at a time.

## How do we know two records are the same place?

We start with the street address, because names change when a building is sold. Nothing about "Sunny Acres Retirement Home" suggests it is now Bellhaven Willow Creek, except that both are at the same address. "NW Sylvania Ave" and "Northwest Sylvania Avenue" count as the same street. If no address matches, the name, phone and town all have to agree.

An address on its own is weak evidence, since two facilities can share a building. So the name, phone and administrator are compared too, and each one agrees, contradicts or can't tell. Two that agree give high confidence. None that agree gives low. A blank never counts for or against anything, and neither does a value this tool wrote itself.

When several accounts are at one address, one of them wins only if it has every reason the others have and at least one more. Otherwise the tool asks, with the accounts side by side. You keep one, mark any that are a separate facility, and say why. The answer holds until the facts it was based on change. Then it's asked again. Kettering is like that: three accounts, and nothing on any of them matches the website except the address and the type of care.

## When an account can't be moved

Tiffin belongs to Bellhaven now, but the CRM has it under Cedar Trail, with $84,000 of past revenue and $12,400 unpaid. Moving it would move that debt to the wrong owner. The billing SOP covers this: if an account has both revenue and unpaid bills, leave it exactly as it is, open a new one under the new owner, and link the old one to it.

The tool checks this rule when it writes the proposal and again just before saving. If either amount is missing or isn't a number, it won't move the account at all.

## What approving does

| When the tool finds | Approving it |
|---|---|
| Wrong name, town, zip or owner | Corrects it and leaves a note with the old values |
| Wrong owner, with revenue and unpaid bills | Opens a new account and links the old one to it |
| Another account for the same place | Marks it inactive and points it to the one we keep, once that one is right |
| On the website, missing from the CRM | Creates the account, after searching again for one that appeared since |
| On the website, but inactive in the CRM | Makes it active again |
| Billed at a different street | Changes it only if you tick that billing confirmed it. PO boxes are left alone |
| In the CRM, gone from the website | Marks it for review. If the SOP applies and one other owner has a matching account there, links to that instead |
| Something the evidence can't settle | Nothing. You answer a question, and the answer leads to proposals |

Before saving, the tool reads the account again, and the one it links to. If either has changed since the proposal was written, nothing is saved. Afterwards it reads the account back to make sure the change is there. The CRM has no delete button, so if creating an account works and linking the old one fails, the item is kept as "half saved". Finishing it looks for the new account first and saves only the missing link.

## Run it

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). It installs Python 3.12 or newer and everything else.

macOS, Linux or WSL:

```bash
cp .env.example .env               # then add your API token as CRM_TOKEN
uv sync --locked
uv run python -m bellhaven.run     # compare the website and the CRM, queue what differs
uv run python -m bellhaven.app     # review the queue at http://127.0.0.1:8000, Ctrl+C to stop
```

Windows PowerShell:

```powershell
Copy-Item .env.example .env        # then add your API token as CRM_TOKEN
uv sync --locked
uv run python -m bellhaven.run
uv run python -m bellhaven.app
```

These are the same everywhere:

```bash
uv run python -m bellhaven.verify  # check the CRM against the website, the SOP and past decisions
uv run python -m bellhaven.report  # the totals from the Results page, as text
uv run python -m bellhaven.backup  # copy the decisions and the log
uv run pytest                      # no token or network needed
```

Only approving something on the review page changes the CRM. [docs/running-it.md](docs/running-it.md) covers the daily schedule, backups, supported systems and what to do when something goes wrong.

## Is it finished?

`verify` compares the records directly, without using the rules that made the proposals. It answers two questions separately: is every item decided, and does the CRM match the website? A difference you rejected stays on the list as an exception, so rejecting everything never looks like a clean CRM.

| Exit code | Meaning |
|---:|---|
| 0 | Everything is decided and the CRM is right, apart from differences a reviewer accepted |
| 1 | Something is wrong that nobody has accepted: a difference, a lost change, a half-saved change or a break with the SOP |
| 2 | Everything wrong has a proposal, but some still need a decision |
| 3 | Only with `--strict`: accepted differences remain |
| 4 | The website or the CRM couldn't be read completely |

### Closing a review

1. Copy the decisions: `uv run python -m bellhaven.backup`.
2. Compare again, then work through the queue. Answer the questions first, because other items follow from them.
3. Finish anything under "Half saved", and decide what is under "Failed" and "Deferred".
4. Run `uv run python -m bellhaven.run` twice. The second run should report 0 new. If a decided item comes back, something changed it.
5. Run `uv run python -m bellhaven.verify --strict`. Read every line under "Left that way by a reviewer" and make sure each one was meant.
6. On the Results page, check that each protected account is linked and that its revenue and unpaid amounts are what billing expects. Compare the "Now" and "First run" columns.
7. Move the people under "Contacts to move" in the CRM.
8. Only then update the results in [WRITEUP.md](WRITEUP.md).

## What it doesn't do

- Your name is typed in, not checked. That suits a small team that trusts each other, and the CRM itself only sees one API token.
- The page has no password. Someone else logged in to the same computer could open it and follow a CRM link, which contains the token. Run it on a computer only you use.
- Decisions are kept in a file on one computer, so every run has to use the same one.
- Phone numbers and care types that differ are shown but not corrected.
- The API can't move contacts. People on a closed duplicate are listed for someone to move by hand.
- An announcement on the website is support, not proof. "We welcomed the Harborview Care Group family of communities" covers the whole group, so it counts as one more thing that agrees, if Bellhaven lists that address. "Select communities joining us from Cedar Trail" doesn't say which ones, so it's shown but doesn't raise the confidence. Neither changes what is proposed.
- The CRM's API has no field that says an account is a parent company, so parents are recognised by "(Parent Account)" in the name.

## Finding your way around the code

```
bellhaven/
  config.py    the operator, the website's pages, the limits
  scrape.py    reads every community, and judges whether the reading is complete
  identity.py  what makes two records the same place, and the billing SOP's test
  match.py     the rules: what differs, and what to do about it
  store.py     the queue, the decisions, the log and what each run saw
  apply.py     the only file that writes to the CRM
  verify.py    checks the CRM record by record
  report.py    the totals, defined once for the page and the command line
  app.py       the review page
```

[WRITEUP.md](WRITEUP.md) explains the harder calls. The typeface is Atkinson Hyperlegible Next, used under the [SIL Open Font License](bellhaven/static/atkinson-LICENSE.txt). It keeps 0 and O apart, which helps when you're reading account ids.
