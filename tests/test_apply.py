from collections import Counter
from dataclasses import replace

import pytest

from bellhaven.apply import NotAllowed, NotWaiting, approve, choose, reject
from bellhaven.match import Choice, Plan, build_plan
from bellhaven.run import run
from bellhaven.store import Store

BELLHAVEN = "0015QAPLGS3FVYEEEM"
IGNORED = {"updated_at", "parent_name"}


@pytest.fixture
def store(tmp_path, site, pages, crm):
    store = Store(tmp_path / "test.db")
    run(site(pages), crm, store)
    return store


@pytest.fixture
def item(store):
    """Find the queued proposal whose title mentions `text`."""
    return lambda text, kind=None: next(
        r for r in store.list() if text in r.proposal.title and kind in (None, r.proposal.kind)
    )


def changed_fields(before, after):
    return {k for k in before if before[k] != after[k]} - IGNORED


def test_update_sends_only_the_changed_fields(store, crm, item):
    row = item("Portsmouth")
    approve(store, crm, row.id, "Sam")
    note = "Corrected to match the Bellhaven website. Before: zip 45626."
    assert crm.writes == [("update", row.proposal.account_id, {"billing_zip": "45662", "note": note})]
    assert store.get(row.id).status == "approved"


def test_chow_create_changes_only_the_link_on_the_old_account(store, crm, item):
    row = item("Tiffin", "chow_create")
    old_id = row.proposal.account_id
    before = crm.get(old_id)
    approve(store, crm, row.id, "Sam")
    after = crm.get(old_id)
    assert changed_fields(before, after) == {"chow_current_account"}
    new = crm.get(after["chow_current_account"])
    assert (new["name"], new["parent_id"], new["status"]) == ("Bellhaven of Tiffin", BELLHAVEN, "Active")
    assert (new["lifetime_revenue"], new["outstanding_ar"]) == (0, 0)


def test_chow_retry_after_a_failure_does_not_create_twice(store, crm, item):
    row = item("Tiffin", "chow_create")
    crm.fail_next_update = True
    approve(store, crm, row.id, "Sam")
    assert store.get(row.id).status == "partial"
    approve(store, crm, row.id, "Sam")
    assert store.get(row.id).status == "approved"
    assert [w[0] for w in crm.writes] == ["create", "update"]


def test_rerun_between_failure_and_retry_still_does_not_create_twice(store, crm, item, site, pages):
    row = item("Tiffin", "chow_create")
    crm.fail_next_update = True
    approve(store, crm, row.id, "Sam")
    run(site(pages), crm, store)
    assert store.get(row.id).status == "partial", "still there to be finished, not replaced by another proposal"
    approve(store, crm, row.id, "Sam")
    tiffin = [a for a in crm.accounts() if a["billing_city"] == "Tiffin"]
    assert len(tiffin) == 2
    old = crm.get(row.proposal.account_id)
    assert old["chow_current_account"] and old["parent_id"] != BELLHAVEN and old["status"] == "Active"


def test_sandusky_changes_only_the_link(store, crm, item):
    row = item("Sandusky")
    before = crm.get(row.proposal.account_id)
    approve(store, crm, row.id, "Sam")
    assert changed_fields(before, crm.get(row.proposal.account_id)) == {"chow_current_account"}
    assert len(crm.writes) == 1


def test_refuses_when_the_account_changed_since_it_was_proposed(store, crm, item):
    row = item("Lima")
    crm.rows[row.proposal.account_id]["outstanding_ar"] = 900
    approve(store, crm, row.id, "Sam")
    after = store.get(row.id)
    assert crm.writes == [] and after.status == "failed"
    assert "outstanding_ar" in after.result and "run" in after.result.lower()


def test_never_reparents_an_account_the_sop_protects(store, crm, item):
    """Even a proposal that wrongly asks for it is refused."""
    tiffin = crm.get(item("Tiffin", "chow_create").proposal.account_id)
    bad = replace(item("Lima").proposal, account_id=tiffin["account_id"], before=tiffin)
    store.sync(Plan([bad]))
    [row] = store.list("pending")
    approve(store, crm, row.id, "Sam")
    assert crm.writes == [] and "SOP" in store.get(row.id).result


def test_refuses_to_create_when_someone_else_already_added_the_facility(store, crm, item):
    row = item("Batavia")
    crm.create({**row.proposal.create, "parent_id": "001YRHHXQ5HJ0TCL2U"})
    crm.writes.clear()
    approve(store, crm, row.id, "Sam")
    assert crm.writes == [] and store.get(row.id).status == "failed"


def test_refuses_to_point_at_an_account_that_is_itself_a_duplicate(store, crm, item):
    row = item("Shores of Erie", "duplicate")
    crm.rows[row.proposal.changes["duplicate_of_account"]]["duplicate_of_account"] = "SOMETHING"
    approve(store, crm, row.id, "Sam")
    assert crm.writes == [] and store.get(row.id).status == "failed"


