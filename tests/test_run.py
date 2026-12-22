import pytest

from bellhaven.run import run
from bellhaven.scrape import ScrapeError
from bellhaven.store import Store


class ReadOnlyCRM:
    """Has no write methods, so any attempt to write fails the test."""

    def __init__(self, accounts, contacts):
        self.accounts, self.contacts = lambda: accounts, lambda: contacts


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.db")


def test_first_run_proposes_28_and_second_run_nothing(site, pages, accounts, contacts, store):
    crm = ReadOnlyCRM(accounts, contacts)
    assert run(site(pages), crm, store)["new"] == 28
    assert run(site(pages), crm, store)["new"] == 0
    assert len(store.list()) == 28


def test_a_broken_site_changes_nothing(site, pages, accounts, contacts, store):
    crm = ReadOnlyCRM(accounts, contacts)
    run(site(pages), crm, store)
    del pages["/communities?page=2"]
    with pytest.raises(ScrapeError):
        run(site(pages), crm, store)
    assert [r.status for r in store.list()] == ["pending"] * 28
