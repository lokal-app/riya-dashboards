"""Riya admin dashboard: what is happening on the number, from our own data.

/admin?token=ADMIN_TOKEN  → sets a cookie, serves the page
/admin/api/*              → JSON behind the same cookie / token

Everything here reads Postgres only (users, lesson_sessions, messages,
user_segments, template_sends). Meta's own numbers (template approval,
quality rating) live in WhatsApp Manager.
"""
import asyncio
import json
import hashlib
from os import getenv as _os_env
import hmac
import time
from datetime import datetime, timedelta, timezone

import httpx
from loguru import logger
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app import stt, whatsapp
from app import product
from app.config import settings
from app.db import pool

router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))
COOKIE = "riya_admin"

# Meta service-message pricing, India, from 1 Oct 2026: 1,000 free per phone
# number per month, then the utility rate (+18% GST).
FREE_SERVICE_PER_MONTH = 1000
SERVICE_RATE_INR = 0.115 * 1.18
# Template rates by Meta category (+18% GST). Marketing is what a promotional
# welcome lands as; utility is what the October test was billed at.
TEMPLATE_RATE_INR = {"marketing": 0.86 * 1.18, "utility": 0.115 * 1.18, "authentication": 0.115 * 1.18}
ATTRIB_TRIAL_DAYS = 7     # a trial within this many days of a template counts for it
ATTRIB_SUB_DAYS = 10      # same for a subscription (3-day trial first)
GEMINI_PER_REPLY_INR = 0.015
TTS_PER_NOTE_INR = 0.10

# Learner media (photos, stickers, voice notes, videos) is fetched from Meta on
# demand by media id and kept in memory for a while; Meta keeps the file ~30 days.
MEDIA_MAX_BYTES = 16 * 1024 * 1024
_MEDIA_CACHE: dict[str, tuple[bytes, str]] = {}
_MEDIA_CACHE_MAX = 60
_MEDIA_CACHE_MAX_BYTES = 48 * 1024 * 1024   # the machine has 1 GB; never let photos eat it


def _digits(phone: str) -> str:
    return "".join(ch for ch in phone if ch.isdigit())


def _cookie_value() -> str:
    """What a logged-in browser holds: a hash, never the token or password."""
    return hmac.new(settings.ADMIN_TOKEN.encode(), b"riya-admin-session", hashlib.sha256).hexdigest()


ADMIN_ALLOW_PASSWORD = _os_env("ADMIN_ALLOW_PASSWORD", "1") not in ("0", "false")


def _authed(request: Request) -> bool:
    # Company login via Pomerium on the internal URL: no password needed.
    from app import sso
    if sso.email_from(request.headers, request.headers.get("host", "")):
        return True
    if not settings.ADMIN_TOKEN or not ADMIN_ALLOW_PASSWORD:
        return False
    tok = request.query_params.get("token")
    if tok and hmac.compare_digest(tok, settings.ADMIN_TOKEN):
        return True
    ck = request.cookies.get(COOKIE) or ""
    return hmac.compare_digest(ck, _cookie_value())


def _set_cookie(resp, request: Request) -> None:
    resp.set_cookie(COOKIE, _cookie_value(), httponly=True, samesite="lax",
                    secure=request.url.scheme == "https", max_age=60 * 60 * 24 * 30)


def _guard(request: Request) -> None:
    if not _authed(request):
        raise HTTPException(status_code=401, detail="admin token required (?token=...)")


def _iso(v):
    if isinstance(v, datetime):
        return v.astimezone(IST).isoformat(timespec="seconds")
    return v


def _rows(rows) -> list[dict]:
    return [{k: _iso(v) for k, v in dict(r).items()} for r in rows]


# ------------------------------------------------------------------ page

from pathlib import Path as _Path
_STATIC = _Path(__file__).resolve().parent / "static"


