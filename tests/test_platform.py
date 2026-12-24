"""Locks, retries, backups, upgrades and schedules: what has to hold on every computer."""

import json
import plistlib
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

import httpx
import pytest

from bellhaven import backup, config, lock, net
from bellhaven.apply import approve, reject
from bellhaven.crm import CRM, CRMError, Unconfirmed
from bellhaven.run import run
from bellhaven.scrape import ScrapeError
from bellhaven.store import Store

ROOT = Path(__file__).parent.parent


# --- one copy at a time


def test_a_lock_is_held_until_it_is_let_go(tmp_path):
    first = lock.hold(tmp_path / "x.lock")
    assert first and lock.hold(tmp_path / "x.lock") is None
    first.close()
    second = lock.hold(tmp_path / "x.lock")
    assert second
    second.close()


def test_a_program_that_dies_lets_go_of_its_lock(tmp_path):
    path = tmp_path / "x.lock"
    script = f"import os; from bellhaven import lock; held = lock.hold({str(path)!r}); assert held; print('held', flush=True); input()"
    other = subprocess.Popen(
        [sys.executable, "-c", script], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert other.stdout.readline().strip() == "held"
    assert lock.hold(path) is None, "another program has it"
    other.kill()
    other.communicate()
    held = lock.hold(path)
    assert held
    held.close()


def test_a_second_daily_run_stops_by_itself(tmp_path, monkeypatch):
    from bellhaven import run as daily

    monkeypatch.setattr(daily, "settings", lambda: ("https://site.test", "t", str(tmp_path / "x.db")))
    with lock.hold(tmp_path / "x.db.run.lock"):
        assert daily.main() == 1
    assert not (tmp_path / "x.db").exists()


# --- reading over the network


def replies(*answers):
    """A server that gives these answers in turn. An exception is raised instead of answered."""
    waiting, seen = list(answers), []

    def handler(request):
        seen.append(request.method)
        answer = waiting.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.MockTransport(handler), seen


ok = httpx.Response(200, json={"account_id": "A1"})
busy = httpx.Response(503)


@pytest.mark.parametrize("trouble", [busy, httpx.Response(429), httpx.ConnectError("x"), httpx.ReadTimeout("x")])
def test_reads_are_tried_again(trouble, no_waiting):
    transport, seen = replies(trouble, trouble, ok)
    assert CRM("https://crm.test", "t", transport).get("A1")["account_id"] == "A1"
    assert len(seen) == 3 and no_waiting == [0.5, 1]


def test_reads_give_up_in_the_end(no_waiting):
    transport, seen = replies(*[busy] * 9)
    with pytest.raises(CRMError, match="503"):
        CRM("https://crm.test", "t", transport).get("A1")
    assert len(seen) == 4 and sum(no_waiting) < 5


@pytest.mark.parametrize("header,waited,tries", [("7", [7], 2), ("999", [], 1), ("soon", [0.5], 2), ("-5", [0.5], 2)])
def test_the_server_says_how_long_to_wait(no_waiting, header, waited, tries):
    transport, seen = replies(httpx.Response(429, headers={"Retry-After": header}), ok)
    net.get(httpx.Client(transport=transport, base_url="https://x.test"), "/")
    assert no_waiting == waited and len(seen) == tries


def test_a_date_to_wait_until_is_understood(no_waiting):
    past = httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    transport, _ = replies(past, ok)
    assert net.get(httpx.Client(transport=transport, base_url="https://x.test"), "/").status_code == 200
    assert no_waiting == [0.5]


@pytest.mark.parametrize("answer,error", [
    (httpx.ReadTimeout("x"), Unconfirmed), (busy, Unconfirmed), (httpx.Response(200, text="<html>"), Unconfirmed),
    (httpx.Response(200, json=[]), Unconfirmed), (httpx.Response(422, text="no"), CRMError),
])  # fmt: skip
@pytest.mark.parametrize("write", [lambda c: c.create({"name": "x"}), lambda c: c.update("A1", {"name": "x"})])
def test_writes_are_sent_once(answer, error, write, no_waiting):
    transport, seen = replies(answer, ok)
    with pytest.raises(CRMError) as caught:
        write(CRM("https://crm.test", "t", transport))
    assert len(seen) == 1 and no_waiting == [] and type(caught.value) is error


def test_the_website_is_tried_again_too(site, pages, no_waiting):
    failures = [busy]

    def handler(request):
        return failures.pop() if failures else httpx.Response(200, text=pages[request.url.raw_path.decode()])

    from bellhaven.scrape import fetch_site

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://site.test")
    assert len(fetch_site(client).locations) == 35 and no_waiting == [0.5]


# --- the database


@pytest.fixture
def store(tmp_path, site, pages, crm):
    store = Store(tmp_path / "test.db")
    run(site(pages), crm, store)
    return store


VERSION_1 = """
CREATE TABLE proposals (id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'applying', 'approved', 'rejected', 'failed', 'superseded')), payload TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, decided_at TEXT NOT NULL DEFAULT '',
    claimed_by TEXT NOT NULL DEFAULT '', applies INTEGER NOT NULL DEFAULT 1);
CREATE TABLE already_right (details TEXT NOT NULL);
CREATE TABLE log (id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL
    CHECK (action IN ('approved', 'rejected', 'failed', 'reopened', 'run', 'run_failed')), detail TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '');
CREATE TRIGGER log_no_edit BEFORE UPDATE ON log BEGIN SELECT RAISE(ABORT, 'the log can only be added to'); END;
CREATE TRIGGER log_no_delete BEFORE DELETE ON log BEGIN SELECT RAISE(ABORT, 'the log can only be added to'); END;
"""
OLD_FIELDS = (
    "kind",
    "title",
    "reason",
    "evidence",
    "against",
    "account_id",
    "changes",
    "create",
    "before",
    "confidence",
    "warnings",
)


@pytest.fixture
def version_1(tmp_path, store, crm):
    """A database as the first version left it: Portsmouth approved, Coldwater and Sunny Acres rejected."""
    path = tmp_path / "old.db"
    decided = {
        "Portsmouth": ("approved", "Saved to the CRM"),
        "Coldwater": ("rejected", ""),
        "Sunny Acres": ("rejected", "Phone differs"),
    }
    db = sqlite3.connect(path)
    db.executescript(VERSION_1)
    for r in store.list():
        payload = json.dumps({k: asdict(r.proposal)[k] for k in OLD_FIELDS})
        status, result = next((d for name, d in decided.items() if name in r.proposal.title), ("pending", ""))
        db.execute("INSERT INTO proposals (id, fingerprint, status, payload, result, created_at) VALUES (?, ?, ?, ?, ?, 'then')",
                   (r.id, r.proposal.fingerprint, status, payload, result))  # fmt: skip
        if status != "pending":
            db.execute("INSERT INTO log (at, actor, action, detail, account_id, payload) VALUES ('2026-12-22T20:00:00+00:00', 'Ana', ?, ?, ?, ?)",
                       (status, result, r.proposal.account_id, payload))  # fmt: skip
    db.commit()
    db.close()
    crm.rows["001CF3LDWVRGL09P4F"]["billing_zip"] = "45662"
    return path


def test_an_old_database_keeps_every_decision(version_1, site, pages, crm):
    upgraded = Store(version_1)
    Store(version_1)  # opening it again changes nothing
    [copy] = version_1.parent.glob("old.db-before-v2-*")
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute("SELECT count(*) FROM log").fetchone() == (3,), "copied before it was changed"
    assert [(e.actor, e.action, e.detail) for e in upgraded.log()].count(("Ana", "rejected", "Phone differs")) == 1
    with closing(sqlite3.connect(version_1)) as db, pytest.raises(sqlite3.DatabaseError, match="only be added to"):
        db.execute("DELETE FROM log")
    counts = run(site(pages), crm, upgraded)
    assert (counts["new"], counts["reappeared"], counts["new_evidence"]) == (0, 0, 0)
    assert sorted(r.status for r in upgraded.list() if r.status != "pending") == ["approved", "rejected", "rejected"]


def test_new_evidence_is_noticed_on_a_rejection_from_the_old_version(version_1, site, pages, crm):
    upgraded = Store(version_1)
    row = next(r for r in upgraded.list("rejected") if "Sunny" in r.proposal.title)
    crm.rows[row.proposal.account_id]["phone"] = "(419) 394-5494"
    assert run(site(pages), crm, upgraded)["new_evidence"] == 1
    assert upgraded.get(row.id).decided.before["phone"] == "(216) 898-7925"


def test_an_upgrade_that_is_cut_off_leaves_the_old_database(version_1, monkeypatch):
    from bellhaven import store as module

    before = version_1.read_bytes()
    monkeypatch.setattr(module, "_copy_version_1", lambda db: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        Store(version_1)
    assert version_1.read_bytes() == before
    monkeypatch.undo()
    assert len(Store(version_1).list()) == 26


def test_a_database_from_a_newer_version_is_left_alone(tmp_path):
    path = tmp_path / "new.db"
    Store(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(SystemExit, match="newer version"):
        Store(path)


@pytest.fixture
def current(monkeypatch, store):
    monkeypatch.setattr(backup, "database", lambda: str(store.path))
    return store


def test_decisions_and_log_survive_a_backup_and_restore(current, crm, tmp_path):
    rows = current.list()
    approve(current, crm, next(r.id for r in rows if "Portsmouth" in r.proposal.title), "Ana")
    reject(current, next(r.id for r in rows if "Coldwater" in r.proposal.title), "Ana", "Still ours")
    before = (current.list(), current.log())
    copy = tmp_path / "copy.db"
    assert backup.main([str(copy)]) == 0
    reject(current, next(r.id for r in rows if "Lima" in r.proposal.title), "Bo", "By mistake")
    assert backup.main(["--restore", str(copy)]) == 0
    restored = Store(current.path)
    assert (restored.list(), restored.log()) == before
    [replaced] = tmp_path.glob("test.db-replaced-*")
    assert any(e.detail == "By mistake" for e in Store(replaced).log()), "what was replaced is kept too"


def test_restoring_is_refused_while_the_page_is_open(current, tmp_path):
    copy = tmp_path / "copy.db"
    backup.main([str(copy)])
    with lock.hold(f"{current.path}.lock"), pytest.raises(SystemExit, match="Close the review page"):
        backup.main(["--restore", str(copy)])


@pytest.mark.parametrize("content", [b"", b"not a database at all, just some text that is long enough", None])
def test_only_a_sound_copy_is_restored(current, tmp_path, content):
    bad = tmp_path / "bad.db"
    if content is not None:
        bad.write_bytes(content)
    before = Path(current.path).read_bytes()
    with pytest.raises(SystemExit):
        backup.main(["--restore", str(bad)])
    assert Path(current.path).read_bytes() == before


def test_a_backup_never_overwrites_a_file(current, tmp_path):
    (tmp_path / "taken").write_text("mine")
    with pytest.raises(FileExistsError):
        backup.main([str(tmp_path / "taken")])


# --- settings, schedules and what ends up in Git


@pytest.mark.parametrize(
    "name,value",
    [
        ("MAX_DROP_PERCENT", "lots"),
        ("MAX_DROP_PERCENT", "101"),
        ("MAX_EVIDENCE_HOURS", "0"),
        ("MAX_EVIDENCE_HOURS", "nan"),
    ],
)
def test_a_limit_that_makes_no_sense_stops(monkeypatch, name, value):
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit, match=name):
        config.limits()


def test_every_schedule_runs_the_read_only_command_at_six():
    crontab = (ROOT / "schedule/crontab").read_text(encoding="utf-8")
    assert re.search(
        r'^0 6 \* \* \* cd "\$PROJECT" && "\$UV" run --locked python -m bellhaven.run ', crontab, re.MULTILINE
    )
    assert "flock" not in crontab
    agent = plistlib.loads((ROOT / "schedule/com.bellhaven.sync.plist").read_bytes())
    assert (
        agent["StartCalendarInterval"] == {"Hour": 6, "Minute": 0} and agent["ProgramArguments"][-1] == "bellhaven.run"
    )
    task = (ROOT / "schedule/windows-task.ps1").read_text(encoding="utf-8")
    assert '-Daily -At "06:00"' in task and "python -m bellhaven.run" in task


def test_ci_needs_no_secret_and_covers_three_systems():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "secrets." not in workflow and "schedule:" not in workflow and "CRM_TOKEN" not in workflow
    assert all(system in workflow for system in ("ubuntu-latest", "windows-latest", "macos-latest"))


def test_no_rule_mentions_a_record_from_the_saved_data(accounts, contacts, locations):
    """Names, ids, streets, phones and people belong in tests. The code may only know the operator and its policies."""
    code = "\n".join(
        p.read_text(encoding="utf-8") for p in (ROOT / "bellhaven").rglob("*") if p.suffix in (".py", ".html", ".js")
    )
    known = {a["account_id"] for a in accounts} | {c["name"] for c in contacts} | {loc.name for loc in locations}
    known |= {a["name"] for a in accounts if not a["name"].endswith("(Parent Account)")} | {
        loc.street for loc in locations
    }
    known |= {a["billing_city"] for a in accounts} | {a["phone"] for a in accounts}
    found = {k for k in known if k and re.search(rf"\b{re.escape(k)}\b", code)}
    assert found == set() and "fixtures" not in code


def test_only_apply_can_write_to_the_crm():
    writers = {
        p.name for p in (ROOT / "bellhaven").glob("*.py")
        if re.search(r"\bcrm\.(update|create)\(", p.read_text(encoding="utf-8"))
    }  # fmt: skip
    assert writers == {"apply.py"}


def test_a_stopped_website_leaves_the_last_good_numbers(store, site, pages, crm):
    del pages["/"]
    with pytest.raises(ScrapeError):
        run(site(pages), crm, store)
    assert store.latest().complete and store.last_run().action == "run_failed"


# --- found in the security review


@pytest.mark.parametrize("decide", ["reject", "defer", "choose"])
def test_a_crash_while_not_approving_can_never_become_a_write(store, crm, monkeypatch, decide):
    """The item used to come back as half saved, and finishing it would have approved it."""
    from bellhaven.apply import choose, defer
    from bellhaven.match import Choice

    question = next(r for r in store.list() if r.proposal.kind == "question")
    row = question if decide == "choose" else next(r for r in store.list() if r.proposal.kind == "duplicate")
    monkeypatch.setattr(Store, "_log_decision", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        if decide == "choose":
            choose(store, row.id, Choice(row.proposal.options[0]["account_id"], [], "Ana", "Because"))
        else:
            {"reject": reject, "defer": defer}[decide](store, row.id, "Ana", "Not a duplicate")
    monkeypatch.undo()
    again = Store(store.path)
    again.recover()
    assert again.get(row.id).status == "pending" and again.choices() == {}


@pytest.mark.parametrize(
    "link", ["http://127.0.0.1:9/secret", "//evil.test/communities", "/admin?communities", "/communities/../x"]
)
def test_the_next_page_has_to_be_a_directory_page(site, pages, link):
    pages["/communities"] = pages["/communities"].replace('href="/communities?page=2"', f'href="{link}"')
    asked = []
    from bellhaven.scrape import fetch_site

    def handler(request):
        asked.append(str(request.url))
        return httpx.Response(200, text=pages[request.url.raw_path.decode()])

    with pytest.raises(ScrapeError, match="next page"):
        fetch_site(httpx.Client(transport=httpx.MockTransport(handler), base_url="https://site.test"))
    assert asked == ["https://site.test/communities"]


def test_a_directory_without_an_end_stops():
    from bellhaven.scrape import fetch_site

    def handler(request):
        page = int(request.url.params.get("page", 1))
        card = f'<div class="card"><h3><a href="/communities/x{page}">x</a></h3></div>'
        return httpx.Response(
            200, text=f'{card}<div class="pager"><a href="/communities?page={page + 1}">Next</a></div>'
        )

    with pytest.raises(ScrapeError, match="did not end"):
        fetch_site(httpx.Client(transport=httpx.MockTransport(handler), base_url="https://site.test"))


def test_a_crm_list_without_an_end_stops():
    def handler(request):
        return httpx.Response(200, json={"data": [{"account_id": request.url.params["page"]}], "total": 10**9})

    with pytest.raises(CRMError, match="did not end"):
        CRM("https://crm.test", "t", httpx.MockTransport(handler)).accounts()


def test_an_odd_wait_header_is_ignored(no_waiting):
    transport, _ = replies(httpx.Response(429, headers=[(b"retry-after", b"\xb2")]), ok)
    assert net.get(httpx.Client(transport=transport, base_url="https://x.test"), "/").status_code == 200
    assert no_waiting == [0.5]


def test_a_damaged_database_can_be_replaced(current, tmp_path):
    copy = tmp_path / "copy.db"
    backup.main([str(copy)])
    Path(current.path).write_bytes(b"this file has been damaged beyond repair" * 40)
    Path(f"{current.path}-journal").write_bytes(b"left over")
    assert backup.main(["--restore", str(copy)]) == 0
    assert len(Store(current.path).list()) == 26 and not Path(f"{current.path}-journal").exists()
    assert len(list(tmp_path.glob("test.db-replaced-*"))) >= 1, "the damaged file is kept"


def test_rereading_the_crm_waits_for_a_run_in_progress(store, crm, site, pages):
    from fastapi.testclient import TestClient

    from bellhaven.app import create_app

    row = next(r for r in store.list() if "Portsmouth" in r.proposal.title)
    web = TestClient(
        create_app(store, crm, "https://x.test", site(pages)), base_url="http://localhost", follow_redirects=False
    )
    same = {"Sec-Fetch-Site": "same-origin"}
    web.post("/reviewer", data={"name": "Ana"}, headers=same)
    before = store.latest().id
    with lock.hold(f"{store.path}.run.lock"):
        web.post(f"/proposals/{row.id}/approve", data={"acting_as": "Ana", "version": row.version}, headers=same)
    assert store.get(row.id).status == "approved" and store.latest().id == before


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such permissions")
def test_decisions_are_private_to_this_user(tmp_path, monkeypatch):
    from bellhaven import run as daily

    monkeypatch.setattr(daily, "settings", lambda: ("https://site.test", "t", str(tmp_path / "x.db")))
    monkeypatch.setattr(daily, "run", lambda *a: None)
    assert daily.main() == 0
    assert (tmp_path / "x.db").stat().st_mode & 0o077 == 0
