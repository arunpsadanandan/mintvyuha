"""The web application (FSD section 12).  Run:  python -m mintvyuha.cli web

Every page works the same way: find the signed-in user from the session cookie (system connection),
then read that user's data inside user_session, where the database itself enforces what they may see.
"""
import json
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from mintvyuha.agents import approval
import pandas as pd

from mintvyuha.config import AGENTS as AGENT_LIMITS
from mintvyuha.config import LLM
from mintvyuha.data.db import connect, user_session
from mintvyuha.tools import readers
from mintvyuha.tools.base import ToolContext
from mintvyuha.web import auth, queries

HERE = Path(__file__).parent
COOKIE = "mv_session"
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
templates.env.filters["pretty"] = lambda value: json.dumps(value, indent=1, default=str)
templates.env.filters["ist"] = lambda t, fmt: t.astimezone(IST).strftime(fmt)   # times are shown in IST


def signed_in(request: Request) -> dict | None:
    with connect() as conn:
        return auth.user_for(conn, request.cookies.get(COOKIE))


def page(request: Request, user: dict, name: str, template: str, **context) -> HTMLResponse:
    now = datetime.now(IST)
    with user_session(user["user_id"]) as c:               # the badge beside AI Deck in the sidebar (WEB-003)
        waiting = queries.waiting_proposals(c)
    return templates.TemplateResponse(request, template, {
        "user": user, "active": name, "can_trade": user["role"] in CAN_TRADE, "waiting": waiting,
        "clock": now.strftime("%a %d %b · %H:%M IST"), **context})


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
    response = RedirectResponse("/portfolio", status_code=303)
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
    return RedirectResponse("/portfolio", status_code=303)


@app.get("/portfolio", response_class=HTMLResponse)
def portfolio(request: Request, tab: str = "holdings", run: int | None = None, offset: int = 0):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    tab = tab if tab in ("holdings", "orders") else "holdings"
    with user_session(user["user_id"]) as c:
        all_runs = queries.runs(c)
        chosen = next((r for r in all_runs if r["run_id"] == run), all_runs[0] if all_runs else None)
        if chosen is None:
            return page(request, user, "portfolio", "portfolio.html", runs=[], run=None, tab=tab)
        rows = queries.holdings(c, chosen)
        order_rows, order_total = queries.orders(c, chosen, max(0, offset))
        context = {
            "runs": all_runs, "run": chosen, "tab": tab,
            "holdings": rows[:queries.PAGE], "holding_total": len(rows), "tiles": queries.holding_tiles(rows, chosen),
            "orders": order_rows, "order_total": order_total, "order_tiles": queries.order_tiles(c, chosen),
            "offset": max(0, offset), "page_size": queries.PAGE,
        }
    return page(request, user, "portfolio", "portfolio.html", **context)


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
