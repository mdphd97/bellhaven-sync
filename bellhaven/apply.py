"""Carry out a reviewer's decision. This is the only module that writes to the CRM."""

from collections.abc import Callable
from datetime import timedelta
from functools import partial

from bellhaven.config import Limits
from bellhaven.crm import CRM, CRMError, Unconfirmed
from bellhaven.identity import (
    LINKS,
    billing,
    is_current,
    is_replaced,
    norm_name,
    norm_street,
    norm_zip,
    same_address,
    same_wording,
    tidy,
)
from bellhaven.match import Choice, Proposal, account_facts, could_be, location_of
from bellhaven.store import OPEN, Row, Store

NOT_COMPARED = {"updated_at", "parent_name"}
AMOUNTS = {"lifetime_revenue", "outstanding_ar"}  # these move on their own, as people pay
KEPT_BY_PEOPLE = {"phone", "note"}
SHORTEST_REASON = 3


class NotWaiting(Exception):
    """The proposal was already decided, or another request is acting on it."""


class NotAllowed(Exception):
    """The decision can't be accepted as it is. Nothing was tried and nothing changed."""

    def __init__(self, message: str, code: str = "blocked"):
        super().__init__(message)
        self.code = code  # blocked, need_reason, need_confirm or bad_choice


class PartlyDone(CRMError):
    """Part of the change is in the CRM, and the rest is missing or can't be confirmed."""


class Refused(Exception):
    """Applying the proposal would be wrong or unsafe now."""


# --- Decisions ----------------------------------------------------------------------------------------------------


def why_not(store: Store, row: Row, max_hours: float = Limits.max_evidence_hours) -> str:
    """What stands in the way of approving this item, or an empty string."""
    proposal = row.proposal
    if row.status == "partial":
        return ""  # finishing it checks the CRM again, and leaving it half done is worse
    if proposal.kind == "question":
        return "This is a question to answer, not a change to approve."
    if proposal.blocked:
        return proposal.blocked
    seen = store.latest()
    if not seen or seen.age > timedelta(hours=max_hours):
        return "The evidence is too old. Compare the website and the CRM again first."
    if proposal.requires:
        first = store.by_fingerprint(proposal.requires)
        if first and first.status not in ("approved", "superseded"):
            state = {"pending": "still waiting", "applying": "being saved", "partial": "only partly saved"}
            return (
                f"This depends on “{first.proposal.title}”, which is {state.get(first.status, first.status)}. "
                "The account to keep has to be corrected before this one can be closed or linked to it."
            )
    return ""


def approve(
    store: Store,
    crm: CRM,
    proposal_id: int,
    actor: str,
    version: str | None = None,
    *,
    confirmed: bool = False,
    reason: str = "",
    max_hours: float = Limits.max_evidence_hours,
) -> None:
    """Apply a proposal. Check the stored status and result afterwards: it may have been refused.

    Raises NotWaiting, NotAllowed, or Changed if `version` is not the one stored.
    """
    row = store.get(proposal_id)
    if not row:
        raise NotWaiting
    if row.status in OPEN and (stop := why_not(store, row, max_hours)):
        raise NotAllowed(stop)
    if row.status in OPEN and row.proposal.confirm and not confirmed:
        raise NotAllowed(f"Tick the box to confirm this first: “{row.proposal.confirm}”", "need_confirm")
    checked = _reason(reason) if row.status in OPEN and row.proposal.confirm else ""
    again = row.status == "partial"
    if not store.claim(proposal_id, actor, version):
        raise NotWaiting
    row = store.get(proposal_id)
    try:
        result, account_id = _apply(store, crm, row, again)
    except (Refused, CRMError) as error:
        created = store.get(proposal_id).created_id
        # A half-saved item is only let go once the CRM was read and showed that nothing had been saved.
        unread = again and not isinstance(error, Refused)
        half_saved = created or unread or isinstance(error, Unconfirmed | PartlyDone)
        store.finish(proposal_id, "partial" if half_saved else "failed", str(error), actor=actor, account_id=created)
    except Exception:
        created = store.get(proposal_id).created_id
        message = "Unexpected error. See the app's log, then try again."
        store.finish(proposal_id, "partial" if created or again else "failed", message, actor=actor, account_id=created)
        raise
    else:
        told = f" Confirmed: {row.proposal.confirm} {checked}".rstrip() if checked else ""
        store.finish(proposal_id, "approved", result + told, actor=actor, account_id=account_id)


def _reason(text: str) -> str:
    reason = " ".join(text.split())
    if len(reason) < SHORTEST_REASON:
        raise NotAllowed("Say why in a few words. The next person to look at this will need it.", "need_reason")
    return reason