def test_reports_a_change_the_crm_silently_ignored(store, crm, item):
    row = item("Portsmouth")
    crm.update = lambda account_id, fields: {}
    approve(store, crm, row.id, "Sam")
    after = store.get(row.id)
    assert after.status == "failed" and "billing_zip" in after.result


def test_a_change_already_in_the_crm_is_not_written_again(store, crm, item):
    row = item("Portsmouth")
    crm.rows[row.proposal.account_id]["billing_zip"] = "45662"
    approve(store, crm, row.id, "Sam")
    assert crm.writes == [] and store.get(row.id).status == "approved"


def test_double_approve_writes_once(store, crm, item):
    row = item("Portsmouth")
    approve(store, crm, row.id, "Sam")
    with pytest.raises(NotWaiting):
        approve(store, crm, row.id, "Sam")
    assert len(crm.writes) == 1


def test_reject_never_writes_and_cannot_be_approved_later(store, crm, item):
    row = item("Coldwater")
    reject(store, row.id, "Sam", "Still ours")
    assert (store.get(row.id).status, store.get(row.id).result) == ("rejected", "Still ours")
    with pytest.raises(NotWaiting):
        approve(store, crm, row.id, "Sam")
    assert crm.writes == []


def test_unexpected_crash_leaves_the_item_retryable(store, crm, item):
    row = item("Portsmouth")
    crm.get = lambda account_id: 1 / 0
    with pytest.raises(ZeroDivisionError):
        approve(store, crm, row.id, "Sam")
    assert store.get(row.id).status == "failed"


@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize(
    "kept", ["Kettering Nursing & Rehabilitation", "Kettering Senior Campus", "Kettering Care Centre"]
)
def test_full_cycle(store, crm, site, pages, locations, contacts, backwards, kept):
    """Whatever the order and whichever Kettering account is kept, the CRM ends up right."""
    before = {a["account_id"]: a for a in crm.accounts()}
    question = next(r for r in store.list() if r.proposal.kind == "question")
    keep = next(o["account_id"] for o in question.proposal.options if o["name"] == kept)
    choose(store, question.id, Choice(keep, [], "Sam", "Checked by phone"))
    run(site(pages), crm, store)
    waiting = store.list("pending")
    assert len(waiting) == 28, "25 others, and three that follow from the answer"
    blocked = 0
    for row in [*(waiting[::-1] if backwards else waiting), *waiting]:
        if store.get(row.id).status == "pending":
            try:
                approve(store, crm, row.id, "Sam")
            except NotAllowed:
                blocked += 1  # a Kettering copy, before the account to keep was corrected
    assert blocked == (2 if backwards else 0)
    assert Counter(r.status for r in store.list()) == {"approved": 28, "answered": 1}, [r.result for r in store.list()]
    assert len(crm.rows) == 127
    assert set(run(site(pages), crm, store).values()) == {0}
    # Even with no memory of past decisions, the corrected CRM needs nothing.
    plan = build_plan(locations, crm.accounts(), contacts)
    assert plan.proposals == [] and len(plan.clean) == 35
    for account in before.values():
        if account["lifetime_revenue"] > 0 and account["outstanding_ar"] > 0:
            assert changed_fields(account, crm.get(account["account_id"])) <= {"chow_current_account"}


def test_rejecting_everything_stays_rejected(store, crm, site, pages):
    for row in store.list():
        reject(store, row.id, "Sam", "Not now")
    assert run(site(pages), crm, store)["new"] == 0
    assert store.list("pending") == [] and crm.writes == []


def test_chow_retry_when_the_link_was_saved_but_the_reply_was_lost(store, crm, item):
    from bellhaven.crm import CRMError

    row, save = item("Tiffin", "chow_create"), crm.update

    def lost_reply(account_id, fields):
        save(account_id, fields)
        raise CRMError("Could not reach the CRM (ReadTimeout)")

    crm.update = lost_reply
    approve(store, crm, row.id, "Sam")
    crm.update = save
    approve(store, crm, row.id, "Sam")
    assert store.get(row.id).status == "approved"
    assert [w[0] for w in crm.writes] == ["create", "update"]


def test_facility_bought_back_gets_a_new_account_not_the_replaced_one(store, crm, item):
    row = item("Tiffin", "chow_create")
    old_id = row.proposal.account_id
    first_time = crm.create({**row.proposal.create, "chow_current_account": old_id})["account_id"]
    approve(store, crm, row.id, "Sam")
    assert store.get(row.id).status == "approved"
    assert crm.get(old_id)["chow_current_account"] != first_time


@pytest.mark.parametrize("fields", [{"chow_current_account": "OTHER"}, {"status": "Inactive"}])
def test_refuses_to_point_at_an_account_that_is_no_longer_current(store, crm, item, fields):
    row = item("Shores of Erie", "duplicate")
    crm.rows[row.proposal.changes["duplicate_of_account"]].update(fields)
    approve(store, crm, row.id, "Sam")
    assert crm.writes == [] and store.get(row.id).status == "failed"
