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
from fastapi.responses import HTMLResponse, RedirectResponse

from app import admin
from app.db import pool

router = APIRouter()
IST = timezone(timedelta(hours=5, minutes=30))
LANGS = ("hi", "ta", "te", "kn")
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
            """SELECT u.ctwa_first_at AS came, COALESCE(u.ctwa_language, 'hi') AS lang,
                      (u.stage IS NOT NULL AND u.stage <> 'goal_ask') AS talked,
                      COALESCE(s.signup_date, s.first_seen_in_sheet) AS login, s.trial_start, s.sub_start
                 FROM users u LEFT JOIN user_segments s USING (phone)
                WHERE u.ctwa_first_at IS NOT NULL""")]


async def _spend():
    async with pool().acquire() as con:
        camp = {r["campaign_id"]: r["language"] for r in await con.fetch(
            "SELECT DISTINCT campaign_id, language FROM ctwa_ads")}
        for c in admin.CTWA_CAMPAIGN_IDS:
            camp.setdefault(c, "hi")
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
        if r["day"] == tday:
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
        lg = u["lang"] if u["lang"] in LANGS else "hi"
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


@router.get("/admin/ads", response_class=HTMLResponse)
async def ads_page(request: Request):
    if not admin._authed(request):
        return RedirectResponse("/admin", status_code=303)
    return HTMLResponse(PAGE)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" type="image/png" sizes="32x32" href="/admin/icon-32.png">
