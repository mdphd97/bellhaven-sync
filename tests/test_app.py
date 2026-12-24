import html as html_lib
import re
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from bellhaven import view
from bellhaven.app import create_app
from bellhaven.match import Plan
from bellhaven.run import run
from bellhaven.store import Store

SAME_SITE = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def store(tmp_path, site, pages, crm):
    store = Store(tmp_path / "test.db")
    run(site(pages), crm, store)
    return store


@pytest.fixture
def anonymous(store, crm, site, pages):
    app = create_app(store, crm, "https://site.test/crm/secret-token/accounts", site(pages))
    client = TestClient(app, base_url="http://localhost", follow_redirects=False)
    client.store = store
    return client


@pytest.fixture
def web(anonymous):
    anonymous.post("/reviewer", data={"name": "Ana Ruiz"}, headers=SAME_SITE)
    return anonymous


@pytest.fixture
def item(store):
    return lambda text: next(r for r in store.list() if text in r.proposal.title)


def text(page):
    return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", page)))


def detail(web, row_id, **params):
    page = web.get("/", params={"id": row_id, **params}).text
    return re.search(r'<article id="detail".*?</article>', page, re.DOTALL)[0]


def listed(page):
    return [int(i) for i in re.findall(r'data-item="(\d+)"', page)]


def post(web, path, **data):
    """Submit what the page's own form would: the name shown, and the version of each item shown."""
    data.setdefault("acting_as", unquote(web.cookies.get("reviewer", "")))
    shown = {r.id: r.version for r in web.store.list()}
    if item := re.match(r"/proposals/(\d+)/", path):
        data.setdefault("version", shown.get(int(item[1]), "0"))
    if path.endswith("/approve"):
        data = {"confirmed": "true", "reason": "Checked by phone", **data}
    if "ids" in data:
        data["items"] = [f"{i}:{shown.get(i, '0')}" for i in data.pop("ids")]
    return web.post(path, data=data, headers=SAME_SITE)


def follow(web, response):
    assert response.status_code == 303, response.text
    return web.get(response.headers["location"]).text


# --- the queue and one record


def test_queue_lists_every_waiting_proposal_and_opens_the_first(web, store):
    page = web.get("/").text
    assert sorted(listed(page)) == [r.id for r in store.list("pending")]
    assert 'aria-current="true"' in page and '<article id="detail"' in page


def test_record_shows_corrections_marked_on_the_crm_value(web, item):
    page = detail(web, item("Lima").id)
    assert re.search(r"<del>.*?Harborview Care Group.*?</del>", page, re.DOTALL)
    assert re.search(r"<ins>.*?Bellhaven Senior Living.*?</ins>", page, re.DOTALL)
    for expected in (
        "3115 N Cole St",
        "$47,000",
        "$0",
        "Matches",
        "Corrected",
        "Medium confidence",
        "phone and administrator contradict",
    ):
        assert expected in text(page), expected


def test_zip_is_corrected_inside_the_address_line(web, item):
    page = text(detail(web, item("Portsmouth").id))
    assert "Portsmouth, OH 45626" in page and "Portsmouth, OH 45662" in page


def test_differences_that_are_not_corrected_say_so(web, item):
    assert "Differs, left as it is" in text(detail(web, item("Lima").id))


def test_sop_record_keeps_the_old_account_and_shows_the_new_one(web, item):
    page = text(detail(web, item("Tiffin").id))
    for expected in (
        "Billing SOP applies",
        "$12,400",
        "Nothing else on the old account changes",
        "New account",
        "44883",
    ):
        assert expected in page, expected
    assert "<del>" not in detail(web, item("Tiffin").id)


def test_duplicate_shows_the_kept_account(web, store):
    row = next(r for r in store.list() if r.proposal.account_id == "001QU150PM4Z15UA71")
    page = text(detail(web, row.id))
    assert "Kept account" in page and "Gloria Lambert" in page and "Inactive" in page


def test_warnings_are_shown(web, item):
    assert "Colorado Springs" in detail(web, item("Amberly Manor").id)


def test_every_record_opens(web, store):
    for row in store.list():
        assert web.get(f"/?id={row.id}").status_code == 200


def test_status_views(web):
    assert listed(web.get("/?status=approved").text) == []
    assert web.get("/?status=nonsense").status_code == 422


def test_empty_queue_says_so(web, store):
    store.sync(Plan([]))
    assert "Nothing is waiting" in web.get("/").text


# --- deciding


