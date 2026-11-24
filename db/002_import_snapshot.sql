-- Initial import: copy clean rows from staging into the market tables.
-- Safe to run more than once: rows already present are skipped and reported as duplicates.

-- Part 1: the two small tables ------------------------------------------------
INSERT INTO market.instruments (symbol, name, series, isin, industry)
SELECT symbol, name, series, isin, NULLIF(industry, '')
FROM staging.instruments_raw
ON CONFLICT (symbol) DO NOTHING;

INSERT INTO market.trading_calendar (trade_date, is_trading, holiday_name)
SELECT trade_date::date, is_trading::boolean, holiday_name
FROM staging.calendar_raw
ON CONFLICT (trade_date) DO NOTHING;

-- Part 2: label every raw bar with the reason it would be rejected ------------
-- reject_reason is NULL for a good bar. "ist" is the bar's time on the Indian clock.
CREATE OR REPLACE VIEW staging.bars_classified AS
SELECT b.symbol, b.timeframe, b.ts, b.open, b.high, b.low, b.close, b.volume,
       t.ist,
       CASE
         WHEN i.symbol IS NULL                                   THEN 'unknown_symbol'
         WHEN b.open IS NULL OR b.volume IS NULL
           OR b.open <= 0 OR b.high <= 0 OR b.low <= 0 OR b.close <= 0
           OR b.high < b.low                                     THEN 'invalid'
         WHEN b.is_complete IS FALSE                             THEN 'incomplete'
         -- intraday bars on a weekend are not real sessions
         WHEN b.timeframe <> '1D' AND EXTRACT(isodow FROM t.ist) > 5   THEN 'bad_time'
         -- hourly bars start at 09:15, 10:15 ... 15:15
         WHEN b.timeframe = '1H'  AND NOT (EXTRACT(minute FROM t.ist) = 15
              AND t.ist::time BETWEEN '09:15' AND '15:15')       THEN 'bad_time'
         -- 15-minute bars: 09:15 ... 15:15
         WHEN b.timeframe = '15M' AND NOT (EXTRACT(minute FROM t.ist) IN (0, 15, 30, 45)
              AND t.ist::time >= '09:15' AND t.ist::time < '15:30')    THEN 'bad_time'
         -- 5-minute bars: 09:15 ... 15:25
         WHEN b.timeframe = '5M'  AND NOT (EXTRACT(minute FROM t.ist)::int % 5 = 0
              AND t.ist::time >= '09:15' AND t.ist::time < '15:30')    THEN 'bad_time'
       END AS reject_reason
FROM staging.bars_raw b
LEFT JOIN market.instruments i ON i.symbol = b.symbol
CROSS JOIN LATERAL (SELECT b.ts AT TIME ZONE 'Asia/Kolkata' AS ist) t;

-- Part 3: load one timeframe and record the counts in market.load_runs --------
CREATE OR REPLACE FUNCTION staging.load_bars(p_timeframe text, p_target regclass)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    v_run    bigint;
    v_loaded bigint;
    c        record;
BEGIN
    -- 1. open the audit row
    INSERT INTO market.load_runs (source, timeframe)
    VALUES ('snapshot/bars_' || p_timeframe || '.csv.gz', p_timeframe)
    RETURNING run_id INTO v_run;

    -- 2. count raw rows by reject reason
    SELECT count(*)                                                 AS rows_read,
           count(*) FILTER (WHERE reject_reason IS NULL)            AS ok,
           count(*) FILTER (WHERE reject_reason = 'bad_time')       AS bad_time,
           count(*) FILTER (WHERE reject_reason = 'invalid')        AS invalid,
           count(*) FILTER (WHERE reject_reason = 'unknown_symbol') AS unknown_symbol,
           count(*) FILTER (WHERE reject_reason = 'incomplete')     AS incomplete
    INTO c
    FROM staging.bars_classified WHERE timeframe = p_timeframe;

    -- 3. copy the good rows (the table name is a parameter, hence format + EXECUTE)
    EXECUTE format(
        'INSERT INTO %s (symbol, ts, open, high, low, close, volume)
         SELECT symbol, ts, open, high, low, close, volume
         FROM staging.bars_classified
         WHERE timeframe = $1 AND reject_reason IS NULL
         ON CONFLICT (symbol, ts) DO NOTHING', p_target)
    USING p_timeframe;

    -- 4. how many rows were actually inserted
    GET DIAGNOSTICS v_loaded = ROW_COUNT;

    -- 5. close the audit row
    UPDATE market.load_runs
    SET finished_at = clock_timestamp(), rows_read = c.rows_read, rows_loaded = v_loaded,
        dropped_bad_time = c.bad_time, dropped_invalid = c.invalid,
        dropped_unknown_symbol = c.unknown_symbol, dropped_incomplete = c.incomplete,
        dropped_duplicate = c.ok - v_loaded, status = 'done'
    WHERE run_id = v_run;
END $$;

-- Part 4: run it and report ----------------------------------------------------
SELECT staging.load_bars('1D',  'market.bars_1d');
SELECT staging.load_bars('1H',  'market.bars_1h');
SELECT staging.load_bars('15M', 'market.bars_15m');
SELECT staging.load_bars('5M',  'market.bars_5m');

ANALYZE market.bars_1d, market.bars_1h, market.bars_15m, market.bars_5m;

SELECT run_id, timeframe, rows_read, rows_loaded, dropped_bad_time, dropped_invalid,
       dropped_duplicate, dropped_unknown_symbol, dropped_incomplete, status
FROM market.load_runs ORDER BY run_id;

-- Check: stock-days whose hourly bars were all rejected (0 or tiny means nothing was lost).
SELECT count(*) AS hourly_stock_days_with_only_off_grid_bars
FROM (SELECT symbol, ist::date
      FROM staging.bars_classified WHERE timeframe = '1H'
      GROUP BY 1, 2
      HAVING count(*) FILTER (WHERE reject_reason IS NULL) = 0) x;
