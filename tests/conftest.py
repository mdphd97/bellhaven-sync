import json
from pathlib import Path

import httpx
import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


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
def locations(site, pages):
    from bellhaven.scrape import fetch_locations

    return fetch_locations(site(pages))
