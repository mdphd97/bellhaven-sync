"""Compare website locations with CRM accounts and propose corrections.

Pure functions: nothing here reads the network or writes anything.

For each location the questions are asked in this order, and the first one that can't be answered
from the evidence goes to a person instead of being guessed:

1. Which accounts could be this facility?       candidates(), Matcher.lookalikes()
2. Which one of them is its current record?     Matcher.pick()
3. What on that record is wrong?                Matcher.corrections()
4. Does the billing SOP allow the change?       ownership.transfer()
"""

from collections import Counter
from collections.abc import Iterable

from bellhaven.config import OPERATOR_PARENT, PARENT_SUFFIX
from bellhaven.evidence import (
    IDENTITY,
    Evidence,
    account_facts,
    add_note,
    fact_changes,
    listed,
    money,
    owner_of,
    parent_label,
    row,
    usd,
    where,
)
from bellhaven.identity import (
    CARE_TYPES,
    billing,
    building,
    follow,
    is_po_box,
    is_replaced,
    norm_street,
    norm_zip,
    same_address,
    same_care,
    same_phone,
    same_town,
    same_wording,
    tidy,
)
from bellhaven.ownership import gone, transfer
from bellhaven.proposals import Choice, Plan, Proposal
from bellhaven.scrape import Location

ADDRESS = ("billing_street", "billing_city", "billing_state", "billing_zip")


class MatchError(Exception):
    pass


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


def could_be(account: dict, loc: Location) -> bool:
    """At the address, or suspiciously similar somewhere else."""
    return same_address(account, loc.street, loc.city, loc.state, loc.zip) or bool(looks_like(account, loc))


def location_of(place: dict) -> Location:
    """The facility a proposal is about, as far as finding its accounts needs it."""
    return Location(
        "", place["name"], place["street"], place["city"], place["state"], place["zip"], (), phone=place["phone"]
    )


def _correction_note(account: dict, changes: dict) -> str:
    old = {**account, "parent_id": parent_label(account) if account["parent_name"] else ""}
    was = [f"{k.removeprefix('billing_').removesuffix('_id')} {old[k] or 'blank'}" for k in changes]
    return add_note(account, f"Corrected to match the Bellhaven website. Before: {'; '.join(was)}.")


def _count(number: int, noun: str) -> str:
    return f"{number} other {noun}{'' if number == 1 else 's'}"


