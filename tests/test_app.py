import re

import pytest
from fastapi.testclient import TestClient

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
def web(store, crm):
    app = create_app(store, crm, "https://site.test/crm/secret-token/accounts")
    return TestClient(app, base_url="http://localhost", follow_redirects=False)


@pytest.fixture
def item(store):
    return lambda text: next(r for r in store.list() if text in r.proposal.title)


def card(html, row_id):
    return re.search(rf'<article id="p{row_id}".*?</article>', html, re.DOTALL)[0]


def test_lists_every_waiting_proposal(web):
    html = web.get("/").text
    assert html.count("<article") == 28


def test_card_shows_evidence_change_and_billing(web, item):
    row = item("Lima")
    html = card(web.get("/").text, row.id)
    for text in ("3115 N Cole St", "Harborview Care Group", "Bellhaven Senior Living", "$47,000", "$0", "Differs", "Match", "High confidence"):
        assert text in html, text


def test_sop_card_says_the_old_account_is_kept(web, item):
    html = card(web.get("/").text, item("Tiffin").id)
    assert "Billing SOP applies" in html and "$12,400" in html and "Nothing else on the old account changes" in html


def test_warnings_are_shown(web, item):
    assert "Colorado Springs" in card(web.get("/").text, item("Amberly Manor").id)


def test_filters_by_kind_and_status(web, item):
    assert web.get("/?kind=chow_create").text.count("<article") == 2
    assert web.get("/?status=approved").text.count("<article") == 0
    assert web.get("/?status=nonsense").status_code == 422


def test_approve_writes_and_shows_the_result(web, crm, store, item):
    row = item("Portsmouth")
    response = web.post(f"/proposals/{row.id}/approve", headers=SAME_SITE)
    assert response.status_code == 303
    assert crm.get(row.proposal.account_id)["billing_zip"] == "45662"
    page = web.get(response.headers["location"]).text
    assert "Approved" in page and "Saved: billing_zip" in page
    assert page.count("<article") == 27


def test_reject_saves_the_reason_and_writes_nothing(web, crm, store, item):
    row = item("Coldwater")
    web.post(f"/proposals/{row.id}/reject", data={"reason": "Still ours"}, headers=SAME_SITE)
    assert (store.get(row.id).status, store.get(row.id).result) == ("rejected", "Still ours")
    assert crm.writes == []
    assert "Still ours" in web.get("/?status=rejected").text


def test_failed_approval_is_reported_and_can_be_retried(web, crm, store, item):
    row = item("Portsmouth")
    crm.fail_next_update = True
    response = web.post(f"/proposals/{row.id}/approve", headers=SAME_SITE)
    assert "Could not reach the CRM" in web.get(response.headers["location"]).text
    assert "Approve" in card(web.get("/?status=failed").text, row.id)


def test_deciding_twice_explains_itself(web, crm, item):
    row = item("Portsmouth")
    web.post(f"/proposals/{row.id}/approve", headers=SAME_SITE)
    response = web.post(f"/proposals/{row.id}/approve", headers=SAME_SITE)
    assert "already" in web.get(response.headers["location"]).text
    assert len(crm.writes) == 1


def test_unknown_proposal_is_404(web):
    assert web.post("/proposals/999/approve", headers=SAME_SITE).status_code == 404


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Origin": "https://evil.test"},
    {},
])
def test_blocks_posts_from_other_sites(web, crm, item, headers):
    assert web.post(f"/proposals/{item('Portsmouth').id}/approve", headers=headers).status_code == 403
    assert crm.writes == []


def test_allows_same_origin_post_from_browsers_without_fetch_metadata(web, item):
    response = web.post(f"/proposals/{item('Portsmouth').id}/approve", headers={"Origin": "http://localhost"})
    assert response.status_code == 303


def test_rejects_unknown_host_names(web):
    assert web.get("/", headers={"Host": "evil.test"}).status_code == 400


def test_scraped_text_is_escaped(web, store, item):
    row = item("Batavia")
    row.proposal.title = "<script>alert(1)</script>"
    store.sync([row.proposal])
    html = web.get("/").text
    assert "<script>alert" not in html and "&lt;script&gt;alert" in html


def test_token_is_never_in_the_page_but_the_crm_link_works(web, item):
    account_id = item("Portsmouth").proposal.account_id
    html = web.get("/").text
    assert "secret-token" not in html and f'href="/crm/{account_id}"' in html
    response = web.get(f"/crm/{account_id}")
    assert response.headers["location"] == f"https://site.test/crm/secret-token/accounts/{account_id}"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert web.get("/crm/..%2Fx").status_code in (404, 422)


def test_security_headers(web):
    policy = web.get("/").headers["content-security-policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy


def test_empty_queue_says_so(web, store):
    store.sync([])
    assert "Nothing is waiting" in web.get("/").text


def test_duplicate_card_shows_the_kept_account(web, store):
    row = next(r for r in store.list() if r.proposal.account_id == "001QU150PM4Z15UA71")
    html = card(web.get("/").text, row.id)
    assert "Kept account" in html and "Gloria Lambert" in html


def test_unexpected_error_returns_to_the_queue_with_a_message(web, crm, item):
    crm.get = lambda account_id: 1 / 0
    response = web.post(f"/proposals/{item('Portsmouth').id}/approve", headers=SAME_SITE)
    assert response.status_code == 303
    assert "Unexpected error" in web.get(response.headers["location"]).text


def test_acting_on_an_item_that_is_no_longer_needed_says_so(web, store, item):
    row = item("Portsmouth")
    store.sync([])
    response = web.post(f"/proposals/{row.id}/approve", headers=SAME_SITE)
    page = web.get(response.headers["location"]).text
    assert "already decided" not in page and "Nothing was changed" in page


def test_waiting_item_keeps_showing_its_last_failure(web, store, item, crm, site, pages):
    row = item("Portsmouth")
    store.finish(row.id, "failed", "Check the CRM first")
    run(site(pages), crm, store)
    assert "Check the CRM first" in card(web.get("/").text, row.id)


def test_blocked_requests_carry_security_headers_too(web):
    response = web.post("/proposals/1/approve", headers={"Sec-Fetch-Site": "cross-site"})
    assert "content-security-policy" in response.headers
