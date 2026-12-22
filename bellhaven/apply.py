"""Carry out a reviewer's decision. This is the only module that writes to the CRM."""

from bellhaven.crm import CRM, CRMError
from bellhaven.match import Proposal, needs_chow, same_address
from bellhaven.store import Store

NOT_COMPARED = {"updated_at", "parent_name"}


class NotWaiting(Exception):
    """The proposal was already decided, or another request is acting on it."""


class PartlyDone(CRMError):
    """An account was created, and then something went wrong."""

    def __init__(self, message: str, account_id: str):
        super().__init__(message)
        self.account_id = account_id


class Refused(Exception):
    """Applying the proposal would be wrong or unsafe now."""


def approve(store: Store, crm: CRM, proposal_id: int, actor: str, version: str | None = None) -> None:
    """Apply a proposal. Check the stored status and result afterwards: it may have been refused.

    Raises NotWaiting, or Changed if `version` is not the one stored.
    """
    if not store.claim(proposal_id, actor, version):
        raise NotWaiting
    try:
        result, account_id = _apply(crm, store.get(proposal_id).proposal)
    except (Refused, CRMError) as error:
        account_id = getattr(error, "account_id", "")
        store.finish(proposal_id, "failed", str(error), actor=actor, account_id=account_id)
    except Exception:
        store.finish(proposal_id, "failed", "Unexpected error. See the app's log, then try again.", actor=actor)
        raise
    else:
        store.finish(proposal_id, "approved", result, actor=actor, account_id=account_id)


def reject(store: Store, proposal_id: int, actor: str, reason: str = "", version: str | None = None) -> None:
    if not store.claim(proposal_id, actor, version):
        raise NotWaiting
    store.finish(proposal_id, "rejected", reason, actor=actor)


def _apply(crm: CRM, proposal: Proposal) -> tuple[str, str]:
    """Return what happened and the account created or changed."""
    if proposal.kind == "create":
        account = _ensure_account(crm, proposal.create, others_allowed=False)
        return f"Created {account['account_id']}", account["account_id"]
    if proposal.kind == "chow_create":
        old = crm.get(proposal.account_id)
        if _already_linked(crm, old, proposal):
            linked = old["chow_current_account"]
            return f"The CRM already had this change: linked to {linked}", linked
        _check_unchanged(old, proposal.before)
        account = _ensure_account(crm, proposal.create, others_allowed=True)
        try:
            _update(crm, proposal.account_id, {"chow_current_account": account["account_id"]})
        except CRMError as error:
            message = f"Created {account['account_id']}, but the old account is not linked to it yet. {error}"
            raise PartlyDone(message, account["account_id"]) from error
        return f"Created {account['account_id']} and linked the old account to it", account["account_id"]

    current = crm.get(proposal.account_id)
    # Without the note, because a person who made the same fix by hand would not have written it.
    if not _differences(current, {k: v for k, v in proposal.changes.items() if k != "note"}):
        return "The CRM already had this change", proposal.account_id
    _check_unchanged(current, proposal.before)
    if "parent_id" in proposal.changes and needs_chow(current):
        raise Refused("Billing SOP: this account has revenue and unpaid AR, so its parent must not change.")
    for link in ("duplicate_of_account", "chow_current_account"):
        if link in proposal.changes and not _is_current(crm.get(proposal.changes[link])):
            raise Refused("The account this points to is no longer in use. Run the pipeline again.")
    _update(crm, proposal.account_id, proposal.changes)
    return "Saved to the CRM", proposal.account_id


def _is_current(account: dict) -> bool:
    replaced = account["duplicate_of_account"] or account["chow_current_account"]
    return account["status"] != "Inactive" and not replaced


def _already_linked(crm: CRM, old: dict, proposal: Proposal) -> bool:
    """True if an earlier attempt saved the link but its reply never arrived."""
    if _differences(old, proposal.before) != ["chow_current_account"]:
        return False
    return not _differences(crm.get(old["chow_current_account"]), proposal.create)


def _differences(account: dict, wanted: dict) -> list[str]:
    return [k for k, v in wanted.items() if k not in NOT_COMPARED and account.get(k) != v]


def _check_unchanged(current: dict, before: dict) -> None:
    changed = _differences(current, before)
    if changed:
        raise Refused(f"The account changed since this was proposed ({', '.join(changed)}). Run the pipeline again.")


def _update(crm: CRM, account_id: str, fields: dict) -> None:
    crm.update(account_id, fields)
    try:
        saved = crm.get(account_id)
    except CRMError as error:
        raise CRMError(f"The change was sent but could not be confirmed. {error}") from error
    missing = _differences(saved, fields)
    if missing:
        raise CRMError(f"The CRM accepted the change but did not save: {', '.join(missing)}")


def _ensure_account(crm: CRM, fields: dict, others_allowed: bool) -> dict:
    """Create the account unless it exists. The CRM cannot delete, so a retry must never create a second one."""

    def at_address() -> list[dict]:
        place = (fields["billing_street"], fields["billing_city"], fields["billing_state"], fields["billing_zip"])
        return [a for a in crm.accounts() if _is_current(a) and same_address(a, *place)]

    def ours() -> dict | None:
        return next((a for a in at_address() if a["parent_id"] == fields["parent_id"]), None)

    account = ours()
    if not account:
        others = at_address()
        if others and not others_allowed:
            raise Refused(f"{others[0]['name']} now exists at this address. Run the pipeline again.")
        crm.create(fields)
        try:
            account = ours()
        except CRMError as error:
            raise CRMError(f"The new account was sent but could not be confirmed. {error}") from error
    if not account:
        raise CRMError("The CRM accepted the new account but it cannot be found. Check the CRM before trying again.")
    missing = _differences(account, fields)
    if missing:
        raise CRMError(f"Account {account['account_id']} exists but these fields differ: {', '.join(missing)}")
    return account
