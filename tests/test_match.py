from collections import Counter
from dataclasses import replace

import pytest

from bellhaven.identity import billing, norm_street
from bellhaven.match import Choice, MatchError, build_plan, whole_group_joined

BELLHAVEN = "0015QAPLGS3FVYEEEM"
SANDUSKY, MILLSTONE_SANDUSKY = "001SXSF4ELF0Z2LGDM", "0017JP8Z1UQ763BVK3"


@pytest.fixture
def run(locations, accounts, contacts):
    def go(accts=accounts, locs=locations, **more):
        plan = build_plan(locs, accts, contacts, **more)
        return plan.proposals, plan.clean

    return go


@pytest.fixture
def find(accounts):
    def go(name, parent=None):
        return next(a for a in accounts if a["name"] == name and (parent is None or parent in a["parent_name"]))

    return go


def for_account(proposals, account_id):
    return [p for p in proposals if p.account_id == account_id]


def fixes(proposal):
    return {k: v for k, v in proposal.changes.items() if k != "note"}


@pytest.mark.parametrize(
    "a,b",
    [
        ("4850 NW Sylvania Ave", "4850 Northwest Sylvania Avenue"),
        ("3313 Wilmington Pk", "3313 Wilmington Pike"),
        ("199 Barks Rd W", "199 Barks Road West"),
        ("45 St. Lawrence Dr.", "45 St Lawrence Drive"),
    ],
)
def test_norm_street_treats_abbreviations_as_equal(a, b):
    assert norm_street(a) == norm_street(b)


def test_norm_street_keeps_different_streets_apart():
    assert norm_street("100 N Main St") != norm_street("100 S Main St")


def test_snapshot_counts(run):
    proposals, clean = run()
    assert Counter(p.kind for p in proposals) == {
        "update": 11,
        "duplicate": 5,
        "create": 4,
        "chow_create": 2,
        "review": 2,
        "chow_link": 1,
        "question": 1,
    }
    assert len(clean) == 17


def test_no_account_gets_two_proposals(run):
    ids = [p.account_id for p in run()[0] if p.account_id]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize(
    "revenue,ar,expected",
    [
        (84000, 12400, True),
        (47000, 0, False),
        (0, 500, False),
        (0, 0, False),
        (1, 1, True),
    ],
)
def test_sop_needs_both_revenue_and_unpaid_ar(revenue, ar, expected):
    assert (billing({"lifetime_revenue": revenue, "outstanding_ar": ar}) == "protected") is expected


def test_reparents_directly_when_nothing_is_unpaid(run, find):
    [p] = for_account(run()[0], find("Bellhaven Crossings of Lima")["account_id"])
    assert (p.kind, fixes(p)) == ("update", {"parent_id": BELLHAVEN})


def test_sop_account_is_preserved_and_a_new_one_created(run, find):
    [p] = for_account(run()[0], find("Bellhaven of Tiffin")["account_id"])
    assert (p.kind, p.changes) == ("chow_create", {})
    assert p.create["parent_id"] == BELLHAVEN
    assert p.create["name"] == "Bellhaven of Tiffin"
    assert (p.create["billing_street"], p.create["billing_zip"]) == ("45 St Lawrence Dr", "44883")
    assert (p.create["care_type"], p.create["status"]) == ("Skilled Nursing", "Active")


def test_unpaid_ar_under_the_right_parent_is_left_alone(run, find):
    assert for_account(run()[0], find("Bellhaven Terrace of Akron")["account_id"]) == []


def test_lookalikes_are_never_touched(run, find):
    proposals, _ = run()
    for name in ("Amberly Manor", "Union Square Senior Living"):
        assert for_account(proposals, find(name)["account_id"]) == []


def test_new_account_mentions_its_lookalike(run):
    [p] = [p for p in run()[0] if p.kind == "create" and p.create["name"] == "Amberly Manor"]
    assert p.create["billing_city"] == "Hudson"
    assert any("Colorado Springs" in w for w in p.warnings)


def test_rename_and_reparent_are_one_proposal(run, find):
    [p] = for_account(run()[0], find("Cedar Trail of Zanesville")["account_id"])
    assert fixes(p) == {"parent_id": BELLHAVEN, "name": "Bellhaven of Zanesville"}


