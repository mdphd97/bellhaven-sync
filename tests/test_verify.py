import pytest
from builders import agree

from bellhaven.apply import choose, reject
from bellhaven.match import Choice, build_plan
from bellhaven.run import run
from bellhaven.store import Store
from bellhaven.verify import (
    EXCEPTIONS,
    OK,
    UNREADABLE,
    WAITING,
    WRONG,
    Finding,
    Report,
    check,
    show,
)

HARBORVIEW_ERIE = "Harborview Shores of Erie"


@pytest.fixture
def store(tmp_path, site, pages, crm):
    store = Store(tmp_path / "test.db")
    run(site(pages), crm, store)
    return store


@pytest.fixture
def finished(store, crm, site, pages):
    """Everything approved."""
    question = next(r for r in store.list() if r.proposal.kind == "question")
    choose(store, question.id, Choice(question.proposal.options[0]["account_id"], [], "Sam", "Checked by phone"))
    run(site(pages), crm, store)
    for row in store.list("pending"):
        agree(store, crm, row.id)
    return store


@pytest.fixture
def verify(reading, crm):
    def go(store, site=None):
        return check(site or reading, crm.accounts(), crm.contacts(), store)

    go.reading = reading
    return go


def texts(findings):
    return [f.text for f in findings]


@pytest.fixture
def named(crm):
    return lambda name: next(a for a in crm.rows.values() if a["name"] == name)


def test_everything_approved_passes(finished, verify):
    report = verify(finished)
    assert (report.workflow, report.quality, report.findings) == ("COMPLETE", "CLEAN", [])
    assert len(report.verified) == 35 and report.exit_code(strict=True) == OK
    # The PO box, and the phones and administrators the website has differently, are only mentioned.
    assert any("Ashtabula: billed at a PO box" in text for text in report.info)


def test_undecided_items_explain_the_differences_but_do_not_excuse_them(store, verify):
    report = verify(store)
    assert report.of("open") == [] and len(report.of("waiting")) >= 20 and len(report.unfinished) == 26
    assert (report.workflow, report.quality, report.exit_code()) == ("INCOMPLETE", "FAILED", WAITING)


def test_what_was_never_proposed_is_a_problem(tmp_path, verify):
    problems = texts(verify(Store(tmp_path / "empty.db")).of("open"))
    for expected in (
        "Bellhaven of Portsmouth: zip is 45626, the website says 45662",
        "Amberly Manor: no account in use",
        "Bellhaven of Coldwater (0016PVXH4B25HWR7QE): active under Bellhaven but not on the website",
    ):
        assert any(expected in p for p in problems), expected
    assert any("Kettering: 3 accounts in use" in p for p in problems)


def test_a_rejected_item_is_reported_as_a_choice(store, verify):
    zanesville = next(r for r in store.list("pending") if "Zanesville" in r.proposal.title)
    reject(store, zanesville.id, "Sam", "Not ours yet")
    [parent, name] = sorted(texts(verify(store).of("accepted")), reverse=True)
    assert "Zanesville: parent is not Bellhaven" in parent and "Zanesville: name is Cedar Trail" in name


def test_a_rejection_excuses_only_what_was_rejected(finished, crm, verify, named):
    """It used to excuse every difference on the same account."""
    portsmouth = named("Bellhaven of Portsmouth")
    portsmouth["billing_zip"] = "45626"
    finished.sync(build_plan(verify.reading.locations, crm.accounts(), crm.contacts()))
    [row] = [r for r in finished.list("approved") if r.drifted]
    assert finished.reopen(row.id, "Sam")
    reject(finished, row.id, "Sam", "The post office says otherwise")
    portsmouth["status"] = "Inactive"
    report = verify(finished)
    assert any("status is Inactive" in text for text in texts(report.of("open")))
    assert ["zip" in text for text in texts(report.of("accepted"))] == [True]


@pytest.mark.parametrize(
    "name,change,expected",
    [
        ("Bellhaven of Portsmouth", {"billing_zip": "45626"}, "zip is 45626"),
        ("Bellhaven of Saline", {"status": "Inactive"}, "status is Inactive"),
        ("Bellhaven of Saline", {"name": "Old Name"}, "name is Old Name"),
        ("Bellhaven of Saline", {"parent_id": ""}, "parent is not Bellhaven"),
        ("Bellhaven of Saline", {"billing_street": "1 Else Rd", "name": "Other"}, "no account in use"),
        (HARBORVIEW_ERIE, {"duplicate_of_account": ""}, "duplicate_of_account"),
        (HARBORVIEW_ERIE, {"duplicate_of_account": "GONE"}, "ends at GONE, which does not exist"),
        (HARBORVIEW_ERIE, {"status": "Active"}, "marked as a duplicate but still Active"),
    ],
)
def test_damage_after_approval_is_a_problem(finished, verify, named, name, change, expected):
    named(name).update(change)
    problems = texts(verify(finished).of("open"))
    assert any(expected in p for p in problems), problems


