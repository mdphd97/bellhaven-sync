import pytest

from bellhaven import config


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv("CRM_TOKEN", "t")
    monkeypatch.setenv("SITE_URL", "https://site.test/")
    monkeypatch.setenv("DB_PATH", "x.db")
    return monkeypatch


def test_reads_settings():
    assert config.settings() == ("https://site.test", "t", "x.db")


def test_blank_token_stops(env):
    env.setenv("CRM_TOKEN", "  ")
    with pytest.raises(SystemExit):
        config.settings()


def test_blank_database_path_uses_the_default_so_decisions_are_not_lost(env):
    env.setenv("DB_PATH", "")
    assert config.settings()[2] == "bellhaven.db"


def test_refuses_to_send_the_token_unencrypted(env):
    env.setenv("SITE_URL", "http://site.test")
    with pytest.raises(SystemExit):
        config.settings()
