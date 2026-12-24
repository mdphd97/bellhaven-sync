# Writeup

The CRM should say who runs each Bellhaven community. When it doesn't, Sales calls the wrong owner and Billing can lose track of who owes what. This tool compares the CRM with Bellhaven's website every day and lists what differs. Nothing changes until a person approves it.

## Reconciliation of the December 22 CRM Snapshot

These are the current rules applied to the CRM as it was saved on Dec 22, 2026: 35 communities on the website, 121 accounts in the CRM.

| Main account of each community | Count | Share |
|---|---:|---:|
| Correct | 17 | 48.6% |
| Needs a correction | 11 | 31.4% |
| Missing from the CRM | 4 | 11.4% |
| Has to be replaced under the billing SOP | 2 | 5.7% |
| Can't be settled from the evidence | 1 | 2.9% |

Eight more items aren't about a main account: five likely duplicates, two accounts the website no longer lists, and one probable new owner. That makes 26 items. The original run that day made 28, because it chose between the three Kettering accounts by itself. Now a person does.

Three of the accounts under review hold $21,400 unpaid. The SOP keeps that debt where it is. It isn't money saved.

## How it decides

The address finds the candidates. Then the name, phone and administrator each agree, contradict or can't tell. Two that agree with no conflict is high confidence. If only the address matches, confidence is low and the reviewer has to write down what they checked. If an account has both revenue and unpaid bills, it never moves. A new one is opened and the two are linked.

**A hard one: Sandusky.** The CRM has it under Bellhaven, but Bellhaven's website doesn't list it. The account has $130,000 of past revenue and $5,200 unpaid.

- For a sale: Millstone has an active account at the same address, with the same type of care.
- Against: the name and phone differ, and nothing published says it was sold.
- Next step: confirm with the state's licence records who runs it. If it's Millstone, link the old account to theirs, which avoids a second account. Until then I've rejected the link.

Bellhaven's About page mentions taking in Harborview and some Cedar Trail communities. That explains some old owners, so reviewers see it. It never raises the confidence.

## Where it stands

The CRM is corrected. On Dec 24, all 35 communities have one correct, active account under Bellhaven. On Dec 22 it was 13, because four of the 17 correct ones also had a duplicate.

I approved 27 changes, rejected one, and chose which Kettering account to keep. That created six accounts, closed seven duplicates and corrected six owners. Total unpaid is still $67,400, so no debt was lost. Comparing again proposes nothing new.

Three things are left open on purpose:

- **Sandusky** stays as it was. I rejected the link, because I couldn't confirm the sale.
- **Alliance and Coldwater** are marked "Needs Review". They aren't on the website, and nothing says why.
- **One contact** is still on Owosso's closed account. The CRM's API can't move contacts, so someone has to do it by hand.

## How I used AI

I kept building and critique apart on purpose. Claude Code built the tool, and ChatGPT critiqued it. The two never communicated with each other. I passed each critique to Claude myself, so the model that wrote the code wasn't the only one judging it.

ChatGPT's critiques went back to Claude as two written lists of problems. They changed three assumptions:

- **Same address means duplicate.** Two facilities can share a building, so closing an account on the address alone now needs a stated check.
- **An announcement is evidence.** For a while it was, and it gave high confidence to four accounts whose phone numbers disagree with the website. Now it's only shown as context.
- **Rejecting everything means finished.** The final check used to pass. Now rejected differences stay visible.

Claude reproduced each problem with a failing test before fixing it. The tests use made-up facilities as well as the saved ones, a simulation runs thousands of random days, and separate Claude reviewers tried to break it. The tool itself makes no AI calls, and I made every approval and rejection in the CRM myself.

## What I'd build next

1. State licensing records as a second source, to confirm who owns a facility.
2. Moving contacts, once the CRM's API allows it.
3. An alert when a daily run fails or an account changes owner with a balance on it.
