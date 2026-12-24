"""Random websites, CRMs, decisions, hand edits and lost connections, checked against rules that must never break.

The checks look only at what was written and at the records themselves. They share no code with the matching rules.
To search longer:  RANDOM_DAYS=2000 uv run pytest tests/test_random_days.py -n auto
"""

import os
import random
from dataclasses import replace

import pytest
from builders import (
    ASSISTED,
    NURSING,
    OTHER,
    RIVAL,
    US,
    World,
    agree,
    contact,
    location,
    matching,
)

from bellhaven.apply import NotAllowed, NotWaiting, choose, defer, reject
from bellhaven.crm import Unconfirmed
from bellhaven.match import Choice
from bellhaven.verify import check

PEOPLE = ["Ann Lee", "Bo Diaz", "Cy Dunn", ""]


def phone(rng):
    return rng.choice(["", f"(330) 555-01{rng.randrange(8):02}"])


def random_location(rng, n):
    return location(f"Home {n}", f"{rng.randrange(1, 5)} Long Rd", zip="45001", care=[rng.choice([ASSISTED, NURSING])],
                    phone=phone(rng), admin=rng.choice(PEOPLE))  # fmt: skip


def random_account(rng, account_id, homes):
    loc = rng.choice(homes)
    money = rng.choice([(0, 0), (0, 0), (500, 0), (500, 50), (0, 50), (None, 0)])
    return matching(
        loc, account_id, rng.choice([US, US, RIVAL, OTHER, ""]), name=rng.choice([loc.name, loc.name, f"Old {account_id}"]),
        phone=rng.choice([loc.phone, phone(rng)]), status=rng.choice(["Active"] * 4 + ["Inactive"]),
        care=rng.choice(["Assisted Living", "Skilled Nursing", ""]), revenue=money[0], ar=money[1],
        street=rng.choice([loc.street] * 4 + ["PO Box 9"]),
    )  # fmt: skip


def number(value):
    return isinstance(value, int | float) and not isinstance(value, bool)


class Watched:
    """Judges every write at the moment it happens."""

    def __init__(self, world, rng):
        self.world, self.rng, self.crm = world, rng, world.crm
        self.update, self.create = world.crm.update, world.crm.create
        world.crm.update, world.crm.create = self.on_update, self.on_create

    def lost(self):
        return self.rng.random() < 0.15

    def on_update(self, account_id, fields):
        rows, before = self.crm.rows, dict(self.crm.rows[account_id])
        revenue, unpaid = before["lifetime_revenue"], before["outstanding_ar"]
        if "parent_id" in fields:
            assert number(revenue) and number(unpaid) and not (revenue > 0 and unpaid > 0), "moved a protected account"
        if number(revenue) and number(unpaid) and revenue > 0 and unpaid > 0 and before["parent_id"] != US:
            assert set(fields) == {"chow_current_account"}, "changed a protected account"
        for link in ("duplicate_of_account", "chow_current_account"):
            if link in fields:
                target = rows[fields[link]]
                assert fields[link] != account_id and target["status"] == "Active", "linked to an account not in use"
                assert not target["duplicate_of_account"] and not target["chow_current_account"], (
                    "linked to a replaced one"
                )
        if "duplicate_of_account" in fields:
            assert rows[fields["duplicate_of_account"]]["parent_id"] == US and fields["status"] == "Inactive"
        if not (number(revenue) and number(unpaid)) or (revenue > 0 and unpaid > 0):
            assert fields.get("status") != "Needs Review", "flagged an account whose balance is or may be protected"
        assert not {"lifetime_revenue", "outstanding_ar", "phone", "care_type"} & set(fields), "changed what it may not"
        return self.maybe_lose(lambda: self.update(account_id, fields))

    def on_create(self, fields):
        answers = self.world.store.choices().values()
        said_no = {i for c in answers for i in [*c.separate, c.account_id]}  # a reviewer gave these another meaning
        same = [
            a for a in self.crm.rows.values()
            if a["account_id"] not in said_no and a["name"] == fields["name"] and a["billing_street"] == fields["billing_street"] and a["parent_id"] == US
            and a["status"] == "Active" and not a["duplicate_of_account"] and not a["chow_current_account"]
        ]  # fmt: skip
        assert not same, f"created a second account for {fields['name']}"
        return self.maybe_lose(lambda: self.create(fields))

    def maybe_lose(self, write):
        if not self.lost():
            return write()
        if self.rng.random() < 0.5:
            write()  # saved, but the reply never arrives
        raise Unconfirmed("Could not reach the CRM (ReadTimeout).")


