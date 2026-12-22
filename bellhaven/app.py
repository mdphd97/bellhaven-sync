"""The review pages. They run on this computer only."""

import fcntl
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from itertools import groupby
from pathlib import Path
from typing import IO, Annotated, Literal
from urllib.parse import quote, unquote, urlencode, urlsplit

import uvicorn
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import StringConstraints
from starlette.middleware.trustedhost import TrustedHostMiddleware

from bellhaven import view
from bellhaven.apply import NotWaiting, approve, reject
from bellhaven.config import settings
from bellhaven.crm import CRM
from bellhaven.store import DAILY_RUN, RESTART, Changed, Row, Store

log = logging.getLogger("bellhaven")
HERE = Path(__file__).parent
Status = Literal["pending", "failed", "approved", "rejected", "superseded"]
Notice = Literal["", "again", "changed", "reopened", "need_name", "bad_name", "name_changed"]
Item = Annotated[str, StringConstraints(pattern=r"^\d{1,9}:[0-9a-f]+$")]  # an id and the version that was shown
OPEN = ("pending", "failed")

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; font-src 'self'; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@dataclass
class Place:
    """Where the reviewer was, so that a decision returns them there."""

    status: str
    q: str

    def url(self, **extra) -> str:
        query = {"status": self.status, "q": self.q, **extra}
        return "/?" + urlencode({k: v for k, v in query.items() if v not in ("", None)})


def _place(status: Annotated[Status, Form()] = "pending", q: Annotated[str, Form(max_length=200)] = "") -> Place:
    return Place(status, q)


def _clean_name(raw: str) -> str:
    """Return a usable reviewer name, or an empty string."""
    name = " ".join(raw.split())
    reserved = name.casefold() in (DAILY_RUN.casefold(), RESTART.casefold())
    return name if 0 < len(name) <= 60 and name.isprintable() and not reserved else ""


def _reviewer(request: Request) -> str:
    return _clean_name(unquote(request.cookies.get("reviewer", "")))


@dataclass
class Decider:
    """Who is deciding, or the reason this request can't be accepted."""

    name: str
    problem: str


def _decider(request: Request, acting_as: Annotated[str, Form(max_length=200)] = "") -> Decider:
    name = _reviewer(request)
    # The name can be changed in another tab, so the one on the page has to match before it goes in the log.
    return Decider(name, "need_name" if not name else "name_changed" if acting_as != name else "")


def _day(value: str = "") -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(422, "Dates must look like 2026-12-31") from error


def _since(since: str = "") -> date | None:
    return _day(since)


def _until(until: str = "") -> date | None:
    return _day(until)


def _same_origin(request: Request) -> bool:
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site in ("same-origin", "none")
    return urlsplit(request.headers.get("origin", "")).netloc == request.headers.get("host")


def _sure(rows: list[Row]) -> list[Row]:
    """Items that may be approved in bulk. Low-confidence ones need a person to look at each."""
    return [r for r in rows if r.status in OPEN and r.proposal.confidence != "low"]


def _unsure(rows: list[Row]) -> int:
    return sum(r.status in OPEN and r.proposal.confidence == "low" for r in rows)


def only_instance(db_path: str | Path) -> IO:
    """Hold a lock for as long as this page runs. A second copy would mistake a save in progress for a crash."""
    lock = open(f"{db_path}.lock", "w")  # noqa: SIM115 - held until the program exits
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        lock.close()
        raise SystemExit("The review page is already running. Use the one that is open.") from error
    return lock


At = Annotated[Place, Depends(_place)]
Deciding = Annotated[Decider, Depends(_decider)]
Reviewer = Annotated[str, Depends(_reviewer)]


