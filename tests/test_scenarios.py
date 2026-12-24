"""The ten situations that once went wrong, each on made-up records."""

import pytest
from builders import (
    ASSISTED,
    NURSING,
    OTHER,
    RIVAL,
    US,
    World,
    account,
    contact,
    location,
    matching,
    pages,
    writes_to,
)

from bellhaven.apply import NotAllowed, NotWaiting, approve, choose, defer, reject
from bellhaven.crm import CRMError, Unconfirmed
from bellhaven.match import Choice
from bellhaven.scrape import fetch_site, judge
from bellhaven.store import Store
from bellhaven.verify import EXCEPTIONS, OK, WAITING, WRONG, check


def report(world):
    snapshot = world.store.latest()
    return check(snapshot.site, world.crm.accounts(), world.crm.contacts(), world.store)


@pytest.fixture
def mixed(tmp_path):
    """One location of every kind of problem."""
    named = location("Oak House", "1 Oak St", zip="44001", phone="(330) 555-0101", admin="Ann Lee")
    moved = location("Pine House", "2 Pine St", zip="44002", phone="(330) 555-0102")
    new = location("Fir House", "3 Fir St", zip="44003", phone="(330) 555-0103")
    sold = location("Elm House", "4 Elm St", zip="44004", phone="(330) 555-0104")
    accounts = [
        matching(named, "A1", name="Oak Hse"), matching(moved, "A2", RIVAL),
        matching(sold, "A4", RIVAL, revenue=900, ar=90),
        account("A5", "Ash House", US, "5 Ash St", zip="44005"),
        matching(named, "A6", RIVAL, name="Old Oak", phone="(330) 555-0999"),
    ]  # fmt: skip
    world = World(tmp_path, [named, moved, new, sold], accounts, [contact("C1", "A1", "Ann Lee")])
    world.run()
    return world


# T01


def test_t01_rejecting_everything_never_looks_like_a_clean_crm(mixed):
    assert mixed.open() == {
        ("update", "A1"), ("update", "A2"), ("create", "Fir House"), ("chow_create", "A4"), ("review", "A5"),
        ("duplicate", "A6"),
    }  # fmt: skip
    for row in mixed.rows():
        reject(mixed.store, row.id, "Sam", "Not now")
    assert mixed.crm.writes == []
    assert mixed.run()["new"] == 0 and mixed.rows("pending") == []
    result = report(mixed)
    assert (result.workflow, result.quality) == ("COMPLETE", "WITH EXCEPTIONS")
    assert len(result.of("accepted")) == 6 and result.of("open") == []
    assert (result.exit_code(), result.exit_code(strict=True)) == (OK, EXCEPTIONS)


def test_t01_a_rejected_name_does_not_hide_a_later_parent_change(tmp_path):
    loc = location("Oak House", "1 Oak St", phone="(330) 555-0101")
    world = World(tmp_path, [loc], [matching(loc, "A1", name="Oak Hse")])
    world.run()
    row = world.one("update")
    reject(world.store, row.id, "Sam", "They still use the old name")
    assert report(world).exit_code() == OK
    world.crm.rows["A1"].update(parent_id=RIVAL)
    [found] = report(world).of("open")
    assert "parent is not Bellhaven" in found.text
    world.run()
    fresh = world.one("update")
    assert set(fresh.proposal.changes) - {"note"} == {"parent_id"}, "the declined name is not asked again"
    assert world.store.get(row.id).status == "rejected" and world.store.get(row.id).applies


# T02


def three_way(tmp_path, **more):
    """Three accounts at one address with nothing to tell them apart."""
    loc = location("Birch House", "9 Birch Rd", phone="(330) 555-0100")
    names = {"B1": ("Birch A", ""), "B2": ("Birch B", RIVAL), "B3": ("Birch C", OTHER)}
    world = World(tmp_path, [loc], [
        account(i, name, owner, "9 Birch Road", phone=f"(440) 555-010{i[1]}") for i, (name, owner) in names.items()
    ], **more)  # fmt: skip
    world.run()
    return world


def keep(world, account_id, separate=()):
    row = world.one("question")
    choose(world.store, row.id, Choice(account_id, list(separate), "Sam", "Looked at both files"))
    world.run()