def decide(world, rng, row, willing=0.75):
    store = world.store
    try:
        if row.proposal.kind == "question" and row.status != "partial":
            options = [o["account_id"] for o in row.proposal.options if o["pickable"]] + (
                [""] if row.proposal.allow_none else []
            )
            if not options and willing == 1:
                reject(store, row.id, "Sam", "Looked into it, and it stays as it is")
            elif options and rng.random() < willing:
                answer = rng.choice(options)
                others = [o for o in options if o not in (answer, "")]
                choose(store, row.id, Choice(answer, [o for o in others if rng.random() < 0.3], "Sam", "Looked it up"))
            else:
                defer(store, row.id, "Sam")
        elif rng.random() < willing or row.status == "partial":
            agree(store, world.crm, row.id)
        else:
            rng.choice([reject, defer])(store, row.id, "Sam", "Not now")
    except (NotAllowed, NotWaiting):
        pass


def edit_by_hand(world, rng, homes, day):
    # Left alone: accounts that must stay as they are, or that a half-saved change is waiting for. Reporting those is right.
    linked = {a["chow_current_account"] for a in world.crm.rows.values()} | {
        i for r in world.rows("partial") for i in (r.created_id, r.proposal.account_id)
    }
    rows = [
        a
        for a in world.crm.rows.values()
        if a["billing_street"] and not a["chow_current_account"] and a["account_id"] not in linked
    ]
    kind = rng.randrange(6)
    if kind == 0 or not rows:
        added = random_account(rng, f"HAND{day}", homes)
        world.crm.rows[added["account_id"]] = {**added, "parent_name": ""}
    elif kind == 1:
        rng.choice(rows)["phone"] = phone(rng)
    elif kind == 2:
        rng.choice(rows).update(lifetime_revenue=rng.choice([0, 500]), outstanding_ar=rng.choice([0, 50]))
    elif kind == 3:
        if not (row := rng.choice(rows))["duplicate_of_account"]:  # reviving a closed copy is for a person to undo
            row["status"] = rng.choice(["Active", "Inactive"])
    elif kind == 4:
        world.crm.people.append(contact(f"C{day}", rng.choice(rows)["account_id"], rng.choice(PEOPLE[:3])))


def change_website(world, rng, day):
    kind = rng.randrange(4)
    if kind == 0 and len(world.locations) > 2:
        world.locations.remove(rng.choice(world.locations))
    elif kind == 1:
        world.locations.append(random_location(rng, 100 + day))
    elif kind == 2:
        i = rng.randrange(len(world.locations))
        world.locations[i] = replace(world.locations[i], name=f"New {day}")


def by_eye(world):
    """What a person would call finished: one active Bellhaven account with the right name for every community."""
    current = [a for a in world.crm.rows.values() if not a["duplicate_of_account"] and not a["chow_current_account"]]
    return all(
        any(a["name"] == loc.name and a["parent_id"] == US and a["status"] == "Active" for a in current)
        for loc in world.locations
    )


@pytest.mark.parametrize("seed", range(int(os.environ.get("RANDOM_DAYS", "40"))))
def test_random_days(tmp_path, seed):
    rng = random.Random(seed)
    homes = [random_location(rng, n) for n in range(rng.randrange(2, 6))]
    accounts = [random_account(rng, f"A{n}", homes) for n in range(rng.randrange(0, 8))]
    people = [
        contact(f"P{n}", a["account_id"], rng.choice(PEOPLE[:3]), rng.choice(["Administrator", "Nurse"]))
        for n, a in enumerate(accounts)
        if rng.random() < 0.5
    ]
    world = World(tmp_path, homes, accounts, people)
    world.max_drop = 100
    watched = Watched(world, rng)
    for day in range(6):
        world.run()
        assert world.run()["new"] == 0, "the same facts were proposed twice"
        waiting = [r for r in world.rows() if r.status in ("pending", "failed", "partial")]
        for row in rng.sample(waiting, len(waiting)):
            decide(world, rng, row)
            if rng.random() < 0.1:
                edit_by_hand(world, rng, homes, f"{day}x{row.id}")
        if rng.random() < 0.5:
            edit_by_hand(world, rng, homes, day)
        if rng.random() < 0.4:
            change_website(world, rng, day)

    # From here everything works and every item is approved: it has to come to an end, and the end has to be right.
    watched.lost = lambda: False
    for a in world.crm.rows.values():
        for amount in ("lifetime_revenue", "outstanding_ar"):
            a[amount] = a[amount] or 0
    for _ in range(25):
        world.run()
        for row in world.rows():
            left_alone = row.proposal.kind == "question" and not row.proposal.options and not row.proposal.allow_none
            if (
                row.status == "deferred"
                or row.drifted
                or (row.status == "rejected" and (row.new_evidence or not left_alone))
            ):
                world.store.reopen(row.id, "Sam")
        world.run()
        waiting = [r for r in world.rows() if r.status in ("pending", "failed", "partial")]
        if not waiting:
            break
        for row in waiting:
            decide(world, rng, row, willing=1)
    assert not waiting, [(r.status, r.proposal.title, r.result) for r in waiting]
    report = check(world.store.latest().site, world.crm.accounts(), world.crm.contacts(), world.store)
    assert by_eye(world) or report.quality != "CLEAN"
    assert report.exit_code() == 0, [f.text for f in report.findings]