def reject(store: Store, proposal_id: int, actor: str, reason: str, version: str | None = None) -> None:
    """Leave the CRM as it is, for good."""
    if not store.set_aside(proposal_id, "rejected", _reason(reason), actor, version):
        raise NotWaiting


def defer(store: Store, proposal_id: int, actor: str, reason: str = "", version: str | None = None) -> None:
    """Put it aside undecided. It still counts as unfinished work."""
    if not store.set_aside(proposal_id, "deferred", " ".join(reason.split()), actor, version):
        raise NotWaiting


def choose(store: Store, proposal_id: int, choice: Choice, version: str | None = None) -> None:
    """Answer a question. Nothing is written to the CRM; the next comparison proposes what follows from it."""
    row = store.get(proposal_id)
    if not row:
        raise NotWaiting
    offered = {o["account_id"] for o in row.proposal.options}
    pickable = {o["account_id"] for o in row.proposal.options if o.get("pickable", True)}
    if row.proposal.kind != "question" or not (offered or row.proposal.allow_none):
        raise NotAllowed("There is nothing to choose here.", "bad_choice")
    if choice.account_id not in pickable and not (choice.account_id == "" and row.proposal.allow_none):
        raise NotAllowed("Choose one of the accounts shown.", "bad_choice")
    if not set(choice.separate) <= offered - {choice.account_id}:
        raise NotAllowed("The account you keep can't also be a separate facility.", "bad_choice")
    choice.reason = _reason(choice.reason)
    choice.facts, choice.offered = row.proposal.facts, sorted(offered)
    if not choice.account_id and not row.proposal.before:
        # "None of these" is about the accounts that were shown, not about ones that turn up later.
        choice.separate = sorted(offered)
    if not store.answer(proposal_id, choice, version):
        raise NotWaiting


# --- Writing to the CRM -------------------------------------------------------------------------------------------


def _apply(store: Store, crm: CRM, row: Row, again: bool) -> tuple[str, str]:
    """Return what happened and the account created or changed. `again` means an earlier attempt may have saved something."""
    proposal = row.proposal
    if proposal.kind == "create":
        if not row.created_id and (found := _already_made(crm, proposal, again)):
            store.created(row.id, found)
            return f"The CRM already had this account: {found}", found
        account_id = _ensure_account(store, crm, row, again)
        return f"Created {account_id}", account_id
    if proposal.kind == "chow_create":
        return _replace_after_sale(store, crm, row, again)

    current = tidy(crm.get(proposal.account_id))
    link = next((name for name in LINKS if name in proposal.changes), "")
    # Without the note, because a person who made the same fix by hand would not have written it.
    if not _differences(current, _without_note(proposal.changes)):
        if link:
            _confirm_link(crm, proposal, link, proposal.changes[link], partial(_check_target, saved=True))
        return "The CRM already had this change", proposal.account_id
    _check_unchanged(current, proposal.before)
    if "parent_id" in proposal.changes and (state := billing(current)) != "clear":
        raise Refused(
            "Billing SOP: this account has revenue and unpaid AR, so its parent must not change."
            if state == "protected"
            else "Billing SOP: the revenue or unpaid AR is missing, so it is not safe to change the parent."
        )
    if "parent_id" in proposal.changes:
        _check_around(crm, proposal)
    if link:
        _check_target(tidy(crm.get(proposal.changes[link])), proposal)
    if proposal.place.get("key", "").startswith("unlisted|") and link:
        _check_other_owners(crm, proposal)
    if proposal.kind == "duplicate":
        _check_contacts(crm, proposal)
    _update(crm, proposal.account_id, proposal.changes)
    if link:
        _confirm_link(crm, proposal, link, proposal.changes[link], partial(_check_target, saved=True))
    return "Saved to the CRM", proposal.account_id


def _confirm_link(
    crm: CRM, proposal: Proposal, link: str, target_id: str, check: Callable[[dict, Proposal], None]
) -> None:
    """Read both records again and make sure the link means what was approved, however it got there.

    Used after saving, when a reply was lost and when the CRM already had the link. If something is off, the item
    stays half saved: nothing more is written, and nobody is told that it worked.
    """
    try:
        source, target = tidy(crm.get(proposal.account_id)), tidy(crm.get(target_id))
    except CRMError as error:
        raise Unconfirmed(f"The link to {target_id} is saved, but could not be checked. {error}") from error
    try:
        if source[link] != target_id:
            raise Refused(f"It now points to {source[link] or 'nothing'}.")
        if proposal.kind.startswith("chow") and (changed := _differences(source, _protected(proposal.before, link))):
            raise Refused(f"The old account has changed too ({', '.join(changed)}).")
        check(target, proposal)
    except Refused as error:
        raise PartlyDone(
            f"The link to {target_id} is in the CRM, but it is not what was approved. {error} "
            "Look at both accounts, correct them in the CRM, then finish this."
        ) from error


