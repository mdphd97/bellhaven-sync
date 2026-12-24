"""The ten scenarios of the final revision, on made-up records."""

import re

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
from fastapi.testclient import TestClient

from bellhaven.app import create_app
from bellhaven.apply import NotAllowed, approve, choose, defer, reject
from bellhaven.crm import CRMError, Unconfirmed
from bellhaven.match import Choice
from bellhaven.report import Balance, lines, summarize
from bellhaven.verify import OK, WRONG, check

PHONE, ELSEWHERE = "(330) 555-0101", "(740) 555-0199"
OAK = location("Oak House", "1 Oak St", phone=PHONE, admin="Ann Lee")
GROUP = "In 2025 we welcomed the Rival Homes family of communities."


@pytest.fixture
def world(tmp_path):
    def make(*accounts, locations=(OAK,), people=(), **website):
        made = World(tmp_path, locations, accounts, people, **website)
        made.run()
        return made

    return make


def verify(world):
    return check(world.store.latest().site, world.crm.accounts(), world.crm.contacts(), world.store)


def browser(world):
    app = create_app(world.store, world.crm, "https://x.test")
    return TestClient(app, base_url="http://localhost", cookies={"reviewer": "Sam"})


def page(world, path="/", client=None, **params):
    client = client or browser(world)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", client.get(path, params=params).text))


# R01, R02, R03: announcements are context


@pytest.mark.parametrize("about", [
    GROUP,
    "We welcomed the Rival Homes family of communities, except those in Indiana.",  # R01
    "Other Care acquired the entire Rival Homes portfolio.",  # R02
    "All of Rival Homes may join us in 2027.",
])  # fmt: skip
def test_r01_r02_no_announcement_changes_a_recommendation(world, tmp_path, about):
    records = [matching(OAK, "A1", RIVAL, phone=ELSEWHERE), account("U1", "Marsh House", US, "8 Marsh St", zip="44009")]
    (tmp_path / "plain").mkdir()
    plain = World(tmp_path / "plain", [OAK], records)
    plain.run()
    told = world(*records, about=about)
    shown = lambda w: [(r.proposal.fingerprint, r.proposal.confidence, r.proposal.confirm) for r in w.rows()]
    assert shown(told) == shown(plain)
    [note] = told.one("update").proposal.context
    assert note["text"] == about and note["source"] == "/about" and note["scope"].startswith("Inconclusive")


def test_r03_a_group_announcement_does_not_make_a_duplicate_certain(world):
    w = world(
        matching(OAK, "A1"), matching(OAK, "A2", RIVAL, name="Old Oak", phone=ELSEWHERE),
        people=[contact("C1", "A1", "Ann Lee"), contact("C2", "A2", "Bo Diaz")], about=GROUP,
    )  # fmt: skip
    row = w.one("duplicate")
    assert row.proposal.confidence == "low" and "phone and administrator contradict" in row.proposal.basis
    with pytest.raises(NotAllowed, match="same facility as Oak House"):
        approve(w.store, w.crm, row.id, "Sam")
    with pytest.raises(NotAllowed, match="Say why"):
        approve(w.store, w.crm, row.id, "Sam", confirmed=True)
    assert w.crm.writes == []
    agree(w.store, w.crm, row.id)
    assert "Checked by phone" in w.store.get(row.id).result


# R04 and the rest of the table


@pytest.mark.parametrize("name,phone,admin,care,level", [
    ("Oak House", PHONE, "", "Assisted Living", "high"),
    ("Oak House", PHONE, "Ann Lee", "Assisted Living", "high"),
    ("Oak House", "", "", "Assisted Living", "medium"),  # R04
    ("Old Oak", PHONE, "", "", "medium"),
    ("Oak House", PHONE, "Bo Diaz", "Assisted Living", "medium"),
    ("Old Oak", PHONE, "Ann Lee", "Assisted Living", "medium"),
    ("Old Oak", "", "", "Assisted Living", "low"),
    ("Old Oak", ELSEWHERE, "Bo Diaz", "Assisted Living", "low"),
    ("Oak House", PHONE, "Ann Lee", "Memory Care", "low"),
])  # fmt: skip
def test_r04_one_rule_for_confidence(world, name, phone, admin, care, level):
    people = [contact("C1", "A1", admin)] if admin else []
    w = world(matching(OAK, "A1", US, name=name, phone=phone, care=care, status="Needs Review"), people=people)
    row = w.one("update")
    assert row.proposal.confidence == level and bool(row.proposal.confirm) == (level == "low")
    assert f"{level.capitalize()} confidence" in page(w, id=row.id)


