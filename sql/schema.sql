-- Riya WhatsApp English Tutor — schema (PRD §7, plus MVP hardening)
-- Idempotent: safe to run on every boot.

CREATE TABLE IF NOT EXISTS users (
    id              SERIAL PRIMARY KEY,
    phone           VARCHAR(20) UNIQUE NOT NULL,   -- E.164, no '+'
    name            VARCHAR(100),
    language        VARCHAR(10) NOT NULL DEFAULT 'hi',  -- learner's L: hi (Hinglish) for now
    current_lesson  INTEGER DEFAULT 1,
    total_lessons   INTEGER DEFAULT 0,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    last_active_at  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS lesson_sessions (
    id              SERIAL PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    lesson_number   INTEGER NOT NULL,
    status          VARCHAR(20) NOT NULL DEFAULT 'idle',
                    -- idle | waiting | active | completed
    message_count   INTEGER NOT NULL DEFAULT 0,
    weak_points     TEXT,            -- running notes for prompt Layer 3
    post_cap_ack_sent BOOLEAN NOT NULL DEFAULT FALSE,  -- the single 'kal milte hain' after the cap
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- One live (non-completed) session per user: the cap is meaningless otherwise.
CREATE UNIQUE INDEX IF NOT EXISTS lesson_sessions_one_open_per_user
    ON lesson_sessions (user_id)
    WHERE status <> 'completed';

CREATE TABLE IF NOT EXISTS messages (
    id              SERIAL PRIMARY KEY,
    session_id      INTEGER REFERENCES lesson_sessions(id) ON DELETE CASCADE,
    user_id         INTEGER REFERENCES users(id) ON DELETE CASCADE,
    wa_message_id   VARCHAR(128),    -- Meta's wamid, for webhook de-duplication
    direction       VARCHAR(10) NOT NULL,   -- inbound | outbound
    content_type    VARCHAR(10) NOT NULL,   -- text | audio
    text_content    TEXT,
    audio_url       TEXT,
    transcript      TEXT,
    counted         BOOLEAN NOT NULL DEFAULT TRUE,  -- false = didn't hit the 10-cap (e.g. STT failure)
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- Meta retries webhooks aggressively; this is what makes delivery idempotent.
CREATE UNIQUE INDEX IF NOT EXISTS messages_wamid_uniq
    ON messages (wa_message_id) WHERE wa_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_session_idx ON messages (session_id, id);

CREATE TABLE IF NOT EXISTS tts_cache (
    hash            VARCHAR(64) PRIMARY KEY,
    text_content    TEXT NOT NULL,
    audio_url       TEXT NOT NULL,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- Added after initial cut; keeps existing databases in step.
ALTER TABLE lesson_sessions
    ADD COLUMN IF NOT EXISTS post_cap_ack_sent BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS language VARCHAR(10) NOT NULL DEFAULT 'hi';

-- Learner segments, mirrored hourly from a cumulative BigQuery → Sheet export
-- (one row per phone, never deleted upstream; see app/segments.py).
CREATE TABLE IF NOT EXISTS user_segments (
    phone               VARCHAR(20) PRIMARY KEY,   -- E.164 without '+', same key as users.phone
    app_user_id         BIGINT,
    name                VARCHAR(100),
    app_language        VARCHAR(10),               -- hi | ta | te | kn | en
    segment             VARCHAR(30) NOT NULL,      -- subscribed | trial_active | sub_cancelled |
                                                   -- trial_cancelled | trial_expired | login_no_trial
    segment_since       TIMESTAMPTZ,
    signup_date         TIMESTAMPTZ,
    last_active         TIMESTAMPTZ,
    plan                VARCHAR(80),
    trial_start         TIMESTAMPTZ,
    trial_end           TIMESTAMPTZ,
    sub_start           TIMESTAMPTZ,
    sub_end             TIMESTAMPTZ,
    cancel_date         TIMESTAMPTZ,
    sheet_updated_at    TIMESTAMPTZ,               -- the sheet's updated_at; drives incremental sync
    first_seen_in_sheet TIMESTAMPTZ,
    synced_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS user_segments_segment_idx ON user_segments (segment, app_language);

CREATE TABLE IF NOT EXISTS segment_sync_runs (
    id                   SERIAL PRIMARY KEY,
    started_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at          TIMESTAMPTZ,
    status               VARCHAR(20) NOT NULL DEFAULT 'running',  -- running | ok | error
    full_load            BOOLEAN NOT NULL DEFAULT FALSE,
    rows_seen            INTEGER NOT NULL DEFAULT 0,
    rows_upserted        INTEGER NOT NULL DEFAULT 0,
    sheet_max_updated_at TIMESTAMPTZ,
    error                TEXT
);

-- Delivery receipts (Meta status webhooks) on outbound messages.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS status VARCHAR(12);
ALTER TABLE messages ADD COLUMN IF NOT EXISTS status_at TIMESTAMPTZ;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS error_text TEXT;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS sent_by VARCHAR(16);      -- NULL = Riya, 'admin' = typed on the dashboard
ALTER TABLE users ADD COLUMN IF NOT EXISTS admin_seen_at TIMESTAMPTZ;  -- dashboard unread marker
-- How we know users.language (app/language.py): sheet | detected | asked |
-- asking (question sent, no answer yet) | legacy (chatting before this existed)
-- | NULL (unknown: Riya asks on the next message).
ALTER TABLE users ADD COLUMN IF NOT EXISTS language_source VARCHAR(16);
ALTER TABLE users ADD COLUMN IF NOT EXISTS cap_notice_at TIMESTAMPTZ;  -- last 'aaj itna hi' line (daily cap)
ALTER TABLE users ADD COLUMN IF NOT EXISTS learning_goal VARCHAR(160); -- why they want English (template tap / chat) + their detail
ALTER TABLE users ALTER COLUMN learning_goal TYPE VARCHAR(160);
ALTER TABLE users ADD COLUMN IF NOT EXISTS stage VARCHAR(16);          -- app/flow.py: goal_ask | goal_detail | consent | practice | pitch | gated
ALTER TABLE users ADD COLUMN IF NOT EXISTS taught_lines INTEGER NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN IF NOT EXISTS pitched_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN IF NOT EXISTS nudge_count INTEGER NOT NULL DEFAULT 0;  -- 'kahan chale gaye' reminders sent since their last message
ALTER TABLE users ADD COLUMN IF NOT EXISTS nudge_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN IF NOT EXISTS blocked BOOLEAN NOT NULL DEFAULT FALSE;  -- blocked on WhatsApp too: never reply, never show
UPDATE users SET stage='practice' WHERE stage IS NULL AND EXISTS (SELECT 1 FROM messages m WHERE m.user_id=users.id AND m.direction='outbound' AND m.counted);
UPDATE users SET language_source = 'legacy'
 WHERE language_source IS NULL
   AND EXISTS (SELECT 1 FROM messages m WHERE m.user_id = users.id AND m.direction = 'outbound');

-- Business-initiated template sends (sequencer, daily lesson, win-back).
CREATE TABLE IF NOT EXISTS template_sends (
    id              SERIAL PRIMARY KEY,
    phone           VARCHAR(20) NOT NULL,
    template        VARCHAR(100) NOT NULL,
    category        VARCHAR(20),               -- utility | marketing | authentication
    campaign        VARCHAR(60),               -- e.g. login_welcome, trial_started
    wa_message_id   VARCHAR(128),
    status          VARCHAR(12) NOT NULL DEFAULT 'queued',  -- queued | sent | delivered | read | failed
    error_text      TEXT,
    scheduled_for   TIMESTAMPTZ,
    sent_at         TIMESTAMPTZ,
    status_at       TIMESTAMPTZ,
    replied_at      TIMESTAMPTZ,               -- first inbound after the send
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS template_sends_phone_idx ON template_sends (phone, id);
CREATE UNIQUE INDEX IF NOT EXISTS template_sends_wamid_uniq
    ON template_sends (wa_message_id) WHERE wa_message_id IS NOT NULL;

-- Opt-out (STOP) and one-shot campaign guard for the sequencer.
ALTER TABLE users ADD COLUMN IF NOT EXISTS opted_out BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS opted_out_at TIMESTAMPTZ;
ALTER TABLE template_sends ADD COLUMN IF NOT EXISTS language VARCHAR(10);
CREATE UNIQUE INDEX IF NOT EXISTS template_sends_one_shot_uniq
    ON template_sends (phone, campaign) WHERE campaign <> 'daily_lesson';


-- Dashboard / per-learner lookups (added 16 Nov 2026 after the first 30k-template
-- day: without messages(user_id) every per-learner subquery scanned the table and
-- the admin chat list timed out).
CREATE INDEX IF NOT EXISTS messages_user_id_idx              ON messages (user_id, id);
CREATE INDEX IF NOT EXISTS messages_created_idx              ON messages (created_at);
CREATE INDEX IF NOT EXISTS messages_dir_created_idx          ON messages (direction, created_at);
CREATE INDEX IF NOT EXISTS lesson_sessions_user_idx          ON lesson_sessions (user_id, id);
CREATE INDEX IF NOT EXISTS template_sends_sent_at_idx        ON template_sends (sent_at);
CREATE INDEX IF NOT EXISTS template_sends_created_idx        ON template_sends (created_at);
CREATE INDEX IF NOT EXISTS template_sends_campaign_status_idx ON template_sends (campaign, status);
CREATE INDEX IF NOT EXISTS template_sends_replied_idx        ON template_sends (replied_at) WHERE replied_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS users_created_idx                 ON users (created_at);
CREATE INDEX IF NOT EXISTS user_segments_trial_idx           ON user_segments (trial_start);
CREATE INDEX IF NOT EXISTS user_segments_sub_idx             ON user_segments (sub_start);

-- Format experiment tag on Riya's outbound messages (17 Nov 2026):
-- both:<reason> | text | text_only | voice_only | text_fallback | nudge_voice
ALTER TABLE messages ADD COLUMN IF NOT EXISTS variant VARCHAR(24);

-- Click-to-WhatsApp ad attribution (webhook messages[].referral)
ALTER TABLE users ADD COLUMN IF NOT EXISTS ctwa_ad_id VARCHAR(40);
ALTER TABLE users ADD COLUMN IF NOT EXISTS ctwa_first_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN IF NOT EXISTS ctwa_last_ad_id VARCHAR(40);
ALTER TABLE users ADD COLUMN IF NOT EXISTS ctwa_last_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN IF NOT EXISTS ctwa_clid VARCHAR(255);
CREATE INDEX IF NOT EXISTS users_ctwa_idx ON users (ctwa_ad_id) WHERE ctwa_ad_id IS NOT NULL;

-- When Riya sent the first-contact goal list (one per learner)
ALTER TABLE users ADD COLUMN IF NOT EXISTS goal_list_at TIMESTAMPTZ;

-- Daily ad spend per campaign, pushed from Ads Manager numbers (POST /admin/api/ad_spend)
CREATE TABLE IF NOT EXISTS ad_spend_daily (
    day           DATE NOT NULL,
    campaign_id   VARCHAR(40) NOT NULL,
    spend_inr     NUMERIC(12,2) NOT NULL DEFAULT 0,
    impressions   INTEGER NOT NULL DEFAULT 0,
    reach         INTEGER NOT NULL DEFAULT 0,
    clicks        INTEGER NOT NULL DEFAULT 0,
    conversations INTEGER NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (day, campaign_id)
);

-- Hourly ad spend (IST hour start), pushed with the hourly breakdown from Ads Manager
CREATE TABLE IF NOT EXISTS ad_spend_hourly (
    hour          TIMESTAMPTZ NOT NULL,
    campaign_id   VARCHAR(40) NOT NULL,
    spend_inr     NUMERIC(12,2) NOT NULL DEFAULT 0,
    impressions   INTEGER NOT NULL DEFAULT 0,
    clicks        INTEGER NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (hour, campaign_id)
);

-- WhatsApp-button taps (Meta link_click) next to all clicks.
ALTER TABLE ad_spend_daily ADD COLUMN IF NOT EXISTS link_clicks INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ad_spend_hourly ADD COLUMN IF NOT EXISTS link_clicks INTEGER NOT NULL DEFAULT 0;

-- Click-to-WhatsApp ads by language (HI_004, TA_004, TE_004, KA_004 ...): which
-- ad / campaign speaks which language, so a lead from a Tamil ad is greeted in
-- Tamil and every number on the dashboard splits by the ad's language.
CREATE TABLE IF NOT EXISTS ctwa_ads (
    ad_id        VARCHAR(40) PRIMARY KEY,
    campaign_id  VARCHAR(40) NOT NULL,
    adset_id     VARCHAR(40),
    language     VARCHAR(5)  NOT NULL,     -- hi | ta | te | kn
    name         TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ctwa_ads_campaign_idx ON ctwa_ads (campaign_id);
-- The language of the ad that first brought the learner (chat language can change later).
ALTER TABLE users ADD COLUMN IF NOT EXISTS ctwa_language VARCHAR(5);

-- 21 Nov 2026: reminder / push queries look up a learner's last inbound and outbound
CREATE INDEX IF NOT EXISTS messages_user_dir_created_idx ON messages (user_id, direction, created_at);
CREATE INDEX IF NOT EXISTS users_ctwa_first_idx ON users (ctwa_first_at) WHERE ctwa_first_at IS NOT NULL;

-- live chats list orders by this (27 Nov 2026)
CREATE INDEX IF NOT EXISTS users_last_active_idx ON users (last_active_at DESC NULLS LAST);

-- dashboard numbers computed in the background, shared by every pod (27 Nov 2026)
CREATE TABLE IF NOT EXISTS dash_cache (
    key   TEXT PRIMARY KEY,
    data  JSONB NOT NULL,
    at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Home dashboard (app/analytics.py). Small tables, one row per
-- learner and day / per trial / per day, filled in the background.
CREATE TABLE IF NOT EXISTS an_touch (          -- learners reached by retargeting on a day
    day     DATE NOT NULL,
    phone   VARCHAR(20) NOT NULL,
    lang    VARCHAR(5) NOT NULL,
    n       INTEGER NOT NULL,                  -- messages that day
    replied BOOLEAN NOT NULL,
    PRIMARY KEY (day, phone)
);
CREATE TABLE IF NOT EXISTS an_trial (          -- every trial has exactly one owner
    phone    VARCHAR(20) PRIMARY KEY,
    trial_at TIMESTAMPTZ NOT NULL,
    paid     BOOLEAN NOT NULL,
    own      VARCHAR(12) NOT NULL,             -- Ads | Retargeting | Organic
    row_day  DATE NOT NULL,                    -- ad click day / message day / trial day
    lang     VARCHAR(5) NOT NULL,
    kind     VARCHAR(24),                      -- the message that got the credit
    d0 BOOLEAN NOT NULL, d3 BOOLEAN NOT NULL, d7 BOOLEAN NOT NULL,
    replied  BOOLEAN NOT NULL
);
CREATE INDEX IF NOT EXISTS an_trial_row_idx ON an_trial (row_day);
CREATE INDEX IF NOT EXISTS an_trial_at_idx  ON an_trial (trial_at);
CREATE TABLE IF NOT EXISTS an_meta (           -- Meta's message bill per day, INR without GST
    day DATE PRIMARY KEY, cost_inr NUMERIC(12,2) NOT NULL, volume INTEGER NOT NULL
);
ALTER TABLE an_meta ADD COLUMN IF NOT EXISTS utility_inr NUMERIC(12,2) NOT NULL DEFAULT 0;   -- templates
ALTER TABLE an_meta ADD COLUMN IF NOT EXISTS service_inr NUMERIC(12,2) NOT NULL DEFAULT 0;   -- replies and voice notes