@pytest.mark.parametrize("field,value", [("name", "Changed"), ("status", "Inactive"), ("note", "Changed")])
def test_an_account_the_sop_protects_must_be_exactly_as_it_was(finished, crm, verify, field, value):
    old = next(r.proposal.account_id for r in finished.list() if r.proposal.kind == "chow_create")
    crm.rows[old][field] = value
    problems = texts(verify(finished).of("open"))
    assert any(old in p and field in p for p in problems), problems


def test_moving_an_account_the_sop_protects_is_a_problem(finished, crm, verify):
    old = next(r.proposal for r in finished.list() if r.proposal.kind == "chow_create")
    crm.rows[old.account_id]["parent_id"] = old.create["parent_id"]
    problems = texts(verify(finished).of("open"))
    assert any("SOP violation" in p and old.account_id in p for p in problems), problems


def test_payments_on_a_protected_account_are_not_a_problem(finished, crm, verify):
    old = next(r.proposal.account_id for r in finished.list() if r.proposal.kind == "chow_create")
    crm.rows[old]["outstanding_ar"] = 0
    assert verify(finished).findings == []


def test_a_po_box_is_not_a_problem(finished, verify, named):
    assert named("Bellhaven of Ashtabula")["billing_street"].startswith("PO Box")
    assert verify(finished).findings == []


def test_the_newest_decision_on_an_account_counts(finished, crm, reading, named, site, pages, verify):
    """Reactivated on one day, then flagged for review once the website dropped it."""
    from dataclasses import replace

    named("Bellhaven of Saline")["status"] = "Inactive"
    fewer = [loc for loc in reading.locations if loc.city != "Saline"]
    for listed in (reading.locations, fewer):
        finished.sync(build_plan(listed, crm.accounts(), crm.contacts()))
        [row] = finished.list("pending")
        agree(finished, crm, row.id)
    assert named("Bellhaven of Saline")["status"] == "Needs Review"
    assert verify(finished, replace(reading, locations=fewer)).findings == []


def test_an_account_moved_by_hand_against_the_sop_is_caught(store, verify, named):
    """Nobody approved anything here: the first run remembers which accounts were protected."""
    akron = named("Bellhaven Terrace of Akron")
    assert akron["lifetime_revenue"] and akron["outstanding_ar"]
    akron["parent_id"] = "001FJZYHR7MLFMNPLL"
    assert any(f.kind == "sop" and "Akron" in f.text for f in verify(store).of("open"))


def test_an_incomplete_website_reading_concludes_nothing(finished, reading, verify):
    from dataclasses import replace

    report = verify(finished, replace(reading, locations=reading.locations[:20], problems=["Half is missing."]))
    assert report.exit_code() == UNREADABLE and not any(f.kind == "unlisted" for f in report.findings)


WRONG_NAME = Finding("field", "x is wrong")


@pytest.mark.parametrize(
    "report,code,strict,text",
    [
        (Report(), OK, OK, "Data quality: CLEAN"),
        (Report([WRONG_NAME]), WRONG, WRONG, "x is wrong"),
        (Report([Finding("field", "x", state="waiting")], unfinished=["Move y"]), WAITING, WAITING, "Move y"),
        (Report(reconsider=["Rename z"]), WAITING, WAITING, "Rename z"),
        (Report([Finding("field", "Rename z", state="accepted")]), OK, EXCEPTIONS, "WITH EXCEPTIONS"),
        (Report([WRONG_NAME], unread=["Half is missing."]), UNREADABLE, UNREADABLE, "Half is missing."),
    ],
)
def test_exit_codes(capsys, report, code, strict, text):
    assert (show(report, False), show(report, True)) == (code, strict)
    assert text in capsys.readouterr().out


def test_renaming_the_old_owner_is_not_a_problem(finished, crm, verify):
    old = next(r.proposal.account_id for r in finished.list() if r.proposal.kind == "chow_create")
    crm.rows[old]["parent_name"] = "New Company Name (Parent Account)"
    assert verify(finished).findings == []
