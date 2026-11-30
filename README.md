# Riya dashboards

The two admin dashboards of Riya, the WhatsApp English tutor. Only the dashboards: no chat engine, no AI, no sending. Runs on your laptop with made-up data.

| Page | URL | Answers |
|---|---|---|
| Main | `/admin` | Ad acquisition, retargeting, Meta bill, live chats, templates, segments |
| WhatsApp ads | `/admin/ads` | Spend, leads, trials and paid for any date range, per day and 6-hour slot |

## Run it (5 minutes)

Needs Python 3.12+ and Postgres 16.

```bash
createdb riya_dash_demo
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # set ADMIN_TOKEN and ADMIN_PASSWORD to anything
.venv/bin/python scripts/seed_demo.py
.venv/bin/uvicorn app.main:app --port 8097
```

Open http://localhost:8097/admin and log in with your `ADMIN_PASSWORD`. If Postgres says `role does not exist`, put your Postgres user in `DATABASE_URL` (`postgresql://you@localhost:5432/riya_dash_demo`).

The main page is filled by a background job: the first numbers come at about 45 s, 30 days after roughly 10 minutes. `All` answers 503 on purpose (see [known issues](docs/HOW_IT_WORKS.md#known-issues)).

## Stack

FastAPI + asyncpg + Postgres. Each page is one HTML string with plain JavaScript inside the Python file: no React, no build step, no chart library (bars are SVG and CSS).

## Files

| File | What |
|---|---|
| `app/admin.py` | Main dashboard: login, APIs, background refresh, page |
| `app/admin_ads.py` | Ads dashboard: API and page |
| `app/ad_sync.py` | Meta Marketing API → `ad_spend_daily`, `ad_spend_hourly` |
| `app/segments.py` | Google Sheet of app users → `user_segments` (trials, subscriptions) |
| `app/sso.py` | Optional company login (Pomerium JWT) |
| `app/db.py` | Two pools: normal (30 s limit) and slow (dashboard queries) |
| `sql/schema.sql` | All tables and indexes |
| `app/whatsapp.py`, `app/stt.py` | Stubs, so nothing real is ever sent |

Next: [how it works](docs/HOW_IT_WORKS.md) · [build your own](docs/BUILD_YOUR_OWN.md)