def test_zip_typo(run, find):
    [p] = for_account(run()[0], find("Bellhaven of Portsmouth")["account_id"])
    assert fixes(p) == {"billing_zip": "45662"}


def test_po_box_is_matched_but_not_overwritten(run, find):
    proposals, clean = run()
    ashtabula = find("Bellhaven of Ashtabula")["account_id"]
    assert for_account(proposals, ashtabula) == []
    assert ashtabula in [c["account_id"] for c in clean]


def test_another_street_may_be_a_billing_office_so_it_is_asked_about_separately(run, find):
    """It used to be corrected outright, but the website only knows the building's address."""
    find("Bellhaven of Ashtabula")["billing_street"] = "99 Old Rd"
    [p] = for_account(run()[0], find("Bellhaven of Ashtabula")["account_id"])
    assert (p.kind, fixes(p)) == ("address", {"billing_street": "3156 W Prospect Rd"}) and p.confirm


def test_owosso_keeps_the_copy_whose_phone_and_administrator_match(run):
    [p] = for_account(run()[0], "001QU150PM4Z15UA71")
    assert p.changes["duplicate_of_account"] == "001EGU7BMJ942ZTRE6"
    assert (p.changes["status"], p.confidence) == ("Inactive", "medium"), "same name, but another phone"


@pytest.fixture
def kettering(run, find):
    """The question about the three Kettering accounts, and what follows from choosing one of them."""
    question = next(p for p in run()[0] if p.kind == "question")

    def choose(name):
        choice = Choice(find(name)["account_id"], [], "Sam", "Checked by phone.")
        return run(choices={question.place["key"]: choice})[0]

    return question, choose


def test_kettering_is_one_question_with_all_three_accounts(kettering):
    """No owner and the lowest id used to decide this. Neither is evidence."""
    question, _ = kettering
    assert {o["name"] for o in question.options} == {
        "Kettering Nursing & Rehabilitation",
        "Kettering Senior Campus",
        "Kettering Care Centre",
    }
    assert not question.changes and "Kettering" in question.title


@pytest.mark.parametrize(
    "name", ["Kettering Nursing & Rehabilitation", "Kettering Senior Campus", "Kettering Care Centre"]
)
def test_whatever_follows_from_the_kettering_answer_stays_low_confidence(kettering, find, name):
    proposals = kettering[1](name)
    keep = find(name)["account_id"]
    [survivor] = for_account(proposals, keep)
    losers = [p for p in proposals if p.changes.get("duplicate_of_account") == keep]
    assert fixes(survivor) == {"parent_id": BELLHAVEN, "name": "Bellhaven of Kettering"}
    assert len(losers) == 2
    assert {p.confidence for p in [survivor, *losers]} == {"low"}


def test_sandusky_links_to_the_existing_new_owner_account_and_changes_nothing_else(run):
    [p] = for_account(run()[0], SANDUSKY)
    assert (p.kind, p.changes) == ("chow_link", {"chow_current_account": MILLSTONE_SANDUSKY})


def test_unlisted_accounts_go_to_review_and_keep_their_parent(run, find):
    [p] = for_account(run()[0], find("Bellhaven of Coldwater")["account_id"])
    assert p.kind == "review"
    assert set(p.changes) == {"status", "note"} and p.changes["status"] == "Needs Review"


def test_misparented_copy_with_unpaid_ar_is_linked_not_deactivated(run, find):
    loser = find("Harborview Shores of Erie")
    loser.update(lifetime_revenue=9000, outstanding_ar=100)
    [p] = for_account(run()[0], loser["account_id"])
    assert (p.kind, p.changes) == (
        "chow_link",
        {"chow_current_account": find("Bellhaven Shores of Erie")["account_id"]},
    )


def test_duplicate_with_unpaid_ar_warns_billing(run, accounts):
    loser = next(a for a in accounts if a["account_id"] == "001QU150PM4Z15UA71")
    loser["outstanding_ar"] = 700
    [p] = for_account(run()[0], loser["account_id"])
    assert p.kind == "duplicate" and any("$700" in w for w in p.warnings) and "$700" in p.confirm


