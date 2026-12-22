# Writeup

## Matching approach

I matched on address first, because names are the least reliable field after a sale. "Sunny Acres Retirement Home" shares nothing with "Bellhaven Willow Creek" except its street address. Streets are normalized so abbreviations don't matter. Where no address matched, I required the same name, phone and town together. That caught Ashtabula, which has a PO Box in the CRM.

On this data the rules produced 28 proposals: 12 corrections, 7 duplicates, 4 missing accounts, 3 change-of-ownership cases and 2 accounts to review. Another 17 accounts needed nothing.

The decisions I'd want to talk through:

- **Tiffin and Marietta** have revenue and unpaid AR under Cedar Trail, so I followed the SOP: keep the old account, create a new one under Bellhaven, link them.
- **Lima, Zanesville, Findlay and Kettering** needed a new parent but have nothing unpaid, so they move directly.
- **Sandusky** left Bellhaven and has unpaid AR. Millstone already has an account at that address, so I linked to it. Creating another would have added a duplicate.
- **Alliance and Coldwater** are no longer on the website. That doesn't prove a sale, so I set them to Needs Review and left the parent alone.
- **Kettering** has three accounts and very little to separate them. I kept the one with no competing parent, and the tool marks it low confidence.
- **Amberly Manor and Union Square** have lookalikes in the CRM at other addresses under other owners. I created new accounts and left the lookalikes alone.

## How I used AI

I used Claude Code to explore the data, plan and write the code, test-first. I reviewed the plan before any code was written, and I made the approval decisions myself. The rules were tried on a saved copy of the real data before the tool was built, and the tests pin those results. The pipeline itself makes no AI calls, so the same data always gives the same proposals.

## What I'd build next

1. Host it for the team, with the company's sign-in replacing the typed reviewer name. The log already records who decided what, but today it trusts what people type.
2. Alerts when a daily run fails, or when a location disappears from the website.
3. Moving contacts from a duplicate to the account that is kept.
4. A second source, such as state licensing records, to confirm sales the website only hints at.
5. Support for other operators, each with its own scraper and the same rules and review page.