def _protected(before: dict, link: str) -> dict:
    """What has to stay as it was on an account the SOP keeps. People may pay, or update a phone or a note."""
    return {k: v for k, v in before.items() if k != link and k not in AMOUNTS | KEPT_BY_PEOPLE}


def _replace_after_sale(store: Store, crm: CRM, row: Row, again: bool) -> tuple[str, str]:
    """Create the new owner's account and link the old one to it, picking up wherever an earlier attempt stopped."""
    proposal, old = row.proposal, tidy(crm.get(row.proposal.account_id))
    linked = old["chow_current_account"]
    if linked:
        successor = tidy(crm.get(linked))
        # An earlier attempt may have saved the link without the reply arriving.
        if linked == row.created_id or not _differences(successor, _without_note(proposal.create)):
            store.created(row.id, linked)
            _confirm_link(crm, proposal, "chow_current_account", linked, _check_successor)
            return f"The CRM already had this change: linked to {linked}", linked
        raise Refused(f"The old account is already linked to {successor['name']} ({linked}). Compare again.")
    created = row.created_id or _already_made(crm, proposal, again)
    if created:
        # Half done, so only the link is missing. People may have paid since.
        if changed := _differences(old, _protected(proposal.before, "chow_current_account")):
            raise Refused(
                f"{created} was created for this, but the old account has changed since ({', '.join(changed)}). "
                "Correct it in the CRM, then finish this."
            )
        store.created(row.id, created)
        _check_successor(tidy(crm.get(created)), proposal)
    else:
        _check_unchanged(old, proposal.before)
        if billing(old) != "protected":
            raise Refused("Billing SOP: this account no longer has both revenue and unpaid AR. Compare again.")
        created = _ensure_account(store, crm, row, again)
    try:
        _update(crm, proposal.account_id, {"chow_current_account": created})
    except CRMError as error:
        raise PartlyDone(f"Created {created}, but the old account is not linked to it yet. {error}") from error
    _confirm_link(crm, proposal, "chow_current_account", created, _check_successor)
    return f"Created {created} and linked the old account to it", created


def _check_successor(account: dict, proposal: Proposal) -> None:
    wanted = proposal.create
    wrong = _differences(account, {k: wanted[k] for k in ("parent_id", "status")})
    wrong += _another_place(account, wanted, wanted)
    if not same_wording(account["name"], wanted["name"]):
        wrong.append("name")
    if account["care_type"] and wanted["care_type"] and account["care_type"] != wanted["care_type"]:
        wrong.append("care_type")
    if wrong or is_replaced(account):
        raise Refused(
            f"{account['account_id']} was created for this, but it has changed since"
            f"{f' ({", ".join(wrong)})' if wrong else ''}. Correct it in the CRM, then finish this."
        )


def _check_target(target: dict, proposal: Proposal, saved: bool = False) -> None:
    """The account being linked to must be the one that was reviewed, corrected as far as this depends on.

    Once the link is saved, it has to be the same facility under the same owner. A new phone number is no reason to doubt it.
    """
    name = f"{target['name']} ({target['account_id']})"
    if target["account_id"] == proposal.account_id:
        raise Refused("An account can't be linked to itself.")
    if target["status"] != "Active" or is_replaced(target):
        raise Refused(f"{name} is no longer in use, so nothing can be linked to it. Compare again.")
    if not proposal.target:
        raise Refused("This was proposed before the other account was checked. Compare again.")
    then, after = proposal.target, proposal.target_after
    wrong = [k for k in ("parent_id", "status") if target[k] != after.get(k, then[k])]
    wrong += _another_place(target, then, {**then, **after})
    if norm_name(target["name"]) not in {norm_name(then["name"]), norm_name(after.get("name", then["name"]))}:
        wrong.append("name")
    wrong += [k for k in ("care_type", *(() if saved else ("phone",))) if target[k] != then[k]]
    if not saved and billing(target) != billing(then):
        wrong.append("billing")
    if wrong:
        first = " It has to be corrected before anything is linked to it." if after.keys() & set(wrong) else ""
        raise Refused(f"{name} is not as it was reviewed ({', '.join(wrong)}).{first} Compare again.")


def _another_place(account: dict, before: dict, after: dict) -> list[str]:
    """The address fields that match neither version, however they are spelled."""
    alike = {
        "billing_street": norm_street,
        "billing_city": str.lower,
        "billing_state": str.upper,
        "billing_zip": norm_zip,
    }
    return [k for k, same in alike.items() if same(account[k]) not in {same(before[k]), same(after[k])}]


