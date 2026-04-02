-- Add session_summary column to imessage_sessions
-- Run in Supabase SQL editor if table already exists from migration 001

ALTER TABLE imessage_sessions
  ADD COLUMN IF NOT EXISTS session_summary TEXT DEFAULT '';
