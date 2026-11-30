"""product.toml: names, languages and rules of the product on this dashboard."""
import json
import os
import re
import tomllib
from pathlib import Path

PATH = Path(os.getenv("PRODUCT_FILE") or Path(__file__).resolve().parent.parent / "product.toml")
_C = tomllib.loads(PATH.read_text("utf-8"))
_D = _C.get("data", {})

NAME, APP = _C.get("name", "Bot"), _C.get("app_name", "app")
ACCENT, CURRENCY, LOCALE = _C.get("accent", "#00705b"), _C.get("currency", "₹"), _C.get("locale", "en-IN")
LANG_NAMES: dict[str, str] = _C["languages"]
LANGS = tuple(LANG_NAMES)
for _k in LANGS:                      # they end up inside SQL text
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,5}", _k):
        raise ValueError(f"product.toml: language key {_k!r}: 1-5 letters or digits")
DEFAULT_LANG = LANGS[0]
SQL_LANGS = ",".join(f"'{k}'" for k in LANGS)
START_DAY = str(_D.get("start_day", "auto"))
INSTALL_TO_LOGIN = float(_D.get("install_to_login", 0.7))
TRIAL_ENDS_DAYS = int(_D.get("trial_ends_days", 4))
REFRESH_S = int(_D.get("refresh_seconds", 600))
TOUCH = [(t["match"], t["label"]) for t in _C.get("touch", [])] or [("$nothing", "Other message")]
for _m, _l in TOUCH:
    re.compile(_m)
    if "'" in _m or "'" in _l:
        raise ValueError("product.toml: no ' in touch")
TOUCH_RX = "^(" + "|".join(m for m, _ in TOUCH) + ")"
_A = _C.get("meta_ads", {})
CAMPAIGN_CONTAINS = _A.get("campaign_contains", "")
LANGUAGE_CODES: dict[str, str] = _A.get("language_codes", {})


def kind_sql(v: str) -> str:
    return "CASE " + " ".join(f"WHEN {v} ~ '^({m})' THEN '{lb}'" for m, lb in TOUCH) + " ELSE 'Other message' END"


def brand(html: str) -> str:
    """Put this product's names into a page written for Riya."""
    from html import escape
    return html.replace("Sahi English", "\0APP").replace("Riya", escape(NAME)).replace("\0APP", escape(APP))


def page_json(first_day: str) -> str:
    return json.dumps({"name": NAME, "app": APP, "cur": CURRENCY, "loc": LOCALE, "langs": LANG_NAMES, "base": first_day,
                       "kinds": ["Template"] + list(dict.fromkeys(lb for _, lb in TOUCH))}).replace("</", "<\\/")
