"""How sure we are that two records are the same facility, and the words that explain it.

`weigh` is the only place where confidence is decided. Everything else here collects or describes what it weighs.
"""

from collections.abc import Iterable

from bellhaven.config import ADMIN_TITLE, OPERATOR, PARENT_SUFFIX
from bellhaven.identity import (
    billing,
    norm_name,
    norm_street,
    norm_zip,
    phone_parts,
    same_address,
    same_care,
    same_phone,
    same_town,
    same_wording,
)
from bellhaven.scrape import Location

IDENTITY = ("name", "phone", "administrator")


def weigh(
    seen: dict[str, bool | None], *, at_address: bool, against: str, care: str, shared: bool = False
) -> tuple[str, str]:
    """How sure we are that two records are the same facility, and why. The address only made them candidates.

    High takes two agreements among name, phone and administrator, and no conflict. One agreement, or any
    agreement next to a conflict, is medium. Without any, or with another care type, it has to be investigated.
    """
    agree = [k for k in IDENTITY if seen[k]]
    differ = [k for k in IDENTITY if seen[k] is False]
    unknown = [k for k in IDENTITY if seen[k] is None]
    if not agree or seen["care type"] is False or shared:
        level = "low"
    elif len(agree) > 1 and not differ:
        level = "high"
    else:
        level = "medium"
    good = (["address"] if at_address else []) + agree
    parts = [f"{listed(good)} {'agrees' if len(good) == 1 else 'agree'}" if good else "nothing on the record agrees"]
    if differ:
        parts.append(f"{listed(differ)} {'contradicts' if len(differ) == 1 else 'contradict'} {against}")
    if unknown:
        parts.append(f"nothing to compare for {listed(unknown)}")
    if seen["care type"] is False:
        parts.append(care)
    if shared:
        parts.append("several communities on the website share this address")
    if level == "low" and at_address:
        parts.append("it could be a separate facility in the same building")
    return level, sentence("; ".join(parts))