def test_approve_writes_and_moves_to_the_next_item(web, crm, store, item):
    row = item("Portsmouth")
    order = listed(web.get("/").text)
    page = follow(web, post(web, f"/proposals/{row.id}/approve"))
    assert crm.get(row.proposal.account_id)["billing_zip"] == "45662"
    assert "Approved" in page and "Saved to the CRM" in page
    assert len(listed(page)) == 25
    following = order[order.index(row.id) + 1]
    assert re.search(rf'data-item="{following}"[^>]*aria-current="true"', page)


def test_reject_saves_the_reason_and_writes_nothing(web, crm, store, item):
    row = item("Coldwater")
    post(web, f"/proposals/{row.id}/reject", reason="Still ours")
    assert (store.get(row.id).status, store.get(row.id).result) == ("rejected", "Still ours")
    assert crm.writes == []
    assert "Still ours" in detail(web, row.id, status="rejected")


def test_failed_approval_is_reported_and_can_be_retried(web, crm, item):
    row = item("Portsmouth")
    crm.fail_next_update = True
    assert "Could not reach the CRM" in follow(web, post(web, f"/proposals/{row.id}/approve"))
    # The CRM never answered, so it may have been saved. That can be finished, but not rejected.
    page = detail(web, row.id, status="partial")
    assert "Check and finish saving" in page and "/reject" not in page
    post(web, f"/proposals/{row.id}/approve", status="partial")
    assert crm.get(row.proposal.account_id)["billing_zip"] == "45662"


def test_deciding_twice_explains_itself(web, crm, item):
    row = item("Portsmouth")
    post(web, f"/proposals/{row.id}/approve")
    assert "already decided" in follow(web, post(web, f"/proposals/{row.id}/approve"))
    assert len(crm.writes) == 1


def test_acting_on_an_item_that_is_no_longer_needed_says_so(web, store, item):
    row = item("Portsmouth")
    store.sync(Plan([]))
    page = follow(web, post(web, f"/proposals/{row.id}/approve"))
    assert "already decided" not in page and "Nothing was changed" in page


def test_unexpected_error_returns_to_the_queue_with_a_message(web, crm, item):
    crm.get = lambda account_id: 1 / 0
    assert "Unexpected error" in follow(web, post(web, f"/proposals/{item('Portsmouth').id}/approve"))


def test_waiting_item_keeps_showing_its_last_failure(web, store, item, crm, site, pages):
    row = item("Portsmouth")
    store.finish(row.id, "failed", "Check the CRM first", actor="Sam")
    run(site(pages), crm, store)
    assert "Check the CRM first" in detail(web, row.id)


def test_unknown_proposal_is_404(web):
    for action in ("approve", "reject", "defer", "choose", "reopen"):
        assert post(web, f"/proposals/999/{action}").status_code == 404


def test_undo_a_rejection(web, store, item):
    row = item("Coldwater")
    post(web, f"/proposals/{row.id}/reject", reason="Not now")
    assert "Move back to waiting" in detail(web, row.id, status="rejected")
    page = follow(web, post(web, f"/proposals/{row.id}/reopen", status="rejected"))
    assert store.get(row.id).status == "pending" and "waiting again" in page
    assert store.log()[0].actor == "Ana Ruiz"


def test_an_approval_cannot_be_undone(web, store, item):
    row = item("Portsmouth")
    post(web, f"/proposals/{row.id}/approve")
    assert "Move back to waiting" not in detail(web, row.id, status="approved")
    assert "Nothing was changed" in follow(web, post(web, f"/proposals/{row.id}/reopen"))
    assert store.get(row.id).status == "approved"


# --- who is reviewing


def test_asks_for_a_name_before_anything_can_be_decided(anonymous, store, crm, item):
    page = anonymous.get("/").text
    assert "Your name" in page and "Approve and save to CRM" not in page and "routine" not in page
    row = item("Portsmouth")
    for path in (f"/proposals/{row.id}/approve", f"/proposals/{row.id}/reject", f"/proposals/{row.id}/reopen"):
        assert "Enter your name" in follow(anonymous, post(anonymous, path))
    assert "Enter your name" in follow(anonymous, post(anonymous, "/proposals/approve-all", ids=[row.id]))
    assert crm.writes == [] and store.get(row.id).status == "pending"


def test_decisions_carry_the_name(web, store, item):
    assert "Ana Ruiz" in web.get("/").text
    post(web, f"/proposals/{item('Portsmouth').id}/approve")
    assert store.log()[0].actor == "Ana Ruiz"


