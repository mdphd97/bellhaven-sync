"""Client for the CRM API."""

import httpx

from bellhaven import net
from bellhaven.identity import tidy

PAGE_SIZE = 100
MOST_PAGES = 1000


class CRMError(Exception):
    pass


class Unconfirmed(CRMError):
    """A change was sent, and nobody knows whether it was saved."""


class CRM:
    def __init__(self, base_url: str, token: str, transport: httpx.BaseTransport | None = None):
        self._token = token
        self._http = httpx.Client(
            base_url=f"{base_url}/api/v1/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            transport=transport,
        )

    def _call(self, method: str, path: str, **kwargs) -> dict:
        reading = method == "GET"
        unsure = "" if reading else " The change may have been saved; trying again checks first."
        problem = CRMError if reading else Unconfirmed
        try:
            # Only reads are repeated automatically. A write that got no answer may still have been saved.
            response = net.get(self._http, path, **kwargs) if reading else self._http.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise problem(f"Could not reach the CRM ({type(error).__name__}).{unsure}") from error
        if response.is_error:
            detail = response.text.replace(self._token, "[token]")[:300]
            message = f"CRM refused {method} {path}: {response.status_code} {detail}"
            raise problem(message + unsure) if response.is_server_error else CRMError(message)
        try:
            body = response.json()
        except ValueError as error:
            raise problem(f"The CRM's reply to {method} {path} was not JSON.{unsure}") from error
        if not isinstance(body, dict):
            raise problem(f"The CRM's reply to {method} {path} was not a record.{unsure}")
        return body

    def _all(self, path: str, id_field: str) -> list[dict]:
        rows: list[dict] = []
        page = 1
        while True:
            body = self._call("GET", path, params={"page": page, "page_size": PAGE_SIZE})
            rows += body["data"]
            if len(rows) >= body["total"] or not body["data"]:
                break
            page += 1
            if page > MOST_PAGES:
                raise CRMError(f"The {path} list did not end after {MOST_PAGES} pages")
        if len(rows) != body["total"]:
            raise CRMError(f"Read {len(rows)} {path} but the CRM says there are {body['total']}")
        if len({row[id_field] for row in rows}) != len(rows):
            raise CRMError(f"The {path} list changed while it was being read: a row came back more than once")
        return rows

    def accounts(self) -> list[dict]:
        return [tidy(a) for a in self._all("accounts", "account_id")]

    def contacts(self) -> list[dict]:
        return self._all("contacts", "contact_id")

    def get(self, account_id: str) -> dict:
        return tidy(self._call("GET", f"accounts/{account_id}"))

    def update(self, account_id: str, fields: dict) -> dict:
        return self._call("PATCH", f"accounts/{account_id}", json=fields)

    def create(self, fields: dict) -> dict:
        return self._call("POST", "accounts", json=fields)
