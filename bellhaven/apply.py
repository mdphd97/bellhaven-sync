"""Carry out a reviewer's decision. This is the only module that writes to the CRM."""

from datetime import timedelta

from bellhaven.config import Limits
from bellhaven.crm import CRM, CRMError, Unconfirmed
from bellhaven.identity import (
    billing,
    is_current,
    is_replaced,
    norm_name,
    norm_street,
    norm_zip,
    same_wording,
    tidy,
)
from bellhaven.match import Choice, Proposal, account_facts, could_be, location_of
from bellhaven.store import OPEN, Row, Store

NOT_COMPARED = {"updated_at", "parent_name"}
AMOUNTS = {"lifetime_revenue", "outstanding_ar"}  # these move on their own, as people pay
SHORTEST_REASON = 3


class NotWaiting(Exception):
    """The proposal was already decided, or another request is acting on it."""


class NotAllowed(Exception):
    """The decision can't be accepted as it is. Nothing was tried and nothing changed."""

    def __init__(self, message: str, code: str = "blocked"):
        super().__init__(message)
        self.code = code  # blocked, need_reason, need_confirm or bad_choice


class PartlyDone(CRMError):
    """An account was created, and then something went wrong."""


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
    max_hours: float = Limits.max_evidence_hours,
) -> None:
    """Apply a proposal. Check the stored status and result afterwards: it may have been refused.

    Raises NotWaiting, NotAllowed, or Changed if `version` is not the one stored.
    """
    row = store.get(proposal_id)
    if not row:
        raise NotWaiting
    if row.status in OPEN and (reason := why_not(store, row, max_hours)):
        raise NotAllowed(reason)
    if row.status in OPEN and row.proposal.confirm and not confirmed:
        raise NotAllowed(f"Tick the box to confirm this first: “{row.proposal.confirm}”", "need_confirm")
    if not store.claim(proposal_id, actor, version):
        raise NotWaiting
    row = store.get(proposal_id)
    try:
        result, account_id = _apply(store, crm, row)
    except (Refused, CRMError) as error:
        created = store.get(proposal_id).created_id
        half_saved = created or isinstance(error, Unconfirmed)
        store.finish(proposal_id, "partial" if half_saved else "failed", str(error), actor=actor, account_id=created)
    except Exception:
        created = store.get(proposal_id).created_id
        message = "Unexpected error. See the app's log, then try again."
        store.finish(proposal_id, "partial" if created else "failed", message, actor=actor, account_id=created)
        raise
    else:
        told = f" Confirmed: {row.proposal.confirm}" if row.proposal.confirm else ""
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


def _apply(store: Store, crm: CRM, row: Row) -> tuple[str, str]:
    """Return what happened and the account created or changed."""
    proposal = row.proposal
    if proposal.kind == "create":
        if not row.created_id and (found := _already_made(crm, proposal)):
            store.created(row.id, found)
            return f"The CRM already had this account: {found}", found
        account_id = _ensure_account(store, crm, row)
        return f"Created {account_id}", account_id
    if proposal.kind == "chow_create":
        return _replace_after_sale(store, crm, row)

    current = tidy(crm.get(proposal.account_id))
    # Without the note, because a person who made the same fix by hand would not have written it.
    if not _differences(current, {k: v for k, v in proposal.changes.items() if k != "note"}):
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
    for link in ("duplicate_of_account", "chow_current_account"):
        if link in proposal.changes:
            _check_target(tidy(crm.get(proposal.changes[link])), proposal)
    if proposal.kind == "duplicate":
        _check_contacts(crm, proposal)
    _update(crm, proposal.account_id, proposal.changes, untouched=current if proposal.kind == "chow_link" else None)
    return "Saved to the CRM", proposal.account_id


def _replace_after_sale(store: Store, crm: CRM, row: Row) -> tuple[str, str]:
    """Create the new owner's account and link the old one to it, picking up wherever an earlier attempt stopped."""
    proposal, old = row.proposal, tidy(crm.get(row.proposal.account_id))
    linked = old["chow_current_account"]
    if linked:
        successor = tidy(crm.get(linked))
        # An earlier attempt may have saved the link without the reply arriving.
        if linked == row.created_id or not _differences(successor, _without_note(proposal.create)):
            return f"The CRM already had this change: linked to {linked}", linked
        raise Refused(f"The old account is already linked to {successor['name']} ({linked}). Compare again.")
    created = row.created_id or _already_made(crm, proposal)
    if created:
        # Half done. Only what the missing link depends on has to be as it was: people may have paid or closed it since.
        needed = {k: v for k, v in proposal.before.items() if k in ("parent_id", "duplicate_of_account")}
        if changed := _differences(old, needed):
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
        created = _ensure_account(store, crm, row)
    try:
        _update(crm, proposal.account_id, {"chow_current_account": created}, untouched=old)
    except CRMError as error:
        raise PartlyDone(f"Created {created}, but the old account is not linked to it yet. {error}") from error
    return f"Created {created} and linked the old account to it", created


