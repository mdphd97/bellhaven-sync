"""What is stored and shown: a proposal, a reviewer's answer to a question, and the outcome of one comparison."""

import hashlib
import json
from dataclasses import dataclass, field

from bellhaven.identity import norm_street


@dataclass
class Proposal:
    # update, address, duplicate, create, chow_create, chow_link, review, or question (which writes nothing)
    kind: str
    title: str
    reason: str
    evidence: list[dict]  # rows of {field, other, crm, agrees}, plus kept when comparing copies
    against: str = "Website"  # what the "other" column of the evidence is
    account_id: str | None = None
    changes: dict = field(default_factory=dict)
    create: dict | None = None
    before: dict | None = None  # the account as it was when this was proposed
    confidence: str = "high"  # how sure we are that the records are the same facility
    warnings: list[str] = field(default_factory=list)
    risk: str = "high"  # what it costs to be wrong, however sure we are
    basis: str = ""  # why the confidence is what it is
    place: dict = field(default_factory=dict)  # {key, name, city, state} of the facility
    target: dict | None = None  # the account this links to, as it was
    target_after: dict = field(default_factory=dict)  # what still has to change on that account first
    requires: str = ""  # fingerprint of the proposal that makes those changes
    confirm: str = ""  # a statement the reviewer has to tick before approving
    blocked: str = ""  # why it can't be approved at the moment
    contacts: list[dict] = field(default_factory=list)  # active contacts who would be left on a closed copy
    context: list[dict] = field(default_factory=list)  # what the website has published about the former owner
    options: list[dict] = field(default_factory=list)  # question: the accounts to choose from
    allow_none: bool = False  # question: "none of these" is a possible answer
    facts: dict = field(default_factory=dict)  # tidied evidence, compared between runs
    around: dict = field(default_factory=dict)  # facts of every other account that could be this facility
    separate: list[str] = field(default_factory=list)  # accounts a reviewer said are a different facility

    @property
    def fingerprint(self) -> str:
        """Identifies the decision being asked for, so a decided item is never asked again."""
        target = {k: v for k, v in self.changes.items() if k != "note"}
        if self.create:
            place = (norm_street(self.create["billing_street"]), self.create["billing_zip"])
            target = {"create_at": place, "parent": self.create["parent_id"]}
            if self.kind == "create" and self.place.get("shared"):
                target["facility"] = self.place["key"]  # another community on the website has the same address
        elif self.kind == "question":
            target = {"about": self.place["key"], "options": sorted(o["account_id"] for o in self.options)}
        key = json.dumps([self.kind, self.account_id, target], sort_keys=True)
        return hashlib.sha256(key.encode()).hexdigest()

    @property
    def evidence_fingerprint(self) -> str:
        """Changes when the facts do. Wording, spelling and exact dollar amounts don't count."""
        return hashlib.sha256(json.dumps(self.facts, sort_keys=True).encode()).hexdigest()[:16]

    @property
    def routine(self) -> bool:
        """Safe to approve together with others: sure, cheap to get wrong, and nothing left to check."""
        return (
            self.kind == "update"
            and (self.confidence, self.risk) == ("high", "low")
            and not (self.warnings or self.confirm or self.blocked or self.requires)
        )


@dataclass
class Choice:
    """A reviewer's answer to a question about one facility."""

    account_id: str  # "" means none of the options
    separate: list[str] = field(default_factory=list)  # accounts that are a different facility at the same address
    by: str = ""
    reason: str = ""
    facts: dict = field(default_factory=dict)  # what the reviewer was looking at
    offered: list[str] = field(default_factory=list)  # accounts not marked separate are other records of the same place


@dataclass
class Plan:
    """What one comparison of the website and the CRM found."""

    proposals: list[Proposal] = field(default_factory=list)
    clean: list[dict] = field(default_factory=list)  # accounts that are already right
    facilities: list[dict] = field(default_factory=list)  # {key, slug, name, category, account_id} per location
    suspended: list[str] = field(default_factory=list)  # accounts not judged because the reading was incomplete
    complete: bool = True  # False if an absent location may just not have been read