class Evidence:
    """What the CRM knows about each account, compared with the website.

    `wrote` lists the fields this tool has saved on each account. A value copied from the website agrees with the
    website by construction, so it is never counted as evidence that the account was the right one.
    """

    def __init__(self, parent_id: str, contacts: list[dict], wrote: dict[str, set[str]], news: list[dict]):
        self.parent_id, self.wrote, self.news = parent_id, wrote, news
        self.shared: set[str] = set()  # slugs of communities that have the same address as another one
        self.people: dict[str, list[dict]] = {}
        for c in contacts:
            if c["is_active"] is True:
                self.people.setdefault(c["account_id"], []).append(c)

    def ours(self, account: dict) -> bool:
        return account["parent_id"] == self.parent_id

    def protected(self, account: dict) -> bool:
        """Under another owner, with a balance that has to stay there."""
        return not self.ours(account) and billing(account) == "protected"

    def admins(self, account: dict) -> list[str]:
        return [c["name"] for c in self.people.get(account["account_id"], []) if c["title"] == ADMIN_TITLE]

    def agreement(self, account: dict, loc: Location) -> dict[str, bool | None]:
        """What each independent piece of evidence says: agrees, contradicts, or can't tell."""
        names = [norm_name(c["name"]) for c in self.people.get(account["account_id"], [])]
        # Someone listed on the website counts whatever their CRM title. Only a different administrator contradicts.
        person = norm_name(loc.admin) in names if loc.admin and names else None
        if person is False and not self.admins(account):
            person = None
        found = {
            "name": same_wording(account["name"], loc.name) if account["name"] else None,
            "phone": same_phone(account["phone"], loc.phone),
            "administrator": person,
            "care type": same_care(account["care_type"], loc.care),
        }
        written = self.wrote.get(account["account_id"], set())
        copied = {"name": "name", "phone": "phone", "care_type": "care type"}
        return found | {label: None for name, label in copied.items() if name in written}

    def confidence(self, account: dict, loc: Location, settled: bool = False) -> tuple[str, str]:
        """(high, medium or low, why) that this account is the facility on the website.

        `settled` means a reviewer has said which community in a shared building it belongs to.
        """
        return weigh(
            self.agreement(account, loc),
            at_address=same_address(account, loc.street, loc.city, loc.state, loc.zip),
            against="the website",
            care=f"the CRM says {account['care_type']}, which the website does not offer here",
            shared=loc.slug in self.shared and not settled,
        )

    def signals(self, account: dict, loc: Location) -> set[str]:
        """Reasons to keep this copy of a facility rather than another one."""
        written = self.wrote.get(account["account_id"], set())
        seen = self.agreement(account, loc)
        reasons = {
            "it is the active one": account["status"] == "Active" and "status" not in written,
            "it is already under Bellhaven": self.ours(account) and "parent_id" not in written,
            "it has revenue history": billing(account) == "clear" and account["lifetime_revenue"] > 0
            or billing(account) == "protected",
            "its name matches the website": seen["name"],
            "its phone matches the website": seen["phone"],
            "its administrator matches the website": seen["administrator"],
        }  # fmt: skip
        return {text for text, hit in reasons.items() if hit}

    def rows(self, account: dict, loc: Location) -> list[dict]:
        admins = self.admins(account)
        person = None if not (loc.admin and admins) else norm_name(loc.admin) in map(norm_name, admins)
        return [
            row("Name", loc.name, account["name"], loc.name == account["name"]),
            row("Street", loc.street, account["billing_street"],
                 norm_street(loc.street) == norm_street(account["billing_street"])),
            row("City, state, zip", f"{loc.city}, {loc.state} {loc.zip}", place_of(account),
                 same_town(account, loc.city, loc.state) and norm_zip(loc.zip) == norm_zip(account["billing_zip"])),
            row("Parent", OPERATOR, parent_label(account), self.ours(account)),
            row("Care", ", ".join(loc.care), account["care_type"], same_care(account["care_type"], loc.care)),
            row("Phone", loc.phone, account["phone"], same_phone(account["phone"], loc.phone)),
            row("Administrator", loc.admin, ", ".join(admins), person),
        ]  # fmt: skip

    def _site_facts(self, loc: Location) -> dict:
        return {
            "Name": norm_name(loc.name), "Street": norm_street(loc.street), "City": loc.city.lower(),
            "State": loc.state, "Zip": norm_zip(loc.zip), "Phone": phone_fact(loc.phone),
            "Administrator": norm_name(loc.admin), "Care": ", ".join(sorted(loc.care)),
        }  # fmt: skip

    def _account_facts(self, account: dict) -> dict:
        people = sorted(norm_name(c["name"]) for c in self.people.get(account["account_id"], []))
        return account_facts(account) | {"Contacts": ", ".join(people)}

    def facts(self, loc: Location | None, *accounts: dict) -> dict:
        return {
            "website": self._site_facts(loc) if loc else {},
            "accounts": {a["account_id"]: self._account_facts(a) for a in accounts},
        }

    def context(self, loc: Location | None, *accounts: dict) -> list[dict]:
        """Published announcements that name the facility or one of these owners. Shown to the reviewer, never scored."""
        owners = sorted({parent_label(a) for a in accounts if a["parent_name"] and not self.ours(a)})
        found = []
        for item in self.news:
            text = item["text"].lower()
            # "Cedar Trail" in a sentence means Cedar Trail Communities, but one shared word means nothing.
            named = [o for o in owners if " ".join(o.split()[:2]).lower() in text]
            if loc and loc.name.lower() in text:
                found.append({**item, "scope": "Names this facility. Context only."})
            elif named:
                says = "It may explain the old owner, but it doesn't name this facility or show that two records are the same."
                found.append({**item, "scope": f"Inconclusive. Names {listed(named)}. {says}"})
        return found

    def leftover_contacts(self, account: dict, keep: dict) -> list[dict]:
        """Active contacts on a copy that would be closed, and whether the kept account has them too."""
        kept = {norm_name(c["name"]) for c in self.people.get(keep["account_id"], [])}
        return [
            {
                "contact_id": c["contact_id"],
                "name": c["name"],
                "title": c["title"],
                "on_kept": norm_name(c["name"]) in kept,
            }
            for c in self.people.get(account["account_id"], [])
        ]

    def same_admin(self, a: dict, b: dict) -> bool | None:
        """Whether two accounts have the same active administrator. Other shared contacts prove nothing."""
        there = [{norm_name(name) for name in self.admins(x)} for x in (a, b)]
        return bool(there[0] & there[1]) if all(there) else None

    def option(self, account: dict, rows: list[dict], basis: str) -> dict:
        people = [f"{c['name']} ({c['title']})" for c in self.people.get(account["account_id"], [])]
        return {
            "account_id": account["account_id"],
            "name": account["name"],
            "basis": basis,
            "rows": [
                *rows,
                row("Status", "", account["status"], None),
                row("Revenue", "", usd(account["lifetime_revenue"]), None),
                row("Unpaid", "", usd(account["outstanding_ar"]), None),
                row("Active contacts", "", ", ".join(people), None),
            ],
        }

    def same_place(self, account: dict, loc: Location) -> str:
        """What a reviewer has to state before anything is done on weak evidence."""
        return f"I checked that {account['name']} ({account['account_id']}) is the same facility as {loc.name}."


