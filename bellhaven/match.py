"""Compare website locations with CRM accounts and propose corrections.

Pure functions: nothing here reads the network or writes anything.

For each location the questions are asked in this order, and the first one that can't be answered
from the evidence goes to a person instead of being guessed:

1. Which accounts could be this facility?       candidates(), Matcher.lookalikes()
2. Which one of them is its current record?     Matcher.pick()
3. What on that record is wrong?                Matcher.corrections()
4. Does the billing SOP allow the change?       identity.billing()
"""

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from bellhaven.config import ADMIN_TITLE, OPERATOR, OPERATOR_PARENT, PARENT_SUFFIX
from bellhaven.identity import (
    CARE_TYPES,
    billing,
    building,
    follow,
    is_po_box,
    is_replaced,
    norm_name,
    norm_street,
    norm_zip,
    phone_parts,
    same_address,
    same_care,
    same_phone,
    same_town,
    same_wording,
    tidy,
)
from bellhaven.scrape import Location

ADDRESS = ("billing_street", "billing_city", "billing_state", "billing_zip")
IDENTITY = ("name", "phone", "administrator")


class MatchError(Exception):
    pass


@dataclass
class Proposal:
    # update, address, duplicate, create, chow_create, chow_link, review, or question (which writes nothing)
    kind: str
    title: str
    reason: str
    evidence: list[dict]  # rows of {field, other, crm, agrees}, plus kept when comparing copies
    against: str = "Website"  # what the "other" column of the evidence is
    account_id: str | None = None
    changes: dict = field(default_factory=dict)
    create: dict | None = None
    before: dict | None = None  # the account as it was when this was proposed
    confidence: str = "high"  # how sure we are that the records are the same facility
    warnings: list[str] = field(default_factory=list)
    risk: str = "high"  # what it costs to be wrong, however sure we are
    basis: str = ""  # why the confidence is what it is
    place: dict = field(default_factory=dict)  # {key, name, city, state} of the facility
    target: dict | None = None  # the account this links to, as it was
    target_after: dict = field(default_factory=dict)  # what still has to change on that account first
    requires: str = ""  # fingerprint of the proposal that makes those changes
    confirm: str = ""  # a statement the reviewer has to tick before approving
    blocked: str = ""  # why it can't be approved at the moment
    contacts: list[dict] = field(default_factory=list)  # active contacts who would be left on a closed copy
    context: list[dict] = field(default_factory=list)  # what the website has published about the former owner
    options: list[dict] = field(default_factory=list)  # question: the accounts to choose from
    allow_none: bool = False  # question: "none of these" is a possible answer
    facts: dict = field(default_factory=dict)  # tidied evidence, compared between runs
    around: dict = field(default_factory=dict)  # facts of every other account that could be this facility
    separate: list[str] = field(default_factory=list)  # accounts a reviewer said are a different facility

    @property
    def fingerprint(self) -> str:
        """Identifies the decision being asked for, so a decided item is never asked again."""
        target = {k: v for k, v in self.changes.items() if k != "note"}
        if self.create:
            place = (norm_street(self.create["billing_street"]), self.create["billing_zip"])
            target = {"create_at": place, "parent": self.create["parent_id"]}
            if self.kind == "create" and self.place.get("shared"):
                target["facility"] = self.place["key"]  # another community on the website has the same address
        elif self.kind == "question":
            target = {"about": self.place["key"], "options": sorted(o["account_id"] for o in self.options)}
        key = json.dumps([self.kind, self.account_id, target], sort_keys=True)
        return hashlib.sha256(key.encode()).hexdigest()

    @property
    def evidence_fingerprint(self) -> str:
        """Changes when the facts do. Wording, spelling and exact dollar amounts don't count."""
        return hashlib.sha256(json.dumps(self.facts, sort_keys=True).encode()).hexdigest()[:16]

    @property
    def routine(self) -> bool:
        """Safe to approve together with others: sure, cheap to get wrong, and nothing left to check."""
        return (
            self.kind == "update"
            and (self.confidence, self.risk) == ("high", "low")
            and not (self.warnings or self.confirm or self.blocked or self.requires)
        )


@dataclass
class Choice:
    """A reviewer's answer to a question about one facility."""

    account_id: str  # "" means none of the options
    separate: list[str] = field(default_factory=list)  # accounts that are a different facility at the same address
    by: str = ""
    reason: str = ""
    facts: dict = field(default_factory=dict)  # what the reviewer was looking at
    offered: list[str] = field(default_factory=list)  # accounts not marked separate are other records of the same place


@dataclass
class Plan:
    """What one comparison of the website and the CRM found."""

    proposals: list[Proposal] = field(default_factory=list)
    clean: list[dict] = field(default_factory=list)  # accounts that are already right
    facilities: list[dict] = field(default_factory=list)  # {key, slug, name, category, account_id} per location
    suspended: list[str] = field(default_factory=list)  # accounts not judged because the reading was incomplete
    complete: bool = True  # False if an absent location may just not have been read


def candidates(loc: Location, live: list[dict]) -> list[dict]:
    """Accounts at the same address or, for an account billed elsewhere, with the same name, phone and town."""
    return [a for a in live if same_address(a, loc.street, loc.city, loc.state, loc.zip)] or [
        a for a in live
        if same_wording(a["name"], loc.name) and same_phone(a["phone"], loc.phone) and same_town(a, loc.city, loc.state)
    ]  # fmt: skip


def looks_like(account: dict, loc: Location) -> list[str]:
    """Reasons to suspect an account at another address is this facility. Any one is enough to stop and ask."""
    near = same_town(account, loc.city, loc.state) or norm_zip(account["billing_zip"]) == norm_zip(loc.zip)
    reasons = {
        "same phone": same_phone(account["phone"], loc.phone),
        "same name and town": near and same_wording(account["name"], loc.name),
        "same building, different unit": near and bool(building(loc.street))
        and building(account["billing_street"]) == building(loc.street),
    }  # fmt: skip
    return [reason for reason, hit in reasons.items() if hit]


JOINED = re.compile(r"\b(?:welcomed|joined|acquired)\b", re.IGNORECASE)
UNCLEAR = re.compile(
    r"\b(?:select|some|several|certain|many|most|few|part|will|would|plan|not|no longer|by|to|former|sold|sale)\b",
    re.IGNORECASE,
)


def whole_group_joined(text: str, owner: str) -> bool:
    """Whether a sentence plainly says that all of an owner's communities joined. If it is unclear, it doesn't."""
    name = re.escape(owner)
    whole = re.compile(
        rf"\b{name}(?:['’]s?)? (?:family|portfolio)\b|\b(?:all of|the entire|the whole) {name}\b", re.IGNORECASE
    )
    return any(
        whole.search(part) and JOINED.search(part) and not UNCLEAR.search(part) for part in re.split(r"[,;:]\s", text)
    )


