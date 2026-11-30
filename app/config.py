"""Settings, read from the environment (.env locally)."""
import os

from dotenv import load_dotenv

load_dotenv()

_sa = os.getenv("GOOGLE_SA_JSON")
if _sa and not os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
    _path = "/tmp/gcp-sa.json"
    with open(_path, "w") as _f:
        _f.write(_sa)
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = _path


def _req(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


class Settings:
    DATABASE_URL = _req("DATABASE_URL", "postgresql://localhost:5432/riya_dash_demo")

    # login for /admin (no default: an unset token means nobody can log in)
    ADMIN_TOKEN = _req("ADMIN_TOKEN")
    ADMIN_PASSWORD = _req("ADMIN_PASSWORD")

    # Meta bill (pricing_analytics). Empty = the page shows an estimate instead.
    WA_ACCESS_TOKEN = _req("WA_ACCESS_TOKEN")
    WA_MESSAGING_ACCOUNT_ID = _req("WA_MESSAGING_ACCOUNT_ID")
    WA_API_VERSION = _req("WA_API_VERSION", "v21.0")

    # App users sheet (trials / subscriptions). 0 minutes = sync off.
    SEGMENT_SHEET_ID = _req("SEGMENT_SHEET_ID")
    SEGMENT_SHEET_TAB = _req("SEGMENT_SHEET_TAB", "riya_user_segments_master")
    SEGMENT_SYNC_MINUTES = int(_req("SEGMENT_SYNC_MINUTES", "0") or 0)
    SEGMENT_SYNC_AT_MINUTE = int(_req("SEGMENT_SYNC_AT_MINUTE", "20") or 0)


settings = Settings()
