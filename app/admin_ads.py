"""WhatsApp ads dashboard (/admin/ads), 21 Nov 2026.

One light endpoint for click-to-WhatsApp leads over any IST date range and ad
language: totals (spend, leads, logins, trials, subscriptions, costs), one row
per day that opens into four 6-hour slots, a per-language table with a budget
hint, and trials / payments by hour of day. Ad leads are a few thousand rows,
so they are read once a minute and everything is counted in Python; the page
never waits on the big messages table.

Attribution is the same as the main dashboard: a lead counts on the day of
their first ad click, a login / trial / subscription on its own day, and only
when it came after that first click.
"""
import time
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

from app import admin, product
from app.db import pool

router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))
LANGS = product.LANGS
_cache: dict[str, tuple[float, object]] = {}
TTL = 60.0
MATURE_DAYS = 6          # a lead day's payments are counted as final after this


async def _memo(key: str, fn):
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < TTL:
        return hit[1]
    val = await fn()
    _cache[key] = (time.monotonic(), val)
    return val


async def _leads():
    async with pool().acquire() as con:
        return [dict(r) for r in await con.fetch(
            """SELECT u.ctwa_first_at AS came, COALESCE(u.ctwa_language, '""" + product.DEFAULT_LANG + """') AS lang,
                      (u.stage IS NOT NULL AND u.stage <> 'goal_ask') AS talked,
                      COALESCE(s.signup_date, s.first_seen_in_sheet) AS login, s.trial_start, s.sub_start
                 FROM users u LEFT JOIN user_segments s USING (phone)
                WHERE u.ctwa_first_at IS NOT NULL""")]


async def _spend():
    async with pool().acquire() as con:
        camp = {r["campaign_id"]: r["language"] for r in await con.fetch(
            "SELECT DISTINCT campaign_id, language FROM ctwa_ads")}
        for c in admin.CTWA_CAMPAIGN_IDS:
            camp.setdefault(c, product.DEFAULT_LANG)
        hourly = [dict(r) for r in await con.fetch(
            "SELECT hour, campaign_id, spend_inr::float AS spend, link_clicks FROM ad_spend_hourly")]
        daily = [dict(r) for r in await con.fetch(
            "SELECT day, campaign_id, spend_inr::float AS spend, link_clicks FROM ad_spend_daily")]
        synced = await con.fetchval("SELECT max(updated_at) FROM ad_spend_daily")
    return camp, hourly, daily, synced


async def _fresh():
    """How far the data reaches: newest trial in the sheet, last / next syncs."""
    async with pool().acquire() as con:
        r = await con.fetchrow(
            """SELECT (SELECT max(trial_start) FROM user_segments WHERE trial_start <= NOW()) AS trial_upto,
                      (SELECT max(sub_start) FROM user_segments WHERE sub_start <= NOW()) AS sub_upto,
                      (SELECT max(finished_at) FROM segment_sync_runs WHERE status = 'ok') AS sheet_read,
                      (SELECT sheet_max_updated_at FROM segment_sync_runs WHERE status = 'ok'
                        AND sheet_max_updated_at IS NOT NULL ORDER BY id DESC LIMIT 1) AS sheet_edited""")
    return dict(r)


async def _app_hours(d0: datetime, d1: datetime):
    """Whole app: trials and subscriptions by IST hour of day in the range."""
    async with pool().acquire() as con:
        rows = await con.fetch(
            """SELECT 't' AS k, extract(hour FROM trial_start AT TIME ZONE 'Asia/Kolkata')::int AS h, count(*) AS n
                 FROM user_segments WHERE trial_start >= $1 AND trial_start < $2 GROUP BY 2
               UNION ALL
               SELECT 's', extract(hour FROM sub_start AT TIME ZONE 'Asia/Kolkata')::int, count(*)
                 FROM user_segments WHERE sub_start >= $1 AND sub_start < $2 GROUP BY 2""", d0, d1)
    t, s = [0] * 24, [0] * 24
    for r in rows:
        (t if r["k"] == "t" else s)[r["h"]] += r["n"]
    return {"trials": t, "subs": s}


