-- The tree store (FSD TOL-010, AGT-066): every Tree-of-Thought node of a review, pruned branches included,
-- with its parent, claim, cited records, scores and status. Safe to run more than once.

CREATE TABLE IF NOT EXISTS usr.tree_nodes (
    node_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id       bigint       NOT NULL REFERENCES app.users ON DELETE CASCADE,
    agent_run_id  bigint       NOT NULL REFERENCES usr.agent_runs ON DELETE CASCADE,
    node_key      text         NOT NULL,              -- e.g. "regime_shift" or "regime_shift/swing.target_r=2.5"
    parent_key    text,                               -- NULL for a diagnosis
    level         integer      NOT NULL,              -- 1 = diagnosis, 2 = change or Hold
    kind          text         NOT NULL CHECK (kind IN ('diagnosis', 'change', 'hold')),
    claim         text,
    variable_id   text,
    new_value     numeric,
    evidence      jsonb        NOT NULL DEFAULT '[]', -- record IDs that were really retrieved
    score         numeric(4,3),                       -- Metis's own score
    themis_score  numeric(4,3),                       -- the independent critic's score, when it scored the node
    status        text         NOT NULL CHECK (status IN ('kept', 'pruned')),
    reason        text,                               -- why it was pruned
    UNIQUE (agent_run_id, node_key)
);

CALL app.protect('usr.tree_nodes');

SELECT c.relname AS user_space_table, c.relrowsecurity AS rls_on, c.relforcerowsecurity AS rls_forced
FROM pg_class c WHERE c.relnamespace = 'usr'::regnamespace AND c.relname = 'tree_nodes';