@pytest.mark.parametrize("decision", ["reject", "defer", "wait", "fail"])
def test_t02_copies_stay_open_until_the_kept_account_is_right(tmp_path, decision):
    world = three_way(tmp_path)
    assert world.open() == {("question", "Birch House")}, "a missing parent and a low id decide nothing"
    keep(world, "B1")
    assert world.open() == {("update", "B1"), ("duplicate", "B2"), ("duplicate", "B3")}
    first = world.one("update")
    if decision == "reject":
        reject(world.store, first.id, "Sam", "Not ours")
    elif decision == "defer":
        defer(world.store, first.id, "Sam")
    elif decision == "fail":
        world.crm.rows["B1"]["note"] = "changed meanwhile"
        approve(world.store, world.crm, first.id, "Sam")
        assert world.store.get(first.id).status == "failed"
    for row in [r for r in world.rows("pending") if r.proposal.kind == "duplicate"]:
        assert not row.routine
        with pytest.raises(NotAllowed, match="depends on"):
            approve(world.store, world.crm, row.id, "Sam")
        assert world.store.get(row.id).status == "pending"
    assert world.crm.writes == []


def test_t02_copies_can_be_closed_once_the_kept_account_is_right(tmp_path):
    world = three_way(tmp_path)
    keep(world, "B1")
    approve(world.store, world.crm, world.one("update").id, "Sam")
    # Without another run in between: what was expected of the kept account is known.
    for row in [r for r in world.rows("pending") if r.proposal.kind == "duplicate"]:
        approve(world.store, world.crm, row.id, "Sam")
    for loser in ("B2", "B3"):
        assert (world.crm.rows[loser]["status"], world.crm.rows[loser]["duplicate_of_account"]) == ("Inactive", "B1")
    world.run()
    assert world.open() == set() and report(world).exit_code(strict=True) == OK


def test_t02_an_earlier_approval_does_not_make_the_rest_more_certain(tmp_path):
    world = three_way(tmp_path)
    keep(world, "B1")
    approve(world.store, world.crm, world.one("update").id, "Sam")
    world.run()
    assert {r.proposal.confidence for r in world.rows("pending")} == {"low"}


def test_t02_choosing_another_account_replaces_everything_that_followed(tmp_path):
    world = three_way(tmp_path)
    keep(world, "B1")
    old = {r.id for r in world.rows("pending")}
    world.store.reopen(world.one("question", "answered").id, "Sam")
    assert not old & {r.id for r in world.rows("pending")}, "nothing from the old answer can still be approved"
    keep(world, "B3")
    assert world.open() == {("update", "B3"), ("duplicate", "B1"), ("duplicate", "B2")}


# T03


def test_t03_different_care_at_one_address_is_a_question(tmp_path):
    loc = location("Cedar House", "7 Cedar Ln", phone="(330) 555-0100")
    ours, other = matching(loc, "C1"), matching(loc, "C2", RIVAL, name="Cedar Rehab", care="Skilled Nursing", phone="")
    world = World(tmp_path, [loc], [ours, other])
    world.run()
    row = world.one("question")
    assert world.open() == {("question", "Cedar House")} and "care type" in row.proposal.reason
    with pytest.raises(NotAllowed):
        approve(world.store, world.crm, row.id, "Sam")
    assert {o["account_id"] for o in row.proposal.options} == {"C1", "C2"}
    keep(world, "C1", separate=["C2"])
    assert world.open() == set() and world.crm.writes == []
    assert report(world).exit_code(strict=True) == OK, "a separate facility is not a leftover copy"


# T04


@pytest.fixture
def sold(tmp_path):
    loc = location("Elm House", "4 Elm St", phone="(330) 555-0104")
    world = World(tmp_path, [loc], [matching(loc, "E1", RIVAL, revenue=900, ar=90)])
    world.path = tmp_path / "world.db"
    world.run()
    return world


def created(world):
    return [w for w in world.crm.writes if w[0] == "create"]


