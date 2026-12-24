"""Who runs a facility now, and what the billing SOP lets us do about it."""

from bellhaven.evidence import (
    Evidence,
    account_facts,
    add_note,
    listed,
    money,
    parent_label,
    place_of,
    row,
    same_text,
    weigh,
    where,
)
from bellhaven.identity import billing, same_phone, same_wording
from bellhaven.proposals import Choice, Proposal


def transfer(see: Evidence, account: dict) -> str:
    """What the billing SOP allows for an account at a facility that Bellhaven runs.

    none: it is already ours. move: change its parent. replace: keep it, open a new account and link the two.
    blocked: an amount can't be read, so nobody can tell.
    """
    if see.ours(account):
        return "none"
    return {"clear": "move", "protected": "replace", "unknown": "blocked"}[billing(account)]


def gone(
    see: Evidence,
    account: dict,
    others: list[dict],
    rivals: list[dict],
    chosen: dict | None,
    asked: Choice | None,
    moved: str,
    again: str,
    common: dict,
) -> Proposal:
    """One of our accounts whose facility is no longer on the website. `rivals` are other owners' accounts there.

    `others` are the ones a reviewer has not ruled out yet.
    """
    if billing(account) != "clear":
        return _with_money(see, account, others, rivals, chosen, asked, moved, again, common)
    owner = f" {listed(f'{o["name"]} ({parent_label(o)})' for o in others)} has the same address." if others else ""
    note = f"No longer listed on the Bellhaven website. Confirm whether it was sold or closed.{owner}"
    return Proposal(
        kind="review",
        title=f"Flag {account['name']} for review",
        reason="The CRM has this under Bellhaven, but the website no longer lists it. That does not prove it was "
        f"sold or closed, so the parent stays as it is until someone confirms.{owner}{moved}",
        evidence=[
            row("Name", "Not listed", account["name"], False),
            row("Address", "Not listed", where(account), False),
            row("Another owner at this address", ", ".join(o["name"] for o in others), "", None),
        ],
        changes={"status": "Needs Review", "note": add_note(account, note)},
        before=account,
        confidence="medium",
        basis="The website was read completely and does not list it. Nothing says why.",
        risk="medium",
        **common,
    )


def _with_money(
    see: Evidence,
    account: dict,
    others: list[dict],
    rivals: list[dict],
    chosen: dict | None,
    asked: Choice | None,
    moved: str,
    again: str,
    common: dict,
) -> Proposal:
    """An account that dropped off the website and has, or may have, a balance the SOP keeps in place.

    Nothing is written to it but a link, and that takes someone who confirmed who runs the facility now.
    """
    readable = billing(account) == "protected"
    care = {o["account_id"]: same_text(o["care_type"], account["care_type"]) for o in others}
    likely = others[0] if len(others) == 1 and care[others[0]["account_id"]] else None
    other = chosen or likely
    gone = f"This facility is no longer on the Bellhaven website, and it has {money(account)}."
    if readable and other:
        owner = parent_label(other)
        confidence, basis = weigh(
            {
                "name": same_wording(other["name"], account["name"]),
                "phone": same_phone(other["phone"], account["phone"]),
                "administrator": see.same_admin(other, account),
                "care type": care[other["account_id"]],
            },
            at_address=True,
            against=other["name"],
            care="the care types are different",
        )
        return Proposal(
            kind="chow_link",
            title=f"Link {account['name']} to {other['name']}",
            reason=f"{gone} {owner} has an account at the same address, so a change of owner is probable. It is not "
            "confirmed: the website doesn't say it was sold. The billing SOP keeps the old account unchanged, and "
            "doesn't say what to do when the new owner's account already exists. Linking to it avoids creating a "
            f"second one.{moved}",
            against=other["name"],
            evidence=between(other, account),
            changes={"chow_current_account": other["account_id"]},
            before=account,
            target=other,
            confidence=confidence,
            basis=(f"{asked.by} chose this account (“{asked.reason}”). " if asked else "") + basis,
            confirm=f"I confirmed that {owner} runs this facility now.",
            around={o["account_id"]: account_facts(o) for o in rivals if o is not other},
            warnings=[
                f"Active contact {c['name']} ({c['title'] or 'no title'}) stays on the old account."
                for c in see.people.get(account["account_id"], [])
            ],
            contacts=see.leftover_contacts(account, other),
            context=see.context(None, other),
            **common,
        )
    options = others if readable else []
    if options:
        found = "more than one is" if len(others) > 1 else "the one"
        unclear = "" if len(others) > 1 else " does not clearly match"
        todo = f"It could be linked to a new owner's account, but {found} at this address{unclear}."
    elif readable:
        todo = (
            "Find out who runs it now, for example from the state's licence records or the facility itself. Once the "
            "new owner has an account in the CRM, compare again and this becomes a link."
        )
    else:
        todo = "Correct the amounts in the CRM first, because the billing SOP depends on them. Then compare again."
    return Proposal(
        kind="question",
        title=f"{account['name']}: who runs it now?",
        reason=f"{gone} Nothing on it is changed until that is known. {todo}{moved}{again}",
        evidence=[
            row("Name", account["name"], "", None),
            row("Address", where(account), "", None),
            row("Care", account["care_type"], "", None),
            row("Phone", account["phone"], "", None),
        ],
        against="Bellhaven account",
        confidence="low",
        basis="A person has to decide this one.",
        options=[
            see.option(o, between(account, o), "") | {"pickable": care[o["account_id"]] is not False} for o in options
        ],
        allow_none=bool(options),
        before=account,
        **common,
    )


def between(other: dict, account: dict) -> list[dict]:
    """Two CRM accounts side by side, the reference first."""
    care = same_text(other["care_type"], account["care_type"])
    return [
        row("Name", other["name"], account["name"], other["name"] == account["name"]),
        row("Street", other["billing_street"], account["billing_street"], True),
        row("City, state, zip", place_of(other), place_of(account), place_of(other) == place_of(account)),
        row("Parent", parent_label(other), parent_label(account), False),
        row("Care", other["care_type"], account["care_type"], care),
        row("Phone", other["phone"], account["phone"], same_phone(other["phone"], account["phone"])),
    ]
