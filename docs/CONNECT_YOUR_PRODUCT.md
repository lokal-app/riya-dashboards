# Connect your product

## 1. Make it yours

Edit `product.toml`. The keys under `[languages]` must be the values in your data (1 to 5 letters or digits). They can be any split: languages, cities, plans. Put your icon at `app/static/riya_icon.png` and `riya_icon_32.png`. Use `PRODUCT_FILE=/path/other.toml` to run two products from one copy.

`[[touch]]` lists your retargeting messages: `match` is the start of `messages.variant` (a regular expression), `label` is what the page shows (24 characters at most).

## 2. Bring your data in

Every file and table uses **one id per person** (phone, user id). It must be the same everywhere, or the numbers will not join.

### Option A: CSV files (easiest)

```bash
createdb my_dash                                         # then set DATABASE_URL in .env
.venv/bin/python scripts/import_csv.py my_export --check  # only checks the files
.venv/bin/python scripts/import_csv.py my_export
```

Copy the layout of [examples/csv](../examples/csv). The example dates are from November 2026, so click **All** to see them.

| File | Columns (bold = required) |
|---|---|
| `people.csv` | **id**, name, language, first_seen, ad_click_at, ad_campaign |
| `messages.csv` | **id**, **direction** (in / out), **sent_at**, text, kind, status, message_id |
| `sends.csv` | **id**, **campaign**, **sent_at**, template, status, replied_at |
| `outcomes.csv` | **id**, signup_at, trial_at, paid_at, cancelled_at, language |
| `ad_spend.csv` | **date**, **campaign**, **spend**, hour, language, impressions, clicks |
| `message_bill.csv` | **date**, templates_cost, replies_cost, messages |

- Only `people.csv` is required. A missing file just leaves its numbers at 0.
- Times without an offset are IST. All days are IST days.
- A wrong column or value stops the whole import and names the line. Nothing is half loaded.
- Run it every night with cron. Running it again updates rows, it does not duplicate them.
- `messages.csv` `kind` is matched with `[[touch]]`. `sends.csv` counts as retargeting on its own.
- One person can have one row per `campaign` in `sends.csv`, so give each push its own campaign name.
- `ad_spend.csv` without `hour` counts the whole day from 00:00.

### Option B: your app writes to the database

Run `sql/schema.sql` in your database and write these as things happen:

| When | Write |
|---|---|
| First contact | `users` (phone, name, language, created_at, last_active_at, `stage='practice'` once they talk) |
| First ad click | `users.ctwa_first_at`, `ctwa_last_at`, `ctwa_ad_id`, `ctwa_language` |
| Message in or out | `messages` (user_id, wa_message_id, direction, content_type, text_content, variant, status, created_at) |
| Template or push | `template_sends` (phone, template, campaign, status, sent_at), later `replied_at` |
| Signup, trial, payment | `user_segments` (phone, segment, signup_date, trial_start, trial_end, sub_start) |
| Spend | `ad_spend_daily`, `ad_spend_hourly`, plus one `ctwa_ads` row per campaign with its language |
| Message bill | `an_meta` (day, cost_inr, volume, utility_inr, service_inr) |

`segment` is one of `login_no_trial`, `trial_active`, `trial_expired`, `trial_cancelled`, `subscribed`, `sub_cancelled`. Never write to `an_touch`, `an_trial` or `dash_cache`: the app fills them.

### Option C: live Meta and Google Sheet

Fill the optional part of `.env`:

| Value | Gives |
|---|---|
| `ADS_ACCESS_TOKEN`, `ADS_ACCOUNT_ID` | Ad spend every 10 minutes. Set `[meta_ads]` in product.toml |
| `WA_ACCESS_TOKEN`, `WA_MESSAGING_ACCOUNT_ID` | Daily WhatsApp bill, templates and replies apart |
| `SEGMENT_SHEET_ID`, `GOOGLE_APPLICATION_CREDENTIALS`, `SEGMENT_SYNC_MINUTES=60` | Trials and subscriptions from a Sheet. Columns are listed at the top of `app/segments.py` |

Options mix: for example CSV outcomes with live ad spend.

## 3. Put it inside your own app

- **As a page:** run it as its own service and link to it. `/` and `/admin` show the same page.
- **Inside a FastAPI app:** include the routers of `admin`, `admin_ads` and `analytics`, and start the jobs as `app/main.py` does (`db.connect()`, `analytics.set_first()`, `analytics.loop`).
- **Only the numbers:** `GET /admin/api/analytics?from=2026-11-01&to=2026-11-30` returns JSON. It needs the login cookie.
- **More than one server copy:** run the background jobs in one copy only (a Postgres advisory lock works well).

## 4. Before you go live

- Keep tokens and passwords in the environment, never in git. `.env` and `*.json` are ignored.
- Live chats show personal data. Use HTTPS and put the page behind your company login (`app/sso.py` supports Pomerium).
- Open `/admin/api/health` after a day and check that the last sync is recent.

## Problems

| You see | Do |
|---|---|
| Numbers are 0 | Check the date range; click All |
| Login page keeps coming back | Set both `ADMIN_TOKEN` and `ADMIN_PASSWORD`, restart |
| “Older days are still loading” | Wait; it goes when every day is built |
| Trials but no D7 CAC line | A day shows D7 only after 7 full days of trial data |
| Today’s spend looks low | Spend stops at the newest trial so both cover the same time. Live spend is in the card |
| Retargeting is empty | `sends.csv` has no rows, or no `[[touch]]` matches `kind` |
| Language is “not in product.toml” | Add the key under `[languages]` |
