-- 009: Daily outlooks (app/services/daily_outlook.py)
--
-- One row per member per local day: the readiness and vitals window (30 days,
-- daily values beside their usual) and the day outlook computed from it.
-- Built in the background after the member's morning, so "What's my day
-- outlook?" and follow-ups about trends answer from here instead of waiting
-- 13-35 s on the readiness detail API.
--
-- Numbers only: no reply text and nothing written by a model. Service role
-- only; members never read it directly.

create table if not exists public.daily_outlooks (
  user_id         uuid not null references auth.users(id) on delete cascade,
  local_date      date not null,
  payload         jsonb not null,           -- readiness detail, 30 days
  summary         jsonb not null,           -- trends.week_compare(payload)
  has_last_night  boolean not null default false,
  built_at        timestamptz not null default now(),
  primary key (user_id, local_date)
);

create index if not exists daily_outlooks_local_date on public.daily_outlooks (local_date);

alter table public.daily_outlooks enable row level security;
-- No policies: members cannot read or write it directly; requests go through us.
revoke all on public.daily_outlooks from anon, authenticated;
