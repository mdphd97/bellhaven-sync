"""Ways the rewritten rules could still go wrong, found by an independent review. Each one failed before it was fixed."""

import pytest
from builders import OTHER, RIVAL, US, World, account, agree, location, matching

from bellhaven.apply import choose, defer, reject
from bellhaven.match import Choice
from bellhaven.verify import OK, WRONG, check

OAK = location("Oak House", "1 Oak St", phone="(330) 555-0101")


@pytest.fixture
def world(tmp_path):
    def make(*accounts, locations=(OAK,)):
        made = World(tmp_path, locations, accounts)
        made.run()
        return made

    return make


def verify(world):
    return check(world.store.latest().site, world.crm.accounts(), world.crm.contacts(), world.store)


def answer(world, account_id, *separate):
    choose(world.store, world.one("question").id, Choice(account_id, list(separate), "Sam", "Looked it up"))
    world.run()


def yes(world, row):
    agree(world.store, world.crm, row.id)
    return world.store.get(row.id)


def creates(world):
    return [w for w in world.crm.writes if w[0] == "create"]


# "None of these" is about the accounts that were shown, and nothing else


def test_none_of_these_does_not_hide_the_account_it_leads_to(world):
    w = world(account("Z1", "Something Else", RIVAL, "1 Oak Street", care="Skilled Nursing"))
    answer(w, "")
    created = yes(w, w.one("create"))
    w.run()
    assert not w.store.get(created.id).drifted and not w.store.reopen(created.id, "Sam")
    assert w.open() == set() and len(creates(w)) == 1
    assert verify(w).exit_code(strict=True) == OK, "the other account was declared a separate facility"


def test_none_of_these_still_notices_an_account_added_by_hand(world):
    w = world(account("Z1", "Something Else", RIVAL, "1 Oak Street", care="Skilled Nursing"))
    answer(w, "")
    pending = w.one("create")
    w.crm.rows["HAND"] = {**matching(OAK, "HAND"), "parent_name": "x"}
    w.run()
    assert w.store.get(pending.id).status == "superseded" and w.open() == set()


def test_two_new_accounts_in_one_building_stay_with_their_own_community(world):
    first, second = location("Twin North", "8 Twin Rd"), location("Twin South", "8 Twin Rd")
    w = world(account("T1", "Clinic", RIVAL, "8 Twin Rd", care="Skilled Nursing"), locations=(first, second))
    for row in w.rows("pending"):
        choose(w.store, row.id, Choice("", [], "Sam", "The clinic is not ours"))
    w.run()
    for row in w.rows("pending"):
        yes(w, row)
        w.run()
    assert len(creates(w)) == 2 and w.open() == set()
    assert verify(w).exit_code(strict=True) == OK


# Just before saving, every account that could be this facility is looked at again


@pytest.mark.parametrize("phone,status", [("", "failed"), (OAK.phone, "approved")])
def test_a_known_account_that_became_this_facility_stops_a_creation(world, phone, status):
    w = world(account("Z1", "Unrelated", RIVAL, "99 Other Rd"))
    w.crm.rows["Z1"].update(billing_street="1 Oak St", name="Oak House", parent_id=US, phone=phone)
    row = yes(w, w.one("create"))
    assert row.status == status and "Z1" in row.result and creates(w) == []


def test_a_neighbor_that_became_this_facility_stops_a_new_owner_account(world):
    w = world(matching(OAK, "E1", RIVAL, revenue=900, ar=90), account("Z2", "Shop", OTHER, "1 Oak St", care=""))
    answer(w, "E1", "Z2")
    w.crm.rows["Z2"].update(parent_id=US, name="Oak House")
    assert yes(w, w.one("chow_create")).status == "failed" and creates(w) == []


def test_an_account_added_since_stops_a_move(world):
    w = world(matching(OAK, "E1", RIVAL))
    w.crm.rows["N1"] = {**matching(OAK, "N1"), "parent_name": "x"}
    row = yes(w, w.one("update"))
    assert row.status == "failed" and "N1" in row.result and w.crm.writes == []


def test_a_kept_account_that_turns_out_to_be_protected_is_linked_and_not_replaced(world):
    """Its amounts were unreadable when it was chosen, and Bellhaven already had an account there."""
    w = world(
        account("K1", "Oak One", RIVAL, "1 Oak St", revenue=None, ar=5, phone=OAK.phone),
        account("K2", "Oak Two", US, "1 Oak St", care=""),
    )
    answer(w, "K1")
    w.crm.rows["K1"]["lifetime_revenue"] = 500
    w.run()
    assert w.open() == {("chow_link", "K1"), ("update", "K2")}


def test_the_last_check_before_creating_is_for_an_account_we_already_have(world):
    """Even if a proposal wrongly asks for it."""
    from dataclasses import replace

    from bellhaven.match import Plan

    w = world(matching(OAK, "E1", RIVAL, revenue=900, ar=90))
    w.crm.rows["N1"] = {**matching(OAK, "N1"), "parent_name": "x"}
    wrong = w.one("chow_create").proposal
    w.store.sync(Plan([replace(wrong, around={"N1": {}})]))
    row = yes(w, w.one("chow_create"))
    assert row.status == "failed" and "already has" in row.result and creates(w) == []


# An answer lasts as long as the facts it was based on


def two_alike(world):
    fields = {"street": "1 Oak St", "phone": "(740) 555-0100"}
    return world(account("B1", "Oak One", US, **fields), account("B2", "Oak Two", US, **fields))


