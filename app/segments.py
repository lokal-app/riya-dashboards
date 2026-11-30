"""Learner segments, mirrored from a BigQuery → Google Sheet export.

The sheet (tab `riya_user_segments_master`) is cumulative: one row per phone,
rows are never removed, a learner's row is rewritten in place when their status
changes, and `updated_at` moves with it. ~245k rows in Nov 2026, ~1,600 new a
day, Apps Script refresh hourly at :05 IST. All timestamps in the sheet are IST.

Segment priority is decided upstream:
    subscribed > trial_active > sub_cancelled > trial_cancelled
               > trial_expired > login_no_trial

Sync strategy (hourly at :20, see `scheduler`):
  * page through the tab 20k rows at a time with the Sheets API (service
    account from GOOGLE_SA_JSON / GOOGLE_APPLICATION_CREDENTIALS, read-only);
  * keep only rows whose `updated_at` is newer than the copy in Postgres;
  * COPY the survivors into a temp table and merge. The first run loads all
    rows (~2-3 min); later runs touch a few hundred.
A `full=True` run skips the newer-than filter and rewrites every row.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import service_account
from loguru import logger

from app import product
from app.config import settings
from app.db import pool

IST = timezone(timedelta(hours=5, minutes=30))
SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
PAGE_ROWS = 20_000

# Sheet columns, in order. The header row is checked against this on every run
# so a silent column shuffle upstream fails loudly instead of mis-filing data.
SHEET_COLUMNS = [
    "phone", "user_id", "name", "app_language", "segment", "segment_since",
    "signup_date", "last_active", "plan", "trial_start", "trial_end",
    "sub_start", "sub_end", "cancel_date", "updated_at", "first_seen_in_sheet",
]
DB_COLUMNS = [
    "phone", "app_user_id", "name", "app_language", "segment", "segment_since",
    "signup_date", "last_active", "plan", "trial_start", "trial_end",
    "sub_start", "sub_end", "cancel_date", "sheet_updated_at", "first_seen_in_sheet",
]
SEGMENTS = {
    "subscribed", "trial_active", "sub_cancelled",
    "trial_cancelled", "trial_expired", "login_no_trial",
}
LANGUAGES = set(product.LANGS)

_creds: service_account.Credentials | None = None
_lock = asyncio.Lock()


# ------------------------------------------------------------------ auth

def _load_creds() -> service_account.Credentials:
    path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not path or not os.path.exists(path):
        raise RuntimeError(
            "no service account: set GOOGLE_SA_JSON (Fly) or "
            "GOOGLE_APPLICATION_CREDENTIALS (local)"
        )
    return service_account.Credentials.from_service_account_file(path, scopes=SCOPES)


def _token_blocking() -> str:
    global _creds
    if _creds is None:
        _creds = _load_creds()
    if not _creds.valid:
        _creds.refresh(GoogleRequest())
    return _creds.token


async def _token() -> str:
    return await asyncio.to_thread(_token_blocking)


def service_account_email() -> str | None:
    """Who the sheet has to be shared with (shown by /api/segments/stats)."""
    try:
        return _load_creds().service_account_email
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------- parsing

def _parse_ts(raw: str | None) -> datetime | None:
    """Sheet timestamps are IST strings like '2026-11-05 4:02:36'."""
    if not raw:
        return None
    s = str(raw).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%d/%m/%Y %H:%M:%S", "%m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _norm_phone(raw: str | None) -> str | None:
    """'+919876543210' -> '919876543210' (users.phone has no '+')."""
    if not raw:
        return None
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 10:            # bare Indian mobile
        digits = "91" + digits
    return digits if 11 <= len(digits) <= 15 else None


def _row_to_record(row: list) -> tuple | None:
    cells = list(row) + [""] * (len(SHEET_COLUMNS) - len(row))
    r = dict(zip(SHEET_COLUMNS, cells))
    phone = _norm_phone(r["phone"])
    segment = (r["segment"] or "").strip()
    if not phone or segment not in SEGMENTS:
        return None
    lang = (r["app_language"] or "").strip().lower() or None
    if lang not in LANGUAGES:
        lang = None
    try:
        app_user_id = int(str(r["user_id"]).strip()) if str(r["user_id"]).strip() else None
    except ValueError:
        app_user_id = None
    name = (r["name"] or "").strip()[:100] or None
    if name and name.isdigit():       # the sheet sometimes carries an id here
        name = None
    return (
        phone, app_user_id, name, lang, segment,
        _parse_ts(r["segment_since"]), _parse_ts(r["signup_date"]),
        _parse_ts(r["last_active"]), (r["plan"] or "").strip()[:80] or None,
        _parse_ts(r["trial_start"]), _parse_ts(r["trial_end"]),
        _parse_ts(r["sub_start"]), _parse_ts(r["sub_end"]),
        _parse_ts(r["cancel_date"]), _parse_ts(r["updated_at"]),
        _parse_ts(r["first_seen_in_sheet"]),
    )


# ---------------------------------------------------------------- sheets

async def _fetch_rows(client: httpx.AsyncClient, first_row: int, last_row: int) -> list[list]:
    rng = f"'{settings.SEGMENT_SHEET_TAB}'!A{first_row}:P{last_row}"
    url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/"
        f"{settings.SEGMENT_SHEET_ID}/values/{quote(rng, safe='')}"
    )
    for attempt in range(3):
        try:
            resp = await client.get(
                url,
                params={"valueRenderOption": "FORMATTED_VALUE",
                        "dateTimeRenderOption": "FORMATTED_STRING",
                        "majorDimension": "ROWS"},
                headers={"Authorization": f"Bearer {await _token()}"},
                timeout=180,
            )
            if resp.status_code in (429, 500, 502, 503) and attempt < 2:
                await asyncio.sleep(5 * (attempt + 1))
                continue
            if resp.status_code == 403:
                raise RuntimeError(
                    f"sheet not readable by {service_account_email()}: share it as Viewer "
                    f"({resp.text[:200]})"
                )
            resp.raise_for_status()
            return resp.json().get("values", [])
        except httpx.TransportError:
            if attempt == 2:
                raise
            await asyncio.sleep(5 * (attempt + 1))
    return []


# -------------------------------------------------------------- postgres

# Last-seen sheet_updated_at per phone, kept in memory between runs. Reading
# all ~270k rows from Postgres on every 10-minute run cost ~1.5 GB/day of network
# transfer and tripped the free plan's 5 GB/month limit (17 Nov 2026); now the
# table is read once per process start and updated as rows are merged.
_KNOWN: dict[str, datetime | None] = {}


async def _known_updated_at() -> dict[str, datetime | None]:
    if _KNOWN:
        return _KNOWN
    async with pool().acquire() as con:
        rows = await con.fetch("SELECT phone, sheet_updated_at FROM user_segments")
    _KNOWN.update({r["phone"]: r["sheet_updated_at"] for r in rows})
    return _KNOWN


_MERGE_SQL = f"""
WITH up AS (
    INSERT INTO user_segments ({", ".join(DB_COLUMNS)}, synced_at)
    SELECT {", ".join(DB_COLUMNS)}, NOW() FROM seg_in
    ON CONFLICT (phone) DO UPDATE SET
        {", ".join(f"{c} = EXCLUDED.{c}" for c in DB_COLUMNS if c != "phone")},
        synced_at = NOW()
    RETURNING 1
)
SELECT count(*) FROM up
"""


async def _merge(records: list[tuple]) -> int:
    if not records:
        return 0
    async with pool().acquire() as con:
        async with con.transaction():
            await con.execute(
                "CREATE TEMP TABLE seg_in (LIKE user_segments INCLUDING DEFAULTS) ON COMMIT DROP"
            )
            await con.copy_records_to_table("seg_in", records=records, columns=DB_COLUMNS)
            return int(await con.fetchval(_MERGE_SQL))


# ------------------------------------------------------------------ sync

async def sync(full: bool = False) -> dict:
    """One pass over the sheet. Returns a small report; also logged to
    segment_sync_runs. Concurrent calls return {"status": "busy"}."""
    if _lock.locked():
        return {"status": "busy"}
    async with _lock:
        async with pool().acquire() as con:
            # A deploy or restart mid-run leaves a row stuck at 'running'; close it
            # out so the dashboard doesn't show a sync that no longer exists.
            await con.execute(
                """UPDATE segment_sync_runs
                      SET status='error', finished_at=NOW(), error='interrupted (process restarted)'
                    WHERE status='running' AND started_at < NOW() - INTERVAL '10 minutes'"""
            )
            run_id = await con.fetchval(
                "INSERT INTO segment_sync_runs (full_load) VALUES ($1) RETURNING id", full
            )
        started = datetime.now(timezone.utc)
        seen = upserted = skipped = 0
        max_updated: datetime | None = None
        try:
            known = {} if full else await _known_updated_at()
            async with httpx.AsyncClient() as client:
                first = 1
                while True:
                    rows = await _fetch_rows(client, first, first + PAGE_ROWS - 1)
                    if first == 1:
                        header = [str(c).strip() for c in (rows[0] if rows else [])]
                        if header[: len(SHEET_COLUMNS)] != SHEET_COLUMNS:
                            raise RuntimeError(f"sheet header changed: {header}")
                        rows = rows[1:]
                    if not rows:
                        break
                    batch: list[tuple] = []
                    for row in rows:
                        rec = _row_to_record(row)
                        if rec is None:
                            skipped += 1
                            continue
                        seen += 1
                        upd = rec[14]
                        if upd and (max_updated is None or upd > max_updated):
                            max_updated = upd
                        if not full and rec[0] in known:
                            have = known[rec[0]]
                            if upd is not None and have is not None and upd <= have:
                                continue
                        batch.append(rec)
                    # The same phone can appear twice only if upstream slipped;
                    # keep the newest so COPY + merge never sees a duplicate key.
                    dedup: dict[str, tuple] = {}
                    for rec in batch:
                        prev = dedup.get(rec[0])
                        if prev is None or (rec[14] or IST.min) >= (prev[14] or IST.min):
                            dedup[rec[0]] = rec
                    upserted += await _merge(list(dedup.values()))
                    for rec in dedup.values():
                        _KNOWN[rec[0]] = rec[14]
                    logger.info(f"segments: rows {first}-{first + len(rows) - 1} read, "
                                f"{len(dedup)} changed")
                    if len(rows) < PAGE_ROWS - (1 if first == 1 else 0):
                        break
                    first += PAGE_ROWS
            report = {
                "status": "ok", "run_id": run_id, "full": full, "rows_seen": seen,
                "rows_skipped": skipped, "rows_upserted": upserted,
                "sheet_max_updated_at": max_updated.isoformat() if max_updated else None,
                "seconds": round((datetime.now(timezone.utc) - started).total_seconds(), 1),
            }
            async with pool().acquire() as con:
                await con.execute(
                    """UPDATE segment_sync_runs
                          SET finished_at=NOW(), status='ok', rows_seen=$2,
                              rows_upserted=$3, sheet_max_updated_at=$4
                        WHERE id=$1""",
                    run_id, seen, upserted, max_updated,
                )
            logger.info(f"segments: sync ok {report}")
            return report
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"segments: sync failed: {exc}")
            async with pool().acquire() as con:
                await con.execute(
                    """UPDATE segment_sync_runs
                          SET finished_at=NOW(), status='error', rows_seen=$2,
                              rows_upserted=$3, error=$4
                        WHERE id=$1""",
                    run_id, seen, upserted, str(exc)[:1000],
                )
            return {"status": "error", "run_id": run_id, "error": str(exc)[:300],
                    "rows_seen": seen, "rows_upserted": upserted}


def _seconds_until_next_run() -> float:
    every = settings.SEGMENT_SYNC_MINUTES
    if every == 60:
        now = datetime.now(IST)
        nxt = now.replace(minute=settings.SEGMENT_SYNC_AT_MINUTE % 60, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(hours=1)
        return (nxt - now).total_seconds()
    return every * 60


async def scheduler() -> None:
    """Background loop started from the FastAPI lifespan."""
    if settings.SEGMENT_SYNC_MINUTES <= 0:
        logger.info("segments: sync disabled (SEGMENT_SYNC_MINUTES=0)")
        return
    await asyncio.sleep(20)   # let the webhook come up first
    while True:
        try:
            await sync()
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"segments: scheduler pass failed: {exc}")
        wait = _seconds_until_next_run()
        logger.info(f"segments: next sync in {wait / 60:.0f} min")
        await asyncio.sleep(wait)


# ---------------------------------------------------------------- lookup

async def lookup(phone: str) -> dict | None:
    """The learner's row, or None when the phone is not in the sheet (never
    logged into the app, or a non-Indian number)."""
    p = _norm_phone(phone) or phone
    async with pool().acquire() as con:
        row = await con.fetchrow("SELECT * FROM user_segments WHERE phone=$1", p)
    return dict(row) if row else None


async def stats() -> dict:
    async with pool().acquire() as con:
        counts = await con.fetch(
            """SELECT segment, COALESCE(app_language, '?') AS lang, count(*) AS n
                 FROM user_segments GROUP BY 1, 2 ORDER BY 1, 2"""
        )
        total = await con.fetchval("SELECT count(*) FROM user_segments")
        last = await con.fetchrow(
            "SELECT * FROM segment_sync_runs ORDER BY id DESC LIMIT 1"
        )
    by_segment: dict[str, dict[str, int]] = {}
    for r in counts:
        by_segment.setdefault(r["segment"], {})[r["lang"]] = r["n"]
    return {
        "total": total,
        "by_segment": by_segment,
        "last_run": {k: (v.isoformat() if isinstance(v, datetime) else v)
                     for k, v in dict(last).items()} if last else None,
        "service_account": service_account_email(),
        "sheet_id": settings.SEGMENT_SHEET_ID,
        "tab": settings.SEGMENT_SHEET_TAB,
    }
