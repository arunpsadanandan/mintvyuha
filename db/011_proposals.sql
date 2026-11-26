-- Proposals: the one option an agent run sends the user, and what the user decided (FSD AGT-090 to AGT-093).
-- Safe to run more than once.

CREATE TABLE IF NOT EXISTS usr.proposals (
    proposal_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id         bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    agent_run_id    bigint        NOT NULL REFERENCES usr.agent_runs ON DELETE CASCADE,
    horizon         text          NOT NULL,
    session         date          NOT NULL,
    variable_id     text          NOT NULL,
    owner           text          NOT NULL,              -- "framework" or a strategy key
    current_value   numeric       NOT NULL,
    new_value       numeric       NOT NULL,
    low             numeric,
    high            numeric,
    max_step        numeric,
    tier            text          NOT NULL CHECK (tier IN ('T1', 'T2')),
    themis_score    numeric(4,3)  NOT NULL,
    hold_score      numeric(4,3)  NOT NULL,
    margin          numeric(4,3)  NOT NULL,              -- how far the change beat Hold
    applies_when    text          NOT NULL,
    revert_when     text          NOT NULL,
    decision_text   text          NOT NULL,              -- built from a template, never free model text
    evidence        jsonb         NOT NULL,              -- the cited records and Themis's part scores
    backtest        jsonb,                               -- the walk-forward result; NULL = not run
    status          text          NOT NULL DEFAULT 'waiting'
                    CHECK (status IN ('waiting', 'approved', 'approved_with_edit', 'rejected', 'hold', 'expired')),
    decided_by      text,
    decided_at      timestamptz,
    comment         text,
    created_at      timestamptz   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS proposals_status ON usr.proposals (user_id, status);

CALL app.protect('usr.proposals');

SELECT c.relname AS user_space_table, c.relrowsecurity AS rls_on, c.relforcerowsecurity AS rls_forced
FROM pg_class c WHERE c.relnamespace = 'usr'::regnamespace AND c.relname = 'proposals';
