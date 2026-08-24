-- ============================================================
-- Scan Analytics — Fraud & Abuse Detection View
-- Project: your-gcp-project
-- Dataset: hos_analytics
-- ============================================================
--
-- Creates a daily-refresh view of users with suspicious scan activity.
-- Run manually in BigQuery console or schedule as a daily scheduled query.
--
-- Flag thresholds (adjust as needed):
--   HIGH_VOLUME      : > 100 scans in a single day
--   BARCODE_REPEAT   : same barcode scanned > 10 times in one day
--   HIGH_NOT_FOUND   : > 50 not_found results in one day (automated probing)
--   NO_ACTION        : > 80% of scans dismissed with no log/add (window shopping bot)
--
-- Usage:
--   Run the CREATE VIEW below once, then query the view daily:
--   SELECT * FROM `your-gcp-project.hos_analytics.flagged_users_daily`
--   WHERE scan_date = CURRENT_DATE()
--   ORDER BY total_scans DESC;
-- ============================================================

CREATE OR REPLACE VIEW `your-gcp-project.hos_analytics.flagged_users_daily` AS

WITH

-- Per-user, per-day, per-barcode repeat counts
barcode_repeats AS (
  SELECT
    user_id,
    DATE(created_at)  AS scan_date,
    barcode,
    COUNT(*)          AS repeat_count
  FROM `your-gcp-project.hos_analytics.scan_events`
  WHERE barcode IS NOT NULL
    AND created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY)
  GROUP BY 1, 2, 3
),

max_barcode_repeat AS (
  SELECT
    user_id,
    scan_date,
    MAX(repeat_count) AS max_single_barcode_repeats
  FROM barcode_repeats
  GROUP BY 1, 2
),

-- Per-user, per-day aggregates
daily_stats AS (
  SELECT
    e.user_id,
    DATE(e.created_at)                              AS scan_date,
    COUNT(*)                                        AS total_scans,
    COUNT(DISTINCT e.barcode)                       AS unique_barcodes,
    COUNTIF(e.action_taken = 'logged')              AS logged_count,
    COUNTIF(e.action_taken = 'added_to_list')       AS added_to_list_count,
    COUNTIF(e.action_taken = 'dismissed')           AS dismissed_count,
    COUNTIF(e.verdict = 'not_found'
            OR e.result_source = 'not_found')       AS not_found_count,
    COUNTIF(e.scan_method = 'barcode')              AS barcode_scan_count,
    COUNTIF(e.scan_method LIKE 'image%')            AS image_scan_count,
    ROUND(
      SAFE_DIVIDE(
        COUNTIF(e.action_taken = 'dismissed'),
        COUNT(*)
      ), 2
    )                                               AS dismiss_rate,
    IFNULL(r.max_single_barcode_repeats, 0)         AS max_barcode_repeats
  FROM `your-gcp-project.hos_analytics.scan_events` e
  LEFT JOIN max_barcode_repeat r
    ON r.user_id = e.user_id AND r.scan_date = DATE(e.created_at)
  WHERE e.created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY)
  GROUP BY e.user_id, DATE(e.created_at), r.max_single_barcode_repeats
)

SELECT
  user_id,
  scan_date,
  total_scans,
  unique_barcodes,
  logged_count,
  added_to_list_count,
  dismissed_count,
  not_found_count,
  barcode_scan_count,
  image_scan_count,
  dismiss_rate,
  max_barcode_repeats,

  -- Primary flag reason (first match wins; worst offence first)
  CASE
    WHEN total_scans > 200              THEN 'EXTREME_VOLUME'
    WHEN total_scans > 100              THEN 'HIGH_VOLUME'
    WHEN max_barcode_repeats > 20       THEN 'BARCODE_SPAM'
    WHEN max_barcode_repeats > 10       THEN 'BARCODE_REPEAT'
    WHEN not_found_count > 50           THEN 'HIGH_NOT_FOUND'
    WHEN dismiss_rate > 0.80
      AND total_scans > 20              THEN 'NO_ACTION'
    ELSE 'OK'
  END AS flag_reason,

  -- Convenience: scans that resulted in a useful action
  (logged_count + added_to_list_count) AS productive_scans

FROM daily_stats
WHERE
  -- Only surface flagged users; remove WHERE clause to see all users
  total_scans > 100
  OR max_barcode_repeats > 10
  OR not_found_count > 50
  OR (dismiss_rate > 0.80 AND total_scans > 20)

ORDER BY scan_date DESC, total_scans DESC;


-- ============================================================
-- Convenience queries — run ad hoc in BigQuery console
-- ============================================================

-- Top foods scanned this week (result quality signal)
-- SELECT food_name, brand_name, verdict, COUNT(*) AS scan_count
-- FROM `your-gcp-project.hos_analytics.scan_events`
-- WHERE created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)
--   AND food_name IS NOT NULL
-- GROUP BY 1, 2, 3
-- ORDER BY scan_count DESC
-- LIMIT 50;

-- Source reliability: what % of each source returns a usable verdict?
-- SELECT
--   result_source,
--   COUNT(*) AS total,
--   COUNTIF(verdict NOT IN ('unknown','not_found') AND verdict IS NOT NULL) AS found,
--   ROUND(SAFE_DIVIDE(
--     COUNTIF(verdict NOT IN ('unknown','not_found') AND verdict IS NOT NULL),
--     COUNT(*)
--   ) * 100, 1) AS hit_rate_pct
-- FROM `your-gcp-project.hos_analytics.scan_events`
-- WHERE created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY)
-- GROUP BY 1
-- ORDER BY total DESC;

-- Daily active scanners (usage trend)
-- SELECT DATE(created_at) AS day, COUNT(DISTINCT user_id) AS active_users,
--        COUNT(*) AS total_scans
-- FROM `your-gcp-project.hos_analytics.scan_events`
-- WHERE created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY)
-- GROUP BY 1
-- ORDER BY 1 DESC;
