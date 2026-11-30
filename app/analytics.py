"""Home dashboard (/): acquisition and retargeting side by side.

Counting rules
  * A learner's trial has exactly one owner, in this order:
      Ads          the trial came within 7 days of the first ad click
      Retargeting  a delivered template / reminder / push reached them in the 7
                   days before the trial; the last one gets the credit
      Ads (late)   came from an ad earlier and nothing else reached them
      Organic      had chatted with Riya before, nothing in the last 7 days
  * The day is the ad click day (Ads) or the message day (Retargeting).
    D0 / D3 / D7: Ads = same IST day / within 3 / within 7 days after the click
    day; Retargeting = within 24 h / 3 days / 7 days of the message.
  * Ad spend, leads and logins are exactly the numbers of admin_ads.ads_api
    (spend and leads stop at the newest trial in the app sheet).

The heavy reads run in the background (loop(), leader pod only) into an_touch /
an_trial / an_meta; requests read only those.
"""
import asyncio
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from loguru import logger

from app import admin, admin_ads, product
from app.config import settings
from app.db import pool, slow_pool

router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))
LANGS = product.LANGS
FIRST = datetime.now(IST).date() - timedelta(days=29)   # set_first() replaces it at start
# Installs are not tracked, so cost per install is an estimate from logins.
INSTALL_TO_LOGIN = product.INSTALL_TO_LOGIN
EVERY_S = product.REFRESH_S
TOUCH_RX = product.TOUCH_RX
_HERE = Path(__file__).resolve().parent


async def set_first() -> None:
    """First day of the page: product.toml, or the oldest data."""
    global FIRST
    if product.START_DAY != "auto":
        FIRST = date.fromisoformat(product.START_DAY)
        return
    async with pool().acquire() as con:
        d = await con.fetchval(
            """SELECT least((SELECT min(created_at AT TIME ZONE 'Asia/Kolkata')::date FROM users),
                            (SELECT min(day) FROM ad_spend_daily),
                            (SELECT min(sent_at AT TIME ZONE 'Asia/Kolkata')::date FROM template_sends))""")
    FIRST = min(d or FIRST, datetime.now(IST).date())


def _midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=IST)


def _lang(x: str | None) -> str:
    return x if x in LANGS else product.DEFAULT_LANG


# ------------------------------------------------------------ background

_TOUCH_SQL = f"""
INSERT INTO an_touch (day, phone, lang, n, replied)
SELECT $1::date, x.phone,
       CASE WHEN COALESCE(NULLIF(s.app_language,''), u.language) IN ({product.SQL_LANGS})
            THEN COALESCE(NULLIF(s.app_language,''), u.language) ELSE '{product.DEFAULT_LANG}' END,
       count(*), bool_or(x.replied)
  FROM (SELECT t.phone, t.sent_at AS at,
               COALESCE(t.replied_at < t.sent_at + INTERVAL '24 hours', FALSE) AS replied
          FROM template_sends t
         WHERE t.sent_at >= $2 AND t.sent_at < $3 AND t.status IN ('sent','delivered','read')
        UNION ALL
        SELECT mu.phone, m.created_at,
               EXISTS (SELECT 1 FROM messages i WHERE i.user_id = m.user_id AND i.direction = 'inbound'
                          AND i.created_at > m.created_at AND i.created_at < m.created_at + INTERVAL '24 hours')
          FROM messages m JOIN users mu ON mu.id = m.user_id
         WHERE m.direction = 'outbound' AND m.created_at >= $2 AND m.created_at < $3
           AND m.variant ~ '{TOUCH_RX}' AND COALESCE(m.status,'') <> 'failed') x
  LEFT JOIN users u ON u.phone = x.phone
  LEFT JOIN user_segments s ON s.phone = x.phone
 WHERE NOT COALESCE(x.at >= u.ctwa_first_at AND x.at < u.ctwa_first_at + INTERVAL '7 days', FALSE)
 GROUP BY 1, 2, 3
ON CONFLICT (day, phone) DO UPDATE SET n = an_touch.n + EXCLUDED.n, replied = an_touch.replied OR EXCLUDED.replied"""

