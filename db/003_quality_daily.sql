-- Data-quality summary: one row per stock, trading day and intraday timeframe.
-- Must run while staging still holds the raw rows.

-- Part 1: the table
CREATE TABLE IF NOT EXISTS market.quality_daily (
    symbol      text     NOT NULL,
    trade_date  date     NOT NULL,
    timeframe   text     NOT NULL,
    expected    smallint NOT NULL,
    received    integer  NOT NULL DEFAULT 0,
    loaded      integer  NOT NULL DEFAULT 0,
    dropped     integer  NOT NULL DEFAULT 0,
    fixed       integer  NOT NULL DEFAULT 0,
    status      text GENERATED ALWAYS AS (
        CASE WHEN loaded + fixed = 0         THEN 'missing'
             WHEN loaded >= expected         THEN 'complete'
             WHEN loaded + fixed >= expected THEN 'fixed'
             ELSE 'partial' END) STORED,
    PRIMARY KEY (symbol, trade_date, timeframe)
);

-- Part 2: refuse to run if staging has been cleared
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM staging.bars_raw LIMIT 1) THEN
        RAISE EXCEPTION 'staging.bars_raw is empty: quality counts cannot be rebuilt';
    END IF;
END $$;

-- Part 3: fill it
WITH tf(timeframe, expected) AS (
    VALUES ('1H', 7), ('15M', 25), ('5M', 75)
),
got AS (
    SELECT symbol, ist::date AS trade_date, timeframe,
           count(*)                                      AS received,
           count(*) FILTER (WHERE reject_reason IS NULL) AS loaded
    FROM staging.bars_classified
    WHERE timeframe <> '1D'
    GROUP BY 1, 2, 3
),
span AS (
    SELECT timeframe, min(trade_date) AS first_day, max(trade_date) AS last_day
    FROM got GROUP BY 1
),
due AS (
    SELECT d.symbol, (d.ts AT TIME ZONE 'Asia/Kolkata')::date AS trade_date,
           tf.timeframe, tf.expected
    FROM market.bars_1d d
    JOIN span s ON (d.ts AT TIME ZONE 'Asia/Kolkata')::date
                   BETWEEN s.first_day AND s.last_day
    JOIN tf ON tf.timeframe = s.timeframe
)
INSERT INTO market.quality_daily
       (symbol, trade_date, timeframe, expected, received, loaded, dropped)
SELECT due.symbol, due.trade_date, due.timeframe, due.expected,
       COALESCE(got.received, 0), COALESCE(got.loaded, 0),
       COALESCE(got.received - got.loaded, 0)
FROM due
LEFT JOIN got USING (symbol, trade_date, timeframe)
ON CONFLICT (symbol, trade_date, timeframe) DO UPDATE
SET received = EXCLUDED.received, loaded = EXCLUDED.loaded, dropped = EXCLUDED.dropped;

-- Part 4: report
SELECT timeframe, status, count(*) AS stock_days
FROM market.quality_daily GROUP BY 1, 2 ORDER BY 1, 2;

SELECT count(*) AS hourly_days_all_bars_dropped
FROM market.quality_daily
WHERE timeframe = '1H' AND loaded = 0 AND received > 0;
