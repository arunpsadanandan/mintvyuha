-- Market-data schema: shared by all users, so no user_id here.
-- Safe to run more than once (every statement uses IF NOT EXISTS).

CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE SCHEMA IF NOT EXISTS market;    -- clean, usable data
CREATE SCHEMA IF NOT EXISTS staging;   -- raw files, exactly as received

-- One row per stock.
CREATE TABLE IF NOT EXISTS market.instruments (
    symbol    text PRIMARY KEY,
    name      text,
    series    text,
    isin      text,
    industry  text
);

-- One row per known holiday.
CREATE TABLE IF NOT EXISTS market.trading_calendar (
    trade_date    date PRIMARY KEY,
    is_trading    boolean NOT NULL,
    holiday_name  text
);

-- Candles: one table per timeframe, identical structure.
CREATE TABLE IF NOT EXISTS market.bars_1d (
    symbol  text           NOT NULL,
    ts      timestamptz    NOT NULL,   -- start time of the candle
    open    numeric(12,4)  NOT NULL,
    high    numeric(12,4)  NOT NULL,
    low     numeric(12,4)  NOT NULL,
    close   numeric(12,4)  NOT NULL,
    volume  bigint         NOT NULL,
    PRIMARY KEY (symbol, ts)
);

CREATE TABLE IF NOT EXISTS market.bars_1h  (LIKE market.bars_1d INCLUDING ALL);
CREATE TABLE IF NOT EXISTS market.bars_15m (LIKE market.bars_1d INCLUDING ALL);
CREATE TABLE IF NOT EXISTS market.bars_5m  (LIKE market.bars_1d INCLUDING ALL);

-- Split each candle table into time chunks (TimescaleDB hypertables).
SELECT create_hypertable('market.bars_1d',  'ts', chunk_time_interval => INTERVAL '1 year',  if_not_exists => TRUE);
SELECT create_hypertable('market.bars_1h',  'ts', chunk_time_interval => INTERVAL '1 month', if_not_exists => TRUE);
SELECT create_hypertable('market.bars_15m', 'ts', chunk_time_interval => INTERVAL '7 days',  if_not_exists => TRUE);
SELECT create_hypertable('market.bars_5m',  'ts', chunk_time_interval => INTERVAL '7 days',  if_not_exists => TRUE);

-- Landing tables: columns match the source files one for one; no keys, no rules.
CREATE UNLOGGED TABLE IF NOT EXISTS staging.bars_raw (
    symbol text, timeframe text, ts timestamptz,
    open numeric, high numeric, low numeric, close numeric,
    volume bigint, is_complete boolean
);

CREATE UNLOGGED TABLE IF NOT EXISTS staging.instruments_raw (
    symbol text, name text, series text, isin text, sector text, industry text
);

CREATE UNLOGGED TABLE IF NOT EXISTS staging.calendar_raw (
    trade_date text, is_trading text, holiday_name text, is_special text,
    session_open text, session_close text, session_notes text,
    source text, refreshed_at text
);

-- Audit trail: one row per import.
CREATE TABLE IF NOT EXISTS market.load_runs (
    run_id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source                  text        NOT NULL,   -- file or feed name
    timeframe               text,
    started_at              timestamptz NOT NULL DEFAULT now(),
    finished_at             timestamptz,
    rows_read               bigint,
    rows_loaded             bigint,
    dropped_bad_time        bigint DEFAULT 0,   -- off the time grid or outside market hours
    dropped_invalid         bigint DEFAULT 0,   -- missing or impossible prices
    dropped_duplicate       bigint DEFAULT 0,
    dropped_unknown_symbol  bigint DEFAULT 0,
    dropped_incomplete      bigint DEFAULT 0,
    status                  text NOT NULL DEFAULT 'running',
    notes                   text
);
