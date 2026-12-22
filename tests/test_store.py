from dataclasses import replace

import pytest

from bellhaven.match import Proposal
from bellhaven.store import Store


def proposal(account_id="A1", **changes):
    return Proposal(
        kind="update", title="t", reason="r", evidence=[{"field": "Name"}], account_id=account_id,
        changes=changes or {"name": "New"}, before={"account_id": account_id},
    )  # fmt: skip


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.db")


def statuses(store):
    return [row.status for row in store.list()]


def test_proposal_survives_the_round_trip(store):
    store.sync([proposal()])
    [row] = store.list()
    assert row.proposal == proposal() and row.status == "pending"


def test_second_sync_adds_nothing(store):
    assert store.sync([proposal()])["new"] == 1
    assert store.sync([proposal()])["new"] == 0
    assert len(store.list()) == 1


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_decided_items_are_not_proposed_again(store, decision):
    store.sync([proposal()])
    store.finish(1, decision, actor="Sam")
    assert store.sync([proposal()])["new"] == 0
    assert statuses(store) == [decision]
    assert store.list(status="pending") == []


def test_decisions_survive_a_restart(store, tmp_path):
    store.sync([proposal()])
    store.finish(1, "rejected", "wrong building", actor="Sam")
    [row] = Store(tmp_path / "test.db").list()
    assert (row.status, row.result) == ("rejected", "wrong building")
    assert row.decided_at


def test_changed_facts_make_a_new_proposal(store):
    store.sync([proposal(name="New")])
    store.finish(1, "rejected", actor="Sam")
    assert store.sync([proposal(name="Newer")])["new"] == 1
    assert statuses(store) == ["rejected", "pending"]


def test_pending_items_that_no_longer_apply_are_superseded_and_can_return(store):
    store.sync([proposal()])
    assert store.sync([])["superseded"] == 1
    assert statuses(store) == ["superseded"]
    store.sync([proposal()])
    assert statuses(store) == ["pending"]


def test_sync_refreshes_the_snapshot_of_a_waiting_item(store):
    store.sync([proposal()])
    store.finish(1, "failed", "account changed", actor="Sam")
    store.sync([replace(proposal(), before={"account_id": "A1", "phone": "new"})])
    [row] = store.list()
    assert row.status == "pending" and row.proposal.before["phone"] == "new"


def test_claim_works_once(store):
    store.sync([proposal()])
    assert store.claim(1) is True
    assert store.claim(1) is False


def test_failed_items_can_be_claimed_again_but_decided_ones_cannot(store):
    store.sync([proposal()])
    store.finish(1, "failed", actor="Sam")
    assert store.claim(1) is True
    store.finish(1, "approved", actor="Sam")
    assert store.claim(1) is False


def test_sync_leaves_an_item_being_applied_alone(store):
    store.sync([proposal()])
    store.claim(1)
    store.sync([])
    assert statuses(store) == ["applying"]


def test_interrupted_items_become_retryable(store):
    store.sync([proposal()])
    store.claim(1)
    store.recover()
    [row] = store.list()
    assert row.status == "failed" and "interrupted" in row.result.lower()


def test_reports_approved_items_the_crm_still_gets_wrong(store):
    store.sync([proposal()])
    store.finish(1, "approved", actor="Sam")
    assert store.sync([proposal()])["reappeared"] == 1


def test_unknown_id_is_none(store):
    assert store.get(99) is None


def test_a_failure_message_survives_the_next_daily_run(store):
    store.sync([proposal()])
    store.finish(1, "failed", "Check the CRM before trying again", actor="Sam")
    store.sync([proposal()])
    [row] = store.list()
    assert (row.status, row.result) == ("pending", "Check the CRM before trying again")


def test_superseded_items_drop_their_old_error(store):
    store.sync([proposal()])
    store.finish(1, "failed", "Could not reach the CRM", actor="Sam")
    store.sync([])
    assert store.get(1).result == ""
