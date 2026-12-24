from dataclasses import replace

import pytest

from bellhaven.match import Plan, Proposal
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
    store.sync(Plan([proposal()]))
    [row] = store.list()
    assert row.proposal == proposal() and row.status == "pending"


def test_second_sync_adds_nothing(store):
    assert store.sync(Plan([proposal()]))["new"] == 1
    assert store.sync(Plan([proposal()]))["new"] == 0
    assert len(store.list()) == 1


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_decided_items_are_not_proposed_again(store, decision):
    store.sync(Plan([proposal()]))
    store.finish(1, decision, actor="Sam")
    assert store.sync(Plan([proposal()]))["new"] == 0
    assert statuses(store) == [decision]
    assert store.list(status="pending") == []


def test_decisions_survive_a_restart(store, tmp_path):
    store.sync(Plan([proposal()]))
    store.finish(1, "rejected", "wrong building", actor="Sam")
    [row] = Store(tmp_path / "test.db").list()
    assert (row.status, row.result) == ("rejected", "wrong building")
    assert row.decided_at


def test_changed_facts_make_a_new_proposal(store):
    store.sync(Plan([proposal(name="New")]))
    store.finish(1, "rejected", actor="Sam")
    assert store.sync(Plan([proposal(name="Newer")]))["new"] == 1
    assert statuses(store) == ["rejected", "pending"]


def test_pending_items_that_no_longer_apply_are_superseded_and_can_return(store):
    store.sync(Plan([proposal()]))
    assert store.sync(Plan([]))["superseded"] == 1
    assert statuses(store) == ["superseded"]
    store.sync(Plan([proposal()]))
    assert statuses(store) == ["pending"]


def test_sync_refreshes_the_snapshot_of_a_waiting_item(store):
    store.sync(Plan([proposal()]))
    store.finish(1, "failed", "account changed", actor="Sam")
    store.sync(Plan([replace(proposal(), before={"account_id": "A1", "phone": "new"})]))
    [row] = store.list()
    assert row.status == "pending" and row.proposal.before["phone"] == "new"


def test_claim_works_once(store):
    store.sync(Plan([proposal()]))
    assert store.claim(1, "Sam") is True
    assert store.claim(1, "Sam") is False


def test_failed_items_can_be_claimed_again_but_decided_ones_cannot(store):
    store.sync(Plan([proposal()]))
    store.finish(1, "failed", actor="Sam")
    assert store.claim(1, "Sam") is True
    store.finish(1, "approved", actor="Sam")
    assert store.claim(1, "Sam") is False


def test_sync_leaves_an_item_being_applied_alone(store):
    store.sync(Plan([proposal()]))
    store.claim(1, "Sam")
    store.sync(Plan([]))
    assert statuses(store) == ["applying"]


def test_interrupted_items_become_retryable(store):
    store.sync(Plan([proposal()]))
    store.claim(1, "Sam")
    store.recover()
    [row] = store.list()
    # Partly saved, not failed: a failed item can be rejected, which would hide a change the CRM may already have.
    assert row.status == "partial" and "interrupted" in row.result.lower()


def test_reports_approved_items_the_crm_still_gets_wrong(store):
    store.sync(Plan([proposal()]))
    store.finish(1, "approved", actor="Sam")
    assert store.sync(Plan([proposal()]))["reappeared"] == 1
    assert store.get(1).drifted


def test_unknown_id_is_none(store):
    assert store.get(99) is None


def test_a_failure_message_survives_the_next_daily_run(store):
    store.sync(Plan([proposal()]))
    store.finish(1, "failed", "Check the CRM before trying again", actor="Sam")
    store.sync(Plan([proposal()]))
    [row] = store.list()
    assert (row.status, row.result) == ("pending", "Check the CRM before trying again")


def test_superseded_items_drop_their_old_error(store):
    store.sync(Plan([proposal()]))
    store.finish(1, "failed", "Could not reach the CRM", actor="Sam")
    store.sync(Plan([]))
    assert store.get(1).result == ""


def test_a_rejected_item_is_refreshed_so_undoing_it_is_never_stale(store):
    store.sync(Plan([proposal()]))
    store.finish(1, "rejected", actor="Sam")
    store.sync(Plan([replace(proposal(), before={"account_id": "A1", "phone": "new"})]))
    assert store.get(1).status == "rejected"
    store.reopen(1, "Sam")
    assert (store.get(1).status, store.get(1).proposal.before["phone"]) == ("pending", "new")


def test_a_decision_made_during_a_sync_is_not_overwritten(store, monkeypatch):
    """The sync holds the write lock from its first read, so the decision has to wait its turn."""
    import threading

    store.sync(Plan([proposal()]))
    connect, started = store._connect, []

    def slow_connect():
        db = connect()

        def decide_meanwhile(sql):
            if sql == "SELECT * FROM proposals" and not started:  # the sync's first read, inside its transaction
                started.append(threading.Thread(target=lambda: store.finish(1, "rejected", actor="Bo")))
                started[0].start()

        db.set_trace_callback(decide_meanwhile)
        return db

    monkeypatch.setattr(store, "_connect", slow_connect)
    store.sync(Plan([replace(proposal(), reason="reworded")]))
    started[0].join()
    assert store.get(1).status == "rejected"


def test_an_approval_made_after_the_crm_was_read_is_not_undone(store):
    from bellhaven.store import now

    store.sync(Plan([proposal()]))
    read_at = now()
    store.finish(1, "approved", actor="Sam")
    assert store.sync(Plan([proposal()]), read_at)["reappeared"] == 0
    assert not store.get(1).drifted