# R05: a protected account that drops off the website


@pytest.mark.parametrize("ar", [50, None])
def test_r05_a_protected_account_without_a_successor_is_only_investigated(world, ar):
    w = world(matching(OAK, "K1"), account("OLD", "Marsh House", US, "8 Marsh St", zip="44009", revenue=500, ar=ar))
    row = w.one("question")
    assert row.proposal.account_id == "OLD" and "Nothing on it is changed" in row.proposal.reason
    for attempt in (
        lambda: approve(w.store, w.crm, row.id, "Sam", confirmed=True, reason="Sure"),
        lambda: choose(w.store, row.id, Choice("", [], "Sam", "Sure")),
        lambda: choose(w.store, row.id, Choice("K1", [], "Sam", "Sure")),
    ):
        with pytest.raises(NotAllowed):
            attempt()
    defer(w.store, row.id, "Sam", "Asking the state")
    assert w.run()["new"] == 0 and w.store.get(row.id).status == "deferred"
    report = verify(w)
    assert [f.kind for f in report.of("waiting")] == ["unlisted"] and report.unfinished and w.crm.writes == []


def test_r05_saying_none_of_these_writes_nothing_either(world):
    old = account("OLD", "Marsh House", US, "8 Marsh St", zip="44009", revenue=500, ar=50)
    rivals = [account(i, f"Marsh {i}", o, "8 Marsh St", zip="44009") for i, o in (("S1", RIVAL), ("S2", OTHER))]
    w = world(matching(OAK, "K1"), old, *rivals)
    choose(w.store, w.one("question").id, Choice("", [], "Sam", "Neither has a licence there"))
    w.run()
    assert w.one("question").proposal.options == [] and w.crm.writes == []


# A probable successor is not a confirmed one


@pytest.fixture
def probable(world):
    return world(
        matching(OAK, "K1"), account("OLD", "Marsh House", US, "8 Marsh St", zip="44009", revenue=500, ar=50),
        account("S1", "Rival Marsh", RIVAL, "8 Marsh St", zip="44009"),
    )  # fmt: skip


def test_a_probable_successor_needs_a_confirmed_owner(probable):
    w = probable
    row = w.one("chow_link")
    assert (
        row.proposal.confidence == "low" and "probable" in row.proposal.reason and "second one" in row.proposal.reason
    )
    # Nobody has seen the facility on the website before, so the text can't say that it used to be there.
    assert row.proposal.reason.startswith("This facility isn't on the Bellhaven website, and it has ")
    assert row.proposal.confirm == "I confirmed that Rival Homes runs this facility now."
    with pytest.raises(NotAllowed):
        approve(w.store, w.crm, row.id, "Sam", reason="Sure")
    with pytest.raises(NotAllowed):
        approve(w.store, w.crm, row.id, "Sam", confirmed=True)
    agree(w.store, w.crm, row.id)
    assert [x[1:] for x in w.crm.writes] == [("OLD", {"chow_current_account": "S1"})]


def test_a_new_fact_cancels_the_confirmation(probable):
    row = probable.one("chow_link")
    probable.crm.rows["S1"]["parent_id"] = OTHER
    agree(probable.store, probable.crm, row.id)
    assert probable.store.get(row.id).status == "failed" and probable.crm.writes == []


def test_a_successor_with_another_care_type_cannot_be_chosen(world):
    w = world(
        matching(OAK, "K1"), account("OLD", "Marsh House", US, "8 Marsh St", zip="44009", revenue=500, ar=50),
        account("S1", "Rival Marsh", RIVAL, "8 Marsh St", zip="44009", care="Memory Care"),
    )  # fmt: skip
    row = w.one("question")
    assert "Its care type is different" in page(w, id=row.id)
    with pytest.raises(NotAllowed):
        choose(w.store, row.id, Choice("S1", [], "Sam", "It is them"))


