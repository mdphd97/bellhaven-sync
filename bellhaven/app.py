"""The review page. Runs on this computer only."""

import logging
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode, urlsplit

import uvicorn
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from bellhaven.apply import NotWaiting, approve, reject
from bellhaven.config import settings
from bellhaven.crm import CRM
from bellhaven.match import Proposal
from bellhaven.store import Store

log = logging.getLogger("bellhaven")
HERE = Path(__file__).parent
Status = Literal["pending", "failed", "approved", "rejected", "superseded"]
Kind = Literal["", "update", "duplicate", "chow_create", "chow_link", "create", "review"]

STATUS_LABELS = {
    "pending": "Waiting", "failed": "Failed", "approved": "Approved", "rejected": "Rejected",
    "superseded": "No longer needed",
}  # fmt: skip
KIND_LABELS = {
    "": "All types", "update": "Correct", "duplicate": "Duplicate", "chow_create": "New owner: create and link",
    "chow_link": "New owner: link", "create": "Missing from CRM", "review": "Needs review",
}  # fmt: skip
FIELD_LABELS = {
    "name": "Name", "parent_id": "Parent", "billing_street": "Street", "billing_city": "City",
    "billing_state": "State", "billing_zip": "Zip", "care_type": "Care type", "status": "Status", "phone": "Phone",
    "note": "Note", "duplicate_of_account": "Duplicate of", "chow_current_account": "Current account (CHOW)",
}  # fmt: skip
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def change_rows(proposal: Proposal) -> list[dict]:
    """What approving would do, as before and after values."""
    before = proposal.before or {}
    rows = []
    for name, value in (proposal.create or proposal.changes).items():
        old = "" if proposal.create else before.get(name, "")
        if name == "parent_id":
            old, value = ("" if proposal.create else before.get("parent_name", "")), "Bellhaven Senior Living"
        rows.append({
            "label": FIELD_LABELS[name], "before": old or "None", "after": value or "None",
            "is_account": name in ("duplicate_of_account", "chow_current_account"),
        })  # fmt: skip
    return rows


def _same_origin(request: Request) -> bool:
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site in ("same-origin", "none")
    return urlsplit(request.headers.get("origin", "")).netloc == request.headers.get("host")


def create_app(store: Store, crm: CRM, crm_browser_url: str) -> FastAPI:
    store.recover()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"))
    templates = Jinja2Templates(directory=HERE / "templates")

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

    @app.get("/", response_class=HTMLResponse)
    def queue(
        request: Request,
        status: Status = "pending",
        kind: Kind = "",
        done: int | None = None,
        again: bool = False,
        approved: int | None = None,
        left: int = 0,
    ):
        everything = store.list()
        in_status = [r for r in everything if r.status == status]
        return templates.TemplateResponse(request, "index.html", {
            "rows": [r for r in in_status if kind in ("", r.proposal.kind)],
            "status": status,
            "kind": kind,
            "status_tabs": [(s, label, sum(r.status == s for r in everything)) for s, label in STATUS_LABELS.items()],
            "kind_tabs": [
                (k, label, sum(k in ("", r.proposal.kind) for r in in_status)) for k, label in KIND_LABELS.items()
            ],
            "kind_labels": KIND_LABELS,
            "status_labels": STATUS_LABELS,
            "done": store.get(done) if done else None,
            "again": again,
            "approved": approved,
            "left": left,
            "change_rows": change_rows,
        })  # fmt: skip

    def decide(proposal_id: int, status: str, kind: str, action) -> RedirectResponse:
        if not store.get(proposal_id):
            raise HTTPException(404)
        again = False
        try:
            action()
        except NotWaiting:
            again = True
        except Exception:
            # approve() has already recorded the failure, so show it in the queue instead of an error page.
            log.exception("Proposal %d failed", proposal_id)
        query = {"status": status, "kind": kind, "done": proposal_id} | ({"again": 1} if again else {})
        return RedirectResponse(f"/?{urlencode(query)}", 303)

    @app.post("/proposals/approve-all")
    def approve_all_route(
        ids: Annotated[list[int], Form()],
        status: Annotated[Status, Form()] = "pending",
        kind: Annotated[Kind, Form()] = "",
    ):
        """Approve the proposals that were on screen, one by one, stopping at the first that fails."""
        query: dict = {"status": status, "kind": kind, "approved": 0}
        for position, proposal_id in enumerate(ids, start=1):
            try:
                approve(store, crm, proposal_id)
            except NotWaiting:
                continue  # decided elsewhere since the page was loaded
            except Exception:
                log.exception("Proposal %d failed", proposal_id)
            if store.get(proposal_id).status != "approved":
                query |= {"done": proposal_id, "left": len(ids) - position}
                break
            query["approved"] += 1
        return RedirectResponse(f"/?{urlencode(query)}", 303)

    @app.post("/proposals/{proposal_id}/approve")
    def approve_route(proposal_id: int, status: Annotated[Status, Form()] = "pending", kind: Annotated[Kind, Form()] = ""):
        return decide(proposal_id, status, kind, lambda: approve(store, crm, proposal_id))

    @app.post("/proposals/{proposal_id}/reject")
    def reject_route(
        proposal_id: int,
        reason: Annotated[str, Form(max_length=500)] = "",
        status: Annotated[Status, Form()] = "pending",
        kind: Annotated[Kind, Form()] = "",
    ):
        return decide(proposal_id, status, kind, lambda: reject(store, proposal_id, reason.strip()))

    @app.get("/crm/{account_id}")
    def open_in_crm(account_id: Annotated[str, PathParam(pattern=r"^[A-Za-z0-9]+$")]):
        # The CRM browser's address contains the token, so it stays out of the page itself.
        return RedirectResponse(f"{crm_browser_url}/{account_id}")

    return app


def main() -> None:
    site_url, token, db_path = settings()
    app = create_app(Store(db_path), CRM(site_url, token), f"{site_url}/crm/{token}/accounts")
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)


if __name__ == "__main__":
    main()