def could_be(account: dict, loc: Location) -> bool:
    """At the address, or suspiciously similar somewhere else."""
    return same_address(account, loc.street, loc.city, loc.state, loc.zip) or bool(looks_like(account, loc))


def location_of(place: dict) -> Location:
    """The facility a proposal is about, as far as finding its accounts needs it."""
    return Location(
        "", place["name"], place["street"], place["city"], place["state"], place["zip"], (), phone=place["phone"]
    )


def account_facts(account: dict) -> dict[str, str]:
    """What an account says, tidied so that spelling and exact dollar amounts don't count as a change."""
    return {
        "Name": norm_name(account["name"]), "Street": norm_street(account["billing_street"]),
        "City": account["billing_city"].lower(), "State": account["billing_state"],
        "Zip": norm_zip(account["billing_zip"]), "Parent": account["parent_id"], "Care": account["care_type"],
        "Status": account["status"], "Phone": _phone_fact(account["phone"]), "Billing": billing(account),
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


def _parent_label(account: dict) -> str:
    return account["parent_name"].replace(f" {PARENT_SUFFIX}", "") or "No parent"


def _owner(account: dict) -> str:
    return _parent_label(account) if account["parent_name"] else "no parent"


def usd(amount: object) -> str:
    known = isinstance(amount, int | float) and not isinstance(amount, bool)
    return f"${amount:,}" if known else "an unknown amount"


def _money(account: dict) -> str:
    return f"{usd(account['lifetime_revenue'])} revenue, {usd(account['outstanding_ar'])} unpaid"


def _place(account: dict) -> str:
    return f"{account['billing_city']}, {account['billing_state']} {account['billing_zip']}"


def _where(account: dict) -> str:
    return f"{account['billing_street']}, {_place(account)}"


def _row(name: str, other: str, crm: str, agrees: bool | None) -> dict:
    return {"field": name, "other": other or "None", "crm": crm or "None", "agrees": agrees}


def _add_note(account: dict, text: str) -> str:
    return f"{account['note']}\n{text}" if account["note"] else text


def _correction_note(account: dict, changes: dict) -> str:
    old = {**account, "parent_id": _parent_label(account) if account["parent_name"] else ""}
    was = [f"{k.removeprefix('billing_').removesuffix('_id')} {old[k] or 'blank'}" for k in changes]
    return _add_note(account, f"Corrected to match the Bellhaven website. Before: {'; '.join(was)}.")


def _list(items: Iterable[str]) -> str:
    *most, last = items
    return f"{', '.join(most)} and {last}" if most else last


def _count(number: int, noun: str) -> str:
    return f"{number} other {noun}{'' if number == 1 else 's'}"


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:] + "."


def _phone_fact(raw: str) -> str:
    parts = phone_parts(raw)
    return " x".join(p for p in parts if p) if parts else norm_name(raw)


