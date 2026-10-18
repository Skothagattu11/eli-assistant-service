-- 006: Ask Eli about a scan.
--
-- From a scan result the member opens a chat with Eli about that product. Eli
-- answers with the product, the member's last 15 scans, their goals and
-- challenges, and short summaries of their earlier Eli chats, so context
-- carries from one chat to the next.
--
--   user_scans          one row per scan, written by the app next to the
--                       BigQuery scan event (which keeps no reasons and has no
--                       cheap per-user read).
--   eli_conversations   one per "Ask Eli" from a scan: the product snapshot it
--                       was opened with, and a running summary for memory.
--   eli_messages        the turns. The daily limit counts the member's own
--                       turns since local midnight.
--
-- RLS: members read and write their own scans and read their own
-- conversations. Conversations and messages are written by the messaging
-- service with the service key (it enforces consent and the daily limit), so
-- members cannot insert turns around the limit.

CREATE TABLE IF NOT EXISTS public.user_scans (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id      uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  domain       text NOT NULL DEFAULT 'food' CHECK (domain IN ('food', 'personal_care')),
  barcode      text,
  name         text,
  brand        text,
  verdict      text,
  score        numeric,
  top_reasons  jsonb NOT NULL DEFAULT '[]'::jsonb,   -- [{kind, text, detail}], at most 6
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS user_scans_user_recent ON public.user_scans (user_id, created_at DESC);

ALTER TABLE public.user_scans ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "own scans read" ON public.user_scans;
CREATE POLICY "own scans read" ON public.user_scans
  FOR SELECT TO authenticated USING (user_id = auth.uid());
DROP POLICY IF EXISTS "own scans insert" ON public.user_scans;
CREATE POLICY "own scans insert" ON public.user_scans
  FOR INSERT TO authenticated WITH CHECK (user_id = auth.uid());

CREATE TABLE IF NOT EXISTS public.eli_conversations (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id           uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  domain            text NOT NULL DEFAULT 'food',
  product_key       text,                       -- barcode, when there is one
  product_name      text,
  product_snapshot  jsonb NOT NULL DEFAULT '{}'::jsonb,
  summary           text,                       -- running memory, updated each turn
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS eli_conversations_user_recent ON public.eli_conversations (user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS public.eli_messages (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  conversation_id  uuid NOT NULL REFERENCES public.eli_conversations(id) ON DELETE CASCADE,
  user_id          uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  role             text NOT NULL CHECK (role IN ('user', 'assistant')),
  content          text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS eli_messages_conversation ON public.eli_messages (conversation_id, created_at);
CREATE INDEX IF NOT EXISTS eli_messages_user_day ON public.eli_messages (user_id, created_at) WHERE role = 'user';

ALTER TABLE public.eli_conversations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.eli_messages ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "own eli conversations read" ON public.eli_conversations;
CREATE POLICY "own eli conversations read" ON public.eli_conversations
  FOR SELECT TO authenticated USING (user_id = auth.uid());
DROP POLICY IF EXISTS "own eli messages read" ON public.eli_messages;
CREATE POLICY "own eli messages read" ON public.eli_messages
  FOR SELECT TO authenticated USING (user_id = auth.uid());
