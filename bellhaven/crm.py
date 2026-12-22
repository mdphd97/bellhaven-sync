"""Client for the CRM API."""

import httpx

PAGE_SIZE = 100


class CRMError(Exception):
    pass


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
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            unsure = "" if method == "GET" else " The change may have been saved; trying again checks first."
            raise CRMError(f"Could not reach the CRM ({type(error).__name__}).{unsure}") from error
        if response.is_error:
            detail = response.text.replace(self._token, "[token]")[:300]
            raise CRMError(f"CRM refused {method} {path}: {response.status_code} {detail}")
        try:
            return response.json()
        except ValueError as error:
            raise CRMError(f"The CRM's reply to {method} {path} was not JSON") from error

    def _all(self, path: str, id_field: str) -> list[dict]:
        rows: list[dict] = []
        page = 1
        while True:
            body = self._call("GET", path, params={"page": page, "page_size": PAGE_SIZE})
            rows += body["data"]
            if len(rows) >= body["total"] or not body["data"]:
                break
            page += 1
        if len(rows) != body["total"]:
            raise CRMError(f"Read {len(rows)} {path} but the CRM says there are {body['total']}")
        if len({row[id_field] for row in rows}) != len(rows):
            raise CRMError(f"The {path} list changed while it was being read: a row came back more than once")
        return rows

    def accounts(self) -> list[dict]:
        return self._all("accounts", "account_id")

    def contacts(self) -> list[dict]:
        return self._all("contacts", "contact_id")

    def get(self, account_id: str) -> dict:
        return self._call("GET", f"accounts/{account_id}")

    def update(self, account_id: str, fields: dict) -> dict:
        return self._call("PATCH", f"accounts/{account_id}", json=fields)

    def create(self, fields: dict) -> dict:
        return self._call("POST", "accounts", json=fields)
