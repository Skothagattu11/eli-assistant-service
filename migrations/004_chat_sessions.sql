-- Migration 004: Multi-chat sessions with midnight archival
-- Run in Supabase SQL editor
-- Replaces the single-row-per-user imessage_sessions design

-- ── chat_sessions: one row per chat (multiple per user per day) ────────────
CREATE TABLE IF NOT EXISTS chat_sessions (
    chat_id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         TEXT NOT NULL REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    title           TEXT,                           -- auto-set from first user message
    history         JSONB NOT NULL DEFAULT '[]',    -- full message array, no hard cap
    session_summary TEXT NOT NULL DEFAULT '',       -- running summary rebuilt every 4 exchanges
    last_context    JSONB,
    pending_relay   BOOLEAN NOT NULL DEFAULT false,
    pending_message TEXT,
    is_active       BOOLEAN NOT NULL DEFAULT true,  -- false once archived
    expires_at      TIMESTAMPTZ NOT NULL,           -- tonight midnight in user's local tz
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chat_sessions_user_active
    ON chat_sessions(user_id, is_active, expires_at DESC);

CREATE INDEX IF NOT EXISTS idx_chat_sessions_expires
    ON chat_sessions(expires_at)
    WHERE is_active = true;

-- ── chat_history: compressed archive written at midnight ──────────────────
CREATE TABLE IF NOT EXISTS chat_history (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         TEXT NOT NULL REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    chat_id         UUID NOT NULL,                  -- original chat_sessions.chat_id
    date            DATE NOT NULL,                  -- date the session started
    title           TEXT,                           -- first user message excerpt
    summary         TEXT,                           -- LLM-compressed 3-5 sentence summary
    full_transcript JSONB NOT NULL DEFAULT '[]',    -- complete frozen message array
    message_count   INTEGER NOT NULL DEFAULT 0,
    archived_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chat_history_user_date
    ON chat_history(user_id, date DESC);

CREATE INDEX IF NOT EXISTS idx_chat_history_chat_id
    ON chat_history(chat_id);

-- ── Keep old imessage_sessions for backward compat with reminder_scheduler ─
-- (reminder_scheduler uses pending_relay/pending_message stored there)
-- We'll migrate those fields to chat_sessions and drop the old table later.
-- For now, imessage_sessions can remain but stop being the primary session store.
