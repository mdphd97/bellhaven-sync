"""What an independent review found in the final revision. Each one failed before it was fixed."""

import pytest
from builders import (
    OTHER,
    RIVAL,
    US,
    World,
    account,
    agree,
    contact,
    location,
    matching,
)

from bellhaven.apply import approve, choose, reject
from bellhaven.crm import CRMError, Unconfirmed
from bellhaven.match import Choice
from bellhaven.report import summarize
from bellhaven.verify import WRONG, check

PHONE = "(330) 555-0101"
OAK = location("Oak House", "1 Oak St", phone=PHONE)


def marsh(account_id, owner=RIVAL, **more):
    return account(account_id, more.pop("name", f"Marsh {account_id}"), owner, "8 Marsh St", zip="44009", **more)


@pytest.fixture
def world(tmp_path):
    def make(*accounts, people=()):
        made = World(tmp_path, [OAK], accounts, people)
        made.run()
        return made

    return make


@pytest.fixture
def left(world):
    """A protected account that dropped off the website, and other owners' accounts at its address."""

    def make(*successors, people=(), **old):
        fields = {"name": "Marsh House", "revenue": 500, "ar": 50, **old}
        return world(matching(OAK, "K1"), marsh("OLD", US, **fields), *successors, people=people)

    return make


def verify(world):
    return check(world.store.latest().site, world.crm.accounts(), world.crm.contacts(), world.store)


def add(world, record, owner="Rival Homes"):
    world.crm.rows[record["account_id"]] = {**record, "parent_name": f"{owner} (Parent Account)"}


def lose_reply(crm, method):
    save = getattr(crm, method)

    def once(*args):
        setattr(crm, method, save)
        save(*args)
        raise Unconfirmed("Could not reach the CRM (ReadTimeout).")

    setattr(crm, method, once)


# Half-saved items stay in view


def test_a_retry_while_the_crm_is_down_stays_half_saved(left):
    w = left(marsh("S1"))
    row = w.one("chow_link")
    lose_reply(w.crm, "update")
    agree(w.store, w.crm, row.id)
    read = w.crm.get
    w.crm.get = lambda account_id: (_ for _ in ()).throw(CRMError("CRM refused GET: 503"))
    approve(w.store, w.crm, row.id, "Sam")
    w.crm.get = read
    assert w.store.get(row.id).status == "partial"
    w.run()
    assert w.store.get(row.id).status == "partial" and verify(w).exit_code() == WRONG
    approve(w.store, w.crm, row.id, "Sam")
    assert w.store.get(row.id).status == "approved"


@pytest.mark.parametrize(
    "edit,status", [({"phone": "(740) 555-0000"}, "approved"), ({"name": "Something Else"}, "failed")]
)
def test_a_new_account_that_was_edited_before_the_retry_is_never_created_twice(world, edit, status):
    w = world(matching(OAK, "OLD", RIVAL, revenue=500, ar=50))
    row = w.one("chow_create")
    lose_reply(w.crm, "create")
    agree(w.store, w.crm, row.id)
    new = next(i for i in w.crm.rows if i.startswith("NEW"))
    w.crm.rows[new].update(edit)
    approve(w.store, w.crm, row.id, "Sam")
    after = w.store.get(row.id)
    assert after.status == status and new in after.result
    if status == "failed":  # too different to recognise, so the next comparison proposes the link to it
        w.run()
        link = w.one("chow_link").proposal
        assert (link.account_id, link.changes["chow_current_account"]) == ("OLD", new)
    assert [x[0] for x in w.crm.writes].count("create") == 1


@pytest.mark.parametrize("street", ["1 Oak Street", "1 OAK ST."])
def test_a_respelled_address_does_not_stop_the_recovery(world, street):
    w = world(matching(OAK, "OLD", RIVAL, revenue=500, ar=50))
    row = w.one("chow_create")
    lose_reply(w.crm, "update")
    agree(w.store, w.crm, row.id)
    w.crm.rows[w.store.get(row.id).created_id]["billing_street"] = street
    approve(w.store, w.crm, row.id, "Sam")
    assert w.store.get(row.id).status == "approved"


def test_a_target_that_became_another_kind_of_facility_is_not_a_success(left):
    w = left(marsh("S1"))
    row = w.one("chow_link")
    lose_reply(w.crm, "update")
    agree(w.store, w.crm, row.id)
    w.crm.rows["S1"]["care_type"] = "Memory Care"
    approve(w.store, w.crm, row.id, "Sam")
    assert w.store.get(row.id).status == "partial" and "care_type" in w.store.get(row.id).result


# Candidates that turn up later


def test_a_successor_that_appears_after_none_of_these_is_offered(left):
    w = left(marsh("S1"), marsh("S2", OTHER))
    choose(w.store, w.one("question").id, Choice("", [], "Sam", "Neither has a licence"))
    w.run()
    assert w.one("question").proposal.options == []
    add(w, marsh("S3", OTHER))
    w.run()
    assert w.one("chow_link").proposal.changes == {"chow_current_account": "S3"}


def test_a_second_candidate_cancels_an_earlier_choice(left):
    w = left(marsh("S1"), marsh("S2", OTHER))
    choose(w.store, w.one("question").id, Choice("S1", [], "Sam", "It has the licence"))
    w.run()
    assert w.one("chow_link")
    add(w, marsh("S3", OTHER))
    w.run()
    row = w.one("question")
    assert {o["account_id"] for o in row.proposal.options} == {"S1", "S2", "S3"} and "S3" in row.proposal.reason