def create_app(store: Store, crm: CRM, crm_browser_url: str) -> FastAPI:
    store.recover()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"))
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(view=view)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Without this, any website open in the same browser could approve proposals.
        if request.method != "GET" and not _same_origin(request):
            response = PlainTextResponse("Blocked: this request did not come from the review page.", 403)
        else:
            response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    def visible(everything: list[Row], status: str, q: str) -> list[Row]:
        """A search looks at every status; otherwise only the chosen one is listed."""
        return view.in_order([r for r in everything if (view.matches(r, q) if q else r.status == status)])

    @app.get("/", response_class=HTMLResponse)
    def queue(
        request: Request,
        reviewer: Reviewer,
        status: Status = "pending",
        q: str = "",
        id: int | None = None,
        done: int | None = None,
        notice: Notice = "",
        approved: int | None = None,
        left: int = 0,
        skipped: int = 0,
    ):
        q = q.strip()[:200]
        everything = store.list()
        rows = visible(everything, status, q)
        chosen = store.get(id) if id else None
        return templates.TemplateResponse(request, "queue.html", {
            "place": Place(status, q),
            "reviewer": reviewer,
            "groups": [
                {"kind": kind, "rows": members, "sure": _sure(members), "unsure": _unsure(members)}
                for kind, found in groupby(rows, key=lambda r: r.proposal.kind)
                for members in [list(found)]
            ],
            "sure": _sure(rows),
            "unsure": _unsure(rows),
            "correct": [a for a in store.already_right() if view.matches_account(a, q)] if q else [],
            "counts": {s: sum(r.status == s for r in everything) for s in Status.__args__},
            "row": chosen or (rows[0] if rows else None),
            "opened": chosen is not None,
            "done": store.get(done) if done else None,
            "notice": notice,
            "approved": approved,
            "left": left,
            "skipped": skipped,
        })  # fmt: skip

    def next_after(proposal_id: int, place: Place) -> int | None:
        """The next item that needs a decision, or the closest one before it."""
        rows = visible(store.list(), place.status, place.q)
        position = next((i for i, r in enumerate(rows) if r.id == proposal_id), len(rows))
        after = [r.id for r in rows[position + 1 :] if r.status in OPEN]
        before = [r.id for r in rows[:position] if r.status in OPEN]
        return next(iter(after or before[-1:]), None)

    def decide(proposal_id: int, place: Place, decider: Decider, action: Callable[[], None]) -> RedirectResponse:
        if not store.get(proposal_id):
            raise HTTPException(404)
        if decider.problem:
            return RedirectResponse(place.url(id=proposal_id, notice=decider.problem), 303)
        following = next_after(proposal_id, place)
        notice = ""
        try:
            action()
        except Changed:
            return RedirectResponse(place.url(id=proposal_id, notice="changed"), 303)
        except NotWaiting:
            notice = "again"
        except Exception:
            # approve() has already recorded the failure, so show it in the queue instead of an error page.
            log.exception("Proposal %d failed", proposal_id)
        return RedirectResponse(place.url(id=following, done=proposal_id, notice=notice), 303)

    @app.post("/proposals/approve-all")
    def approve_all_route(items: Annotated[list[Item], Form()], place: At, decider: Deciding):
        """Approve the items that were on screen, one by one, stopping at the first that fails."""
        if decider.problem:
            return RedirectResponse(place.url(notice=decider.problem), 303)
        approved = skipped = 0
        for position, item in enumerate(items, start=1):
            number, version = item.split(":")
            proposal_id = int(number)
            row = store.get(proposal_id)
            if not row or not _sure([row]):
                skipped += 1  # unknown, decided since the page was loaded, or needs a person
                continue
            try:
                approve(store, crm, proposal_id, decider.name, version)
            except (NotWaiting, Changed):
                skipped += 1
                continue
            except Exception:
                log.exception("Proposal %d failed", proposal_id)
            if store.get(proposal_id).status != "approved":
                left = len(items) - position
                return RedirectResponse(place.url(approved=approved, skipped=skipped, done=proposal_id, left=left), 303)
            approved += 1
        return RedirectResponse(place.url(approved=approved, skipped=skipped), 303)

    @app.post("/proposals/{proposal_id}/approve")
    def approve_route(proposal_id: int, place: At, decider: Deciding, version: Annotated[str, Form()] = ""):
        return decide(proposal_id, place, decider, lambda: approve(store, crm, proposal_id, decider.name, version))

    @app.post("/proposals/{proposal_id}/reject")
    def reject_route(
        proposal_id: int,
        place: At,
        decider: Deciding,
        version: Annotated[str, Form()] = "",
        reason: Annotated[str, Form(max_length=500)] = "",
    ):
        return decide(
            proposal_id, place, decider, lambda: reject(store, proposal_id, decider.name, reason.strip(), version)
        )

    @app.post("/proposals/{proposal_id}/reopen")
    def reopen_route(proposal_id: int, place: At, decider: Deciding):
        if not store.get(proposal_id):
            raise HTTPException(404)
        if decider.problem:
            return RedirectResponse(place.url(id=proposal_id, notice=decider.problem), 303)
        notice = "reopened" if store.reopen(proposal_id, decider.name) else "again"
        return RedirectResponse(place.url(id=proposal_id, done=proposal_id, notice=notice), 303)

    @app.post("/reviewer")
    def set_reviewer(name: Annotated[str, Form()], place: At, id: Annotated[int | None, Form()] = None):
        cleaned = _clean_name(name)
        response = RedirectResponse(place.url(id=id, notice="" if cleaned else "bad_name"), 303)
        if cleaned:
            response.set_cookie("reviewer", quote(cleaned), max_age=31_536_000, httponly=True, samesite="strict")
        return response

    @app.get("/log", response_class=HTMLResponse)
    def show_log(
        request: Request,
        reviewer: Reviewer,
        since: Annotated[date | None, Depends(_since)],
        until: Annotated[date | None, Depends(_until)],
        who: str = "",
    ):
        entries = store.log()
        wanted = [
            e for e in entries
            if (not who or e.actor == who)
            and (not since or view.local(e.at).date() >= since)
            and (not until or view.local(e.at).date() <= until)
        ]  # fmt: skip
        return templates.TemplateResponse(request, "log.html", {
            "reviewer": reviewer,
            "days": [(day, list(found)) for day, found in groupby(wanted, key=lambda e: view.local(e.at).date())],
            "people": sorted({e.actor for e in entries}),
            "who": who,
            "since": since or "",
            "until": until or "",
        })  # fmt: skip

    @app.get("/crm/{account_id}")
    def open_in_crm(account_id: Annotated[str, PathParam(pattern=r"^[A-Za-z0-9]+$")]):
        # The CRM browser's address contains the token, so it stays out of the page itself.
        return RedirectResponse(f"{crm_browser_url}/{account_id}")

    return app


def main() -> None:
    site_url, token, db_path = settings()
    lock = only_instance(db_path)
    app = create_app(Store(db_path), CRM(site_url, token), f"{site_url}/crm/{token}/accounts")
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)
    lock.close()


if __name__ == "__main__":
    main()