def test_existing_notes_are_kept(run, find):
    find("Bellhaven of Coldwater")["note"] = "Call before visiting"
    [p] = for_account(run()[0], find("Bellhaven of Coldwater")["account_id"])
    assert p.changes["note"].startswith("Call before visiting\n")


def test_unknown_care_offering_leaves_care_type_blank_and_warns(run, locations):
    batavia = next(loc for loc in locations if loc.city == "Batavia")
    locs = [replace(batavia, care=("Hospice",))]
    [p] = [p for p in run(locs=locs)[0] if p.kind == "create"]
    assert p.create["care_type"] == "" and any("Hospice" in w for w in p.warnings)


@pytest.mark.parametrize("rename", ["Someone Else (Parent Account)", None])
def test_stops_unless_there_is_exactly_one_bellhaven_parent(run, accounts, rename):
    parent = next(a for a in accounts if a["account_id"] == BELLHAVEN)
    if rename:
        parent["name"] = rename
    else:
        accounts.append({**parent, "account_id": "001SECOND"})
    with pytest.raises(MatchError):
        run()


def test_every_proposal_explains_itself(run):
    for p in run()[0]:
        assert p.title and p.reason and p.evidence, p


def test_fingerprint_survives_rewording_but_not_a_different_change(run, find):
    [p] = for_account(run()[0], find("Bellhaven of Coldwater")["account_id"])
    reworded = replace(p, changes={"note": "other words", "status": "Needs Review"}, reason="x", confidence="low")
    different = replace(p, changes={**p.changes, "status": "Inactive"})
    assert reworded.fingerprint == p.fingerprint != different.fingerprint


def test_fingerprints_are_unique(run):
    proposals, _ = run()
    assert len({p.fingerprint for p in proposals}) == len(proposals)


def test_order_of_input_does_not_matter(run, locations, accounts):
    forward = {p.fingerprint for p in run()[0]}
    assert forward == {p.fingerprint for p in run(accounts[::-1], locations[::-1])[0]}


def test_reasons_are_specific(run, find, kettering):
    [findlay] = for_account(run()[0], find("Bellhaven Meadows of Findlay")["account_id"])
    assert "the CRM has no parent for it" in findlay.reason
    proposals = kettering[1]("Kettering Nursing & Rehabilitation")
    [survivor] = for_account(proposals, find("Kettering Nursing & Rehabilitation")["account_id"])
    assert "2 other accounts" in survivor.reason and "Sam chose this account" in survivor.basis


def test_po_box_spellings(run, find):
    for spelling in ("P.O. Box 517", "P O Box 517", "PO BOX 517"):
        find("Bellhaven of Ashtabula")["billing_street"] = spelling
        assert for_account(run()[0], find("Bellhaven of Ashtabula")["account_id"]) == []


def test_revenue_on_the_weaker_copy_is_a_question(run, accounts):
    """The active copy used to win outright. Revenue on the other one is a reason to keep that one instead."""
    inactive = next(a for a in accounts if a["account_id"] == "001QU150PM4Z15UA71")
    inactive.update(status="Inactive")
    assert [p.kind for p in for_account(run()[0], inactive["account_id"])] == ["duplicate"]
    inactive.update(lifetime_revenue=5000)
    assert for_account(run()[0], inactive["account_id"]) == []
    assert any(inactive["account_id"] in {o["account_id"] for o in p.options} for p in run()[0])


@pytest.mark.parametrize("status", ["Inactive", "Needs Review"])
def test_listed_facility_whose_account_is_not_active_is_reactivated(run, find, status):
    find("Bellhaven of Saline")["status"] = status
    [p] = for_account(run()[0], find("Bellhaven of Saline")["account_id"])
    assert (p.kind, fixes(p)) == ("update", {"status": "Active"})
    assert p.title.startswith("Reactivate")


def test_unlisted_account_is_not_linked_to_an_inactive_one(run, find):
    find("Millstone Care of Sandusky")["status"] = "Inactive"
    [p] = for_account(run()[0], SANDUSKY)
    assert p.kind == "review"