def _check_successor(account: dict, proposal: Proposal) -> None:
    wanted = {k: proposal.create[k] for k in ("parent_id", "status", "billing_street", "billing_zip")}
    wrong = _differences(account, wanted)
    if wrong or is_replaced(account):
        raise Refused(
            f"{account['account_id']} was created for this, but it has changed since"
            f"{f' ({", ".join(wrong)})' if wrong else ''}. Correct it in the CRM, then finish this."
        )


def _check_target(target: dict, proposal: Proposal) -> None:
    """The account being linked to must be the one that was reviewed, corrected as far as this depends on."""
    name = f"{target['name']} ({target['account_id']})"
    if target["account_id"] == proposal.account_id:
        raise Refused("An account can't be linked to itself.")
    if target["status"] != "Active" or is_replaced(target):
        raise Refused(f"{name} is no longer in use, so nothing can be linked to it. Compare again.")
    if not proposal.target:
        raise Refused("This was proposed before the other account was checked. Compare again.")
    then, after = proposal.target, proposal.target_after
    wrong = [k for k in ("parent_id", "status") if target[k] != after.get(k, then[k])]
    alike = {"name": norm_name, "billing_street": norm_street, "billing_zip": norm_zip, "billing_city": str.lower}
    for k in ("name", "billing_street", "billing_city", "billing_state", "billing_zip", "care_type", "phone"):
        same = alike.get(k, str)
        if same(target[k]) not in {same(then[k]), same(after.get(k, then[k]))}:
            wrong.append(k)
    if billing(target) != billing(then):
        wrong.append("billing")
    if wrong:
        first = " It has to be corrected before anything is linked to it." if after.keys() & set(wrong) else ""
        raise Refused(f"{name} is not as it was reviewed ({', '.join(wrong)}).{first} Compare again.")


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


def _update(crm: CRM, account_id: str, fields: dict, untouched: dict | None = None) -> None:
    """Save, then read back. With `untouched`, everything else on the account must still be as it was."""
    crm.update(account_id, fields)
    try:
        saved = tidy(crm.get(account_id))
    except CRMError as error:
        raise Unconfirmed(f"The change was sent but could not be confirmed. {error}") from error
    missing = _differences(saved, fields)
    if missing:
        raise CRMError(f"The CRM accepted the change but did not save: {', '.join(missing)}")
    if untouched:
        kept = {k: v for k, v in untouched.items() if k not in fields and k not in AMOUNTS}
        if moved := _differences(saved, kept):
            raise CRMError(f"The link was saved, but other fields on the old account changed too: {', '.join(moved)}")


def _check_around(crm: CRM, proposal: Proposal) -> None:
    """Stop if there may already be an account for this facility that the reviewer didn't see as it is now."""
    loc = location_of(proposal.place)
    for a in map(tidy, crm.accounts()):
        account_id = a["account_id"]
        if account_id == proposal.account_id or is_replaced(a) or not could_be(a, loc):
            continue
        if account_id not in proposal.around:
            raise Refused(f"{a['name']} ({account_id}) may now be this facility. Compare again.")
        ours_already = proposal.create and a["parent_id"] == proposal.create["parent_id"] and a["status"] == "Active"
        if ours_already and same_wording(a["name"], loc.name) and account_id not in proposal.separate:
            raise Refused(
                f"Bellhaven already has {a['name']} ({account_id}), and an account can't be deleted. Compare again."
            )
        if account_facts(a) != proposal.around[account_id]:
            raise Refused(f"{a['name']} ({account_id}), which could be this facility, has changed. Compare again.")


def _already_made(crm: CRM, proposal: Proposal) -> str:
    """The account an earlier attempt created without the reply arriving, if there is one."""
    known, fields = {*proposal.around, proposal.account_id}, _without_note(proposal.create)
    return next(
        (a["account_id"] for a in map(tidy, crm.accounts()) if a["account_id"] not in known and is_current(a)
         and not _differences(a, fields)), "",
    )  # fmt: skip


def _ensure_account(store: Store, crm: CRM, row: Row) -> str:
    """Create the account unless it exists. The CRM cannot delete, so a retry must never create a second one."""
    proposal, fields = row.proposal, row.proposal.create
    account_id = row.created_id or _already_made(crm, proposal)
    if not account_id:
        _check_around(crm, proposal)
        reply = crm.create(fields)
        account_id = reply.get("account_id") or _already_made(crm, proposal)
        if not account_id:
            raise Unconfirmed("The CRM accepted the new account but it cannot be found. Trying again checks first.")
    store.created(row.id, account_id)
    try:
        account = tidy(crm.get(account_id))
    except CRMError as error:
        raise PartlyDone(f"Created {account_id}, but it could not be confirmed. {error}") from error
    missing = _differences(account, _without_note(fields))
    if missing:
        raise PartlyDone(f"Account {account_id} exists but these fields differ: {', '.join(missing)}")
    return account_id
