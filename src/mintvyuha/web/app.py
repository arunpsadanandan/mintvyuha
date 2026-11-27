"""The web application (FSD section 12).  Run:  python -m mintvyuha.cli web

Every page works the same way: find the signed-in user from the session cookie (system connection),
then read that user's data inside user_session, where the database itself enforces what they may see.
"""
import csv
import io
import json
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from mintvyuha.agents import approval
import pandas as pd

from mintvyuha.config import AGENTS as AGENT_LIMITS
from mintvyuha.config import LLM
from mintvyuha.data.db import connect, user_session
from mintvyuha.tools import readers
from mintvyuha.tools.base import ToolContext
from mintvyuha.web import auth, dash, queries

HERE = Path(__file__).parent
COOKIE = "mv_session"
TAB_COOKIE = "mv_portfolio_tab"
VIEW_COOKIE = "mv_view"          # the run whose data the pages show (WEB-019)
IST = ZoneInfo("Asia/Kolkata")
PAGES = ("dashboard", "planners", "portfolio", "aideck", "settings")
CAN_TRADE = ("admin", "trader")

app = FastAPI(title="MintVyuha", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


def indian(number: float, decimals: int = 0) -> str:
    """12,34,567 style grouping."""
    whole, _, frac = f"{abs(number):.{decimals}f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    text = ",".join(groups + [tail])
    return ("-" if number < 0 else "") + text + (f".{frac}" if decimals else "")


templates.env.filters["inr"] = lambda n: ("-" if n < 0 else "") + "₹" + indian(abs(n))
templates.env.filters["signed_inr"] = lambda n: ("+" if n >= 0 else "−") + "₹" + indian(abs(n))
templates.env.filters["num"] = lambda n, d=2: indian(n, d)
templates.env.filters["list_pair"] = lambda value: (value, value)                    # an option whose text is its value
templates.env.filters["pretty"] = lambda value: json.dumps(value, indent=1, default=str)
templates.env.filters["ist"] = lambda t, fmt: t.astimezone(IST).strftime(fmt)   # times are shown in IST


def signed_in(request: Request) -> dict | None:
    with connect() as conn:
        return auth.user_for(conn, request.cookies.get(COOKIE))


def page(request: Request, user: dict, name: str, template: str, **context) -> HTMLResponse:
    now = datetime.now(IST)
    with user_session(user["user_id"]) as c:               # the badge beside AI Deck in the sidebar (WEB-003)
        waiting = queries.waiting_proposals(c)
        context.setdefault("runs", queries.runs(c))        # the run picker in the top bar
    context.setdefault("run", viewed(request, context["runs"]))
    return templates.TemplateResponse(request, template, {
        "user": user, "active": name, "can_trade": user["role"] in CAN_TRADE, "waiting": waiting, "path": request.url.path,
        "clock": now.strftime("%a %d %b · %H:%M IST"), **context})


def viewed(request: Request, runs: list[dict], asked: int | None = None) -> dict | None:
    """The run the pages show: the one asked for, else the one picked in the top bar, else the newest."""
    picked = request.cookies.get(VIEW_COOKIE, "")
    wanted = asked if asked is not None else int(picked) if picked.isdigit() else None
    return next((r for r in runs if r["run_id"] == wanted), runs[0] if runs else None)


# ------------------------------------------------------------------ sign-in
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    with connect() as conn:
        token = auth.sign_in(conn, username.strip(), password)
    if token is None:                                   # one message, whatever the reason (USR-005, USR-006)
        return templates.TemplateResponse(request, "login.html",
                                          {"error": "Sign-in refused. Check the username and password."},
                                          status_code=401)
    response = RedirectResponse("/dashboard", status_code=303)
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=auth.SESSION_HOURS * 3600)
    return response


@app.post("/logout")
def logout(request: Request):
    with connect() as conn:
        auth.sign_out(conn, request.cookies.get(COOKIE))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE)
    return response


