"""Sign-in and the Portfolio page (FSD USR-005 to USR-010, USR-032, WEB-009 to WEB-011, PRT-001).

Needs the database, so it runs on the server and is skipped where no database answers.
"""
import psycopg
import pytest
from fastapi.testclient import TestClient

from mintvyuha.data.db import connect
from mintvyuha.web import auth
from mintvyuha.web.app import app

NAME, PASSWORD = "t_web_user", "correct horse battery"


def _database_is_ready() -> bool:
    try:
        with connect() as conn:
            conn.execute("SELECT 1 FROM app.sessions LIMIT 1")
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _database_is_ready(), reason="database with the web tables is not reachable")


@pytest.fixture(scope="module", autouse=True)
def user():
    with connect() as conn:
        conn.execute("DELETE FROM app.users WHERE username = %s", (NAME,))
        conn.execute("INSERT INTO app.users (username, role) VALUES (%s, 'trader')", (NAME,))
        auth.set_password(conn, NAME, PASSWORD)
    yield
    with connect() as conn:
        conn.execute("DELETE FROM app.users WHERE username = %s", (NAME,))


def test_pages_need_a_sign_in():
    client = TestClient(app, follow_redirects=False)
    for path in ("/portfolio", "/dashboard", "/"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] in ("/login", "/dashboard")
    assert client.get("/portfolio").headers["location"] == "/login"


def test_wrong_password_is_refused_with_one_message():
    client = TestClient(app, follow_redirects=False)
    bad = client.post("/login", data={"username": NAME, "password": "not the password"})
    unknown = client.post("/login", data={"username": "nobody_here", "password": "whatever it is"})
    assert bad.status_code == unknown.status_code == 401
    assert "Sign-in refused" in bad.text and "Sign-in refused" in unknown.text
    assert "mv_session" not in bad.cookies


def test_sign_in_shows_the_users_own_portfolio_and_sign_out_ends_it():
    client = TestClient(app, follow_redirects=False)
    ok = client.post("/login", data={"username": NAME, "password": PASSWORD})
    assert ok.status_code == 303 and ok.headers["location"] == "/dashboard"
    home = client.get("/dashboard")
    assert home.status_code == 200 and "No run is stored for this user yet" in home.text and "Data completion" in home.text
    page = client.get("/portfolio")
    assert page.status_code == 200 and "Portfolio" in page.text
    assert "Nothing to show yet" in page.text              # this user has no runs; nobody else's are shown
    assert client.get("/planners").status_code == 200
    client.post("/logout")
    assert client.get("/portfolio").headers["location"] == "/login"


def test_five_failed_sign_ins_lock_the_account():
    with connect() as conn:
        conn.execute("UPDATE app.users SET failed_logins = 0 WHERE username = %s", (NAME,))
    client = TestClient(app, follow_redirects=False)
    for _ in range(auth.MAX_FAILED_SIGN_INS):
        client.post("/login", data={"username": NAME, "password": "wrong wrong wrong"})
    assert client.post("/login", data={"username": NAME, "password": PASSWORD}).status_code == 401
    with connect() as conn:
        conn.execute("UPDATE app.users SET failed_logins = 0 WHERE username = %s", (NAME,))