def test_name_can_be_changed_and_may_have_accents(web, store, item):
    post(web, "/reviewer", name="  José   Núñez ")
    assert "José Núñez" in web.get("/").text
    post(web, f"/proposals/{item('Coldwater').id}/reject", reason="Not now")
    assert store.log()[0].actor == "José Núñez"


@pytest.mark.parametrize("name", ["", "   ", "x" * 61, "Daily run", "daily RUN", "a\x00b"])
def test_unusable_names_are_refused(anonymous, name):
    response = post(anonymous, "/reviewer", name=name)
    assert "set-cookie" not in response.headers and response.status_code in (303, 422)


def test_a_tampered_name_cookie_is_ignored(anonymous, crm, item):
    anonymous.cookies.set("reviewer", "Daily%20run")
    post(anonymous, f"/proposals/{item('Portsmouth').id}/approve")
    assert crm.writes == []


def test_name_returns_to_the_same_item(anonymous, item):
    row = item("Lima")
    response = post(anonymous, "/reviewer", name="Ana", id=row.id)
    assert f"id={row.id}" in response.headers["location"]
    assert (
        "httponly" in response.headers["set-cookie"].lower()
        and "samesite=strict" in response.headers["set-cookie"].lower()
    )


# --- search


@pytest.mark.parametrize(
    "query", ["tiffin", "45 st lawrence", "44883", "cedar tiffin", "001U6RW32TY0WSXZZB", "45 Saint", "  TIFFIN  "]
)
def test_search_finds_a_facility_by_any_detail(web, item, query):
    found = listed(web.get("/", params={"q": query}).text)
    assert (item("Tiffin").id in found) is (query != "45 Saint")


def test_search_understands_street_abbreviations(web, item):
    assert listed(web.get("/", params={"q": "8060 Willow Creek Lane"}).text) == [item("Sunny Acres").id]
    assert listed(web.get("/", params={"q": "8060 willow creek ln"}).text) == [item("Sunny Acres").id]


def test_search_covers_every_status(web, item):
    row = item("Coldwater")
    post(web, f"/proposals/{row.id}/reject", reason="Not now")
    page = web.get("/", params={"q": "coldwater"}).text
    assert listed(page) == [row.id] and "Rejected" in text(page)


def test_search_finds_facilities_that_need_nothing(web):
    page = text(web.get("/", params={"q": "akron"}).text)
    assert "Bellhaven Terrace of Akron" in page and "Already correct, no change needed" in page


def test_search_without_results_says_what_was_searched(web):
    page = text(web.get("/", params={"q": "zzz"}).text)
    assert "No facility matches" in page and "zzz" in page


def test_search_text_is_escaped(web):
    assert "<b>x</b>" not in web.get("/", params={"q": '"><b>x</b>'}).text


def test_deciding_keeps_the_search(web, item):
    response = post(web, f"/proposals/{item('Tiffin').id}/approve", q="cedar")
    assert "q=cedar" in response.headers["location"]


# --- approve all


def forms(page):
    found = re.findall(r'<form[^>]*action="/proposals/approve-all".*?</form>', page, re.DOTALL)
    return [[int(i) for i in re.findall(r'name="items" value="(\d+):[0-9a-f]+"', form)] for form in found]


def kinds(store, ids):
    return {store.get(i).proposal.kind for i in ids}


def test_only_routine_fixes_can_be_approved_together(web, store):
    """It used to offer everything that wasn't low confidence, including new accounts and moves."""
    [items] = forms(web.get("/").text)
    assert {store.get(i).proposal.before["name"] for i in items} == {
        "Bellhaven Rehab and Nursing of Grove City", "Bellhaven of Portsmouth",
    }  # fmt: skip


def test_approve_all_says_how_many_are_left_out(web, store, crm):
    before = web.get("/").text
    assert "Approve 2 routine fixes" in text(before) and "24 items are left out" in text(before)
    assert "Approved 2" in follow(web, post(web, "/proposals/approve-all", ids=forms(before)[0]))
    assert len(store.list("pending")) == 24 and len(crm.writes) == 2


@pytest.mark.parametrize("title", [
    "Move Bellhaven Crossings of Lima", "Create Bellhaven of Batavia", "Bellhaven of Tiffin", "Sandusky", "Owosso",
    "Flag Bellhaven of Coldwater", "Kettering", "Riverbend", "Sycamore", "Arbors",
])  # fmt: skip
def test_approve_all_refuses_anything_else_even_if_asked(web, store, crm, item, title):
    row = item(title)
    page = text(follow(web, post(web, "/proposals/approve-all", ids=[row.id])))
    assert store.get(row.id).status == "pending" and crm.writes == [] and "1 was skipped" in page