def test_t04_a_half_saved_change_survives_everything_until_it_is_finished(sold):
    row = sold.one("chow_create")
    sold.crm.fail_next_update = True
    approve(sold.store, sold.crm, row.id, "Sam")
    half = sold.store.get(row.id)
    assert half.status == "partial" and half.created_id in sold.crm.rows and len(created(sold)) == 1
    with pytest.raises(NotWaiting):
        reject(sold.store, row.id, "Sam", "Changed my mind")
    with pytest.raises(NotWaiting):
        defer(sold.store, row.id, "Sam")
    sold.run()
    sold.store = Store(sold.path)
    sold.store.recover()
    sold.run()
    assert sold.store.get(row.id).status == "partial" and sold.open() == set()
    result = report(sold)
    assert result.exit_code() == WRONG and any(f.kind == "half_saved" for f in result.findings)
    sold.crm.rows["E1"]["outstanding_ar"] = 0  # paid in the meantime, which must not leave the new account loose
    approve(sold.store, sold.crm, row.id, "Sam")
    assert sold.store.get(row.id).status == "approved"
    assert sold.crm.rows["E1"]["chow_current_account"] == half.created_id
    assert len(created(sold)) == 1 and len(writes_to(sold.crm, "E1")) == 1
    sold.run()
    assert sold.open() == set() and report(sold).exit_code(strict=True) == OK


@pytest.mark.parametrize("saved", [True, False])
def test_t04_a_create_that_got_no_answer_is_looked_up_before_trying_again(sold, saved):
    row, create = sold.one("chow_create"), sold.crm.create

    def no_answer(fields):
        if saved:
            create(fields)
        raise Unconfirmed("Could not reach the CRM (ReadTimeout).")

    sold.crm.create = no_answer
    approve(sold.store, sold.crm, row.id, "Sam")
    assert sold.store.get(row.id).status == "partial"
    sold.crm.create = create
    sold.run()
    assert sold.store.get(row.id).status == "partial", "the next run must not replace it"
    approve(sold.store, sold.crm, row.id, "Sam")
    assert sold.store.get(row.id).status == "approved" and len(created(sold)) == 1


def test_t04_a_crash_right_after_creating_is_remembered(sold):
    row, update = sold.one("chow_create"), sold.crm.update
    sold.crm.update = lambda *a: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        approve(sold.store, sold.crm, row.id, "Sam")
    sold.crm.update = update
    sold.store = Store(sold.path)
    sold.store.recover()
    assert sold.store.get(row.id).status == "partial" and sold.store.get(row.id).created_id
    approve(sold.store, sold.crm, row.id, "Sam")
    assert sold.store.get(row.id).status == "approved" and len(created(sold)) == 1


def test_t04_finishing_is_refused_when_the_old_account_was_moved(sold):
    row = sold.one("chow_create")
    sold.crm.fail_next_update = True
    approve(sold.store, sold.crm, row.id, "Sam")
    sold.crm.rows["E1"]["parent_id"] = OTHER
    approve(sold.store, sold.crm, row.id, "Sam")
    half = sold.store.get(row.id)
    assert half.status == "partial" and "parent_id" in half.result and writes_to(sold.crm, "E1") == []


# T05


@pytest.mark.parametrize("change", [
    {"parent_id": US}, {"parent_id": ""}, {"billing_street": "88 Far Rd"}, {"billing_zip": "99999"}, {"status": "Inactive"},
    {"status": "Needs Review"}, {"duplicate_of_account": "X"}, {"chow_current_account": "X"}, {"name": "Someone Else"},
    {"outstanding_ar": None},
])  # fmt: skip
def test_t05_a_link_is_refused_when_the_other_account_changed(tmp_path, change):
    keepers = location("Oak House", "1 Oak St", zip="44009")
    world = World(tmp_path, [keepers], [
        matching(keepers, "K1"), account("S1", "Sandy House", US, "8 Sand St", revenue=500, ar=50),
        account("S2", "Rival Sandy", RIVAL, "8 Sand St"),
    ])  # fmt: skip
    world.run()
    row = world.one("chow_link")
    assert row.proposal.changes == {"chow_current_account": "S2"} and row.proposal.confidence == "medium"
    world.crm.rows["S2"].update(change)
    approve(world.store, world.crm, row.id, "Sam")
    after = world.store.get(row.id)
    assert world.crm.writes == [] and after.status == "failed" and "Compare again" in after.result


# T06


