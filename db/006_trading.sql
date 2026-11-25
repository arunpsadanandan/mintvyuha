-- Trading tables (FSD sections 5.4, 5.5, 7.4, 8, 9.2): catalog, versions, runs, plans, orders, positions.
-- Every user-space table ends under app.protect, the rule set from script 005.
-- Safe to run more than once.

-- ---------------------------------------------------------------------------
-- Shared: the strategy catalog (admin-controlled)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS app.strategy_catalog (
    strategy_key  text PRIMARY KEY,                -- must exist in the code registry
    name          text        NOT NULL,
    rule_version  text        NOT NULL,
    status        text        NOT NULL DEFAULT 'published' CHECK (status IN ('draft', 'published', 'retired')),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
GRANT SELECT ON app.strategy_catalog TO mv_app;    -- users read it; only the system connection writes it

-- ---------------------------------------------------------------------------
-- User space: parameter versions (immutable; the highest version_no is the active one)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS usr.strategy_versions (
    version_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id       bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    strategy_key  text        NOT NULL REFERENCES app.strategy_catalog,
    horizon       text        NOT NULL CHECK (horizon IN ('swing', 'intraday')),
    version_no    integer     NOT NULL,
    param_values  jsonb       NOT NULL,
    reason        text        NOT NULL,
    author        text        NOT NULL,             -- a username, an agent name, or "system"
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, strategy_key, horizon, version_no)
);

CREATE TABLE IF NOT EXISTS usr.horizon_versions (
    version_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id         bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    horizon         text        NOT NULL CHECK (horizon IN ('swing', 'intraday')),
    version_no      integer     NOT NULL,
    setting_values  jsonb       NOT NULL,
    reason          text        NOT NULL,
    author          text        NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, horizon, version_no)
);

-- ---------------------------------------------------------------------------
-- User space: runs and what they produced
-- ---------------------------------------------------------------------------
-- One backtest or replay. Rows below carry its run_id, so run results never mix with live paper trading.
CREATE TABLE IF NOT EXISTS usr.runs (
    run_id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id              bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    kind                 text        NOT NULL CHECK (kind IN ('backtest', 'replay')),
    horizon              text        NOT NULL CHECK (horizon IN ('swing', 'intraday')),
    strategy_key         text        NOT NULL,
    strategy_version_id  bigint      NOT NULL REFERENCES usr.strategy_versions,
    horizon_version_id   bigint      NOT NULL REFERENCES usr.horizon_versions,
    account_id           bigint      NOT NULL REFERENCES usr.accounts,
    date_from            date        NOT NULL,
    date_to              date        NOT NULL,
    status               text        NOT NULL CHECK (status IN ('done', 'failed')),
    started_at           timestamptz NOT NULL,
    finished_at          timestamptz NOT NULL DEFAULT now(),
    summary              jsonb       NOT NULL
);

CREATE TABLE IF NOT EXISTS usr.plans (
    plan_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id         bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    run_id          bigint        REFERENCES usr.runs ON DELETE CASCADE,     -- NULL = live paper trading
    session         date          NOT NULL,
    horizon         text          NOT NULL,
    strategy_key    text          NOT NULL,
    symbol          text          NOT NULL,
    direction       text          NOT NULL CHECK (direction IN ('long', 'short')),
    entry           numeric(12,2) NOT NULL,
    stop            numeric(12,2) NOT NULL,
    target          numeric(12,2) NOT NULL,
    qty             integer       NOT NULL,
    risk_per_share  numeric(12,2) NOT NULL,
    score           numeric(6,2)  NOT NULL,
    rank            integer       NOT NULL,
    status          text          NOT NULL CHECK (status IN ('watching', 'entered', 'rejected', 'not_triggered')),
    status_reason   text,
    snapshot        jsonb         NOT NULL        -- the setup with its reasons and detail (decision snapshot)
);
CREATE INDEX IF NOT EXISTS plans_run_session ON usr.plans (run_id, session);

CREATE TABLE IF NOT EXISTS usr.positions (
    position_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id         bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    run_id          bigint        REFERENCES usr.runs ON DELETE CASCADE,
    plan_id         bigint        NOT NULL REFERENCES usr.plans ON DELETE CASCADE,
    account_id      bigint        NOT NULL REFERENCES usr.accounts,
    symbol          text          NOT NULL,
    direction       text          NOT NULL CHECK (direction IN ('long', 'short')),
    qty             integer       NOT NULL,
    entry_price     numeric(12,4) NOT NULL,
    entry_ts        timestamptz   NOT NULL,
    initial_stop    numeric(12,4) NOT NULL,
    stop            numeric(12,4) NOT NULL,       -- current (trailed) stop
    target          numeric(12,4) NOT NULL,       -- current (expanded) target
    risk_per_share  numeric(12,4) NOT NULL,       -- 1R at entry
    sessions_held   integer       NOT NULL DEFAULT 0,
    status          text          NOT NULL CHECK (status IN ('open', 'closed')),
    exit_price      numeric(12,4),
    exit_ts         timestamptz,
    exit_reason     text,
    charges         numeric(12,2) NOT NULL DEFAULT 0,
    pnl             numeric(14,2),
    pnl_r           numeric(8,3)
);
CREATE INDEX IF NOT EXISTS positions_run ON usr.positions (run_id);

CREATE TABLE IF NOT EXISTS usr.orders (
    order_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    run_id       bigint        REFERENCES usr.runs ON DELETE CASCADE,
    plan_id      bigint        REFERENCES usr.plans ON DELETE CASCADE,
    position_id  bigint        REFERENCES usr.positions ON DELETE CASCADE,
    ts           timestamptz   NOT NULL,
    symbol       text          NOT NULL,
    side         text          NOT NULL CHECK (side IN ('buy', 'sell')),
    order_type   text          NOT NULL CHECK (order_type IN ('limit', 'sl_m', 'market')),
    qty          integer       NOT NULL,
    price        numeric(12,4),
    fill_price   numeric(12,4),
    status       text          NOT NULL CHECK (status IN ('open', 'filled', 'rejected', 'cancelled')),
    source       text          NOT NULL CHECK (source IN ('plan_entry', 'trailing_stop', 'target', 'manual',
                                                          'stale_cancel', 'max_holding', 'square_off')),
    note         text                              -- for a rejected order: the gate's reason
);
CREATE INDEX IF NOT EXISTS orders_run ON usr.orders (run_id, ts);

-- Every change of a position's stop or target, with the reason (EXE-038).
CREATE TABLE IF NOT EXISTS usr.position_events (
    event_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    position_id  bigint        NOT NULL REFERENCES usr.positions ON DELETE CASCADE,
    ts           timestamptz   NOT NULL,
    kind         text          NOT NULL CHECK (kind IN ('stop_moved', 'target_moved')),
    old_value    numeric(12,4) NOT NULL,
    new_value    numeric(12,4) NOT NULL,
    reason       text          NOT NULL
);

CALL app.protect('usr.strategy_versions');
CALL app.protect('usr.horizon_versions');
CALL app.protect('usr.runs');
CALL app.protect('usr.plans');
CALL app.protect('usr.positions');
CALL app.protect('usr.orders');
CALL app.protect('usr.position_events');

-- Report
SELECT c.relname AS user_space_table, c.relrowsecurity AS rls_on, c.relforcerowsecurity AS rls_forced
FROM pg_class c
WHERE c.relnamespace = 'usr'::regnamespace AND c.relkind = 'r'
ORDER BY c.relname;
