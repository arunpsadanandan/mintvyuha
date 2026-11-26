"""Sign-in and sessions (FSD USR-005 to USR-010). Uses the system connection: it must read users before anyone is signed in."""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_PASSWORD_LENGTH = 12
MAX_FAILED_SIGN_INS = 5
SESSION_HOURS = 12

_hasher = PasswordHasher()          # Argon2id: a slow, salted hash


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    return _hasher.hash(password)


def password_matches(stored_hash: str | None, password: str) -> bool:
    if not stored_hash:
        return False                 # no password set: nobody can sign in as this user
    try:
        return _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def _session_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def set_password(conn, username: str, password: str) -> None:
    done = conn.execute("UPDATE app.users SET password_hash = %s, failed_logins = 0 WHERE username = %s",
                        (hash_password(password), username)).rowcount
    if not done:
        raise ValueError(f"no user named {username!r}")
    conn.execute("INSERT INTO app.audit_log (actor, event) VALUES (%s, 'password set')", (username,))


def sign_in(conn, username: str, password: str) -> str | None:
    """Return a new session token, or None. The caller shows one message for every kind of refusal."""
    row = conn.execute(
        "SELECT user_id, password_hash, status, failed_logins, expires_at FROM app.users WHERE username = %s",
        (username,)).fetchone()
    if row is None:
        return None
    user_id, stored, status, failed, expires = row
    now = datetime.now(timezone.utc)
    locked = failed >= MAX_FAILED_SIGN_INS
    expired = expires is not None and expires <= now
    if status != "active" or locked or expired or not password_matches(stored, password):
        if not locked:
            conn.execute("UPDATE app.users SET failed_logins = failed_logins + 1 WHERE user_id = %s", (user_id,))
        conn.execute("INSERT INTO app.audit_log (actor, event) VALUES (%s, 'sign-in refused')", (username,))
        return None
    token = secrets.token_urlsafe(32)
    conn.execute("UPDATE app.users SET failed_logins = 0 WHERE user_id = %s", (user_id,))
    conn.execute("INSERT INTO app.sessions (session_id, user_id, expires_at) VALUES (%s, %s, %s)",
                 (_session_id(token), user_id, now + timedelta(hours=SESSION_HOURS)))
    conn.execute("INSERT INTO app.audit_log (actor, event) VALUES (%s, 'signed in')", (username,))
    return token


def user_for(conn, token: str | None) -> dict | None:
    """The signed-in user behind a session token, or None when the session or the user is no longer valid."""
    if not token:
        return None
    row = conn.execute(
        "SELECT u.user_id, u.username, u.display_name, u.role FROM app.sessions s JOIN app.users u USING (user_id) "
        "WHERE s.session_id = %s AND s.expires_at > now() AND u.status = 'active' "
        "AND (u.expires_at IS NULL OR u.expires_at > now())", (_session_id(token),)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE app.sessions SET last_seen = now() WHERE session_id = %s", (_session_id(token),))
    return {"user_id": row[0], "username": row[1], "display_name": row[2] or row[1], "role": row[3]}


def sign_out(conn, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM app.sessions WHERE session_id = %s", (_session_id(token),))