def test_two_possible_new_owners_are_a_question(run, find, accounts):
    """The first one in the list used to be proposed."""
    other = {**find("Millstone Care of Sandusky"), "account_id": "001ZZZ", "name": "Rival of Sandusky"}
    accounts.append(other)
    [p] = for_account(run()[0], SANDUSKY)
    assert p.kind == "question" and {o["name"] for o in p.options} == {
        "Millstone Care of Sandusky",
        "Rival of Sandusky",
    }


def test_duplicate_evidence_shows_the_kept_account_too(run):
    [p] = for_account(run()[0], "001QU150PM4Z15UA71")
    kept = {row["field"]: row["kept"] for row in p.evidence}
    assert kept["Phone"] == "(734) 503-1363" and kept["Administrator"] == "Gloria Lambert"
    assert kept["Revenue, unpaid AR"] == "$0 revenue, $0 unpaid"


def test_copies_of_an_account_that_still_has_to_move_say_so(run, find, kettering):
    proposals = kettering[1]("Kettering Nursing & Rehabilitation")
    [loser] = for_account(proposals, find("Kettering Care Centre")["account_id"])
    [survivor] = for_account(proposals, find("Kettering Nursing & Rehabilitation")["account_id"])
    assert any("has to be corrected first" in w for w in loser.warnings) and loser.requires == survivor.fingerprint
    [settled] = for_account(run()[0], "001QU150PM4Z15UA71")
    assert not settled.requires


def test_the_owosso_contact_is_named(run):
    [p] = for_account(run()[0], "001QU150PM4Z15UA71")
    assert any("Tricia Lindqvist (Admissions Director)" in w for w in p.warnings)


def test_blank_phones_are_not_a_match(run, find, locations):
    """The same name in the same town is still enough to ask before creating a second account."""
    ashtabula = next(loc for loc in locations if loc.city == "Ashtabula")
    find("Bellhaven of Ashtabula")["phone"] = ""
    [p] = [p for p in run(locs=[replace(ashtabula, phone="")])[0] if p.place["name"] == ashtabula.name]
    assert p.kind == "question" and p.options[0]["name"] == ashtabula.name


def test_former_administrators_do_not_count(run, contacts):
    gloria = next(c for c in contacts if c["name"] == "Gloria Lambert")
    gloria["is_active"] = False
    [p] = for_account(run()[0], "001QU150PM4Z15UA71")
    assert "administrator" not in p.reason


def test_first_recognised_care_offering_is_used(run, locations):
    batavia = next(loc for loc in locations if loc.city == "Batavia")
    [p] = [p for p in run(locs=[replace(batavia, care=("Hospice", "Assisted Living"))])[0] if p.kind == "create"]
    assert p.create["care_type"] == "Assisted Living" and "Hospice" in p.create["note"]


def test_a_correction_leaves_a_note_with_the_old_values(run, find):
    [p] = for_account(run()[0], find("Cedar Trail of Zanesville")["account_id"])
    owner = find("Cedar Trail of Zanesville")["parent_name"].replace(" (Parent Account)", "")
    assert p.changes["note"] == (
        f"Corrected to match the Bellhaven website. Before: parent {owner}; name Cedar Trail of Zanesville."
    )


def test_a_note_says_when_the_old_value_was_blank(run, find):
    [p] = for_account(run()[0], find("Bellhaven Meadows of Findlay")["account_id"])
    assert "Before: parent blank" in p.changes["note"]


def test_a_correction_keeps_the_existing_note(run, find):
    find("Bellhaven of Portsmouth")["note"] = "Call before visiting"
    [p] = for_account(run()[0], find("Bellhaven of Portsmouth")["account_id"])
    assert p.changes["note"].splitlines() == [
        "Call before visiting",
        f"Corrected to match the Bellhaven website. Before: zip {p.before['billing_zip']}.",
    ]


def test_accounts_the_sop_protects_get_no_note(run):
    protected = [p for p in run()[0] if p.kind.startswith("chow")]
    assert len(protected) == 3 and all("note" not in p.changes for p in protected)


