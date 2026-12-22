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
            raise CRMError(f"Could not reach the CRM ({type(error).__name__})") from error
        if response.is_error:
            detail = response.text[:300].replace(self._token, "[token]")
            raise CRMError(f"CRM refused {method} {path}: {response.status_code} {detail}")
        return response.json()

    def _all(self, path: str) -> list[dict]:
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
        return rows

    def accounts(self) -> list[dict]:
        return self._all("accounts")

    def contacts(self) -> list[dict]:
        return self._all("contacts")

    def get(self, account_id: str) -> dict:
        return self._call("GET", f"accounts/{account_id}")

    def update(self, account_id: str, fields: dict) -> dict:
        return self._call("PATCH", f"accounts/{account_id}", json=fields)

    def create(self, fields: dict) -> dict:
        return self._call("POST", "accounts", json=fields)
