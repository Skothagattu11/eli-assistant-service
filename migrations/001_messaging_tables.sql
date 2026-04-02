-- hos-messaging-service tables
-- Run in Supabase SQL editor: Dashboard → SQL Editor → paste → Run
-- Requires user_profiles table to already exist (from personalization API)

CREATE TABLE IF NOT EXISTS imessage_activations (
    user_id               TEXT PRIMARY KEY REFERENCES user_profiles(user_id),
    twilio_identity       TEXT NOT NULL,
    phone_number          TEXT,
    conversation_sid      TEXT UNIQUE,
    amb_opaque_id         TEXT,
    active                BOOLEAN DEFAULT true,
    last_reminder_sent_at TIMESTAMPTZ,
    activated_at          TIMESTAMPTZ DEFAULT now(),
    updated_at            TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS imessage_sessions (
    user_id         TEXT PRIMARY KEY REFERENCES user_profiles(user_id),
    last_context    JSONB,
    history         JSONB DEFAULT '[]'::jsonb,
    pending_relay   BOOLEAN DEFAULT false,
    pending_message TEXT,
    updated_at      TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS expert_relay_sessions (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id             TEXT REFERENCES user_profiles(user_id),
    expert_id           TEXT,
    expert_name         TEXT,
    user_name           TEXT,
    conversation_sid    TEXT,
    sendblue_number     TEXT,
    sendblue_thread_id  TEXT,
    active              BOOLEAN DEFAULT true,
    created_at          TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS meal_logs (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id             TEXT REFERENCES user_profiles(user_id),
    date                DATE NOT NULL,
    logged_at           TIMESTAMPTZ DEFAULT now(),
    raw_text            TEXT,
    items               JSONB,
    estimated_calories  INTEGER DEFAULT 0,
    protein_g           INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS shopping_lists (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     TEXT REFERENCES user_profiles(user_id),
    items       JSONB,
    protocol    TEXT,
    checked_at  TIMESTAMPTZ DEFAULT now()
);

-- Indexes for common lookups
CREATE INDEX IF NOT EXISTS idx_imessage_activations_active       ON imessage_activations(active) WHERE active = true;
CREATE INDEX IF NOT EXISTS idx_imessage_activations_conversation ON imessage_activations(conversation_sid);
CREATE INDEX IF NOT EXISTS idx_expert_relay_sendblue             ON expert_relay_sessions(sendblue_number) WHERE active = true;
CREATE INDEX IF NOT EXISTS idx_meal_logs_user_date               ON meal_logs(user_id, date);
