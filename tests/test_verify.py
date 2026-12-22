import pytest

from bellhaven.apply import approve, reject
from bellhaven.match import build_proposals
from bellhaven.run import run
from bellhaven.store import Store
from bellhaven.verify import check, report

HARBORVIEW_ERIE = "Harborview Shores of Erie"


@pytest.fixture
def store(tmp_path, site, pages, crm):
    store = Store(tmp_path / "test.db")
    run(site(pages), crm, store)
    return store


@pytest.fixture
def finished(store, crm):
    """Everything approved."""
    for row in store.list("pending"):
        approve(store, crm, row.id, "Sam")
    return store


@pytest.fixture
def named(crm):
    return lambda name: next(a for a in crm.rows.values() if a["name"] == name)


def test_everything_approved_passes(finished, crm, locations):
    assert check(locations, crm.accounts(), finished) == ([], [], [])


def test_undecided_items_are_waiting_and_not_problems(store, crm, locations):
    problems, waiting, rejected = check(locations, crm.accounts(), store)
    assert (problems, len(waiting), rejected) == ([], 28, [])


def test_what_was_never_proposed_is_a_problem(tmp_path, crm, locations):
    problems, _, _ = check(locations, crm.accounts(), Store(tmp_path / "empty.db"))
    for expected in (
        "Bellhaven of Portsmouth: zip is 45626, the website says 45662",
        "Amberly Manor: no account in use",
        "Bellhaven of Coldwater: active under Bellhaven but not on the website",
    ):
        assert any(expected in p for p in problems), expected
    assert any("Kettering: 3 accounts in use" in p for p in problems)


def test_a_rejected_item_is_reported_as_a_choice(store, crm, locations):
    for row in store.list("pending"):
        if "Portsmouth" in row.proposal.title:
            reject(store, row.id, "Sam")
        else:
            approve(store, crm, row.id, "Sam")
    problems, waiting, rejected = check(locations, crm.accounts(), store)
    assert (problems, waiting) == ([], []) and len(rejected) == 1 and "Portsmouth" in rejected[0]


@pytest.mark.parametrize("name,change,expected", [
    ("Bellhaven of Portsmouth", {"billing_zip": "45626"}, "zip is 45626"),
    ("Bellhaven of Saline", {"status": "Inactive"}, "status is Inactive"),
    ("Bellhaven of Saline", {"name": "Old Name"}, "name is Old Name"),
    ("Bellhaven of Saline", {"parent_id": ""}, "parent is not Bellhaven"),
    ("Bellhaven of Saline", {"billing_street": "PO Box 1", "phone": ""}, "no account in use"),
    (HARBORVIEW_ERIE, {"duplicate_of_account": ""}, "duplicate_of_account"),
    (HARBORVIEW_ERIE, {"duplicate_of_account": "GONE"}, "points to GONE, which is not in use"),
    (HARBORVIEW_ERIE, {"status": "Active"}, "marked as a duplicate but still Active"),
])
def test_damage_after_approval_is_a_problem(finished, crm, locations, named, name, change, expected):
    named(name).update(change)
    problems, _, _ = check(locations, crm.accounts(), finished)
    assert any(expected in p for p in problems), problems


@pytest.mark.parametrize("field,value", [("name", "Changed"), ("status", "Inactive"), ("note", "Changed")])
def test_an_account_the_sop_protects_must_be_exactly_as_it_was(finished, crm, locations, field, value):
    old = next(r.proposal.account_id for r in finished.list() if r.proposal.kind == "chow_create")
    crm.rows[old][field] = value
    problems, _, _ = check(locations, crm.accounts(), finished)
    assert any(old in p and field in p for p in problems), problems


def test_moving_an_account_the_sop_protects_is_a_problem(finished, crm, locations):
    old = next(r.proposal for r in finished.list() if r.proposal.kind == "chow_create")
    crm.rows[old.account_id]["parent_id"] = old.create["parent_id"]
    problems, _, _ = check(locations, crm.accounts(), finished)
    assert any("Billing SOP" in p and old.account_id in p for p in problems), problems


def test_payments_on_a_protected_account_are_not_a_problem(finished, crm, locations):
    old = next(r.proposal.account_id for r in finished.list() if r.proposal.kind == "chow_create")
    crm.rows[old]["outstanding_ar"] = 0
    assert check(locations, crm.accounts(), finished)[0] == []


def test_a_po_box_is_not_a_problem(finished, crm, locations, named):
    assert named("Bellhaven of Ashtabula")["billing_street"].startswith("PO Box")
    assert check(locations, crm.accounts(), finished)[0] == []


def test_the_newest_decision_on_an_account_counts(finished, crm, locations, named):
    """Reactivated on one day, then flagged for review once the website dropped it."""
    named("Bellhaven of Saline")["status"] = "Inactive"
    still_listed = [loc for loc in locations if loc.city != "Saline"]
    for listed in (locations, still_listed):
        finished.sync(build_proposals(listed, crm.accounts(), crm.contacts())[0])
        [row] = finished.list("pending")
        approve(finished, crm, row.id, "Sam")
    assert named("Bellhaven of Saline")["status"] == "Needs Review"
    assert check(still_listed, crm.accounts(), finished) == ([], [], [])


@pytest.mark.parametrize("result,code,text", [
    (([], [], []), 0, "Problems: 0"),
    ((["x is wrong"], [], []), 1, "x is wrong"),
    (([], ["Move y"], []), 1, "Move y"),
    (([], [], ["Rename z"]), 0, "Rename z"),
])
def test_only_a_finished_and_correct_crm_passes(capsys, result, code, text):
    assert report(*result) == code
    assert text in capsys.readouterr().out


def test_renaming_the_old_owner_is_not_a_problem(finished, crm, locations):
    old = next(r.proposal.account_id for r in finished.list() if r.proposal.kind == "chow_create")
    crm.rows[old]["parent_name"] = "New Company Name (Parent Account)"
    assert check(locations, crm.accounts(), finished)[0] == []