# R06 and R10: owners compared from one reading of the CRM to the next


def far(**more):
    return account("X1", "Far House", OTHER, "9 Far Rd", zip="44010", **more)


def day(world, **fields):
    world.crm.rows["X1"].update(fields)
    world.run()


def possible(world):
    return [f for f in verify(world).findings if f.kind in ("sop", "sop_possible")]


@pytest.mark.parametrize("in_baseline", [True, False])
def test_r06_a_balance_that_came_later_is_seen_when_the_owner_changes(world, in_baseline):
    w = world(matching(OAK, "K1"), *([far(revenue=500)] if in_baseline else []))
    if not in_baseline:
        w.crm.rows["X1"] = {**far(revenue=500), "parent_name": "Other Care (Parent Account)"}
        w.run()
    day(w, outstanding_ar=50)
    assert possible(w) == []
    day(w, parent_id=RIVAL, parent_name="Rival Homes (Parent Account)", outstanding_ar=20)
    [found] = possible(w)
    assert found.kind == "sop_possible"
    for expected in ("Other Care", "Rival Homes", "$500 revenue", "$50 unpaid", "nothing shows it was paid"):
        assert expected in found.text, expected
    row = next(r for r in w.rows("pending") if r.proposal.account_id == "X1")
    assert verify(w).exit_code() == 2 and w.run()["new"] == 0 and len(possible(w)) == 1
    reject(w.store, row.id, "Sam", "Billing says it was paid on the day")
    day(w, outstanding_ar=0)
    assert [f.state for f in possible(w)] == ["accepted"] and verify(w).exit_code() == OK


def test_r06_an_unchanged_balance_on_both_sides_is_direct_evidence(world):
    w = world(matching(OAK, "K1"), far(revenue=500, ar=50))
    day(w, parent_id=RIVAL)
    [found] = possible(w)
    assert found.kind == "sop" and "same unpaid balance before and after" in found.text


def test_r06_every_sale_is_checked(world):
    w = world(matching(OAK, "K1"), far(revenue=500, ar=50))
    day(w, parent_id=RIVAL, outstanding_ar=10)
    day(w, parent_id=OTHER, outstanding_ar=5)
    assert len(possible(w)) == 2 == len({f.facility for f in possible(w)})


@pytest.mark.parametrize("paid_first", [True, False])
def test_r10_only_a_payment_seen_before_the_move_clears_it(world, paid_first):
    w = world(matching(OAK, "K1"), far(revenue=500, ar=50))
    if paid_first:
        day(w, outstanding_ar=0)
    day(w, parent_id=RIVAL, outstanding_ar=0)
    assert [f.kind for f in possible(w)] == ([] if paid_first else ["sop_possible"])


def test_r10_unreadable_amounts_before_the_move_are_investigated(world):
    w = world(matching(OAK, "K1"), far(revenue=500))
    day(w, outstanding_ar=None)
    day(w, parent_id=RIVAL, outstanding_ar=0)
    [found] = possible(w)
    assert "not known" in found.text


def test_our_own_moves_are_not_reported(world):
    w = world(matching(OAK, "A1", RIVAL, revenue=500))
    agree(w.store, w.crm, w.one("update").id)
    w.run()
    assert possible(w) == [] and verify(w).exit_code(strict=True) == OK


# R07: a link is only a success if both records are still what was approved


def lost(crm):
    """The next link is saved, but the reply never arrives."""
    save = crm.update

    def once(account_id, fields):
        crm.update = save
        save(account_id, fields)
        raise Unconfirmed("Could not reach the CRM (ReadTimeout).")

    crm.update = once


