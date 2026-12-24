"""Everything that describes this operator, this website and this CRM, and nothing that was observed in them."""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# The CRM's API has no account type, so a parent company is recognised by how it is named.
PARENT_SUFFIX = "(Parent Account)"
OPERATOR = "Bellhaven Senior Living"
OPERATOR_PARENT = f"{OPERATOR} {PARENT_SUFFIX}"

# The website's label for the person in charge, which is also the CRM's title for them.
ADMIN_TITLE = "Administrator"

DIRECTORY = "/communities"
# New communities are announced on these pages before they reach the directory.
SUPPLEMENTAL = ("/", "/about")


@dataclass(frozen=True)
class Limits:
    # A bigger drop than this since the last complete reading looks like a broken website, not like sales.
    max_drop_percent: float = 10
    # Older evidence than this can't be approved. The daily run is every 24 hours; this allows one late start.
    max_evidence_hours: float = 36


def _number(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = float("nan")
    if not low <= value <= high:
        raise SystemExit(f"{name} must be a number from {low:g} to {high:g}.")
    return value


def limits() -> Limits:
    load_dotenv()
    return Limits(
        max_drop_percent=_number("MAX_DROP_PERCENT", Limits.max_drop_percent, 0, 100),
        max_evidence_hours=_number("MAX_EVIDENCE_HOURS", Limits.max_evidence_hours, 1, 24 * 14),
    )


def database() -> str:
    load_dotenv()
    return os.environ.get("DB_PATH") or "bellhaven.db"


def settings() -> tuple[str, str, str]:
    """Return (site url, CRM token, database path) from the environment or .env."""
    load_dotenv()
    token = os.environ.get("CRM_TOKEN", "").strip()
    if not token:
        raise SystemExit("CRM_TOKEN is not set. Copy .env.example to .env and fill it in.")
    site = (os.environ.get("SITE_URL") or "https://analyst-assessment-production.up.railway.app").rstrip("/")
    if not site.startswith("https://"):
        raise SystemExit("SITE_URL must start with https://, because the token is sent to it.")
    return site, token, database()
