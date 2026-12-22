import os

from dotenv import load_dotenv


def settings() -> tuple[str, str, str]:
    """Return (site url, CRM token, database path) from the environment or .env."""
    load_dotenv()
    token = os.environ.get("CRM_TOKEN", "")
    if not token:
        raise SystemExit("CRM_TOKEN is not set. Copy .env.example to .env and fill it in.")
    site = os.environ.get("SITE_URL", "https://analyst-assessment-production.up.railway.app").rstrip("/")
    return site, token, os.environ.get("DB_PATH", "bellhaven.db")