def link_world(world, kind):
    if kind == "chow_create":
        return world(matching(OAK, "OLD", RIVAL, revenue=500, ar=50))
    if kind == "duplicate":
        return world(matching(OAK, "S1"), matching(OAK, "OLD", RIVAL, phone=""))
    return world(
        matching(OAK, "K1"), account("OLD", "Marsh House", US, "8 Marsh St", zip="44009", revenue=500, ar=50),
        account("S1", "Rival Marsh", RIVAL, "8 Marsh St", zip="44009"),
    )  # fmt: skip


@pytest.mark.parametrize("kind", ["chow_create", "chow_link", "duplicate"])
@pytest.mark.parametrize("change", [
    {"parent_id": OTHER}, {"status": "Inactive"}, {"chow_current_account": "K9"}, {"billing_street": "77 Else Rd"}, None,
])  # fmt: skip
def test_r07_a_lost_reply_is_only_a_success_if_nothing_changed(world, kind, change):
    w = link_world(world, kind)
    row = w.one(kind)
    lost(w.crm)
    agree(w.store, w.crm, row.id)
    assert w.store.get(row.id).status == "partial"
    old = w.crm.rows["OLD"]
    target = old["chow_current_account"] or old["duplicate_of_account"]
    if change:
        w.crm.rows[target].update(change)
    old["outstanding_ar"] = 0  # neither a payment nor a new phone number is a reason to stop
    w.crm.rows[target]["phone"] = ELSEWHERE
    before = len(w.crm.writes)
    approve(w.store, w.crm, row.id, "Sam")
    after = w.store.get(row.id)
    assert len(w.crm.writes) == before, "finishing never writes again"
    if change:
        assert after.status == "partial" and target in after.result and "correct them in the CRM" in after.result
        w.run()
        assert w.store.get(row.id).status == "partial" and verify(w).exit_code() == WRONG
    else:
        assert after.status == "approved" and "already had" in after.result


def test_r07_a_change_to_the_protected_account_is_noticed(world):
    w = link_world(world, "chow_create")
    row = w.one("chow_create")
    lost(w.crm)
    agree(w.store, w.crm, row.id)
    w.crm.rows["OLD"]["name"] = "Renamed"
    approve(w.store, w.crm, row.id, "Sam")
    assert w.store.get(row.id).status == "partial" and "name" in w.store.get(row.id).result


def test_r07_a_target_that_changes_while_saving_is_noticed(world):
    w = link_world(world, "chow_link")
    row, save = w.one("chow_link"), w.crm.update

    def meanwhile(account_id, fields):
        save(account_id, fields)
        w.crm.rows["S1"]["status"] = "Inactive"

    w.crm.update = meanwhile
    agree(w.store, w.crm, row.id)
    assert w.store.get(row.id).status == "partial"


def test_r07_a_saved_link_that_cannot_be_read_back_stays_open(world):
    w = link_world(world, "chow_link")
    row, get, reads = w.one("chow_link"), w.crm.get, []

    def flaky(account_id):
        reads.append(account_id)
        if len(w.crm.writes) and len(reads) > 4:
            raise CRMError("Could not reach the CRM (ReadTimeout)")
        return get(account_id)

    w.crm.get = flaky
    agree(w.store, w.crm, row.id)
    assert w.store.get(row.id).status == "partial"


# R08 and R09: what is true now, what needs action, and what was done


def report(world):
    return summarize(world.store, 36)


def test_r08_past_work_stays_in_the_history_and_out_of_the_queue(world):
    pine = location("Pine House", "2 Pine St", zip="44002", phone="(330) 555-0102")
    fir = location("Fir House", "3 Fir St", zip="44003", phone="(330) 555-0103")
    w = world(
        matching(OAK, "A1", RIVAL, revenue=500, ar=50), matching(pine, "A2", RIVAL),
        account("OLD", "Ash House", US, "5 Ash St", zip="44005"), locations=(OAK, pine, fir),
    )  # fmt: skip
    s = report(w)
    assert (s.total("pending"), str(s.unpaid), str(s.unpaid_in_review), s.since) == (4, "$50", "$50", "")
    for kind in ("chow_create", "update", "create"):
        agree(w.store, w.crm, w.one(kind).id)
    before = report(w)
    assert before.awaiting == 3 and "will be counted once it is read again" in before.late
    assert {d.seen for d in [*before.created, *before.transitions]} == {None}, "approved, but not confirmed yet"
    reject(w.store, w.one("review").id, "Sam", "Still ours")
    for _ in range(3):
        w.run()
    w.crm.rows["A1"]["outstanding_ar"] = 20  # paid later, which changes today's balance and not the history
    w.run()
    s = report(w)
    assert s.total("pending") == 0 and s.awaiting == 0 and str(s.unpaid_in_review) == "$0"
    assert (s.decided["approved"], s.decided["rejected"]) == (3, 1)
    assert len(s.created) == 2 and [d.account_id for d in s.transitions] == ["A1", "A2"]
    assert all(d.seen for d in [*s.created, *s.transitions])
    assert (str(s.unpaid), str(s.unpaid_at_transition)) == ("$20", "$50")