def test_adding_the_note_does_not_reopen_past_decisions(run):
    for p in run()[0]:
        assert replace(p, changes=fixes(p)).fingerprint == p.fingerprint


def test_only_respelled_names_and_a_confirmed_zip_are_routine(run):
    assert {p.before["name"] for p in run()[0] if p.routine} == {
        "Bellhaven Rehab and Nursing of Grove City",
        "Arbors at Bellhaven Dayton",
        "Bellhaven Health Care Center of Ashland",
        "Bellhaven of Portsmouth",
    }


def test_confidence_says_what_agrees_and_what_does_not(run, find):
    [p] = for_account(run()[0], find("Sunny Acres Retirement Home")["account_id"])
    assert p.confidence == "medium" and "name and phone contradict" in p.basis and "administrator" in p.basis


@pytest.mark.parametrize(
    "text,whole",
    [
        ("In 2025 we welcomed the Rival Homes family of communities, and in 2026 select ones from Other Care.", True),
        ("We acquired the entire Rival Homes portfolio.", True),
        ("All of Rival Homes joined us this spring.", True),
        ("In 2026 we grew with select communities joining us from Rival Homes.", False),
        ("We welcomed several of the Rival Homes family of communities.", False),
        ("We welcomed Rival Homes to the Bellhaven family.", False),
        ("The Rival Homes family will join us next year.", False),
        ("Our Dayton community was acquired by the Rival Homes family.", False),
        ("We sold two buildings to the Rival Homes family.", False),
        ("We welcomed the Rival family of communities.", False),
    ],
)
def test_only_a_plain_statement_counts_as_the_whole_group(text, whole):
    assert whole_group_joined(text, "Rival Homes") is whole


def test_an_announced_takeover_supports_the_accounts_of_that_owner(run, find, reading):
    """It raises confidence and changes nothing else: not the action, the risk, or what can be approved in bulk."""
    before = {p.fingerprint: p for p in run()[0]}
    after = {p.fingerprint: p for p in run(news=reading.news)[0]}
    assert before.keys() == after.keys()
    raised = {after[f].before["name"] for f in after if after[f].confidence != before[f].confidence}
    assert raised == {
        "Bellhaven Crossings of Lima",
        "Harborview Nursing & Rehab of Port Clinton",
        "Harborview Shores of Erie",
        "Monroe Gardens Care Center",
    }
    for f, p in after.items():
        assert (p.kind, p.changes, p.create, p.risk, p.routine) == (
            before[f].kind, before[f].changes, before[f].create, before[f].risk, before[f].routine,
        )  # fmt: skip
        if p.before and p.before["name"] in raised:
            assert p.confidence == "high" and "Harborview Care Group joined" in p.basis
            assert "separate facility" not in p.basis and "support, not proof" in p.context[0]["scope"]


def test_select_communities_support_a_sale_without_raising_confidence(run, find, reading):
    [p] = for_account(run(news=reading.news)[0], find("Cedar Trail of Zanesville")["account_id"])
    assert p.confidence == "medium" and "supports a change of owner" in p.context[0]["scope"]


def test_an_announcement_that_names_both_owners_cannot_choose(kettering, run, reading):
    question = next(p for p in run(news=reading.news)[0] if p.kind == "question")
    assert question.fingerprint == kettering[0].fingerprint and "can't choose" in question.context[0]["scope"]


def test_an_announcement_that_names_the_facility_says_so(run, find, reading):
    [findlay] = for_account(run(news=reading.news)[0], find("Bellhaven Meadows of Findlay")["account_id"])
    assert findlay.context[0]["scope"] == "Names this facility."


def test_fingerprints_from_before_the_rules_were_rewritten_still_count(run):
    """These identify decisions in existing databases. If one changes, that decision is asked again."""
    import json
    from pathlib import Path

    saved = json.loads((Path(__file__).parent / "fixtures" / "fingerprints.json").read_text(encoding="utf-8"))
    now = {p.fingerprint for p in run()[0]}
    kettering = {"0016KTS1UAWBRXS09J", "001B7XZAA3AFALS9GP", "001WR41PYNWXCAE2X4"}
    assert {fp for fp, account_id in saved.items() if account_id not in kettering} <= now
