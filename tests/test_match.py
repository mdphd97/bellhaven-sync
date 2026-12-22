from collections import Counter
from dataclasses import replace

import pytest

from bellhaven.match import MatchError, build_proposals, needs_chow, norm_street

BELLHAVEN = "0015QAPLGS3FVYEEEM"
SANDUSKY, MILLSTONE_SANDUSKY = "001SXSF4ELF0Z2LGDM", "0017JP8Z1UQ763BVK3"


@pytest.fixture
def run(locations, accounts, contacts):
    def go(accts=accounts, locs=locations):
        return build_proposals(locs, accts, contacts)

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


@pytest.mark.parametrize("a,b", [
    ("4850 NW Sylvania Ave", "4850 Northwest Sylvania Avenue"),
    ("3313 Wilmington Pk", "3313 Wilmington Pike"),
    ("199 Barks Rd W", "199 Barks Road West"),
    ("45 St. Lawrence Dr.", "45 St Lawrence Drive"),
])
def test_norm_street_treats_abbreviations_as_equal(a, b):
    assert norm_street(a) == norm_street(b)


def test_norm_street_keeps_different_streets_apart():
    assert norm_street("100 N Main St") != norm_street("100 S Main St")


def test_snapshot_counts(run):
    proposals, clean = run()
    assert Counter(p.kind for p in proposals) == {
        "update": 12, "duplicate": 7, "create": 4, "chow_create": 2, "review": 2, "chow_link": 1,
    }
    assert len(clean) == 17


def test_no_account_gets_two_proposals(run):
    ids = [p.account_id for p in run()[0] if p.account_id]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("revenue,ar,expected", [
    (84000, 12400, True), (47000, 0, False), (0, 500, False), (0, 0, False), (1, 1, True),
])
def test_sop_needs_both_revenue_and_unpaid_ar(revenue, ar, expected):
    assert needs_chow({"lifetime_revenue": revenue, "outstanding_ar": ar}) is expected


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


def test_wrong_street_that_is_not_a_po_box_is_corrected(run, find):
    find("Bellhaven of Ashtabula")["billing_street"] = "99 Old Rd"
    [p] = for_account(run()[0], find("Bellhaven of Ashtabula")["account_id"])
    assert fixes(p) == {"billing_street": "3156 W Prospect Rd"}


def test_owosso_keeps_the_copy_whose_phone_and_administrator_match(run):
    [p] = for_account(run()[0], "001QU150PM4Z15UA71")
    assert p.changes["duplicate_of_account"] == "001EGU7BMJ942ZTRE6"
    assert (p.changes["status"], p.confidence) == ("Inactive", "high")


def test_kettering_survivor_is_flagged_low_confidence(run, find):
    proposals, _ = run()
    keep = find("Kettering Nursing & Rehabilitation")["account_id"]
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
    assert (p.kind, p.changes) == ("chow_link", {"chow_current_account": find("Bellhaven Shores of Erie")["account_id"]})


def test_duplicate_with_unpaid_ar_warns_billing(run, accounts):
    loser = next(a for a in accounts if a["account_id"] == "001QU150PM4Z15UA71")
    loser["outstanding_ar"] = 700
    [p] = for_account(run()[0], loser["account_id"])
    assert p.kind == "duplicate" and any("$700" in w for w in p.warnings)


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


def test_reasons_are_specific(run, find):
    proposals, _ = run()
    [findlay] = for_account(proposals, find("Bellhaven Meadows of Findlay")["account_id"])
    assert "the CRM has no parent for it" in findlay.reason
    keep = find("Kettering Nursing & Rehabilitation")["account_id"]
    [survivor] = for_account(proposals, keep)
    assert "2 other accounts" in survivor.reason
    losers = [p for p in proposals if p.changes.get("duplicate_of_account") == keep]
    assert all("it is the only one without a competing parent" in p.reason for p in losers)


def test_tie_between_equal_copies_says_so(run, find):
    find("Kettering Care Centre").update(parent_id="", parent_name="")
    proposals, _ = run()
    [loser] = for_account(proposals, find("Kettering Care Centre")["account_id"])
    assert "lowest id" in loser.reason


def test_po_box_spellings(run, find):
    for spelling in ("P.O. Box 517", "P O Box 517", "PO BOX 517"):
        find("Bellhaven of Ashtabula")["billing_street"] = spelling
        assert for_account(run()[0], find("Bellhaven of Ashtabula")["account_id"]) == []


def test_keeps_the_active_copy_even_if_the_inactive_one_has_revenue(run, accounts):
    inactive = next(a for a in accounts if a["account_id"] == "001QU150PM4Z15UA71")
    inactive.update(status="Inactive", lifetime_revenue=5000)
    [p] = for_account(run()[0], inactive["account_id"])
    assert p.kind == "duplicate"
    assert for_account(run()[0], "001EGU7BMJ942ZTRE6") == []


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


def test_two_possible_new_owners_lower_confidence(run, find, accounts):
    other = {**find("Millstone Care of Sandusky"), "account_id": "001ZZZ", "name": "Rival of Sandusky"}
    accounts.append(other)
    [p] = for_account(run()[0], SANDUSKY)
    assert p.confidence == "low" and any("Rival of Sandusky" in w for w in p.warnings)


def test_duplicate_evidence_shows_the_kept_account_too(run):
    [p] = for_account(run()[0], "001QU150PM4Z15UA71")
    kept = {row["field"]: row["kept"] for row in p.evidence}
    assert kept["Phone"] == "(734) 503-1363" and kept["Administrator"] == "Gloria Lambert"
    assert kept["Revenue, unpaid AR"] == "$0, $0"


def test_copies_of_an_account_that_still_has_to_move_say_so(run, find):
    [loser] = for_account(run()[0], find("Kettering Care Centre")["account_id"])
    assert any("still has to be moved to Bellhaven" in w for w in loser.warnings)
    [settled] = for_account(run()[0], "001QU150PM4Z15UA71")
    assert settled.warnings == []


def test_blank_phones_are_not_a_match(run, find, locations):
    ashtabula = next(loc for loc in locations if loc.city == "Ashtabula")
    find("Bellhaven of Ashtabula")["phone"] = ""
    assert [p.kind for p in run(locs=[replace(ashtabula, phone="")])[0] if p.create] == ["create"]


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
        "Call before visiting", f"Corrected to match the Bellhaven website. Before: zip {p.before['billing_zip']}."
    ]


def test_accounts_the_sop_protects_get_no_note(run):
    protected = [p for p in run()[0] if p.kind.startswith("chow")]
    assert len(protected) == 3 and all("note" not in p.changes for p in protected)


def test_adding_the_note_does_not_reopen_past_decisions(run):
    for p in run()[0]:
        assert replace(p, changes=fixes(p)).fingerprint == p.fingerprint
