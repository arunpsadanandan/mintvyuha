-- Web sign-in sessions (FSD USR-005 to USR-008). Shared system table: only the system connection touches it.
-- Safe to run more than once.

CREATE TABLE IF NOT EXISTS app.sessions (
    session_id  text PRIMARY KEY,                  -- SHA-256 of the cookie value; the cookie itself is never stored
    user_id     bigint      NOT NULL REFERENCES app.users ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    last_seen   timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON app.sessions (user_id);

SELECT count(*) AS sessions FROM app.sessions;
