"""Load your own data from CSV files, for any product.

    python scripts/import_csv.py examples/csv        # a folder
    python scripts/import_csv.py my_export --check   # only check the files

Files (all optional except people.csv), one header row, columns in any order:
    people.csv        id, name, language, first_seen, ad_click_at, ad_campaign
    messages.csv      id, direction (in|out), sent_at, text, kind, status, message_id
    sends.csv         id, campaign, template, status (sent|delivered|read|failed), sent_at, replied_at
    outcomes.csv      id, signup_at, trial_at, paid_at, cancelled_at, language
    ad_spend.csv      date, hour (0-23, optional), campaign, language, spend, impressions, clicks
    message_bill.csv  date, templates_cost, replies_cost, messages

id is one stable key per person (phone, user id...) and is the same in every file.
Times without an offset are IST. Running it again updates, it does not duplicate.
"""
import asyncio
import csv
import hashlib
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import product  # noqa: E402
from app.config import settings  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
FILES = {   # file: (required columns, optional columns)
    "people": ({"id"}, {"name", "language", "first_seen", "ad_click_at", "ad_campaign"}),
    "messages": ({"id", "direction", "sent_at"}, {"text", "kind", "status", "message_id"}),
    "sends": ({"id", "campaign", "sent_at"}, {"template", "status", "replied_at"}),
    "outcomes": ({"id"}, {"signup_at", "trial_at", "paid_at", "cancelled_at", "language"}),
    "ad_spend": ({"date", "campaign", "spend"}, {"hour", "language", "impressions", "clicks"}),
    "message_bill": ({"date"}, {"templates_cost", "replies_cost", "messages"}),
}
errors: list[str] = []


def ts(v):
    if not v:
        return None
    d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=IST)


def lang(v):
    if v and v not in product.LANGS:
        raise ValueError(f"language {v!r} is not in product.toml")
    return v or product.DEFAULT_LANG


def key(v):
    v = v.lstrip("+")
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,20}", v):
        raise ValueError(f"id {v!r}: 1-20 letters or digits")
    return v


CHECK = {"id": key, "language": lang, "date": date.fromisoformat, "spend": float, "templates_cost": lambda v: float(v or 0),
         "replies_cost": lambda v: float(v or 0), "messages": lambda v: int(v or 0), "impressions": lambda v: int(v or 0),
         "clicks": lambda v: int(v or 0), "hour": lambda v: int(v) if v else None,
         "first_seen": ts, "ad_click_at": ts, "sent_at": ts, "replied_at": ts, "signup_at": ts, "trial_at": ts,
         "paid_at": ts, "cancelled_at": ts}


def read(folder: Path) -> dict[str, list[dict]]:
    out = {}
    for name, (need, opt) in FILES.items():
        p = folder / f"{name}.csv"
        out[name] = []
        if not p.exists():
            continue
        with p.open(newline="", encoding="utf-8-sig") as fh:
            rd = csv.DictReader(fh)
            cols = {c.strip() for c in rd.fieldnames or []}
            if need - cols:
                errors.append(f"{p.name}: missing columns {sorted(need - cols)}")
                continue
            if cols - need - opt:
                errors.append(f"{p.name}: unknown columns {sorted(cols - need - opt)}")
                continue
            for n, raw in enumerate(rd, 2):
                row = {c: "" for c in need | opt}
                row.update({k.strip(): (v or "").strip() for k, v in raw.items() if k})
                for c in row:
                    try:
                        if c in need and not row[c]:
                            raise ValueError("empty")
                        if c in CHECK:
                            row[c] = CHECK[c](row[c])
                    except ValueError as exc:
                        errors.append(f"{p.name} line {n}, {c}: {exc}")
                if name == "messages" and row["direction"] not in ("in", "out"):
                    errors.append(f"{p.name} line {n}: direction must be in or out")
                if name == "ad_spend" and row["hour"] is not None and not 0 <= row["hour"] <= 23:
                    errors.append(f"{p.name} line {n}: hour must be 0-23")
                out[name].append(row)
    if not out["people"] and not errors:
        errors.append("people.csv: missing or empty")
    ids = {r["id"] for r in out["people"]}
    for r in out["messages"]:
        if r["id"] not in ids:
            errors.append(f"messages.csv: {r['id']} is not in people.csv")
            break
    camps = {r["campaign"] for r in out["ad_spend"]}
    for r in out["people"]:
        if r["ad_campaign"] and camps and r["ad_campaign"] not in camps:
            errors.append(f"people.csv: ad_campaign {r['ad_campaign']!r} is not in ad_spend.csv")
            break
    return out