class Matcher:
    """Decides one location at a time. `see` holds the evidence, `live` the accounts that could still be the answer."""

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
        self.see = Evidence(parents[0]["account_id"], contacts, wrote or {}, news or [])
        self.choices, self.declined = dict(choices or {}), declined or {}
        self.again: dict[str, str] = {}  # why a question that was answered is asked again
        self.changed: dict[str, list[dict]] = {}  # and the accounts that made the difference
        self.by_id = {a["account_id"]: a for a in accounts}
        owners = {a["parent_id"] for a in accounts}
        facilities = [
            a for a in accounts
            if not a["name"].endswith(PARENT_SUFFIX) and (a["billing_street"] or a["account_id"] not in owners)
        ]  # fmt: skip
        # Accounts already resolved as duplicates or replaced after a sale are history, not candidates.
        self.live = [a for a in facilities if not is_replaced(a)]
        self.history = [a for a in facilities if is_replaced(a)]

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
            return self.ask_again(key, asked, f"{listed(a['name'] for a in unseen)} was not there then")
        live = {a["account_id"]: a for a in self.live}
        still = [i for i in seen if i in live and i not in taken]
        if still in ([], [asked.account_id]):
            return asked  # the other accounts have been dealt with, so the answer has done its work
        admin = asked.facts["website"].get("Administrator")

        def weighed(facts: dict) -> dict:
            """Only what a choice between accounts depends on: not what is owed, nor who else works there."""
            kept = {k: v for k, v in facts.items() if k not in ("Billing", "Contacts")}
            return kept | {"Administrator": admin if admin and admin in facts["Contacts"].split(", ") else ""}

        today = self.see.facts(loc, *(live[i] for i in still))
        then = {"website": asked.facts["website"], "accounts": {i: weighed(seen[i]) for i in still}}
        now = {"website": today["website"], "accounts": {i: weighed(today["accounts"][i]) for i in still}}
        changed = fact_changes(then, now, self.see.wrote)
        if not changed:
            return asked
        return self.ask_again(
            key, asked, "; ".join(changed), [i for i in still if then["accounts"][i] != now["accounts"][i]]
        )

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
                row("Name", loc.name, "", None),
                row("Address", f"{loc.street}, {loc.city}, {loc.state} {loc.zip}", "", None),
                row("Care", ", ".join(loc.care), "", None),
                row("Phone", loc.phone, "", None),
                row("Administrator", loc.admin, "", None),
            ],
            account_id=account_id,
            confidence="low",
            basis="A person has to decide this one.",
            place=self._about(key, loc),
            options=[
                self.see.option(a, self.see.rows(a, loc), self.see.confidence(a, loc)[1])
                # The SOP keeps this one where it is, and there is already one of ours to link it to.
                | {
                    "pickable": not (
                        self.see.protected(a) and any(self.see.ours(b) and b["status"] == "Active" for b in accounts)
                    )
                }
                for a in accounts
            ]
            if options
            else [],
            allow_none=allow_none,
            context=self.see.context(loc, *accounts),
            facts=self.see.facts(loc, *accounts, *also),
        )

    def new_account(self, loc: Location, note: str) -> tuple[dict, list[str]]:
        unknown = [c for c in loc.care if c not in CARE_TYPES]
        warnings = [f"Care offering not recognised: {c}. Set the care type by hand." for c in unknown]
        known = [c for c in loc.care if c in CARE_TYPES]
        main = known[0] if known else None
        if len(known) > 1:
            warnings.append(
                f"The CRM holds one care type and the website lists {listed(known)}. {main} is used because it is listed "
                "first, which may not be the main service."
            )
        extra = [c for c in loc.care if c != main]
        fields = {
            "name": loc.name,
            "parent_id": self.see.parent_id,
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
            found = [f"{a['name']} at {where(a)} ({listed(why)})" for a, why in possible]
            return self.question(
                key, loc,
                "No CRM account has this community's address, but it may be there under another one. "
                + " ".join(([f"Look at {listed(found)}."] if found else []) + problems) + self.again.get(key, ""),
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
            f"{a['name']}, {where(a)} ({parent_label(a)})."
            for a in similar
        ]
        return Proposal(
            kind="create",
            title=f"Create {loc.name}",
            reason="The website lists this community, but no CRM account has its address, or its name and phone.",
            evidence=[
                row("Name", loc.name, "", False),
                row("Address", f"{loc.street}, {loc.city}, {loc.state} {loc.zip}", "", False),
                row("Care", ", ".join(loc.care), "", None),
                row("Phone", loc.phone, "", None),
            ],
            create=fields,
            confidence="medium" if similar or asked else "high",
            basis=f"{asked.by} decided that no existing account is this facility (“{asked.reason}”)." if asked
            else "Searched every account by address, phone, and name with town. " + (
                f"{len(similar)} similar, at another address." if similar else "Nothing similar was found."),
            warnings=warnings,
            place=self._about(key, loc),
            context=self.see.context(loc),
            facts=self.see.facts(loc, *similar),
            around=self.around(loc),
            separate=asked.separate if asked else [],
        )  # fmt: skip

    def corrections(self, account: dict, loc: Location) -> dict:
        """Every field where the website is the authority. Phone and care type are shown but never changed."""
        changes = {}
        if not self.see.ours(account):
            changes["parent_id"] = self.see.parent_id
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
        seen = self.see.agreement(account, loc)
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
        evidence = self.see.rows(account, loc)
        confidence, basis = self.see.confidence(account, loc, settled=bool(asked))
        if asked:
            basis = f"{asked.by} chose this account (“{asked.reason}”). {basis}"
        moving = "parent_id" in changes
        warnings = []
        if same_care(account["care_type"], loc.care) is False:
            warnings.append(
                f"The CRM says {account['care_type']} and the website lists {listed(loc.care)}. "
                "Check that this is the same facility. The care type is left as it is."
            )
        common = {
            "evidence": evidence, "account_id": account["account_id"], "before": account, "confidence": confidence,
            "basis": basis, "place": self._about(key, loc), "context": self.see.context(loc, account),
            "facts": self.see.facts(loc, account), "around": self.around(loc, account) if moving else {},
            "separate": asked.separate if asked else [],
            "confirm": "" if confidence != "low" or asked else self.see.same_place(account, loc),
        }  # fmt: skip
        if moving and transfer(self.see, account) == "replace":
            note = f"Created after change of ownership. Billing history stays on {account['account_id']}."
            fields, more = self.new_account(loc, note)
            if others:
                warnings.append(
                    f"{_count(len(others), 'account')} at this address will be compared with the new one on the next run."
                )
            return Proposal(
                kind="chow_create",
                title=f"Open a new Bellhaven account for {loc.name}",
                reason=f"Bellhaven now runs this facility, but the CRM has {owner_of(account)} for it, and it has "
                f"{money(account)}. The billing SOP says to keep it unchanged, create a new account under Bellhaven "
                "and link the old one to it.",
                create=fields,
                warnings=more + warnings,
                **common,
            )
        reasons = []
        if moving:
            reasons.append(
                f"The website lists this facility under Bellhaven, but the CRM has {owner_of(account)} for it. "
                f"It has {money(account)}, so the billing SOP allows moving it directly."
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
            evidence=self.see.rows(account, loc),
            account_id=account["account_id"],
            changes={**changes, "note": _correction_note(account, changes)},
            before=account,
            confidence="low",
            basis="The website gives the building's address. It says nothing about where bills go.",
            confirm="Billing confirmed that invoices should go to the address on the website.",
            place=self._about(key, loc),
            facts=self.see.facts(loc, account),
        )

    def extra_copy(
        self, key: str, account: dict, keep: dict, loc: Location, after: dict, requires: str, asked: Choice | None
    ) -> Proposal:
        """Another account for the same facility: close it, or only link it if the billing SOP protects it.

        `after` is what is being corrected on the kept account, and `requires` the proposal that makes it ours.
        """
        why = sorted(self.see.signals(keep, loc) - self.see.signals(account, loc))
        evidence = [
            {**row, "kept": kept_row["crm"]}
            for row, kept_row in zip(self.see.rows(account, loc), self.see.rows(keep, loc), strict=True)
        ]
        amounts = "Revenue, unpaid AR"
        evidence.append({**row(amounts, "Not on site", money(account), None), "kept": money(keep)})
        here = same_address(account, loc.street, loc.city, loc.state, loc.zip)
        confidence, basis = self.see.confidence(account, loc, settled=bool(asked))
        confirm = "" if confidence != "low" or asked else self.see.same_place(account, loc)
        if asked:
            basis = f"{asked.by} chose the account to keep (“{asked.reason}”). {basis}"
        contacts = self.see.leftover_contacts(account, keep)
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
            "requires": requires, "contacts": contacts, "context": self.see.context(loc, account),
            "facts": self.see.facts(loc, account, keep),
        }  # fmt: skip
        kept = f"{keep['name']} ({keep['account_id']})"
        if transfer(self.see, account) == "replace":
            return Proposal(
                kind="chow_link",
                title=f"Link {account['name']} to its current account",
                reason=f"This facility already has a current account, {kept}. The old one has {money(account)}, so the "
                "billing SOP says to keep it unchanged and only link it. Linking to the account that is already there "
                "avoids creating a second one.",
                changes={"chow_current_account": keep["account_id"]},
                confirm=confirm,
                warnings=warnings,
                **common,
            )
        because = f"because {listed(why)}" if why else "as chosen by a reviewer"
        owed, revenue = account["outstanding_ar"], account["lifetime_revenue"]
        if revenue > 0:
            warnings.append(f"This copy has {usd(revenue)} of revenue history, which stays on it.")
        if owed > 0:
            warnings.append(f"This copy has {usd(owed)} unpaid. Tell billing before deactivating it.")
        return Proposal(
            kind="duplicate",
            title=f"Mark {account['name']} ({parent_label(account)}) as a duplicate",
            reason=f"{'Both accounts are at the same address' if here else 'A reviewer said this is the same facility'}. "
            f"Keeping {kept}, {because}.",
            changes={
                "duplicate_of_account": keep["account_id"],
                "status": "Inactive",
                "note": add_note(account, f"Duplicate of {kept}: same {'address' if here else 'facility'}."),
            },
            confirm=" ".join(
                part
                for part in (
                    confirm,
                    f"Billing knows about the {usd(owed)} unpaid on this copy and agreed to closing it."
                    if owed > 0
                    else "",
                )
                if part
            ),
            warnings=warnings,
            **common,
        )

    def pick(self, copies: list[dict], loc: Location) -> dict | None:
        """The one account the evidence points to, or None.

        An account wins only if it has every reason any other one has, and at least one more. Conflicting
        reasons are never weighed against each other, and neither a missing parent nor an id is a reason.
        """
        signals = {a["account_id"]: self.see.signals(a, loc) for a in copies}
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
            seen = self.see.agreement(keep, loc)
            taken = bool(keep["parent_id"]) and not self.see.ours(keep)
            if not any(seen[k] for k in IDENTITY) and (taken or seen["care type"] is False):
                return ask(
                    "Is this the same facility?",
                    f"Only the address matches {keep['name']}, a {keep['care_type'] or 'blank'} account under {owner_of(keep)}. "
                    f"The website lists {listed(loc.care)}. It could be a different facility in the same building.", copies,
                )  # fmt: skip
        else:
            asked = None
            # An account the SOP protects can't become the current one, so it doesn't compete with one that already is.
            protected = [a for a in copies if self.see.protected(a)]
            running = [a for a in copies if a not in protected]
            field_of = running if any(self.see.ours(a) and a["status"] == "Active" for a in running) else copies
            if other_care := [a for a in copies if self.see.agreement(a, loc)["care type"] is False]:
                return ask(
                    "Same facility or separate ones?",
                    f"{len(copies)} accounts are at this address, but {listed(a['name'] for a in other_care)} "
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

        own = [a for a in rest if self.see.ours(a) and a["status"] == "Active"]
        if own and self.see.protected(keep):
            # The chosen account turned out to be one the SOP keeps with its old owner. Bellhaven's own is the current one.
            if len(own) > 1:
                return ask(
                    "Which account should be kept?",
                    f"The billing SOP keeps {keep['name']} with {owner_of(keep)}, and Bellhaven has {len(own)} accounts here.",
                    [keep, *rest],
                )  # fmt: skip
            keep, rest = own[0], [keep, *(a for a in rest if a is not own[0])]

        unreadable = [a for a in [keep, *rest] if transfer(self.see, a) == "blocked"]
        unreadable += [a for a in rest if self.see.ours(a) and billing(a) == "unknown"]
        if unreadable:
            return "unresolved", None, [
                self.question(
                    f"{key}|billing|{a['account_id']}", loc,
                    f"{a['name']} has {money(a)} in the CRM. The billing SOP can't be applied without both amounts. "
                    "Correct them in the CRM, then compare again.", [a], why="Billing amounts are missing",
                    allow_none=False, account_id=a["account_id"], options=False,
                )
                for a in unreadable
            ]  # fmt: skip

        changes = self.corrections(keep, loc)
        opens_new = transfer(self.see, keep) == "replace"
        at_address = same_address(keep, loc.street, loc.city, loc.state, loc.zip)
        if ("parent_id" in changes or not at_address) and not asked:
            # Before moving or replacing this account, rule out that another one is the facility's.
            known = {a["account_id"] for a in copies} | ruled_out
            rivals = [a for a in self.live if a["account_id"] not in known and looks_like(a, loc)]
            if rivals:
                return ask(
                    "Is this already in the CRM?",
                    f"{keep['name']} is {'at this address' if at_address else 'in this town'} under {owner_of(keep)}, but "
                    f"{listed(f'{a['name']} at {where(a)} ({listed(looks_like(a, loc))})' for a in rivals)} "
                    "could be this facility too.", [*copies, *rivals],
                )  # fmt: skip
        # Accounts another community on the website may own are never closed as copies of this one.
        rest = [a for a in rest if a["account_id"] not in elsewhere]
        if opens_new and rest and not asked:
            return ask(
                "Which account should be kept?",
                f"The evidence points to {keep['name']}, which the billing SOP keeps where it is. Before a new account is "
                f"opened, someone has to say what {listed(a['name'] for a in rest)} is.", copies,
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
            if a["parent_id"] in self.by_id and not self.see.ours(a) and a["status"] == "Active"
            and same_address(a, *(account[f] for f in ADDRESS))
        ]  # fmt: skip
        asked = self.answer(key, None, others)
        chosen = next((a for a in others if asked and a["account_id"] == asked.account_id), None)
        if asked and asked.account_id and not chosen:
            asked = None
        moved = self._moved_to(account, locations)
        common = {"account_id": account["account_id"], "place": place, "facts": self.see.facts(None, account, *others)}
        again = self.again.get(key, "")
        if asked:  # an account that turned up after the answer has not been ruled out
            left = [a for a in others if a is chosen or a["account_id"] not in asked.offered]
        else:
            left = others
        return gone(self.see, account, left, others, chosen, asked, moved, again, common)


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
    matcher.see.shared = {loc.slug for key, loc in zip(keys, locations, strict=True) if key.endswith(f"|{loc.slug}")}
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
                    "parent": parent_label(keep),
                })  # fmt: skip
    for account in matcher.live:
        # An account waiting for a review still needs one if it has a balance that the SOP keeps in place.
        open_case = account["status"] == "Active" or (
            account["status"] == "Needs Review" and billing(account) != "clear"
        )
        if matcher.see.ours(account) and open_case and account["account_id"] not in matched:
            if complete:
                plan.proposals.append(matcher.unlisted(account, locations))
            else:
                plan.suspended.append(account["account_id"])
    return plan
