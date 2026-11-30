# Riya dashboards

A growth dashboard for a messaging bot or any app with trials: ad spend, leads, logins, trials and paid, with **D0 / D3 / D7 trial CAC** for acquisition and retargeting. Every trial has exactly one owner, so nothing is counted twice.

Built for Riya, a WhatsApp English tutor. Change one file ([product.toml](product.toml)) and it is yours. Comes with made-up data; no real data is in this repo.

![Overview](docs/img/overview.png)

| Tab | Answers |
|---|---|
| Overview | Total spend, trials, D0 / D3 / D7 CAC, ads vs retargeting, by language |
| Acquisition | Spend, leads, cost per login, cost per install (estimate), CAC per day, people who already had the app |
| Retargeting | Template and reply cost, people messaged, replies, trials by the last message |
| Explore | Any number by day, language, source or message type |
| Live chats, Templates, Segments | The raw records behind the numbers |

Any date range, language filter, count by click / message day or by trial day, CSV download.

## Try it (5 minutes)

Needs Python 3.12+ and Postgres 14+.

```bash
git clone https://github.com/lokal-app/riya-dashboards.git && cd riya-dashboards
createdb riya_dash_demo
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # set ADMIN_TOKEN and ADMIN_PASSWORD to anything
.venv/bin/python scripts/seed_demo.py
.venv/bin/uvicorn app.main:app --port 8097
```

Open http://localhost:8097 and log in with your `ADMIN_PASSWORD`. Older days fill in during the first 2 minutes. If Postgres says `role does not exist`, put your user in `DATABASE_URL` (`postgresql://you@localhost:5432/riya_dash_demo`).

## Use it for your product

1. Edit [product.toml](product.toml): name, colour, currency, languages (or cities, plans).
2. Bring your data in, one of three ways: CSV files, your own database writes, or live Meta and Google Sheet sync.
3. Restart.

Full steps: **[Connect your product](docs/CONNECT_YOUR_PRODUCT.md)** · How numbers are counted: [How it works](docs/HOW_IT_WORKS.md)

## Files

| File | What |
|---|---|
| `product.toml` | Names, languages, colours, message types |
| `app/analytics.py` | Dashboard: counting rules, background jobs, API |
| `app/static/analytics.html` | The page: plain JavaScript and ECharts (Apache 2.0, included) |
| `app/admin.py` | Login, live chats, templates, segments |
| `app/admin_ads.py` | Ad numbers per day and language |
| `app/ad_sync.py` | Meta Marketing API → spend tables |
| `app/segments.py` | Google Sheet of app users → trials and subscriptions |
| `scripts/import_csv.py` | Load your own CSV files |
| `sql/schema.sql` | All tables |
| `app/whatsapp.py`, `app/stt.py` | Stubs: nothing is ever sent |

Stack: FastAPI, asyncpg, Postgres. No build step.
