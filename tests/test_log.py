import sqlite3

import pytest

from bellhaven.apply import approve, reject
from bellhaven.run import run
from bellhaven.scrape import ScrapeError
from bellhaven.store import Store


@pytest.fixture
def store(tmp_path, site, pages, crm):
    store = Store(tmp_path / "test.db")
    run(site(pages), crm, store)
    return store


@pytest.fixture
def item(store):
    return lambda text: next(r for r in store.list() if text in r.proposal.title)


def test_approval_records_who_what_and_when(store, crm, item):
    row = item("Portsmouth")
    approve(store, crm, row.id, "Ana Ruiz")
    entry = store.log()[0]
    assert (entry.action, entry.actor) == ("approved", "Ana Ruiz")
    assert entry.at and entry.account_id == row.proposal.account_id
    assert entry.proposal.before["billing_zip"] == "45626" and entry.proposal.changes["billing_zip"] == "45662"


def test_rejection_records_the_reason(store, item):
    reject(store, item("Coldwater").id, "Ana Ruiz", "Still ours")
    entry = store.log()[0]
    assert (entry.action, entry.actor, entry.detail) == ("rejected", "Ana Ruiz", "Still ours")


def test_a_failure_followed_by_success_keeps_both_entries(store, crm, item):
    row = item("Portsmouth")
    crm.fail_next_update = True
    approve(store, crm, row.id, "Ana")
    approve(store, crm, row.id, "Ben")
    assert [(e.action, e.actor) for e in store.log()[:2]] == [("approved", "Ben"), ("partial", "Ana")]


def test_new_account_entries_point_at_the_new_account(store, crm, item):
    approve(store, crm, item("Batavia").id, "Ana")
    created = next(a for a in crm.accounts() if a["billing_city"] == "Batavia")
    assert store.log()[0].account_id == created["account_id"]
    tiffin = item("Tiffin")
    approve(store, crm, tiffin.id, "Ana")
    entry = store.log()[0]
    assert entry.account_id == crm.get(tiffin.proposal.account_id)["chow_current_account"]
    assert entry.proposal.account_id == tiffin.proposal.account_id


def test_daily_runs_are_logged_with_what_they_found(store):
    [entry] = store.log()
    assert (entry.action, entry.actor) == ("run", "Daily run")
    assert "26 new" in entry.detail and entry.proposal is None


def test_failed_runs_are_logged(store, site, pages, crm):
    del pages["/communities"]
    with pytest.raises(ScrapeError):
        run(site(pages), crm, store)
    assert store.log()[0].action == "run_failed" and "/communities" in store.log()[0].detail


def test_undoing_a_rejection_is_logged_and_makes_it_waiting_again(store, crm, item):
    row = item("Coldwater")
    reject(store, row.id, "Ana", "Oops")
    assert store.reopen(row.id, "Ben") is True
    assert (store.get(row.id).status, store.get(row.id).result) == ("pending", "")
    assert [(e.action, e.actor) for e in store.log()[:2]] == [("reopened", "Ben"), ("rejected", "Ana")]
    approve(store, crm, row.id, "Ben")
    assert store.get(row.id).status == "approved"


def test_an_approval_that_is_still_in_place_cannot_be_undone(store, crm, item):
    row = item("Portsmouth")
    assert store.reopen(row.id, "Ana") is False
    approve(store, crm, row.id, "Ana")
    assert store.reopen(row.id, "Ana") is False
    assert store.get(row.id).status == "approved"


def test_an_undone_rejection_survives_the_next_daily_run(store, site, pages, crm, item):
    row = item("Coldwater")
    reject(store, row.id, "Ana", "Still ours")
    store.reopen(row.id, "Ana")
    run(site(pages), crm, store)
    assert store.get(row.id).status == "pending"


@pytest.mark.parametrize("statement", ["UPDATE log SET actor = 'x'", "DELETE FROM log"])
def test_entries_cannot_be_edited_or_deleted(store, statement):
    db = sqlite3.connect(store.path)
    with pytest.raises(sqlite3.DatabaseError, match="only be added to"):
        db.execute(statement)
    db.close()


def test_log_keeps_what_was_decided_even_if_the_proposal_is_refreshed_later(store, crm, item, site, pages):
    row = item("Portsmouth")
    crm.fail_next_update = True
    approve(store, crm, row.id, "Ana")
    crm.rows[row.proposal.account_id]["phone"] = "changed"
    run(site(pages), crm, store)
    unsure = next(e for e in store.log() if e.action == "partial")
    assert unsure.proposal.before["phone"] == row.proposal.before["phone"]


def test_facilities_that_need_nothing_are_remembered(store):
    clean = store.latest().plan["clean"]
    names = [c["name"] for c in clean]
    assert len(names) == 17 and "Bellhaven Terrace of Akron" in names
    akron = next(c for c in clean if "Akron" in c["name"])
    assert (akron["street"], akron["zip"], akron["parent"]) == ("55 Ridgewood Ave", "44313", "Bellhaven Senior Living")


def test_opens_a_database_made_before_the_log_existed(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE proposals (id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, status TEXT NOT NULL,"
        " payload TEXT NOT NULL, result TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, decided_at TEXT NOT NULL DEFAULT '')"
    )
    db.commit()
    db.close()
    assert Store(path).log() == []


def test_a_crash_while_saving_still_names_who_approved(store, item):
    row = item("Portsmouth")
    store.claim(row.id, "Ana Ruiz")
    Store(store.path).recover()
    entry = store.log()[0]
    assert (entry.action, entry.actor) == ("partial", "Ana Ruiz")
    assert "may already have" in entry.detail
    assert store.get(row.id).status == "partial"


def test_a_half_finished_change_of_ownership_names_the_new_account(store, crm, item):
    row = item("Tiffin")
    crm.fail_next_update = True
    approve(store, crm, row.id, "Ana")
    created = next(a for a in crm.accounts() if a["account_id"].startswith("NEW"))
    entry = store.log()[0]
    assert entry.action == "partial" and entry.account_id == created["account_id"]
    assert f"Created {created['account_id']}" in entry.detail and "not linked" in entry.detail


def test_a_save_that_cannot_be_confirmed_says_so(store, crm, item):
    from bellhaven.crm import CRMError

    row, get, reads = item("Portsmouth"), crm.get, []

    def flaky(account_id):
        reads.append(account_id)
        if len(reads) == 3:  # after the check before writing, and the fake CRM's own read
            raise CRMError("Could not reach the CRM (ReadTimeout)")
        return get(account_id)

    crm.get = flaky
    approve(store, crm, row.id, "Ana")
    assert "could not be confirmed" in store.log()[0].detail


def test_unexpected_run_errors_are_logged(store, site, pages, crm):
    crm.accounts = lambda: 1 / 0
    with pytest.raises(ZeroDivisionError):
        run(site(pages), crm, store)
    assert store.log()[0].action == "run_failed"


def test_upgrades_a_database_with_waiting_items(tmp_path, store):
    """The table as it was before names and versions existed."""
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE proposals (id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, status TEXT NOT NULL,"
        " payload TEXT NOT NULL, result TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, decided_at TEXT NOT NULL DEFAULT '')"
    )
    source = sqlite3.connect(store.path)
    for r in source.execute("SELECT id, fingerprint, status, payload, result, created_at, decided_at FROM proposals"):
        db.execute("INSERT INTO proposals VALUES (?, ?, ?, ?, ?, ?, ?)", r)
    db.commit()
    db.close()
    source.close()
    old = Store(path)
    Store(path)
    assert len(old.list("pending")) == 26 and old.claim(1, "Ana") is True