def test_approve_all_leaves_out_what_failed_before(web, store, crm, item, site, pages):
    row = item("Portsmouth")
    store.finish(row.id, "failed", "Check the CRM first", actor="Sam")
    run(site(pages), crm, store)
    post(web, "/proposals/approve-all", ids=[row.id])
    assert store.get(row.id).status == "pending" and crm.writes == []


def test_approve_all_in_a_search_covers_only_the_results(web, store):
    [ids] = forms(web.get("/", params={"q": "portsmouth"}).text)
    assert [store.get(i).proposal.before["billing_city"] for i in ids] == ["Portsmouth"]


def test_approve_all_stops_at_the_first_failure(web, store, crm):
    [ids] = forms(web.get("/").text)
    crm.fail_next_update = True
    page = text(follow(web, post(web, "/proposals/approve-all", ids=ids)))
    assert "Approved 0" in page and "1 was not tried" in page and "Could not reach the CRM" in page
    assert (len(store.list("partial")), len(store.list("pending")), crm.writes) == (1, 25, [])


def test_approve_all_skips_items_decided_in_another_tab(web, store, crm):
    [ids] = forms(web.get("/").text)
    store.finish(ids[0], "rejected", actor="Sam")
    post(web, "/proposals/approve-all", ids=[*ids, 999])
    assert store.get(ids[0]).status == "rejected" and {store.get(i).status for i in ids[1:]} == {"approved"}


def test_approve_all_is_not_offered_for_decided_items(web, item):
    post(web, f"/proposals/{item('Portsmouth').id}/approve")
    assert forms(web.get("/?status=approved").text) == []


# --- the log page


def test_log_shows_who_changed_what(web, item):
    post(web, f"/proposals/{item('Portsmouth').id}/approve")
    post(web, f"/proposals/{item('Coldwater').id}/reject", reason="Still ours")
    page = web.get("/log").text
    assert re.search(r"<del>.*?45626.*?</del>.*?<ins>.*?45662.*?</ins>", page, re.DOTALL)
    for expected in ("Ana Ruiz", "Approved", "Rejected", "Still ours", "Daily run", "26 new"):
        assert expected in text(page), expected


def test_log_filters_by_person_and_date(web, item):
    post(web, f"/proposals/{item('Portsmouth').id}/approve")
    assert "26 new" not in web.get("/log", params={"who": "Ana Ruiz"}).text
    assert "Portsmouth" not in web.get("/log", params={"who": "Daily run"}).text
    assert "Portsmouth" in web.get("/log", params={"since": "2020-01-01", "until": "2099-01-01"}).text
    empty = web.get("/log", params={"since": "2020-01-01", "until": "2020-01-02"}).text
    assert "Portsmouth" not in empty and "No entries" in empty


def test_log_accepts_blank_filters_from_the_form(web):
    assert web.get("/log?since=&until=&who=").status_code == 200
    assert web.get("/log?since=yesterday").status_code == 422


def test_log_links_to_a_created_account(web, crm, item):
    post(web, f"/proposals/{item('Batavia').id}/approve")
    created = next(a for a in crm.accounts() if a["billing_city"] == "Batavia")
    assert f'href="/crm/{created["account_id"]}"' in web.get("/log").text


# --- safety


@pytest.mark.parametrize("path", ["/proposals/1/approve", "/proposals/1/reopen", "/proposals/approve-all", "/reviewer"])
@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {"Origin": "https://evil.test"}, {},
])  # fmt: skip
def test_blocks_posts_from_other_sites(web, crm, path, headers):
    response = web.post(path, data={"ids": [1], "name": "X"}, headers=headers)
    assert response.status_code == 403 and "content-security-policy" in response.headers
    assert crm.writes == []


def test_allows_same_origin_post_from_browsers_without_fetch_metadata(web, item):
    row = item("Portsmouth")
    form = {"acting_as": "Ana Ruiz", "version": row.version}
    response = web.post(f"/proposals/{row.id}/approve", data=form, headers={"Origin": "http://localhost"})
    assert response.status_code == 303


def test_rejects_unknown_host_names(web):
    assert web.get("/", headers={"Host": "evil.test"}).status_code == 400