def _blank():
    return {"spend": 0.0, "clicks": 0, "leads": 0, "talked": 0, "logins": 0, "trials": 0, "subs": 0}


def _costs(b: dict, mature: bool | None) -> dict:
    """mature=True/False for one day or slot; None for a range, whose ₹/paid
    uses only its mature days (spend_m / subs_m)."""
    sp = b["spend"]
    per = lambda n: round(sp / n) if sp and n else None  # noqa: E731
    b["spend"] = round(sp)
    b["cpl"] = round(sp / b["leads"], 1) if sp and b["leads"] else None
    b["cplogin"], b["cpt"] = per(b["logins"]), per(b["trials"])
    if mature is None:
        sm, nm = b.pop("spend_m", 0), b.pop("subs_m", 0)
        b["spend_m"], b["subs_m"] = round(sm), nm
        b["cps"] = round(sm / nm) if sm and nm else None
    else:
        b["cps"] = per(b["subs"]) if mature else None
    b["login_to_trial"] = round(100 * b["trials"] / b["logins"], 1) if b["logins"] else None
    return b


@router.get("/admin/api/ads")
async def ads_api(request: Request, frm: str = Query("", alias="from"), to: str = Query(""),
                  lang: str = Query("")):
    admin._guard(request)
    lang = lang if lang in LANGS else ""
    today = datetime.now(IST).date()
    try:
        f = date.fromisoformat(frm) if frm else today
        t = date.fromisoformat(to) if to else f
    except ValueError:
        f = t = today
    if t < f:
        f, t = t, f
    d0 = datetime(f.year, f.month, f.day, tzinfo=IST)
    d1 = datetime(t.year, t.month, t.day, tzinfo=IST) + timedelta(days=1)

    leads = await _memo("leads", _leads)
    camp, hourly, daily, synced = await _memo("spend", _spend)
    app_hours = await _memo(f"app_hours:{f}:{t}", lambda: _app_hours(d0, d1))
    fr = await _memo("fresh", _fresh)

    def inr(ts):
        return ts is not None and d0 <= ts < d1

    def ist(ts):
        return ts.astimezone(IST) if ts else None

    total, by_lang = _blank(), {lg: _blank() for lg in LANGS}
    days: dict[date, dict] = {}
    slots: dict[tuple, dict] = {}
    hours = {"trials": [0] * 24, "subs": [0] * 24}
    live = {"spend": 0.0, "leads": 0}

    # Like-for-like cut (23 Nov): the sheet's trials stop at its newest
    # trial, so spend and leads stop there too. Live spend / leads are shown apart.
    t_upto = fr["trial_upto"]
    cutting = bool(t_upto and d0 <= t_upto < d1)
    tday = ist(t_upto).date() if cutting else None
    cut_h = t_upto.replace(minute=0, second=0, microsecond=0) if cutting else None
    frac = (t_upto - cut_h).total_seconds() / 3600 if cutting else 1.0
    # Paid is counted per lead's ad-click day (cohort). A day's ₹/paid is shown
    # only once it is MATURE_DAYS old: trials are 3 days and payments land on
    # day 4-6, so younger days would read far too expensive.
    mature_to = today - timedelta(days=MATURE_DAYS)

    def mature(d: date) -> bool:
        return d <= mature_to

    def bump(ts, lg, field, n=1):
        """Count one event at IST time ts for language lg."""
        k = ist(ts)
        by_lang[lg][field] += n
        if mature(k.date()) and field in ("spend", "subs"):
            by_lang[lg][field + "_m"] = by_lang[lg].get(field + "_m", 0) + n
        if lang and lg != lang:
            return
        total[field] += n
        if mature(k.date()) and field in ("spend", "subs"):
            total[field + "_m"] = total.get(field + "_m", 0) + n
        days.setdefault(k.date(), _blank())[field] += n
        slots.setdefault((k.date(), k.hour // 6), _blank())[field] += n

    def add_spend(lg, d: date, amt: float, clicks: int, slot: int | None):
        by_lang[lg]["spend"] += amt
        by_lang[lg]["clicks"] += clicks
        if mature(d):
            by_lang[lg]["spend_m"] = by_lang[lg].get("spend_m", 0) + amt
        if lang and lg != lang:
            return
        total["spend"] += amt
        total["clicks"] += clicks
        if mature(d):
            total["spend_m"] = total.get("spend_m", 0) + amt
        if slot is None:
            x = days.setdefault(d, _blank())
            x["spend"] += amt
            x["clicks"] += clicks

    # spend: daily rows for whole days; the cut day is rebuilt from its hours
    for r in daily:
        lg = camp.get(r["campaign_id"])
        if not lg or not (f <= r["day"] <= t):
            continue
        if not lang or lg == lang:
            live["spend"] += r["spend"] or 0
        if cutting and r["day"] >= tday:      # the cut day comes from its hours; later days are not comparable yet
            continue
        add_spend(lg, r["day"], r["spend"] or 0, r["link_clicks"] or 0, None)
    for r in hourly:
        lg = camp.get(r["campaign_id"])
        if not lg or not inr(r["hour"]):
            continue
        k = ist(r["hour"])
        w = 1.0
        if cutting and k.date() == tday:
            if r["hour"] > cut_h:
                continue
            if r["hour"] == cut_h:
                w = frac
            add_spend(lg, k.date(), (r["spend"] or 0) * w, round((r["link_clicks"] or 0) * w), None)
        if lang and lg != lang:
            continue
        s = slots.setdefault((k.date(), k.hour // 6), _blank())
        s["spend"] += (r["spend"] or 0) * w
        s["clicks"] += round((r["link_clicks"] or 0) * w)
    matched = total["spend"] if cutting else None

    for u in leads:
        lg = u["lang"] if u["lang"] in LANGS else product.DEFAULT_LANG
        came = u["came"]
        if inr(came):
            if not lang or lg == lang:
                live["leads"] += 1
            if cutting and came > t_upto:
                continue
            bump(came, lg, "leads")
            if u["talked"]:
                bump(came, lg, "talked")
            if u["sub_start"] and u["sub_start"] >= came:
                bump(came, lg, "subs")          # cohort: paid, on the day they came
        if u["login"] and u["login"] >= came and inr(u["login"]):
            bump(u["login"], lg, "logins")
        if u["trial_start"] and u["trial_start"] >= came and inr(u["trial_start"]):
            bump(u["trial_start"], lg, "trials")
            if not lang or lg == lang:
                hours["trials"][ist(u["trial_start"]).hour] += 1
        if u["sub_start"] and u["sub_start"] >= came and inr(u["sub_start"]):
            if not lang or lg == lang:
                hours["subs"][ist(u["sub_start"]).hour] += 1

    day_rows = []
    for d in sorted(days, reverse=True):
        if not any(days[d][k] for k in ("spend", "leads", "logins", "trials", "subs")):
            continue
        dm = mature(d)
        row = _costs(days[d], dm)
        row["day"] = d.isoformat()
        row["mature_on"] = None if dm else (d + timedelta(days=MATURE_DAYS)).isoformat()
        row["slots"] = []
        for q in range(4):
            s = slots.get((d, q))
            if s:
                s = _costs(dict(s), dm)
                s["slot"] = f"{q * 6:02d}:00–{q * 6 + 6:02d}:00"
                row["slots"].append(s)
        day_rows.append(row)

    langs = []
    for lg in LANGS:
        b = _costs(by_lang[lg], None)
        b["lang"] = lg
        if b["spend"] or b["leads"]:
            langs.append(b)
    # budget hint: among languages with enough trials, cheapest trial gets more money
    ok = [b for b in langs if b["cpt"] and b["trials"] >= 3]
    if len(ok) >= 2:
        best = min(ok, key=lambda b: b["cpt"])
        worst = max(ok, key=lambda b: b["cpt"])
        best["hint"] = "up"
        if worst is not best:
            worst["hint"] = "down"
    for b in langs:
        if b["spend"] and not b["trials"] and b["spend"] >= 500:
            b["hint"] = "down"

    return {
        "from": f.isoformat(), "to": t.isoformat(), "lang": lang,
        "total": _costs(total, None), "days": day_rows,
        "live": {"spend": round(live["spend"]), "leads": live["leads"],
                 "cpl": round(live["spend"] / live["leads"], 1) if live["leads"] else None},
        "mature_to": mature_to.isoformat(), "mature_days": MATURE_DAYS, "langs": langs,
        "hours": hours, "app_hours": app_hours,
        "spend_synced": synced.isoformat() if synced else None,
        "fresh": _fresh_block(fr, synced, d1, total, matched),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _fresh_block(fr: dict, synced, d1: datetime, total: dict, matched) -> dict:
    from app import ad_sync
    from app.config import settings
    now = datetime.now(timezone.utc)
    iso = lambda x: x.isoformat() if x else None  # noqa: E731
    t_upto, read = fr["trial_upto"], fr["sheet_read"]
    lag = (now - t_upto) if t_upto else None
    every = settings.SEGMENT_SYNC_MINUTES or 10
    next_sheet = read + timedelta(minutes=every) if read else None
    while next_sheet and next_sheet < now:
        next_sheet += timedelta(minutes=every)
    complete = bool(t_upto and t_upto >= d1)
    final_at = None if complete or not lag else d1 + lag
    trials = total["trials"]
    return {
        "trial_upto": iso(t_upto), "sub_upto": iso(fr["sub_upto"]), "lag_min": round(lag.total_seconds() / 60) if lag else None,
        "sheet_read": iso(read), "sheet_edited": iso(fr["sheet_edited"]), "next_sheet": iso(next_sheet),
        "spend_upto": iso(synced), "next_spend": iso(synced + timedelta(minutes=ad_sync.SYNC_MIN) if synced else None),
        "complete": complete, "final_at": iso(final_at),
        "matched_spend": round(matched) if matched is not None else None,
        "matched_cpt": round(matched / trials) if matched and trials else None,
    }


@router.get("/admin/api/health")
async def health(request: Request):
    """What could choke: database size / connections / long queries / dead rows,
    the app's DB pool, process memory and send backlogs."""
    admin._guard(request)
    import resource
    async with pool().acquire() as con:
        db = dict(await con.fetchrow(
            """SELECT pg_database_size(current_database()) AS db_bytes,
                      (SELECT count(*) FROM pg_stat_activity) AS connections,
                      (SELECT count(*) FROM pg_stat_activity WHERE state='active'
                          AND now() - query_start > INTERVAL '30 seconds') AS long_queries,
                      (SELECT count(*) FROM template_sends WHERE status='queued') AS queued_templates,
                      (SELECT max(finished_at) FROM segment_sync_runs WHERE status='ok') AS last_sheet_sync,
                      (SELECT max(created_at) FROM messages WHERE direction='inbound') AS last_inbound"""))
        tables = [dict(r) for r in await con.fetch(
            """SELECT relname AS t, n_live_tup AS rows, n_dead_tup AS dead,
                      pg_total_relation_size(relid) AS bytes, last_autovacuum
                 FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 8""")]
    p = pool()
    return {
        "db": {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in db.items()},
        "tables": [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in t.items()} for t in tables],
        "pool": {"size": p.get_size(), "idle": p.get_idle_size(), "max": p.get_max_size()},
        "rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024),
        "cache_keys": len(admin._CACHE) + len(_cache),
        "ad_sync": __import__("app.ad_sync", fromlist=["last"]).last,
    }


@router.get("/admin/ads")
async def ads_page(request: Request):
    """The ads page is the Acquisition tab of the homepage."""
    return RedirectResponse("/admin#Acquisition", status_code=302)
