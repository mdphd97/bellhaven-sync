"""Made-up websites and CRMs for tests. Nothing here comes from the saved snapshot, and no expected result is
computed with the rules being tested."""

import html
from dataclasses import replace

import httpx
from conftest import FakeCRM

from bellhaven.apply import approve
from bellhaven.config import OPERATOR_PARENT
from bellhaven.run import run
from bellhaven.scrape import Location
from bellhaven.store import Store

NURSING, ASSISTED, MEMORY = "Short-Term Rehabilitation & Nursing", "Assisted Living", "Memory Support"
CRM_CARE = {NURSING: "Skilled Nursing", ASSISTED: "Assisted Living", MEMORY: "Memory Care"}
US = "OP"  # the operator's parent account
RIVAL, OTHER = "RV", "OT"  # two other owners


def location(name, street="12 Elm St", city="Fairview", state="OH", zip="44001", care=(ASSISTED,), admin="", phone=""):
    slug = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
    return Location(slug, name, street, city, state, zip, tuple(care), admin, phone)


def parent(account_id, name):
    return {**account(account_id, name), "billing_street": "", "billing_city": "", "billing_state": "", "billing_zip": "",
            "care_type": ""}  # fmt: skip


def account(account_id, name, owner="", street="12 Elm St", city="Fairview", state="OH", zip="44001",
            care="Assisted Living", phone="", status="Active", revenue=0, ar=0, **more):  # fmt: skip
    return {
        "account_id": account_id, "name": name, "parent_id": owner, "parent_name": "", "billing_street": street,
        "billing_city": city, "billing_state": state, "billing_zip": zip, "care_type": care, "status": status,
        "phone": phone, "lifetime_revenue": revenue, "outstanding_ar": ar, "chow_current_account": "",
        "duplicate_of_account": "", "note": "", "updated_at": "start", **more,
    }  # fmt: skip


def matching(loc, account_id, owner=US, **more):
    """An account that already agrees with the website in every way."""
    fields = {"street": loc.street, "city": loc.city, "state": loc.state, "zip": loc.zip, "phone": loc.phone,
              "care": CRM_CARE.get(loc.care[0], ""), **more}  # fmt: skip
    return account(account_id, fields.pop("name", loc.name), owner, **fields)


def contact(contact_id, account_id, name, title="Administrator", active=True):
    return {"contact_id": contact_id, "account_id": account_id, "name": name, "title": title, "is_active": active}


def pages(locations, per_page=16, total="same", listed="same", outside=(), about=""):
    """HTML with the website's structure. `outside` names locations linked only from the home page."""
    inside = [loc for loc in locations if loc.name not in outside]
    total = len(locations) if total == "same" else total
    listed = len(inside) if listed == "same" else listed
    chunks = [inside[i : i + per_page] for i in range(0, len(inside), per_page)] or [[]]
    made = {}
    for n, chunk in enumerate(chunks, start=1):
        cards = "".join(
            f'<div class="card"><h3><a href="/communities/{loc.slug}">{html.escape(loc.name)}</a></h3></div>'
            for loc in chunk
        )
        count = f" · {listed} communities listed" if listed is not None else ""
        following = f'<a href="/communities?page={n + 1}">Next →</a>' if n < len(chunks) else ""
        path = "/communities" if n == 1 else f"/communities?page={n}"
        made[path] = f'<p>Page {n} of {len(chunks)}{count}</p>{cards}<div class="pager">{following}</div>'
    links = "".join(
        f'<p>We are delighted to welcome <a href="/communities/{loc.slug}">{html.escape(loc.name)}</a>.</p>'
        for loc in locations if loc.name in outside
    )  # fmt: skip
    serving = f"<p>We proudly serve {total} communities.</p>" if total is not None else ""
    made |= {"/": f"<h1>Home</h1>{serving}{links}", "/about": f"<h1>About</h1><p>{about}</p>"}
    for loc in locations:
        badges = "".join(f'<span class="badge">{html.escape(c)}</span>' for c in loc.care)
        made[f"/communities/{loc.slug}"] = (
            f'<h1>{html.escape(loc.name)}</h1><dl class="detail"><dt>Address</dt><dd>{loc.street}<br>{loc.city}, {loc.state} '
            f"{loc.zip}</dd><dt>Care Offerings</dt><dd>{badges}</dd><dt>Administrator</dt><dd>{loc.admin}</dd>"
            f"<dt>Phone</dt><dd>{loc.phone}</dd></dl>"
        )
    return made


class World:
    """A website and a CRM that can change from one day to the next, and the tool's memory of them."""

    def __init__(self, tmp_path, locations, accounts, contacts=(), **website):
        self.store = Store(tmp_path / "world.db")
        parents = [
            parent(US, OPERATOR_PARENT),
            parent(RIVAL, "Rival Homes (Parent Account)"),
            parent(OTHER, "Other Care (Parent Account)"),
        ]
        self.crm = FakeCRM([*parents, *accounts], contacts)
        for row in self.crm.rows.values():
            row["parent_name"] = self.crm.rows[row["parent_id"]]["name"] if row["parent_id"] else ""
        self.locations, self.website, self.max_drop = list(locations), website, 10

    def run(self, **website):
        made = pages(self.locations, **{**self.website, **website})

        def serve(request):
            page = made.get(request.url.raw_path.decode())
            return httpx.Response(200, text=page) if page else httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(serve), base_url="https://site.test")
        return run(client, self.crm, self.store, self.max_drop)

    def rows(self, status=None):
        return self.store.list(status)

    def open(self):
        """{(kind, account id or facility name)} of everything waiting."""
        return {(r.proposal.kind, r.proposal.account_id or r.proposal.place["name"]) for r in self.rows("pending")}

    def one(self, kind, status="pending"):
        [row] = [r for r in self.rows(status) if r.proposal.kind == kind]
        return row

    def change(self, which, **fields):
        self.locations = [replace(loc, **fields) if loc.name == which else loc for loc in self.locations]


def agree(store, crm, proposal_id, actor="Sam"):
    """Approve like a reviewer who did the check that was asked for."""
    approve(store, crm, proposal_id, actor, confirmed=True, reason="Checked by phone")


def writes_to(crm, account_id):
    return [w for w in crm.writes if w[1] == account_id]