_TRIAL_SQL = f"""
SELECT s.phone, s.trial_start, s.sub_start, u.created_at AS met, u.ctwa_first_at AS click, u.ctwa_language AS ad_lang,
       COALESCE(NULLIF(s.app_language,''), u.language) AS lang,
       t.sent_at AS t_at, t.replied_at AS t_rep, v.created_at AS v_at, {product.kind_sql('v.variant')} AS v_kind,
       EXISTS (SELECT 1 FROM messages i WHERE i.user_id = u.id AND i.direction = 'inbound'
                  AND i.created_at > GREATEST(t.sent_at, v.created_at) AND i.created_at <= s.trial_start) AS replied
  FROM user_segments s
  LEFT JOIN users u ON u.phone = s.phone
  LEFT JOIN LATERAL (SELECT sent_at, replied_at FROM template_sends x
                      WHERE x.phone = s.phone AND x.status IN ('delivered','read')
                        AND x.sent_at <= s.trial_start AND x.sent_at > s.trial_start - INTERVAL '7 days'
                      ORDER BY x.sent_at DESC LIMIT 1) t ON TRUE
  LEFT JOIN LATERAL (SELECT created_at, variant FROM messages m
                      WHERE m.user_id = u.id AND m.direction = 'outbound' AND m.variant ~ '{TOUCH_RX}'
                        AND m.status IN ('delivered','read')
                        AND m.created_at <= s.trial_start AND m.created_at > s.trial_start - INTERVAL '7 days'
                      ORDER BY m.created_at DESC LIMIT 1) v ON TRUE
 WHERE s.trial_start >= $1 AND s.trial_start < $2"""


def own_trial(r) -> tuple | None:
    """(own, row_day, lang, kind, d0, d3, d7, replied) for one trial, or None."""
    tr, click = r["trial_start"], r["click"]
    if click is not None and tr >= click:
        cd = click.astimezone(IST).date()
        gap = (tr.astimezone(IST).date() - cd).days
        if gap <= 7:
            return "Ads", cd, _lang(r["ad_lang"]), None, gap == 0, gap <= 3, True, True
    touch = max((x for x in (r["t_at"], r["v_at"]) if x), default=None)
    if touch is not None:
        age = tr - touch
        kind = "Template" if touch == r["t_at"] else r["v_kind"]
        return ("Retargeting", touch.astimezone(IST).date(), _lang(r["lang"]), kind,
                age <= timedelta(days=1), age <= timedelta(days=3), True, bool(r["replied"]))
    if click is not None and tr >= click:
        return "Ads", click.astimezone(IST).date(), _lang(r["ad_lang"]), None, False, False, False, True
    if r["met"] is not None and tr > r["met"]:
        return "Organic", tr.astimezone(IST).date(), _lang(r["lang"]), None, False, False, False, True
    return None


async def refresh_touch(d: date) -> int:
    # Two hours at a time: the company database cancels any statement over 30 s.
    a, end = _midnight(d), min(_midnight(d + timedelta(days=1)), datetime.now(IST))
    async with (await slow_pool()).acquire() as con, con.transaction():
        await con.execute("DELETE FROM an_touch WHERE day = $1", d)
        while a < end:
            b = min(a + timedelta(hours=2), end)
            await con.execute(_TOUCH_SQL, d, a, b)
            a = b
        return await con.fetchval("SELECT count(*) FROM an_touch WHERE day = $1", d)


