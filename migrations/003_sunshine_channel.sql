-- Migration 003: add channel column to imessage_activations
-- Distinguishes Twilio SMS users from Sunshine Conversations (Apple Messages for Business) users.
-- conversation_sid stores Twilio ConversationSid OR Sunshine conversationId depending on channel.

ALTER TABLE imessage_activations
  ADD COLUMN IF NOT EXISTS channel TEXT NOT NULL DEFAULT 'twilio';

-- Index for fast lookups by conversation_sid (used on every inbound webhook)
CREATE INDEX IF NOT EXISTS idx_imessage_activations_conversation_sid
  ON imessage_activations (conversation_sid);

COMMENT ON COLUMN imessage_activations.channel IS 'twilio | sunshine';