def test_an_answer_is_asked_again_when_the_facts_turn_against_it(world):
    w = two_alike(world)
    answer(w, "B1")
    assert w.open() == {("update", "B1"), ("duplicate", "B2")}
    w.crm.rows["B2"].update(name="Oak House", phone=OAK.phone, lifetime_revenue=5000)
    w.run()
    assert w.open() == {("question", "Oak House")}
    reason = w.one("question").proposal.reason
    assert "Looked it up" in reason and "changed" in reason


def test_an_answer_survives_what_it_led_to(world):
    w = two_alike(world)
    answer(w, "B1")
    yes(w, w.one("update"))
    w.run()
    assert w.open() == {("duplicate", "B2")}
    yes(w, w.one("duplicate"))
    w.crm.people.append(
        {"contact_id": "P", "account_id": "B1", "name": "New Person", "title": "Nurse", "is_active": True}
    )
    w.run()
    assert w.open() == set() and verify(w).exit_code(strict=True) == OK


# Things that stayed wrong for ever


def test_a_move_after_the_bill_was_paid_is_allowed_by_the_sop(world):
    w = world(matching(OAK, "E1", RIVAL, revenue=900, ar=90))
    w.crm.rows["E1"]["outstanding_ar"] = 0
    w.run()
    yes(w, w.one("update"))
    w.run()
    assert verify(w).exit_code(strict=True) == OK


@pytest.mark.parametrize("by_hand", [True, False])
def test_a_protected_move_is_still_caught(world, by_hand):
    w = world(matching(OAK, "E1", RIVAL, revenue=900, ar=90))
    w.crm.rows["E1"].update(parent_id=US)
    if not by_hand:
        w.run()
    assert any(f.kind == "sop" and f.state != "accepted" for f in verify(w).findings)


def test_a_change_that_is_needed_again_is_proposed_again(world):
    ash = location("Ash House", "5 Ash St", zip="44005")
    rest = [location(f"Home {i}", f"{i} Long Rd", zip=f"45{i:03}") for i in range(12)]
    w = world(matching(ash, "A5"), *(matching(loc, f"H{i}") for i, loc in enumerate(rest)), locations=rest)
    for listed, kind in [(rest, "review"), ([*rest, ash], "update"), (rest, "review"), ([*rest, ash], "update")]:
        w.locations = listed
        w.run()
        yes(w, w.one(kind))
    w.run()
    assert w.open() == set() and verify(w).exit_code(strict=True) == OK
    assert [e.action for e in w.store.log()].count("reopened") == 2, "the log says why it was asked again"


def test_a_name_that_changes_back_is_proposed_again(world):
    w = world(matching(OAK, "K1", name="Old Oak"))
    yes(w, w.one("update"))
    for name in ("Elm House", "Oak House"):
        w.change(w.locations[0].name, name=name)
        w.run()
        yes(w, w.one("update"))
    assert w.crm.rows["K1"]["name"] == "Oak House"


def test_someone_undoing_a_change_is_not_the_same_as_needing_it_again(world):
    w = world(matching(OAK, "K1", RIVAL))
    row = yes(w, w.one("update"))
    w.crm.rows["K1"]["parent_id"] = RIVAL
    w.run()
    assert w.open() == set() and w.store.get(row.id).drifted


def test_rejecting_one_thing_does_not_accept_a_second_account(world):
    w = world(matching(OAK, "E1", RIVAL, revenue=900, ar=90), account("Z2", "Oak Old", OTHER, "1 Oak St"))
    assert w.open() == {("question", "Oak House")}, "decided before anything is created"
    answer(w, "E1")
    reject(w.store, w.one("chow_create").id, "Sam", "Not sold")
    w.run()
    w.crm.rows["Z3"] = {**account("Z3", "Late Oak", OTHER, "1 Oak St"), "parent_name": "x"}
    assert verify(w).exit_code() == WRONG


def test_a_rejected_move_does_not_accept_an_account_added_afterwards(world):
    w = world(matching(OAK, "E1", RIVAL))
    reject(w.store, w.one("update").id, "Sam", "Not sold")
    assert verify(w).exit_code() == OK
    w.crm.rows["Z3"] = {**account("Z3", "Late Oak", OTHER, "1 Oak St"), "parent_name": "x"}
    assert verify(w).exit_code() == WRONG


@pytest.mark.parametrize("later", [{"status": "Inactive"}, {"parent_id": RIVAL, "status": "Active"}])
def test_following_up_a_review_by_hand_is_not_a_lost_change(world, later):
    w = world(matching(OAK, "K1"), account("A5", "Ash House", US, "5 Ash St", zip="44005"))
    yes(w, w.one("review"))
    w.crm.rows["A5"].update(later)
    w.run()
    assert verify(w).exit_code(strict=True) == OK


def test_an_incomplete_reading_throws_nothing_away(world):
    ash = location("Ash House", "5 Ash St", zip="44005")
    w = world(matching(OAK, "K1"), matching(ash, "A5", RIVAL), locations=(OAK, ash))
    row = w.one("update")
    defer(w.store, row.id, "Sam", "Asking the owner")
    w.locations = [OAK]
    w.run(total=2)
    assert (w.store.get(row.id).status, w.store.get(row.id).result) == ("deferred", "Asking the owner")


def test_an_account_without_an_address_is_still_checked(world):
    w = world(matching(OAK, "K1"), account("A5", "Ash House", US, "", "", "", ""))
    reject(w.store, w.one("review").id, "Sam", "Leave it")
    assert [f.account_id for f in verify(w).of("accepted")] == ["A5"]