class Matcher:
    """`wrote` lists the fields this tool has saved on each account. A value copied from the website agrees with
    the website by construction, so it is never counted as evidence that the account was the right one."""

    def __init__(
        self,
        accounts: list[dict],
        contacts: list[dict],
        *,
        choices: dict[str, Choice] | None = None,  # oldest first
        wrote: dict[str, set[str]] | None = None,
        declined: dict[str, list[dict]] | None = None,
        news: list[dict] | None = None,
    ):
        accounts = [tidy(a) for a in sorted(accounts, key=lambda a: a["account_id"])]
        parents = [a for a in accounts if a["name"] == OPERATOR_PARENT and not is_replaced(a)]
        if len(parents) != 1:
            raise MatchError(f"Expected exactly one account named {OPERATOR_PARENT!r}, found {len(parents)}")
        self.parent_id = parents[0]["account_id"]
        self.choices, self.wrote, self.declined = dict(choices or {}), wrote or {}, declined or {}
        self.again: dict[str, str] = {}  # why a question that was answered is asked again
        self.changed: dict[str, list[dict]] = {}  # and the accounts that made the difference
        self.shared: set[str] = set()  # slugs of communities that have the same address as another one
        self.news = news or []
        self.by_id = {a["account_id"]: a for a in accounts}
        self.people: dict[str, list[dict]] = {}
        for c in contacts:
            if c["is_active"] is True:
                self.people.setdefault(c["account_id"], []).append(c)
        owners = {a["parent_id"] for a in accounts}
        facilities = [
            a for a in accounts
            if not a["name"].endswith(PARENT_SUFFIX) and (a["billing_street"] or a["account_id"] not in owners)
        ]  # fmt: skip
        # Accounts already resolved as duplicates or replaced after a sale are history, not candidates.
        self.live = [a for a in facilities if not is_replaced(a)]
        self.history = [a for a in facilities if is_replaced(a)]

    # --- Evidence -----------------------------------------------------------------------------------------------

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

    def joined(self, account: dict, loc: Location) -> bool:
        """Bellhaven announced that this account's whole owner joined it, and lists one community at this address.

        A second facility of that owner here would be Bellhaven's too, so the website would list it as well.
        """
        return (
            bool(account["parent_name"])
            and not self.ours(account)
            and loc.slug not in self.shared
            and same_address(account, loc.street, loc.city, loc.state, loc.zip)
            and any(whole_group_joined(n["text"], _parent_label(account)) for n in self.news)
        )

    def confidence(self, account: dict, loc: Location) -> tuple[str, str]:
        """(high, medium or low, why). The address matched already; this weighs everything else."""
        seen, joined = self.agreement(account, loc), self.joined(account, loc)
        agree = [k for k in IDENTITY if seen[k]]
        differ = [k for k in IDENTITY if seen[k] is False]
        unknown = [k for k in IDENTITY if seen[k] is None]
        ours = self.ours(account) and "parent_id" not in self.wrote.get(account["account_id"], set())
        if seen["care type"] is False:
            level = "low"
        elif len(agree) + joined > 1 or (agree and not differ):
            level = "high"
        elif agree or joined or (ours and seen["care type"]):
            level = "medium"
        else:
            level = "low"
        at_address = same_address(account, loc.street, loc.city, loc.state, loc.zip)
        good = (["address"] if at_address else []) + agree
        parts = [f"{_list(good)} {'agrees' if len(good) == 1 else 'agree'}" if good else "nothing on the record agrees"]
        if differ:
            parts.append(f"{_list(differ)} {'contradicts' if len(differ) == 1 else 'contradict'} the website")
        if seen["care type"] is False:
            parts.append(f"the CRM says {account['care_type']}, which the website does not offer here")
        elif not agree and ours:
            parts.append("it was already under Bellhaven")
        if joined:
            parts.append(f"Bellhaven announced that {_parent_label(account)} joined it")
        if unknown:
            parts.append(f"nothing to compare for {_list(unknown)}")
        return level, _sentence("; ".join(parts))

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

    def evidence(self, account: dict, loc: Location) -> list[dict]:
        admins = self.admins(account)
        person = None if not (loc.admin and admins) else norm_name(loc.admin) in map(norm_name, admins)
        return [
            _row("Name", loc.name, account["name"], loc.name == account["name"]),
            _row("Street", loc.street, account["billing_street"],
                 norm_street(loc.street) == norm_street(account["billing_street"])),
            _row("City, state, zip", f"{loc.city}, {loc.state} {loc.zip}", _place(account),
                 same_town(account, loc.city, loc.state) and norm_zip(loc.zip) == norm_zip(account["billing_zip"])),
            _row("Parent", OPERATOR, _parent_label(account), self.ours(account)),
            _row("Care", ", ".join(loc.care), account["care_type"], same_care(account["care_type"], loc.care)),
            _row("Phone", loc.phone, account["phone"], same_phone(account["phone"], loc.phone)),
            _row("Administrator", loc.admin, ", ".join(admins), person),
        ]  # fmt: skip

    def _site_facts(self, loc: Location) -> dict:
        return {
            "Name": norm_name(loc.name), "Street": norm_street(loc.street), "City": loc.city.lower(),
            "State": loc.state, "Zip": norm_zip(loc.zip), "Phone": _phone_fact(loc.phone),
            "Administrator": norm_name(loc.admin), "Care": ", ".join(sorted(loc.care)),
        }  # fmt: skip

    def _account_facts(self, account: dict) -> dict:
        people = sorted(norm_name(c["name"]) for c in self.people.get(account["account_id"], []))
        return account_facts(account) | {"Contacts": ", ".join(people)}

    def around(self, loc: Location, account: dict | None = None) -> dict[str, dict]:
        """Every other account in use that could be this facility, as the reviewer could have seen it.

        Approving looks again, and stops if there is a new one or one of these has changed.
        """
        return {a["account_id"]: account_facts(a) for a in self.live if a is not account and could_be(a, loc)}

    def ask_again(self, key: str, asked: Choice, why: str, about: Iterable[str] = ()) -> None:
        self.again[key] = f" {asked.by} answered this before (“{asked.reason}”), but the facts have changed: {why}."
        self.changed[key] = [a for a in self.live if a["account_id"] in about]
        del self.choices[key]

    def answer(
        self, key: str, loc: Location | None, copies: Iterable[dict] = (), taken: Iterable[str] = ()
    ) -> Choice | None:
        """A reviewer's answer, unless the facts it was based on have changed. Then it has to be asked again.

        `taken` are accounts that belong to another community by now, so they no longer matter here.
        """
        asked = self.choices.get(key)
        if not asked or not asked.facts:
            return asked
        seen = asked.facts["accounts"]
        if asked.account_id and (unseen := [a for a in copies if a["account_id"] not in seen]):
            return self.ask_again(key, asked, f"{_list(a['name'] for a in unseen)} was not there then")
        live = {a["account_id"]: a for a in self.live}
        still = [i for i in seen if i in live and i not in taken]
        if still in ([], [asked.account_id]):
            return asked  # the other accounts have been dealt with, so the answer has done its work
        admin = asked.facts["website"].get("Administrator")

        def weighed(facts: dict) -> dict:
            """Only what a choice between accounts depends on: not what is owed, nor who else works there."""
            kept = {k: v for k, v in facts.items() if k not in ("Billing", "Contacts")}
            return kept | {"Administrator": admin if admin and admin in facts["Contacts"].split(", ") else ""}

        today = self.facts(loc, *(live[i] for i in still))
        then = {"website": asked.facts["website"], "accounts": {i: weighed(seen[i]) for i in still}}
        now = {"website": today["website"], "accounts": {i: weighed(today["accounts"][i]) for i in still}}
        changed = fact_changes(then, now, self.wrote)
        if not changed:
            return asked
        return self.ask_again(
            key, asked, "; ".join(changed), [i for i in still if then["accounts"][i] != now["accounts"][i]]
        )

    def facts(self, loc: Location | None, *accounts: dict) -> dict:
        return {
            "website": self._site_facts(loc) if loc else {},
            "accounts": {a["account_id"]: self._account_facts(a) for a in accounts},
        }

    def context(self, loc: Location | None, *accounts: dict) -> list[dict]:
        """Published announcements that name the facility or one of these owners. `joined` decides if one counts."""
        owners = sorted({_parent_label(a) for a in accounts if a["parent_name"] and not self.ours(a)})
        found = []
        for item in self.news:
            text = item["text"].lower()
            # "Cedar Trail" in a sentence means Cedar Trail Communities, but one shared word means nothing.
            named = [o for o in owners if " ".join(o.split()[:2]).lower() in text]
            if loc and loc.name.lower() in text:
                found.append({**item, "scope": "Names this facility."})
            elif named:
                if len(named) > 1:
                    says = "It fits more than one of these accounts, so it can't choose between them."
                elif loc and any(self.joined(a, loc) for a in accounts):
                    says = "All of it joined, and this address is on the website. That counts as support, not proof."
                else:
                    says = "It doesn't name this facility. That supports a change of owner without proving this one."
                found.append({**item, "scope": f"Names {_list(named)}. {says}"})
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

    # --- Proposals for a location -------------------------------------------------------------------------------

    def _about(self, key: str, loc: Location) -> dict:
        return {
            "key": key, "shared": key.endswith(f"|{loc.slug}"), "name": loc.name, "street": loc.street, "city": loc.city, "state": loc.state, "zip": loc.zip,
            "phone": loc.phone,
        }  # fmt: skip

    def question(
        self, key: str, loc: Location, reason: str, accounts: list[dict], *, why: str, allow_none: bool,
        account_id: str | None = None, options: bool = True, also: Iterable[dict] = (),
    ) -> Proposal:  # fmt: skip
        """Ask a person. Nothing is written, and nothing else is proposed for this facility until it is answered."""
        return Proposal(
            kind="question",
            title=f"{loc.name}: {why[:1].lower()}{why[1:]}",
            reason=reason,
            evidence=[
                _row("Name", loc.name, "", None),
                _row("Address", f"{loc.street}, {loc.city}, {loc.state} {loc.zip}", "", None),
                _row("Care", ", ".join(loc.care), "", None),
                _row("Phone", loc.phone, "", None),
                _row("Administrator", loc.admin, "", None),
            ],
            account_id=account_id,
            confidence="low",
            basis="A person has to decide this one.",
            place=self._about(key, loc),
            options=[
                self.option(a, self.evidence(a, loc), self.confidence(a, loc)[1])
                # The SOP keeps this one where it is, and there is already one of ours to link it to.
                | {
                    "pickable": not (
                        self.protected(a) and any(self.ours(b) and b["status"] == "Active" for b in accounts)
                    )
                }
                for a in accounts
            ]
            if options
            else [],
            allow_none=allow_none,
            context=self.context(loc, *accounts),
            facts=self.facts(loc, *accounts, *also),
        )

    def option(self, account: dict, rows: list[dict], basis: str) -> dict:
        people = [f"{c['name']} ({c['title']})" for c in self.people.get(account["account_id"], [])]
        return {
            "account_id": account["account_id"],
            "name": account["name"],
            "basis": basis,
            "rows": [
                *rows,
                _row("Status", "", account["status"], None),
                _row("Revenue", "", usd(account["lifetime_revenue"]), None),
                _row("Unpaid", "", usd(account["outstanding_ar"]), None),
                _row("Active contacts", "", ", ".join(people), None),
            ],
        }

    def new_account(self, loc: Location, note: str) -> tuple[dict, list[str]]:
        unknown = [c for c in loc.care if c not in CARE_TYPES]
        warnings = [f"Care offering not recognised: {c}. Set the care type by hand." for c in unknown]
        known = [c for c in loc.care if c in CARE_TYPES]
        main = known[0] if known else None
        if len(known) > 1:
            warnings.append(
                f"The CRM holds one care type and the website lists {_list(known)}. {main} is used because it is listed "
                "first, which may not be the main service."
            )
        extra = [c for c in loc.care if c != main]
        fields = {
            "name": loc.name,
            "parent_id": self.parent_id,
            "billing_street": loc.street,
            "billing_city": loc.city,
            "billing_state": loc.state,
            "billing_zip": loc.zip,
            "care_type": CARE_TYPES[main] if main else "",
            "status": "Active",
            "phone": loc.phone,
            "note": note + (f" Also offers {', '.join(extra)}." if extra else ""),
        }
        return fields, warnings

    def lookalikes(
        self, loc: Location, ruled_out: Iterable[str] = ()
    ) -> tuple[list[tuple[dict, list[str]]], list[str]]:
        """(accounts elsewhere that might be this facility, problems in the history of its address)."""
        possible = {
            a["account_id"]: (a, why) for a in self.live
            if a["account_id"] not in ruled_out and (why := looks_like(a, loc))
        }  # fmt: skip
        problems = []
        for old in candidates(loc, self.history):
            end, problem = follow(self.by_id, old["account_id"])
            if problem:
                problems.append(f"{old['name']} ({old['account_id']}) was at this address, but {problem}.")
            elif end not in possible and end not in ruled_out:
                possible[end] = (self.by_id[end], [f"replaced {old['name']}, which was at this address"])
        return list(possible.values()), problems

    def create(self, key: str, loc: Location, asked: Choice | None, ruled_out: set[str]) -> Proposal:
        possible, problems = self.lookalikes(loc, ruled_out)
        if possible or (problems and not asked):
            found = [f"{a['name']} at {_where(a)} ({_list(why)})" for a, why in possible]
            return self.question(
                key, loc,
                "No CRM account has this community's address, but it may be there under another one. "
                + " ".join(([f"Look at {_list(found)}."] if found else []) + problems) + self.again.get(key, ""),
                [a for a, _ in possible], why="Is this already in the CRM?", allow_none=True,
                also=self.changed.get(key, []),
            )  # fmt: skip
        fields, warnings = self.new_account(loc, "Added from the Bellhaven website; no existing account found.")
        similar = [
            a for a in self.live
            if same_wording(a["name"], loc.name) or norm_zip(a["billing_zip"]) == norm_zip(loc.zip)
        ]  # fmt: skip
        warnings += [
            f"{'Ruled out by a reviewer' if asked and a['account_id'] in asked.separate else 'Similar, but at another address'}: "
            f"{a['name']}, {_where(a)} ({_parent_label(a)})."
            for a in similar
        ]
        return Proposal(
            kind="create",
            title=f"Create {loc.name}",
            reason="The website lists this community, but no CRM account has its address, or its name and phone.",
            evidence=[
                _row("Name", loc.name, "", False),
                _row("Address", f"{loc.street}, {loc.city}, {loc.state} {loc.zip}", "", False),
                _row("Care", ", ".join(loc.care), "", None),
                _row("Phone", loc.phone, "", None),
            ],
            create=fields,
            confidence="medium" if similar or asked else "high",
            basis=f"{asked.by} decided that no existing account is this facility (“{asked.reason}”)." if asked
            else "Searched every account by address, phone, and name with town. " + (
                f"{len(similar)} similar, at another address." if similar else "Nothing similar was found."),
            warnings=warnings,
            place=self._about(key, loc),
            context=self.context(loc),
            facts=self.facts(loc, *similar),
            around=self.around(loc),
            separate=asked.separate if asked else [],
        )  # fmt: skip

    def corrections(self, account: dict, loc: Location) -> dict:
        """Every field where the website is the authority. Phone and care type are shown but never changed."""
        changes = {}
        if not self.ours(account):
            changes["parent_id"] = self.parent_id
        if account["name"] != loc.name:
            changes["name"] = loc.name
        # Billed from somewhere else: the town and zip belong to that address, not to the building.
        if norm_street(account["billing_street"]) == norm_street(loc.street):
            if account["billing_city"].lower() != loc.city.lower():
                changes["billing_city"] = loc.city
            if account["billing_state"].upper() != loc.state:
                changes["billing_state"] = loc.state
            if norm_zip(account["billing_zip"]) != norm_zip(loc.zip):
                changes["billing_zip"] = loc.zip
        if account["status"] != "Active":
            changes["status"] = "Active"
        return changes

    def risk(self, account: dict, loc: Location, changes: dict) -> str:
        """The worst of the changes decides. Low is only for a respelled name or a zip that everything else confirms."""
        seen = self.agreement(account, loc)
        if changes.keys() & {"parent_id", "status"}:
            return "high"
        for name in changes:
            respelled = name == "name" and same_wording(account["name"], loc.name)
            typo = (
                name == "billing_zip"
                and same_town(account, loc.city, loc.state)
                and (seen["phone"] or seen["administrator"])
            )
            if not (respelled or typo):
                return "medium"
        return "low"

    def fix(
        self, key: str, account: dict, loc: Location, changes: dict, others: list[dict], asked: Choice | None
    ) -> Proposal:
        """Correct the current record, or open a new one where the billing SOP forbids moving it."""
        evidence = self.evidence(account, loc)
        confidence, basis = self.confidence(account, loc)
        if asked:
            confidence, basis = "low", f"{asked.by} chose this account (“{asked.reason}”). {basis}"
        moving = "parent_id" in changes
        warnings = []
        if same_care(account["care_type"], loc.care) is False:
            warnings.append(
                f"The CRM says {account['care_type']} and the website lists {_list(loc.care)}. "
                "Check that this is the same facility. The care type is left as it is."
            )
        common = {
            "evidence": evidence, "account_id": account["account_id"], "before": account, "confidence": confidence,
            "basis": basis, "place": self._about(key, loc), "context": self.context(loc, account),
            "facts": self.facts(loc, account), "around": self.around(loc, account) if moving else {},
            "separate": asked.separate if asked else [],
        }  # fmt: skip
        if moving and billing(account) == "protected":
            note = f"Created after change of ownership. Billing history stays on {account['account_id']}."
            fields, more = self.new_account(loc, note)
            if others:
                warnings.append(
                    f"{_count(len(others), 'account')} at this address will be compared with the new one on the next run."
                )
            return Proposal(
                kind="chow_create",
                title=f"Open a new Bellhaven account for {loc.name}",
                reason=f"Bellhaven now runs this facility, but the CRM has {_owner(account)} for it, and it has "
                f"{_money(account)}. The billing SOP says to keep it unchanged, create a new account under Bellhaven "
                "and link the old one to it.",
                create=fields,
                warnings=more + warnings,
                **common,
            )
        reasons = []
        if moving:
            reasons.append(
                f"The website lists this facility under Bellhaven, but the CRM has {_owner(account)} for it. "
                f"It has {_money(account)}, so the billing SOP allows moving it directly."
            )
        if "name" in changes:
            reasons.append(
                "The name differs slightly from the website."
                if same_wording(account["name"], loc.name)
                else "The CRM name does not match the website, most likely because it predates a rebrand."
            )
        if changes.keys() & set(ADDRESS):
            reasons.append("Part of the address differs from the website, while the rest identifies the same facility.")
        if "status" in changes:
            reasons.append(f"The website lists this facility, but the CRM account is {account['status'] or 'blank'}.")
            if account["note"]:
                warnings.append(f"Read its note before reactivating it: {account['note']}")
        if asked and others:
            reasons.append(f"{_count(len(others), 'account')} at this address could have been kept instead.")
        verb = (
            "Move" if moving else "Rename" if "name" in changes
            else "Reactivate" if "status" in changes else "Correct the address of"
        )  # fmt: skip
        target = " to Bellhaven" if moving else f" to {loc.name}" if "name" in changes else ""
        return Proposal(
            kind="update",
            title=f"{verb} {account['name']}{target}",
            reason=" ".join(reasons),
            changes={**changes, "note": _correction_note(account, changes)},
            risk=self.risk(account, loc, changes),
            warnings=warnings,
            **common,
        )

    def address(self, key: str, account: dict, loc: Location) -> Proposal | None:
        """The account is billed at another street. That can be right, so changing it takes a separate confirmation."""
        street = account["billing_street"]
        if not street or is_po_box(street) or norm_street(street) == norm_street(loc.street):
            return None
        new = dict(zip(ADDRESS, (loc.street, loc.city, loc.state, loc.zip), strict=True))
        changes = {k: v for k, v in new.items() if account[k].lower() != v.lower()}
        return Proposal(
            kind="address",
            title=f"Check the billing address of {account['name']}",
            reason="The name, phone and town identify this facility, but the CRM bills a different street from the one on "
            "the website. A billing office can be somewhere else, so leave it unless billing confirms it is wrong.",
            evidence=self.evidence(account, loc),
            account_id=account["account_id"],
            changes={**changes, "note": _correction_note(account, changes)},
            before=account,
            confidence="low",
            basis="The website gives the building's address. It says nothing about where bills go.",
            confirm="Billing confirmed that invoices should go to the address on the website.",
            place=self._about(key, loc),
            facts=self.facts(loc, account),
        )

    def extra_copy(
        self, key: str, account: dict, keep: dict, loc: Location, after: dict, requires: str, asked: Choice | None
    ) -> Proposal:
        """Another account for the same facility: close it, or only link it if the billing SOP protects it.

        `after` is what is being corrected on the kept account, and `requires` the proposal that makes it ours.
        """
        why = sorted(self.signals(keep, loc) - self.signals(account, loc))
        evidence = [
            {**row, "kept": kept_row["crm"]}
            for row, kept_row in zip(self.evidence(account, loc), self.evidence(keep, loc), strict=True)
        ]
        amounts = "Revenue, unpaid AR"
        evidence.append({**_row(amounts, "Not on site", _money(account), None), "kept": _money(keep)})
        seen = self.agreement(account, loc)
        agree = [k for k in IDENTITY if seen[k]]
        differ = [k for k in IDENTITY if seen[k] is False]
        here = same_address(account, loc.street, loc.city, loc.state, loc.zip)
        where = ["address"] * here + ["care type"] * bool(seen["care type"])
        parts = [f"same {_list(where)}"] if where else ["neither the address nor the care type is the same"]
        parts += [f"{_list(agree)} {'agrees' if len(agree) == 1 else 'agree'} with the website"] if agree else []
        joined = here and self.joined(account, loc)
        if differ:
            could_be = "" if agree or joined else ", so it could be a separate facility in the same building"
            parts.append(f"{_list(differ)} {'does' if len(differ) == 1 else 'do'} not{could_be}")
        if joined:
            parts.append(f"Bellhaven announced that {_parent_label(account)} joined it, and lists one community here")
        confidence = "medium" if agree or seen["care type"] else "low"
        if joined and seen["care type"]:
            confidence = "high"
        basis = _sentence("; ".join(parts))
        if asked:
            confidence, basis = "low", f"{asked.by} chose the account to keep (“{asked.reason}”). {basis}"
        contacts = self.leftover_contacts(account, keep)
        warnings = [
            f"Active contact {c['name']} ({c['title'] or 'no title'}) is not on the kept account. "
            "They stay on this one, so move them by hand."
            for c in contacts if not c["on_kept"]
        ]  # fmt: skip
        if requires:
            warnings.insert(
                0, f"The kept account, {keep['name']}, has to be corrected first. Decide on that one before this."
            )
        common = {
            "evidence": evidence, "account_id": account["account_id"], "before": account, "confidence": confidence,
            "basis": basis, "place": self._about(key, loc), "target": keep, "target_after": after,
            "requires": requires, "contacts": contacts, "context": self.context(loc, account),
            "facts": self.facts(loc, account, keep),
        }  # fmt: skip
        kept = f"{keep['name']} ({keep['account_id']})"
        if not self.ours(account) and billing(account) == "protected":
            return Proposal(
                kind="chow_link",
                title=f"Link {account['name']} to its current account",
                reason=f"This facility already has a current account, {kept}. The old one has {_money(account)}, so the "
                "billing SOP says to keep it unchanged and only link it.",
                changes={"chow_current_account": keep["account_id"]},
                warnings=warnings,
                **common,
            )
        because = f"because {_list(why)}" if why else "as chosen by a reviewer"
        owed, revenue = account["outstanding_ar"], account["lifetime_revenue"]
        if revenue > 0:
            warnings.append(f"This copy has {usd(revenue)} of revenue history, which stays on it.")
        if owed > 0:
            warnings.append(f"This copy has {usd(owed)} unpaid. Tell billing before deactivating it.")
        return Proposal(
            kind="duplicate",
            title=f"Mark {account['name']} ({_parent_label(account)}) as a duplicate",
            reason=f"{'Both accounts are at the same address' if here else 'A reviewer said this is the same facility'}. "
            f"Keeping {kept}, {because}.",
            changes={
                "duplicate_of_account": keep["account_id"],
                "status": "Inactive",
                "note": _add_note(account, f"Duplicate of {kept}: same {'address' if here else 'facility'}."),
            },
            confirm=f"Billing knows about the {usd(owed)} unpaid on this copy and agreed to closing it."
            if owed > 0
            else "",
            warnings=warnings,
            **common,
        )

    def pick(self, copies: list[dict], loc: Location) -> dict | None:
        """The one account the evidence points to, or None.

        An account wins only if it has every reason any other one has, and at least one more. Conflicting
        reasons are never weighed against each other, and neither a missing parent nor an id is a reason.
        """
        signals = {a["account_id"]: self.signals(a, loc) for a in copies}
        return next(
            (
                a
                for a in copies
                if all(signals[a["account_id"]] > signals[b["account_id"]] for b in copies if b is not a)
            ),
            None,
        )

    def settle(
        self, key: str, loc: Location, copies: list[dict], elsewhere: set[str], contested: bool
    ) -> tuple[str, dict | None, list[Proposal]]:
        """Decide one location. Returns (category, the account it was matched to, proposals)."""
        asked = self.choices.get(key)
        chosen = next((a for a in self.live if asked and a["account_id"] == asked.account_id), None)
        if chosen and chosen not in copies and chosen not in [a for a, _ in self.lookalikes(loc)[0]]:
            chosen = None
        if asked and asked.account_id and not chosen:
            asked = None  # the chosen account has since been replaced or moved, so the question is open again
        # Declared to be another facility, or belonging to another community on the website.
        ruled_out = {*(asked.separate if asked else []), *elsewhere}

        def ask(
            why: str, reason: str, accounts: list[dict], allow_none: bool = True
        ) -> tuple[str, None, list[Proposal]]:
            return "unresolved", None, [
                self.question(
                    key, loc, reason + self.again.get(key, ""), accounts, why=why, allow_none=allow_none,
                    also=self.changed.get(key, []),
                )
            ]  # fmt: skip

        if contested and not (asked and asked.account_id):
            return ask(
                "Which account is this?",
                "Several communities on the website match the same CRM accounts, so nothing at this address is changed "
                "until each community has been given its own account.", copies,
            )  # fmt: skip
        if not copies and not chosen:
            proposal = self.create(key, loc, asked, ruled_out)
            return ("unresolved" if proposal.kind == "question" else "missing"), None, [proposal]

        if key in self.again:
            found = "One account is" if len(copies) == 1 else f"{len(copies)} accounts are"
            also = [a for a in self.changed.get(key, []) if a not in copies and a["account_id"] not in elsewhere]
            return ask("Which account should be kept?", f"{found} at this address.", [*copies, *also])
        if chosen and asked:
            same = [
                a for a in self.live
                if a["account_id"] in asked.offered and a["account_id"] not in ruled_out and a not in copies
            ]  # fmt: skip
            keep, rest = chosen, [a for a in [*copies, *same] if a is not chosen]
        elif len(copies) == 1:
            asked = None  # the answer was about other accounts
            keep, rest = copies[0], []
            seen = self.agreement(keep, loc)
            taken = bool(keep["parent_id"]) and not self.ours(keep)
            if not any(seen[k] for k in IDENTITY) and (taken or seen["care type"] is False):
                return ask(
                    "Is this the same facility?",
                    f"Only the address matches {keep['name']}, a {keep['care_type'] or 'blank'} account under {_owner(keep)}. "
                    f"The website lists {_list(loc.care)}. It could be a different facility in the same building.", copies,
                )  # fmt: skip
        else:
            asked = None
            # An account the SOP protects can't become the current one, so it doesn't compete with one that already is.
            protected = [a for a in copies if self.protected(a)]
            running = [a for a in copies if a not in protected]
            field_of = running if any(self.ours(a) and a["status"] == "Active" for a in running) else copies
            if other_care := [a for a in copies if self.agreement(a, loc)["care type"] is False]:
                return ask(
                    "Same facility or separate ones?",
                    f"{len(copies)} accounts are at this address, but {_list(a['name'] for a in other_care)} "
                    f"{'has' if len(other_care) == 1 else 'have'} a care type the website does not list here. Two "
                    "facilities can share a building, so none is closed until someone decides.", copies,
                )  # fmt: skip
            keep = field_of[0] if len(field_of) == 1 else self.pick(field_of, loc)
            if not keep:
                return ask(
                    "Which account should be kept?",
                    f"{len(copies)} accounts are at this address, and the evidence does not clearly favor one of them.",
                    copies,
                )  # fmt: skip
            rest = [a for a in copies if a is not keep]

        own = [a for a in rest if self.ours(a) and a["status"] == "Active"]
        if own and self.protected(keep):
            # The chosen account turned out to be one the SOP keeps with its old owner. Bellhaven's own is the current one.
            if len(own) > 1:
                return ask(
                    "Which account should be kept?",
                    f"The billing SOP keeps {keep['name']} with {_owner(keep)}, and Bellhaven has {len(own)} accounts here.",
                    [keep, *rest],
                )  # fmt: skip
            keep, rest = own[0], [keep, *(a for a in rest if a is not own[0])]

        unreadable = [a for a in [keep, *rest] if not self.ours(a) and billing(a) == "unknown"]
        unreadable += [a for a in rest if self.ours(a) and billing(a) == "unknown"]
        if unreadable:
            return "unresolved", None, [
                self.question(
                    f"{key}|billing|{a['account_id']}", loc,
                    f"{a['name']} has {_money(a)} in the CRM. The billing SOP can't be applied without both amounts. "
                    "Correct them in the CRM, then compare again.", [a], why="Billing amounts are missing",
                    allow_none=False, account_id=a["account_id"], options=False,
                )
                for a in unreadable
            ]  # fmt: skip

        changes = self.corrections(keep, loc)
        opens_new = "parent_id" in changes and billing(keep) == "protected"
        at_address = same_address(keep, loc.street, loc.city, loc.state, loc.zip)
        if ("parent_id" in changes or not at_address) and not asked:
            # Before moving or replacing this account, rule out that another one is the facility's.
            known = {a["account_id"] for a in copies} | ruled_out
            rivals = [a for a in self.live if a["account_id"] not in known and looks_like(a, loc)]
            if rivals:
                return ask(
                    "Is this already in the CRM?",
                    f"{keep['name']} is {'at this address' if at_address else 'in this town'} under {_owner(keep)}, but "
                    f"{_list(f'{a['name']} at {_where(a)} ({_list(looks_like(a, loc))})' for a in rivals)} "
                    "could be this facility too.", [*copies, *rivals],
                )  # fmt: skip
        # Accounts another community on the website may own are never closed as copies of this one.
        rest = [a for a in rest if a["account_id"] not in elsewhere]
        if opens_new and rest and not asked:
            return ask(
                "Which account should be kept?",
                f"The evidence points to {keep['name']}, which the billing SOP keeps where it is. Before a new account is "
                f"opened, someone has to say what {_list(a['name'] for a in rest)} is.", copies,
            )  # fmt: skip
        if opens_new:
            return "new owner", keep, [self.fix(key, keep, loc, changes, rest, asked)]
        fixes = [self.fix(key, keep, loc, part, rest, asked) for part in self.split(keep, changes)]
        requires = next((p.fingerprint for p in fixes if p.changes.keys() & {"parent_id", "status"}), "")
        address = self.address(key, keep, loc)
        extras = [self.extra_copy(key, a, keep, loc, changes, requires, asked) for a in rest]
        return "correction" if changes else "correct", keep, [*fixes, *([address] if address else []), *extras]

    def split(self, account: dict, changes: dict) -> list[dict]:
        """The corrections still to ask about, then those a reviewer declined before.

        Kept apart, so that a declined field is not asked again and can't hide a new difference on the same account.
        """
        past = [d for d in self.declined.get(account["account_id"], []) if d.items() & changes.items()]
        left = {k: v for k, v in changes.items() if not any(d.get(k) == v for d in past)}
        return [part for part in [left, *past] if part and part.items() <= changes.items()]

    # --- Accounts under Bellhaven that no location matched -------------------------------------------------------

    def _moved_to(self, account: dict, locations: list[Location]) -> str:
        same = [
            loc
            for loc in locations
            if same_wording(loc.name, account["name"]) or same_phone(loc.phone, account["phone"])
        ]
        return (
            f" It may have moved: the website lists {same[0].name} at {same[0].street}, {same[0].city}." if same else ""
        )

    def unlisted(self, account: dict, locations: list[Location]) -> Proposal:
        key = f"unlisted|{account['account_id']}"
        place = {
            "key": key,
            "name": account["name"],
            "city": account["billing_city"],
            "state": account["billing_state"],
        }
        others = [
            a for a in self.live
            if a["parent_id"] in self.by_id and not self.ours(a) and a["status"] == "Active"
            and same_address(a, *(account[f] for f in ADDRESS))
        ]  # fmt: skip
        asked = self.answer(key, None)
        chosen = next((a for a in others if asked and a["account_id"] == asked.account_id), None)
        if asked and asked.account_id and not chosen:
            asked = None
        moved = self._moved_to(account, locations)
        common = {"account_id": account["account_id"], "place": place, "facts": self.facts(None, account, *others)}
        if others and billing(account) == "protected" and not (asked and not chosen):
            sure = [a for a in others if a["care_type"] and a["care_type"] == account["care_type"]]
            other = chosen or (others[0] if len(others) == len(sure) == 1 else None)
            rows = [self._between(account, o) for o in others]  # our account is the one to compare with
            if not other:
                return Proposal(
                    kind="question",
                    title=f"{account['name']}: who runs it now?",
                    reason="This facility is no longer on the Bellhaven website and has "
                    f"{_money(account)}, so the billing SOP keeps it unchanged. It could be linked to a new owner's account, "
                    f"but {'more than one is' if len(others) > 1 else 'the one'} at this address"
                    f"{'' if len(others) > 1 else ' does not clearly match'}.{moved}{self.again.get(key, '')}",
                    evidence=[
                        _row("Name", account["name"], "", None), _row("Address", _where(account), "", None),
                        _row("Care", account["care_type"], "", None), _row("Phone", account["phone"], "", None),
                    ],
                    against="Bellhaven account",
                    confidence="low",
                    basis="A person has to decide this one.",
                    options=[self.option(o, r, "") | {"pickable": True} for o, r in zip(others, rows, strict=True)],
                    allow_none=True,
                    before=account,
                    **common,
                )  # fmt: skip
            return Proposal(
                kind="chow_link",
                title=f"Link {account['name']} to {other['name']}",
                reason=f"This facility is no longer on the Bellhaven website, and {_parent_label(other)} has an account at "
                f"the same address, so a change of owner is probable. The Bellhaven account has {_money(account)}, so the "
                "billing SOP says to keep it unchanged. The SOP doesn't say what to do when the new owner's account already "
                f"exists. Linking to it avoids creating a second one.{moved}",
                against=other["name"],
                evidence=self._between(other, account),
                changes={"chow_current_account": other["account_id"]},
                before=account,
                target=other,
                confidence="low" if asked else "medium",
                basis=f"{asked.by} chose this account (“{asked.reason}”)."
                if asked
                else "Same address and care type, and the only other owner there. The website never says it was sold.",
                warnings=[
                    f"Active contact {c['name']} ({c['title'] or 'no title'}) stays on the old account."
                    for c in self.people.get(account["account_id"], [])
                ],
                contacts=self.leftover_contacts(account, other),
                context=self.context(None, other),
                **common,
            )
        owner = f" {_list(f'{o["name"]} ({_parent_label(o)})' for o in others)} has the same address." if others else ""
        changes = {"status": "Needs Review"}
        if billing(account) != "protected":  # the SOP allows nothing to be written on a protected account
            changes["note"] = _add_note(
                account, f"No longer listed on the Bellhaven website. Confirm whether it was sold or closed.{owner}"
            )
        return Proposal(
            kind="review",
            title=f"Flag {account['name']} for review",
            reason="The CRM has this under Bellhaven, but the website no longer lists it. That does not prove it was "
            f"sold or closed, so the parent stays as it is until someone confirms.{owner}{moved}",
            evidence=[
                _row("Name", "Not listed", account["name"], False),
                _row("Address", "Not listed", _where(account), False),
                _row("Another owner at this address", ", ".join(o["name"] for o in others), "", None),
            ],
            changes=changes,
            before=account,
            confidence="medium",
            basis="The website was read completely and does not list it. Nothing says why.",
            risk="medium",
            **common,
        )

    def _between(self, other: dict, account: dict) -> list[dict]:
        """Two CRM accounts side by side, the reference first."""
        care = other["care_type"] == account["care_type"] if other["care_type"] and account["care_type"] else None
        return [
            _row("Name", other["name"], account["name"], other["name"] == account["name"]),
            _row("Street", other["billing_street"], account["billing_street"], True),
            _row("City, state, zip", _place(other), _place(account), _place(other) == _place(account)),
            _row("Parent", _parent_label(other), _parent_label(account), False),
            _row("Care", other["care_type"], account["care_type"], care),
            _row("Phone", other["phone"], account["phone"], same_phone(other["phone"], account["phone"])),
        ]