async def refresh_trials(f: date, t: date) -> int:
    """Trials taken on IST days f..t (both included)."""
    a, b = _midnight(f), _midnight(t + timedelta(days=1))
    async with (await slow_pool()).acquire() as con:
        rows = await con.fetch(_TRIAL_SQL, a, b)
        out = []
        for r in rows:
            o = own_trial(r)
            if o:
                out.append((r["phone"], r["trial_start"],
                            bool(r["sub_start"] and r["sub_start"] >= r["trial_start"]), *o))
        async with con.transaction():
            await con.execute("DELETE FROM an_trial WHERE trial_at >= $1 AND trial_at < $2", a, b)
            await con.executemany(
                """INSERT INTO an_trial (phone, trial_at, paid, own, row_day, lang, kind, d0, d3, d7, replied)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                   ON CONFLICT (phone) DO UPDATE SET trial_at=EXCLUDED.trial_at, paid=EXCLUDED.paid, own=EXCLUDED.own,
                     row_day=EXCLUDED.row_day, lang=EXCLUDED.lang, kind=EXCLUDED.kind, d0=EXCLUDED.d0, d3=EXCLUDED.d3,
                     d7=EXCLUDED.d7, replied=EXCLUDED.replied""", out)
    return len(out)


async def refresh_meta(f: date) -> int:
    if not (settings.WA_ACCESS_TOKEN and settings.WA_MESSAGING_ACCOUNT_ID):
        return 0
    url = f"https://graph.facebook.com/{settings.WA_API_VERSION}/{settings.WA_MESSAGING_ACCOUNT_ID}"
    flds = (f"pricing_analytics.start({int(_midnight(f).timestamp())}).end({int(time.time())}).granularity(DAILY)"
            ".dimensions(PRICING_CATEGORY,PRICING_TYPE).metric_types(COST,VOLUME)")
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.get(url, params={"fields": flds}, headers={"Authorization": f"Bearer {settings.WA_ACCESS_TOKEN}"})
    if r.status_code != 200:
        raise RuntimeError(f"pricing_analytics {r.status_code}")
    days: dict[date, list] = {}
    for p in r.json()["pricing_analytics"]["data"][0]["data_points"]:
        x = days.setdefault(datetime.fromtimestamp(p["start"], IST).date(), [0.0, 0, 0.0, 0.0])
        c, v = p.get("cost") or 0, p.get("volume") or 0
        x[0] += c
        x[1] += v
        if p["pricing_category"] == "SERVICE":
            x[3] += c
        else:                     # utility (and any marketing template)
            x[2] += c
    async with pool().acquire() as con:
        for d, (c, v, ut, sv) in days.items():
            await con.execute("""INSERT INTO an_meta (day, cost_inr, volume, utility_inr, service_inr) VALUES ($1,$2,$3,$4,$5)
                                 ON CONFLICT (day) DO UPDATE SET cost_inr=EXCLUDED.cost_inr, volume=EXCLUDED.volume,
                                   utility_inr=EXCLUDED.utility_inr, service_inr=EXCLUDED.service_inr""",
                              d, round(c, 2), v, round(ut, 2), round(sv, 2))
    return len(days)


async def _done(key: str) -> bool:
    async with pool().acquire() as con:
        return bool(await con.fetchval("SELECT 1 FROM dash_cache WHERE key=$1", key))


async def _mark(key: str) -> None:
    async with pool().acquire() as con:
        await con.execute("INSERT INTO dash_cache (key, data, at) VALUES ($1, '{}'::jsonb, NOW()) ON CONFLICT (key) DO NOTHING", key)


async def _backfill(today: date) -> None:
    """Older days once each, newest first, gently."""
    d = today - timedelta(days=3)
    while d >= FIRST:
        try:
            if d <= today - timedelta(days=15) and not await _done(f"an:trial:{d}"):
                await refresh_trials(d, d)
                await _mark(f"an:trial:{d}")
                await asyncio.sleep(1)
            if not await _done(f"an:touch:{d}"):
                n = await refresh_touch(d)
                await _mark(f"an:touch:{d}")
                logger.info(f"analytics: {d} {n} learners reached")
                await asyncio.sleep(2)
        except Exception as exc:  # noqa: BLE001  one bad day must not stop the rest
            logger.error(f"analytics: {d} failed: {exc!r}")
        d -= timedelta(days=1)


