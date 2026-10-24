-- 008: AI egress log (docs/2026-10-24-eli-ai-privacy-gateway.md §5.6)
--
-- One row per model request: which member, from where, and which CATEGORIES
-- of their data went out (free text, photo, audio, tool names). Never the
-- content, the prompt or the reply.
--
-- This is how the privacy policy's §10 "accounting of disclosures" is answered:
-- what kinds of a member's data reached an AI service, and when.
--
-- Written by app/services/ai_gateway.py only when AI_EGRESS_LOG=1, so this
-- migration can land before the flag is turned on. Service role only.

create table if not exists public.ai_egress_log (
  id            bigint generated always as identity primary key,
  user_id       uuid not null references auth.users(id) on delete cascade,
  at            timestamptz not null default now(),
  surface       text not null,            -- imessage | app | chat | reminder | summary
  model         text not null,
  categories    text[] not null default '{}',
  tools         text[] not null default '{}',
  media_kinds   text[] not null default '{}',
  tripwire_hits integer not null default 0
);

create index if not exists ai_egress_log_user_at on public.ai_egress_log (user_id, at desc);

alter table public.ai_egress_log enable row level security;
-- No policies: members cannot read or write it directly; requests go through us.
revoke all on public.ai_egress_log from anon, authenticated;
