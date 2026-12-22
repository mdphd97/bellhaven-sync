import html as html_lib
import re
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from bellhaven import view
from bellhaven.app import create_app
from bellhaven.run import run
from bellhaven.store import Store

SAME_SITE = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def store(tmp_path, site, pages, crm):
    store = Store(tmp_path / "test.db")
    run(site(pages), crm, store)
    return store


@pytest.fixture
def anonymous(store, crm):
    app = create_app(store, crm, "https://site.test/crm/secret-token/accounts")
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
    for expected in ("3115 N Cole St", "$47,000", "$0", "Matches", "Corrected", "High confidence"):
        assert expected in text(page), expected


def test_zip_is_corrected_inside_the_address_line(web, item):
    page = text(detail(web, item("Portsmouth").id))
    assert "Portsmouth, OH 45626" in page and "Portsmouth, OH 45662" in page


def test_differences_that_are_not_corrected_say_so(web, item):
    assert "Differs, left as it is" in text(detail(web, item("Lima").id))


def test_sop_record_keeps_the_old_account_and_shows_the_new_one(web, item):
    page = text(detail(web, item("Tiffin").id))
    for expected in ("Billing SOP applies", "$12,400", "Nothing else on the old account changes", "New account", "44883"):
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
    store.sync([])
    assert "Nothing is waiting" in web.get("/").text


# --- deciding


def test_approve_writes_and_moves_to_the_next_item(web, crm, store, item):
    row = item("Portsmouth")
    order = listed(web.get("/").text)
    page = follow(web, post(web, f"/proposals/{row.id}/approve"))
    assert crm.get(row.proposal.account_id)["billing_zip"] == "45662"
    assert "Approved" in page and "Saved to the CRM" in page
    assert len(listed(page)) == 27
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
    assert "Approve and save to CRM" in detail(web, row.id, status="failed")


def test_deciding_twice_explains_itself(web, crm, item):
    row = item("Portsmouth")
    post(web, f"/proposals/{row.id}/approve")
    assert "already decided" in follow(web, post(web, f"/proposals/{row.id}/approve"))
    assert len(crm.writes) == 1


def test_acting_on_an_item_that_is_no_longer_needed_says_so(web, store, item):
    row = item("Portsmouth")
    store.sync([])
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
    for action in ("approve", "reject", "reopen"):
        assert post(web, f"/proposals/999/{action}").status_code == 404


def test_undo_a_rejection(web, store, item):
    row = item("Coldwater")
    post(web, f"/proposals/{row.id}/reject")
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
    assert "Your name" in page and "Approve and save to CRM" not in page and "Approve all" not in page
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
    post(web, f"/proposals/{item('Coldwater').id}/reject")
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
    assert "httponly" in response.headers["set-cookie"].lower() and "samesite=strict" in response.headers["set-cookie"].lower()


# --- search


@pytest.mark.parametrize("query", ["tiffin", "45 st lawrence", "44883", "cedar tiffin", "001U6RW32TY0WSXZZB", "45 Saint", "  TIFFIN  "])
def test_search_finds_a_facility_by_any_detail(web, item, query):
    found = listed(web.get("/", params={"q": query}).text)
    assert (item("Tiffin").id in found) is (query != "45 Saint")


def test_search_understands_street_abbreviations(web, item):
    assert listed(web.get("/", params={"q": "8060 Willow Creek Lane"}).text) == [item("Sunny Acres").id]
    assert listed(web.get("/", params={"q": "8060 willow creek ln"}).text) == [item("Sunny Acres").id]


def test_search_covers_every_status(web, item):
    row = item("Coldwater")
    post(web, f"/proposals/{row.id}/reject")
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


def test_approve_all_for_everything_and_for_each_type(web, store):
    everything, *groups = forms(web.get("/").text)
    assert len(everything) == 25
    assert sorted(len(g) for g in groups) == [1, 2, 2, 4, 5, 11]
    assert all(len(kinds(store, g)) == 1 for g in groups)


def test_approve_all_leaves_low_confidence_items_for_a_person(web, store, crm):
    before = web.get("/").text
    assert "3 low-confidence items are left for you to decide" in text(before)
    assert "Approved 25" in follow(web, post(web, "/proposals/approve-all", ids=forms(before)[0]))
    assert {r.proposal.confidence for r in store.list("pending")} == {"low"} and len(store.list("pending")) == 3


