# How it works

```mermaid
flowchart LR
  WA[Messages and ad clicks] --> M[(users, messages, template_sends)]
  Meta[Ad spend] --> S[(ad_spend_daily / hourly)]
  App[Signups, trials, payments] --> G[(user_segments)]
  Bill[Message bill] --> B[(an_meta)]
  M & G --> J[analytics.loop, every 10 min] --> T[(an_touch, an_trial)]
  S & T & B & G --> API[/admin/api/analytics/] --> P[Page]
```

## Counting rules

**Every trial has one owner**, checked in this order:

1. **Ads**: the trial came within 7 days of the first ad click.
2. **Retargeting**: a delivered template or reminder reached them in the 7 days before the trial. The last one gets the credit.
3. **Ads (late)**: they came from an ad earlier and nothing else reached them.
4. **Organic**: they had chatted before, nothing in the last 7 days.

**Which day.** Ads: the click day. Retargeting: the message day. “Count by trial day” switches to the day of the trial.

| | Ads | Retargeting |
|---|---|---|
| D0 | same day as the click | within 24 hours of the message |
| D3 | within 3 days | within 3 days |
| D7 | within 7 days | within 7 days |

**CAC card** = spend of the range ÷ trials of the range. “Completed days only” uses just the days whose window has ended. A chart line stops where its window is not complete.

**Same-time cut.** Trial data often runs behind spend. Spend and leads stop at the newest trial, so both cover the same time. Live spend is shown apart.

**Login** = first time in the app after the ad. People who were in the app before the ad are not in logins; they have their own box at the bottom of Acquisition, and their trials count.

**Cost per install** is an estimate: logins ÷ `install_to_login`.

**Trial to paid** uses only trials old enough to have ended (`trial_ends_days`).

**Unique people.** Someone messaged on 3 days is in each day's row, but once in the total.

**Retargeting cost** is the whole message bill of each day. It has no language, so each day is shared by that day's messages per language.

## Why it is fast

Heavy reads run in the background, two hours of data at a time, into small tables (`an_touch`, `an_trial`). Requests read only those. Days older than 2 are built once for messages; trials are rebuilt for 14 days.

## Login

Password → HTTP-only cookie holding an HMAC, never the password. Every API checks it.

## Limits

- Days are IST days.
- Cost per install is not measured.
- The first ad click owns a lead; later clicks do not move it.