# --- Facts, compared between runs ---------------------------------------------------------------------------------


def account_facts(account: dict) -> dict[str, str]:
    """What an account says, tidied so that spelling and exact dollar amounts don't count as a change."""
    return {
        "Name": norm_name(account["name"]), "Street": norm_street(account["billing_street"]),
        "City": account["billing_city"].lower(), "State": account["billing_state"],
        "Zip": norm_zip(account["billing_zip"]), "Parent": account["parent_id"], "Care": account["care_type"],
        "Status": account["status"], "Phone": phone_fact(account["phone"]), "Billing": billing(account),
    }  # fmt: skip


FACT_OF = {"name": "Name", "parent_id": "Parent", "status": "Status", "billing_zip": "Zip", "billing_city": "City",
           "billing_state": "State", "billing_street": "Street", "care_type": "Care", "phone": "Phone"}  # fmt: skip


def fact_changes(old: dict, new: dict, wrote: dict[str, set[str]]) -> list[str]:
    """How two sets of facts differ, leaving out what this tool changed itself."""
    changed = []
    sides = [("Website", old["website"], new["website"])]
    for account_id in sorted(old["accounts"].keys() | new["accounts"].keys()):
        sides.append((account_id, old["accounts"].get(account_id, {}), new["accounts"].get(account_id, {})))
    for side, then, today in sides:
        if not then or not today:
            if then != today:
                changed.append(f"{side}: {'now also compared' if today else 'no longer compared'}")
            continue
        ours = {FACT_OF.get(name) for name in wrote.get(side, ())}
        changed += [
            f"{side}, {name.lower()}: {then[name] or 'blank'} is now {today[name] or 'blank'}"
            for name in then
            if name not in ours and then[name] != today.get(name)
        ]
    return changed


# --- Words --------------------------------------------------------------------------------------------------------


def parent_label(account: dict) -> str:
    return account["parent_name"].replace(f" {PARENT_SUFFIX}", "") or "No parent"


def owner_of(account: dict) -> str:
    return parent_label(account) if account["parent_name"] else "no parent"


def same_text(a: str, b: str) -> bool | None:
    return a == b if a and b else None


def usd(amount: object) -> str:
    known = isinstance(amount, int | float) and not isinstance(amount, bool)
    return f"${amount:,}" if known else "an unknown amount"


def money(account: dict) -> str:
    return f"{usd(account['lifetime_revenue'])} revenue, {usd(account['outstanding_ar'])} unpaid"


def place_of(account: dict) -> str:
    return f"{account['billing_city']}, {account['billing_state']} {account['billing_zip']}"


def where(account: dict) -> str:
    return f"{account['billing_street']}, {place_of(account)}"


def row(name: str, other: str, crm: str, agrees: bool | None) -> dict:
    return {"field": name, "other": other or "None", "crm": crm or "None", "agrees": agrees}


def listed(items: Iterable[str]) -> str:
    *most, last = items
    return f"{', '.join(most)} and {last}" if most else last


def sentence(text: str) -> str:
    return text[:1].upper() + text[1:] + "."


def phone_fact(raw: str) -> str:
    parts = phone_parts(raw)
    return " x".join(p for p in parts if p) if parts else norm_name(raw)


def add_note(account: dict, text: str) -> str:
    return f"{account['note']}\n{text}" if account["note"] else text
