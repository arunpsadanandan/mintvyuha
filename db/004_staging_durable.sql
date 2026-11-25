-- Make staging crash-safe (FSD DAT-013).
-- Staging tables were UNLOGGED: fast to load, but PostgreSQL empties such tables after a
-- crash or power loss. The quality summary is already stored in market.quality_daily,
-- so the raw rows are no longer needed and the tables can be emptied and made durable.
-- Safe to run more than once.

-- 1. Refuse to run if the quality summary is missing: it is the only thing built from staging.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM market.quality_daily LIMIT 1) THEN
        RAISE EXCEPTION 'market.quality_daily is empty: run db/003 before emptying staging';
    END IF;
END $$;

-- 2. Empty the tables (instant, and frees the disk space).
TRUNCATE staging.bars_raw, staging.instruments_raw, staging.calendar_raw;

-- 3. Make them ordinary logged tables. On empty tables this is instant.
ALTER TABLE staging.bars_raw        SET LOGGED;
ALTER TABLE staging.instruments_raw SET LOGGED;
ALTER TABLE staging.calendar_raw    SET LOGGED;

-- 4. Report: 'p' means permanent (logged), 'u' would mean unlogged.
SELECT relname AS staging_table, relpersistence AS kind
FROM pg_class
WHERE relnamespace = 'staging'::regnamespace AND relkind = 'r'
ORDER BY relname;
