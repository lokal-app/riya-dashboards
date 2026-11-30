"""Fill an EMPTY local database with made-up learners, ads, trials and messages.
Phones are 910000000001.. (not real numbers)."""
import asyncio
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import product  # noqa: E402
from app.config import settings  # noqa: E402

R = random.Random(7)
IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime.now(timezone.utc)
LANGS = list(product.LANGS)


async def main():
    host = urlparse(settings.DATABASE_URL).hostname or "localhost"
    if host not in ("localhost", "127.0.0.1", "::1"):
        sys.exit(f"refusing: {host} is not a local database")
    con = await asyncpg.connect(settings.DATABASE_URL)
    await con.execute((Path(__file__).resolve().parent.parent / "sql/schema.sql").read_text())
    if await con.fetchval("SELECT count(*) FROM users"):
        sys.exit("refusing: users table is not empty")

    for i, lg in enumerate(LANGS, 1):
        await con.execute("INSERT INTO ctwa_ads (ad_id,campaign_id,adset_id,language,name) VALUES ($1,$2,$3,$4,$5)",
                          f"demo-ad-{lg}", f"demo-camp-{lg}", f"demo-set-{lg}", lg, f"Demo {lg} video")
    today = NOW.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    for d in range(30):
        day = today - timedelta(days=d)
        for lg in LANGS:
            tot = [0, 0, 0]
            for h in range(24):
                hr = day + timedelta(hours=h)
                if hr > NOW:
                    break
                spend, clicks = round(R.uniform(1, 5), 2), R.randint(8, 25)
                imp = clicks * R.randint(20, 40)
                tot = [tot[0] + spend, tot[1] + clicks, tot[2] + imp]
                await con.execute("""INSERT INTO ad_spend_hourly (hour,campaign_id,spend_inr,impressions,clicks,link_clicks)
                                     VALUES ($1,$2,$3,$4,$5,$5)""", hr, f"demo-camp-{lg}", spend, imp, clicks)
            await con.execute("""INSERT INTO ad_spend_daily (day,campaign_id,spend_inr,impressions,reach,clicks,link_clicks)
                                 VALUES ($1,$2,$3,$4,$4,$5,$5)""", day.date(), f"demo-camp-{lg}", tot[0], tot[2], tot[1])

    for i in range(1, 3001):
        phone, lg = f"91{i:010d}", R.choice(LANGS)
        came = NOW - timedelta(hours=R.uniform(1, 24 * 29))
        ad = R.random() < 0.6
        uid = await con.fetchval(
            """INSERT INTO users (phone,name,language,created_at,last_active_at,stage,ctwa_ad_id,ctwa_first_at,ctwa_language)
               VALUES ($1,$2,$3,$4,$4,'practice',$5,$6,$7) RETURNING id""",
            phone, f"Learner {i}", lg, came, f"demo-ad-{lg}" if ad else None, came if ad else None, lg if ad else None)
        t = came
        for _ in range(R.randint(1, 4)):
            for direction, text in (("inbound", "I want to speak English"), ("outbound", "Great! Say: I am learning English.")):
                t += timedelta(seconds=R.randint(5, 90))
                await con.execute("""INSERT INTO messages (user_id,direction,content_type,text_content,status,created_at)
                                     VALUES ($1,$2,'text',$3,$4,$5)""", uid, direction, text,
                                  "read" if direction == "outbound" else None, t)
        if not ad or R.random() < 0.3:
            sent = came + timedelta(hours=R.uniform(1, 48))
            if sent < NOW:
                st = R.choice(["sent", "delivered", "delivered", "read"])
                await con.execute("""INSERT INTO template_sends (phone,template,category,campaign,status,sent_at,status_at,replied_at,created_at)
                                     VALUES ($1,'demo_template','utility','demo_push',$2,$3,$3,$4,$3)""",
                                  phone, st, sent, sent + timedelta(minutes=R.randint(2, 300)) if R.random() < 0.15 else None)
        if R.random() < 0.5 and t + timedelta(hours=6) < NOW:
            await con.execute("""INSERT INTO messages (user_id,direction,content_type,text_content,status,variant,created_at)
                                 VALUES ($1,'outbound','audio','Voice reminder','delivered','prerec_R1',$2)""", uid, t + timedelta(hours=6))
        if R.random() < 0.5:
            login = came + timedelta(hours=R.uniform(0.1, 6))
            trial = login + timedelta(hours=R.choice([R.uniform(0.1, 8), R.uniform(8, 60), R.uniform(60, 150)])) if R.random() < 0.25 else None
            trial = trial if trial and trial < NOW else None
            sub = trial + timedelta(days=3, hours=2) if trial and R.random() < 0.33 else None
            sub = sub if sub and sub < NOW else None
            seg = ("subscribed" if sub else "login_no_trial" if not trial else
                   "trial_active" if trial > NOW - timedelta(days=3) else R.choice(["trial_cancelled", "trial_expired"]))
            await con.execute("""INSERT INTO user_segments (phone,app_user_id,name,app_language,segment,segment_since,signup_date,
                                   trial_start,trial_end,sub_start,first_seen_in_sheet)
                                 VALUES ($1,$2,$3,$4,$5,$6,$6,$7,$8,$9,$6)""", phone, i, f"Learner {i}", lg, seg, login, trial,
                              trial + timedelta(days=3) if trial else None, sub)
    for d in range(30):
        ut, sv = round(R.uniform(60, 160), 2), round(R.uniform(60, 160), 2)
        await con.execute("INSERT INTO an_meta (day,cost_inr,volume,utility_inr,service_inr) VALUES ($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING",
                          (today - timedelta(days=d)).date(), ut + sv, int((ut + sv) / 0.115), ut, sv)
    await con.execute("INSERT INTO segment_sync_runs (finished_at,status,rows_seen,rows_upserted) VALUES (NOW(),'ok',750,750)")
    await con.close()
    print("demo data ready")


asyncio.run(main())
