-- Users, roles and the isolation mechanism (FSD section 3; EXE-060, EXE-061).
-- Shared system tables live in schema "app". Everything owned by one user lives in "usr".
-- Safe to run more than once.

CREATE SCHEMA IF NOT EXISTS app;   -- shared: users, reviewer grants, audit log
CREATE SCHEMA IF NOT EXISTS usr;   -- user space: every table here has user_id and row-level security

-- ---------------------------------------------------------------------------
-- Part 1: the database role the application works under
-- ---------------------------------------------------------------------------
-- The owner role "mintvyuha" is a superuser, and superusers bypass row-level security.
-- So every user request switches to "mv_app" first (see user_session in data/db.py).
-- mv_app cannot log in by itself and owns nothing.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mv_app') THEN
        CREATE ROLE mv_app NOLOGIN;
    END IF;
END $$;

GRANT USAGE ON SCHEMA market, app, usr TO mv_app;
GRANT SELECT ON ALL TABLES IN SCHEMA market TO mv_app;                      -- market data: read only
ALTER DEFAULT PRIVILEGES IN SCHEMA market GRANT SELECT ON TABLES TO mv_app; -- and for tables added later

-- ---------------------------------------------------------------------------
-- Part 2: shared tables
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS app.users (
    user_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username       text        NOT NULL UNIQUE,          -- set by admin
    display_name   text,
    email          text,
    role           text        NOT NULL CHECK (role   IN ('admin', 'trader', 'reviewer_ro')),
    status         text        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    password_hash  text,                                  -- NULL = cannot sign in yet
    failed_logins  integer     NOT NULL DEFAULT 0,
    expires_at     timestamptz,                           -- sign-in refused after this time (reviewers)
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- Which reviewer may read which user's space, and until when.
CREATE TABLE IF NOT EXISTS app.reviewer_grants (
    reviewer_id  bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    owner_id     bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    expires_at   timestamptz NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (reviewer_id, owner_id)
);

-- System events only (sign-ins, user changes, system settings). No trading detail.
CREATE TABLE IF NOT EXISTS app.audit_log (
    audit_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now(),
    actor     text,
    event     text        NOT NULL,
    detail    jsonb
);

GRANT SELECT ON app.users, app.reviewer_grants TO mv_app;
GRANT INSERT ON app.audit_log TO mv_app;

-- ---------------------------------------------------------------------------
-- Part 3: who is acting, and what they may read
-- ---------------------------------------------------------------------------
-- The application stores the acting user's id in the setting "app.user_id" for one transaction.
-- With no acting user this returns NULL, and every rule below then matches no rows.
CREATE OR REPLACE FUNCTION app.current_user_id() RETURNS bigint
LANGUAGE sql STABLE AS $$
    SELECT NULLIF(current_setting('app.user_id', true), '')::bigint
$$;

-- A row is readable by its owner, and by a reviewer holding an unexpired grant to that owner.
CREATE OR REPLACE FUNCTION app.can_read(p_owner bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT COALESCE(p_owner = app.current_user_id(), false)
        OR EXISTS (SELECT 1 FROM app.reviewer_grants g
                   WHERE g.reviewer_id = app.current_user_id()
                     AND g.owner_id    = p_owner
                     AND g.expires_at  > now())
$$;

-- One call puts a user-space table under the rules. Every later script reuses it:
--   read   : owner, or reviewer with a grant
--   write  : owner only
CREATE OR REPLACE PROCEDURE app.protect(p_table regclass)
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', p_table);
    EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY',  p_table);
    EXECUTE format('DROP POLICY IF EXISTS own_read   ON %s', p_table);
    EXECUTE format('DROP POLICY IF EXISTS own_insert ON %s', p_table);
    EXECUTE format('DROP POLICY IF EXISTS own_update ON %s', p_table);
    EXECUTE format('DROP POLICY IF EXISTS own_delete ON %s', p_table);
    EXECUTE format('CREATE POLICY own_read   ON %s FOR SELECT USING (app.can_read(user_id))', p_table);
    EXECUTE format('CREATE POLICY own_insert ON %s FOR INSERT WITH CHECK (user_id = app.current_user_id())', p_table);
    EXECUTE format('CREATE POLICY own_update ON %s FOR UPDATE USING (user_id = app.current_user_id()) '
                   'WITH CHECK (user_id = app.current_user_id())', p_table);
    EXECUTE format('CREATE POLICY own_delete ON %s FOR DELETE USING (user_id = app.current_user_id())', p_table);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %s TO mv_app', p_table);
END $$;

-- ---------------------------------------------------------------------------
-- Part 4: first user-space tables: accounts
-- ---------------------------------------------------------------------------
-- One row per account the user adds. "mode" is the paper/live switch (paper by default).
CREATE TABLE IF NOT EXISTS usr.account_pairs (
    pair_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id          bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    label            text          NOT NULL,
    broker           text          NOT NULL,
    horizon          text          NOT NULL CHECK (horizon IN ('swing', 'intraday')),
    allocated        numeric(14,2) NOT NULL CHECK (allocated >= 0),
    mode             text          NOT NULL DEFAULT 'paper' CHECK (mode IN ('paper', 'live')),
    mode_changed_at  timestamptz,
    created_at       timestamptz   NOT NULL DEFAULT now(),
    UNIQUE (user_id, label)
);

-- The two accounts of a pair: the real one and its paper mirror.
CREATE TABLE IF NOT EXISTS usr.accounts (
    account_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id     bigint        NOT NULL REFERENCES app.users ON DELETE CASCADE,
    pair_id     bigint        NOT NULL REFERENCES usr.account_pairs ON DELETE CASCADE,
    kind        text          NOT NULL CHECK (kind IN ('paper', 'live')),
    cash        numeric(14,2),             -- paper: starts at the allocated amount; live: read from the broker
    created_at  timestamptz   NOT NULL DEFAULT now(),
    UNIQUE (pair_id, kind)
);

-- What the user did in their own space (settings saved, approvals, switch moved, kill switch).
CREATE TABLE IF NOT EXISTS usr.activity_log (
    activity_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    at           timestamptz NOT NULL DEFAULT now(),
    event        text        NOT NULL,
    detail       jsonb
);

-- A new pair always starts on paper, whatever the insert asked for.
CREATE OR REPLACE FUNCTION usr.account_pair_starts_on_paper() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.mode := 'paper';
    NEW.mode_changed_at := NULL;
    RETURN NEW;
END $$;

-- Adding a pair creates both accounts: the paper mirror (funded with the allocated amount) and the live one.
CREATE OR REPLACE FUNCTION usr.create_account_mirror() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO usr.accounts (user_id, pair_id, kind, cash) VALUES
        (NEW.user_id, NEW.pair_id, 'paper', NEW.allocated),
        (NEW.user_id, NEW.pair_id, 'live',  NULL);
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS account_pair_starts_on_paper ON usr.account_pairs;
CREATE TRIGGER account_pair_starts_on_paper BEFORE INSERT ON usr.account_pairs
    FOR EACH ROW EXECUTE FUNCTION usr.account_pair_starts_on_paper();

DROP TRIGGER IF EXISTS account_pair_mirror ON usr.account_pairs;
CREATE TRIGGER account_pair_mirror AFTER INSERT ON usr.account_pairs
    FOR EACH ROW EXECUTE FUNCTION usr.create_account_mirror();

CALL app.protect('usr.account_pairs');
CALL app.protect('usr.accounts');
CALL app.protect('usr.activity_log');

-- ---------------------------------------------------------------------------
-- Part 5: the three starting users (no passwords yet, so nobody can sign in)
-- ---------------------------------------------------------------------------
INSERT INTO app.users (username, display_name, role) VALUES
    ('admin',        'Administrator', 'admin'),
    ('arun',         'Arun',          'trader'),
    ('cmu_reviewer', 'CMU reviewer',  'reviewer_ro')
ON CONFLICT (username) DO NOTHING;

-- The reviewer's sign-in and their read access to arun's space both end on 15 Dec 2026 (end of day, IST).
UPDATE app.users SET expires_at = '2026-12-16 00:00+05:30'
WHERE username = 'cmu_reviewer' AND expires_at IS NULL;

INSERT INTO app.reviewer_grants (reviewer_id, owner_id, expires_at)
SELECT r.user_id, o.user_id, '2026-12-16 00:00+05:30'
FROM app.users r, app.users o
WHERE r.username = 'cmu_reviewer' AND o.username = 'arun'
ON CONFLICT DO NOTHING;

-- Report
SELECT user_id, username, role, status, expires_at FROM app.users ORDER BY user_id;
SELECT c.relname AS user_space_table, c.relrowsecurity AS rls_on, c.relforcerowsecurity AS rls_forced
FROM pg_class c
WHERE c.relnamespace = 'usr'::regnamespace AND c.relkind = 'r'
ORDER BY c.relname;