@pytest.mark.parametrize("change", ["new", "changed"])
def test_approving_a_link_looks_for_other_candidates_again(left, change):
    w = left(marsh("S1"), marsh("S2", OTHER))
    choose(w.store, w.one("question").id, Choice("S1", [], "Sam", "It has the licence"))
    w.run()
    row = w.one("chow_link")
    if change == "new":
        add(w, marsh("S3", OTHER))
    else:
        w.crm.rows["S2"]["name"] = "Marsh House"
    agree(w.store, w.crm, row.id)
    assert w.store.get(row.id).status == "failed" and w.crm.writes == []


@pytest.mark.parametrize("theirs,ours,title,level", [
    ("Bo Diaz", "Cy Dunn", "Administrator", "medium"),
    ("Bo Diaz", "Bo Diaz", "Regional Nurse", "high"),
    ("Bo Diaz", "Bo Diaz", "Administrator", "high"),
])  # fmt: skip
def test_two_accounts_are_compared_by_their_administrators(left, theirs, ours, title, level):
    people = [contact("C1", "S1", theirs, title), contact("C2", "OLD", ours, title)]
    w = left(marsh("S1", name="Marsh House", phone=PHONE), people=people, phone=PHONE)
    p = w.one("chow_link").proposal
    assert p.confidence == level and ("administrator agree" in p.basis) == (title == "Administrator" and theirs == ours)


@pytest.mark.parametrize("ar", [50, None])
def test_a_protected_account_already_marked_for_review_is_still_investigated(left, ar):
    w = left(status="Needs Review", ar=ar)
    assert w.one("question").proposal.account_id == "OLD"
    assert [f.kind for f in verify(w).of("waiting")] == ["unlisted"]


# What a decision explains, and what is counted


def test_settling_a_move_does_not_accept_a_wrong_status(world):
    w = world(matching(OAK, "K1", revenue=500, ar=50))
    w.crm.rows["K1"].update(parent_id=RIVAL, status="Inactive")
    w.run()
    row = next(r for r in w.rows("pending") if r.proposal.place["key"].startswith("owner|"))
    reject(w.store, row.id, "Sam", "Billing agreed to the move")
    states = {(f.kind, f.field): f.state for f in verify(w).findings}
    assert states[("sop", "parent_id")] == "accepted" and "accepted" not in {
        state for (kind, _), state in states.items() if kind != "sop"
    }


def test_moving_away_and_back_is_two_changes_of_owner(world):
    w = world(matching(OAK, "A1", RIVAL, ar=100))
    row = w.one("update")
    agree(w.store, w.crm, row.id)
    w.run()
    w.crm.rows["A1"].update(parent_id=RIVAL, outstanding_ar=300)
    w.run()
    w.store.reopen(row.id, "Sam")
    w.run()
    agree(w.store, w.crm, row.id)
    w.run()
    s = summarize(w.store, 36)
    assert [d.unpaid for d in s.transitions] == [100, 300] and str(s.unpaid_at_transition) == "$400"


def test_leaving_an_owner_as_it_is_does_not_settle_it(world):
    w = world(matching(OAK, "A1", RIVAL, ar=50))
    reject(w.store, w.one("update").id, "Sam", "Not sold")
    w.run()
    s = summarize(w.store, 36)
    assert s.unowned == ["Oak House"] and str(s.unpaid_in_review) == "$50"


def test_two_accounts_of_ours_are_no_question_of_ownership(world):
    w = world(matching(OAK, "A1", phone="", name="Oak A", ar=400), matching(OAK, "A2", phone="", name="Oak B", ar=500))
    assert w.one("question")
    s = summarize(w.store, 36)
    assert s.unowned == [] and str(s.unpaid_in_review) == "$0" and str(s.unpaid) == "$900"


def test_repairing_a_removed_link_is_not_a_second_change_of_owner(world):
    w = world(matching(OAK, "OLD", RIVAL, revenue=500, ar=50))
    agree(w.store, w.crm, w.one("chow_create").id)
    w.run()
    w.crm.rows["OLD"]["chow_current_account"] = ""
    w.run()
    agree(w.store, w.crm, w.one("chow_link").id)
    w.run()
    s = summarize(w.store, 36)
    assert s.decided["approved"] == 2 and len(s.transitions) == 1 and str(s.unpaid_at_transition) == "$50"


@pytest.mark.parametrize("ar,shown", [(50, "$50"), (0, "$0")])
def test_ruling_out_one_owner_does_not_say_who_runs_it(left, ar, shown):
    w = left(marsh("S1"), ar=ar)
    row = next(r for r in w.rows("pending") if r.proposal.account_id == "OLD")
    reject(w.store, row.id, "Sam", "Rival does not run it")
    w.run()
    assert str(summarize(w.store, 36).unpaid_in_review) == shown


@pytest.mark.parametrize("edit", [{"phone": "(740) 555-0000"}, {"care_type": ""}])
def test_an_edit_to_a_new_account_does_not_keep_it_half_saved(world, edit):
    w = world()
    row, read, create = w.one("create"), w.crm.get, w.crm.create

    def created_then_down(fields):
        reply = create(fields)
        w.crm.get = lambda account_id: (_ for _ in ()).throw(CRMError("CRM refused GET: 503"))
        return reply

    w.crm.create = created_then_down
    approve(w.store, w.crm, row.id, "Sam")
    w.crm.get = read
    assert w.store.get(row.id).status == "partial"
    w.crm.rows[w.store.get(row.id).created_id].update(edit)
    approve(w.store, w.crm, row.id, "Sam")
    assert w.store.get(row.id).status == "approved" and len(w.crm.writes) == 1
