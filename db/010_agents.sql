-- Agent runs, their step-by-step trace, LLM spend and scorecards (FSD AGT-008, LLM-004, LLM-007, TOL-005).
-- All in user space: one user's agent work is never visible to another. Safe to run more than once.

-- One row per user: the agent switch and the user's own, lower spending caps (NULL = the system cap applies).
CREATE TABLE IF NOT EXISTS usr.agent_settings (
    user_id         bigint PRIMARY KEY REFERENCES app.users ON DELETE CASCADE,
    agents_enabled  boolean      NOT NULL DEFAULT true,       -- false = kill switch: no agent run starts
    day_usd         numeric(8,2),
    month_usd       numeric(8,2),
    updated_at      timestamptz  NOT NULL DEFAULT now()
);

-- One end-of-day review: one user, one horizon, one session.
CREATE TABLE IF NOT EXISTS usr.agent_runs (
    agent_run_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id        bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    horizon        text          NOT NULL CHECK (horizon IN ('swing', 'intraday')),
    session        date          NOT NULL,
    source_run_id  bigint        REFERENCES usr.runs ON DELETE CASCADE,   -- the trading run reviewed; NULL = live paper
    status         text          NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
    result         text          CHECK (result IN ('hold', 'finding', 'proposal')),
    reason         text,                                      -- why it ended in Hold
    regime         text,
    llm_calls      integer       NOT NULL DEFAULT 0,
    cost_usd       numeric(10,6) NOT NULL DEFAULT 0,
    started_at     timestamptz   NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    state          jsonb         NOT NULL DEFAULT '{}'        -- the shared state the agents handed on
);

-- Everything that happened in a run, in order: checks, rules, tool calls, LLM messages, decisions.
CREATE TABLE IF NOT EXISTS usr.agent_steps (
    step_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id       bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    agent_run_id  bigint      NOT NULL REFERENCES usr.agent_runs ON DELETE CASCADE,
    seq           integer     NOT NULL,
    agent         text        NOT NULL,
    kind          text        NOT NULL CHECK (kind IN ('gate', 'rule', 'tool', 'llm', 'decision')),
    name          text        NOT NULL,
    input         jsonb,
    output        jsonb,
    ms            integer     NOT NULL DEFAULT 0,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_steps_run ON usr.agent_steps (agent_run_id, seq);

-- Every LLM call with what it cost. The spending caps are checked against this table.
CREATE TABLE IF NOT EXISTS usr.llm_calls (
    call_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id            bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    agent_run_id       bigint        REFERENCES usr.agent_runs ON DELETE CASCADE,
    agent              text          NOT NULL,
    model              text          NOT NULL,
    provider           text,
    prompt_tokens      integer       NOT NULL DEFAULT 0,
    completion_tokens  integer       NOT NULL DEFAULT 0,
    cost_usd           numeric(10,6) NOT NULL DEFAULT 0,
    ms                 integer       NOT NULL DEFAULT 0,
    ok                 boolean       NOT NULL,
    error              text,
    created_at         timestamptz   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS llm_calls_time ON usr.llm_calls (created_at);

-- One scorecard per strategy and slice, per agent run.
CREATE TABLE IF NOT EXISTS usr.scorecards (
    scorecard_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id        bigint       NOT NULL REFERENCES app.users ON DELETE CASCADE,
    agent_run_id   bigint       NOT NULL REFERENCES usr.agent_runs ON DELETE CASCADE,
    session        date         NOT NULL,
    strategy_key   text         NOT NULL,
    timeframe      text         NOT NULL,
    side           text         NOT NULL,
    time_window    text         NOT NULL,            -- all_day, open, mid or late
    trades         integer      NOT NULL,
    wins           integer      NOT NULL,
    win_rate_pct   numeric(5,1) NOT NULL,
    expectancy_r   numeric(8,3) NOT NULL,            -- average result per trade, in R
    band_low_r     numeric(8,3) NOT NULL,
    band_high_r    numeric(8,3) NOT NULL,
    flagged        boolean      NOT NULL,            -- drift flag
    flag_reason    text
);
CREATE INDEX IF NOT EXISTS scorecards_run ON usr.scorecards (agent_run_id);

CALL app.protect('usr.agent_settings');
CALL app.protect('usr.agent_runs');
CALL app.protect('usr.agent_steps');
CALL app.protect('usr.llm_calls');
CALL app.protect('usr.scorecards');

-- The month's LLM spend across all users, as one number. A user's session may call it; it shows no one's rows.
CREATE OR REPLACE FUNCTION app.llm_spend_this_month() RETURNS numeric
LANGUAGE sql SECURITY DEFINER SET search_path = usr, pg_temp AS $$
    SELECT COALESCE(sum(cost_usd), 0) FROM usr.llm_calls WHERE created_at >= date_trunc('month', now())
$$;
GRANT EXECUTE ON FUNCTION app.llm_spend_this_month() TO mv_app;

-- The owner's own caps from FSD LLM-004.
INSERT INTO usr.agent_settings (user_id, day_usd, month_usd)
SELECT user_id, 0.75, 10.00 FROM app.users WHERE username = 'arun'
ON CONFLICT (user_id) DO NOTHING;

SELECT c.relname AS user_space_table, c.relrowsecurity AS rls_on, c.relforcerowsecurity AS rls_forced
FROM pg_class c
WHERE c.relnamespace = 'usr'::regnamespace AND c.relname IN ('agent_settings', 'agent_runs', 'agent_steps', 'llm_calls', 'scorecards')
ORDER BY 1;