# ------------------------------------------------------------------ pages
@app.get("/")
def home():
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/view")
def choose_run(request: Request, run: int, back: str = "/dashboard"):
    """The top-bar picker: remember which run the pages show. The pages check that the run is the user's own."""
    response = RedirectResponse(back if back.startswith("/") and not back.startswith("//") else "/dashboard", status_code=303)
    response.set_cookie(VIEW_COOKIE, str(run), httponly=True, samesite="lax", max_age=30 * 24 * 3600)
    return response


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, day: str | None = None):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    with user_session(user["user_id"]) as c:
        all_runs = queries.runs(c)
        chosen = viewed(request, all_runs)
        days = dash.job_days(c)
        try:
            job_day = datetime.strptime(day, "%Y-%m-%d").date() if day else (days[0] if days else datetime.now(IST).date())
        except ValueError:
            job_day = days[0] if days else datetime.now(IST).date()
        context = {"runs": all_runs, "run": chosen, "heat": dash.completion(c), "jobs": dash.jobs(c, job_day),
                   "job_day": job_day, "job_days": days}
        if chosen is not None:
            context["o"] = dash.overview(c, chosen, all_runs)
            context["accounts"] = dash.accounts(c, context["o"]["run"])
    return page(request, user, "dashboard", "dashboard.html", **context)


@app.get("/portfolio", response_class=HTMLResponse)
def portfolio(request: Request, tab: str | None = None, run: int | None = None, offset: int = 0, q: str = "", account: str = "",
              broker: str = "", horizon: str = "", pnl: str = "", source: str = "", side: str = "", status: str = "",
              sort: str = "", dir: str = "desc", export: str = ""):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    tab = tab if tab in ("holdings", "orders") else request.cookies.get(TAB_COOKIE, "holdings")     # last tab used (PRT-001)
    tab = tab if tab in ("holdings", "orders") else "holdings"
    offset = max(0, offset)
    with user_session(user["user_id"]) as c:
        all_runs = queries.runs(c)
        chosen = viewed(request, all_runs, run)
        if chosen is None:
            return page(request, user, "portfolio", "portfolio.html", runs=[], run=None, tab=tab)
        every = queries.holdings(c, chosen)
        rows = queries.filter_holdings(every, q, account, broker, horizon, pnl, source, sort or "pnl", dir)
        order_filters = {"q": q, "side": side, "status": status, "source": source, "account": account}
        if export == "holdings":
            return csv_file(f"holdings_run_{chosen['run_id']}.csv",
                            ("account", "broker", "symbol", "horizon", "qty", "avg", "ltp", "invested", "value", "pnl", "pnl_pct",
                             "day_pct", "stop", "target", "days", "source"), rows)
        if export == "orders":
            everything, _ = queries.orders(c, chosen, 0, **order_filters, sort=sort or "time", direction=dir, limit=None)
            return csv_file(f"orders_run_{chosen['run_id']}.csv",
                            ("ts", "order_id", "account", "broker", "symbol", "side", "order_type", "qty", "price", "fill_price",
                             "status", "source", "note"), everything)
        order_rows, order_total = queries.orders(c, chosen, offset, **order_filters, sort=sort or "time", direction=dir)
        shown = offset + queries.PAGE if tab == "holdings" else queries.PAGE
        context = {
            "runs": all_runs, "run": chosen, "tab": tab,
            "holdings": rows[:shown], "holding_total": len(every), "holding_match": len(rows),
            "tiles": queries.holding_tiles(every, chosen), "curve": queries.value_curve(c, chosen),
            "orders": order_rows, "order_total": c.execute("SELECT count(*) FROM usr.orders WHERE run_id = %s",
                                                           (chosen["run_id"],)).fetchone()[0],
            "order_match": order_total, "order_tiles": queries.order_tiles(c, chosen),
            "offset": offset, "page_size": queries.PAGE, "sort": sort or ("pnl" if tab == "holdings" else "time"), "dir": dir,
            "f": {"q": q, "account": account, "broker": broker, "horizon": horizon, "pnl": pnl, "source": source,
                  "side": side, "status": status},
            "accounts": sorted({h["account"] for h in every} | {o["account"] for o in order_rows if o["account"]}),
            "brokers": sorted({h["broker"] for h in every}),
        }
    response = page(request, user, "portfolio", "portfolio.html", **context)
    response.set_cookie(TAB_COOKIE, tab, httponly=True, samesite="lax", max_age=365 * 24 * 3600)
    return response


