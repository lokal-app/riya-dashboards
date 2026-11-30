# Build your own

1. **Tables first.** Run `sql/schema.sql`. Keep one stable key (phone, digits only) in every table so sources join.
2. **Save events as they happen.** Inbound and outbound messages, template status, and the first ad click (`messages[].referral` in the WhatsApp webhook). These cannot be rebuilt later.
3. **Ad spend.** Meta system-user token with `ads_read`, then `ad_sync.py`: daily and hourly, upsert on `(day|hour, campaign_id)`. Re-read yesterday too, Meta corrects it.
4. **Outcomes.** Bring trials and subscriptions in by phone (`segments.py` reads a Sheet; a database or BigQuery works the same). Check the header on each run so a moved column fails loudly.
5. **Write the counting rules down** before any SQL: which day a trial counts on, who gets credit, for how long. Most dashboard bugs are unclear rules.
6. **One API per page**: copy `admin_ads.py`. It takes `from`, `to`, `lang` and returns totals, day rows and freshness.
7. **Use IST midnight-to-midnight everywhere.** Never mix it with "last 24 hours".
8. **Heavy numbers in the background**, saved in a table, read by the page. Best shape: one row per day, so any range is a sum. Unique people do not add up across days; count them separately.
9. **Show freshness.** Say up to what time the data is complete, and cut spend at that time.
10. **Page.** One HTML string, `fetch` the API, draw with template literals. Handle non-200 answers, and ignore an answer whose filter is no longer selected.

## Going live

Set the optional values in `.env.example`. Keep secrets in the environment, never in git. Replace the two stubs only if you need chat replies and media. The live chats page shows personal data, so put it behind company login.
