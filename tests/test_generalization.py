"""The rules have to follow the evidence, not the names in the saved snapshot."""

import random
from collections import Counter
from dataclasses import replace

import pytest
from builders import (
    ASSISTED,
    CRM_CARE,
    MEMORY,
    NURSING,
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

from bellhaven.apply import NotAllowed, choose, defer, reject
from bellhaven.match import Choice, build_plan
from bellhaven.report import lines, share, summarize
from bellhaven.verify import OK, check


def decide_all(world):
    """Approve everything, answering questions with the first option, until nothing is left."""
    for _ in range(5):
        for row in world.rows("pending"):
            if row.proposal.kind == "question":
                choose(world.store, row.id, Choice(row.proposal.options[0]["account_id"], [], "Sam", "First one"))
                continue
            try:
                agree(world.store, world.crm, row.id)
            except NotAllowed:
                continue
        world.run()
        if not world.rows("pending"):
            return


def verify(world):
    seen = world.store.latest()
    return check(seen.site, world.crm.accounts(), world.crm.contacts(), world.store)


# G01: names, ids, order and pages don't matter, only the evidence between them


def neighborhood(seed):
    """The same relationships every time, dressed up with different names, ids, streets and phones."""
    rng = random.Random(seed)

    def word():
        return "".join([*rng.choices("bcdfgklmnprst", k=3), rng.choice("aeiou"), *rng.choices("bdgkmnt", k=3)]).title()

    ids = iter(rng.sample([f"{n:05}{c}" for n in range(500) for c in "XKQ"], 40))
    role = {f"p{i}": f"p{i}-{next(ids)}" for i in range(6)}
    titles = [word() for _ in range(3)]

    def place(care):
        n = rng.randrange(1, 9999)
        return location(f"{word()} {word()}", f"{n} {word()} Ave", word(), "OH", f"{rng.randrange(10000, 99999)}", [care],
                        f"{word()} {word()}", f"(330) {rng.randrange(200, 999)}-{rng.randrange(1000, 9999)}")  # fmt: skip

    def phone():
        return f"(740) {rng.randrange(200, 999)}-{rng.randrange(1000, 9999)}"

    right, renamed, copied, sold, moved, absent, tied, mixed = (
        place(c) for c in (ASSISTED, NURSING, ASSISTED, NURSING, MEMORY, ASSISTED, NURSING, ASSISTED)
    )
    accounts, people, who = [], [], {}

    def add(label, record, **contacts):
        who[record["account_id"]] = label
        accounts.append(record)

    add("right", matching(right, next(ids)))
    add("renamed", matching(renamed, next(ids), name=f"{word()} {word()}"))
    people.append(contact(role["p0"], accounts[-1]["account_id"], renamed.admin, titles[0]))
    add("kept", matching(copied, next(ids)))
    add("copy", matching(copied, next(ids), RIVAL, name=word(), phone=phone()))
    people.append(contact(role["p1"], accounts[-1]["account_id"], f"{word()} {word()}", titles[1]))
    add("sold", matching(sold, next(ids), RIVAL, revenue=rng.randrange(1, 10**6), ar=rng.randrange(1, 10**5)))
    add("moved", matching(moved, next(ids), OTHER, revenue=rng.randrange(1, 10**6)))
    add("tie 1", matching(tied, next(ids), "", name=word(), phone=phone()))
    add("tie 2", matching(tied, next(ids), RIVAL, name=word(), phone=phone()))
    add("care 1", matching(mixed, next(ids)))
    add("care 2", matching(mixed, next(ids), RIVAL, name=word(), phone=phone(), care=CRM_CARE[MEMORY]))
    gone = place(ASSISTED)
    add("unlisted", matching(gone, next(ids)))
    locations = [right, renamed, copied, sold, moved, absent, tied, mixed]
    labels = ["right", "renamed", "copied", "sold", "moved", "absent", "tied", "mixed"]
    names = {loc.name: label for loc, label in zip(locations, labels, strict=True)}
    rng.shuffle(locations)
    rng.shuffle(accounts)
    rng.shuffle(people)
    return locations, accounts, people, who, names, rng.randrange(1, 9)


@pytest.mark.parametrize("seed", range(12))
def test_g01_the_same_evidence_gives_the_same_plan(tmp_path, seed):
    locations, accounts, people, who, names, per_page = neighborhood(seed)
    world = World(tmp_path, locations, accounts, people, per_page=per_page)
    world.run()
    proposals = [r.proposal for r in world.rows()]
    found = {
        (p.kind, who.get(p.account_id) or names[p.place["name"]], p.confidence, p.risk, bool(p.requires),
         who.get(p.changes.get("duplicate_of_account")), frozenset(who[o["account_id"]] for o in p.options))
        for p in proposals
    }  # fmt: skip
    none = frozenset()
    assert found == {
        ("update", "renamed", "medium", "medium", False, None, none),
        ("duplicate", "copy", "low", "high", False, "kept", none),
        ("chow_create", "sold", "high", "high", False, None, none),
        ("update", "moved", "high", "high", False, None, none),
        ("create", "absent", "high", "high", False, None, none),
        ("question", "tied", "low", "high", False, None, frozenset({"tie 1", "tie 2"})),
        ("question", "mixed", "low", "high", False, None, frozenset({"care 1", "care 2"})),
        ("review", "unlisted", "medium", "medium", False, None, none),
    }
    assert Counter(f["category"] for f in world.store.latest().plan["facilities"]) == {
        "correct": 2, "correction": 2, "new owner": 1, "missing": 1, "unresolved": 2,
    }  # fmt: skip


# G02: the balances as they are now decide, whoever the account belongs to


def one(tmp_path, *more, **fields):
    loc = location("Heron House", "4 Heron Rd", phone="(330) 555-0100")
    world = World(tmp_path, [loc], [matching(loc, "H1", RIVAL, **fields), *more])
    world.run()
    return world


@pytest.mark.parametrize("revenue,ar,kind", [
    (500, 50, "chow_create"), (0.01, 0.01, "chow_create"), (500, 0, "update"), (0, 50, "update"), (0, 0, "update"),
    (None, 0, "question"), (500, None, "question"), (None, None, "question"), ("500", "50", "question"),
    (float("nan"), 0, "question"), (500, -5, "question"), (True, True, "question"),
])  # fmt: skip
def test_g02_the_balances_decide_the_path(tmp_path, revenue, ar, kind):
    world = one(tmp_path, revenue=revenue, ar=ar)
    row = world.one(kind)
    assert len(world.rows()) == 1
    if kind == "question":
        assert row.proposal.options == [] and "both amounts" in row.proposal.reason
        with pytest.raises(NotAllowed):
            agree(world.store, world.crm, row.id)
        with pytest.raises(NotAllowed):
            choose(world.store, row.id, Choice("H1", [], "Sam", "It is fine"))
        assert world.crm.writes == []


STATES = {"both": (500, 50), "revenue": (500, 0), "unpaid": (0, 50), "neither": (0, 0), "missing": (None, None)}


@pytest.mark.parametrize("then", ["both", "revenue", "unpaid", "neither"])
@pytest.mark.parametrize("now", list(STATES))
def test_g02_a_stale_approval_never_does_something_else(tmp_path, then, now):
    world = one(tmp_path, revenue=STATES[then][0], ar=STATES[then][1])
    [row] = world.rows()
    world.crm.rows["H1"].update(lifetime_revenue=STATES[now][0], outstanding_ar=STATES[now][1])
    agree(world.store, world.crm, row.id)
    if then == now:
        assert world.store.get(row.id).status == "approved"
    else:
        assert world.crm.writes == [] and world.store.get(row.id).status == "failed"
        world.run()
        expected = {"both": "chow_create", "missing": "question"}.get(now, "update")
        assert world.one(expected)
    assert world.crm.rows["H1"]["parent_id"] == (RIVAL if now in ("both", "missing") or then != now else US)


# G03: any number of candidates, and the survivor follows the evidence


def group(tmp_path, size, best, *, evidence=True):
    loc = location("Finch House", "5 Finch St", phone="(330) 555-0100", admin="Ann Lee")
    accounts = [
        matching(loc, f"F{i}", [RIVAL, "", OTHER][i % 3], name=f"Finch {i}", phone=f"(740) 555-010{i}")
        for i in range(size)
    ]
    people = [contact("P", f"F{best}", "Ann Lee", "Manager")] if evidence else []
    if evidence:
        accounts[best]["phone"] = loc.phone
    world = World(tmp_path, [loc], accounts, people)
    world.run()
    return world


@pytest.mark.parametrize("size", [1, 2, 5])
def test_g03_the_survivor_follows_the_evidence(tmp_path, size):
    for best in range(size):
        folder = tmp_path / str(best)
        folder.mkdir()
        world = group(folder, size, best)
        others = {f"F{i}" for i in range(size)} - {f"F{best}"}
        assert world.open() == {("update", f"F{best}")} | {("duplicate", o) for o in others}
        first = world.one("update")
        for row in world.rows("pending"):
            if row.proposal.kind == "duplicate":
                assert row.proposal.changes["duplicate_of_account"] == f"F{best}"
                assert row.proposal.requires == first.proposal.fingerprint


@pytest.mark.parametrize("size", [2, 5])
def test_g03_without_evidence_a_person_decides(tmp_path, size):
    world = group(tmp_path, size, 0, evidence=False)
    assert world.open() == {("question", "Finch House")}
    assert len(world.one("question").proposal.options) == size


def test_g03_moving_the_evidence_moves_everything(tmp_path):
    world = group(tmp_path, 3, 0)
    before = {r.id for r in world.rows("pending")}
    world.crm.rows["F0"]["phone"], world.crm.rows["F2"]["phone"] = "(740) 555-0100", "(330) 555-0100"
    world.crm.people[0]["account_id"] = "F2"
    world.run()
    assert world.open() == {("update", "F2"), ("duplicate", "F0"), ("duplicate", "F1")}
    assert all(world.store.get(i).status == "superseded" for i in before)
    world.crm.rows["F2"]["phone"] = ""
    world.crm.people.clear()
    world.run()
    assert world.open() == {("question", "Finch House")}


def test_g03_conflicting_evidence_is_a_question(tmp_path):
    world = group(tmp_path, 2, 0)
    world.crm.rows["F1"].update(parent_id=US)
    world.run()
    assert world.open() == {("question", "Finch House")}


# G04: zero, one or several possible successors


def left(tmp_path, *successors, care="Assisted Living"):
    """An account under us that the website no longer lists, with money owed on it."""
    loc = location("Oak House", "1 Oak St", zip="44009")
    old = account("OLD", "Marsh House", US, "8 Marsh St", revenue=500, ar=50, care=care)
    world = World(tmp_path, [loc], [matching(loc, "K1"), old, *successors])
    world.run()
    return world


def successor(account_id, owner=RIVAL, **more):
    return account(account_id, f"Marsh {account_id}", owner, **{"street": "8 Marsh Street", **more})


@pytest.mark.parametrize("found,kind", [
    ([], "question"),
    ([successor("S1")], "chow_link"),
    ([successor("S1"), successor("S2", OTHER)], "question"),
    ([successor("S1", care="Memory Care")], "question"),
    ([successor("S1", care="")], "question"),
    ([successor("S1", status="Inactive")], "question"),
    ([successor("S1", duplicate_of_account="S9"), successor("S9", street="1 Else")], "question"),
    ([successor("S1", "")], "question"),
    ([successor("S1", "NOBODY")], "question"),
])  # fmt: skip
def test_g04_a_link_needs_exactly_one_valid_successor(tmp_path, found, kind):
    if found and found[0]["parent_id"] == "NOBODY":
        world = left(tmp_path)
        world.crm.rows["S1"] = {**found[0], "parent_name": "Nobody"}
        world.run()
    else:
        world = left(tmp_path, *found)
    row = world.one(kind)
    assert row.proposal.account_id == "OLD" and "create" not in {r.proposal.kind for r in world.rows()}
    if kind == "question":
        assert row.proposal.changes == {}, "nothing is written to an account the SOP protects, not even a status"


@pytest.mark.parametrize("answer,kind", [("S2", "chow_link"), ("", "question")])
def test_g04_a_reviewer_can_choose_between_successors(tmp_path, answer, kind):
    world = left(tmp_path, successor("S1"), successor("S2", OTHER))
    choose(world.store, world.one("question").id, Choice(answer, [], "Sam", "Checked the licence"))
    world.run()
    row = world.one(kind)
    if answer:
        agree(world.store, world.crm, row.id)
        assert world.crm.rows["OLD"]["chow_current_account"] == answer
        assert [w[1] for w in world.crm.writes] == ["OLD"]
    else:
        assert row.proposal.options == [] and world.crm.writes == []


@pytest.mark.parametrize("ours,expected", [
    ([], {("chow_create", "H1")}),
    ([{"account_id": "N1"}], {("chow_link", "H1")}),
    ([{"account_id": "N1"}, {"account_id": "N2"}], {("question", "Heron House")}),
    ([{"account_id": "N1", "status": "Inactive", "phone": ""}], {("question", "Heron House")}),
])  # fmt: skip
def test_g04_an_account_we_already_have_is_never_created_twice(tmp_path, ours, expected):
    loc = location("Heron House", "4 Heron Rd", phone="(330) 555-0100")
    more = [matching(loc, o.pop("account_id"), US, **o) for o in map(dict, ours)]
    world = one(tmp_path, *more, revenue=500, ar=50)
    assert world.open() == expected


def test_g04_an_account_billed_elsewhere_counts_as_possible_successor(tmp_path):
    world = one(tmp_path, account("N1", "Heron House", US, "PO Box 9", phone="330.555.0100"), revenue=500, ar=50)
    assert world.open() == {("question", "Heron House")}
    choose(world.store, world.one("question").id, Choice("N1", [], "Sam", "Same licence"))
    world.run()
    assert world.open() == {("chow_link", "H1")}


# G05: a string of days


def test_g05_days_of_growth_rebranding_loss_and_return(tmp_path):
    homes = [location(f"Home {i}", f"{i} Long Rd", zip=f"45{i:03}", phone=f"(330) 555-{i:04}") for i in range(1, 21)]
    world = World(tmp_path, homes, [matching(loc, f"D{i:02}") for i, loc in enumerate(homes, 1)])
    assert world.run()["new"] == 0

    # Growth: one more. Approved, and never asked again.
    world.locations.append(location("Home 21", "21 Long Rd", zip="45021", phone="(330) 555-0021"))
    assert world.run()["new"] == 1
    assert world.store.latest().plan["changes"]["new"] == ["Home 21"]
    decide_all(world)
    created = world.one("create", "approved").created_id
    assert world.run()["new"] == 0

    # A rebrand changes one name, and is declined.
    world.change("Home 3", name="Harbor Point")
    world.run()
    row = world.one("update")
    assert world.store.latest().plan["changes"]["changed"] == ["Harbor Point"]
    reject(world.store, row.id, "Sam", "Not official yet")
    for _ in range(3):
        assert world.run()["new"] == 0

    # Half the website goes missing: nothing is concluded from it.
    everything = list(world.locations)
    world.locations = everything[:9]
    world.run(total=len(everything))
    assert world.rows("pending") == [] and len(world.store.latest().plan["suspended"]) == 12
    world.run(total=9)  # even if the website agrees with itself, so big a drop is not believed
    assert world.rows("pending") == [] and not world.store.latest().complete
    world.locations = everything
    world.run()
    assert world.store.latest().complete and world.rows("pending") == []

    # One really disappears, is flagged, and later comes back.
    world.locations = [loc for loc in everything if loc.name != "Home 7"]
    world.run()
    assert world.store.latest().plan["changes"]["missing"] == ["Home 7"]
    agree(world.store, world.crm, world.one("review").id)
    assert world.crm.rows["D07"]["status"] == "Needs Review" and world.crm.rows["D07"]["parent_id"] == US
    assert world.run()["new"] == 0
    world.locations = everything
    world.run()
    assert world.store.latest().plan["changes"]["back"] == ["Home 7"]
    back = world.one("update")
    assert back.proposal.changes["status"] == "Active" and any("No longer listed" in w for w in back.proposal.warnings)
    agree(world.store, world.crm, back.id)

    # It leaves a second time. The same decision was made before, but this is a new event.
    world.locations = [loc for loc in everything if loc.name != "Home 7"]
    world.run()
    again = world.one("review")
    agree(world.store, world.crm, again.id)
    assert world.crm.rows["D07"]["status"] == "Needs Review"

    # Home 21 is sold with money owed, and bought back later: every step of its history stays.
    world.locations = [loc for loc in everything if loc.name not in ("Home 7", "Home 21")]
    world.crm.rows[created].update(lifetime_revenue=800, outstanding_ar=80)
    world.crm.rows["NEW OWNER"] = {
        **matching(everything[-1], "NEW OWNER", RIVAL, name="Rival 21", phone=""),
        "parent_name": "Rival Homes (Parent Account)",
    }
    world.run()
    agree(world.store, world.crm, world.one("chow_link").id)
    world.crm.rows["NEW OWNER"].update(lifetime_revenue=70, outstanding_ar=7)
    world.locations = [loc for loc in everything if loc.name != "Home 7"]
    world.run()
    decide_all(world)
    trail = [created]
    while following := world.crm.rows[trail[-1]]["chow_current_account"]:
        trail.append(following)
    assert trail[:2] == [created, "NEW OWNER"] and len(trail) == 3
    assert world.crm.rows[trail[-1]]["parent_id"] == US and world.crm.rows[trail[1]]["parent_id"] == RIVAL
    result = verify(world)
    assert result.exit_code() == OK, [f.text for f in result.findings]
    assert [w[0] for w in world.crm.writes].count("create") == 2


def test_g05_an_account_added_by_hand_is_noticed(tmp_path):
    loc = location("Heron House", "4 Heron Rd", phone="(330) 555-0100")
    world = World(tmp_path, [loc], [])
    world.run()
    world.crm.rows["HAND"] = {**matching(loc, "HAND"), "parent_name": "x"}
    world.run()
    assert world.store.latest().plan["changes"]["accounts_added"] == ["Heron House (HAND)"]
    assert world.rows("pending") == [], "the proposal to create it is no longer needed"


@pytest.mark.parametrize("trail,problem", [
    ({"T1": "T2", "T2": "T1"}, "circle"), ({"T1": "GONE"}, "does not exist"), ({"T1": "T2"}, ""),
])  # fmt: skip
def test_g05_a_returning_facility_follows_its_history(tmp_path, trail, problem):
    loc = location("Heron House", "4 Heron Rd", phone="(330) 555-0100")
    records = [
        matching(loc, "T1", chow_current_account=trail.get("T1", "")),
        account("T2", "Heron West", RIVAL, "1 Far Rd", chow_current_account=trail.get("T2", "")),
    ]
    world = World(tmp_path, [loc], records)
    world.run()
    row = world.one("question")
    assert problem in row.proposal.reason and row.proposal.allow_none
    assert [o["account_id"] for o in row.proposal.options] == ([] if problem else ["T2"])
    assert any(problem in f.text for f in verify(world).findings if f.kind == "link") == bool(problem)


# G06: labels, titles and formats nobody planned for


def test_g06_unknown_services_are_kept_and_never_mapped(tmp_path):
    new = location("Wren House", "1 Wren St", zip="44001", care=["Aquatic Therapy", MEMORY, ASSISTED])
    known = location("Lark House", "2 Lark St", zip="44002", care=["Aquatic Therapy"])
    world = World(tmp_path, [new, known], [matching(known, "L1", care="Skilled Nursing")])
    world.run()
    row = world.one("create")
    assert row.proposal.create["care_type"] == "Memory Care"
    assert "Aquatic Therapy" in row.proposal.create["note"] and ASSISTED in row.proposal.create["note"]
    assert any("not recognised: Aquatic Therapy" in w for w in row.proposal.warnings)
    assert any("may not be the main service" in w for w in row.proposal.warnings)
    assert world.open() == {("create", "Wren House")}, "an unknown label is no reason to doubt or change an account"


@pytest.mark.parametrize("site,crm,same", [
    ("(330) 555-0100", "330.555.0100", True), ("(330) 555-0100", "+1 330-555-0100", True),
    ("(330) 555-0100", "1 (330) 555-0100 ext. 12", True), ("(330) 555-0100 x5", "(330) 555-0100 x7", None),
    ("(330) 555-0100", "(330) 555-0101", False), ("", "", None), ("(330) 555-0100", "", None),
    ("555-0100", "555-0100", None), ("+44 20 7946 0958", "+44 20 7946 0958", None),
])  # fmt: skip
def test_g06_phone_formats(site, crm, same):
    from bellhaven.identity import same_phone

    assert same_phone(site, crm) is same


def test_g06_every_active_contact_is_kept_whatever_their_title(tmp_path):
    loc = location("Wren House", "1 Wren St", phone="(330) 555-0100", admin="Ann Lee")
    people = [
        contact("P1", "W1", "Bo Diaz"),
        contact("P2", "W1", "Ann Lee"),
        contact("P3", "W2", "Cy Dunn", "Lifestyle Lead"),
    ]
    world = World(
        tmp_path,
        [loc],
        [matching(loc, "W1", name="Wren Hse"), matching(loc, "W2", RIVAL, name="Old", phone="")],
        people,
    )
    world.run()
    rename = next(r.proposal for r in world.rows() if r.proposal.kind == "update")
    admins = next(e for e in rename.evidence if e["field"] == "Administrator")
    assert admins["crm"] == "Bo Diaz, Ann Lee" and admins["agrees"] is True
    assert any("Cy Dunn (Lifestyle Lead)" in w for w in world.one("duplicate").proposal.warnings)


def test_g06_a_missing_field_is_not_evidence(tmp_path):
    loc = location("Wren House", "1 Wren St")
    world = World(tmp_path, [loc], [])
    bare = {"account_id": "W1", "name": "Wren House", "parent_id": US, "billing_street": "1 Wren St", "billing_zip": "44001",
            "billing_city": None, "billing_state": None, "status": "Active", "parent_name": None}  # fmt: skip
    plan = build_plan([loc], [*world.crm.accounts(), bare], [])
    [p] = plan.proposals
    assert p.kind == "update" and set(p.changes) == {"billing_city", "billing_state", "note"}


# G07: the numbers hold at any size


@pytest.mark.parametrize("size,per_page", [(1, 5), (7, 3), (60, 16)])
def test_g07_totals_add_up_at_any_size(tmp_path, size, per_page):
    rng = random.Random(size)
    homes = [location(f"Home {i}", f"{i} Long Rd", zip=f"45{i:03}", phone=f"(330) 555-{i:04}") for i in range(size)]
    expected, accounts, owed = Counter(), [], 0
    for i, loc in enumerate(homes):
        kind = rng.choice(["correct", "correction", "new owner", "missing", "unresolved"]) if i else "new owner"
        expected[kind] += 1
        amount = rng.randrange(1, 9000)
        if kind == "correct":
            accounts.append(matching(loc, f"D{i}"))
        elif kind == "correction":
            accounts.append(matching(loc, f"D{i}", name=f"Old {i}"))
        elif kind == "new owner":
            accounts.append(matching(loc, f"D{i}", RIVAL, revenue=1, ar=amount))
            owed += amount
        elif kind == "unresolved":
            accounts += [matching(loc, f"D{i}{c}", name=f"{c} {i}", owner="", phone="") for c in "ab"]
    world = World(tmp_path, homes, accounts, per_page=per_page)
    world.run()
    s = summarize(world.store, 36)
    assert (
        Counter({k: v for k, v in s.categories.items() if v}) == expected
        and sum(s.categories.values()) == size == s.facilities
    )
    assert str(s.unpaid) == str(s.unpaid_in_review) == f"${owed:,}"
    assert s.total("pending") == size - expected["correct"]
    assert len(s.unowned) == expected["new owner"] + expected["missing"] + expected["unresolved"]
    assert len(s.report.verified) == expected["correct"]
    text = "\n".join(lines(s))
    assert f"website: {size} found" in text and share(expected["correct"], size) in text
    for row in world.rows("pending")[:3]:
        reject(world.store, row.id, "Sam", "Not now")
    after = summarize(world.store, 36)
    assert after.total("pending") + after.decided["rejected"] == size - expected["correct"]
    assert str(after.unpaid) == f"${owed:,}", "deciding does not change what is owed"


def test_g07_empty_failed_and_late(tmp_path):
    world = World(tmp_path, [], [])
    s = summarize(world.store, 36)
    assert s.snapshot is None and s.facilities == 0 and "Nothing has been compared" in "\n".join(lines(s))
    assert share(0, 0) == "N/A"
    with pytest.raises(Exception, match="lists no communities"):
        world.run()
    assert "last attempt failed" in summarize(world.store, 36).late
    world.locations = [location("Wren House", "1 Wren St")]
    world.run()
    assert summarize(world.store, 36).late == ""
    assert "hours ago" in summarize(world.store, 0).late
    world.locations = []
    with pytest.raises(Exception, match="lists no communities"):
        world.run()
    assert "comparison failed" in summarize(world.store, 36).late
    assert summarize(world.store, 36).facilities == 1, "the last good numbers stay, and say so"


def test_g07_every_decision_is_counted_once(tmp_path):
    world = one(tmp_path, revenue=500, ar=50)
    world.locations.append(location("Wren House", "1 Wren St", zip="44002"))
    world.run()
    defer(world.store, world.one("create").id, "Sam", "Later")
    s = summarize(world.store, 36)
    assert (s.total("pending"), s.total("deferred")) == (1, 1)
    world.crm.fail_next_update = True
    agree(world.store, world.crm, world.one("chow_create").id)
    world.run()
    s = summarize(world.store, 36)
    assert (s.total("pending"), s.total("partial"), str(s.unpaid_in_review)) == (0, 1, "$50")


def test_g07_billing_activity_is_not_a_result(tmp_path):
    world = one(tmp_path, revenue=500, ar=50)
    decide_all(world)
    world.crm.rows["H1"]["outstanding_ar"] = 20
    world.run()
    s = summarize(world.store, 36)
    [done] = s.transitions
    assert (done.unpaid, done.seen, str(s.unpaid_at_transition), str(s.unpaid)) == (50, True, "$50", "$20")
    result = verify(world)
    assert result.exit_code(strict=True) == OK and any("billing activity" in text for text in result.info)


def test_the_plan_is_the_same_for_a_location_whatever_else_is_listed():
    loc = location("Heron House", "4 Heron Rd", phone="(330) 555-0100")
    others = [
        replace(loc, slug=f"o{i}", name=f"Other {i}", street=f"{i} Other Rd", zip="45999", phone="") for i in range(5)
    ]
    accounts = [{**account(US, "x"), "name": "Bellhaven Senior Living (Parent Account)", "billing_street": ""},
                matching(loc, "H1", "", name="Heron")]  # fmt: skip
    alone = build_plan([loc], accounts, []).proposals[0]
    among = [p for p in build_plan([*others, loc], accounts, []).proposals if p.account_id == "H1"]
    assert [p.fingerprint for p in among] == [alone.fingerprint]