def test_scraped_text_is_escaped_everywhere(web, store, item):
    row = item("Batavia")
    row.proposal.title = row.proposal.create["name"] = "<script>alert(1)</script>"
    store.sync(Plan([row.proposal]))
    pages = web.get(f"/?id={row.id}").text
    post(web, f"/proposals/{row.id}/reject", reason="<script>alert(2)</script>")
    pages += web.get("/log").text
    assert "<script>alert" not in pages and "&lt;script&gt;alert(1)" in pages and "&lt;script&gt;alert(2)" in pages


def test_token_is_never_in_a_page_but_the_crm_link_works(web, item):
    row = item("Portsmouth")
    account_id = row.proposal.account_id
    page = web.get(f"/?id={row.id}").text + web.get("/log").text
    assert "secret-token" not in page and f'href="/crm/{account_id}"' in page
    response = web.get(f"/crm/{account_id}")
    assert response.headers["location"] == f"https://site.test/crm/secret-token/accounts/{account_id}"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert web.get("/crm/..%2Fx").status_code in (404, 422)


def test_security_headers(web):
    policy = web.get("/").headers["content-security-policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy


# --- found in review


def refresh(store, row, **create):
    """What a daily run does when the website changed under an open page."""
    row.proposal.create.update(create)
    store.sync(Plan([row.proposal]))


def test_approving_an_item_that_changed_since_it_was_shown_is_refused(web, store, crm, item):
    row = item("Batavia")
    refresh(store, item("Batavia"), name="Totally Different Name")
    page = text(follow(web, post(web, f"/proposals/{row.id}/approve", version=row.version)))
    assert "changed while you had it open" in page and "Totally Different Name" in page
    assert crm.writes == [] and store.get(row.id).status == "pending"
    follow(web, post(web, f"/proposals/{row.id}/approve"))
    assert store.get(row.id).status == "approved"


def test_approve_all_skips_items_that_changed_since_they_were_shown(web, store, crm, item):
    row = item("Portsmouth")
    newer = item("Portsmouth")
    newer.proposal.before["phone"] = "(330) 431-0000"
    store.sync(Plan([newer.proposal]))
    page = text(follow(web, post(web, "/proposals/approve-all", items=[f"{row.id}:{row.version}"])))
    assert crm.writes == [] and "Approved 0" in page and "1 was skipped" in page


def test_a_decision_is_refused_if_the_name_changed_in_another_tab(web, store, crm, item):
    row = item("Portsmouth")
    post(web, "/reviewer", name="Bo Lind")
    page = text(follow(web, post(web, f"/proposals/{row.id}/approve", acting_as="Ana Ruiz")))
    assert "now reviewing as Bo Lind" in page and crm.writes == []
    page = text(follow(web, post(web, "/proposals/approve-all", ids=[row.id], acting_as="Ana Ruiz")))
    assert "now reviewing as Bo Lind" in page and crm.writes == []


def test_page_forms_carry_the_name_and_version(web, item):
    row = item("Portsmouth")
    page = detail(web, row.id)
    assert (
        page.count('name="acting_as" value="Ana Ruiz"') == 2
        and page.count(f'name="version" value="{row.version}"') == 2
    )


def test_left_out_count_ignores_decided_items(web, item):
    for name in ("Lima", "Tiffin"):
        post(web, f"/proposals/{item(name).id}/approve")
    assert "22 items are left out" in text(web.get("/").text)


@pytest.mark.parametrize("query", ["Maplewood, OH", "210 Orchard Ln.", "Maplewood, OH 44280", "(614) 250-9447"])
def test_search_accepts_ordinary_punctuation(web, query):
    page = web.get("/", params={"q": query}).text
    assert "Bellhaven of Maplewood" in text(page) or query.startswith("(")


def test_search_for_only_punctuation_finds_nothing(web):
    assert listed(web.get("/", params={"q": "..."}).text) == []


def test_next_item_in_a_search_is_one_that_still_needs_a_decision(web, item):
    post(web, f"/proposals/{item('Lima').id}/approve")
    order = [i for i in listed(web.get("/", params={"q": "bellhaven"}).text)]
    before_lima = order[order.index(item("Lima").id) - 1]
    response = post(web, f"/proposals/{before_lima}/reject", q="bellhaven", reason="Not now")
    assert f"id={order[order.index(item('Lima').id) + 1]}" in response.headers["location"]


def test_a_new_account_can_be_found_by_its_id(web, crm, item):
    row = item("Batavia")
    post(web, f"/proposals/{row.id}/approve")
    created = next(a for a in crm.accounts() if a["billing_city"] == "Batavia")
    assert listed(web.get("/", params={"q": created["account_id"]}).text) == [row.id]


def test_second_click_while_saving_is_explained(web, store, item):
    row = item("Portsmouth")
    store.claim(row.id, "Ana Ruiz")
    page = text(follow(web, post(web, f"/proposals/{row.id}/approve")))
    assert "is being saved" in page and "not a rejected item" not in page


def test_log_shows_the_link_written_on_the_old_account(web, store, crm, item):
    row = item("Tiffin")
    post(web, f"/proposals/{row.id}/approve")
    new_id = crm.get(row.proposal.account_id)["chow_current_account"]
    page = web.get("/log").text
    assert re.search(rf"Current account on the old account.*?<ins>.*?{new_id}.*?</ins>", page, re.DOTALL)


def test_undoing_a_rejection_that_no_longer_applies_does_not_make_it_waiting(web, store, item):
    row = item("Batavia")
    post(web, f"/proposals/{row.id}/reject", reason="Not now")
    store.sync(Plan([]))
    page = text(follow(web, post(web, f"/proposals/{row.id}/reopen", status="rejected")))
    assert store.get(row.id).status == "superseded" and "no longer needed" in page


def test_skip_link_goes_to_something_visible_on_small_screens(web, item):
    assert 'class="skip" href="#list"' in web.get("/").text
    assert 'class="skip" href="#main"' in web.get(f"/?id={item('Lima').id}").text


def test_only_one_review_page_can_run_per_database(tmp_path):
    from bellhaven.app import only_instance

    first = only_instance(tmp_path / "x.db")
    with pytest.raises(SystemExit, match="already running"):
        only_instance(tmp_path / "x.db")
    first.close()
    only_instance(tmp_path / "x.db").close()


@pytest.mark.parametrize("name,expected", [
    ("Portsmouth", ["Field", "Website", "CRM", "Result"]),
    ("Tiffin", ["Field", "Website", "CRM", "Result"]),
    ("Coldwater", ["Field", "Website", "CRM", "Result"]),
    ("Shores of Erie", ["Field", "Website", "Kept account", "This account", "Result"]),
    ("Sandusky", ["Field", "Millstone Care of Sandusky", "CRM", "Result"]),
])  # fmt: skip
def test_the_truth_is_on_the_left_and_the_crm_with_its_changes_on_the_right(web, store, item, name, expected):
    page = detail(web, item(name).id)
    table = re.search(r'<table class="sheet">.*?</table>', page, re.DOTALL)[0]
    assert [text(h).strip() for h in re.findall(r'<th scope="col">(.*?)</th>', table)] == expected
    for row in re.findall(r"<tr class=.*?</tr>", table, re.DOTALL):
        cells = re.findall(r"<td.*?</td>", row, re.DOTALL)
        assert len(cells) == len(expected) - 1
        assert not any("<ins>" in cell for cell in cells[:-2])


def test_the_list_names_the_fields_being_corrected_but_not_the_note(item):
    assert view.gist(item("Portsmouth").proposal) == "Zip"


# --- questions, deferrals and reasons


@pytest.fixture
def kettering(item):
    return item("Kettering")


def answer(web, row, name, **data):
    chosen = next((o["account_id"] for o in row.proposal.options if o["name"] == name), "")
    return post(web, f"/proposals/{row.id}/choose", account=chosen, reason="Checked by phone", **data)


def test_a_question_shows_every_account_beside_the_website(web, kettering):
    page = detail(web, kettering.id)
    heads = [text(h).strip() for h in re.findall(r'<th scope="col">(.*?)</th>', page, re.DOTALL)]
    assert heads[1] == "Website" and len(heads) == 5
    for expected in (
        "Kettering Care Centre",
        "Harborview Care Group",
        "(231) 269-5449",
        "None of these",
        "Decide later",
    ):
        assert expected in text(page), expected
    assert "Approve and save to CRM" not in page and "2025 we welcomed the Harborview" in text(page)


def test_answering_shows_what_follows_at_once(web, store, crm, kettering):
    page = text(follow(web, answer(web, kettering, "Kettering Senior Campus")))
    assert store.get(kettering.id).status == "answered" and crm.writes == []
    assert "Move Kettering Senior Campus to Bellhaven" in page
    copies = [r for r in store.list("pending") if r.proposal.kind == "duplicate" and "Kettering" in r.proposal.title]
    assert len(copies) == 2
    stopped = detail(web, copies[0].id)
    assert "Can't be approved yet" in stopped and "Open that one" in stopped and "disabled" in stopped
    assert "depends on" in text(follow(web, post(web, f"/proposals/{copies[0].id}/approve")))
    assert crm.writes == [] and store.get(copies[0].id).status == "pending"


def test_approving_the_kept_account_frees_its_copies_at_once(web, store, crm, kettering):
    answer(web, kettering, "Kettering Senior Campus")
    first = next(r for r in store.list("pending") if "Move Kettering" in r.proposal.title)
    post(web, f"/proposals/{first.id}/approve")
    for row in [r for r in store.list("pending") if "Mark Kettering" in r.proposal.title]:
        post(web, f"/proposals/{row.id}/approve")
        assert store.get(row.id).status == "approved", store.get(row.id).result


def test_taking_an_answer_back(web, store, crm, kettering):
    answer(web, kettering, "Kettering Senior Campus")
    post(web, f"/proposals/{kettering.id}/reopen", status="answered")
    waiting = [r.id for r in store.list("pending") if "Kettering" in r.proposal.title]
    assert waiting == [kettering.id]


@pytest.mark.parametrize("data", [
    {"account": "001SOMETHING", "reason": "Because"}, {"reason": "No answer chosen"},
])  # fmt: skip
def test_an_answer_has_to_be_one_that_was_offered(web, store, kettering, data):
    page = text(follow(web, post(web, f"/proposals/{kettering.id}/choose", **data)))
    assert "Choose one of the answers" in page and store.get(kettering.id).status == "pending"


def test_the_kept_account_cannot_also_be_separate(web, store, kettering):
    chosen = kettering.proposal.options[0]
    answer(web, kettering, chosen["name"], separate=[chosen["account_id"]])
    assert store.get(kettering.id).status == "pending"


def test_a_question_cannot_be_approved(web, store, crm, kettering):
    post(web, f"/proposals/{kettering.id}/approve")
    assert store.get(kettering.id).status == "pending" and crm.writes == []


@pytest.mark.parametrize("reason", ["", "  ", "x"])
def test_rejecting_without_a_reason_changes_nothing(web, store, item, reason):
    row = item("Coldwater")
    page = text(follow(web, post(web, f"/proposals/{row.id}/reject", reason=reason)))
    assert "Say why" in page and store.get(row.id).status == "pending"


def test_deciding_later_needs_no_reason_and_is_listed_apart(web, store, item):
    row = item("Coldwater")
    post(web, f"/proposals/{row.id}/defer")
    assert store.get(row.id).status == "deferred" and store.log()[0].action == "deferred"
    page = web.get("/?status=deferred").text
    assert listed(page) == [row.id] and "Move back to waiting" in page


def test_a_new_account_and_the_old_one_are_both_linked(web, store, crm, item):
    row = item("Tiffin")
    page = follow(web, post(web, f"/proposals/{row.id}/approve"))
    new = store.get(row.id).created_id
    for shown in (page, detail(web, row.id, status="approved")):
        assert f'href="/crm/{new}"' in shown and f'href="/crm/{row.proposal.account_id}"' in shown


def test_new_evidence_is_shown_on_the_rejected_item(web, store, crm, item, site, pages):
    row = item("Sunny Acres")
    post(web, f"/proposals/{row.id}/reject", reason="Phone is different")
    crm.rows[row.proposal.account_id]["phone"] = "(419) 394-5494"
    run(site(pages), crm, store)
    page = text(detail(web, row.id, status="rejected"))
    assert "New evidence" in page and "Phone is different" in page and "4193945494" in page


def test_the_owosso_contact_is_shown(web, store):
    row = next(r for r in store.list() if r.proposal.account_id == "001QU150PM4Z15UA71")
    page = text(detail(web, row.id))
    assert "Tricia Lindqvist, Admissions Director." in page and "Not on the other account" in page


# --- the totals


def numbers(page):
    return dict(re.findall(r'<li class="([a-z-]+)"><a[^>]*><b>(\d+)</b>', page))


def test_the_summary_counts_every_community_once(web):
    page = web.get("/").text
    assert numbers(page) == {"correct": "17", "correction": "11", "new-owner": "2", "missing": "4", "unresolved": "1"}
    for expected in (
        "35 communities",
        "13 of 35 verified",
        "26 waiting",
        "$21,400 unpaid under ownership review",
    ):
        assert expected in text(page), expected


def test_the_summary_follows_each_decision(web, item):
    post(web, f"/proposals/{item('Batavia').id}/approve")
    page = web.get("/").text
    assert numbers(page)["missing"] == "3" and numbers(page)["correct"] == "18"
    assert "14 of 35 verified" in text(page) and "25 waiting" in text(page)
    post(web, f"/proposals/{item('Tiffin').id}/reject", reason="Not sure")
    page = text(web.get("/").text)
    assert "24 waiting" in page
    assert "$21,400 unpaid under ownership review" in page, "Tiffin is still under the wrong owner"


def test_the_results_page_adds_up(web, store, item):
    post(web, f"/proposals/{item('Batavia').id}/approve")
    post(web, f"/proposals/{item('Coldwater').id}/reject", reason="Still ours")
    post(web, f"/proposals/{item('Alliance').id}/defer")
    page = web.get("/results").text
    shown = text(page)
    # 18 main accounts are correct, but four of those communities still have a second account in use.
    assert "14 of 35 communities (40.0%)" in shown and re.search(r"Correct\s+18\s+51.4%\s+17", shown)
    assert re.search(r"Total\s+35\s+100.0%\s+35", shown)
    assert re.search(r"Missing from the CRM\s+3 Waiting, Missing from the CRM\s+0\s+0\s+0\s+0", shown)
    for expected in (
        "34 in the directory and 1 only on other pages", "Bellhaven of Coldwater", "23 waiting, 1 deferred",
        "1 approved, 1 rejected, 0 questions answered", "Confirmed in the CRM", "9 still need a correct owner",
        "under review (10) $21,400",
    ):  # fmt: skip
        assert expected in shown, expected
    for link in re.findall(r'href="(/\?status=[^"]+)"', page):
        assert listed(web.get(html_lib.unescape(link)).text), link


def test_results_match_the_command_line(web, store):
    from bellhaven.report import lines, summarize

    printed = "\n".join(lines(summarize(store, 36)))
    assert "35 found, the website says 35" in printed and "under ownership review: $21,400" in printed
    assert re.search(r"Total\s+26\s+0\s+0\s+0\s+0", printed)
    shown = text(web.get("/results").text)
    for number in ("13 of 35", "$67,400", "$21,400", "10 still need"):
        assert number.replace("10 still need", "correct owner in the CRM: 10") in printed and number in shown, number


def test_before_the_first_run(tmp_path, crm):
    empty = Store(tmp_path / "empty.db")
    client = TestClient(create_app(empty, crm, "https://site.test/x"), base_url="http://localhost")
    for path in ("/", "/results", "/log"):
        assert client.get(path).status_code == 200
    assert (
        "Nothing has been compared yet" in client.get("/").text
        and client.post("/compare", headers=SAME_SITE).status_code == 404
    )


def test_comparing_from_the_page(web, store, crm, pages):
    crm.rows["001CF3LDWVRGL09P4F"]["billing_zip"] = "45662"
    page = text(follow(web, post(web, "/compare")))
    assert "Compared." in page and "25 waiting" in page and crm.writes == []
    assert (store.log()[0].actor, store.log()[0].action) == ("Ana Ruiz", "run")
    del pages["/communities"]
    page = text(follow(web, post(web, "/compare")))
    assert "Could not compare" in page and "comparison failed" in page and "25 waiting" in page


def test_a_long_name_does_not_break_the_page(web, store, item):
    row = item("Batavia")
    row.proposal.create["name"] = "W" * 300
    store.sync(Plan([row.proposal]))
    assert "W" * 300 in detail(web, row.id)


def test_old_evidence_is_refused_on_the_page(web, store, crm, item):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE snapshots SET site_at = '2020-01-01T00:00:00+00:00'")
    row = item("Portsmouth")
    assert "too old" in detail(web, row.id) and forms(web.get("/").text) == []
    page = text(follow(web, post(web, f"/proposals/{row.id}/approve")))
    assert "too old" in page and crm.writes == []


def test_a_decision_stands_even_if_the_crm_cannot_be_read_afterwards(web, store, crm, item):
    from bellhaven.crm import CRMError

    row, read = item("Portsmouth"), crm.accounts
    crm.accounts = lambda: (_ for _ in ()).throw(CRMError("down"))
    page = text(follow(web, post(web, f"/proposals/{row.id}/approve")))
    assert store.get(row.id).status == "approved" and "after the CRM was last read" in page
    crm.accounts = read