def facility_keys(locations: list[Location]) -> list[str]:
    """A name for each facility that survives a rebrand: its address, plus its page if several share one."""
    places = [f"{norm_street(loc.street)}|{norm_zip(loc.zip)}" for loc in locations]
    shared = Counter(places)
    return [f"{place}|{loc.slug}" if shared[place] > 1 else place for place, loc in zip(places, locations, strict=True)]


def share_out(
    matcher: Matcher, places: dict[str, Location], made: dict[str, str]
) -> tuple[dict[str, list[dict]], set[str]]:
    """Decide which community each account may belong to, where several share a building.

    Returns the candidates of each, and the communities that compete for the same account.
    """
    latest = {c.account_id: key for key, c in matcher.choices.items() if key in places and c.account_id}
    for key, choice in list(matcher.choices.items()):
        if latest.get(choice.account_id, key) != key:
            matcher.ask_again(key, choice, "the account has been given to another community since")

    def near(key: str, given: dict[str, str], separate: Iterable[str] = ()) -> list[dict]:
        pool = [
            a for a in matcher.live
            if a["account_id"] not in separate and given.get(a["account_id"], key) == key
        ]  # fmt: skip
        return candidates(places[key], pool)

    # An account belongs to the community it was created for, unless a reviewer gave it to another.
    created = {}
    for account_id, key in made.items():
        if account := matcher.by_id.get(account_id):
            # When a second community opens in the building, the first one's key gets longer.
            now = [
                k
                for k in places
                if k == key or (k.startswith(f"{key}|") and same_wording(account["name"], places[k].name))
            ]
            if now:
                created[account_id] = now[0]
    belongs = created | latest
    answers = {}
    for key, loc in places.items():
        taken = {i for i, owner in belongs.items() if owner != key}
        found = near(key, belongs)
        if not any(same_address(a, loc.street, loc.city, loc.state, loc.zip) for a in found):
            found = [a for a in matcher.live if a["account_id"] not in taken and looks_like(a, loc)]
        answers[key] = matcher.answer(key, loc, found, taken)
    given = created | {answer.account_id: key for key, answer in answers.items() if answer and answer.account_id}
    separate = {key: answer.separate if answer else [] for key, answer in answers.items()}
    settled = set(given.values())
    claims: dict[str, list[str]] = {}
    for key in places:
        for a in near(key, given, separate[key]):
            claims.setdefault(a["account_id"], []).append(key)
    contested: set[str] = set()
    for account_id, claimants in claims.items():
        open_ones = [key for key in claimants if key not in settled]
        if len(open_ones) > 1:
            contested.update(open_ones)
        elif len(claimants) > 1:
            # The others have an account of their own, so compare this one with whichever it resembles.
            name = matcher.by_id[account_id]["name"]
            alike = [key for key in claimants if same_wording(name, places[key].name)]
            given[account_id] = (alike or open_ones or claimants)[0]
    return {key: near(key, given, separate[key]) for key in places}, contested