@router.get("/admin/icon.png")
@router.get("/favicon.ico")
async def admin_icon():
    """Riya's WhatsApp profile photo as the dashboard tab icon (public, no login)."""
    return Response((_STATIC / "riya_icon.png").read_bytes(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/admin/icon-32.png")
async def admin_icon_32():
    return Response((_STATIC / "riya_icon_32.png").read_bytes(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/admin/inbox", response_class=HTMLResponse)
async def inbox_page(request: Request):
    """Live chats, templates and segments. (The dashboard is app/analytics.py.)"""
    if not _authed(request):
        return HTMLResponse(product.brand(LOGIN_HTML), status_code=401)
    return HTMLResponse(product.brand(PAGE_HTML))


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    if not _authed(request):
        return HTMLResponse(product.brand(LOGIN_HTML), status_code=401)
    if request.query_params.get("token"):
        # Set the cookie, then drop the token from the address bar (and from
        # every later access-log line, browser history and screenshot).
        resp = RedirectResponse("/admin", status_code=303)
        _set_cookie(resp, request)
        return resp
    from app import analytics
    return analytics.page()


@router.post("/admin/login")
async def admin_login(request: Request):
    """Password form. Accepts ADMIN_PASSWORD (the human one) or ADMIN_TOKEN."""
    form = parse_qs((await request.body()).decode("utf-8", "ignore"))
    pw = (form.get("password") or [""])[0]
    ok = bool(pw) and (
        (settings.ADMIN_PASSWORD and hmac.compare_digest(pw, settings.ADMIN_PASSWORD))
        or hmac.compare_digest(pw, settings.ADMIN_TOKEN)
    )
    if not ok:
        return HTMLResponse(product.brand(LOGIN_HTML).replace("<!--err-->", '<div class="err">Wrong password</div>'),
                            status_code=401)
    resp = RedirectResponse("/admin", status_code=303)
    _set_cookie(resp, request)
    return resp


@router.get("/admin/logout")
async def admin_logout():
    resp = RedirectResponse("/admin", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


# ------------------------------------------------------------------- api

# Overview / templates answers are the same for everyone for a few seconds; the
# page polls them, so a short in-process cache keeps the DB out of the hot path.
_CACHE: dict[tuple, tuple[float, dict]] = {}
_CACHE_TTL_S = 20.0


def _cached(key: tuple, ttl: float = _CACHE_TTL_S):
    hit = _CACHE.get(key)
    if hit and (time.monotonic() - hit[0]) < ttl:
        return hit[1]
    return None


def _remember(key: tuple, value: dict) -> dict:
    _CACHE[key] = (time.monotonic(), value)
    return value


GST = 1.18

import os as _os
ADS_ACCESS_TOKEN = _os.getenv("ADS_ACCESS_TOKEN", "")          # system-user token with ads_read
CTWA_CAMPAIGN_IDS = [c.strip() for c in _os.getenv("CTWA_CAMPAIGN_IDS", "").split(",") if c.strip()]


CTWA_LANGS = product.LANGS


async def _ctwa_campaigns(lang: str = "") -> list[str]:
    """Click-to-WhatsApp campaigns, all or for one language (ctwa_ads)."""
    async with pool().acquire() as con:
        rows = await con.fetch("SELECT DISTINCT campaign_id FROM ctwa_ads WHERE ($1 = '' OR language = $1)", lang)
    ids = [r["campaign_id"] for r in rows]
    if not lang:
        ids += [c for c in CTWA_CAMPAIGN_IDS if c not in ids]
    return ids


async def _ctwa_spend(since: datetime, lang: str = "") -> dict | None:
    """Ad spend and delivery pushed hourly to ad_spend_daily (POST /admin/api/ad_spend
    from the riya-ad-spend-sync task; the Ads API token never got ads_read).
    INR as Ads Manager shows it, GST not included."""
    camps = await _ctwa_campaigns(lang)
    async with pool().acquire() as con:
        row = await con.fetchrow(
            """SELECT COALESCE(sum(spend_inr),0)::float AS spend_inr, COALESCE(sum(impressions),0) AS impressions,
                      COALESCE(sum(reach),0) AS reach, COALESCE(sum(clicks),0) AS clicks, COALESCE(sum(link_clicks),0) AS link_clicks,
                      COALESCE(sum(conversations),0) AS conversations,
                      COALESCE(sum(spend_inr) FILTER (WHERE day = (NOW() AT TIME ZONE 'Asia/Kolkata')::date),0)::float AS today_spend_inr,
                      max(updated_at) AS fetched_at, count(*) AS n
                 FROM ad_spend_daily WHERE campaign_id = ANY($1::text[]) AND day >= $2""",
            camps, since.astimezone(IST).date())
    if not row or not row["n"]:
        return {"spend_inr": 0.0, "impressions": 0, "reach": 0, "clicks": 0, "link_clicks": 0,
                "conversations": 0, "today_spend_inr": 0.0, "fetched_at": None, "source": "pushed"}
    out = dict(row)
    out.pop("n")
    out["fetched_at"] = _iso(out["fetched_at"])
    out["source"] = "pushed"
    return out


_CTWA_FUNNEL = """count(*) FILTER (WHERE u.ctwa_first_at >= $1) AS leads,
       count(*) FILTER (WHERE u.ctwa_first_at >= $1 AND u.stage NOT IN ('goal_ask') AND u.stage IS NOT NULL) AS talked,
       count(*) FILTER (WHERE u.ctwa_first_at >= $1 AND u.pitched_at IS NOT NULL) AS pitched,
       count(*) FILTER (WHERE u.ctwa_first_at >= $1 AND s.phone IS NOT NULL) AS in_app,
       -- logins / trials / subscriptions are counted on the day they happened (any ad lead,
       -- after their first ad click), so they line up with that day's ad spend
       count(*) FILTER (WHERE COALESCE(s.signup_date, s.first_seen_in_sheet) >= GREATEST(u.ctwa_first_at, $1)) AS installed,
       count(*) FILTER (WHERE s.trial_start >= GREATEST(u.ctwa_first_at, $1)) AS trials,
       count(*) FILTER (WHERE s.trial_start >= GREATEST(u.ctwa_first_at, $1) AND s.segment = 'trial_active') AS trial_active,
       count(*) FILTER (WHERE s.trial_start >= GREATEST(u.ctwa_first_at, $1)
                          AND (s.segment = 'trial_cancelled'
                               OR (s.cancel_date >= s.trial_start AND s.segment NOT IN ('subscribed','trial_active')))) AS trial_cancelled,
       count(*) FILTER (WHERE s.trial_start >= GREATEST(u.ctwa_first_at, $1) AND s.segment = 'trial_expired') AS trial_expired,
       count(*) FILTER (WHERE s.sub_start >= GREATEST(u.ctwa_first_at, $1)) AS subs,
       -- leads who were already in the app (signed up before their first ad click)
       count(*) FILTER (WHERE u.ctwa_first_at >= $1 AND COALESCE(s.signup_date, s.first_seen_in_sheet) < u.ctwa_first_at) AS existing,
       count(*) FILTER (WHERE u.ctwa_first_at >= $1 AND COALESCE(s.signup_date, s.first_seen_in_sheet) < u.ctwa_first_at
                          AND s.segment = 'login_no_trial') AS existing_no_trial,
       count(*) FILTER (WHERE u.ctwa_first_at >= $1 AND COALESCE(s.signup_date, s.first_seen_in_sheet) < u.ctwa_first_at
                          AND s.trial_start < u.ctwa_first_at) AS existing_had_trial,
       count(*) FILTER (WHERE u.ctwa_first_at >= $1 AND COALESCE(s.signup_date, s.first_seen_in_sheet) < u.ctwa_first_at
                          AND s.trial_start >= u.ctwa_first_at) AS existing_trials,
       count(*) FILTER (WHERE u.ctwa_first_at >= $1 AND COALESCE(s.signup_date, s.first_seen_in_sheet) < u.ctwa_first_at
                          AND s.sub_start >= u.ctwa_first_at) AS existing_subs,
       -- trial -> subscription only over trials old enough to have ended (3-day trial + a day)
       count(*) FILTER (WHERE s.trial_start >= GREATEST(u.ctwa_first_at, $1) AND s.trial_start < NOW() - INTERVAL '4 days') AS trials_done,
       count(*) FILTER (WHERE s.trial_start >= GREATEST(u.ctwa_first_at, $1) AND s.trial_start < NOW() - INTERVAL '4 days'
                          AND s.sub_start IS NOT NULL) AS subs_done"""


def _ctwa_costs(c: dict, sp: dict | None) -> None:
    spend = (sp or {}).get("spend_inr") or 0
    per = lambda n: round(spend / n, 2) if spend and n else None  # noqa: E731
    c["cost_per_click_inr"] = per((sp or {}).get("link_clicks"))
    c["cost_per_lead_inr"] = per(c.get("leads"))
    c["cost_per_login_inr"] = per(c.get("installed"))
    c["cost_per_trial_inr"] = per(c.get("trials"))
    c["cost_per_sub_inr"] = per(c.get("subs"))
    c["login_to_trial_pct"] = round(100 * c["trials"] / c["installed"], 1) if c.get("installed") else None
    c["t2s_pct"] = round(100 * c["subs_done"] / c["trials_done"], 1) if c.get("trials_done") else None


async def _ctwa_cut(since: datetime, lang: str, sp: dict | None) -> dict:
    """Like /admin/ads (28 Nov): the app sheet's trials stop at its newest
    trial, so spend and leads are cut at that moment too and every cost is
    like-for-like. The live spend / leads are returned apart."""
    camps = await _ctwa_campaigns(lang)
    live_spend = float((sp or {}).get("spend_inr") or 0)
    live_clicks = int((sp or {}).get("link_clicks") or 0)
    async with pool().acquire() as con:
        t_upto = await con.fetchval("SELECT max(trial_start) FROM user_segments WHERE trial_start <= NOW()")
        sheet = await con.fetchval("SELECT max(finished_at) FROM segment_sync_runs WHERE status = 'ok'")
        spend_upto = await con.fetchval(
            "SELECT max(updated_at) FROM ad_spend_hourly WHERE campaign_id = ANY($1::text[])", camps)
        live_leads = await con.fetchval(
            "SELECT count(*) FROM users WHERE ctwa_first_at >= $1 AND ($2 = '' OR ctwa_language = $2)", since, lang)
        out = {"trial_upto": _iso(t_upto), "spend_upto": _iso(spend_upto or (sp or {}).get("fetched_at")),
               "sheet_read": _iso(sheet), "live_spend": round(live_spend, 2), "live_leads": live_leads,
               "lag_min": round((datetime.now(timezone.utc) - t_upto).total_seconds() / 60) if t_upto else None,
               "cutting": False, "matched_spend": round(live_spend, 2), "matched_leads": live_leads,
               "matched_clicks": live_clicks}
        if not t_upto or t_upto < since:
            return out
        # ad_spend_hourly rows start on IST hours (:30 UTC), so floor in IST
        cut_h = t_upto.astimezone(IST).replace(minute=0, second=0, microsecond=0)
        frac = (t_upto - cut_h).total_seconds() / 3600
        after = await con.fetchrow(
            """SELECT COALESCE(sum(spend_inr) FILTER (WHERE hour > $2),0)::float
                        + (1 - $3::float) * COALESCE(sum(spend_inr) FILTER (WHERE hour = $2),0)::float AS spend,
                      COALESCE(sum(link_clicks) FILTER (WHERE hour > $2),0)
                        + (1 - $3::float) * COALESCE(sum(link_clicks) FILTER (WHERE hour = $2),0) AS clicks
                 FROM ad_spend_hourly WHERE campaign_id = ANY($1::text[]) AND hour >= $2""", camps, cut_h, frac)
        leads_after = await con.fetchval(
            "SELECT count(*) FROM users WHERE ctwa_first_at > $1 AND ctwa_first_at >= $2 AND ($3 = '' OR ctwa_language = $3)",
            t_upto, since, lang)
    m_spend = max(0.0, live_spend - float(after["spend"] or 0))
    out.update(cutting=(after["spend"] or 0) > 0 or leads_after > 0, matched_spend=round(m_spend, 2),
               matched_leads=max(0, live_leads - leads_after),
               matched_clicks=max(0, int(round(live_clicks - float(after["clicks"] or 0)))))
    return out


def _ctwa_costs_cut(c: dict, sp: dict | None, cut: dict) -> None:
    """Costs on the like-for-like spend (cut at the newest trial in the sheet)."""
    m = dict(sp or {}, spend_inr=cut["matched_spend"], link_clicks=cut["matched_clicks"])
    leads = c.get("leads")
    c["leads"] = cut["matched_leads"] if cut.get("cutting") else leads
    _ctwa_costs(c, m)
    c["leads"] = leads
    c["fresh"] = cut


async def _ctwa_block(since: datetime, lang: str) -> dict | None:
    """Click-to-WhatsApp leads (users.ctwa_*), all or one ad language: who came,
    how far Riya took them, what the app sheet shows after the ad click, and the
    hour-by-hour / 6-hour-slot view."""
    camps = await _ctwa_campaigns(lang)
    async with pool().acquire() as con:
        crow = await con.fetchrow(
            f"""SELECT {_CTWA_FUNNEL},
                      (SELECT count(*) FROM messages m JOIN users x ON x.id=m.user_id
                        WHERE x.ctwa_first_at >= $1 AND ($2 = '' OR x.ctwa_language = $2)
                          AND m.direction='outbound' AND m.content_type='audio') AS voice_notes
                 FROM users u LEFT JOIN user_segments s USING (phone)
                WHERE u.ctwa_first_at IS NOT NULL AND ($2 = '' OR u.ctwa_language = $2)""", since, lang)
        hourly = await con.fetch(
            """WITH h AS (
                 SELECT gs AS hour FROM generate_series(
                   date_trunc('hour', GREATEST($1, NOW() - INTERVAL '7 days') AT TIME ZONE 'Asia/Kolkata'),
                   date_trunc('hour', NOW() AT TIME ZONE 'Asia/Kolkata'), INTERVAL '1 hour') gs),
               u AS (SELECT u.id, u.phone, u.stage, u.pitched_at,
                            date_trunc('hour', u.ctwa_first_at AT TIME ZONE 'Asia/Kolkata') AS came,
                            u.ctwa_first_at, s.signup_date, s.first_seen_in_sheet, s.trial_start
                       FROM users u LEFT JOIN user_segments s USING (phone)
                      WHERE u.ctwa_first_at IS NOT NULL AND ($3 = '' OR u.ctwa_language = $3)),
               a AS (SELECT (hour AT TIME ZONE 'Asia/Kolkata') AS hour, sum(spend_inr)::float AS spend_inr,
                            sum(impressions) AS impressions, sum(link_clicks) AS clicks
                       FROM ad_spend_hourly WHERE campaign_id = ANY($2::text[]) GROUP BY 1)
               SELECT h.hour, COALESCE(a.spend_inr,0) AS spend_inr, COALESCE(a.impressions,0) AS impressions,
                      COALESCE(a.clicks,0) AS clicks,
                      (SELECT count(*) FROM u WHERE u.came = h.hour) AS came,
                      (SELECT count(*) FROM u WHERE u.came = h.hour AND u.stage IS NOT NULL AND u.stage <> 'goal_ask') AS talked,
                      (SELECT count(*) FROM u WHERE u.came = h.hour AND u.pitched_at IS NOT NULL) AS pitched,
                      (SELECT count(*) FROM u WHERE COALESCE(u.signup_date, u.first_seen_in_sheet) >= u.ctwa_first_at
                          AND date_trunc('hour', COALESCE(u.signup_date, u.first_seen_in_sheet) AT TIME ZONE 'Asia/Kolkata') = h.hour) AS installed,
                      (SELECT count(*) FROM u WHERE u.trial_start >= u.ctwa_first_at
                          AND date_trunc('hour', u.trial_start AT TIME ZONE 'Asia/Kolkata') = h.hour) AS trials
                 FROM h LEFT JOIN a ON a.hour = h.hour ORDER BY h.hour DESC""", since, camps, lang)
    if not crow:
        return None
    ctwa = dict(crow)
    ctwa["hourly"] = [{**dict(r), "hour": r["hour"].strftime("%d %b %H:00")} for r in hourly
                      if r["came"] or r["spend_inr"] or r["installed"] or r["trials"]]
    # 6-hour slots (00-06, 06-12, 12-18, 18-24 IST), newest first
    slots: dict[tuple, dict] = {}
    for r in hourly:
        h = r["hour"]
        k = (h.date(), h.hour // 6)
        d0 = slots.setdefault(k, {"spend_inr": 0.0, "impressions": 0, "clicks": 0, "came": 0, "talked": 0,
                                  "pitched": 0, "installed": 0, "trials": 0})
        for f in d0:
            d0[f] += r[f] or 0
    ctwa["slots"] = [{"day": k[0].strftime("%d %b"), "slot": f"{k[1]*6:02d}:00–{k[1]*6+6:02d}:00", **v,
                      "spend_inr": round(v["spend_inr"], 2)}
                     for k, v in sorted(slots.items(), reverse=True)
                     if v["came"] or v["spend_inr"] or v["installed"] or v["trials"]]
    sp = await _ctwa_spend(since, lang)
    ctwa["ads"] = sp
    _ctwa_costs_cut(ctwa, sp, await _ctwa_cut(since, lang, sp))
    # Blended trial -> subscription over every finished ad trial so far, whatever
    # the period (a "Today" view has no finished trials yet).
    async with pool().acquire() as con:
        allt = await con.fetchrow(
            """SELECT count(*) FILTER (WHERE s.trial_start >= u.ctwa_first_at AND s.trial_start < NOW() - INTERVAL '4 days') AS trials_done,
                      count(*) FILTER (WHERE s.trial_start >= u.ctwa_first_at AND s.trial_start < NOW() - INTERVAL '4 days'
                                         AND s.sub_start IS NOT NULL) AS subs_done
                 FROM users u JOIN user_segments s USING (phone)
                WHERE u.ctwa_first_at IS NOT NULL AND ($1 = '' OR u.ctwa_language = $1)""", lang)
    ctwa["all_trials_done"], ctwa["all_subs_done"] = allt["trials_done"], allt["subs_done"]
    ctwa["all_t2s_pct"] = round(100 * allt["subs_done"] / allt["trials_done"], 1) if allt["trials_done"] else None
    return ctwa


async def _ctwa_by_lang(since: datetime) -> list[dict]:
    """One row per ad language: spend, clicks and the funnel, with costs."""
    async with pool().acquire() as con:
        rows = await con.fetch(
            f"""SELECT u.ctwa_language AS lang, {_CTWA_FUNNEL}
                 FROM users u LEFT JOIN user_segments s USING (phone)
                WHERE u.ctwa_first_at IS NOT NULL AND u.ctwa_language IS NOT NULL
                GROUP BY 1""", since)
    got = {r["lang"]: dict(r) for r in rows}
    out = []
    for lg in CTWA_LANGS:
        sp = await _ctwa_spend(since, lg)
        r = got.get(lg)
        if not r and not (sp and sp["spend_inr"]):
            continue
        r = r or {"lang": lg, "leads": 0, "talked": 0, "pitched": 0, "in_app": 0, "installed": 0, "trials": 0,
                  "trial_active": 0, "trial_cancelled": 0, "trial_expired": 0, "subs": 0, "trials_done": 0, "subs_done": 0,
                  "existing": 0, "existing_no_trial": 0, "existing_had_trial": 0, "existing_trials": 0, "existing_subs": 0}
        cut = await _ctwa_cut(since, lg, sp)
        r["spend_inr"] = cut["matched_spend"]
        r["link_clicks"] = cut["matched_clicks"]
        _ctwa_costs_cut(r, sp, cut)
        out.append(r)
    return out


async def _ctwa_daily(since: datetime, lang: str) -> list[dict]:
    """Per IST day: ad spend, clicks, leads, logins, trials, subscriptions."""
    camps = await _ctwa_campaigns(lang)
    start = max(since, datetime.now(timezone.utc) - timedelta(days=90))
    async with pool().acquire() as con:
        rows = await con.fetch(
            """WITH d AS (SELECT gs::date AS day FROM generate_series(
                     (($1::timestamptz) AT TIME ZONE 'Asia/Kolkata')::date, (NOW() AT TIME ZONE 'Asia/Kolkata')::date,
                     INTERVAL '1 day') gs),
               u AS (SELECT u.ctwa_first_at, s.signup_date, s.first_seen_in_sheet, s.trial_start, s.sub_start
                       FROM users u LEFT JOIN user_segments s USING (phone)
                      WHERE u.ctwa_first_at IS NOT NULL AND ($3 = '' OR u.ctwa_language = $3))
               SELECT d.day,
                      (SELECT COALESCE(sum(spend_inr),0)::float FROM ad_spend_daily a WHERE a.day = d.day AND a.campaign_id = ANY($2::text[])) AS spend_inr,
                      (SELECT COALESCE(sum(link_clicks),0) FROM ad_spend_daily a WHERE a.day = d.day AND a.campaign_id = ANY($2::text[])) AS clicks,
                      (SELECT count(*) FROM u WHERE (u.ctwa_first_at AT TIME ZONE 'Asia/Kolkata')::date = d.day) AS leads,
                      (SELECT count(*) FROM u WHERE COALESCE(u.signup_date, u.first_seen_in_sheet) >= u.ctwa_first_at
                          AND (COALESCE(u.signup_date, u.first_seen_in_sheet) AT TIME ZONE 'Asia/Kolkata')::date = d.day) AS logins,
                      (SELECT count(*) FROM u WHERE u.trial_start >= u.ctwa_first_at
                          AND (u.trial_start AT TIME ZONE 'Asia/Kolkata')::date = d.day) AS trials,
                      (SELECT count(*) FROM u WHERE u.sub_start >= u.ctwa_first_at
                          AND (u.sub_start AT TIME ZONE 'Asia/Kolkata')::date = d.day) AS subs
                 FROM d ORDER BY d.day""", start, camps, lang)
    return [{**dict(r), "day": r["day"].strftime("%d %b")} for r in rows
            if r["spend_inr"] or r["leads"] or r["logins"] or r["trials"]]


@router.get("/admin/api/ctwa_ads")
async def list_ctwa_ads(request: Request):
    _guard(request)
    async with pool().acquire() as con:
        rows = await con.fetch("SELECT * FROM ctwa_ads ORDER BY created_at")
    return {"ads": _rows(rows), "campaigns": await _ctwa_campaigns("")}


@router.post("/admin/api/ctwa_ads")
async def push_ctwa_ads(request: Request):
    """Register click-to-WhatsApp ads: [{ad_id, campaign_id, adset_id?, language, name?}]."""
    _guard(request)
    rows = await request.json()
    if isinstance(rows, dict):
        rows = [rows]
    async with pool().acquire() as con:
        for r in rows:
            if r.get("language") not in CTWA_LANGS:
                raise HTTPException(status_code=400, detail=f"language must be one of {CTWA_LANGS}")
            await con.execute(
                """INSERT INTO ctwa_ads (ad_id, campaign_id, adset_id, language, name) VALUES ($1,$2,$3,$4,$5)
                   ON CONFLICT (ad_id) DO UPDATE SET campaign_id=EXCLUDED.campaign_id, adset_id=EXCLUDED.adset_id,
                     language=EXCLUDED.language, name=COALESCE(EXCLUDED.name, ctwa_ads.name)""",
                str(r["ad_id"]), str(r["campaign_id"]), str(r.get("adset_id") or "") or None, r["language"], r.get("name"))
    _CACHE.clear()
    return {"ok": True, "rows": len(rows)}


@router.post("/admin/api/ad_spend")
async def push_ad_spend(request: Request):
    """Store daily campaign numbers: [{day, campaign_id, spend_inr, impressions, reach, clicks, conversations}]."""
    _guard(request)
    rows = await request.json()
    if isinstance(rows, dict):
        rows = [rows]
    async with pool().acquire() as con:
        for r in rows:
            if r.get("hour"):
                # IST hour start, e.g. "2026-11-18 19:00"
                await con.execute(
                    """INSERT INTO ad_spend_hourly (hour, campaign_id, spend_inr, impressions, clicks, link_clicks, updated_at)
                       VALUES (($1::text)::timestamp AT TIME ZONE 'Asia/Kolkata', $2, $3, $4, $5, $6, NOW())
                       ON CONFLICT (hour, campaign_id) DO UPDATE SET spend_inr=EXCLUDED.spend_inr,
                         impressions=EXCLUDED.impressions, clicks=EXCLUDED.clicks,
                         link_clicks=EXCLUDED.link_clicks, updated_at=NOW()""",
                    r["hour"], str(r["campaign_id"]), float(r.get("spend_inr") or 0),
                    int(r.get("impressions") or 0), int(r.get("clicks") or 0), int(r.get("link_clicks") or 0))
                continue
            await con.execute(
                """INSERT INTO ad_spend_daily (day, campaign_id, spend_inr, impressions, reach, clicks, link_clicks, conversations, updated_at)
                   VALUES ($1::text::date, $2, $3, $4, $5, $6, $7, $8, NOW())
                   ON CONFLICT (day, campaign_id) DO UPDATE SET spend_inr=EXCLUDED.spend_inr, impressions=EXCLUDED.impressions,
                     reach=EXCLUDED.reach, clicks=EXCLUDED.clicks, link_clicks=EXCLUDED.link_clicks,
                     conversations=EXCLUDED.conversations, updated_at=NOW()""",
                r["day"], str(r["campaign_id"]), float(r.get("spend_inr") or 0), int(r.get("impressions") or 0),
                int(r.get("reach") or 0), int(r.get("clicks") or 0), int(r.get("link_clicks") or 0),
                int(r.get("conversations") or 0))
    _CACHE.clear()
    return {"ok": True, "rows": len(rows)}


async def _meta_spend(since: datetime) -> dict | None:
    """What Meta actually bills this messaging account: pricing_analytics by
    day and category (SERVICE = Riya's own replies, text and voice each count;
    UTILITY / MARKETING = templates). Costs come back in INR without GST.
    Returns None when the Graph call fails so the page still renders."""
    if not (settings.WA_ACCESS_TOKEN and settings.WA_MESSAGING_ACCOUNT_ID):
        return None
    key = ("meta_spend", since.date().isoformat())
    if (hit := _cached(key, ttl=120.0)) is not None:
        return hit
    now = datetime.now(timezone.utc)
    start = int(since.timestamp())
    end = int(now.timestamp())
    today0 = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    url = (f"https://graph.facebook.com/{settings.WA_API_VERSION}/{settings.WA_MESSAGING_ACCOUNT_ID}"
           f"?fields=pricing_analytics.start({start}).end({end}).granularity(DAILY)"
           f".dimensions(PRICING_CATEGORY,PRICING_TYPE).metric_types(COST,VOLUME)")
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.get(url, headers={"Authorization": f"Bearer {settings.WA_ACCESS_TOKEN}"})
        points = r.json()["pricing_analytics"]["data"][0]["data_points"] if r.status_code == 200 else []
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"pricing_analytics failed: {exc}")
        return None
    cats: dict[str, dict] = {}
    today = {"volume": 0, "cost": 0.0}
    for p in points:
        c = cats.setdefault(p["pricing_category"].lower(), {"volume": 0, "cost": 0.0})
        c["volume"] += p.get("volume", 0)
        c["cost"] += p.get("cost", 0.0)
        if p["start"] >= today0.timestamp():
            today["volume"] += p.get("volume", 0)
            today["cost"] += p.get("cost", 0.0)
    total = sum(c["cost"] for c in cats.values())
    return _remember(key, {
        "categories": {k: {"volume": v["volume"], "cost_inr": round(v["cost"], 2),
                           "cost_gst_inr": round(v["cost"] * GST, 2)} for k, v in cats.items()},
        "total_inr": round(total, 2),
        "total_gst_inr": round(total * GST, 2),
        "today_volume": today["volume"],
        "today_gst_inr": round(today["cost"] * GST, 2),
        "fetched_at": _iso(now),
    })


MSG_RATE_GST = 0.115 * 1.18   # Meta per delivered message in India (utility / service), GST in


async def _by_language(since: datetime, ctwa: dict | None) -> list[dict]:
    """Per learner language: who talked to Riya in the period, how many took the
    trial / subscribed after their first chat, and what it cost (Meta messages
    at the per-message rate, CTWA chats free for 72 h, plus the click-to-WhatsApp
    ad spend shared by each language's share of ad leads)."""
    lang_sql = "COALESCE(NULLIF(s.app_language,''), NULLIF(u.language,''), '" + product.DEFAULT_LANG + "')"
    async with pool().acquire() as con:
        conv = await con.fetch(f"""
            WITH fc AS (SELECT m.user_id, min(m.created_at) AS first_in,
                               bool_or(m.created_at >= $1) AS active
                          FROM messages m WHERE m.direction='inbound' GROUP BY 1)
            SELECT {lang_sql} AS lang,
                   count(*) FILTER (WHERE fc.active) AS talked,
                   count(*) FILTER (WHERE s.trial_start >= fc.first_in AND s.trial_start >= $1) AS trials,
                   count(*) FILTER (WHERE s.sub_start >= fc.first_in AND s.sub_start >= $1) AS subs,
                   count(*) FILTER (WHERE u.ctwa_first_at >= $1) AS ad_leads
              FROM fc JOIN users u ON u.id = fc.user_id LEFT JOIN user_segments s USING (phone)
             GROUP BY 1""", since)
        msgs = await con.fetch(f"""
            SELECT {lang_sql} AS lang, count(*) AS n
              FROM messages m JOIN users u ON u.id = m.user_id LEFT JOIN user_segments s USING (phone)
             WHERE m.direction='outbound' AND m.created_at >= $1 AND m.wa_message_id IS NOT NULL
               AND NOT (u.ctwa_first_at IS NOT NULL AND m.created_at >= u.ctwa_first_at
                        AND m.created_at < u.ctwa_last_at + INTERVAL '72 hours')
             GROUP BY 1""", since)
        tpls = await con.fetch("""
            SELECT COALESCE(NULLIF(language,''),'hi') AS lang, count(*) AS n FROM template_sends
             WHERE sent_at >= $1 AND status IN ('sent','delivered','read') GROUP BY 1""", since)
    m = {r["lang"]: r["n"] for r in msgs}
    t = {r["lang"]: r["n"] for r in tpls}
    # Ad spend: each language's own campaigns (ctwa_ads) when it has any; the
    # rest (campaigns with no language) shared by each language's ad leads.
    own = {lg: (await _ctwa_spend(since, lg))["spend_inr"] for lg in CTWA_LANGS}
    ad_spend = max(0.0, (((ctwa or {}).get("ads") or {}).get("spend_inr") or 0.0) - sum(own.values()))
    ad_total = sum(r["ad_leads"] for r in conv) or 0
    out = []
    for r in conv:
        lang = r["lang"]
        msg_cost = (m.get(lang, 0) + t.get(lang, 0)) * MSG_RATE_GST
        ad_cost = own.get(lang, 0.0) + (ad_spend * r["ad_leads"] / ad_total if ad_total else 0.0)
        cost = msg_cost + ad_cost
        out.append({
            "lang": lang, "talked": r["talked"], "trials": r["trials"], "subs": r["subs"],
            "messages": m.get(lang, 0), "templates": t.get(lang, 0), "ad_leads": r["ad_leads"],
            "msg_cost_inr": round(msg_cost, 2), "ad_cost_inr": round(ad_cost, 2), "cost_inr": round(cost, 2),
            "cost_per_trial_inr": round(cost / r["trials"], 2) if r["trials"] else None,
            "cost_per_sub_inr": round(cost / r["subs"], 2) if r["subs"] else None,
        })
    return sorted((x for x in out if x["talked"] or x["trials"]), key=lambda x: -x["talked"])


_RET_SQL = """SELECT
                 count(*) FILTER (WHERE s.trial_start >= $1 AND s.trial_start > u.created_at) AS r_trials,
                 count(*) FILTER (WHERE s.sub_start >= $1 AND s.sub_start > u.created_at)     AS r_subs,
                 count(*) FILTER (WHERE s.trial_start >= $1 AND s.trial_start > u.created_at
                                    AND s.trial_start < NOW() - INTERVAL '4 days')            AS r_trials_done,
                 count(*) FILTER (WHERE s.trial_start >= $1 AND s.trial_start > u.created_at
                                    AND s.trial_start < NOW() - INTERVAL '4 days' AND s.sub_start IS NOT NULL) AS r_subs_done,
                 count(*) FILTER (WHERE s.trial_start > u.created_at
                                    AND s.trial_start < NOW() - INTERVAL '4 days')            AS r_all_trials_done,
                 count(*) FILTER (WHERE s.trial_start > u.created_at
                                    AND s.trial_start < NOW() - INTERVAL '4 days' AND s.sub_start IS NOT NULL) AS r_all_subs_done,
                 min(s.trial_start) FILTER (WHERE s.trial_start > u.created_at)               AS r_first_trial
               FROM users u JOIN user_segments s ON s.phone = u.phone
              WHERE u.ctwa_first_at IS NULL"""


async def _live_patch(data: dict, days: int, lang: str) -> dict:
    """The cheap, time-sensitive parts (retargeting trials / subs / T2S, the
    acquisition spend cut and blended T2S) are recomputed per request (memo 60 s)
    and laid over the background copy, which for 30 days can be 15 min old and
    from an older build."""
    hit = _cached(("patch", days, lang), 60.0)
    if hit is None:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        async with pool().acquire() as con:
            r = dict(await con.fetchrow(_RET_SQL, since))
        r.update(period_from=_iso(since), done_before=_iso(datetime.now(timezone.utc) - timedelta(days=4)),
                 r_first_trial=_iso(r.get("r_first_trial")))
        hit = {"tiles": r}
        c = data.get("ctwa")
        if c:
            sp = c.get("ads")
            cut = await _ctwa_cut(since, lang, sp)
            async with pool().acquire() as con:
                allt = await con.fetchrow(
                    """SELECT count(*) FILTER (WHERE s.trial_start >= u.ctwa_first_at AND s.trial_start < NOW() - INTERVAL '4 days') AS trials_done,
                              count(*) FILTER (WHERE s.trial_start >= u.ctwa_first_at AND s.trial_start < NOW() - INTERVAL '4 days'
                                                 AND s.sub_start IS NOT NULL) AS subs_done
                         FROM users u JOIN user_segments s USING (phone)
                        WHERE u.ctwa_first_at IS NOT NULL AND ($1 = '' OR u.ctwa_language = $1)""", lang)
            cc = {k: c.get(k) for k in ("leads", "trials", "installed", "subs", "subs_done", "trials_done")}
            _ctwa_costs_cut(cc, sp, cut)
            cc.update(all_trials_done=allt["trials_done"], all_subs_done=allt["subs_done"],
                      all_t2s_pct=round(100 * allt["subs_done"] / allt["trials_done"], 1) if allt["trials_done"] else None)
            hit["ctwa"] = {k: cc[k] for k in cc if k not in ("leads", "trials", "installed", "subs", "subs_done", "trials_done")}
        _remember(("patch", days, lang), hit)
    out = dict(data)
    out["tiles"] = {**(data.get("tiles") or {}), **hit["tiles"]}
    if data.get("ctwa") and hit.get("ctwa"):
        out["ctwa"] = {**data["ctwa"], **hit["ctwa"]}
    return out


@router.get("/admin/api/overview")
async def overview(request: Request, days: int = Query(1, ge=1, le=3650), lang: str = Query("")):
    _guard(request)
    lang = lang if lang in CTWA_LANGS else ""
    if (hit := _cached(("overview", days, lang), OVERVIEW_TTL_S)) is not None:
        return await _live_patch(hit, days, lang)
    # Shared copy written by the warm loop (whichever pod runs it), so every
    # filter answers instantly on every pod, like the ads dashboard.
    async with pool().acquire() as con:
        row = await con.fetchrow("SELECT data, at FROM dash_cache WHERE key=$1", f"overview:{days}:{lang}")
    if row:
        data = json.loads(row["data"]) if isinstance(row["data"], str) else row["data"]
        data["cached_at"] = row["at"].isoformat()
        return await _live_patch(_remember(("overview", days, lang), data), days, lang)
    # Never compute the heavy windows inside a request (it can take the pod down).
    if days > 10:
        raise HTTPException(status_code=503, detail="These numbers are still being prepared, try again in a few minutes.")
    return await _overview_data(days, lang)


# The overview reads ~1M message rows; the page should never wait for that.
# warm_loop() recomputes the common views in the background, and requests
# are answered from that copy (at most OVERVIEW_TTL_S old).
OVERVIEW_TTL_S = 60.0
WARM_DAYS = (1, 3, 7, 10)          # every round (~3 min)
WARM_DAYS_SLOW = (30,)             # every 5th round (~15 min), never at startup
# "All time" (3650) is not precomputed: on 27 Nov it took the pod down (memory).


async def _store(key: str, data: dict) -> None:
    from fastapi.encoders import jsonable_encoder
    async with pool().acquire() as con:
        await con.execute(
            """INSERT INTO dash_cache (key, data, at) VALUES ($1, $2::jsonb, NOW())
               ON CONFLICT (key) DO UPDATE SET data=EXCLUDED.data, at=NOW()""",
            key, json.dumps(jsonable_encoder(data)))


async def warm_loop() -> None:
    await asyncio.sleep(45)
    rnd = 0
    while True:
        for d in WARM_DAYS + (WARM_DAYS_SLOW if rnd % 5 == 4 else ()):
            for lg in ("",) + (CTWA_LANGS if d == 1 else ()):
                try:
                    await _store(f"overview:{d}:{lg}", await _overview_data(d, lg))
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"dashboard warm {d}d {lg or 'all'} failed: {exc}")
        rnd += 1
        # drop stale cache entries so the dict never grows without bound
        now = time.monotonic()
        for k in [k for k, (t0, _v) in _CACHE.items() if now - t0 > 900]:
            _CACHE.pop(k, None)
        await asyncio.sleep(150)


_inflight: dict[tuple, asyncio.Future] = {}


async def _overview_data(days: int, lang: str) -> dict:
    """One computation per (days, lang) at a time; callers share the result."""
    key = (days, lang)
    if key in _inflight:
        return await asyncio.shield(_inflight[key])
    fut = asyncio.get_running_loop().create_future()
    _inflight[key] = fut
    from app.db import SLOW
    tok = SLOW.set(True)
    try:
        data = await _overview_compute(days, lang)
        fut.set_result(data)
        return data
    except Exception as exc:
        fut.set_exception(exc)
        fut.exception()   # mark retrieved
        raise
    finally:
        SLOW.reset(tok)
        _inflight.pop(key, None)


async def _overview_compute(days: int, lang: str) -> dict:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    month_start = datetime.now(IST).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    intent_since = max(since, datetime.now(timezone.utc) - timedelta(days=7))
    from app.db import slow_pool
    async with (await slow_pool()).acquire() as con:
        # One pass per table (FILTER instead of one subquery per tile): the
        # old 30-subquery version took seconds once messages passed ~50k rows.
        t_users = await con.fetchrow(
            """SELECT count(*) AS users_total,
                      count(*) FILTER (WHERE created_at >= $1) AS users_new
                 FROM users""", since)
        # 27 Nov 2026: this used to scan from the 1st of the month and run four
        # regexes over every row (50 s on 3.3M messages). Now: counts for the
        # window, the month total from the (direction, created_at) index, and the
        # intent regexes over at most the last 7 days.
        t_msgs = await con.fetchrow(
            """SELECT
                 count(DISTINCT user_id) FILTER (WHERE direction='inbound')                        AS active_users,
                 count(*) FILTER (WHERE direction='inbound')                                       AS inbound,
                 count(*) FILTER (WHERE direction='inbound' AND content_type='audio')              AS inbound_voice,
                 count(*) FILTER (WHERE direction='outbound' AND content_type='text')              AS riya_text,
                 count(*) FILTER (WHERE direction='outbound' AND content_type='audio')             AS riya_voice,
                 count(*) FILTER (WHERE direction='outbound' AND status='failed')                  AS failed
               FROM messages WHERE created_at >= $1""", since)
        t_month = await con.fetchrow(
            """SELECT count(*) AS service_month FROM messages
                WHERE direction='outbound' AND created_at >= $1""", month_start)
        t_int = await con.fetchrow(
            """SELECT
                 count(*) FILTER (WHERE COALESCE(transcript, text_content) ~* '(call|baat karni|phone pe|video)')   AS i_call,
                 count(*) FILTER (WHERE COALESCE(transcript, text_content) ~* '(trial|price|paisa|₹|subscri|plan|app )') AS i_trial,
                 count(*) FILTER (WHERE COALESCE(transcript, text_content) ~* '(girlfriend|dost|friend|love|pyaar|shaadi)') AS i_friend,
                 count(*) FILTER (WHERE COALESCE(transcript, text_content) ~* '(job|interview|office|exam|college|school|work)') AS i_goal
               FROM messages WHERE direction='inbound' AND created_at >= $1""", intent_since)
        t_msgs = {**dict(t_msgs), **dict(t_month), **dict(t_int)}
        t_sess = await con.fetchrow(
            """SELECT count(*) FILTER (WHERE started_at >= $1)   AS chats_started,
                      count(*) FILTER (WHERE completed_at >= $1) AS chats_completed
                 FROM lesson_sessions WHERE started_at >= $1 OR completed_at >= $1""", since)
        t_tpl = await con.fetchrow(
            """SELECT count(*) AS templates_sent,
                      count(*) FILTER (WHERE status IN ('delivered','read')) AS templates_delivered,
                      count(*) FILTER (WHERE replied_at IS NOT NULL)        AS templates_replied
                 FROM template_sends WHERE sent_at >= $1""", since)
        t_fun = await con.fetchrow(
            """SELECT
                 count(*) FILTER (WHERE s.trial_start > u.created_at AND s.trial_start >= $1) AS trials_after_contact,
                 count(*) FILTER (WHERE s.sub_start > u.created_at AND s.sub_start >= $1)     AS subs_after_contact,
                 -- funnel: learners whose FIRST message to Riya was in the period
                 count(*) FILTER (WHERE u.created_at >= $1)                                   AS f_talked,
                 count(*) FILTER (WHERE u.created_at >= $1 AND s.trial_start > u.created_at)  AS f_trial,
                 count(*) FILTER (WHERE u.created_at >= $1 AND s.sub_start > u.created_at)    AS f_sub,
                 count(*) FILTER (WHERE u.created_at >= $1 AND s.sub_start > u.created_at
                                    AND s.segment='sub_cancelled' AND s.cancel_date > u.created_at) AS f_sub_cancelled,
                 count(*) FILTER (WHERE u.created_at >= $1 AND s.trial_start > u.created_at
                                    AND s.segment IN ('trial_cancelled','trial_expired'))     AS f_trial_dropped,
                 count(*) FILTER (WHERE u.created_at >= $1 AND s.segment='trial_active'
                                    AND s.trial_start > u.created_at)                         AS f_trial_active,
                 count(*) FILTER (WHERE u.created_at >= $1 AND s.segment='subscribed')        AS f_subscribed_now
               FROM users u LEFT JOIN user_segments s ON s.phone=u.phone""", since)
        # Retargeting = learners who did NOT come from a WhatsApp ad (app users we
        # reach with templates, then Riya). Trials / subs on their own day, after
        # first contact; T2S only over trials that have ended (started 4+ days ago).
        t_ret = await con.fetchrow(_RET_SQL, since)
        t = {**dict(t_users), **t_msgs, **dict(t_sess), **dict(t_tpl), **dict(t_fun), **dict(t_ret),
             "period_from": since, "done_before": datetime.now(timezone.utc) - timedelta(days=4)}
        latest = await con.fetch(
            """SELECT u.phone, u.name, COALESCE(s.segment,'not_in_app') AS segment,
                      m.content_type, COALESCE(m.transcript, m.text_content) AS text, m.created_at
                 FROM messages m JOIN users u ON u.id=m.user_id
                 LEFT JOIN user_segments s ON s.phone=u.phone
                WHERE m.direction='inbound' AND COALESCE(m.transcript, m.text_content) IS NOT NULL
                ORDER BY m.id DESC LIMIT 12"""
        )
        by_seg = await con.fetch(
            """SELECT COALESCE(s.segment,'not_in_app') AS segment,
                      COALESCE(s.app_language, u.language) AS lang,
                      count(*) AS users,
                      count(*) FILTER (WHERE s.trial_start > u.created_at) AS trials_after
                 FROM users u LEFT JOIN user_segments s ON s.phone=u.phone
                GROUP BY 1, 2 ORDER BY users DESC"""
        )
        # Daily series: one grouped pass per table, merged over the day range
        # here (the old per-day subqueries scanned each table 5 x days times).
        day_from = (datetime.now(IST) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        d_msgs = await con.fetch(
            """SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
                      count(DISTINCT user_id) FILTER (WHERE direction='inbound') AS active_users,
                      count(*) FILTER (WHERE direction='inbound')  AS inbound,
                      count(*) FILTER (WHERE direction='outbound') AS outbound
                 FROM messages WHERE created_at >= $1 GROUP BY 1""", day_from)
        d_users = await con.fetch(
            """SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date AS day, count(*) AS new_users
                 FROM users WHERE created_at >= $1 GROUP BY 1""", day_from)
        d_tpl = await con.fetch(
            """SELECT (sent_at AT TIME ZONE 'Asia/Kolkata')::date AS day, count(*) AS templates
                 FROM template_sends WHERE sent_at >= $1 GROUP BY 1""", day_from)
        by_day: dict = {}
        for rows in (d_msgs, d_users, d_tpl):
            for r in rows:
                by_day.setdefault(r["day"], {}).update({k: v for k, v in dict(r).items() if k != "day"})
        today = datetime.now(IST).date()
        daily = []
        for i in range(days):
            day = today - timedelta(days=days - 1 - i)
            row = by_day.get(day, {})
            daily.append({"day": day.isoformat(),
                          "active_users": row.get("active_users", 0), "inbound": row.get("inbound", 0),
                          "outbound": row.get("outbound", 0), "new_users": row.get("new_users", 0),
                          "templates": row.get("templates", 0)})
        seg_sync = await con.fetchrow(
            "SELECT finished_at, status, rows_upserted FROM segment_sync_runs ORDER BY id DESC LIMIT 1"
        )
        # Campaign economics: what the templates in this period cost, and the
        # trials / subscriptions the app sheet shows soon after a send.
        camp = await con.fetchrow(
            """
            WITH sends AS (
              SELECT phone, category, sent_at FROM template_sends
               WHERE sent_at >= $1 AND status IN ('sent','delivered','read')
            ),
            per_phone AS (
              SELECT s.phone, min(s.sent_at) AS first_sent, max(s.sent_at) AS last_sent
                FROM sends s GROUP BY s.phone
            )
            SELECT
              (SELECT count(*) FROM sends)                                            AS sends,
              (SELECT count(*) FROM per_phone)                                        AS reached,
              (SELECT count(*) FILTER (WHERE category='marketing') FROM sends)        AS marketing_sends,
              (SELECT count(*) FILTER (WHERE COALESCE(category,'utility')<>'marketing') FROM sends) AS utility_sends,
              (SELECT count(*) FROM per_phone p JOIN user_segments g ON g.phone=p.phone
                 WHERE g.trial_start >= p.first_sent
                   AND g.trial_start <  p.last_sent + make_interval(days => $2))      AS trials,
              (SELECT count(*) FROM per_phone p JOIN user_segments g ON g.phone=p.phone
                 WHERE g.sub_start >= p.first_sent
                   AND g.sub_start <  p.last_sent + make_interval(days => $3))        AS subs,
              (SELECT count(*) FROM per_phone p JOIN template_sends t ON t.phone=p.phone
                 WHERE t.replied_at >= p.first_sent)                                  AS replied
            """,
            since, ATTRIB_TRIAL_DAYS, ATTRIB_SUB_DAYS,
        )
    meta = await _meta_spend(since)
    tiles = t
    billable = max(0, tiles["service_month"] - FREE_SERVICE_PER_MONTH)
    cost = {
        "meta_service_month_inr": round(billable * SERVICE_RATE_INR, 2),
        "service_free_left": max(0, FREE_SERVICE_PER_MONTH - tiles["service_month"]),
        "gemini_est_inr": round(tiles["riya_text"] * GEMINI_PER_REPLY_INR, 2),
        "tts_est_inr": round(tiles["riya_voice"] * TTS_PER_NOTE_INR, 2),
        "meta_service_period_inr": round(
            (tiles["riya_text"] + tiles["riya_voice"]) * SERVICE_RATE_INR, 2),
    }
    cp = dict(camp) if camp else {}
    tpl_spend = (cp.get("marketing_sends", 0) * TEMPLATE_RATE_INR["marketing"]
                 + cp.get("utility_sends", 0) * TEMPLATE_RATE_INR["utility"])
    # Meta's own bill for the period when we have it (GST included); else the estimate.
    spend = meta["total_gst_inr"] if meta else tpl_spend + cost["meta_service_period_inr"]
    trials, subs = cp.get("trials", 0), cp.get("subs", 0)
    revenue = subs * 299 + trials * 2
    campaign = {
        **cp,
        "template_spend_inr": round(tpl_spend, 2),
        "chat_spend_inr": cost["meta_service_period_inr"],
        "spend_inr": round(spend, 2),
        "revenue_inr": revenue,
        "cost_per_trial_inr": round(spend / trials, 2) if trials else None,
        "cost_per_sub_inr": round(spend / subs, 2) if subs else None,
        "roas": round(revenue / spend, 2) if spend else None,
        "attrib_trial_days": ATTRIB_TRIAL_DAYS,
        "attrib_sub_days": ATTRIB_SUB_DAYS,
    }
    # Click-to-WhatsApp ad leads, all languages (feeds the language split's
    # ad-spend share) and, when a language is picked, that language only.
    # The ad card uses whole IST days (1 = today since midnight), the same days
    # Meta bills spend for, so spend and trials cover exactly the same window.
    day0 = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    since = day0
    ctwa_all = await _ctwa_block(since, "")
    ctwa = ctwa_all if not lang else await _ctwa_block(since, lang)
    if ctwa is not None:
        ctwa["lang"] = lang
        ctwa["by_lang"] = await _ctwa_by_lang(since)
        ctwa["daily"] = await _ctwa_daily(since, lang)

    by_lang = await _by_language(since, ctwa_all)
    return _remember(("overview", days, lang), {
        "by_lang": by_lang,
        "days": days,
        "tiles": tiles,
        "cost": cost,
        "campaign": campaign,
        "meta_spend": meta,
        "ctwa": ctwa,
        "by_segment": _rows(by_seg),
        "latest": _rows(latest),
        "daily": daily,
        "segment_sync": _rows([seg_sync])[0] if seg_sync else None,
        "generated_at": _iso(datetime.now(timezone.utc)),
    })


@router.get("/admin/api/conversations")
async def conversations(request: Request, q: str = "", limit: int = Query(60, le=300),
                        segment: str = "", lang: str = ""):
    _guard(request)
    async with pool().acquire() as con:
        # Pick the page of learners first (latest message per user comes from
        # the (user_id, id) index), then compute the per-row details only for
        # those. The old shape ran 12 subqueries for every user before LIMIT.
        rows = await con.fetch(
            """
            WITH page AS (
              -- Newest-active learners first, straight off the users_last_active_idx
              -- index (27 Nov 2026: the old DISTINCT ON over every message took ~7 s).
              SELECT u.id, u.phone, u.name, u.language, u.created_at, u.last_active_at, u.admin_seen_at,
                     s.app_language, s.segment, s.trial_start, s.plan
                FROM users u
                LEFT JOIN user_segments s ON s.phone=u.phone
               WHERE NOT u.blocked
                 AND ($1 = '' OR u.phone LIKE '%' || $1 || '%' OR u.name ILIKE '%' || $1 || '%')
                 AND ($2 = '' OR COALESCE(s.segment,'not_in_app') = $2)
                 AND ($3 = '' OR COALESCE(s.app_language, u.language) = $3)
               ORDER BY u.last_active_at DESC NULLS LAST
               LIMIT $4
            )
            SELECT p.phone, p.name, COALESCE(p.app_language, p.language) AS lang,
                   COALESCE(p.segment, 'not_in_app') AS segment, p.created_at, p.last_active_at,
                   agg.inbound, agg.outbound, li.text AS last_in_text, lt.text AS last_text,
                   ls.status AS session_status, ls.message_count AS session_count,
                   lt.direction AS last_dir, lt.content_type AS last_type, lt.status AS last_status,
                   COALESCE(lt.created_at, p.last_active_at) AS last_at, agg.recent_inbound, agg.unread,
                   p.trial_start > p.created_at AS trial_after, p.plan
              FROM page p
              LEFT JOIN LATERAL (
                SELECT count(*) FILTER (WHERE m.direction='inbound')  AS inbound,
                       count(*) FILTER (WHERE m.direction='outbound') AS outbound,
                       count(*) FILTER (WHERE m.direction='inbound'
                                          AND m.created_at > NOW() - INTERVAL '24 hours') AS recent_inbound,
                       count(*) FILTER (WHERE m.direction='inbound'
                                          AND m.created_at > COALESCE(p.admin_seen_at, to_timestamp(0))) AS unread
                  FROM messages m WHERE m.user_id=p.id) agg ON TRUE
              LEFT JOIN LATERAL (
                SELECT COALESCE(m.transcript, m.text_content) AS text FROM messages m
                 WHERE m.user_id=p.id AND m.direction='inbound' ORDER BY m.id DESC LIMIT 1) li ON TRUE
              LEFT JOIN LATERAL (
                SELECT COALESCE(m.transcript, m.text_content) AS text, m.direction, m.content_type, m.status,
                       m.created_at
                  FROM messages m
                 WHERE m.user_id=p.id AND NOT (m.direction='outbound' AND m.content_type='audio')
                 ORDER BY m.id DESC LIMIT 1) lt ON TRUE
              LEFT JOIN LATERAL (
                SELECT l.status, l.message_count FROM lesson_sessions l
                 WHERE l.user_id=p.id ORDER BY l.id DESC LIMIT 1) ls ON TRUE
             ORDER BY p.last_active_at DESC NULLS LAST
            """,
            q.strip(), segment, lang, limit,
        )
    return {"items": _rows(rows)}


@router.get("/admin/api/conversation/{phone}")
async def conversation(request: Request, phone: str):
    _guard(request)
    p = _digits(phone)
    async with pool().acquire() as con:
        user = await con.fetchrow("SELECT * FROM users WHERE phone=$1", p)
        if not user:
            raise HTTPException(status_code=404, detail="no such user")
        last_in = await con.fetchval(
            "SELECT max(created_at) FROM messages WHERE user_id=$1 AND direction='inbound'", user["id"]
        )
        seg = await con.fetchrow("SELECT * FROM user_segments WHERE phone=$1", p)
        sessions = await con.fetch(
            "SELECT * FROM lesson_sessions WHERE user_id=$1 ORDER BY id DESC LIMIT 20", user["id"]
        )
        msgs = await con.fetch(
            """SELECT id, session_id, direction, content_type, text_content, transcript,
                      counted, status, status_at, error_text, created_at, sent_by,
                      (audio_url IS NOT NULL AND audio_url NOT LIKE 'drymedia%') AS has_media
                 FROM messages WHERE user_id=$1 ORDER BY id ASC LIMIT 500""",
            user["id"],
        )
        tmpl = await con.fetch(
            "SELECT * FROM template_sends WHERE phone=$1 ORDER BY id DESC LIMIT 20", p
        )
    return {
        "user": _rows([user])[0],
        "segment": _rows([seg])[0] if seg else None,
        "sessions": _rows(sessions),
        "messages": _rows(msgs),
        "templates": _rows(tmpl),
        "last_inbound_at": _iso(last_in),
        "window_until": _iso(last_in + timedelta(hours=24)) if last_in else None,
    }


@router.post("/admin/api/conversation/{phone}/seen")
async def conversation_seen(request: Request, phone: str):
    """The dashboard opened this chat: clear its unread badge."""
    _guard(request)
    async with pool().acquire() as con:
        await con.execute("UPDATE users SET admin_seen_at=NOW() WHERE phone=$1", _digits(phone))
    return {"ok": True}


@router.post("/admin/api/conversation/{phone}/send")
async def conversation_send(request: Request, phone: str):
    """A human reply typed on the dashboard. Free-form text, so only inside the
    learner's 24-hour window; recorded as outbound with sent_by='admin' so Riya
    sees it in her history and the chat shows who wrote it."""
    _guard(request)
    p = _digits(phone)
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="Type a message first")
    async with pool().acquire() as con:
        user = await con.fetchrow("SELECT id, opted_out FROM users WHERE phone=$1", p)
        if not user:
            raise HTTPException(status_code=404, detail="no such user")
        last_in = await con.fetchval(
            "SELECT max(created_at) FROM messages WHERE user_id=$1 AND direction='inbound'", user["id"]
        )
        session_id = await con.fetchval(
            "SELECT id FROM lesson_sessions WHERE user_id=$1 ORDER BY id DESC LIMIT 1", user["id"]
        )
    if user["opted_out"]:
        raise HTTPException(status_code=409, detail="This learner sent STOP; nothing can be sent until they send START")
    if not last_in or last_in < datetime.now(timezone.utc) - timedelta(hours=24):
        raise HTTPException(status_code=409, detail="The learner last wrote more than 24 hours ago; WhatsApp allows approved templates only now")
    wamid = await whatsapp.send_text(p, text)
    if not wamid:
        raise HTTPException(status_code=502, detail="WhatsApp did not accept the message; see the app logs")
    async with pool().acquire() as con:
        row = await con.fetchrow(
            """INSERT INTO messages (session_id, user_id, wa_message_id, direction, content_type,
                                     text_content, counted, sent_by, status, status_at)
               VALUES ($1,$2,$3,'outbound','text',$4,FALSE,'admin','sent',NOW())
               RETURNING id, direction, content_type, text_content, counted, status, created_at, sent_by""",
            session_id, user["id"], wamid, text,
        )
    return {"message": _rows([row])[0]}


@router.get("/admin/api/media/{message_id}")
async def media(request: Request, message_id: int):
    """The photo / sticker / voice note / video behind a message, fetched from
    Meta by the media id we stored, cached in memory."""
    _guard(request)
    async with pool().acquire() as con:
        mid = await con.fetchval("SELECT audio_url FROM messages WHERE id=$1", message_id)
    if not mid or mid.startswith("drymedia"):
        raise HTTPException(status_code=404, detail="no media stored for this message")
    if mid.startswith("http"):
        return RedirectResponse(mid)
    hit = _MEDIA_CACHE.get(mid)
    if hit is None:
        try:
            hit = await stt.download_media(mid, max_bytes=MEDIA_MAX_BYTES)
        except stt.AudioTooLong:
            raise HTTPException(status_code=413, detail="file too large to preview")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Meta did not return the file (kept ~30 days): {str(exc)[:160]}")
        while _MEDIA_CACHE and (
            len(_MEDIA_CACHE) >= _MEDIA_CACHE_MAX
            or sum(len(v[0]) for v in _MEDIA_CACHE.values()) + len(hit[0]) > _MEDIA_CACHE_MAX_BYTES
        ):
            _MEDIA_CACHE.pop(next(iter(_MEDIA_CACHE)))
        if len(hit[0]) <= _MEDIA_CACHE_MAX_BYTES:
            _MEDIA_CACHE[mid] = hit
    data, mime = hit
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/admin/api/templates")
async def templates(request: Request, days: int = Query(30, ge=1, le=3650)):
    _guard(request)
    if (hit := _cached(("templates", days))) is not None:
        return hit
    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with pool().acquire() as con:
        summary = await con.fetch(
            """SELECT template, COALESCE(campaign,'') AS campaign, COALESCE(category,'') AS category,
                      count(*) AS total,
                      count(*) FILTER (WHERE status IN ('sent','delivered','read')) AS sent,
                      count(*) FILTER (WHERE status IN ('delivered','read')) AS delivered,
                      count(*) FILTER (WHERE status='read') AS read,
                      count(*) FILTER (WHERE status='failed') AS failed,
                      count(*) FILTER (WHERE status='queued') AS queued,
                      count(*) FILTER (WHERE status='dry_run') AS dry_run,
                      count(*) FILTER (WHERE status='skipped') AS skipped,
                      count(*) FILTER (WHERE replied_at IS NOT NULL) AS replied
                 FROM template_sends WHERE created_at >= $1
                GROUP BY 1, 2, 3 ORDER BY total DESC""",
            since,
        )
        recent = await con.fetch(
            "SELECT * FROM template_sends WHERE created_at >= $1 ORDER BY id DESC LIMIT 100", since
        )
        timing = await con.fetchrow(
            """SELECT count(*) FILTER (WHERE replied_at IS NOT NULL) AS replied,
                      count(*) FILTER (WHERE replied_at - sent_at < INTERVAL '1 hour')   AS lt_1h,
                      count(*) FILTER (WHERE replied_at - sent_at >= INTERVAL '1 hour'
                                         AND replied_at - sent_at < INTERVAL '6 hours')  AS h1_6,
                      count(*) FILTER (WHERE replied_at - sent_at >= INTERVAL '6 hours'
                                         AND replied_at - sent_at < INTERVAL '24 hours') AS h6_24,
                      count(*) FILTER (WHERE replied_at - sent_at >= INTERVAL '24 hours') AS gt_24h,
                      percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM replied_at - sent_at))
                        FILTER (WHERE replied_at IS NOT NULL) AS median_s
                 FROM template_sends WHERE sent_at >= $1""",
            since,
        )
        by_hour = await con.fetch(
            """SELECT EXTRACT(HOUR FROM replied_at AT TIME ZONE 'Asia/Kolkata')::int AS hour, count(*) AS n
                 FROM template_sends WHERE replied_at >= $1 GROUP BY 1 ORDER BY 1""",
            since,
        )
    return _remember(("templates", days), {
        "days": days, "summary": _rows(summary), "recent": _rows(recent),
        "timing": dict(timing) if timing else {}, "reply_by_hour": _rows(by_hour),
        "planned": PLANNED_TEMPLATES})


# What the sequencer will send once the real number is connected and Meta has
# approved the templates. Status is kept here until templates exist in Meta.
PLANNED_TEMPLATES = [
    {"campaign": "login_welcome", "trigger": "App login, no trial, ~1 h later (from the hourly sheet sync)",
     "category": "marketing", "content": "Image or short Riya video + Hinglish hello + 'Reply to practise' button",
     "status": "to write and submit"},
    {"campaign": "trial_started", "trigger": "Trial starts (segment becomes trial_active)",
     "category": "utility", "content": "Trial confirmed, how to use the 3 days, Riya call nudge",
     "status": "to write and submit"},
    {"campaign": "trial_ending", "trigger": "Day 3 of trial, morning",
     "category": "utility", "content": "Trial ends today, ₹299/month continues, cancel anytime",
     "status": "to write and submit"},
    {"campaign": "winback_cancelled", "trigger": "7 days after trial/plan cancel, once",
     "category": "marketing", "content": "One line from Riya, ₹299/month, no ₹2 trial talk",
     "status": "to write and submit"},
    {"campaign": "daily_lesson", "trigger": "Daily 7 pm IST to opted-in learners (later)",
     "category": "marketing", "content": "Today's line + 'Start' quick reply (opens the 10-message chat)",
     "status": "later"},
]


@router.get("/admin/api/segments")
async def segments_api(request: Request):
    _guard(request)
    from app import segments
    return await segments.stats()


# ------------------------------------------------------------------ html
# Direction: an internal console for Riya, the WhatsApp English tutor, built to
# look like the thing it watches. Character: familiar, calm, exact. World:
# WhatsApp Web in the light theme — the chat list, the wallpaper, the bubbles.
# Moments: the conversation pane rendered as a real chat, and one daily chart.
# Signature: WhatsApp's ticks (grey sent/delivered, blue read) wherever a
# message status appears.
#
# Pages (hash routes): #/ dashboard · #/chats[/phone] live chats · #/templates ·
# #/segments. One top bar names the page you are on.

LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><link rel="icon" type="image/png" sizes="32x32" href="/admin/icon-32.png"><link rel="icon" type="image/png" sizes="192x192" href="/admin/icon.png"><link rel="apple-touch-icon" href="/admin/icon.png"><title>Riya admin</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f0f2f5;--card:#fff;--ink:#111b21;--mute:#667781;--line:rgba(17,27,33,.08);--teal:#008069;--green:#25d366}
*{box-sizing:border-box}html,body{height:100%;margin:0}
body{font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:var(--ink);background:var(--bg) linear-gradient(var(--teal),var(--teal)) no-repeat;background-size:100% 128px;display:grid;place-items:center}
form{background:var(--card);width:min(400px,calc(100vw - 32px));padding:32px;border-radius:12px;box-shadow:0 8px 24px rgba(0,0,0,.06)}
.who{display:flex;align-items:center;gap:12px;margin-bottom:20px}
.av{width:44px;height:44px;border-radius:50%;background:#d9fdd3;color:var(--teal);display:grid;place-items:center;font-weight:500;font-size:16px}
h1{font-size:17px;font-weight:500;margin:0}.sub{color:var(--mute);font-size:13px;margin-top:2px}
label{display:block;color:var(--mute);font-size:13px;margin-bottom:6px}
input{width:100%;height:40px;padding:0 12px;border:1px solid var(--line);border-radius:8px;font:inherit;background:#f0f2f5;color:var(--ink)}
input:focus{outline:2px solid var(--teal);outline-offset:1px;background:#fff}
button{width:100%;height:40px;margin-top:16px;border:0;border-radius:8px;background:var(--teal);color:#fff;font:inherit;font-weight:500;cursor:pointer}
button:hover{background:#016e5b}.err{color:#b42318;font-size:13px;margin-top:8px}
</style></head><body>
<form method="post" action="/admin/login">
 <div class="who"><div class="av">R</div><div><h1>Riya admin</h1><div class="sub">Sahi English on WhatsApp</div></div></div>
 <label for="pw">Password</label>
 <input id="pw" name="password" type="password" autofocus autocomplete="current-password"><!--err-->
 <button>Open</button>
</form></body></html>"""

PAGE_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<link rel="icon" type="image/png" sizes="32x32" href="/admin/icon-32.png"><link rel="icon" type="image/png" sizes="192x192" href="/admin/icon.png"><link rel="apple-touch-icon" href="/admin/icon.png"><title>Riya admin</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{
 --bg:#f0f2f5;--panel:#ffffff;--raised:#f0f2f5;--wall:#efeae2;--line:rgba(17,27,33,.08);
 --ink:#111b21;--ink2:#3b4a54;--mute:#667781;
 --teal:#008069;--teal-ink:#00705b;--teal-soft:#e7fce3;--green:#25d366;--out:#d9fdd3;--tick:#8696a0;--tick-read:#53bdeb;
 --pos:#1a7f37;--neg:#b42318;
 --ease:cubic-bezier(.22,1,.36,1)}
*{box-sizing:border-box}html,body{height:100%;margin:0}
body{font:14px/20px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:var(--ink);background:var(--bg);font-variant-numeric:tabular-nums;display:flex;flex-direction:column}
button,input,select{font:inherit;color:inherit}a{color:inherit;text-decoration:none}
svg.i{width:18px;height:18px;stroke:currentColor;fill:none;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round;flex:none}
/* top bar */
.top{height:56px;flex:none;background:var(--teal);color:#fff;display:flex;align-items:center;gap:8px;padding:0 20px}
.brand{display:flex;align-items:center;gap:10px;margin-right:16px}
.brand .me{width:32px;height:32px;border-radius:50%;background:#fff;color:var(--teal);display:grid;place-items:center;font-weight:500}
.brand b{font-weight:500;font-size:16px}
.nav{display:flex;gap:4px;height:56px}
.nav a{display:flex;align-items:center;gap:8px;padding:0 14px;color:rgba(255,255,255,.85);border-bottom:3px solid transparent;transition:color .15s var(--ease),border-color .15s var(--ease)}
.nav a:hover{color:#fff}.nav a.on{color:#fff;border-bottom-color:#fff}
.top .sp{flex:1}
.top select{height:32px;border:1px solid rgba(255,255,255,.35);border-radius:8px;background:rgba(255,255,255,.12);color:#fff;padding:0 8px}
.top select option{color:var(--ink)}
.top .ib{color:#fff}
.ib{width:36px;height:36px;border:0;background:transparent;border-radius:50%;color:var(--mute);display:grid;place-items:center;cursor:pointer;transition:background .15s var(--ease)}
.ib:hover{background:rgba(255,255,255,.14)}.side .ib:hover,.main .ib:hover{background:rgba(17,27,33,.06)}
.page{flex:1;min-height:0;overflow:auto}
.wrap{max-width:1200px;margin:0 auto;padding:24px}
.ph{display:flex;align-items:baseline;justify-content:space-between;gap:16px;margin:4px 0 16px}
.ph h1{font-size:22px;line-height:28px;font-weight:500;margin:0}.ph .sub{color:var(--mute)}
/* cards */
.acq{background:var(--panel);border-radius:12px;padding:20px;box-shadow:0 1px 2px rgba(0,0,0,.05);margin-bottom:12px}
.acq h3{font-size:14px;margin:18px 0 8px}
.blocks{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:14px 0}
.blk{border:1px solid var(--line);border-radius:10px;padding:12px 14px;min-width:0}
.blk .k{color:var(--mute);font-size:12px}.blk .v{font-size:24px;font-weight:500;margin-top:6px;font-variant-numeric:tabular-nums}.blk .s{color:var(--mute);font-size:12px;margin-top:4px}
.blk.acc{border-color:var(--teal)}.blk.acc .v{color:var(--teal-ink)}.blk.spend{background:var(--raised)}
.acq-funnel{display:grid;gap:6px}.minis{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px;margin-bottom:8px}.mini{background:var(--raised);border-radius:10px;padding:10px 12px;min-width:0}.mini .mk{font-size:12px;color:var(--ink2);margin-bottom:6px}.mini .ms{font-size:12px;color:var(--ink2);margin-top:4px}.mb{fill:var(--teal)}.mt{font-size:9px;fill:var(--ink2)}tr.sel td{background:var(--raised)}.mute{color:var(--ink2);font-size:11px}.blk .v.neg{color:var(--neg)}
.af{display:grid;grid-template-columns:minmax(150px,220px) 1fr 70px 130px;gap:10px;align-items:center;font-size:13px}
.aft{height:14px;background:var(--raised);border-radius:4px;overflow:hidden}.aft i{display:block;height:100%;background:var(--teal)}
.afn{text-align:right;font-variant-numeric:tabular-nums;font-weight:500}.afp{color:var(--mute);font-size:12px}
table.slots td,table.slots th{white-space:nowrap}
.blocks3>.card{margin-bottom:0!important}
@media (max-width:760px){.af{grid-template-columns:1fr 60px}.af .aft,.af .afp{display:none}}
.card{background:var(--panel);border-radius:12px;padding:20px;box-shadow:0 1px 2px rgba(0,0,0,.05)}
.card h2{font-size:15px;font-weight:500;margin:0 0 4px}.card .h2s{color:var(--mute);font-size:13px;margin-bottom:16px}
.grid{display:grid;gap:12px;margin-bottom:12px}
.g4{grid-template-columns:repeat(4,1fr)}.g3{grid-template-columns:repeat(3,1fr)}.g21{grid-template-columns:2fr 1fr}.g12{grid-template-columns:1fr 2fr}
.stat{background:var(--panel);border-radius:12px;padding:16px 20px;box-shadow:0 1px 2px rgba(0,0,0,.05)}
.stat .k{color:var(--mute);font-size:13px}.stat .v{font-size:28px;line-height:32px;font-weight:500;margin-top:8px}.stat .v.acc{color:var(--teal-ink)}
.stat .s{color:var(--mute);font-size:13px;margin-top:4px}
/* funnel */
.funnel{display:grid;grid-template-columns:repeat(5,1fr);gap:0;border-radius:12px;overflow:hidden;background:var(--panel);box-shadow:0 1px 2px rgba(0,0,0,.05);margin-bottom:12px}
.fs{padding:20px;border-right:1px solid var(--line);position:relative}
.fs:last-child{border-right:0}
.fs .k{color:var(--mute);font-size:13px;display:flex;align-items:center;gap:6px}
.fs .v{font-size:32px;line-height:36px;font-weight:500;margin-top:10px}.fs .v.acc{color:var(--teal-ink)}.fs .v.neg{color:var(--neg)}
.fs .r{color:var(--mute);font-size:13px;margin-top:6px}
.fs .bar{height:4px;background:var(--raised);border-radius:2px;margin-top:14px;overflow:hidden}.fs .bar i{display:block;height:100%;background:var(--teal)}
.fs .bar i.neg{background:#e0a4a0}
/* cta */
.cta{display:flex;align-items:center;justify-content:space-between;gap:16px;background:var(--panel);border-radius:12px;padding:20px 20px 20px 24px;box-shadow:0 1px 2px rgba(0,0,0,.05);margin-bottom:12px}
.cta .t b{display:block;font-size:16px;font-weight:500}.cta .t span{color:var(--mute)}
.btn{display:inline-flex;align-items:center;gap:10px;height:48px;padding:0 24px;border-radius:10px;background:var(--teal);color:#fff;font-size:15px;font-weight:500;border:0;cursor:pointer;transition:background .15s var(--ease);white-space:nowrap}
.btn:hover{background:#016e5b}.btn svg{width:20px;height:20px}
.btn.sm{height:36px;padding:0 14px;font-size:14px}
.btn.ghost{background:transparent;color:var(--teal-ink);border:1px solid var(--line)}.btn.ghost:hover{background:var(--raised)}
/* chart */
.chart{height:200px;display:grid;grid-template-columns:repeat(var(--n),1fr);gap:8px;align-items:end;border-bottom:1px solid var(--line)}
.col{display:grid;grid-template-columns:1fr 1fr;gap:2px;align-items:end;height:100%}
.col i{display:block;border-radius:3px 3px 0 0;background:var(--teal);min-height:2px}.col i.q{background:#d1d7db}
.xl{display:grid;grid-template-columns:repeat(var(--n),1fr);gap:8px;margin-top:6px;color:var(--mute);font-size:11px;text-align:center}
.legend{display:flex;gap:16px;color:var(--mute);font-size:13px;margin-top:12px}.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;background:var(--teal);margin-right:6px;vertical-align:-1px}.legend i.q{background:#d1d7db}
.hbar{display:grid;grid-template-columns:150px 1fr 48px;gap:10px;align-items:center;font-size:13px;margin:8px 0}
.hbar .t{height:8px;background:var(--raised);border-radius:4px;overflow:hidden}.hbar .t i{display:block;height:100%;background:var(--teal)}
.hbar .n{text-align:right;color:var(--ink2)}
.kv{display:grid;grid-template-columns:1fr auto;gap:10px 16px;font-size:14px}.kv .m{color:var(--mute)}.kv .tot{border-top:1px solid var(--line);padding-top:10px;font-weight:500}
.note{color:var(--mute);font-size:12px;line-height:16px;margin-top:16px}
table{width:100%;border-collapse:collapse}th,td{padding:10px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--mute);font-weight:400;font-size:13px}td.r,th.r{text-align:right}tr.click{cursor:pointer}tr.click:hover td{background:var(--raised)}
td:first-child,th:first-child{padding-left:0}td:last-child,th:last-child{padding-right:0}
.seg{display:inline-block;font-size:11px;line-height:18px;padding:0 6px;border-radius:4px;background:var(--raised);color:var(--ink2);white-space:nowrap}
.seg.subscribed,.seg.trial_active{background:var(--teal-soft);color:var(--teal-ink)}
.pill{display:inline-block;background:var(--raised);border-radius:4px;padding:0 6px;font-size:12px;line-height:18px;color:var(--ink2)}
.empty{padding:32px 16px;text-align:center;color:var(--mute)}
/* latest list */
.feed{display:flex;flex-direction:column}
.fi{display:grid;grid-template-columns:40px 1fr auto;gap:12px;padding:10px 0;border-bottom:1px solid var(--line);cursor:pointer;align-items:start}
.fi:last-child{border-bottom:0}.fi:hover .tx{color:var(--teal-ink)}
.fi .nm{font-size:14px}.fi .nm .seg{margin-left:6px;vertical-align:1px}
.fi .tx{color:var(--ink2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.fi time{color:var(--mute);font-size:12px;white-space:nowrap}
.av{width:40px;height:40px;border-radius:50%;display:grid;place-items:center;font-size:15px;font-weight:500;color:#1f2c34;flex:none}
/* chats page: two panes */
.chats{height:100%;display:grid;grid-template-columns:400px 1fr;grid-template-rows:minmax(0,1fr);background:var(--panel)}
.side{display:flex;flex-direction:column;border-right:1px solid var(--line);min-width:0;min-height:0}
.side-head{height:56px;padding:0 8px 0 16px;display:flex;align-items:center;gap:8px;background:var(--raised);border-bottom:1px solid var(--line)}
.side-head b{font-weight:500;flex:1}.side-head span{color:var(--mute);font-size:13px}
.search{padding:8px 12px;border-bottom:1px solid var(--line)}
.search div{position:relative}.search svg{position:absolute;left:12px;top:9px;color:var(--mute)}
.search input{width:100%;height:36px;border:0;border-radius:8px;background:var(--raised);padding:0 12px 0 40px}
.search input:focus{outline:2px solid var(--teal);outline-offset:-1px}
.chips{display:flex;gap:6px;padding:8px 12px;overflow-x:auto;scrollbar-width:none;border-bottom:1px solid var(--line)}
.chips::-webkit-scrollbar{display:none}
.chip{height:28px;padding:0 12px;border-radius:14px;border:0;background:var(--raised);color:var(--ink2);cursor:pointer;white-space:nowrap;font-size:13px;transition:background .15s var(--ease)}
.chip.on{background:var(--teal-soft);color:var(--teal-ink)}
.list{flex:1;overflow:auto;min-height:0}
.row{display:grid;grid-template-columns:48px 1fr;gap:12px;padding:0 16px;cursor:pointer;height:72px;align-items:center;transition:background .15s var(--ease)}
.row:hover{background:var(--raised)}.row.on{background:#e9edef}
.row .av{width:48px;height:48px;font-size:17px}
.rb{border-bottom:1px solid var(--line);height:72px;display:flex;flex-direction:column;justify-content:center;min-width:0;gap:2px}
.l1{display:flex;justify-content:space-between;gap:8px;align-items:baseline}.l1 b{font-weight:400;font-size:16px;line-height:22px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.l1 time{color:var(--mute);font-size:12px;flex:none}.l1 time.fresh{color:var(--teal-ink)}
.l2{display:flex;justify-content:space-between;gap:8px;align-items:center;color:var(--mute);font-size:14px}
.l2 .p{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;align-items:center;gap:4px}
.badge{flex:none;min-width:20px;height:20px;padding:0 6px;border-radius:10px;background:var(--green);color:#fff;font-size:12px;line-height:20px;text-align:center;font-weight:500}
.main{display:flex;flex-direction:column;min-width:0;min-height:0;background:var(--bg)}
.main-head{height:56px;padding:0 16px;display:flex;align-items:center;gap:12px;background:var(--raised);border-bottom:1px solid var(--line)}
.main-head h1{font-size:16px;font-weight:500;margin:0;line-height:22px}.main-head .sub{color:var(--mute);font-size:13px;line-height:18px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.main-head .sp{flex:1;min-width:0}.main-head .av{width:40px;height:40px}
.back{display:none}
.profile{background:var(--panel);border-bottom:1px solid var(--line);padding:10px 20px;display:flex;gap:20px;flex-wrap:wrap;color:var(--ink2);font-size:13px}
.profile b{font-weight:500;color:var(--ink)}
.chat{flex:1;min-height:0;overflow:auto;background:var(--wall);padding:16px 6% 24px}
.day{display:flex;justify-content:center;margin:12px 0}.day span{background:#fff;color:var(--mute);font-size:12px;line-height:16px;padding:6px 12px;border-radius:8px;box-shadow:0 1px .5px rgba(11,20,26,.13)}
.sys{display:flex;justify-content:center;margin:8px 0}.sys span{background:#fff8c4;color:#54656f;font-size:12px;line-height:16px;padding:6px 12px;border-radius:8px;box-shadow:0 1px .5px rgba(11,20,26,.13)}
.b{position:relative;max-width:65%;margin:2px 0;padding:6px 8px 8px 9px;border-radius:8px;background:#fff;box-shadow:0 1px .5px rgba(11,20,26,.13);white-space:pre-wrap;word-break:break-word;font-size:14.2px;line-height:19px}
.b.first.in{border-top-left-radius:0}.b.first.out{border-top-right-radius:0}
.b.in{margin-right:auto}.b.out{margin-left:auto;background:var(--out)}
.b.first{margin-top:10px}
.b.first.in::before,.b.first.out::before{content:"";position:absolute;top:0;width:8px;height:13px}
.b.first.in::before{left:-8px;background:radial-gradient(circle at 0 100%,transparent 8px,#fff 8px)}
.b.first.out::before{right:-8px;background:radial-gradient(circle at 100% 100%,transparent 8px,var(--out) 8px)}
.b .meta{float:right;margin:8px -4px -6px 10px;display:flex;align-items:center;gap:3px;color:var(--mute);font-size:11px;line-height:15px}
.b .meta .tick{color:var(--tick)}.b .meta .tick.read{color:var(--tick-read)}.b .meta .fail{color:var(--neg)}
.b .err{display:block;color:var(--neg);font-size:12px;margin-top:4px}
.vn{display:flex;align-items:center;gap:10px;min-width:220px;padding:4px 0 2px}
.vn .play{width:34px;height:34px;display:grid;place-items:center;flex:none}
.vn .play svg{width:20px;height:20px;fill:var(--mute);stroke:none}
.vn .wave{flex:1;display:flex;align-items:center;gap:2px;height:24px}.vn .wave i{display:block;width:2px;border-radius:1px;background:#a8b6bf}
.b.out .vn .wave i{background:#8fb89a}
.vn .avm{width:34px;height:34px;border-radius:50%;background:var(--raised);display:grid;place-items:center;color:var(--mute);flex:none}
.vn .avm svg{width:18px;height:18px}
.vn.tx{display:block;margin-top:6px;padding-right:64px;color:var(--ink2);font-size:13.5px;min-width:0}
.tag{display:inline-flex;align-items:center;gap:6px;color:var(--mute);font-size:12px;margin-bottom:2px}
.pic{display:block;width:300px;max-width:100%;max-height:380px;object-fit:cover;border-radius:6px;margin:0 0 4px;background:var(--raised)}
.stk{display:block;width:150px;height:150px;object-fit:contain}
.b.stkb{background:transparent;box-shadow:none;padding:0}.b.stkb::before{display:none}.b.stkb .meta{position:absolute;right:-2px;bottom:-16px;margin:0}
.vid{display:block;width:300px;max-width:100%;max-height:380px;border-radius:6px;margin:0 0 4px;background:#000}
.doc{display:inline-flex;align-items:center;gap:8px;padding:8px 10px;border-radius:6px;background:rgba(11,20,26,.05);color:var(--ink);text-decoration:none;margin-bottom:2px}
.cap{display:block}.rd{display:block;color:var(--mute);font-size:12.5px;margin-top:4px;padding-right:56px}
.who{display:block;font-size:12.5px;color:var(--teal-ink);font-weight:500;margin-bottom:1px}
.vn .play.can{cursor:pointer;border-radius:50%}.vn .play.can:hover{background:rgba(11,20,26,.06)}.vn .play.on svg{fill:var(--teal)}
.vn .wave i.done{background:var(--teal)}.b.out .vn .wave i.done{background:var(--teal-ink)}
.vt{display:block;color:var(--mute);font-size:11px;line-height:14px;margin:-2px 0 0 44px;min-height:0}.vt:empty{display:none}
.composer{flex:none;background:var(--raised);border-top:1px solid var(--line);padding:8px 12px}
.composer .crow{display:flex;align-items:flex-end;gap:8px}
.composer textarea{flex:1;resize:none;border:0;border-radius:8px;background:#fff;padding:9px 12px;font:inherit;font-size:15px;line-height:20px;min-height:38px;max-height:120px}
.composer textarea:focus{outline:2px solid var(--teal);outline-offset:-1px}
.composer .send{width:40px;height:40px;border-radius:50%;border:0;background:var(--teal);color:#fff;display:grid;place-items:center;cursor:pointer;flex:none;transition:background .15s var(--ease)}
.composer .send:hover{background:var(--teal-ink)}.composer .send:disabled{background:#b7c4c9;cursor:default}
.composer.closed{color:var(--mute);font-size:13px;padding:12px 16px;text-align:center}
.cerr{color:var(--neg);font-size:12.5px;padding:0 4px 6px;min-height:0}.cerr:empty{display:none}
.welcome{height:100%;display:grid;place-items:center;text-align:center;color:var(--mute);padding:24px}
.welcome .big{width:72px;height:72px;border-radius:50%;background:var(--teal-soft);color:var(--teal-ink);display:grid;place-items:center;margin:0 auto 16px}
.welcome .big svg{width:32px;height:32px}
.welcome h2{font-weight:500;font-size:18px;color:var(--ink);margin:0 0 4px}
/* 28 Nov 2026: same look as /admin/ads, dark mode included */
@media (prefers-color-scheme:dark){:root{--bg:#0b141a;--panel:#111b21;--raised:#1f2c34;--wall:#0b141a;--line:rgba(233,237,239,.1);
 --ink:#e9edef;--ink2:#aebac1;--mute:#8696a0;--teal-ink:#00a884;--teal-soft:#103529;--out:#005c4b;--pos:#4ade80;--neg:#f87171;color-scheme:dark}
 .day span,.sys span{background:var(--raised);color:var(--mute)}.b{background:#202c33;color:var(--ink)}
 .b.first.in::before{background:radial-gradient(circle at 0 100%,transparent 8px,#202c33 8px)}
 .row.on{background:var(--raised)}.composer textarea{background:var(--raised);color:var(--ink)}
 .col i.q,.legend i.q{background:#3b4a54}.av{color:#111b21}.doc{background:rgba(255,255,255,.06)}
 .btn:hover{background:#00a884}.fs .bar i.neg{background:#f87171}}
.top{height:52px;gap:16px;padding:0 max(16px,env(safe-area-inset-left))}.nav{height:52px}
.wrap{padding:16px max(16px,env(safe-area-inset-right)) 40px max(16px,env(safe-area-inset-left))}
.ph h1{font-size:15px;font-weight:600}
.acq h2,.card h2,.acq>h2{font-size:15px;line-height:20px;font-weight:600;margin:0 0 6px}.acq h3{font-size:13px}
.card,.acq,.stat,.cta{padding:16px;border-radius:12px}.card h2{font-weight:600}
.blk,.mini{border-radius:10px;padding:10px 12px}.blk .v,.stat .v,.fs .v{font-size:22px;line-height:28px;font-weight:600;margin-top:2px}
.blk .k,.stat .k,.fs .k{font-size:12px}
.blocks{grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}.blk .v,.stat .v,.fs .v{font-size:clamp(17px,1.6vw,22px);overflow-wrap:anywhere}.blk.spend,.blk.acc{background:var(--teal-soft)}.blk.acc{border-color:var(--line)}
th{font-weight:500;font-size:12px}th,td{padding:8px 10px;white-space:nowrap}
.pbar{flex:none;display:flex;flex-wrap:wrap;gap:8px;align-items:center;max-width:1200px;width:100%;margin:0 auto;
 padding:16px max(16px,env(safe-area-inset-right)) 0 max(16px,env(safe-area-inset-left))}
.pbar .pc{border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:999px;padding:6px 12px;cursor:pointer;height:auto;font-size:14px}
.pbar .pc.on{background:var(--teal);color:#fff;border-color:var(--teal)}
.chip{border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:999px}
.chip.on{background:var(--teal);color:#fff;border-color:var(--teal)}
div.fresh{border-radius:14px;padding:14px 16px;margin:0 0 12px;background:linear-gradient(135deg,#062b23,#0b3d4a);color:#e9fff8;border:1px solid #00e6a8;box-shadow:0 0 0 1px rgba(0,230,168,.25),0 0 18px rgba(0,230,168,.35)}
div.fresh.ok{border-color:#53bdeb;box-shadow:0 0 0 1px rgba(83,189,235,.25),0 0 18px rgba(83,189,235,.35)}
.fresh h3{margin:0 0 10px;font-size:13px;font-weight:600;color:#7dffd6;letter-spacing:.02em}
.fg{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.fc{background:rgba(255,255,255,.06);border:1px solid rgba(125,255,214,.25);border-radius:10px;padding:9px 11px;min-width:0}
.fc .l{font-size:11px;color:#9fd9c8}.fc .v{font-size:20px;line-height:26px;font-weight:700;color:#fff;text-shadow:0 0 10px rgba(0,230,168,.55);overflow-wrap:anywhere}
.fc .s{font-size:11px;color:#b9e6da}.fresh .msg{margin-top:10px;font-size:13px;color:#dffcf3}.fresh .msg b{color:#7dffd6}
details.more{margin-top:12px}details.more>summary{cursor:pointer;color:var(--teal-ink);font-size:13px;font-weight:600;padding:8px 0;list-style:none}
details.more>summary::-webkit-details-marker{display:none}details.more>summary::before{content:"▸ ";}details.more[open]>summary::before{content:"▾ ";}
details.more.top{background:var(--panel);border-radius:12px;padding:4px 16px 12px;margin-bottom:12px}
h2.sec{font-size:17px!important;line-height:24px}
body.chatsp .pbar{display:none}
#days{display:none}
@media (max-width:960px){
 .g4{grid-template-columns:1fr 1fr}.g3,.g21,.g12{grid-template-columns:1fr}.funnel{grid-template-columns:1fr 1fr}.fs:nth-child(2n){border-right:0}.fs{border-bottom:1px solid var(--line)}
 .wrap{padding:16px}.cta{flex-direction:column;align-items:stretch}.btn{justify-content:center}
 .nav a span{display:none}.nav a{padding:0 10px}.brand b{display:none}
 .chats{grid-template-columns:1fr}.chats .main{display:none}.chats.open .side{display:none}.chats.open .main{display:flex}
 .back{display:grid}.b{max-width:85%}.chat{padding:12px 12px 24px}
}
</style></head>
<body>
<header class="top">
 <a class="brand" href="/admin"><span class="me">R</span><b>Riya admin</b></a>
 <nav class="nav">
  <a href="/admin" data-page="home"><svg class="i" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="M7 15l4-5 4 3 5-7"/></svg><span>Dashboard</span></a>
  <a href="#/chats" data-page="chats"><svg class="i" viewBox="0 0 24 24"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-5A8 8 0 1 1 21 12z"/></svg><span>Live chats</span></a>
  <a href="#/templates" data-page="templates"><svg class="i" viewBox="0 0 24 24"><path d="M22 2 11 13"/><path d="M22 2 15 22l-4-9-9-4z"/></svg><span>Templates</span></a>
  <a href="/admin/ads"><svg class="i" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="M7 14h3v4H7zM12 9h3v9h-3zM17 5h3v13h-3z"/></svg><span>WhatsApp ads</span></a>
  <a href="#/segments" data-page="segments"><svg class="i" viewBox="0 0 24 24"><path d="M12 2 2 7l10 5 10-5z"/><path d="M2 12l10 5 10-5"/><path d="M2 17l10 5 10-5"/></svg><span>Segments</span></a>
 </nav>
 <span class="sp"></span>
 <select id="days"><option value="1" selected>Today</option><option value="3">Last 3 days</option><option value="7">Last 7 days</option><option value="10">Last 10 days</option><option value="30">Last 30 days</option><option value="3650">All time</option></select>
 <a class="ib" href="/admin/logout" title="Log out"><svg class="i" viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="M16 17l5-5-5-5"/><path d="M21 12H9"/></svg></a>
</header>
<div class="pbar" id="pbar"><button class="pc on" data-d="1">Today</button><button class="pc" data-d="3">Last 3 days</button><button class="pc" data-d="7">Last 7 days</button><button class="pc" data-d="10">Last 10 days</button><button class="pc" data-d="30">Last 30 days</button><button class="pc" data-d="3650">All</button></div>
<div class="page" id="page"></div>

<script>
// the dashboard is the homepage now; this page only holds chats, templates and segments
if(!/^#\/(chats|templates|segments)/.test(location.hash))location.replace('/admin');
const $=s=>document.querySelector(s);
const n=v=>(v??0).toLocaleString('en-IN');
const pct=(a,b)=>b?Math.round(1000*a/b)/10+'%':'—';
const inr=v=>{v=v??0;const big=Math.abs(v)>=1000;return '₹'+(big?Math.round(v):Math.round(v*100)/100).toLocaleString('en-IN',{minimumFractionDigits:big?0:2,maximumFractionDigits:big?0:2})};
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const IST={timeZone:'Asia/Kolkata'};
const hm=s=>s?new Date(s).toLocaleTimeString('en-IN',{...IST,hour:'2-digit',minute:'2-digit'}):'';
const dmy=s=>s?new Date(s).toLocaleDateString('en-IN',{...IST,day:'numeric',month:'long',year:'numeric'}):'—';
const dm=s=>s?new Date(s).toLocaleDateString('en-IN',{...IST,day:'numeric',month:'short'}):'—';
function when(s){if(!s)return'';const d=new Date(s),t=new Date();const ds=d.toLocaleDateString('en-IN',IST);if(ds===t.toLocaleDateString('en-IN',IST))return hm(s);if(ds===new Date(t-864e5).toLocaleDateString('en-IN',IST))return'Yesterday';return d.toLocaleDateString('en-IN',{...IST,day:'2-digit',month:'2-digit',year:'2-digit'})}
function dayLabel(s){const d=new Date(s),t=new Date();const ds=d.toLocaleDateString('en-IN',IST);if(ds===t.toLocaleDateString('en-IN',IST))return'Today';if(ds===new Date(t-864e5).toLocaleDateString('en-IN',IST))return'Yesterday';return dmy(s)}
const SEGL={login_no_trial:'No trial yet',trial_active:'On trial',subscribed:'Subscribed',trial_cancelled:'Trial cancelled',trial_expired:'Trial expired',sub_cancelled:'Cancelled',not_in_app:'Not in app'};
const LANG={hi:'Hindi',ta:'Tamil',te:'Telugu',kn:'Kannada',en:'English'};
const segl=s=>SEGL[s]||s||'';
const AVC=['#d9fdd3','#fde8d9','#dceaf7','#f3e0f7','#fbf0c9','#dff5f2'];
function avatar(name,phone){const t=(name||'').trim();const ini=t?t.split(/\s+/).slice(0,2).map(w=>w[0]).join('').toUpperCase():(phone||'').slice(-2);const c=AVC[parseInt((phone||'0').slice(-1))%AVC.length]||AVC[0];return `<div class="av" style="background:${c}">${esc(ini)}</div>`}
const TICK1='<svg viewBox="0 0 16 11" width="16" height="11"><path d="M1.5 6 5 9.5 11.5 1.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const TICK2='<svg viewBox="0 0 20 11" width="20" height="11"><path d="M1.5 6 5 9.5 11.5 1.5M7.5 6.5l3 3L17 1.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const CLOCK='<svg viewBox="0 0 24 24" width="12" height="12"><circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/><path d="M12 7v5l3 2" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>';
function tick(st){if(st==='read')return `<span class="tick read" style="color:var(--tick-read)">${TICK2}</span>`;if(st==='delivered')return `<span class="tick" style="color:var(--tick)">${TICK2}</span>`;if(st==='sent')return `<span class="tick" style="color:var(--tick)">${TICK1}</span>`;if(st==='failed')return '<span class="fail" title="failed">!</span>';return ''}
async function api(p){const r=await fetch(p,{credentials:'same-origin'});if(r.status===401){location.href='/admin';return null}return r.json()}
function ago(s){const m=Math.max(1,Math.round((Date.now()-new Date(s))/60000));if(m<60)return m+' min ago';const h=Math.round(m/60);if(h<48)return h+' h ago';return Math.round(h/24)+' days ago'}
const TL={audio:'Voice note',image:'Photo',sticker:'Sticker',video:'Video',document:'Document',location:'Location',contacts:'Contact'};
const MEDIA=id=>'/admin/api/media/'+id;
const SEND_ICON='<svg viewBox="0 0 24 24" width="20" height="20"><path d="M3 20.5 22 12 3 3.5v6.5l12 2-12 2z" fill="currentColor"/></svg>';
const DOC_ICON='<svg class="i" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/></svg>';
const IMG_ICON='<svg class="i" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/></svg>';
const MIC_ICON='<svg class="i" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><path d="M12 19v3"/></svg>';
function gone(img,label){const t=document.createElement('span');t.className='tag';t.textContent=label+' (no longer available from WhatsApp)';const a=img.closest('a');(a||img).replaceWith(t)}
let player=null,playerBtn=null;
const PLAY_SVG='<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>',PAUSE_SVG='<svg viewBox="0 0 24 24"><path d="M7 5h4v14H7zM13 5h4v14h-4z"/></svg>';
const mmss=t=>isFinite(t)?Math.floor(t/60)+':'+String(Math.floor(t%60)).padStart(2,'0'):'0:00';
function vnReset(btn){if(!btn)return;btn.classList.remove('on');btn.innerHTML=PLAY_SVG;const vn=btn.closest('.vn');if(!vn)return;vn.querySelectorAll('.wave i').forEach(b=>b.classList.remove('done'));const t=vn.querySelector('.vt');if(t)t.textContent=t.dataset.dur||''}
function playVN(btn,id){if(player&&playerBtn===btn){if(player.paused){player.play();btn.innerHTML=PAUSE_SVG}else{player.pause();btn.innerHTML=PLAY_SVG}return}
 if(player){player.pause();vnReset(playerBtn)}
 player=new Audio(MEDIA(id));playerBtn=btn;btn.classList.add('on');btn.innerHTML=PAUSE_SVG;const vn=btn.closest('.vn');const bars=vn?[...vn.querySelectorAll('.wave i')]:[];const vt=vn?vn.querySelector('.vt'):null;
 player.onloadedmetadata=()=>{if(vt){vt.dataset.dur=mmss(player.duration);vt.textContent='0:00 / '+mmss(player.duration)}};
 player.ontimeupdate=()=>{const f=player.duration?player.currentTime/player.duration:0;bars.forEach((b,k)=>b.classList.toggle('done',k/bars.length<f));if(vt)vt.textContent=mmss(player.currentTime)+' / '+mmss(player.duration)};
 player.onended=()=>{vnReset(btn);player=null;playerBtn=null};player.onerror=()=>{vnReset(btn);if(vt)vt.textContent='could not load';player=null;playerBtn=null};
 player.play().catch(()=>vnReset(btn))}
function bubble(m){const ct=m.content_type;const cap=m.text_content?`<span class="cap">${esc(m.text_content)}</span>`:'';
 if(ct==='audio')return `<div class="vn"><span class="play ${m.has_media?'can':''}" ${m.has_media?`onclick="playVN(this,${m.id})" title="Play"`:''}><svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg></span><span class="wave">${wave(m.id)}</span><span class="avm">${MIC_ICON}</span></div>${m.has_media?'<span class="vt"></span>':''}${m.transcript?`<span class="vn tx">${esc(m.transcript)}</span>`:''}`;
 if(ct==='image')return (m.has_media?`<a href="${MEDIA(m.id)}" target="_blank" rel="noopener"><img class="pic" src="${MEDIA(m.id)}" loading="lazy" alt="Photo" onerror="gone(this,'Photo')"></a>`:`<span class="tag">${IMG_ICON}Photo</span>`)+cap+(m.transcript&&m.transcript!==m.text_content?`<span class="rd">${esc(m.transcript)}</span>`:'');
 if(ct==='sticker')return m.has_media?`<img class="stk" src="${MEDIA(m.id)}" loading="lazy" alt="Sticker" onerror="gone(this,'Sticker')">`:'<span class="tag">Sticker</span>';
 if(ct==='video')return (m.has_media?`<video class="vid" controls preload="metadata" src="${MEDIA(m.id)}"></video>`:'<span class="tag">Video</span>')+cap;
 if(ct==='document')return m.has_media?`<a class="doc" href="${MEDIA(m.id)}" target="_blank" rel="noopener">${DOC_ICON}${esc(m.text_content||'Document')}</a>`:`<span class="tag">${DOC_ICON}${esc(m.text_content||'Document')}</span>`;
 if(TL[ct])return `<span class="tag">${TL[ct]}</span>`+cap;
 return esc(m.transcript||m.text_content||'')}
const days=()=>$('#days').value;const periodLabel=()=>({'1':'Today','3':'Last 3 days','7':'Last 7 days','10':'Last 10 days','30':'Last 30 days','3650':'All time'})[days()]||('Last '+days()+' days');
let acqLang='';const LANGN={'':'All languages',hi:'Hindi',ta:'Tamil',te:'Telugu',kn:'Kannada'};
function setAcqLang(l){acqLang=l;route()}
function bars(rows,key,fmt,title){if(!rows.length)return '';const mx=Math.max(1,...rows.map(r=>r[key]||0));const W=Math.max(rows.length*28,120),H=96;
 return `<div class="mini"><div class="mk">${title}</div><div style="overflow-x:auto"><svg width="${W}" height="${H+18}" role="img" aria-label="${title} by day">${rows.map((r,i)=>{const h=Math.round((r[key]||0)/mx*H);return `<g><title>${r.day}: ${fmt(r[key]||0)}</title><rect x="${i*28+4}" y="${H-h}" width="20" height="${Math.max(h,1)}" rx="3" class="mb"></rect>${rows.length<=14?`<text x="${i*28+14}" y="${H+13}" text-anchor="middle" class="mt">${r.day.split(' ')[0]}</text>`:''}</g>`}).join('')}</svg></div><div class="ms">Total ${fmt(rows.reduce((s,r)=>s+(r[key]||0),0))}</div></div>`}
const CHAT_ICON='<svg class="i" viewBox="0 0 24 24"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-5A8 8 0 1 1 21 12z"/></svg>';

/* ============ dashboard (home) ============ */
async function pageHome(){const d=await api('/admin/api/overview?days='+days()+'&lang='+acqLang);if(!d)return;const t=d.tiles,c=d.cost,k=d.campaign||{};
 const st=(k,v,s,acc)=>`<div class="stat"><div class="k">${k}</div><div class="v ${acc?'acc':''}">${v}</div>${s?`<div class="s">${s}</div>`:''}</div>`;
 const fs=(k,v,base,sub,cls)=>`<div class="fs"><div class="k">${k}</div><div class="v ${cls||''}">${n(v)}</div><div class="r">${sub}</div><div class="bar"><i class="${cls==='neg'?'neg':''}" style="width:${base?Math.min(100,100*v/base):0}%"></i></div></div>`;
 const mx=Math.max(1,...d.daily.map(x=>Math.max(x.active_users,x.outbound)));
 const intents=[['Want to talk on a call',t.i_call],['Ask about trial, price or the app',t.i_trial],['Friendship or romance',t.i_friend],['Job, exam or office English',t.i_goal],['Sent a voice note',t.inbound_voice]];
 const imx=Math.max(1,...intents.map(x=>x[1]));
 $('#page').innerHTML=`<div class="wrap">
  <div class="ph"><h1>Dashboard</h1><div class="sub">${periodLabel()} · ${n(t.users_total)} learners have ever written to Riya${d.segment_sync?' · app sheet synced '+when(d.segment_sync.finished_at):''}</div></div>

  ${(()=>{const a=d.ctwa;if(!a||(!a.leads&&!a.lang&&!(a.by_lang||[]).length))return '';const F=a.fresh||{};const cut=!!F.cutting;
   const sp=F.matched_spend!=null?F.matched_spend:(a.ads?a.ads.spend_inr:0);
   const per=(x)=>x&&sp?inr(sp/x):'—';const LD=cut?F.matched_leads:a.leads;
   const clk=F.matched_clicks!=null?F.matched_clicks:(a.ads?(a.ads.link_clicks||0):0);
   const tmF=s=>s?new Date(s).toLocaleTimeString('en-IN',{...IST,hour:'numeric',minute:'2-digit'}):'—';const lag=m=>m==null?'':m<60?m+' min':Math.floor(m/60)+' h '+(m%60)+' min';const base=Math.max(clk,a.leads);
   const steps=[...(clk?[['Tapped the WhatsApp button',clk,null]]:[]),['Came on WhatsApp',a.leads,clk||null],['Talked to Riya',a.talked,a.leads],['Got the app / trial pitch',a.pitched,a.talked],['Installed & logged in',a.installed,a.pitched],['Took the trial',a.trials,a.installed],['Subscribed',a.subs,a.trials]];
   return `<div class="acq">
    <div class="acq-h"><div><h2 class="sec">Acquisition · WhatsApp ads</h2><div class="h2s">Click-to-WhatsApp ad · ${periodLabel().toLowerCase()} · ${LANGN[acqLang]} · spend from Ads Manager, everything else from Riya's own records</div></div></div>
    <div class="chips" style="border:0;padding:0 0 12px">${['','hi','ta','te','kn'].map(l=>`<button class="chip ${acqLang===l?'on':''}" onclick="setAcqLang('${l}')">${LANGN[l]}</button>`).join('')}</div>
    <div class="fresh${cut?'':' ok'}"><h3>DATA FRESHNESS</h3><div class="fg">
     <div class="fc"><div class="l">Spend counted up to</div><div class="v">${tmF(F.spend_upto)}</div><div class="s">Meta Ads, without GST</div></div>
     <div class="fc"><div class="l">Trials counted up to</div><div class="v">${tmF(F.trial_upto)}</div><div class="s">${F.lag_min!=null?'App sheet is '+lag(F.lag_min)+' behind':''}</div></div>
     <div class="fc"><div class="l">Spend up to the last trial</div><div class="v">${inr(F.matched_spend)}</div><div class="s">${n(F.matched_leads)} leads up to ${tmF(F.trial_upto)}</div></div>
     <div class="fc"><div class="l">Live spend right now</div><div class="v">${inr(F.live_spend)}</div><div class="s">${n(F.live_leads)} leads · trials for the rest come with the next syncs</div></div></div>
     <div class="msg">${cut?`<b>${n(a.trials)} trials</b> up to <b>${tmF(F.trial_upto)}</b>, but spend runs to <b>${tmF(F.spend_upto)}</b>. So every cost below stops at ${tmF(F.trial_upto)} too: spend <b>${inr(F.matched_spend)}</b>, <b>${a.trials?inr(F.matched_spend/a.trials):'—'} per trial</b>.`:'Spend and trials cover the same time. Costs below are like-for-like.'}</div></div>
    <div class="blocks">
     <div class="blk spend"><div class="k">Meta ad spend${cut?' (up to '+tmF(F.trial_upto)+')':''}</div><div class="v">${inr(sp)}</div><div class="s">${cut?'live '+inr(F.live_spend)+' · ':''}today ${a.ads?inr(a.ads.today_spend_inr):'—'}</div></div>
     <div class="blk"><div class="k">Came on WhatsApp</div><div class="v">${n(a.leads)}</div><div class="s">${per(LD)} per lead · ${clk?pct(a.leads,clk)+' of clicks':''}</div></div>
     <div class="blk acc"><div class="k">Took the trial</div><div class="v">${n(a.trials)}</div><div class="s">${per(a.trials)} per trial · ${pct(a.trials,a.installed)} of logins</div></div>
     <div class="blk"><div class="k">Subscribed</div><div class="v">${n(a.subs)}</div><div class="s">${per(a.subs)} per subscriber</div></div>
     <div class="blk acc"><div class="k">Trial → subscription</div><div class="v">${a.all_t2s_pct==null?'—':a.all_t2s_pct+'%'}</div><div class="s">all ad trials that have ended: ${n(a.all_subs_done)} of ${n(a.all_trials_done)} paid</div><div class="s">${periodLabel()}: ${a.t2s_pct==null?'no trial has ended yet':a.t2s_pct+'% ('+n(a.subs_done)+' of '+n(a.trials_done)+')'}</div></div>
    </div>
    <details class="more"><summary>More acquisition details: clicks, funnel, languages, 6-hour slots</summary>
    <div class="blocks">
     <div class="blk"><div class="k">Ad views</div><div class="v">${n(a.ads?a.ads.impressions:0)}</div><div class="s">${a.ads&&a.ads.impressions?inr(1000*sp/a.ads.impressions):'—'} per 1,000 views</div></div>
     <div class="blk"><div class="k">Tapped WhatsApp button</div><div class="v">${n(clk)}</div><div class="s">${per(clk)} per click · ${a.ads?pct(clk,a.ads.impressions):'—'} of views</div></div>
     <div class="blk"><div class="k">Talked to Riya</div><div class="v">${n(a.talked)}</div><div class="s">${pct(a.talked,a.leads)} of leads</div></div>
     <div class="blk"><div class="k">Got the pitch</div><div class="v">${n(a.pitched)}</div><div class="s">${pct(a.pitched,a.leads)} of leads</div></div>
     <div class="blk"><div class="k">Installed & logged in</div><div class="v">${n(a.installed)}</div><div class="s">${per(a.installed)} per login · ${pct(a.installed,a.leads)} of leads</div></div>
     <div class="blk"><div class="k">Trial still on</div><div class="v">${n(a.trial_active)}</div><div class="s">${pct(a.trial_active,a.trials)} of trials</div></div>
     <div class="blk"><div class="k">Cancelled the trial</div><div class="v neg">${n(a.trial_cancelled)}</div><div class="s">${pct(a.trial_cancelled,a.trials)} of trials${a.trial_expired?' · '+n(a.trial_expired)+' ended without paying':''}</div></div>
    </div>
    <div class="acq-funnel">${steps.map(([k,v,prev])=>`<div class="af"><span class="afk">${k}</span><span class="aft"><i style="width:${base?Math.max(0.5,100*v/base):0}%"></i></span><span class="afn">${n(v)}</span><span class="afp">${prev==null?'':pct(v,prev)+' of previous'}</span></div>`).join('')}</div>
    ${(a.by_lang&&a.by_lang.length)?`<h3>By ad language</h3><div style="overflow-x:auto"><table class="slots"><thead><tr><th>Language</th><th class="r">Spend</th><th class="r">Clicks</th><th class="r">Came</th><th class="r">Logged in</th><th class="r">Trials</th><th class="r">Login → trial</th><th class="r">Cancelled</th><th class="r">Subs</th><th class="r">Trial → sub</th><th class="r">₹ / lead</th><th class="r">₹ / login</th><th class="r">₹ / trial</th><th class="r">Already in app</th><th class="r">Old → trial</th></tr></thead><tbody>${a.by_lang.map(r=>`<tr${acqLang===r.lang?' class="sel"':''}><td><a href="javascript:setAcqLang('${r.lang}')">${LANGN[r.lang]||r.lang}</a></td><td class="r">${inr(r.spend_inr)}</td><td class="r">${n(r.link_clicks)}</td><td class="r">${n(r.leads)}</td><td class="r">${n(r.installed)}</td><td class="r">${n(r.trials)}</td><td class="r">${r.login_to_trial_pct==null?'—':r.login_to_trial_pct+'%'}</td><td class="r">${n(r.trial_cancelled)}</td><td class="r">${n(r.subs)}</td><td class="r">${r.t2s_pct==null?'—':r.t2s_pct+'% <span class="mute">('+n(r.subs_done)+'/'+n(r.trials_done)+')</span>'}</td><td class="r">${r.cost_per_lead_inr==null?'—':inr(r.cost_per_lead_inr)}</td><td class="r">${r.cost_per_login_inr==null?'—':inr(r.cost_per_login_inr)}</td><td class="r">${r.cost_per_trial_inr==null?'—':inr(r.cost_per_trial_inr)}</td><td class="r">${n(r.existing)}</td><td class="r">${n(r.existing_trials)}${r.existing_subs?' <span class="mute">· '+n(r.existing_subs)+' sub</span>':''}</td></tr>`).join('')}</tbody></table></div><div class="note">Language = the ad that brought them (HI_004, TA_004, TE_004, KA_004 …). Trial → sub counts only trials started 4+ days ago, so the 3-day trial has ended.</div>`:''}
    ${(a.daily&&a.daily.length)?`<h3>Day by day · ${LANGN[acqLang]}</h3><div class="minis">${bars(a.daily,'spend_inr',inr,'Ad spend')}${bars(a.daily,'leads',n,'Came on WhatsApp')}${bars(a.daily,'logins',n,'Logged in')}${bars(a.daily,'trials',n,'Trials')}${bars(a.daily,'subs',n,'Subscriptions')}</div>`:''}
    ${a.existing?`<h3>Already had the app before the ad</h3>
    <div class="blocks">
     <div class="blk"><div class="k">Leads already in the app</div><div class="v">${n(a.existing)}</div><div class="s">${pct(a.existing,a.leads)} of leads · signed up before their ad click</div></div>
     <div class="blk"><div class="k">Never took a trial</div><div class="v">${n(a.existing_no_trial)}</div><div class="s">logged in earlier, no trial</div></div>
     <div class="blk"><div class="k">Had a trial / sub earlier</div><div class="v">${n(a.existing_had_trial)}</div><div class="s">before the ad click</div></div>
     <div class="blk acc"><div class="k">Took the trial after the ad</div><div class="v">${n(a.existing_trials)}</div><div class="s">${pct(a.existing_trials,a.existing)} of old users · counted in “Took the trial” above</div></div>
     <div class="blk"><div class="k">Subscribed after the ad</div><div class="v">${n(a.existing_subs)}</div><div class="s">old users</div></div>
    </div>
    <div class="note">The app sheet keeps only the first signup date, so someone who uninstalled and reinstalled from the ad shows up here, not under new logins.</div>`:''}
    ${(a.slots&&a.slots.length)?`<h3>By 6-hour slot</h3><div style="overflow-x:auto"><table class="slots"><thead><tr><th>Day</th><th>Slot (IST)</th><th class="r">Spend</th><th class="r">Clicks</th><th class="r">Came</th><th class="r">Talked</th><th class="r">Pitch</th><th class="r">Logged in</th><th class="r">Trials</th><th class="r">₹ / click</th><th class="r">₹ / lead</th><th class="r">₹ / trial</th></tr></thead><tbody>${a.slots.map(r=>`<tr><td>${esc(r.day)}</td><td>${esc(r.slot)}</td><td class="r">${r.spend_inr?inr(r.spend_inr):'—'}</td><td class="r">${n(r.clicks)}</td><td class="r">${n(r.came)}</td><td class="r">${n(r.talked)}</td><td class="r">${n(r.pitched)}</td><td class="r">${n(r.installed)}</td><td class="r">${n(r.trials)}</td><td class="r">${r.clicks&&r.spend_inr?inr(r.spend_inr/r.clicks):'—'}</td><td class="r">${r.came&&r.spend_inr?inr(r.spend_inr/r.came):'—'}</td><td class="r">${r.trials&&r.spend_inr?inr(r.spend_inr/r.trials):'—'}</td></tr>`).join('')}</tbody></table></div>`:''}
    <div class="note">Trials count each lead once, only when the trial started after they first chatted with Riya from the ad. ${n(a.existing)} leads already had the app before the ad (see below). Meta charges nothing for Riya's messages in the 72 hours after an ad click. Spend syncs hourly.</div>
    </details>
   </div>`})()}

  <div class="acq"><h2 class="sec">Retargeting · app users (templates, then Riya)</h2>
   <div class="h2s">Learners who did not come from a WhatsApp ad · ${periodLabel().toLowerCase()} · trials and subscriptions after their first chat with Riya</div>
   <div class="blocks">
    <div class="blk spend"><div class="k">Templates sent</div><div class="v">${n(t.templates_sent)}</div><div class="s">${n(t.templates_replied)} replied · ${pct(t.templates_replied,t.templates_delivered)} of delivered</div></div>
    <div class="blk"><div class="k">Took the trial</div><div class="v">${n(t.r_trials)}</div><div class="s">${k.cost_per_trial_inr==null?'':inr(k.cost_per_trial_inr)+' per trial (templates + chat)'}</div></div>
    <div class="blk"><div class="k">Subscribed</div><div class="v">${n(t.r_subs)}</div><div class="s">${k.cost_per_sub_inr==null?'':inr(k.cost_per_sub_inr)+' per subscriber'}</div></div>
    <div class="blk acc"><div class="k">Trial → subscription</div><div class="v">${pct(t.r_all_subs_done,t.r_all_trials_done)}</div><div class="s">all retargeting trials that have ended: ${n(t.r_all_subs_done)} of ${n(t.r_all_trials_done)} paid${t.r_first_trial?' · since '+dm(t.r_first_trial):''}</div><div class="s">${periodLabel()}: ${t.r_trials_done?pct(t.r_subs_done,t.r_trials_done)+' ('+n(t.r_subs_done)+' of '+n(t.r_trials_done)+', trials '+dm(t.period_from)+' – '+dm(t.done_before)+')':'no trial has ended yet'}</div></div>
   </div>
   <div class="note">T2S counts only trials that started 4+ days ago, so the 3-day trial is over. Ad leads are in Acquisition above, not here.</div>
   <details class="more"><summary>More retargeting details: template cost, Meta bill, segments</summary>
  <div class="grid g3 blocks3">
    <div class="card" style="margin-bottom:12px"><h2>Cost per trial</h2><div class="h2s">Templates sent ${periodLabel().toLowerCase()}, and what the app sheet shows after them</div>
     <div class="kv"><span class="m">Templates sent</span><span>${n(k.sends)} to ${n(k.reached)} learners</span><span class="m">Replied</span><span>${n(k.replied)} · ${pct(k.replied,k.reached)}</span><span class="m">Trials within ${k.attrib_trial_days} days</span><span>${n(k.trials)} · ${pct(k.trials,k.reached)}</span><span class="m">Subscriptions within ${k.attrib_sub_days} days</span><span>${n(k.subs)} · ${pct(k.subs,k.trials)} of trials</span><span class="m">Spend (templates + chat)</span><span>${inr(k.spend_inr)}</span><span class="tot">Cost per trial</span><span class="tot">${k.cost_per_trial_inr==null?'–':inr(k.cost_per_trial_inr)}</span><span class="tot">Cost per subscription</span><span class="tot">${k.cost_per_sub_inr==null?'–':inr(k.cost_per_sub_inr)}</span><span class="m">Revenue (first month) · ROAS</span><span>${inr(k.revenue_inr)} · ${k.roas==null?'–':k.roas+'x'}</span></div>
     <div class="note">Templates at ₹0.86 (marketing) or ₹0.115 (utility) + GST; chat at the service rate. A trial counts if the sheet shows it after the learner's first template and within ${k.attrib_trial_days} days of the last one.</div></div>
    ${(()=>{const ms=d.meta_spend;if(!ms)return `<div class="card" style="margin-bottom:12px"><h2>Cost</h2><div class="h2s">Estimate for ${periodLabel().toLowerCase()} (Meta bill unavailable)</div>
     <div class="kv"><span class="m">Meta, Riya messages</span><span>${inr(c.meta_service_period_inr)}</span><span class="m">Gemini replies</span><span>${inr(c.gemini_est_inr)}</span><span class="m">Voice notes</span><span>${inr(c.tts_est_inr)}</span><span class="tot">Total</span><span class="tot">${inr(c.meta_service_period_inr+c.gemini_est_inr+c.tts_est_inr)}</span></div></div>`;
     const g=ms.categories||{},s=g.service||{volume:0,cost_gst_inr:0},u=g.utility||{volume:0,cost_gst_inr:0},m=g.marketing||{volume:0,cost_gst_inr:0};
     return `<div class="card" style="margin-bottom:12px"><h2>Meta bill</h2><div class="h2s">What Meta is charging for ${periodLabel().toLowerCase()}, from its pricing data · GST included</div>
     <div class="kv"><span class="m">Riya's replies (service)</span><span>${n(s.volume)} msgs · ${inr(s.cost_gst_inr)}</span><span class="m">Templates (utility)</span><span>${n(u.volume)} · ${inr(u.cost_gst_inr)}</span>${m.volume?`<span class="m">Templates (marketing)</span><span>${n(m.volume)} · ${inr(m.cost_gst_inr)}</span>`:''}<span class="m">Today so far</span><span>${n(ms.today_volume)} msgs · ${inr(ms.today_gst_inr)}</span><span class="tot">Total</span><span class="tot">${inr(ms.total_gst_inr)}</span><span class="m">Gemini + voice (our side, est.)</span><span>${inr(c.gemini_est_inr+c.tts_est_inr)}</span></div>
     <div class="note">Every message Meta delivers is billed: templates and Riya's own replies alike (text and voice note count separately), after 1,000 free service messages a month. Fetched ${when(ms.fetched_at)}.</div></div>`})()}
    <div class="card"><h2>Who Riya talks to</h2><div class="h2s">By app segment and language, all time</div>
     <table><thead><tr><th>Segment</th><th>Language</th><th class="r">Learners</th></tr></thead><tbody>${d.by_segment.slice(0,8).map(r=>`<tr><td><span class="seg ${esc(r.segment)}">${segl(r.segment)}</span></td><td>${LANG[r.lang]||esc(r.lang)}</td><td class="r">${n(r.users)}</td></tr>`).join('')}</tbody></table></div>
  </div>
   </details>
  </div>

  <details class="more top"><summary>More: languages, overall funnel, activity, messages</summary>
  ${(()=>{const L=(d.by_lang||[]).filter(r=>r.talked>=20);if(!L.length)return '';
   const rate=r=>r.talked?r.trials/r.talked:0;const best=Math.max(...L.map(rate));
   const cpt=L.filter(r=>r.cost_per_trial_inr).map(r=>r.cost_per_trial_inr);const cheapest=cpt.length?Math.min(...cpt):null;
   return `<div class="acq"><h2>By language</h2><div class="h2s">Learners who talked to Riya ${periodLabel().toLowerCase()}, and the trials and subscriptions after their first chat · cost = Meta messages (₹0.136 each, ad chats free for 72 h) + WhatsApp ad spend by share of ad leads</div>
    <div class="blocks">${L.map(r=>`<div class="blk ${rate(r)===best?'acc':''}"><div class="k">${LANG[r.lang]||esc(r.lang)}</div><div class="v">${pct(r.trials,r.talked)}</div><div class="s">talk → trial · ${n(r.trials)} of ${n(r.talked)}</div><div class="s">${r.cost_per_trial_inr!=null?inr(r.cost_per_trial_inr)+' per trial':'no trials yet'}</div></div>`).join('')}</div>
    <div style="overflow-x:auto"><table class="slots"><thead><tr><th>Language</th><th class="r">Talked</th><th class="r">Trials</th><th class="r">Talk → trial</th><th class="r">Subscribed</th><th class="r">Trial → sub</th><th class="r">Cost</th><th class="r">₹ / trial</th><th class="r">₹ / subscriber</th></tr></thead>
    <tbody>${L.map(r=>`<tr><td><b>${LANG[r.lang]||esc(r.lang)}</b></td><td class="r">${n(r.talked)}</td><td class="r">${n(r.trials)}</td><td class="r">${pct(r.trials,r.talked)}</td><td class="r">${n(r.subs)}</td><td class="r">${pct(r.subs,r.trials)}</td><td class="r" title="messages ${inr(r.msg_cost_inr)} · ad ${inr(r.ad_cost_inr)}">${inr(r.cost_inr)}</td><td class="r" style="${r.cost_per_trial_inr===cheapest?'color:var(--teal-ink);font-weight:600':''}">${r.cost_per_trial_inr!=null?inr(r.cost_per_trial_inr):'—'}</td><td class="r">${r.cost_per_sub_inr!=null?inr(r.cost_per_sub_inr):'—'}</td></tr>`).join('')}</tbody></table></div>
    <div class="note">Highlighted block: best talk → trial rate. Green ₹/trial: cheapest language. Languages with fewer than 20 learners are hidden. Language is the app language from the sheet, else the language Riya talks in.</div></div>`})()}

  <div class="funnel">
   ${fs('Talked to Riya',t.f_talked,t.f_talked,'first message in this period','acc')}
   ${fs('Took the trial',t.f_trial,t.f_talked,pct(t.f_trial,t.f_talked)+' of those who talked')}
   ${fs('Subscribed',t.f_sub,t.f_talked,pct(t.f_sub,t.f_trial)+' of trials')}
   ${fs('Cancelled the plan',t.f_sub_cancelled,t.f_sub,pct(t.f_sub_cancelled,t.f_sub)+' of subscribers','neg')}
   ${fs('Dropped the trial',t.f_trial_dropped,t.f_trial,pct(t.f_trial_dropped,t.f_trial)+' of trials · '+n(t.f_trial_active)+' still on trial','neg')}
  </div>

  <div class="cta"><div class="t"><b>Live WhatsApp chats</b><span>${n(t.active_users)} learners wrote in this period · ${n(t.inbound)} messages in · open any chat as it looks on WhatsApp</span></div><a class="btn" href="#/chats">${CHAT_ICON}View live WhatsApp chats</a></div>

  <div class="grid g4">
   ${st('Messages in',n(t.inbound),n(t.inbound_voice)+' voice notes from learners')}
   ${st('Riya replies sent',n(t.riya_text),n(t.riya_voice)+' voice notes · '+n(t.failed)+' failed')}
   ${st('Chats started',n(t.chats_started),n(t.chats_completed)+' reached the 10-message end')}
   ${st('Templates sent',n(t.templates_sent),n(t.templates_delivered)+' delivered · '+n(t.templates_replied)+' replied')}
  </div>

  <div class="grid g21">
   <div class="card"><h2>Daily activity</h2><div class="h2s">Learners who wrote, and messages Riya sent</div>
    <div class="chart" style="--n:${d.daily.length}">${d.daily.map(x=>`<div class="col" title="${x.day}: ${x.active_users} learners, ${x.outbound} messages"><i style="height:${Math.max(1,100*x.active_users/mx)}%"></i><i class="q" style="height:${Math.max(1,100*x.outbound/mx)}%"></i></div>`).join('')}</div>
    <div class="xl" style="--n:${d.daily.length}">${d.daily.map((x,i)=>`<span>${d.daily.length>14&&i%Math.ceil(d.daily.length/14)?'':dm(x.day)}</span>`).join('')}</div>
    <div class="legend"><span><i></i>Learners</span><span><i class="q"></i>Riya messages</span></div></div>
   <div class="card"><h2>What learners bring up</h2><div class="h2s">Messages in this period that mention it</div>
    ${intents.map(([k,v])=>`<div class="hbar"><span>${k}</span><span class="t"><i style="width:${100*v/imx}%"></i></span><span class="n">${n(v)}</span></div>`).join('')}
    <div class="note">Counted from learner text and voice-note transcripts. One message can count in more than one row.</div></div>
  </div>

  </details>
 </div>`;
 document.querySelectorAll('.fi').forEach(e=>e.onclick=()=>location.hash='#/chats/'+e.dataset.phone)}

/* ============ live chats ============ */
const cs={seg:'',q:'',phone:null};
function pageChats(phone){cs.phone=phone||null;
 $('#page').innerHTML=`<div class="chats ${phone?'open':''}" id="chats">
  <aside class="side">
   <div class="side-head"><a class="ib" href="#/" title="Back to dashboard"><svg class="i" viewBox="0 0 24 24"><path d="m15 18-6-6 6-6"/></svg></a><b>Live WhatsApp chats</b><span id="count"></span></div>
   <div class="search"><div><svg class="i" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg><input id="q" placeholder="Search" autocomplete="off" value="${esc(cs.q)}"></div></div>
   <div class="chips" id="chips">${[['','All'],['login_no_trial','No trial yet'],['trial_active','On trial'],['subscribed','Subscribed'],['trial_cancelled','Trial cancelled'],['trial_expired','Trial expired'],['sub_cancelled','Cancelled'],['not_in_app','Not in app']].map(([k,l])=>`<button class="chip ${cs.seg===k?'on':''}" data-seg="${k}">${l}</button>`).join('')}</div>
   <div class="list" id="list"></div>
  </aside>
  <section class="main" id="main">
   <div class="main-head"><a class="ib back" href="#/chats" title="Back to list"><svg class="i" viewBox="0 0 24 24"><path d="m15 18-6-6 6-6"/></svg></a><span id="hav"></span><div class="sp"><h1 id="title">Pick a learner</h1><div class="sub" id="subtitle">Chats appear here as they look on WhatsApp</div></div></div>
   <div class="body" id="body" style="flex:1;min-height:0;display:flex;flex-direction:column"><div class="welcome"><div><div class="big">${CHAT_ICON}</div><h2>Live WhatsApp chats</h2>Pick a learner on the left to read the conversation</div></div></div>
  </section></div>`;
 document.querySelectorAll('#chips .chip').forEach(c=>c.onclick=()=>{cs.seg=c.dataset.seg;document.querySelectorAll('#chips .chip').forEach(x=>x.classList.toggle('on',x===c));loadList()});
 let qt;$('#q').oninput=()=>{clearTimeout(qt);qt=setTimeout(()=>{cs.q=$('#q').value.trim();loadList()},250)};
 loadList();if(phone)openChat(phone);if(!cs.timer)cs.timer=setInterval(()=>{if(cs.phone&&$('#chat'))openChat(cs.phone,true)},15000)}
async function loadList(){const p=new URLSearchParams({q:cs.q,segment:cs.seg,limit:'150'});const d=await api('/admin/api/conversations?'+p);if(!d||!$('#list'))return;
 $('#count').textContent=d.items.length+(d.items.length===150?'+':'');
 $('#list').innerHTML=d.items.map(c=>{const mine=c.last_dir==='outbound';const t=TL[c.last_type]||(c.last_text||'');const fresh=c.unread>0;
  return `<a class="row ${c.phone===cs.phone?'on':''}" href="#/chats/${c.phone}">${avatar(c.name,c.phone)}<div class="rb"><div class="l1"><b>${esc(c.name||'+'+c.phone)}</b><time class="${fresh?'fresh':''}">${when(c.last_at)}</time></div><div class="l2"><span class="p">${mine?tick(c.last_status):''}<span>${esc(t)}</span></span>${fresh?`<span class="badge">${c.unread}</span>`:`<span class="seg ${esc(c.segment)}">${segl(c.segment)}</span>`}</div></div></a>`}).join('')||'<div class="empty">No learners match</div>'}
function wave(seed){let x=seed||7;const bars=[];for(let i=0;i<30;i++){x=(x*9301+49297)%233280;bars.push(6+Math.round(x/233280*16))}return bars.map(h=>`<i style="height:${h}px"></i>`).join('')}
async function openChat(phone,quiet){
 if(!quiet){cs.phone=phone;cs.sig='';document.querySelectorAll('#list .row').forEach(r=>r.classList.toggle('on',r.getAttribute('href')==='#/chats/'+phone));if($('#body'))$('#body').innerHTML=`<div class="welcome"><div><div class="big">${CHAT_ICON}</div>Opening chat…</div></div>`}
 const d=await api('/admin/api/conversation/'+phone);if(!d||!$('#body')||cs.phone!==phone)return;const u=d.user,s=d.segment;
 const sig=JSON.stringify([d.messages.length,d.messages.length?d.messages[d.messages.length-1].id:0,d.messages.map(m=>m.status||'').join(''),d.templates.length]);if(quiet&&sig===cs.sig)return;cs.sig=sig;
 $('#hav').innerHTML=avatar(u.name,u.phone);$('#title').textContent=u.name||('+'+u.phone);
 $('#subtitle').textContent='+'+u.phone+' · '+(LANG[s?.app_language||u.language]||'')+(s?' · '+segl(s.segment):' · not in app sheet');
 const prof=`<div class="profile">${s?`<span><b>App</b> since ${dm(s.signup_date)}</span>${s.trial_start?`<span><b>Trial</b> ${dm(s.trial_start)} → ${dm(s.trial_end)}</span>`:''}${s.sub_start?`<span><b>Plan</b> ${dm(s.sub_start)} → ${dm(s.sub_end)}</span>`:''}${s.cancel_date?`<span><b>Cancelled</b> ${dm(s.cancel_date)}</span>`:''}${s.plan?`<span class="pill">${esc(s.plan)}</span>`:''}`:'<span>Not in the app user sheet</span>'}<span><b>First message</b> ${dm(u.created_at)}</span><span><b>Lessons</b> ${u.total_lessons}</span></div>`;
 const items=[...d.messages.map(m=>({t:m.created_at,kind:'m',m})),...d.templates.map(t=>({t:t.sent_at||t.created_at,kind:'t',t}))].sort((a,b)=>new Date(a.t)-new Date(b.t));
 let h='',lastDay='',lastDir='';
 for(const it of items){const dl=dayLabel(it.t);if(dl!==lastDay){h+=`<div class="day"><span>${dl}</span></div>`;lastDay=dl;lastDir=''}
  if(it.kind==='t'){const t=it.t;h+=`<div class="sys"><span>Template ${esc(t.template)} · ${esc(t.status)}${t.replied_at?' · replied':''}</span></div>`;lastDir='';continue}
  const m=it.m;const dir=m.direction==='inbound'?'in':'out';const first=dir!==lastDir;lastDir=dir;
  const meta=`<span class="meta">${m.counted===false?'<span title="not counted">'+CLOCK+'</span>':''}${hm(m.created_at)}${dir==='out'?tick(m.status):''}</span>`;
  const who=m.sent_by==='admin'?'<span class="who">Team</span>':'';const stk=m.content_type==='sticker'&&m.has_media?'stkb':'';
  h+=`<div class="b ${dir} ${first?'first':''} ${stk}">${who}${bubble(m)}${m.error_text?`<span class="err">${esc(m.error_text)}</span>`:''}${meta}</div>`}
 const open=d.window_until&&new Date(d.window_until)>new Date();let comp;
 if(u.opted_out)comp='<div class="composer closed">This learner sent STOP. Nothing can be sent until they send START.</div>';
 else if(!open)comp=`<div class="composer closed">${d.last_inbound_at?'Learner last wrote '+ago(d.last_inbound_at)+'.':'The learner has not written yet.'} After 24 hours WhatsApp allows approved templates only.</div>`;
 else comp=`<div class="composer" id="composer"><div class="cerr" id="cerr"></div><div class="crow"><textarea id="reply" rows="1" placeholder="Reply as Riya's team. Enter sends, Shift+Enter for a new line"></textarea><button class="send" id="sendBtn" title="Send">${SEND_ICON}</button></div></div>`;
 const old=$('#chat');const atBottom=!old||old.scrollHeight-old.scrollTop-old.clientHeight<80;const oldTa=$('#reply');const draft=oldTa?oldTa.value:'';const hadFocus=oldTa&&document.activeElement===oldTa;
 $('#body').innerHTML=prof+`<div class="chat" id="chat">${h||'<div class="empty">No messages yet</div>'}</div>`+comp;
 const ch=$('#chat');if(ch&&(atBottom||!quiet))ch.scrollTop=ch.scrollHeight;
 const ta=$('#reply');if(ta){ta.value=draft;const grow=()=>{ta.style.height='auto';ta.style.height=Math.min(120,ta.scrollHeight)+'px'};ta.oninput=grow;grow();ta.onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();sendReply(phone)}};$('#sendBtn').onclick=()=>sendReply(phone);if(hadFocus||!quiet){ta.focus({preventScroll:true});ta.setSelectionRange(ta.value.length,ta.value.length)}}
 if(!quiet)fetch('/admin/api/conversation/'+phone+'/seen',{method:'POST',credentials:'same-origin'}).then(()=>loadList()).catch(()=>{})}
async function sendReply(phone){const ta=$('#reply'),btn=$('#sendBtn'),err=$('#cerr');if(!ta)return;const text=(ta.value||'').trim();if(!text)return;btn.disabled=true;err.textContent='';
 let r,j={};try{r=await fetch('/admin/api/conversation/'+phone+'/send',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})});j=await r.json().catch(()=>({}))}catch(e){r={ok:false,status:0}}
 btn.disabled=false;if(!r.ok){err.textContent=j.detail||('Could not send ('+r.status+')');return}
 ta.value='';ta.style.height='auto';cs.sig='';await openChat(phone,true);const t2=$('#reply');if(t2)t2.focus()}

/* ============ templates ============ */
async function pageTemplates(){const dd=Math.max(30,+days());const d=await api('/admin/api/templates?days='+dd);if(!d)return;const tm=d.timing||{};
 const med=tm.median_s?(tm.median_s<3600?Math.round(tm.median_s/60)+' min':(tm.median_s/3600).toFixed(1)+' h'):'—';
 const buckets=[['Under 1 hour',tm.lt_1h],['1 to 6 hours',tm.h1_6],['6 to 24 hours',tm.h6_24],['After 24 hours',tm.gt_24h]];const bmx=Math.max(1,...buckets.map(b=>b[1]||0));
 const hours=Array.from({length:24},(_,h)=>({h,n:(d.reply_by_hour.find(x=>x.hour===h)||{}).n||0}));const hmx=Math.max(1,...hours.map(x=>x.n));
 const totals=d.summary.reduce((a,r)=>({t:a.t+r.total,s:a.s+r.sent,d:a.d+r.delivered,rd:a.rd+r.read,rp:a.rp+r.replied,f:a.f+r.failed}),{t:0,s:0,d:0,rd:0,rp:0,f:0});
 const st=(k,v,s)=>`<div class="stat"><div class="k">${k}</div><div class="v">${v}</div>${s?`<div class="s">${s}</div>`:''}</div>`;
 $('#page').innerHTML=`<div class="wrap">
  <div class="ph"><h1>Templates</h1><div class="sub">Business-initiated messages, last ${dd} days</div></div>
  <div class="grid g4">${st('Sent',n(totals.s),n(totals.f)+' failed')}${st('Delivered',n(totals.d),pct(totals.d,totals.s)+' of sent')}${st('Read',n(totals.rd),pct(totals.rd,totals.d)+' of delivered')}${st('Replied',n(totals.rp),pct(totals.rp,totals.d)+' of delivered · median '+med)}</div>
  <div class="grid g12">
   <div class="card"><h2>How fast they reply</h2><div class="h2s">Time from send to the learner's first message</div>
    ${buckets.map(([k,v])=>`<div class="hbar"><span>${k}</span><span class="t"><i style="width:${100*(v||0)/bmx}%"></i></span><span class="n">${n(v)}</span></div>`).join('')}
    ${totals.rp?'':'<div class="note">Fills in after the first sends on the real number.</div>'}</div>
   <div class="card"><h2>When replies come in</h2><div class="h2s">By hour of day, IST, decides the best send time</div>
    <div class="chart" style="--n:24;height:140px">${hours.map(x=>`<div class="col" style="grid-template-columns:1fr" title="${x.h}:00 · ${x.n}"><i style="height:${Math.max(1,100*x.n/hmx)}%"></i></div>`).join('')}</div>
    <div class="xl" style="--n:24">${hours.map(x=>`<span>${x.h%3?'':x.h}</span>`).join('')}</div></div>
  </div>
  <div class="card" style="margin-bottom:12px"><h2>By template</h2><div class="h2s">Sent, delivered and read from Meta receipts; replied when the learner wrote back within 7 days</div>
   <table><thead><tr><th>Template</th><th>Campaign</th><th>Category</th><th class="r">Queued</th><th class="r">Dry run</th><th class="r">Skipped</th><th class="r">Sent</th><th class="r">Delivered</th><th class="r">Read</th><th class="r">Replied</th><th class="r">Failed</th></tr></thead><tbody>
   ${d.summary.map(r=>`<tr><td>${esc(r.template)}</td><td>${esc(r.campaign)}</td><td>${esc(r.category)}</td><td class="r">${n(r.queued)}</td><td class="r">${n(r.dry_run)}</td><td class="r">${n(r.skipped)}</td><td class="r">${n(r.sent)}</td><td class="r">${n(r.delivered)}</td><td class="r">${n(r.read)}</td><td class="r">${n(r.replied)}</td><td class="r">${n(r.failed)}</td></tr>`).join('')||'<tr><td colspan=11 class="empty">Nothing queued yet. The sequencer fills this from the app sheet; sends start once templates are approved and the switch is on</td></tr>'}
   </tbody></table></div>
  <div class="card" style="margin-bottom:12px"><h2>What will go out</h2><div class="h2s">The planned sequence, each one a Meta-approved template; the ₹2 trial is only offered to learners who never had it</div>
   <table><thead><tr><th>Campaign</th><th>Trigger</th><th>Category</th><th>Content</th><th>Status</th></tr></thead><tbody>
   ${d.planned.map(r=>`<tr><td>${esc(r.campaign)}</td><td>${esc(r.trigger)}</td><td>${esc(r.category)}</td><td>${esc(r.content)}</td><td><span class="pill">${esc(r.status)}</span></td></tr>`).join('')}
   </tbody></table></div>
  <div class="card"><h2>Recent sends</h2><div class="h2s">Newest first, tap to open the chat</div>
   <table><thead><tr><th>When</th><th>Learner</th><th>Template</th><th>Status</th><th>Replied</th><th>Error</th></tr></thead><tbody>
   ${d.recent.map(r=>`<tr class="click" data-phone="${r.phone}"><td>${dm(r.sent_at||r.created_at)} ${hm(r.sent_at||r.created_at)}</td><td>+${r.phone}</td><td>${esc(r.template)}</td><td>${tick(r.status)} ${esc(r.status)}</td><td>${r.replied_at?dm(r.replied_at)+' '+hm(r.replied_at):'—'}</td><td style="color:var(--neg)">${esc(r.error_text||'')}</td></tr>`).join('')||'<tr><td colspan=6 class="empty">—</td></tr>'}
   </tbody></table></div>
 </div>`;
 document.querySelectorAll('#page tr.click').forEach(tr=>tr.onclick=()=>location.hash='#/chats/'+tr.dataset.phone)}

/* ============ segments ============ */
async function pageSegments(){const d=await api('/admin/api/segments');if(!d)return;const l=d.last_run||{};
 const order=['subscribed','trial_active','sub_cancelled','trial_cancelled','trial_expired','login_no_trial'];const tot=o=>Object.values(o).reduce((a,b)=>a+b,0);
 const grand=order.reduce((a,s)=>a+(d.by_segment[s]?tot(d.by_segment[s]):0),0);
 $('#page').innerHTML=`<div class="wrap">
  <div class="ph"><h1>Segments</h1><div class="sub">App users from the sheet, synced every hour</div></div>
  <div class="grid g3">
   <div class="stat"><div class="k">App users in sheet</div><div class="v">${n(d.total)}</div></div>
   <div class="stat"><div class="k">Last sync</div><div class="v" style="font-size:20px;line-height:32px">${esc(l.status||'—')}</div><div class="s">${when(l.finished_at)} · ${n(l.rows_upserted)} rows changed</div></div>
   <div class="stat"><div class="k">Source</div><div class="v" style="font-size:16px;line-height:32px">${esc(d.tab)}</div><div class="s">read as ${esc((d.service_account||'').split('@')[0])}</div></div></div>
  <div class="card"><h2>By segment and app language</h2><div class="h2s">What Riya may offer depends on this: no trial yet gets the ₹2 trial, past trial or plan gets ₹299/month, on trial or subscribed gets no selling</div>
   <table><thead><tr><th>Segment</th><th class="r">Hindi</th><th class="r">Tamil</th><th class="r">Telugu</th><th class="r">Kannada</th><th class="r">Total</th><th class="r">Share</th></tr></thead><tbody>
   ${order.filter(s=>d.by_segment[s]).map(s=>{const r=d.by_segment[s],t=tot(r);return `<tr><td><span class="seg ${s}">${segl(s)}</span></td><td class="r">${n(r.hi)}</td><td class="r">${n(r.ta)}</td><td class="r">${n(r.te)}</td><td class="r">${n(r.kn)}</td><td class="r">${n(t)}</td><td class="r">${pct(t,grand)}</td></tr>`}).join('')}
   </tbody></table></div></div>`}

/* ============ router ============ */
function route(){const h=location.hash||'#/';const m=h.match(/^#\/(chats)(?:\/(\d+))?/);const page=m?'chats':(h.startsWith('#/templates')?'templates':(h.startsWith('#/segments')?'segments':'home'));
 document.querySelectorAll('.nav a').forEach(a=>a.classList.toggle('on',a.dataset.page===page));
 if(page==='chats'){if($('#chats')&&m[2]){cs.phone=m[2];$('#chats').classList.add('open');openChat(m[2])}else if($('#chats')&&!m[2]){cs.phone=null;$('#chats').classList.remove('open');$('#hav').innerHTML='';$('#title').textContent='Pick a learner';$('#subtitle').textContent='Chats appear here as they look on WhatsApp';$('#body').innerHTML=`<div class="welcome"><div><div class="big">${CHAT_ICON}</div><h2>Live WhatsApp chats</h2>Pick a learner on the left to read the conversation</div></div>`;document.querySelectorAll('#list .row').forEach(r=>r.classList.remove('on'))}else pageChats(m[2]);return}
 ({home:pageHome,templates:pageTemplates,segments:pageSegments})[page]()}
document.querySelectorAll('#pbar .pc').forEach(b=>b.onclick=()=>{document.querySelectorAll('#pbar .pc').forEach(x=>x.classList.toggle('on',x===b));$('#days').value=b.dataset.d;route()});
const markPage=()=>document.body.classList.toggle('chatsp',location.hash.startsWith('#/chats'));
window.addEventListener('hashchange',markPage);markPage();
window.addEventListener('hashchange',route);$('#days').onchange=route;route();
setInterval(()=>{if($('#list'))loadList();else route()},60000);
</script></body></html>"""
