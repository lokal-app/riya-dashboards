# How it works

```mermaid
flowchart LR
  WA[WhatsApp webhook] --> M[(users, messages, template_sends)]
  Meta[Meta Marketing API] -- 10 min --> S[(ad_spend_daily / hourly)]
  Sheet[App users sheet] -- scheduled sync --> G[(user_segments)]
  M & S & G --> W[warm_loop] --> C[(dash_cache)] --> A["/admin"]
  M & S & G -- 60 s memo --> B["/admin/ads"]
  Bill[Meta pricing_analytics] --> W
```

## Where each number comes from

| Number | Source |
|---|---|
| Ad spend, clicks | `ad_spend_daily`, `ad_spend_hourly` |
| Leads | `users.ctwa_first_at`: time of the learner's first ad click, from the webhook's `referral` |
| Logins, trials, subscriptions | `user_segments` (`signup_date`, `trial_start`, `sub_start`), joined on phone |
| Templates | `template_sends` (status and `replied_at` come from webhooks) |
| Meta bill | Graph `pricing_analytics` |

## Counting rules

**Acquisition (ads).** A lead counts on the day of the first ad click. A login or trial counts on its own day, and only after that click. Paid: `/admin` uses the payment day; `/admin/ads` uses the lead's click day (cohort) and shows ₹/paid only once a day is 6 days old.

**Retargeting.** Anyone with no ad click. A trial counts on the **trial day**, after the learner's first chat with Riya. It is not linked to a particular message.

**"Cost per trial" card.** Different rule: the trial must come after the first template in the period and within 7 days of the last one.

**T2S (trial → subscription).** Only trials that started 4+ days ago, so the 3-day trial has ended.

**Like-for-like cut.** The sheet runs behind live spend. Spend and leads are therefore cut at the newest trial's time, so ₹/trial compares the same window. Live spend is shown separately.

## Why it is fast

- The main page reads a lot of rows, so a request never computes it. `warm_loop()` refreshes 1/3/7/10 days every ~3 minutes and 30 days every 5th round, into `dash_cache`. All pods read that.
- `_live_patch()` recomputes the cheap, fresh parts per request (60 s memo).
- Slow queries use their own small pool, so they cannot block normal requests.
- `/admin/ads` reads only ad leads (thousands of rows) and counts in Python.
- In production one pod runs the background jobs, chosen by a Postgres advisory lock. This repo runs them in the single local process.

## Login

Password → HTTP-only cookie holding an HMAC, never the password. Every API calls `_guard()`. Optional company login in `app/sso.py`.

## Known issues

1. **No date picker** on `/admin` (only `/admin/ads` has one).
2. **`All` is not computed**: an all-time query once took the server down, so days > 10 without a saved copy return 503. The page does not handle that and keeps showing the previous period. 30 days + a language has the same problem.
3. **"Today" means two things**: midnight IST for acquisition, the last 24 hours for retargeting. `_live_patch` also counts leads over the last 24 hours, so "Data freshness" leads and ₹/lead do not match "Came on WhatsApp".
4. **Retargeting trials are not tied to a message.** Organic trials are included; people who got a template but never replied are not.
5. **₹/trial under "Took the trial"** is divided by the "Cost per trial" card's trials, which is a different count.
6. A retargeted learner who **later clicks an ad** loses the earlier retargeting trial from both sections.
7. A slow answer for an earlier filter can overwrite a newer one.