def build_plan(
    locations: list[Location], accounts: list[dict], contacts: list[dict], *, complete: bool = True,
    made: dict[str, str] | None = None, **remembered,
) -> Plan:  # fmt: skip
    """Compare everything. `complete` is False when an absent location may just not have been read.

    `made` says which facility each account created by this tool was created for.
    """
    matcher = Matcher(accounts, contacts, **remembered)
    plan = Plan(complete=complete)
    matched: set[str] = set()
    keys = facility_keys(locations)
    matcher.shared = {loc.slug for key, loc in zip(keys, locations, strict=True) if key.endswith(f"|{loc.slug}")}
    options, contested = share_out(matcher, dict(zip(keys, locations, strict=True)), made or {})
    for key, loc in zip(keys, locations, strict=True):
        copies = options[key]
        elsewhere = {a["account_id"] for other in keys if other != key for a in options[other]}
        category, keep, proposals = matcher.settle(key, loc, copies, elsewhere, key in contested)
        matched |= {a["account_id"] for a in copies}
        matched |= {o["account_id"] for p in proposals for o in p.options}
        plan.proposals += proposals
        plan.facilities.append({
            "key": key, "slug": loc.slug, "name": loc.name, "category": category,
            "account_id": keep["account_id"] if keep else "",
        })  # fmt: skip
        if keep:
            matched.add(keep["account_id"])
            if category == "correct":
                plan.clean.append({
                    "account_id": keep["account_id"], "name": keep["name"], "street": keep["billing_street"],
                    "city": keep["billing_city"], "state": keep["billing_state"], "zip": keep["billing_zip"],
                    "parent": _parent_label(keep),
                })  # fmt: skip
    for account in matcher.live:
        if matcher.ours(account) and account["status"] == "Active" and account["account_id"] not in matched:
            if complete:
                plan.proposals.append(matcher.unlisted(account, locations))
            else:
                plan.suspended.append(account["account_id"])
    return plan