def segment(r) -> str:
    now = datetime.now(timezone.utc)
    if r["paid_at"]:
        return "sub_cancelled" if r["cancelled_at"] else "subscribed"
    if r["trial_at"]:
        if r["cancelled_at"]:
            return "trial_cancelled"
        return "trial_active" if r["trial_at"] > now - timedelta(days=product.TRIAL_ENDS_DAYS - 1) else "trial_expired"
    return "login_no_trial"


async def load(d: dict[str, list[dict]]) -> None:
    con = await asyncpg.connect(settings.DATABASE_URL)
    await con.execute((ROOT / "sql/schema.sql").read_text())
    now = datetime.now(timezone.utc)
    async with con.transaction():
        await con.executemany(
            """INSERT INTO users (phone,name,language,created_at,last_active_at,ctwa_ad_id,ctwa_first_at,ctwa_last_at,ctwa_language)
               VALUES ($1,$2,$3,$4,$4,$5,$6,$6,$7)
               ON CONFLICT (phone) DO UPDATE SET name=EXCLUDED.name, language=EXCLUDED.language, created_at=EXCLUDED.created_at,
                 ctwa_ad_id=EXCLUDED.ctwa_ad_id, ctwa_first_at=EXCLUDED.ctwa_first_at, ctwa_last_at=EXCLUDED.ctwa_last_at,
                 ctwa_language=EXCLUDED.ctwa_language""",
            [(r["id"], r["name"] or None, r["language"], r["first_seen"] or r["ad_click_at"] or now, r["ad_campaign"] or None,
              r["ad_click_at"], r["language"] if r["ad_click_at"] else None) for r in d["people"]])
        uid = {r["phone"]: r["id"] for r in await con.fetch("SELECT id, phone FROM users")}
        rows = []
        for r in d["messages"]:
            mid = r["message_id"] or "csv-" + hashlib.sha1(f"{r['id']}|{r['direction']}|{r['sent_at']}|{r['text']}".encode()).hexdigest()
            out = r["direction"] == "out"
            rows.append((uid[r["id"]], mid, "outbound" if out else "inbound", r["text"], r["kind"][:24] or None,
                         (r["status"] or "delivered") if out else None, r["sent_at"]))
        await con.executemany(
            """INSERT INTO messages (user_id,wa_message_id,direction,content_type,text_content,variant,status,created_at)
               VALUES ($1,$2,$3,'text',$4,$5,$6,$7)
               ON CONFLICT (wa_message_id) WHERE wa_message_id IS NOT NULL
               DO UPDATE SET status=EXCLUDED.status, variant=EXCLUDED.variant""", rows)
        await con.execute("""UPDATE users u SET last_active_at = x.t, stage = COALESCE(u.stage, 'practice')
                               FROM (SELECT user_id, max(created_at) t FROM messages WHERE direction='inbound' GROUP BY 1) x
                              WHERE x.user_id = u.id""")
        await con.executemany(
            """INSERT INTO template_sends (phone,template,category,campaign,status,sent_at,status_at,replied_at,created_at)
               VALUES ($1,$2,'utility',$3,$4,$5,$5,$6,$5)
               ON CONFLICT (phone,campaign) WHERE campaign <> 'daily_lesson'
               DO UPDATE SET status=EXCLUDED.status, sent_at=EXCLUDED.sent_at, replied_at=EXCLUDED.replied_at""",
            [(r["id"], r["template"] or r["campaign"], r["campaign"], r["status"] or "delivered", r["sent_at"], r["replied_at"])
             for r in d["sends"]])
        await con.executemany(
            """INSERT INTO user_segments (phone,app_language,segment,segment_since,signup_date,trial_start,trial_end,sub_start,cancel_date,first_seen_in_sheet)
               VALUES ($1,$2,$3,$4,$4,$5,$6,$7,$8,$4)
               ON CONFLICT (phone) DO UPDATE SET app_language=EXCLUDED.app_language, segment=EXCLUDED.segment, signup_date=EXCLUDED.signup_date,
                 trial_start=EXCLUDED.trial_start, trial_end=EXCLUDED.trial_end, sub_start=EXCLUDED.sub_start, cancel_date=EXCLUDED.cancel_date,
                 first_seen_in_sheet=EXCLUDED.first_seen_in_sheet""",
            [(r["id"], r["language"], segment(r), r["signup_at"] or r["trial_at"] or now, r["trial_at"],
              r["trial_at"] + timedelta(days=product.TRIAL_ENDS_DAYS - 1) if r["trial_at"] else None, r["paid_at"], r["cancelled_at"])
             for r in d["outcomes"]])
        day = defaultdict(lambda: [0.0, 0, 0])
        hours, camp = {}, {}
        for r in d["ad_spend"]:
            x = day[(r["date"], r["campaign"])]
            v = (r["spend"], r["impressions"], r["clicks"])
            for i in range(3):
                x[i] += v[i]
            # daily-only spend: the whole day counts from 00:00
            h = datetime(r["date"].year, r["date"].month, r["date"].day, r["hour"] or 0, tzinfo=IST)
            o = hours.get((h, r["campaign"]), (0.0, 0, 0))
            hours[(h, r["campaign"])] = tuple(o[i] + v[i] for i in range(3))
            camp[r["campaign"]] = r["language"]
        for c, lg in camp.items():
            await con.execute("""INSERT INTO ctwa_ads (ad_id,campaign_id,language,name) VALUES ($1,$2,$3,$4)
                                 ON CONFLICT (ad_id) DO UPDATE SET language=EXCLUDED.language""", c, c, lg, c)
        for (dd, c) in day:
            await con.execute("DELETE FROM ad_spend_hourly WHERE campaign_id=$1 AND (hour AT TIME ZONE 'Asia/Kolkata')::date=$2", c, dd)
        await con.executemany(
            """INSERT INTO ad_spend_daily (day,campaign_id,spend_inr,impressions,clicks,link_clicks,updated_at) VALUES ($1,$2,$3,$4,$5,$5,NOW())
               ON CONFLICT (day,campaign_id) DO UPDATE SET spend_inr=EXCLUDED.spend_inr, impressions=EXCLUDED.impressions,
                 clicks=EXCLUDED.clicks, link_clicks=EXCLUDED.link_clicks, updated_at=NOW()""",
            [(dd, c, v[0], v[1], v[2]) for (dd, c), v in day.items()])
        await con.executemany(
            "INSERT INTO ad_spend_hourly (hour,campaign_id,spend_inr,impressions,clicks,link_clicks) VALUES ($1,$2,$3,$4,$5,$5)",
            [(h, c, *v) for (h, c), v in hours.items()])
        await con.executemany(
            """INSERT INTO an_meta (day,cost_inr,volume,utility_inr,service_inr) VALUES ($1,$2,$3,$4,$5)
               ON CONFLICT (day) DO UPDATE SET cost_inr=EXCLUDED.cost_inr, volume=EXCLUDED.volume,
                 utility_inr=EXCLUDED.utility_inr, service_inr=EXCLUDED.service_inr""",
            [(r["date"], r["templates_cost"] + r["replies_cost"], r["messages"], r["templates_cost"], r["replies_cost"]) for r in d["message_bill"]])
        await con.execute("INSERT INTO segment_sync_runs (finished_at,status,rows_seen,rows_upserted) VALUES (NOW(),'ok',$1,$1)", len(d["outcomes"]))
        await con.execute("DELETE FROM dash_cache WHERE key LIKE 'an:%'")     # rebuild every day
    await con.close()


if len(sys.argv) < 2:
    sys.exit(__doc__)
data = read(Path(sys.argv[1]))
if errors:
    sys.exit("\n".join(errors[:30]) + f"\n{len(errors)} problem(s), nothing was loaded")
print(", ".join(f"{k} {len(v)}" for k, v in data.items()))
if "--check" in sys.argv:
    print("files are fine")
else:
    asyncio.run(load(data))
    print("loaded. Restart the app; older days fill in over the next minutes.")