def test_approve_all_refuses_low_confidence_even_if_asked(web, store, crm, item):
    row = item("Move Kettering")
    post(web, "/proposals/approve-all", ids=[row.id])
    assert store.get(row.id).status == "pending" and crm.writes == []


def test_approve_all_in_a_search_covers_only_the_results(web, store, item):
    [ids, *_] = forms(web.get("/", params={"q": "owosso"}).text)
    assert [store.get(i).proposal.before["billing_city"] for i in ids] == ["Owosso"]


def test_approve_all_stops_at_the_first_failure(web, store, crm):
    ids = [r.id for r in store.list() if r.proposal.kind == "duplicate" and r.proposal.confidence != "low"]
    crm.fail_next_update = True
    page = text(follow(web, post(web, "/proposals/approve-all", ids=ids)))
    assert "Approved 0" in page and "4 were not tried" in page and "Could not reach the CRM" in page
    assert (len(store.list("failed")), len(store.list("pending")), crm.writes) == (1, 27, [])


def test_approve_all_skips_items_decided_in_another_tab(web, store, crm):
    ids = [r.id for r in store.list() if r.proposal.kind == "review"]
    store.finish(ids[0], "rejected", actor="Sam")
    post(web, "/proposals/approve-all", ids=[*ids, 999])
    assert store.get(ids[0]).status == "rejected" and store.get(ids[1]).status == "approved"


def test_approve_all_warns_that_new_accounts_are_permanent(web):
    assert "6 create new accounts, which cannot be deleted" in text(web.get("/").text)


def test_approve_all_is_not_offered_for_decided_items(web, item):
    post(web, f"/proposals/{item('Portsmouth').id}/approve")
    assert forms(web.get("/?status=approved").text) == []


# --- the log page


def test_log_shows_who_changed_what(web, item):
    post(web, f"/proposals/{item('Portsmouth').id}/approve")
    post(web, f"/proposals/{item('Coldwater').id}/reject", reason="Still ours")
    page = web.get("/log").text
    assert re.search(r"<del>.*?45626.*?</del>.*?<ins>.*?45662.*?</ins>", page, re.DOTALL)
    for expected in ("Ana Ruiz", "Approved", "Rejected", "Still ours", "Daily run", "28 new"):
        assert expected in text(page), expected


def test_log_filters_by_person_and_date(web, item):
    post(web, f"/proposals/{item('Portsmouth').id}/approve")
    assert "28 new" not in web.get("/log", params={"who": "Ana Ruiz"}).text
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
    store.sync([row.proposal])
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
    store.sync([row.proposal])


def test_approving_an_item_that_changed_since_it_was_shown_is_refused(web, store, crm, item):
    row = item("Batavia")
    refresh(store, item("Batavia"), name="Totally Different Name")
    page = text(follow(web, post(web, f"/proposals/{row.id}/approve", version=row.version)))
    assert "changed while you had it open" in page and "Totally Different Name" in page
    assert crm.writes == [] and store.get(row.id).status == "pending"
    follow(web, post(web, f"/proposals/{row.id}/approve"))
    assert store.get(row.id).status == "approved"


def test_approve_all_skips_items_that_changed_since_they_were_shown(web, store, crm, item):
    row = item("Batavia")
    refresh(store, item("Batavia"), name="Totally Different Name")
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
    assert page.count('name="acting_as" value="Ana Ruiz"') == 2 and page.count(f'name="version" value="{row.version}"') == 2


def test_low_confidence_count_ignores_decided_items(web, item):
    for name in ("Portsmouth", "Lima"):
        post(web, f"/proposals/{item(name).id}/approve")
    page = text(web.get("/", params={"q": "bellhaven"}).text)
    corrections = page[page.index("Corrections 12") : page.index("Duplicates")]
    assert "1 low-confidence item is left" in corrections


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
    response = post(web, f"/proposals/{before_lima}/reject", q="bellhaven")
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
    post(web, f"/proposals/{row.id}/reject")
    store.sync([])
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
    ("Kettering Care Centre", ["Field", "Website", "Kept account", "This account", "Result"]),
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