def test_t06_new_evidence_after_a_rejection_is_flagged_and_nothing_more(tmp_path):
    loc = location("Lark House", "6 Lark St", phone="(330) 555-0100")
    world = World(tmp_path, [loc], [matching(loc, "L1", name="Meadow Home", phone="(440) 555-0199")])
    world.run()
    row = world.one("update")
    reject(world.store, row.id, "Sam", "Different phone, so not convinced")
    world.crm.rows["L1"].update(phone="440.555.0199", billing_street="6 Lark Street", note="called them")
    world.run()
    assert world.store.get(row.id).new_evidence == [], "spelling and notes are not evidence"
    world.crm.rows["L1"]["phone"] = loc.phone
    assert world.run()["new_evidence"] == 1
    flagged = world.store.get(row.id)
    assert flagged.status == "rejected" and flagged.result == "Different phone, so not convinced"
    assert any("phone" in text for text in flagged.new_evidence) and world.rows("pending") == []
    assert flagged.decided.before["phone"] == "(440) 555-0199", "what the reviewer saw is kept"
    result = report(world)
    assert result.workflow == "INCOMPLETE" and result.exit_code() == WAITING
    world.run()
    assert [e.action for e in world.store.log()].count("new_evidence") == 1, "logged once, not every day"
    assert world.store.reopen(row.id, "Sam") and world.store.get(row.id).status == "pending"


# T07


def houses(count):
    return [location(f"House {i}", f"{i} Main St", zip=f"44{i:03}") for i in range(1, count + 1)]


def read(world_pages):
    import httpx

    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=world_pages[r.url.raw_path.decode()]))
    return fetch_site(httpx.Client(transport=transport, base_url="https://site.test"))


@pytest.mark.parametrize("outside", [[], ["House 3"], ["House 1", "House 4", "House 5"]])
def test_t07_locations_outside_the_directory_make_up_the_difference(outside):
    site = read(pages(houses(6), per_page=2, outside=outside))
    judge(site, None, 10)
    assert site.complete and len(site.locations) == site.operator_stated == 6
    assert (site.directory_stated, len(site.supplemental)) == (6 - len(outside), len(outside))


def test_t07_a_location_that_cannot_be_found_stops_absence_from_meaning_anything(tmp_path):
    locations = houses(6)
    accounts = [matching(loc, f"H{i}") for i, loc in enumerate(locations)] + [
        account("GONE", "Old House", US, "77 Old Rd")
    ]
    world = World(tmp_path, locations, accounts, outside=["House 6"], total=6)
    world.run()
    assert world.open() == {("review", "GONE")}
    waiting = world.one("review")
    world.locations = locations[:5]  # the announcement disappears, but the website still claims six
    world.run()
    assert not world.store.latest().complete
    assert world.open() == {("review", "GONE")}, "nothing new is proposed for the one that dropped out"
    with pytest.raises(NotAllowed, match="incomplete"):
        approve(world.store, world.crm, waiting.id, "Sam")
    assert report(world).exit_code() == 4 and world.crm.writes == []
    world.locations = locations
    world.run()
    approve(world.store, world.crm, waiting.id, "Sam")
    assert world.crm.rows["GONE"]["status"] == "Needs Review"


# T08


def test_t08_an_address_alone_is_weak_evidence(tmp_path):
    loc = location("Willow House", "3 Willow Way", phone="(330) 555-0100", admin="Ann Lee")
    world = World(tmp_path, [loc], [matching(loc, "W1", "", name="Sunny Acres", phone="(440) 555-0199")])
    world.run()
    row = world.one("update")
    assert row.proposal.confidence == "low" and not row.routine
    assert "name and phone contradict" in row.proposal.basis and "administrator" in row.proposal.basis


# T09