def test_r08_a_retry_is_not_a_second_change_of_owner(world):
    w = link_world(world, "chow_create")
    row = w.one("chow_create")
    for _ in range(2):
        w.crm.fail_next_update = True
        agree(w.store, w.crm, row.id)
    approve(w.store, w.crm, row.id, "Sam")
    w.run()
    s = report(w)
    assert (s.decided["approved"], len(s.created), len(s.transitions), str(s.unpaid_at_transition)) == (1, 1, 1, "$50")


def test_r09_every_open_state_is_counted_apart(world):
    homes = [location(f"Home {i}", f"{i} Long Rd", zip=f"4500{i}", phone=f"(330) 555-010{i}") for i in range(6)]
    w = world(*(matching(h, f"H{i}", RIVAL, ar=10) for i, h in enumerate(homes)), locations=homes)
    ids = [r.id for r in w.rows()]
    client = browser(w)  # opened first: starting the page treats an item that is being saved as cut off
    w.store.claim(ids[1], "Sam")
    w.store.finish(ids[2], "failed", "x", actor="Sam")
    lost(w.crm)
    agree(w.store, w.crm, ids[3])
    defer(w.store, ids[4], "Sam", "Later")
    reject(w.store, ids[5], "Sam", "Not now")
    s = report(w)
    states = {state: s.total(state) for state in ("pending", "applying", "failed", "partial", "deferred")}
    assert states == dict.fromkeys(states, 1) and s.decided["rejected"] == 1
    assert str(s.unpaid_in_review) == "$60", (
        "each account once. Rejecting a move leaves the owner as unsettled as before"
    )
    shown = page(w, "/results", client)
    assert "1 waiting, 1 being saved, 1 failed, 1 half saved, 1 deferred" in shown
    assert re.search(r"Total +1 +1 +1 +1 +1", "\n".join(lines(s)))


def test_new_evidence_is_flagged_beside_the_counts(world):
    w = world(matching(OAK, "A1", RIVAL))
    reject(w.store, w.one("update").id, "Sam", "Not sold")
    w.crm.rows["A1"]["phone"] = ELSEWHERE
    w.run()
    s = report(w)
    assert s.new_evidence == 1 and sum(s.total(x) for x in ("pending", "deferred", "failed")) == 0
    assert "1 with new evidence" in page(w) and "new evidence since: 1" in "\n".join(lines(s))


@pytest.mark.parametrize("ars,shown", [
    ((50, None), "$50, without 1 missing balance"), ((None, None), "unknown"), ((0, 0), "$0"),
])  # fmt: skip
def test_a_missing_balance_is_never_a_zero(world, ars, shown):
    pine = location("Pine House", "2 Pine St", zip="44002")
    w = world(matching(OAK, "A1", ar=ars[0]), matching(pine, "A2", ar=ars[1]), locations=(OAK, pine))
    del w.crm.rows  # only the saved reading is used
    s = report(w)
    assert str(Balance({k: v for k, v in s.unpaid.amounts.items() if k in ("A1", "A2")})) == shown


def test_before_any_reading_nothing_is_called_zero(tmp_path):
    w = World(tmp_path, [OAK], [])
    assert "Unknown" in page(w, "/results") and "NOW: unknown" in "\n".join(lines(report(w)))
