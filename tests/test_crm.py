import json

import httpx
import pytest

from bellhaven.crm import CRM, CRMError

TOKEN = "secret-token"


def crm(handler):
    return CRM("https://crm.test", TOKEN, transport=httpx.MockTransport(handler))


def paged(rows, total=None):
    def handler(request):
        page, size = int(request.url.params["page"]), int(request.url.params["page_size"])
        data = rows[(page - 1) * size : page * size]
        return httpx.Response(200, json={"data": data, "page": page, "total": total or len(rows)})

    return handler


def test_reads_every_page(accounts):
    assert crm(paged(accounts)).accounts() == accounts


def test_stops_if_pages_do_not_add_up(accounts):
    with pytest.raises(CRMError, match="121.*130"):
        crm(paged(accounts, total=130)).accounts()


def test_sends_token_and_only_the_given_fields():
    seen = {}

    def handler(request):
        seen.update(
            method=request.method,
            path=request.url.path,
            auth=request.headers["authorization"],
            body=json.loads(request.content),
        )
        return httpx.Response(200, json={"account_id": "A1"})

    crm(handler).update("A1", {"billing_zip": "45662"})
    assert seen == {
        "method": "PATCH", "path": "/api/v1/accounts/A1", "auth": f"Bearer {TOKEN}", "body": {"billing_zip": "45662"},
    }  # fmt: skip


def test_create_returns_the_new_account():
    crm_ = crm(lambda r: httpx.Response(201, json={"account_id": "NEW", **json.loads(r.content)}))
    assert crm_.create({"name": "X"})["account_id"] == "NEW"


def test_errors_carry_the_reason_but_never_the_token():
    crm_ = crm(lambda r: httpx.Response(422, json={"detail": f"name is required {TOKEN}"}))
    with pytest.raises(CRMError) as error:
        crm_.create({})
    assert "422" in str(error.value) and "name is required" in str(error.value)
    assert TOKEN not in str(error.value)


def test_connection_problems_are_crm_errors():
    def handler(request):
        raise httpx.ConnectError("down")

    with pytest.raises(CRMError):
        crm(handler).get("A1")


def test_token_is_removed_even_where_the_message_is_cut():
    crm_ = crm(lambda r: httpx.Response(500, text="x" * 293 + TOKEN))
    with pytest.raises(CRMError) as error:
        crm_.get("A1")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("body", ["<html>maintenance</html>", ""])
def test_a_reply_that_is_not_json_is_a_crm_error(body):
    with pytest.raises(CRMError):
        crm(lambda r: httpx.Response(200, text=body)).accounts()


def test_stops_if_a_row_repeats_across_pages(accounts):
    shifted = [*accounts[:100], accounts[99], *accounts[101:]]
    with pytest.raises(CRMError, match="more than once"):
        crm(paged(shifted)).accounts()


def test_a_lost_write_says_it_may_have_been_saved():
    def handler(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(CRMError, match="may have been saved"):
        crm(handler).update("A1", {"name": "x"})
    with pytest.raises(CRMError) as error:
        crm(handler).get("A1")
    assert "may have been saved" not in str(error.value)
