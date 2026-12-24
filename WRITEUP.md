# Writeup

## Matching approach

We start with the street address, because names are the least reliable field after a sale. "Sunny Acres Retirement Home" shares nothing with "Bellhaven Willow Creek" except where it stands. Then the name, phone and administrator are compared, and each one agrees, contradicts or can't tell. That sets the confidence. A blank is never evidence.

The harder rule is what to do with several accounts at one address. One wins only if it has every reason the others have and at least one more. Otherwise the tool asks a person.

## What the first run found

On Dec 22, 2026 the website listed 34 communities in its directory. A 35th, Findlay, was linked only from the home page. That matches the 35 Bellhaven says it runs. The CRM had 121 accounts.

| Main account of each community | Count | Share of 35 |
|---|---:|---:|
| Correct | 17 | 48.6% |
| Needs a correction | 11 | 31.4% |
| Has to be replaced under the billing SOP | 2 | 5.7% |
| Missing from the CRM | 4 | 11.4% |
| Can't be settled from the evidence | 1 | 2.9% |

So 18 of 35 needed something. The CRM also had five duplicates to close, two accounts the website no longer lists, and one that seems to have a new owner. That makes 26 proposals. A community with a correct main account can still have a duplicate, which is why the two counts don't match.

Three old accounts hold $265,250 of past revenue and $21,400 unpaid. That is the amount the SOP keeps in place, not money saved.

The decisions I'd want to talk through:

- **Tiffin and Marietta** have revenue and unpaid bills under Cedar Trail. The SOP says to keep the old account, open a new one under Bellhaven and link them. Lima, Zanesville and Findlay owe nothing, so they can move directly.
- **Kettering** has three accounts, and only the address and care type match the website. My first version picked the one with no owner. A missing owner isn't evidence, so now it's a question.
- **Harborview and Cedar Trail** are the old owners on ten accounts, and all ten are at addresses Bellhaven lists. The About page says Bellhaven took in the whole Harborview group in 2025 and select Cedar Trail communities in 2026. The first counts as evidence for those accounts. The second only explains the old owner, because it doesn't say which ones.
- **Sandusky** left the website, and Millstone has an account at the same address with the same type of care. A sale is probable, but nothing says so. The SOP doesn't cover a new owner whose account already exists. I propose a link to it, because creating another would add a duplicate.
- **Alliance and Coldwater** are off the website. That doesn't prove a sale, so they go to review and keep their parent.
- **Owosso** has two Bellhaven accounts. The phone and administrator point to one. The other has an active Admissions Director, who has to be moved by hand.
- **Ashtabula** is billed at a PO box. The website only knows the building, so the billing address stays.

## Where it stands

I have approved two changes so far, Portsmouth's zip and a new account for Batavia. Both were read back from the CRM on Dec 22 and are correct. The rest are still waiting for my decision, so the CRM isn't finished yet.

## How I used AI

I used Claude Code to explore the data, plan, and write the code and tests. I reviewed the plan before any code was written, and I make the approval decisions myself. The tool makes no AI calls, so the same data always gives the same proposals.

After the first version worked I went through it again and wrote down what I didn't trust. Claude reproduced each point before fixing it. Three mattered most. Sharing an address was enough to call an account a duplicate with high confidence. Rejecting every proposal made the final check pass. And a new account that was created but not yet linked could be rejected and forgotten. The tests now cover these on made-up records as well as the saved ones, so the rules can't lean on names they have seen.

Then two separate Claude reviewers tried to break the new version, and Claude wrote a simulation of thousands of random days with hand edits and lost connections. Between them they found ways to create a second account, which matters because the CRM can't delete one. Those are fixed and have tests too.

What stays with a person is anything the website can't show: whether a sale happened, which Kettering account is the real one, and where the bills should go.

## What I'd build next

1. State licensing records as a second source, to confirm who owns a facility. This would settle Kettering and Sandusky.
2. Moving contacts, once the CRM's API allows it.
3. An alert when a daily run fails or a community disappears.
4. The company's sign-in in place of a typed name, once more than one person reviews.