<title>Riya · WhatsApp ads</title>
<style>
:root{--bg:#f0f2f5;--panel:#fff;--line:rgba(17,27,33,.09);--ink:#111b21;--mute:#667781;--teal:#008069;
 --soft:#e7fce3;--bar:#00a884;--bar2:#53bdeb;--pos:#1a7f37;--neg:#b42318;--sel:#f5f6f6}
@media (prefers-color-scheme:dark){:root{--bg:#0b141a;--panel:#111b21;--line:rgba(233,237,239,.1);--ink:#e9edef;
 --mute:#8696a0;--soft:#103529;--bar:#00a884;--bar2:#53bdeb;--pos:#4ade80;--neg:#f87171;--sel:#1f2c34}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
 font:14px/20px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;font-variant-numeric:tabular-nums}
.top{background:var(--teal);color:#fff;padding:0 max(16px,env(safe-area-inset-left));height:52px;display:flex;align-items:center;gap:16px}
.top a{color:rgba(255,255,255,.85);text-decoration:none}.top b{font-weight:600;color:#fff}
.wrap{max-width:1200px;margin:0 auto;padding:16px max(16px,env(safe-area-inset-right)) 40px max(16px,env(safe-area-inset-left))}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:12px}
.chip{border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:999px;padding:6px 12px;cursor:pointer}
.chip.on{background:var(--teal);color:#fff;border-color:var(--teal)}
input[type=date]{border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:8px;padding:5px 8px;font:inherit}
.card{background:var(--panel);border-radius:12px;padding:16px;margin-bottom:12px;box-shadow:0 1px 2px rgba(0,0,0,.05);min-width:0}
h2{font-size:15px;margin:0 0 10px;font-weight:600}.mute{color:var(--mute);font-size:12px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}
.kpi{border:1px solid var(--line);border-radius:10px;padding:10px 12px}.kpi .v{font-size:22px;line-height:28px;font-weight:600}
.kpi .l{color:var(--mute);font-size:12px}.kpi.hi{background:var(--soft)}
.tw{overflow-x:auto}table{border-collapse:collapse;width:100%;min-width:720px}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}th{color:var(--mute);font-weight:500;font-size:12px}
tr.day{cursor:pointer}tr.day:hover{background:var(--sel)}tr.slot td{background:var(--sel);font-size:13px}
tr.slot td:first-child{padding-left:28px;color:var(--mute)}
.up{color:var(--pos);font-weight:600}.down{color:var(--neg);font-weight:600}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px}
svg text{fill:var(--mute);font-size:10px}.lg{display:flex;gap:14px;font-size:12px;color:var(--mute);margin:4px 0 8px}
.fresh{border-radius:14px;padding:14px 16px;margin-bottom:12px;background:linear-gradient(135deg,#062b23,#0b3d4a);color:#e9fff8;
 border:1px solid #00e6a8;box-shadow:0 0 0 1px rgba(0,230,168,.25),0 0 18px rgba(0,230,168,.35)}
.fresh.ok{border-color:#53bdeb;box-shadow:0 0 0 1px rgba(83,189,235,.25),0 0 18px rgba(83,189,235,.35)}
.fresh h3{margin:0 0 10px;font-size:13px;font-weight:600;color:#7dffd6;letter-spacing:.02em}
.fg{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.fc{background:rgba(255,255,255,.06);border:1px solid rgba(125,255,214,.25);border-radius:10px;padding:9px 11px}
.fc .l{font-size:11px;color:#9fd9c8}.fc .v{font-size:20px;line-height:26px;font-weight:700;color:#fff;text-shadow:0 0 10px rgba(0,230,168,.55)}
.fc .s{font-size:11px;color:#b9e6da}.fresh .msg{margin-top:10px;font-size:13px;color:#dffcf3}.fresh .msg b{color:#7dffd6}
.livebar{margin-top:10px;font-size:12px;color:var(--mute);border-top:1px dashed var(--line);padding-top:8px}.livebar b{color:var(--ink);font-weight:600}
.pend{color:var(--mute);font-size:12px}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
</style></head><body>
<div class="top"><a href="/admin">← Dashboard</a><b>WhatsApp ads</b></div>
<div class="wrap">
 <div class="bar" id="presets">
  <button class="chip" data-p="today">Today</button><button class="chip" data-p="yday">Yesterday</button>
  <button class="chip" data-p="7">Last 7 days</button><button class="chip" data-p="30">Last 30 days</button>
  <button class="chip" data-p="all">All</button>
  <input type="date" id="f"> <span class="mute">to</span> <input type="date" id="t">
 </div>
 <div class="bar" id="langs">
  <button class="chip" data-l="">All languages</button><button class="chip" data-l="hi">Hindi</button>
  <button class="chip" data-l="ta">Tamil</button><button class="chip" data-l="te">Telugu</button><button class="chip" data-l="kn">Kannada</button>
 </div>
 <div class="fresh" id="fresh" hidden></div>
 <div class="card"><h2 id="ttl">Total</h2><div class="mute" id="cutnote" style="margin:-4px 0 10px"></div><div class="kpis" id="kpis"></div><div class="livebar" id="live" hidden></div><div class="mute" id="note" style="margin-top:8px"></div></div>
 <div class="card"><h2>By language</h2><div class="tw"><table id="lt"></table></div>
  <div class="mute" style="margin-top:6px">↑ = lowest cost per trial (put more budget here), ↓ = costliest or no trials. Paid = payments from leads who came in this range; ₹/paid uses only days at least 6 days old (trial is 3 days, payments land on day 4–6).</div></div>
 <div class="card"><h2>Day by day</h2><div class="mute" style="margin-bottom:6px">Tap a day for its four 6-hour slots. Paid = payments so far from that day's leads; ₹/paid shows once the day is 6 days old.</div>
  <div class="tw"><table id="dt"></table></div></div>
 <div class="charts">
  <div class="card"><h2>Ad leads: trials and payments by hour</h2><div class="lg"><span><i class="sw" style="background:var(--bar)"></i>Trials</span><span><i class="sw" style="background:var(--bar2)"></i>Payments (subscriptions)</span></div><div id="c1"></div></div>
  <div class="card"><h2>Whole app: trials and payments by hour</h2><div class="lg"><span><i class="sw" style="background:var(--bar)"></i>Trials</span><span><i class="sw" style="background:var(--bar2)"></i>Payments (subscriptions)</span></div><div id="c2"></div></div>
 </div>
</div>
<script>
const $=s=>document.querySelector(s),LN={hi:'Hindi',ta:'Tamil',te:'Telugu',kn:'Kannada'};
const iso=d=>new Date(d.getTime()+330*60000).toISOString().slice(0,10);
let st={f:iso(new Date()),t:iso(new Date()),l:'',p:'today'};
try{const s=JSON.parse(localStorage.getItem('adsState')||'null');if(s)st=s}catch(e){}
const n=v=>v==null?'–':Number(v).toLocaleString('en-IN'),r=v=>v==null?'–':'₹'+Number(v).toLocaleString('en-IN');
const fmtDay=s=>new Date(s+'T00:00:00').toLocaleDateString('en-IN',{weekday:'short',day:'numeric',month:'short'});
function preset(p){const now=new Date(),d=k=>iso(new Date(now.getTime()-k*864e5));st.p=p;
 if(p==='today'){st.f=st.t=d(0)}else if(p==='yday'){st.f=st.t=d(1)}else if(p==='all'){st.f='2026-11-01';st.t=d(0)}else{st.f=d(+p-1);st.t=d(0)}}
function sync(){$('#f').value=st.f;$('#t').value=st.t;
 document.querySelectorAll('#presets .chip').forEach(b=>b.classList.toggle('on',b.dataset.p===st.p));
 document.querySelectorAll('#langs .chip').forEach(b=>b.classList.toggle('on',b.dataset.l===st.l));
 try{localStorage.setItem('adsState',JSON.stringify(st))}catch(e){}}
const cols=[['spend','Spend',r],['clicks','Clicks',n],['leads','Leads',n],['cpl','₹/lead',r],['logins','Logins',n],['trials','Trials',n],['cpt','₹/trial',r],['subs','Paid',n],['cps','₹/paid',r]];
const shortDay=s=>new Date(s+'T00:00:00').toLocaleDateString('en-IN',{day:'numeric',month:'short'});
function cells(o){return cols.map(c=>c[0]==='cps'&&o.cps==null&&o.mature_on?`<td class="pend">pending · ${shortDay(o.mature_on)}</td>`:'<td>'+c[2](o[c[0]])+'</td>').join('')}
function chart(el,a,b){const W=560,H=170,P=22,mx=Math.max(1,...a,...b),bw=(W-P)/24;let s='';
 for(let h=0;h<24;h++){const x=P+h*bw,ha=(H-30)*a[h]/mx,hb=(H-30)*b[h]/mx;
  s+=`<rect x="${x+1}" y="${H-18-ha}" width="${bw/2-1}" height="${ha}" rx="1.5" fill="var(--bar)"><title>${h}:00 · ${a[h]} trials</title></rect>`;
  s+=`<rect x="${x+bw/2}" y="${H-18-hb}" width="${bw/2-1}" height="${hb}" rx="1.5" fill="var(--bar2)"><title>${h}:00 · ${b[h]} paid</title></rect>`;
  if(h%3===0)s+=`<text x="${x+bw/2}" y="${H-4}" text-anchor="middle">${h}</text>`}
 s+=`<text x="0" y="10">${mx}</text>`;
 const top=a.indexOf(Math.max(...a)),topS=b.indexOf(Math.max(...b));
 el.innerHTML=`<svg viewBox="0 0 ${W} ${H}" width="100%" role="img">${s}</svg><div class="mute">Most trials at ${top}:00–${top+1}:00 IST`+(Math.max(...b)?`, most payments at ${topS}:00–${topS+1}:00`:'')+`. Hours in IST.</div>`}
const tm=s=>s?new Date(s).toLocaleTimeString('en-IN',{hour:'numeric',minute:'2-digit',timeZone:'Asia/Kolkata'}):'–';
const dt=s=>s?new Date(s).toLocaleString('en-IN',{day:'numeric',month:'short',hour:'numeric',minute:'2-digit',timeZone:'Asia/Kolkata'}):'–';
const hm=m=>m==null?'–':(m>=60?Math.floor(m/60)+' h ':'')+(m%60)+' min';
function freshBox(d){const F=d.fresh,el=$('#fresh');if(!F){el.hidden=true;return}el.hidden=false;el.classList.toggle('ok',F.complete);
 const c=[['Spend counted up to',tm(F.spend_upto),'Next spend update '+tm(F.next_spend)],
  ['Trials counted up to',F.complete?'Complete ✓':tm(F.trial_upto),F.complete?'Sheet has this whole range':'Sheet is '+hm(F.lag_min)+' behind'],
  ['Next sheet sync',tm(F.next_sheet),'Sheet last read '+tm(F.sheet_read)],
  ['Final trial numbers',F.complete?'Ready ✓':'after ~'+dt(F.final_at),F.complete?'Nothing more to come':'Check back then for the final cost per trial']];
 let msg='';
 if(!F.complete){msg=`<b>${n(d.total.trials)} trials</b> up to <b>${tm(F.trial_upto)}</b>, but spend runs to <b>${tm(F.spend_upto)}</b>. Trials after ${tm(F.trial_upto)} arrive with the next syncs.`;
  if(F.matched_cpt)msg+=` All numbers below stop at ${tm(F.trial_upto)} too: spend <b>${r(F.matched_spend)}</b>, so <b>${r(F.matched_cpt)} per trial</b>. Live spend right now is under the cards.`}
 else msg='All trials for this range are in. The numbers below are final.';
 el.innerHTML='<h3>DATA FRESHNESS</h3><div class="fg">'+c.map(x=>`<div class="fc"><div class="l">${x[0]}</div><div class="v">${x[1]}</div><div class="s">${x[2]}</div></div>`).join('')+'</div><div class="msg">'+msg+'</div>'}
async function load(){sync();const q=`/admin/api/ads?from=${st.f}&to=${st.t}&lang=${st.l}`;
 const res=await fetch(q,{credentials:'same-origin'});if(res.status===401){location='/admin';return}const d=await res.json(),T=d.total;
 $('#ttl').textContent=(d.from===d.to?fmtDay(d.from):fmtDay(d.from)+' – '+fmtDay(d.to))+(d.lang?' · '+LN[d.lang]:' · all languages');
 const F=d.fresh||{},cut=F.trial_upto&&!F.complete;
 $('#cutnote').innerHTML=cut?`Counted up to <b>${tm(F.trial_upto)}</b>, the newest trial in the sheet: spend, leads and trials all stop there.`:'';
 const L=d.live||{};$('#live').hidden=!cut;
 if(cut)$('#live').innerHTML=`Right now (${tm(F.spend_upto)}): spend <b>${r(L.spend)}</b> · leads <b>${n(L.leads)}</b> · <b>${r(L.cpl)}</b> per lead. Trials for this part arrive with the next sheet syncs.`;
 const mt=d.mature_to,paidL=T.subs_m?`Paid (leads till ${shortDay(mt)})`:'Paid',
  cpsV=T.cps!=null?r(T.cps):'pending',cpsL=T.cps!=null?`₹ per paid (spend till ${shortDay(mt)})`:`₹ per paid (needs ${d.mature_days}-day-old leads)`;
 $('#kpis').innerHTML=[['Spend',r(T.spend),1],['Leads (chats)',n(T.leads)],['₹ per lead',r(T.cpl)],['Logins',n(T.logins)],['Trials',n(T.trials),1],['₹ per trial',r(T.cpt),1],[paidL,n(T.subs_m||T.subs)],[cpsL,cpsV],['Login → trial',T.login_to_trial==null?'–':T.login_to_trial+'%']]
  .map(k=>`<div class="kpi${k[2]?' hi':''}"><div class="l">${k[0]}</div><div class="v">${k[1]}</div></div>`).join('');
 freshBox(d);
 $('#note').textContent='Spend from Meta (without GST), synced '+(d.spend_synced?new Date(d.spend_synced).toLocaleTimeString('en-IN',{hour:'2-digit',minute:'2-digit'}):'–')+'. Logins, trials and payments come from the app sheet'+(d.fresh&&d.fresh.lag_min!=null?', now '+hm(d.fresh.lag_min)+' behind.':'.');
 $('#lt').innerHTML='<tr><th>Language</th>'+cols.map(c=>'<th>'+c[1]+'</th>').join('')+'<th>Budget</th></tr>'+d.langs.map(b=>`<tr><td>${LN[b.lang]}</td>${cells(b)}<td class="${b.hint||''}">${b.hint==='up'?'↑ increase':b.hint==='down'?'↓ reduce':'hold'}</td></tr>`).join('');
 $('#dt').innerHTML='<tr><th>Day</th>'+cols.map(c=>'<th>'+c[1]+'</th>').join('')+'</tr>'+d.days.map((x,i)=>`<tr class="day" data-i="${i}"><td>▸ ${fmtDay(x.day)}</td>${cells(x)}</tr>`+x.slots.map(s=>`<tr class="slot" data-p="${i}" hidden><td>${s.slot}</td>${cells(s)}</tr>`).join('')).join('')||'<tr><td>No data</td></tr>';
 document.querySelectorAll('tr.day').forEach(tr=>tr.onclick=()=>{const i=tr.dataset.i,rows=document.querySelectorAll(`tr.slot[data-p="${i}"]`),open=rows[0]&&rows[0].hidden;
  rows.forEach(x=>x.hidden=!open);tr.cells[0].textContent=(open?'▾ ':'▸ ')+tr.cells[0].textContent.slice(2)});
 if(d.days.length===1){const tr=document.querySelector('tr.day');tr&&tr.click()}
 chart($('#c1'),d.hours.trials,d.hours.subs);chart($('#c2'),d.app_hours.trials,d.app_hours.subs)}
document.querySelectorAll('#presets .chip').forEach(b=>b.onclick=()=>{preset(b.dataset.p);load()});
document.querySelectorAll('#langs .chip').forEach(b=>b.onclick=()=>{st.l=b.dataset.l;load()});
$('#f').onchange=()=>{st.f=$('#f').value;st.p='';load()};$('#t').onchange=()=>{st.t=$('#t').value;st.p='';load()};
if(st.p)preset(st.p);load();setInterval(load,120000);
</script></body></html>"""
