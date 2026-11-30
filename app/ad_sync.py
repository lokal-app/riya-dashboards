"""Meta ad spend straight from the Marketing API, every SYNC_MIN minutes.

Replaces the old hourly external push (POST /admin/api/ad_spend):
with ADS_ACCESS_TOKEN (ads_read) set, the app itself reads today's and
yesterday's spend for every click-to-WhatsApp campaign, by day and by IST hour,
into ad_spend_daily / ad_spend_hourly. Without a token, or when Meta refuses,
it logs and leaves the tables alone, so the pushed rows still show.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import httpx
from loguru import logger

from app import product
from app.db import pool

IST = timezone(timedelta(hours=5, minutes=30))
ACCOUNT = os.getenv("ADS_ACCOUNT_ID", "")
SYNC_MIN = int(os.getenv("AD_SYNC_MINUTES", "10"))
G = "https://graph.facebook.com/v21.0"
last: dict = {"at": None, "ok": None, "rows": 0, "error": None}


async def _campaigns() -> list[str]:
    from app import admin
    async with pool().acquire() as con:
        ids = [r[0] for r in await con.fetch("SELECT DISTINCT campaign_id FROM ctwa_ads")]
    return ids + [c for c in admin.CTWA_CAMPAIGN_IDS if c not in ids]


async def _get(http: httpx.AsyncClient, params: dict) -> list[dict]:
    out, url = [], f"{G}/act_{ACCOUNT}/insights"
    while url:
        r = await http.get(url, params=params)
        body = r.json()
        if r.status_code != 200:
            raise RuntimeError(body.get("error", {}).get("message", r.text)[:200])
        out += body.get("data", [])
        url, params = body.get("paging", {}).get("next"), None   # next carries its own query
    return out


LOCALE_CODES = product.LANGUAGE_CODES   # part of the campaign name -> language


def lang_of(campaign_name: str) -> str | None:
    n = (campaign_name or "").lower().replace("-", "_")
    hit = next((lg for code, lg in LOCALE_CODES.items() if code.lower() in n), None)
    return hit or (product.DEFAULT_LANG if not LOCALE_CODES else None)


async def discover_ads(http: httpx.AsyncClient, token: str) -> int:
    """Register every ad in a campaign named in product.toml into ctwa_ads,
    language from the campaign's locale code, so new campaigns, ad sets and ads
    count without anyone registering them by hand."""
    url = f"{G}/act_{ACCOUNT}/ads"
    params = {"access_token": token, "limit": 200, "fields": "id,name,adset_id,campaign{id,name}",
              "filtering": f'[{{"field":"campaign.name","operator":"CONTAIN","value":"{product.CAMPAIGN_CONTAINS}"}}]'}
    n = 0
    while url:
        r = await http.get(url, params=params)
        body = r.json()
        if r.status_code != 200:
            raise RuntimeError(body.get("error", {}).get("message", r.text)[:200])
        async with pool().acquire() as con:
            for a in body.get("data", []):
                camp = a.get("campaign") or {}
                lg = lang_of(camp.get("name", ""))
                if not lg:
                    continue
                await con.execute(
                    """INSERT INTO ctwa_ads (ad_id, campaign_id, adset_id, language, name) VALUES ($1,$2,$3,$4,$5)
                       ON CONFLICT (ad_id) DO UPDATE SET campaign_id=EXCLUDED.campaign_id, adset_id=EXCLUDED.adset_id,
                         language=EXCLUDED.language, name=EXCLUDED.name""",
                    a["id"], camp.get("id"), a.get("adset_id"), lg, a.get("name"))
                n += 1
        url, params = body.get("paging", {}).get("next"), None
    return n


async def sync_once(back_days: int = 1) -> dict:
    token = os.getenv("ADS_ACCESS_TOKEN", "")
    if not token:
        return {"status": "no_token"}
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            await discover_ads(http, token)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"ad discovery failed: {exc}")
    camps = await _campaigns()
    if not camps:
        return {"status": "no_campaigns"}
    flt = f'[{{"field":"campaign.id","operator":"IN","value":{camps!r}}}]'.replace("'", '"')
    today = datetime.now(IST).date()
    yday = today - timedelta(days=back_days)
    base = {"access_token": token, "level": "campaign", "filtering": flt, "limit": 500}
    async with httpx.AsyncClient(timeout=30) as http:
        daily = await _get(http, {**base, "time_increment": 1,
                                  "time_range": f'{{"since":"{yday}","until":"{today}"}}',
                                  "fields": "campaign_id,spend,impressions,reach,clicks,inline_link_clicks"})
        # explicit dates, and each row keeps the date Meta says it is for: date
        # presets ("today"/"yesterday") raced midnight once and filed 21 Nov's
        # hours under 20 Nov.
        hourly = []
        d = yday
        while d <= today:
            for r in await _get(http, {**base, "time_range": f'{{"since":"{d}","until":"{d}"}}',
                                       "breakdowns": "hourly_stats_aggregated_by_advertiser_time_zone",
                                       "fields": "campaign_id,spend,impressions,clicks,inline_link_clicks"}):
                r["_day"] = r.get("date_start") or str(d)
                hourly.append(r)
            d += timedelta(days=1)
    async with pool().acquire() as con, con.transaction():
        # hours Meta no longer reports (zero spend) must not keep old numbers
        await con.execute(
            """DELETE FROM ad_spend_hourly WHERE campaign_id = ANY($1::text[])
                 AND hour >= ($2::text)::timestamp AT TIME ZONE 'Asia/Kolkata'""",
            camps, f"{yday} 00:00")
        for r in daily:
            await con.execute(
                """INSERT INTO ad_spend_daily (day, campaign_id, spend_inr, impressions, reach, clicks, link_clicks, conversations, updated_at)
                   VALUES ($1::text::date, $2, $3, $4, $5, $6, $7, 0, NOW())
                   ON CONFLICT (day, campaign_id) DO UPDATE SET spend_inr=EXCLUDED.spend_inr, impressions=EXCLUDED.impressions,
                     reach=EXCLUDED.reach, clicks=EXCLUDED.clicks, link_clicks=EXCLUDED.link_clicks, updated_at=NOW()""",
                r["date_start"], r["campaign_id"], float(r.get("spend") or 0), int(r.get("impressions") or 0),
                int(r.get("reach") or 0), int(r.get("clicks") or 0), int(r.get("inline_link_clicks") or 0))
        for r in hourly:
            hh = r["hourly_stats_aggregated_by_advertiser_time_zone"][:2]
            await con.execute(
                """INSERT INTO ad_spend_hourly (hour, campaign_id, spend_inr, impressions, clicks, link_clicks, updated_at)
                   VALUES (($1::text)::timestamp AT TIME ZONE 'Asia/Kolkata', $2, $3, $4, $5, $6, NOW())
                   ON CONFLICT (hour, campaign_id) DO UPDATE SET spend_inr=EXCLUDED.spend_inr,
                     impressions=EXCLUDED.impressions, clicks=EXCLUDED.clicks,
                     link_clicks=EXCLUDED.link_clicks, updated_at=NOW()""",
                f"{r['_day']} {hh}:00", r["campaign_id"], float(r.get("spend") or 0),
                int(r.get("impressions") or 0), int(r.get("clicks") or 0), int(r.get("inline_link_clicks") or 0))
    from app import admin, admin_ads
    admin._CACHE.clear()
    admin_ads._cache.pop("spend", None)
    return {"status": "ok", "daily": len(daily), "hourly": len(hourly)}


async def scheduler() -> None:
    await asyncio.sleep(20)
    while True:
        try:
            rep = await sync_once()
            last.update(at=datetime.now(timezone.utc).isoformat(), ok=rep.get("status") == "ok",
                        rows=rep.get("daily", 0) + rep.get("hourly", 0), error=None)
            if rep.get("status") == "ok":
                logger.info(f"ad sync: {rep}")
        except Exception as exc:  # noqa: BLE001
            last.update(at=datetime.now(timezone.utc).isoformat(), ok=False, error=str(exc)[:200])
            logger.warning(f"ad sync failed: {exc}")
        await asyncio.sleep(SYNC_MIN * 60)