def _check_other_owners(crm: CRM, proposal: Proposal) -> None:
    """Before linking an account that dropped off the website: nobody else may have turned up at its address."""
    old = proposal.before
    for a in map(tidy, crm.accounts()):
        account_id = a["account_id"]
        here = same_address(a, *(old[f] for f in ("billing_street", "billing_city", "billing_state", "billing_zip")))
        if not here or a["parent_id"] in ("", old["parent_id"]) or a["status"] != "Active" or is_replaced(a):
            continue
        if account_id != proposal.target["account_id"] and proposal.around.get(account_id) != account_facts(a):
            raise Refused(
                f"{a['name']} ({account_id}) could be the current account too, and wasn't reviewed. Compare again."
            )


def _check_contacts(crm: CRM, proposal: Proposal) -> None:
    """Someone added to the account since the review would be left behind without anyone having seen it."""
    now = {c["contact_id"] for c in crm.contacts() if c["account_id"] == proposal.account_id and c["is_active"] is True}
    if now != {c["contact_id"] for c in proposal.contacts}:
        raise Refused("The active contacts on this account changed since it was reviewed. Compare again.")


def _without_note(fields: dict) -> dict:
    return {k: v for k, v in fields.items() if k != "note"}


def _differences(account: dict, wanted: dict) -> list[str]:
    return [k for k, v in wanted.items() if k not in NOT_COMPARED and account.get(k) != v]


def _check_unchanged(current: dict, before: dict) -> None:
    changed = _differences(current, before)
    if changed:
        raise Refused(f"The account changed since this was proposed ({', '.join(changed)}). Run the pipeline again.")


def _update(crm: CRM, account_id: str, fields: dict) -> None:
    """Save, then read back."""
    crm.update(account_id, fields)
    try:
        saved = tidy(crm.get(account_id))
    except CRMError as error:
        raise Unconfirmed(f"The change was sent but could not be confirmed. {error}") from error
    missing = _differences(saved, fields)
    if missing:
        raise CRMError(f"The CRM accepted the change but did not save: {', '.join(missing)}")


def _check_around(crm: CRM, proposal: Proposal, again: bool = False) -> None:
    """Stop if there may already be an account for this facility that the reviewer didn't see as it is now."""
    loc = location_of(proposal.place)
    for a in map(tidy, crm.accounts()):
        account_id = a["account_id"]
        if account_id == proposal.account_id or is_replaced(a) or not could_be(a, loc):
            continue
        if account_id not in proposal.around:
            # It can't be told apart from an account someone else added, so the next comparison judges it as it is.
            why = "may be the account an earlier attempt created" if again else "may now be this facility"
            raise Refused(f"{a['name']} ({account_id}) {why}. Compare again.")
        ours_already = proposal.create and a["parent_id"] == proposal.create["parent_id"] and a["status"] == "Active"
        if ours_already and same_wording(a["name"], loc.name) and account_id not in proposal.separate:
            raise Refused(
                f"Bellhaven already has {a['name']} ({account_id}), and an account can't be deleted. Compare again."
            )
        if account_facts(a) != proposal.around[account_id]:
            raise Refused(f"{a['name']} ({account_id}), which could be this facility, has changed. Compare again.")


def _as_created(proposal: Proposal, again: bool) -> dict:
    """What a created account must look like. By the time of a retry, people may have updated its phone or care type."""
    return {k: v for k, v in _without_note(proposal.create).items() if not again or k not in ("phone", "care_type")}


def _already_made(crm: CRM, proposal: Proposal, again: bool = False) -> str:
    """The account an earlier attempt created without the reply arriving, or that someone made just like it by hand."""
    known, fields = {*proposal.around, proposal.account_id}, _as_created(proposal, again)
    return next(
        (
            a["account_id"]
            for a in map(tidy, crm.accounts())
            if a["account_id"] not in known and is_current(a) and not _differences(a, fields)
        ),
        "",
    )


def _ensure_account(store: Store, crm: CRM, row: Row, again: bool) -> str:
    """Create the account unless it exists. The CRM cannot delete, so a retry must never create a second one."""
    proposal, fields = row.proposal, row.proposal.create
    account_id = row.created_id or _already_made(crm, proposal, again)
    if not account_id:
        _check_around(crm, proposal, again)
        reply = crm.create(fields)
        account_id = reply.get("account_id") or _already_made(crm, proposal, again)
        if not account_id:
            raise Unconfirmed("The CRM accepted the new account but it cannot be found. Trying again checks first.")
    store.created(row.id, account_id)
    try:
        account = tidy(crm.get(account_id))
    except CRMError as error:
        raise PartlyDone(f"Created {account_id}, but it could not be confirmed. {error}") from error
    missing = _differences(account, _as_created(proposal, again))
    if missing:
        raise PartlyDone(f"Account {account_id} exists but these fields differ: {', '.join(missing)}")
    return account_id
