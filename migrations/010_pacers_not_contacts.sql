-- 010 (was xc65): pacers are never people Eli talks about, 2026-11-03.
--
-- fn_challenge_people is Eli's list of the people a member shares a challenge
-- with: the "who is @x to you?" ask, pokes, "how is my wife doing". Pacers were
-- left out of runs but not out of club challenges, so a member in Same Team,
-- Different Moves was asked who @emma_j (a pacer) is to them. Now both branches
-- skip seed_pacers, and 'members' counts real people only, so a challenge with
-- no other real member asks about no one. Pacers still show on boards (xc45).

CREATE OR REPLACE FUNCTION public.fn_challenge_people(p_viewer uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
  WITH mine AS (
    SELECT g.id, g.title, 'club'::text AS kind, NULL::text AS grp
    FROM club_goal_progress p
    JOIN club_goals g ON g.id = p.goal_id AND g.challenge_status = 'active'
                     AND (g.club_id IS NULL OR public.fn_clubs_enabled())
    WHERE p.user_id = p_viewer AND p.participant_status IN ('enrolled', 'active')
    UNION ALL
    SELECT r.id, b.name, 'run', CASE WHEN r.kind = 'private' THEN 'private' ELSE 'public' END
    FROM run_members m
    JOIN blueprint_runs r ON r.id = m.run_id AND r.status = 'live'
                         AND public.fn_local_date_of(now(), p_viewer) BETWEEN r.starts_on AND r.ends_on
    JOIN challenge_blueprints b ON b.id = r.blueprint_id
    WHERE m.user_id = p_viewer
  ),
  members AS (
    SELECT m.id AS goal_id, p.user_id,
           EXISTS (SELECT 1 FROM challenge_live l
                    WHERE l.goal_id = m.id AND l.user_id = p.user_id AND l.hit
                      AND l.day = (now() AT TIME ZONE public.fn_user_tz(p.user_id))::date) AS done_today
    FROM mine m
    JOIN club_goal_progress p ON p.goal_id = m.id AND p.participant_status IN ('enrolled', 'active')
                              AND p.user_id <> p_viewer
    WHERE m.kind = 'club'
      AND NOT EXISTS (SELECT 1 FROM seed_pacers sp WHERE sp.user_id = p.user_id) -- xc65
    UNION ALL
    SELECT m.id, rm.user_id,
           coalesce((SELECT d.counts FROM run_day_results d
                      WHERE d.run_id = m.id AND d.user_id = rm.user_id
                        AND d.day = (now() AT TIME ZONE public.fn_user_tz(rm.user_id))::date), false)
    FROM mine m
    JOIN run_members rm ON rm.run_id = m.id AND rm.user_id <> p_viewer
    WHERE m.kind = 'run'
      AND NOT EXISTS (SELECT 1 FROM seed_pacers sp WHERE sp.user_id = rm.user_id)
  ),
  people AS (
    SELECT x.goal_id, x.user_id, x.done_today,
           NULLIF(up.username, '') AS username,
           c.nickname, c.relationship, c.relationship_other, c.declined, c.asked_at
    FROM members x
    LEFT JOIN user_profiles up ON up.user_id = x.user_id::text
    LEFT JOIN member_contacts c ON c.owner_id = p_viewer AND c.subject_id = x.user_id
  )
  SELECT COALESCE(jsonb_agg(jsonb_build_object(
           'id', m.id, 'title', m.title, 'kind', m.kind, 'group', m.grp,
           'members', 1 + (SELECT count(*) FROM people x WHERE x.goal_id = m.id),
           'people', (SELECT COALESCE(jsonb_agg(jsonb_build_object(
                         'user_id', x.user_id, 'username', x.username,
                         'nickname', x.nickname, 'relationship', x.relationship,
                         'relationship_other', x.relationship_other,
                         'declined', x.declined, 'asked_at', x.asked_at,
                         'done_today', x.done_today) ORDER BY x.username), '[]'::jsonb)
                      FROM (SELECT * FROM people x WHERE x.goal_id = m.id LIMIT 40) x)
         ) ORDER BY m.title), '[]'::jsonb)
  FROM mine m;
$function$;
