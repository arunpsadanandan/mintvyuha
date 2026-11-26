-- Research memory, the part that belongs to one user (FSD KB-003, KB-004, KB-008, KB-009).
-- Seed records are shared and live in data/kb/*.yaml. Records a user's own runs produce live here,
-- protected like every other user-space table. The vector index is rebuilt from these rows.
-- Safe to run more than once.

CREATE TABLE IF NOT EXISTS usr.research_records (
    user_id         bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    record_id       text        NOT NULL,              -- stable ID used in citations, e.g. OUT-U0001
    type            text        NOT NULL CHECK (type IN ('variable_card', 'research_finding', 'change_outcome',
                                                         'incident', 'market_event')),
    variable_id     text        NOT NULL,              -- registry key of the variable the record is about
    strategy        text        NOT NULL DEFAULT 'all',
    timeframe       text        NOT NULL DEFAULT 'any',
    regime          text        NOT NULL DEFAULT 'any',
    symbol          text,
    record_date     date        NOT NULL,
    status          text        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'retired')),
    priority        integer     NOT NULL DEFAULT 0,    -- later evidence can raise or lower it (KB-009)
    evidence_count  integer,
    body            text        NOT NULL,              -- the text that is searched by meaning
    source          text        NOT NULL,              -- who wrote it: a username, an agent name, or "system"
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, record_id)
);

CALL app.protect('usr.research_records');

SELECT c.relname AS user_space_table, c.relrowsecurity AS rls_on, c.relforcerowsecurity AS rls_forced
FROM pg_class c WHERE c.relnamespace = 'usr'::regnamespace AND c.relname = 'research_records';