def csv_file(name: str, columns: tuple, rows: list[dict]) -> Response:
    """Export CSV (PRT-003, PRT-021): the filtered rows, all of them, not only the page on screen."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([round(row[k], 4) if isinstance(row[k], float) else row[k] for k in columns])
    return Response(buffer.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/aideck", response_class=HTMLResponse)
def aideck(request: Request, id: int | None = None, note: str | None = None, status: str = "", horizon: str = ""):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    with user_session(user["user_id"]) as c:
        reviews = queries.agent_runs(c, status, horizon)
        chosen = queries.agent_run(c, id) if id is not None else None
        if chosen is None and reviews:
            chosen = queries.agent_run(c, reviews[0]["agent_run_id"])
        if chosen is None:
            return page(request, user, "aideck", "aideck.html", reviews=reviews, run=None, note=note,
                        status=status, horizon=horizon)
        steps = queries.agent_steps(c, chosen["agent_run_id"])
        proposal = queries.proposal(c, chosen["agent_run_id"])
        ctx = ToolContext(user_id=user["user_id"], agent="athena", as_of=pd.Timestamp.now(tz="Asia/Kolkata"),
                          horizon=chosen["horizon"], source_run_id=chosen["source_run_id"])
        registry = {v.id: v for v in readers._user_registry(ctx, c)[0]}      # the values the reviewed run traded with
        tree = queries.tree(c, chosen["agent_run_id"], chosen["state"])
        context = {
            "reviews": reviews, "run": chosen, "steps": steps, "proposal": proposal, "status": status, "horizon": horizon,
            "talk": queries.talk(chosen, steps, proposal, AGENT_LIMITS),
            "params": queries.parameters(chosen["state"], registry, proposal, chosen["horizon"]),
            "tree": queries.tree_layout(tree, proposal),
            "figures": queries.deck_figures(c, chosen, steps), "limits": AGENT_LIMITS, "note": note, "model": LLM["model"],
        }
    return page(request, user, "aideck", "aideck.html", **context)


@app.post("/aideck/decide")
def aideck_decide(request: Request, proposal_id: int = Form(...), agent_run_id: int = Form(...),
                  action: str = Form(...), comment: str = Form(""), value: str = Form("")):
    """The owner's decision on a waiting proposal. Hidden from a reviewer on the page and refused here too (WEB-011)."""
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if user["role"] not in CAN_TRADE:
        return RedirectResponse(f"/aideck?id={agent_run_id}&note=A+read-only+reviewer+cannot+decide+a+proposal.", status_code=303)
    try:
        edited = float(value) if action == "edit" and value.strip() else None
        with user_session(user["user_id"]) as c:
            done = approval.decide(c, user["user_id"], proposal_id, action, decided_by=user["username"],
                                   comment=comment.strip() or None, value=edited)
        note = f"Proposal {proposal_id}: {done['status'].replace('_', ' ')}."
    except (approval.DecisionRefused, ValueError) as problem:
        note = f"Nothing changed: {problem}"
    return RedirectResponse(f"/aideck?id={agent_run_id}&note={quote_plus(note)}", status_code=303)


@app.get("/{name}", response_class=HTMLResponse)
def not_built_yet(request: Request, name: str):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if name not in PAGES:
        return page(request, user, "", "soon.html", title="Page not found", note="There is no page at this address.")
    return page(request, user, name, "soon.html", title=name.capitalize(),
                note="This page is built in a later layer.")
