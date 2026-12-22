import os

from dotenv import load_dotenv


def settings() -> tuple[str, str, str]:
    """Return (site url, CRM token, database path) from the environment or .env."""
    load_dotenv()
    token = os.environ.get("CRM_TOKEN", "").strip()
    if not token:
        raise SystemExit("CRM_TOKEN is not set. Copy .env.example to .env and fill it in.")
    site = (os.environ.get("SITE_URL") or "https://analyst-assessment-production.up.railway.app").rstrip("/")
    if not site.startswith("https://"):
        raise SystemExit("SITE_URL must start with https://, because the token is sent to it.")
    return site, token, os.environ.get("DB_PATH") or "bellhaven.db"
