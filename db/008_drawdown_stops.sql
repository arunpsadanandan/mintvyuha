-- Per-strategy drawdown stop (FSD PLN-090 to PLN-099): a plan status for frozen strategies, and the stop/resume log.
-- Safe to run more than once.

-- A plan of a frozen strategy is recorded as "frozen": it was never armed and never reached the gate.
ALTER TABLE usr.plans DROP CONSTRAINT IF EXISTS plans_status_check;
ALTER TABLE usr.plans ADD CONSTRAINT plans_status_check
    CHECK (status IN ('watching', 'entered', 'rejected', 'not_triggered', 'frozen'));

-- Every stop and every resume of a strategy, once each, with who or what decided it.
CREATE TABLE IF NOT EXISTS usr.strategy_stops (
    stop_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id       bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    run_id        bigint        REFERENCES usr.runs ON DELETE CASCADE,       -- NULL = live paper trading
    strategy_key  text          NOT NULL,
    horizon       text          NOT NULL,
    session       date          NOT NULL,
    kind          text          NOT NULL CHECK (kind IN ('stop', 'resume')),
    decided_by    text          NOT NULL,          -- "rule", "equity recovery", an agent name, or a username
    equity        numeric(14,2) NOT NULL,          -- the strategy's equity at that close
    reference     numeric(14,2) NOT NULL,          -- what the 10% line is measured from, after this event
    note          text
);

CALL app.protect('usr.strategy_stops');

SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint WHERE conname = 'plans_status_check';
