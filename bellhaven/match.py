"""Compare website locations with CRM accounts and propose corrections.

Pure functions: nothing here reads the network or writes anything.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field

from bellhaven.scrape import Location

PARENT_SUFFIX = "(Parent Account)"
BELLHAVEN = f"Bellhaven Senior Living {PARENT_SUFFIX}"

CARE_TYPES = {
    "Short-Term Rehabilitation & Nursing": "Skilled Nursing",
    "Assisted Living": "Assisted Living",
    "Memory Support": "Memory Care",
}

STREET_WORDS = {
    "n": "north", "s": "south", "e": "east", "w": "west",
    "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
    "ave": "avenue", "blvd": "boulevard", "cir": "circle", "ct": "court", "dr": "drive",
    "hwy": "highway", "ln": "lane", "pk": "pike", "pkwy": "parkway", "pl": "place",
    "rd": "road", "sq": "square", "st": "street", "ter": "terrace", "trl": "trail",
}  # fmt: skip


class MatchError(Exception):
    pass


@dataclass
class Proposal:
    kind: str  # update, duplicate, create, chow_create, chow_link or review
    title: str
    reason: str
    evidence: list[dict]  # rows of {field, other, crm, agrees}, plus kept when comparing copies
    against: str = "Website"  # what the "other" column of the evidence is
    account_id: str | None = None
    changes: dict = field(default_factory=dict)
    create: dict | None = None
    before: dict | None = None  # the account as it was when this was proposed
    confidence: str = "high"
    warnings: list[str] = field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        """Identifies the decision being asked for, so a decided item is never asked again."""
        target = {k: v for k, v in self.changes.items() if k != "note"}
        if self.create:
            place = (norm_street(self.create["billing_street"]), self.create["billing_zip"])
            target = {"create_at": place, "parent": self.create["parent_id"]}
        key = json.dumps([self.kind, self.account_id, target], sort_keys=True)
        return hashlib.sha256(key.encode()).hexdigest()


def words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]", " ", text.replace("&", " and ").replace(".", "").lower()).split()


def norm_street(street: str) -> str:
    return " ".join(STREET_WORDS.get(word, word) for word in words(street))


def norm_name(name: str) -> str:
    return " ".join(words(name))


def is_po_box(street: str) -> bool:
    return norm_street(street).startswith(("po box", "p o box"))


def needs_chow(account: dict) -> bool:
    """Billing SOP: with revenue history AND unpaid AR, the account must not change parent."""
    return account["lifetime_revenue"] > 0 and account["outstanding_ar"] > 0


def _same_town(account: dict, city: str, state: str) -> bool:
    return (account["billing_city"].lower(), account["billing_state"]) == (city.lower(), state)


def same_address(account: dict, street: str, city: str, state: str, zip_code: str) -> bool:
    mine = norm_street(account["billing_street"])
    return bool(mine) and mine == norm_street(street) and (
        account["billing_zip"] == zip_code or _same_town(account, city, state)
    )


def _at(account: dict, loc: Location) -> bool:
    return same_address(account, loc.street, loc.city, loc.state, loc.zip)


def candidates(loc: Location, live: list[dict]) -> list[dict]:
    # shortcut: two listed communities at one street address would share candidates,
    # split them by name if Bellhaven ever lists two on one campus.
    return [a for a in live if _at(a, loc)] or [
        a for a in live
        if norm_name(a["name"]) == norm_name(loc.name) and loc.phone and a["phone"] == loc.phone
        and _same_town(a, loc.city, loc.state)
    ]  # fmt: skip


def _parent_label(account: dict) -> str:
    return account["parent_name"].replace(f" {PARENT_SUFFIX}", "") or "No parent"


def _owner(account: dict) -> str:
    return _parent_label(account) if account["parent_name"] else "no parent"


def _money(account: dict) -> str:
    return f"${account['lifetime_revenue']:,} revenue, ${account['outstanding_ar']:,} unpaid"


def _amounts(account: dict) -> str:
    return f"${account['lifetime_revenue']:,}, ${account['outstanding_ar']:,}"


def _place(account: dict) -> str:
    return f"{account['billing_city']}, {account['billing_state']} {account['billing_zip']}"


def _row(name: str, other: str, crm: str, agrees: bool | None) -> dict:
    return {"field": name, "other": other or "None", "crm": crm or "None", "agrees": agrees}


def _add_note(account: dict, text: str) -> str:
    return f"{account['note']}\n{text}" if account["note"] else text


def _correction_note(account: dict, changes: dict) -> str:
    old = {**account, "parent_id": _parent_label(account) if account["parent_name"] else ""}
    was = [f"{k.removeprefix('billing_').removesuffix('_id')} {old[k] or 'blank'}" for k in changes]
    return _add_note(account, f"Corrected to match the Bellhaven website. Before: {'; '.join(was)}.")


class Matcher:
    def __init__(self, accounts: list[dict], contacts: list[dict]):
        parents = [a for a in accounts if a["name"] == BELLHAVEN]
        if len(parents) != 1:
            raise MatchError(f"Expected exactly one account named {BELLHAVEN!r}, found {len(parents)}")
        self.parent_id = parents[0]["account_id"]
        self.admins = {
            c["account_id"]: c["name"] for c in contacts if c["title"] == "Administrator" and c["is_active"]
        }
        # Accounts already resolved as duplicates or replaced after a sale are history, not candidates.
        self.live = [
            a for a in sorted(accounts, key=lambda a: a["account_id"])
            if not a["name"].endswith(PARENT_SUFFIX) and not a["duplicate_of_account"] and not a["chow_current_account"]
        ]  # fmt: skip

    def signals(self, account: dict, loc: Location) -> dict[str, bool]:
        """Reasons to trust one copy of a facility over another, strongest first."""
        admin = self.admins.get(account["account_id"], "")
        return {
            "it is the active one": account["status"] == "Active",
            "it is already under Bellhaven": account["parent_id"] == self.parent_id,
            "it has revenue history": account["lifetime_revenue"] > 0,
            "its phone matches the website": bool(loc.phone) and account["phone"] == loc.phone,
            "its administrator matches the website": bool(admin) and norm_name(admin) == norm_name(loc.admin),
        }

    def rank(self, account: dict, loc: Location) -> tuple:
        strong = [not hit for hit in self.signals(account, loc).values()]
        return (*strong, account["parent_id"] != "", account["account_id"])

    def evidence(self, account: dict, loc: Location) -> list[dict]:
        care = [CARE_TYPES.get(c, c) for c in loc.care]
        admin = self.admins.get(account["account_id"], "")
        return [
            _row("Name", loc.name, account["name"], loc.name == account["name"]),
            _row("Street", loc.street, account["billing_street"],
                 norm_street(loc.street) == norm_street(account["billing_street"])),
            _row("City, state, zip", f"{loc.city}, {loc.state} {loc.zip}", _place(account),
                 _same_town(account, loc.city, loc.state) and loc.zip == account["billing_zip"]),
            _row("Parent", "Bellhaven Senior Living", _parent_label(account), account["parent_id"] == self.parent_id),
            _row("Care", ", ".join(loc.care), account["care_type"], account["care_type"] in care),
            _row("Phone", loc.phone, account["phone"], loc.phone == account["phone"]),
            _row("Administrator", loc.admin, admin, norm_name(loc.admin) == norm_name(admin) if admin else None),
        ]  # fmt: skip

    def new_account(self, loc: Location, note: str) -> tuple[dict, list[str]]:
        unknown = [c for c in loc.care if c not in CARE_TYPES]
        warnings = [f"Care offering not recognised: {c}. Set the care type by hand." for c in unknown]
        main = next((c for c in loc.care if c in CARE_TYPES), None)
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

    def create(self, loc: Location) -> Proposal:
        fields, warnings = self.new_account(loc, "Added from the Bellhaven website; no existing account found.")
        lookalikes = [
            a for a in self.live
            if norm_name(a["name"]) == norm_name(loc.name) or a["billing_zip"] == loc.zip
        ]  # fmt: skip
        warnings += [
            f"Looks similar but is a different facility: {a['name']}, {a['billing_street']}, {_place(a)} ({_parent_label(a)})."
            for a in lookalikes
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
            confidence="medium" if lookalikes else "high",
            warnings=warnings,
        )

    def corrections(self, account: dict, loc: Location) -> dict:
        changes = {}
        if account["parent_id"] != self.parent_id:
            changes["parent_id"] = self.parent_id
        if account["name"] != loc.name:
            changes["name"] = loc.name
        if not _at(account, loc) and not is_po_box(account["billing_street"]):
            changes["billing_street"] = loc.street
        if account["billing_city"].lower() != loc.city.lower():
            changes["billing_city"] = loc.city
        if account["billing_state"] != loc.state:
            changes["billing_state"] = loc.state
        if account["billing_zip"] != loc.zip:
            changes["billing_zip"] = loc.zip
        if account["status"] != "Active":
            changes["status"] = "Active"
        return changes

    def fix(self, account: dict, loc: Location, unsure_copies: int) -> Proposal | None:
        changes = self.corrections(account, loc)
        if not changes:
            return None
        evidence = self.evidence(account, loc)
        confidence = "low" if unsure_copies else "high"
        moving = "parent_id" in changes
        if moving and needs_chow(account):
            note = f"Created after change of ownership. Billing history stays on {account['account_id']}."
            fields, warnings = self.new_account(loc, note)
            return Proposal(
                kind="chow_create",
                title=f"Open a new Bellhaven account for {loc.name}",
                reason=f"Bellhaven now runs this facility, but the CRM has {_owner(account)} for it, and it has "
                f"{_money(account)}. The billing SOP says to keep it unchanged, create a new account under Bellhaven "
                "and link the old one to it.",
                evidence=evidence,
                account_id=account["account_id"],
                create=fields,
                before=account,
                confidence=confidence,
                warnings=warnings,
            )
        reasons = []
        if moving:
            reasons.append(
                f"The website lists this facility under Bellhaven, but the CRM has {_owner(account)} for it. "
                f"It has {_money(account)}, so the billing SOP allows moving it directly."
            )
        if "name" in changes:
            minor = "bellhaven" in account["name"].lower()
            reasons.append(
                "The name differs slightly from the website." if minor
                else "The CRM name does not match the website, most likely because it predates a rebrand."
            )
        if changes.keys() & {"billing_street", "billing_city", "billing_state", "billing_zip"}:
            reasons.append("Part of the address differs from the website, while the rest identifies the same facility.")
        if "status" in changes:
            reasons.append(f"The website lists this facility, but the CRM account is {account['status']}.")
        if unsure_copies:
            plural = "account" if unsure_copies == 1 else "accounts"
            reasons.append(f"{unsure_copies} other {plural} at this address could be the right one to keep instead.")
        verb = (
            "Move" if moving else "Rename" if "name" in changes
            else "Reactivate" if "status" in changes else "Correct the address of"
        )  # fmt: skip
        target = " to Bellhaven" if moving else f" to {loc.name}" if "name" in changes else ""
        return Proposal(
            kind="update",
            title=f"{verb} {account['name']}{target}",
            reason=" ".join(reasons),
            evidence=evidence,
            account_id=account["account_id"],
            changes={**changes, "note": _correction_note(account, changes)},
            before=account,
            confidence=confidence,
        )

    def extra_copy(self, account: dict, keep: dict, loc: Location) -> Proposal:
        mine, best = self.signals(account, loc), self.signals(keep, loc)
        why = [text for text, hit in best.items() if hit and not mine[text]]
        evidence = [
            {**row, "kept": kept_row["crm"]}
            for row, kept_row in zip(self.evidence(account, loc), self.evidence(keep, loc), strict=True)
        ]
        evidence.append({**_row("Revenue, unpaid AR", "Not on site", _amounts(account), None), "kept": _amounts(keep)})
        warnings = []
        if keep["parent_id"] != self.parent_id:
            warnings.append(f"The kept account, {keep['name']}, still has to be moved to Bellhaven. Decide on that first.")
        common = {
            "evidence": evidence,
            "account_id": account["account_id"],
            "before": account,
            "confidence": "high" if why else "low",
        }
        kept = f"{keep['name']} ({keep['account_id']})"
        if account["parent_id"] != keep["parent_id"] and needs_chow(account):
            return Proposal(
                kind="chow_link",
                title=f"Link {account['name']} to its current account",
                reason=f"This facility already has a current account, {kept}. The old one has {_money(account)}, so the "
                "billing SOP says to keep it unchanged and only link it.",
                changes={"chow_current_account": keep["account_id"]},
                warnings=warnings,
                **common,
            )
        no_rival = not keep["parent_id"] and account["parent_id"]
        because = (
            f"because {' and '.join(why)}" if why
            else "but the evidence is thin: "
            + ("it is the only one without a competing parent" if no_rival else "they look equal, so it is the lowest id")
        )  # fmt: skip
        owed = account["outstanding_ar"]
        if owed > 0:
            warnings.append(f"This copy has ${owed:,} unpaid. Tell billing before deactivating it.")
        return Proposal(
            kind="duplicate",
            title=f"Mark {account['name']} ({_parent_label(account)}) as a duplicate",
            reason=f"Both accounts are at the same address. Keeping {kept}, {because}.",
            changes={
                "duplicate_of_account": keep["account_id"],
                "status": "Inactive",
                "note": _add_note(account, f"Duplicate of {kept}: same address."),
            },
            warnings=warnings,
            **common,
        )

    def unlisted(self, account: dict) -> Proposal:
        others = [
            a for a in self.live
            if a["parent_id"] not in ("", self.parent_id) and a["status"] == "Active"
            and same_address(a, account["billing_street"], account["billing_city"], account["billing_state"], account["billing_zip"])
        ]  # fmt: skip
        if others and needs_chow(account):
            other = others[0]
            return Proposal(
                kind="chow_link",
                title=f"Link {account['name']} to {other['name']}",
                reason=f"This facility is no longer on the Bellhaven website, and {_parent_label(other)} has an account at "
                f"the same address. The Bellhaven account has {_money(account)}, so the billing SOP says to keep it "
                "unchanged. The new owner's account already exists, so linking to it avoids creating a duplicate.",
                against=other["name"],
                evidence=[
                    _row("Name", other["name"], account["name"], other["name"] == account["name"]),
                    _row("Street", other["billing_street"], account["billing_street"], True),
                    _row("City, state, zip", _place(other), _place(account), _place(other) == _place(account)),
                    _row("Parent", _parent_label(other), _parent_label(account), False),
                    _row("Care", other["care_type"], account["care_type"], other["care_type"] == account["care_type"]),
                ],
                account_id=account["account_id"],
                changes={"chow_current_account": other["account_id"]},
                before=account,
                confidence="medium" if len(others) == 1 else "low",
                warnings=[
                    f"Another possible new owner is at this address: {o['name']} ({_parent_label(o)})." for o in others[1:]
                ],
            )
        owner = f" {others[0]['name']} ({_parent_label(others[0])}) has the same address." if others else ""
        return Proposal(
            kind="review",
            title=f"Flag {account['name']} for review",
            reason="The CRM has this under Bellhaven, but the website no longer lists it. That does not prove it was "
            f"sold or closed, so the parent stays as it is until someone confirms.{owner}",
            evidence=[
                _row("Name", "Not listed", account["name"], False),
                _row("Address", "Not listed", f"{account['billing_street']}, {_place(account)}", False),
                _row("Another owner at this address", others[0]["name"] if others else "", "", None),
            ],
            account_id=account["account_id"],
            changes={
                "status": "Needs Review",
                "note": _add_note(
                    account, f"No longer listed on the Bellhaven website. Confirm whether it was sold or closed.{owner}"
                ),
            },
            before=account,
            confidence="medium",
        )


def build_proposals(
    locations: list[Location], accounts: list[dict], contacts: list[dict]
) -> tuple[list[Proposal], list[dict]]:
    """Return (proposals, accounts that are already right)."""
    matcher = Matcher(accounts, contacts)
    proposals: list[Proposal] = []
    clean: list[dict] = []
    matched: set[str] = set()
    for loc in locations:
        copies = sorted(candidates(loc, matcher.live), key=lambda a: matcher.rank(a, loc))
        if not copies:
            proposals.append(matcher.create(loc))
            continue
        matched |= {a["account_id"] for a in copies}
        keep, *rest = copies
        extras = [matcher.extra_copy(a, keep, loc) for a in rest]
        correction = matcher.fix(keep, loc, sum(p.confidence == "low" for p in extras))
        if correction:
            proposals.append(correction)
        else:
            clean.append({
                "account_id": keep["account_id"], "name": keep["name"], "street": keep["billing_street"],
                "city": keep["billing_city"], "state": keep["billing_state"], "zip": keep["billing_zip"],
                "parent": _parent_label(keep),
            })  # fmt: skip
        proposals += extras
    for account in matcher.live:
        listed_as_ours = account["parent_id"] == matcher.parent_id and account["status"] == "Active"
        if listed_as_ours and account["account_id"] not in matched:
            proposals.append(matcher.unlisted(account))
    return proposals, clean
