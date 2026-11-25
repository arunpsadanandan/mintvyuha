"""User-space isolation (FSD ISO-003 to ISO-016, USR-016, EXE-060, EXE-061).

Needs the database, so it runs on the server and is skipped where no database answers.
"""
import psycopg
import pytest

from mintvyuha.data.db import connect, user_session

NAMES = ("t_iso_alice", "t_iso_bob", "t_iso_reviewer", "t_iso_expired")


def _database_is_ready() -> bool:
    try:
        with connect() as conn:
            conn.execute("SELECT 1 FROM app.users LIMIT 1")
        return True
    except psycopg.Error:
        return False


# Checked once. Without a database every test in this file is skipped at no cost.
pytestmark = pytest.mark.skipif(not _database_is_ready(), reason="database with the user tables is not reachable")


def _drop_test_users(conn):
    conn.execute("DELETE FROM app.users WHERE username = ANY(%s)", (list(NAMES),))


@pytest.fixture(scope="module")
def ids():
    """Create four throw-away users and one account pair for alice; remove everything afterwards."""
    with connect() as conn:
        _drop_test_users(conn)
        out = {}
        for name, role in zip(NAMES, ("trader", "trader", "reviewer_ro", "reviewer_ro")):
            out[name] = conn.execute(
                "INSERT INTO app.users (username, role) VALUES (%s, %s) RETURNING user_id", (name, role)
            ).fetchone()[0]
        conn.execute(
            "INSERT INTO app.reviewer_grants (reviewer_id, owner_id, expires_at) VALUES "
            "(%s, %s, now() + interval '1 day'), (%s, %s, now() - interval '1 day')",
            (out["t_iso_reviewer"], out["t_iso_alice"], out["t_iso_expired"], out["t_iso_alice"]),
        )
    with user_session(out["t_iso_alice"]) as c:
        c.execute(
            "INSERT INTO usr.account_pairs (user_id, label, broker, horizon, allocated, mode) "
            "VALUES (%s, 'main', 'testbroker', 'swing', 100000, 'live')",     # asks for live on purpose
            (out["t_iso_alice"],),
        )
    yield out
    with connect() as conn:
        _drop_test_users(conn)


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_new_pair_gets_a_paper_mirror_and_starts_on_paper(ids):
    with user_session(ids["t_iso_alice"]) as c:
        assert c.execute("SELECT mode FROM usr.account_pairs").fetchall() == [("paper",)]
        rows = c.execute("SELECT kind, cash FROM usr.accounts ORDER BY kind").fetchall()
    assert [r[0] for r in rows] == ["live", "paper"]
    assert rows[1][1] == 100000          # the paper mirror is funded with the allocated amount
    assert rows[0][1] is None            # the live balance comes from the broker later


def test_another_user_sees_nothing(ids):
    with user_session(ids["t_iso_bob"]) as c:
        assert count(c, "usr.account_pairs") == 0
        assert count(c, "usr.accounts") == 0


def test_another_user_cannot_change_or_delete(ids):
    with user_session(ids["t_iso_bob"]) as c:
        assert c.execute("UPDATE usr.account_pairs SET mode = 'live'").rowcount == 0
        assert c.execute("DELETE FROM usr.accounts").rowcount == 0
    with user_session(ids["t_iso_alice"]) as c:
        assert count(c, "usr.accounts") == 2


def test_a_user_cannot_write_a_row_in_someone_elses_name(ids):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with user_session(ids["t_iso_bob"]) as c:
            c.execute(
                "INSERT INTO usr.activity_log (user_id, event) VALUES (%s, 'forged')", (ids["t_iso_alice"],)
            )


def test_reviewer_with_a_grant_reads_but_cannot_write(ids):
    with user_session(ids["t_iso_reviewer"]) as c:
        assert count(c, "usr.account_pairs") == 1
        assert c.execute("UPDATE usr.account_pairs SET mode = 'live'").rowcount == 0
        assert c.execute("DELETE FROM usr.accounts").rowcount == 0


def test_reviewer_with_an_expired_grant_sees_nothing(ids):
    with user_session(ids["t_iso_expired"]) as c:
        assert count(c, "usr.account_pairs") == 0


def test_no_acting_user_sees_nothing():
    with connect() as conn, conn.transaction():
        conn.execute("SET LOCAL ROLE mv_app")          # under the rules, but nobody is acting
        assert count(conn, "usr.account_pairs") == 0


def test_the_application_role_cannot_touch_users_or_market_data(ids):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with user_session(ids["t_iso_bob"]) as c:
            c.execute("UPDATE app.users SET role = 'admin' WHERE user_id = %s", (ids["t_iso_bob"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with user_session(ids["t_iso_bob"]) as c:
            c.execute("DELETE FROM market.instruments")


def test_dropping_a_user_removes_their_whole_space(ids):
    with connect() as conn:
        uid = conn.execute(
            "INSERT INTO app.users (username, role) VALUES ('t_iso_temp', 'trader') RETURNING user_id"
        ).fetchone()[0]
    with user_session(uid) as c:
        c.execute(
            "INSERT INTO usr.account_pairs (user_id, label, broker, horizon, allocated) "
            "VALUES (%s, 'x', 'testbroker', 'swing', 1)", (uid,)
        )
    with connect() as conn:
        conn.execute("DELETE FROM app.users WHERE user_id = %s", (uid,))
        left = conn.execute("SELECT count(*) FROM usr.accounts WHERE user_id = %s", (uid,)).fetchone()[0]
    assert left == 0