def test_t09_a_contact_on_a_closed_copy_is_named_and_kept(tmp_path):
    from bellhaven.report import summarize

    loc = location("Owl House", "5 Owl Ct", phone="(330) 555-0100", admin="Ann Lee")
    people = [contact("P1", "O1", "Ann Lee"), contact("P2", "O2", "Bo Diaz", "Night Porter"), contact("P3", "O2", "Ann Lee", "Nurse"),
              contact("P4", "O2", "Cy Old", "Porter", active=False)]  # fmt: skip
    world = World(tmp_path, [loc], [matching(loc, "O1"), matching(loc, "O2", phone="(440) 555-0199")], people)
    world.run()
    row = world.one("duplicate")
    assert row.proposal.account_id == "O2"
    [warning] = row.proposal.warnings
    assert "Bo Diaz (Night Porter)" in warning and "by hand" in warning
    approve(world.store, world.crm, row.id, "Sam")
    assert world.crm.contacts() == people
    world.run()
    [follow_up] = summarize(world.store, 36).contacts
    assert (follow_up["name"], follow_up["from"]["account_id"], follow_up["to"]["account_id"]) == (
        "Bo Diaz",
        "O2",
        "O1",
    )


def test_t09_a_contact_added_after_the_review_stops_the_approval(tmp_path):
    loc = location("Owl House", "5 Owl Ct", phone="(330) 555-0100")
    world = World(tmp_path, [loc], [matching(loc, "O1"), matching(loc, "O2", RIVAL, name="Hoot", phone="")])
    world.run()
    world.crm.people.append(contact("P9", "O2", "Di Late"))
    row = world.one("duplicate")
    approve(world.store, world.crm, row.id, "Sam")
    assert world.crm.writes == [] and "contacts" in world.store.get(row.id).result


# T10


@pytest.mark.parametrize("street,zip", [("PO Box 12", "44099"), ("P.O. Box 12", "44001")])
def test_t10_a_po_box_is_left_alone(tmp_path, street, zip):
    loc = location("Ivy House", "2 Ivy Rd", phone="(330) 555-0100")
    world = World(tmp_path, [loc], [matching(loc, "I1", street=street, zip=zip)])
    world.run()
    assert world.open() == set()
    result = report(world)
    assert result.exit_code(strict=True) == OK and any("PO box" in text for text in result.info)


def test_t10_a_billing_office_changes_only_after_a_separate_confirmation(tmp_path):
    loc = location("Ivy House", "2 Ivy Rd", phone="(330) 555-0100")
    world = World(tmp_path, [loc], [matching(loc, "I1", street="900 Ledger Plaza", name="Ivy Hse", zip="44050")])
    world.crm.rows["I1"]["name"] = "Ivy House"
    world.run()
    row = world.one("address")
    assert world.open() == {("address", "I1")} and not row.routine
    with pytest.raises(NotAllowed, match="Tick the box"):
        approve(world.store, world.crm, row.id, "Sam")
    assert world.crm.writes == [] and world.store.get(row.id).status == "pending"
    approve(world.store, world.crm, row.id, "Sam", confirmed=True)
    saved = world.crm.rows["I1"]
    assert (saved["billing_street"], saved["billing_zip"]) == ("2 Ivy Rd", "44001")
    assert "Billing confirmed" in world.store.get(row.id).result


# Smaller promises made in the same places


@pytest.mark.parametrize("reason", ["", "  ", "no"])
def test_a_rejection_needs_a_reason(mixed, reason):
    row = mixed.rows()[0]
    with pytest.raises(NotAllowed, match="Say why"):
        reject(mixed.store, row.id, "Sam", reason)
    assert mixed.store.get(row.id).status == "pending"


def test_a_deferred_item_is_unfinished_and_can_come_back(mixed):
    row = next(r for r in mixed.rows() if r.proposal.account_id == "A2")
    defer(mixed.store, row.id, "Sam", "Asking the owner")
    mixed.run()
    assert mixed.store.get(row.id).status == "deferred"
    assert any("Pine" in text and "deferred" in text for text in report(mixed).unfinished)
    assert mixed.store.reopen(row.id, "Sam") and mixed.store.get(row.id).status == "pending"


def test_a_duplicate_with_unpaid_bills_needs_billing_to_agree(tmp_path):
    loc = location("Owl House", "5 Owl Ct", phone="(330) 555-0100")
    world = World(tmp_path, [loc], [matching(loc, "O1", revenue=10), matching(loc, "O2", phone="", ar=70)])
    world.run()
    row = world.one("duplicate")
    with pytest.raises(NotAllowed, match=r"\$70 unpaid"):
        approve(world.store, world.crm, row.id, "Sam")
    approve(world.store, world.crm, row.id, "Sam", confirmed=True)
    assert world.crm.rows["O2"]["status"] == "Inactive"


