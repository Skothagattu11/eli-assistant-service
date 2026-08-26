-- Collapse duplicate shopping_lists rows and make new ones impossible.
--
-- shopping_lists was created in 001 without a unique constraint on user_id.
-- cart_handler.handle_cart_check upserts into it with no on_conflict target,
-- so PostgREST resolves the conflict against the primary key `id` -- which the
-- handler never supplies. Every text-message cart check therefore INSERTed a
-- fresh row instead of updating the user's existing one.
--
-- Two things broke downstream in hos-energy-app, which reads the same table:
--   * maybeSingle() threw PGRST116 as soon as a user had two rows, reported to
--     the user as "couldn't save" on every scan;
--   * the scanner's cart badge summed items across all rows, showing 15 for a
--     user whose real list held 7 distinct items.
--
-- The app now folds and de-duplicates on read, so it is correct either way.
-- This removes the cause rather than living with it.

BEGIN;

-- 1. Fold every user's rows into their lowest id. That is the row both the
--    scanner and the list screen already treat as primary (`order by id`,
--    take first), so the surviving row is the one clients already point at.
WITH folded AS (
  SELECT l.user_id,
         -- array_agg(...)[1], not min(): Postgres has no min(uuid) aggregate.
         (array_agg(l.id ORDER BY l.id))[1] AS keep_id,
         max(l.checked_at) AS checked_at,
         coalesce(
           jsonb_agg(DISTINCT e.elem) FILTER (WHERE e.elem IS NOT NULL),
           '[]'::jsonb
         )                 AS items
  FROM shopping_lists l
  LEFT JOIN LATERAL jsonb_array_elements(coalesce(l.items, '[]'::jsonb))
       AS e(elem) ON true
  WHERE l.user_id IS NOT NULL
  GROUP BY l.user_id
)
UPDATE shopping_lists s
SET items      = f.items,
    checked_at = f.checked_at
FROM folded f
WHERE s.id = f.keep_id;

-- 2. Drop the rows whose items were just merged upward.
DELETE FROM shopping_lists s
WHERE s.user_id IS NOT NULL
  AND s.id <> (
    SELECT (array_agg(x.id ORDER BY x.id))[1]
    FROM shopping_lists x WHERE x.user_id = s.user_id
  );

-- 3. The constraint itself. A unique index (not a constraint) because it is
--    what ON CONFLICT needs and it tolerates the NULL user_id rows that 001
--    permits -- Postgres treats NULLs as distinct, so those are unaffected.
CREATE UNIQUE INDEX IF NOT EXISTS shopping_lists_user_id_key
  ON shopping_lists (user_id);

COMMIT;
