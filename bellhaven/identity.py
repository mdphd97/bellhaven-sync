"""What makes two records the same place: tidying values, comparing them, and following links.

Every comparison has three answers. True and False need a value on both sides; None means
one side is missing or unreadable, which is never evidence for or against anything.
"""

import math
import re
from collections.abc import Iterable
from functools import lru_cache
from typing import Literal

# Business policy: how the website's care offerings map to the CRM's care types.
CARE_TYPES = {
    "Short-Term Rehabilitation & Nursing": "Skilled Nursing",
    "Assisted Living": "Assisted Living",
    "Memory Support": "Memory Care",
}

STREET_WORDS = {
    "n": "north", "s": "south", "e": "east", "w": "west",
    "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
    "ave": "avenue", "blvd": "boulevard", "cir": "circle", "ct": "court", "dr": "drive",
    "hwy": "highway", "ln": "lane", "pk": "pike", "pkwy": "parkway", "pl": "place",
    "rd": "road", "sq": "square", "st": "street", "ter": "terrace", "trl": "trail",
    "ste": "suite", "bldg": "building", "fl": "floor", "apt": "apartment",
}  # fmt: skip
UNITS = {"suite", "unit", "building", "floor", "apartment"}

# Spellings of the same word in a facility's name, and words that carry no meaning in one.
NAME_WORDS = {"rehab": "rehabilitation", "centre": "center", "ctr": "center"}
FILLER = {"of", "at", "the", "and"}

TEXT_FIELDS = (
    "account_id", "name", "parent_id", "parent_name", "billing_street", "billing_city", "billing_state",
    "billing_zip", "care_type", "status", "phone", "chow_current_account", "duplicate_of_account", "note",
)  # fmt: skip
LINKS = ("duplicate_of_account", "chow_current_account")

Billing = Literal["protected", "clear", "unknown"]


def tidy(account: dict) -> dict:
    """The account with every text field present, so that a missing one reads as blank."""
    blank = dict.fromkeys(TEXT_FIELDS, "") | {"lifetime_revenue": None, "outstanding_ar": None}
    return blank | {k: "" if v is None and k in TEXT_FIELDS else v for k, v in account.items()}


# The same few hundred names and streets are compared with each other over and over.
tidied = lru_cache(maxsize=20_000)


def words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]", " ", text.replace("&", " and ").replace(".", "").lower()).split()


@tidied
def norm_street(street: str) -> str:
    return " ".join(STREET_WORDS.get(word, word) for word in words(street))


@tidied
def building(street: str) -> str:
    """The street without its suite or unit."""
    parts = norm_street(street).split()
    cut = next((i for i, word in enumerate(parts) if word in UNITS and i), len(parts))
    return " ".join(parts[:cut])


@tidied
def norm_name(name: str) -> str:
    return " ".join(words(name))


@tidied
def _core(name: str) -> str:
    return "".join(NAME_WORDS.get(w, w) for w in words(name) if w not in FILLER)


def same_wording(a: str, b: str) -> bool:
    """True if two names differ only in spelling, punctuation or small words."""
    return bool(_core(a)) and _core(a) == _core(b)


def norm_zip(value: str) -> str:
    return value.strip()[:5]


def is_po_box(street: str) -> bool:
    return norm_street(street).startswith(("po box", "p o box"))


@tidied
def phone_parts(raw: str) -> tuple[str, str] | None:
    """A US number as (ten digits, extension), or None if it is not one."""
    extension = re.search(r"(?:ext\.?|extension|x|#)\s*(\d{1,6})\s*$", raw or "", re.IGNORECASE)
    digits = re.sub(r"\D", "", raw[: extension.start()] if extension else raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return (digits, extension[1] if extension else "") if len(digits) == 10 else None


def same_phone(a: str, b: str) -> bool | None:
    mine, other = phone_parts(a), phone_parts(b)
    if not mine or not other:
        return None
    if mine[0] != other[0]:
        return False
    # One switchboard with two extensions can serve two facilities.
    return None if mine[1] and other[1] and mine[1] != other[1] else True


def same_care(care_type: str, offerings: Iterable[str]) -> bool | None:
    """Whether the CRM's single care type is one of the services listed."""
    if not care_type or not offerings:
        return None
    if care_type in {CARE_TYPES.get(o) for o in offerings}:
        return True
    return None if any(o not in CARE_TYPES for o in offerings) else False


def same_town(account: dict, city: str, state: str) -> bool:
    return bool(city) and (account["billing_city"].lower(), account["billing_state"].upper()) == (
        city.lower(),
        state.upper(),
    )


def same_area(account: dict, city: str, state: str, zip_code: str) -> bool:
    return (bool(zip_code) and norm_zip(account["billing_zip"]) == norm_zip(zip_code)) or same_town(
        account, city, state
    )


def same_address(account: dict, street: str, city: str, state: str, zip_code: str) -> bool:
    mine = norm_street(account["billing_street"])
    return bool(mine) and mine == norm_street(street) and same_area(account, city, state, zip_code)


def is_amount(value: object) -> bool:
    """A usable balance. Missing, negative or not a number proves nothing, so it is never read as zero."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def billing(account: dict) -> Billing:
    """The billing SOP's test: revenue history AND unpaid AR means the account must not change parent."""
    amounts = [account.get("lifetime_revenue"), account.get("outstanding_ar")]
    if not all(is_amount(x) for x in amounts):
        return "unknown"
    return "protected" if all(x > 0 for x in amounts) else "clear"


def is_replaced(account: dict) -> bool:
    return any(account[link] for link in LINKS)


def is_current(account: dict) -> bool:
    return account["status"] != "Inactive" and not is_replaced(account)


def follow(by_id: dict[str, dict], account_id: str) -> tuple[str, str]:
    """Follow links to the record in use today. Returns (its id, what is wrong with the trail, if anything)."""
    seen = [account_id]
    while True:
        account = by_id.get(seen[-1])
        if not account:
            return seen[-1], f"the trail ends at {seen[-1]}, which does not exist"
        targets = {account[link] for link in LINKS if account[link]}
        if not targets:
            return seen[-1], "" if is_current(account) else f"the trail ends at {seen[-1]}, which is not in use"
        if len(targets) > 1:
            return seen[-1], f"{seen[-1]} points to two different accounts"
        following = targets.pop()
        if following in seen:
            return seen[-1], f"the links go round in a circle through {following}"
        seen.append(following)