def test_an_approved_change_that_was_undone_is_reported_and_can_be_reconsidered(mixed):
    row = next(r for r in mixed.rows() if r.proposal.account_id == "A2")
    approve(mixed.store, mixed.crm, row.id, "Sam")
    mixed.run()
    assert not mixed.store.get(row.id).drifted and not mixed.store.reopen(row.id, "Sam")
    mixed.crm.rows["A2"]["parent_id"] = RIVAL
    assert mixed.run()["reappeared"] == 1
    assert mixed.store.get(row.id).drifted
    assert any(f.kind == "undone" and f.account_id == "A2" for f in report(mixed).of("open"))
    assert mixed.store.reopen(row.id, "Sam") and mixed.store.get(row.id).status == "pending"


def test_old_evidence_cannot_be_approved(mixed):
    row = mixed.rows()[0]
    with pytest.raises(NotAllowed, match="too old"):
        approve(mixed.store, mixed.crm, row.id, "Sam", max_hours=0)


def test_a_change_the_crm_refused_outright_is_a_plain_failure(sold):
    row = sold.one("chow_create")

    def refuse(fields):
        raise CRMError("CRM refused POST accounts: 422")

    sold.crm.create = refuse
    approve(sold.store, sold.crm, row.id, "Sam")
    assert sold.store.get(row.id).status == "failed" and sold.crm.writes == []


def test_new_account_is_refused_when_a_lookalike_appeared(sold):
    row = sold.one("chow_create")
    late = account("LATE", "Elm Home", US, "PO Box 3", phone="330-555-0104")
    sold.crm.rows["LATE"] = {**late, "parent_name": ""}
    approve(sold.store, sold.crm, row.id, "Sam")
    assert sold.crm.writes == [] and "LATE" in sold.store.get(row.id).result


def test_two_locations_in_one_building_each_need_their_own_account(tmp_path):
    first = location("Twin Assisted", "8 Twin Rd", care=[ASSISTED])
    second = location("Twin Nursing", "8 Twin Rd", care=[NURSING])
    accounts = [
        account("T1", "Twin One", US, "8 Twin Rd"),
        account("T2", "Twin Two", US, "8 Twin Rd", care="Skilled Nursing"),
    ]
    world = World(tmp_path, [first, second], accounts)
    world.run()
    questions = world.rows("pending")
    assert [r.proposal.kind for r in questions] == ["question", "question"]
    for row, answer in zip(questions, ("T1", "T2"), strict=True):
        choose(world.store, row.id, Choice(answer, [], "Sam", "Checked the licence"))
    world.run()
    assert world.open() == {("update", "T1"), ("update", "T2")}, "renamed, and neither closed as a copy of the other"


NEWS = "In 2025 we welcomed the Rival Homes family of communities."


@pytest.mark.parametrize("care,kind", [("Memory Care", "question"), ("Assisted Living", "question")])
def test_an_announcement_never_skips_a_question(tmp_path, care, kind):
    """Only the address matches this other owner's account, and that is still for a person to settle."""
    loc = location("Oak House", "1 Oak St", phone="(330) 555-0101")
    other = matching(loc, "R1", RIVAL, name="Elsewhere", phone="(740) 555-0199", care=care)
    world = World(tmp_path, [loc], [other], about=NEWS)
    world.run()
    assert world.one(kind).proposal.confidence == "low"


def test_an_announcement_says_nothing_about_a_shared_building(tmp_path):
    """The website lists two communities here, so another account can belong to either."""
    first, second = location("Twin North", "8 Twin Rd"), location("Twin South", "8 Twin Rd")
    accounts = [matching(first, "T1"), matching(second, "T2"), account("T3", "Twin Old", RIVAL, "8 Twin Rd")]
    world = World(tmp_path, [first, second], accounts, about=NEWS)
    world.run()
    for row, answer in zip(world.rows("pending"), ("T1", "T2"), strict=True):
        others = [o["account_id"] for o in row.proposal.options if o["account_id"] not in (answer, "T3")]
        choose(world.store, row.id, Choice(answer, others, "Sam", "Checked the licence"))
    world.run()
    assert {r.proposal.confidence for r in world.rows("pending")} <= {"low", "medium"}
