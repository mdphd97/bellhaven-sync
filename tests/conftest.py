import json
from pathlib import Path

import httpx
import pytest


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Retries pause for a moment. Tests only need to know for how long."""
    waited = []
    monkeypatch.setattr("bellhaven.net.time.sleep", waited.append)
    return waited


FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def pages():
    return load("pages")


@pytest.fixture
def accounts():
    return load("accounts")


@pytest.fixture
def contacts():
    return load("contacts")


@pytest.fixture
def site():
    """Serve a {path: html} dict as if it were the website."""

    def make(pages):
        def handler(request):
            html = pages.get(request.url.raw_path.decode())
            return httpx.Response(200, text=html) if html else httpx.Response(500)

        return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://site.test")

    return make


@pytest.fixture
def reading(site, pages):
    from bellhaven.scrape import fetch_site

    return fetch_site(site(pages))


@pytest.fixture
def locations(reading):
    return reading.locations


class FakeCRM:
    """In-memory CRM with the same methods as the real client. Records every write."""

    def __init__(self, accounts, contacts=()):
        self.rows = {a["account_id"]: dict(a) for a in accounts}
        self.people = list(contacts)
        self.writes = []
        self.fail_next_update = False

    def accounts(self):
        return [dict(a) for a in self.rows.values()]

    def contacts(self):
        return list(self.people)

    def get(self, account_id):
        from bellhaven.crm import CRMError

        if account_id not in self.rows:
            raise CRMError("404 Account not found")
        return dict(self.rows[account_id])

    def update(self, account_id, fields):
        from bellhaven.crm import Unconfirmed

        if self.fail_next_update:
            self.fail_next_update = False
            raise Unconfirmed("Could not reach the CRM (ConnectError)")
        self.writes.append(("update", account_id, fields))
        self._save(account_id, fields)
        return self.get(account_id)

    def create(self, fields):
        account_id = f"NEW{len(self.rows)}"
        self.writes.append(("create", account_id, fields))
        blank = {k: 0 if isinstance(v, int) else "" for k, v in next(iter(self.rows.values())).items()}
        self.rows[account_id] = {**blank, "account_id": account_id}
        self._save(account_id, fields)
        return self.get(account_id)

    def _save(self, account_id, fields):
        row = self.rows[account_id]
        row.update(fields)
        row["parent_name"] = self.rows[row["parent_id"]]["name"] if row["parent_id"] else ""
        row["updated_at"] = f"write {len(self.writes)}"


@pytest.fixture
def crm(accounts, contacts):
    return FakeCRM(accounts, contacts)