async def _old_spend(today: date) -> str:
    """Once a day read the last 14 days of ad spend again: Meta corrects older
    days a little, and ad_sync itself only re-reads yesterday."""
    if await _done(f"an:spend:{today}"):
        return "already"
    from app import ad_sync
    rep = await ad_sync.sync_once(back_days=14)
    if rep.get("status") == "ok":
        await _mark(f"an:spend:{today}")
    return rep.get("status")


async def tick(full_meta: bool = False) -> None:
    today = datetime.now(IST).date()
    jobs = [("meta", lambda: refresh_meta(FIRST if full_meta else today - timedelta(days=3))),
            ("trials", lambda: refresh_trials(max(FIRST, today - timedelta(days=14)), today))]
    jobs += [(f"touch {d}", lambda d=d: refresh_touch(d)) for d in (today, today - timedelta(days=1), today - timedelta(days=2))]
    jobs.append(("old spend", lambda: _old_spend(today)))
    jobs.append(("backfill", lambda: _backfill(today)))
    for name, job in jobs:
        try:
            t0 = time.monotonic()
            n = await job()
            logger.info(f"analytics: {name} ok ({n}) in {time.monotonic() - t0:.1f}s")
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"analytics: {name} failed: {exc!r}")


async def loop() -> None:
    await asyncio.sleep(1)
    first = True
    while True:
        await tick(full_meta=first)
        first = False
        await asyncio.sleep(EVERY_S)


# ------------------------------------------------------------------- api

_memo: dict[tuple, tuple[float, dict]] = {}
_locks: dict[tuple, asyncio.Lock] = {}


async def _touch_numbers(f: date, t: date) -> dict:
    """Per day / language reach, plus unique learners over the range (each
    learner once, on their first day in it). Cached 3 minutes."""
    key = (f, t)
    async with _locks.setdefault(key, asyncio.Lock()):
        hit = _memo.get(key)
        if hit and time.monotonic() - hit[0] < 180:
            return hit[1]
        async with (await slow_pool()).acquire() as con:
            days = await con.fetch(
                """SELECT day, lang, sum(n)::int AS ms, count(*)::int AS n, count(*) FILTER (WHERE replied)::int AS rep
                     FROM an_touch WHERE day BETWEEN $1 AND $2 GROUP BY 1, 2""", f, t)
            first = await con.fetch(
                """SELECT day, lang, count(*)::int AS n, count(*) FILTER (WHERE rep)::int AS rep FROM (
                     SELECT phone, min(day) AS day, (array_agg(lang ORDER BY day))[1] AS lang, bool_or(replied) AS rep
                       FROM an_touch WHERE day BETWEEN $1 AND $2 GROUP BY phone) x GROUP BY 1, 2""", f, t)
        out = {"days": [dict(r) for r in days], "first": [dict(r) for r in first]}
        if len(_memo) > 60:
            _memo.clear()
            _locks.clear()
        _memo[key] = (time.monotonic(), out)
        return out


async def _ads_numbers(request: Request, f: date, t: date):
    ads, live, fresh = [], {}, None
    for lg in LANGS:
        a = await admin_ads.ads_api(request, frm=f.isoformat(), to=t.isoformat(), lang=lg)
        fresh = fresh or a["fresh"]
        live[lg] = a["live"]
        for r in a["days"]:
            ads.append({"d": r["day"], "l": lg, "sp": r["spend"], "clicks": r["clicks"], "leads": r["leads"],
                        "talked": r["talked"], "logins": r["logins"]})
        await asyncio.sleep(0)   # let webhooks through between languages
    return ads, live, fresh


_EXISTING_SQL = f"""
SELECT (u.ctwa_first_at AT TIME ZONE 'Asia/Kolkata')::date AS d,
       CASE WHEN u.ctwa_language IN ({product.SQL_LANGS}) THEN u.ctwa_language ELSE '{product.DEFAULT_LANG}' END AS l,
       count(*)::int AS n,
       count(*) FILTER (WHERE s.trial_start IS NULL)::int AS none,
       count(*) FILTER (WHERE s.trial_start < u.ctwa_first_at)::int AS had,
       count(*) FILTER (WHERE s.trial_start >= u.ctwa_first_at)::int AS tr,
       count(*) FILTER (WHERE s.trial_start >= u.ctwa_first_at
          AND (s.trial_start AT TIME ZONE 'Asia/Kolkata')::date - (u.ctwa_first_at AT TIME ZONE 'Asia/Kolkata')::date <= 7)::int AS tr7,
       count(*) FILTER (WHERE s.sub_start >= u.ctwa_first_at)::int AS sub
  FROM users u JOIN user_segments s ON s.phone = u.phone
 WHERE u.ctwa_first_at >= $1 AND u.ctwa_first_at < $2
   AND COALESCE(s.signup_date, s.first_seen_in_sheet) < u.ctwa_first_at
 GROUP BY 1, 2"""


async def _existing(f: date, t: date) -> list[dict]:
    """Ad leads who were in the app before their first ad click, by click day.
    Their trials are in the trial numbers; they are not in logins."""
    async with pool().acquire() as con:
        rows = await con.fetch(_EXISTING_SQL, _midnight(f), _midnight(t + timedelta(days=1)))
    return [{**dict(r), "d": r["d"].isoformat()} for r in rows]


def _parse(x: str, default: date) -> date:
    try:
        return date.fromisoformat(x) if x else default
    except ValueError:
        return default


@router.get("/admin/api/analytics")
async def analytics(request: Request, frm: str = Query("", alias="from"), to: str = Query("")):
    admin._guard(request)
    now = datetime.now(IST)
    today = now.date()
    f, t = _parse(frm, FIRST), _parse(to, today)
    f, t = max(FIRST, min(f, t)), min(today, max(f, t))
    f = min(f, t)
    ads, live, fresh = await admin_ads._memo(f"an:{f}:{t}", lambda: _ads_numbers(request, f, t))
    touch = await _touch_numbers(f, t)
    existing = await admin_ads._memo(f"an:old:{f}:{t}", lambda: _existing(f, t))
    upto = await admin_ads._memo("fresh", admin_ads._fresh)
    t_upto = upto["trial_upto"]
    async with pool().acquire() as con:
        meta = {r["day"]: (float(r["utility_inr"]), float(r["service_inr"])) for r in await con.fetch(
            "SELECT day, utility_inr, service_inr FROM an_meta WHERE day BETWEEN $1 AND $2", f, t)}
        cube = await con.fetch(
            f"""SELECT own, row_day, (trial_at AT TIME ZONE 'Asia/Kolkata')::date AS tday, lang, kind, count(*)::int AS n,
                      count(*) FILTER (WHERE d0)::int AS d0, count(*) FILTER (WHERE d3)::int AS d3, count(*) FILTER (WHERE d7)::int AS d7,
                      count(*) FILTER (WHERE paid)::int AS p, count(*) FILTER (WHERE replied)::int AS rep,
                      count(*) FILTER (WHERE trial_at < NOW() - INTERVAL '{product.TRIAL_ENDS_DAYS} days')::int AS e,
                      count(*) FILTER (WHERE paid AND trial_at < NOW() - INTERVAL '{product.TRIAL_ENDS_DAYS} days')::int AS ep
                 FROM an_trial
                WHERE row_day BETWEEN $1 AND $2 OR (trial_at >= $3 AND trial_at < $4)
                GROUP BY 1,2,3,4,5""", f, t, _midnight(f), _midnight(t + timedelta(days=1)))
        uniq = await con.fetchrow("SELECT count(*) AS n, count(DISTINCT phone) AS u FROM an_trial")
        same = []
        if t_upto:
            lo = t_upto.astimezone(IST)
            for k in range(4):
                d0 = _midnight(lo.date() - timedelta(days=k))
                same.append([dict(r) for r in await con.fetch(
                    """SELECT lang, count(*)::int AS n FROM an_trial WHERE own <> 'Organic' AND trial_at >= $1 AND trial_at <= $2
                        GROUP BY 1""", d0, lo - timedelta(days=k))])
        ready = {r["key"][9:] for r in await con.fetch("SELECT key FROM dash_cache WHERE key LIKE 'an:touch:%'")}
        ready |= {(today - timedelta(days=k)).isoformat() for k in range(3)}
    # Meta's bill has no language: each day is shared by that day's messages per
    # language (the range's mix on a day with none). Every billed day is in, so the
    # total is exactly Meta's.
    by: dict[date, dict[str, dict]] = {}
    mix = {lg: 0 for lg in LANGS}
    for r in touch["days"]:
        by.setdefault(r["day"], {})[r["lang"]] = r
        mix[r["lang"]] += r["ms"]
    if not sum(mix.values()):
        mix = {lg: 1 for lg in LANGS}
    ret = []
    for d in sorted(set(by) | set(meta)):
        ut, sv = meta.get(d, (0.0, 0.0))
        w = {lg: by[d][lg]["ms"] if lg in by[d] else 0 for lg in LANGS} if d in by else mix
        tw = sum(w.values()) or 1
        for lg in LANGS:
            r = by.get(d, {}).get(lg)
            ret.append({"d": d.isoformat(), "l": lg, "ms": r["ms"] if r else 0, "n": r["n"] if r else 0,
                        "rep": r["rep"] if r else 0, "ut": ut * w[lg] / tw, "sv": sv * w[lg] / tw,
                        "sp": (ut + sv) * w[lg] / tw})
    span = (today - FIRST).days + 1
    return JSONResponse({
        "base": FIRST.isoformat(), "from": f.isoformat(), "to": t.isoformat(), "today": today.isoformat(),
        "trial_upto": t_upto.astimezone(IST).isoformat() if t_upto else None,
        "spend_upto": fresh["spend_upto"] if fresh else None,
        "ads": ads, "live": live, "existing": existing, "ret": ret,
        "first": [{"d": r["day"].isoformat(), "l": r["lang"], "n": r["n"], "rep": r["rep"]} for r in touch["first"]],
        "cube": [{**{k: r[k] for k in ("own", "lang", "kind", "n", "d0", "d3", "d7", "p", "rep", "e", "ep")},
                  "row": r["row_day"].isoformat(), "t": r["tday"].isoformat()} for r in cube],
        "check": {"trials": uniq["n"], "learners": uniq["u"]}, "same": same,
        "install_to_login": INSTALL_TO_LOGIN, "days_ready": len(ready), "ready": sorted(ready), "days_total": span,
    }, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ page

def page() -> HTMLResponse:
    html = product.brand((_HERE / "static" / "analytics.html").read_text("utf-8"))
    html = html.replace("/*PRODUCT*/null", product.page_json(FIRST.isoformat())).replace("--teal:#00705b", f"--teal:{product.ACCENT}")
    if product.ACCENT != "#00705b":
        html = html.replace("--soft:#e0f3ec", "--soft:color-mix(in srgb, var(--teal) 12%, #fff)")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


# /admin (admin.admin_page) serves the same page, and shows "/" in the address bar.
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def home(request: Request):
    if not admin._authed(request):
        return HTMLResponse(product.brand(admin.LOGIN_HTML), status_code=401)
    return page()


@router.get("/admin/echarts.js", include_in_schema=False)
async def echarts_js():
    return Response((_HERE / "static" / "echarts.min.js").read_bytes(), media_type="application/javascript",
                    headers={"Cache-Control": "public, max-age=604800"})
