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
from mintvyuha.web import auth, dash, planner, queries, settings_page, trade_view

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


# the newest change among the static files: added to their links so a browser never shows a page with an old stylesheet
templates.env.globals["asset"] = int(max(f.stat().st_mtime for f in (HERE / "static").iterdir()))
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
        owners = [r[0] for r in c.execute(                     # whose space a reviewer is reading (USR-003)
            "SELECT o.username FROM app.reviewer_grants g JOIN app.users o ON o.user_id = g.owner_id "
            "WHERE g.reviewer_id = %s AND g.expires_at > now() ORDER BY 1", (user["user_id"],)).fetchall()] \
            if user["role"] == "reviewer_ro" else []
    context.setdefault("run", viewed(request, context["runs"]))
    return templates.TemplateResponse(request, template, {
        "user": user, "active": name, "can_trade": user["role"] in CAN_TRADE, "waiting": waiting, "path": request.url.path,
        "reading": owners,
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
        context = {"runs": all_runs, "run": chosen, "heat": dash.completion(c, chosen["date_to"] if chosen else None),
                   "jobs": dash.jobs(c, job_day),
                   "job_day": job_day, "job_days": days}
        if chosen is not None:
            context["o"] = dash.overview(c, chosen, all_runs)
            context["accounts"] = dash.accounts(c, context["o"]["run"])
    return page(request, user, "dashboard", "dashboard.html", **context)


@app.get("/portfolio", response_class=HTMLResponse)
def portfolio(request: Request, tab: str | None = None, run: int | None = None, offset: int = 0, q: str = "", account: str = "",
              broker: str = "", horizon: str = "", pnl: str = "", source: str = "", side: str = "", status: str = "",
              sort: str = "", dir: str = "desc", export: str = "", session: str = "", strategy: str = ""):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    tabs = ("holdings", "orders", "picks")
    tab = tab if tab in tabs else request.cookies.get(TAB_COOKIE, "holdings")     # last tab used (PRT-001)
    tab = tab if tab in tabs else "holdings"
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
                             "status", "source", "pnl", "pnl_r", "note"), everything)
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
            "pick_all": c.execute("SELECT count(*) FROM usr.plans WHERE run_id = %s", (chosen["run_id"],)).fetchone()[0],
        }
        if tab == "picks":
            days = queries.pick_sessions(c, chosen)
            day = next((d for d in days if str(d) == session), None) if session != "all" else None
            day = day or (days[0] if days and session != "all" else None)
            found, total, counts = queries.picks(c, chosen, day, strategy, status, q, offset)
            context["f"]["strategy"] = strategy
            context.update(picks=found, pick_total=total, pick_counts=counts, pick_days=days, pick_day=day,
                           pick_strategies=[r[0] for r in c.execute(
                               "SELECT DISTINCT strategy_key FROM usr.plans WHERE run_id = %s ORDER BY 1", (chosen["run_id"],))])
    response = page(request, user, "portfolio", "portfolio.html", **context)
    response.set_cookie(TAB_COOKIE, tab, httponly=True, samesite="lax", max_age=365 * 24 * 3600)
    return response


@app.get("/portfolio/trade", response_class=HTMLResponse)
def trade(request: Request, plan: int | None = None, position: int | None = None, back: str = "/portfolio"):
    """One pick's life cycle: planned, ordered, entered, every stop and target move, exit (PRT-006)."""
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    with user_session(user["user_id"]) as c:
        found = queries.trade(c, plan, position)
        found = found and trade_view.enrich(c, found)
    if found is None:
        return RedirectResponse("/portfolio", status_code=303)
    back = back if back.startswith("/") and not back.startswith("//") else "/portfolio"
    return page(request, user, "planners" if back.startswith("/planners") else "portfolio", "trade.html", t=found, back=back)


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
def aideck(request: Request, id: int | None = None, note: str | None = None, status: str = "", horizon: str = "",
           source: str = ""):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    with user_session(user["user_id"]) as c:
        chosen = queries.agent_run(c, id) if id is not None else None
        if source not in ("live", "recorded", "scripted", "all"):      # not chosen: the kind of the review opened, else live
            source = ((chosen["state"] or {}).get("model_source") or {}).get("kind", "live") if chosen else "live"
        reviews = queries.agent_runs(c, status, horizon, "" if source == "all" else source)
        if chosen is None and reviews:
            chosen = queries.agent_run(c, reviews[0]["agent_run_id"])
        if chosen is None:
            return page(request, user, "aideck", "aideck.html", reviews=reviews, run=None, note=note,
                        status=status, horizon=horizon, source=source)
        steps = queries.agent_steps(c, chosen["agent_run_id"])
        proposal = queries.proposal(c, chosen["agent_run_id"])
        ctx = ToolContext(user_id=user["user_id"], agent="athena", as_of=pd.Timestamp.now(tz="Asia/Kolkata"),
                          horizon=chosen["horizon"], source_run_id=chosen["source_run_id"])
        registry = {v.id: v for v in readers._user_registry(ctx, c)[0]}      # the values the reviewed run traded with
        tree = queries.tree(c, chosen["agent_run_id"], chosen["state"])
        context = {
            "reviews": reviews, "run": chosen, "steps": steps, "proposal": proposal, "status": status, "horizon": horizon, "source": source,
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


# ------------------------------------------------------------------ Planners (FSD section 12.3)
def _planner_note(tab: str, text: str, key: str = "") -> RedirectResponse:
    return RedirectResponse(f"/planners?tab={tab}" + (f"&key={key}" if key else "") + f"&note={quote_plus(text)}", status_code=303)


@app.get("/planners", response_class=HTMLResponse)
def planners(request: Request, tab: str = "swing", key: str = "", note: str | None = None):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if tab == "picks":                                         # the picks list lives on the Portfolio page
        return RedirectResponse("/portfolio?tab=picks", status_code=303)
    tab = tab if tab in ("intraday", "swing", "strategies") else "swing"
    with user_session(user["user_id"]) as c:
        all_runs = queries.runs(c)
        chosen = viewed(request, all_runs)
        listing = planner.catalog(c)
        context = {"runs": all_runs, "run": chosen, "tab": tab, "note": note, "catalog": listing,
                   "versions": {h: (c.execute("SELECT max(version_no) FROM usr.horizon_versions WHERE horizon = %s",
                                              (h,)).fetchone()[0] or 0) for h in ("intraday", "swing")}}
        if tab == "strategies":
            first = (listing["enabled"] or listing["available"] or [{"key": ""}])[0]["key"]
            context["s"] = planner.strategy_page(c, key or first)
            context["mine"] = bool(context["s"]) and any(e["key"] == context["s"]["key"] for e in listing["enabled"])
        else:
            context["h"] = planner.horizon_page(c, tab)
            context["dry"] = planner.dry_run(c, chosen, tab)
    return page(request, user, "planners", "planners.html", **context)


@app.post("/planners/save")
async def planners_save(request: Request):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    form = {k: str(v) for k, v in (await request.form()).items()}
    horizon = form.pop("horizon", "")
    if user["role"] not in CAN_TRADE:
        return _planner_note(horizon, "Your role is read-only, so nothing was saved.")
    try:
        with user_session(user["user_id"]) as c:
            number = planner.save_horizon(c, user["user_id"], horizon, form, form.get("reason", ""), user["username"])
    except planner.SaveRefused as refused:
        return _planner_note(horizon, f"Not saved: {refused}")
    return _planner_note(horizon, f"Saved as version {number}. Plans made from now on use it; open trades are not changed.")


@app.post("/planners/restore")
def planners_restore(request: Request, horizon: str = Form(...), version: int = Form(...)):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if user["role"] not in CAN_TRADE:
        return _planner_note(horizon, "Your role is read-only, so nothing was restored.")
    try:
        with user_session(user["user_id"]) as c:
            number = planner.restore_horizon(c, user["user_id"], horizon, version, user["username"])
    except planner.SaveRefused as refused:
        return _planner_note(horizon, f"Not restored: {refused}")
    return _planner_note(horizon, f"Version {version} restored as version {number}.")


@app.post("/planners/strategy")
def planners_strategy(request: Request, action: str = Form(...), key: str = Form(...), param: str = Form(""),
                      swing: str = Form(""), intraday: str = Form(""), reason: str = Form("")):
    """Enable a strategy, save one parameter, or reset to the catalog defaults. Each is a new version in the user's own space."""
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if user["role"] not in CAN_TRADE:
        return _planner_note("strategies", "Your role is read-only, so nothing was changed.", key)
    try:
        with user_session(user["user_id"]) as c:
            if action == "enable":
                planner.enable(c, user["user_id"], key)
                text = "Enabled: the catalog defaults were copied into your space as version 1."
            elif action == "save":
                saved = planner.save_parameter(c, user["user_id"], key, param, {"swing": swing, "intraday": intraday}, reason,
                                               user["username"])
                text = f"Saved {param}: {', '.join(saved)}. Each is a new version of your values."
            elif action == "reset":
                done = planner.reset_strategy(c, user["user_id"], key, user["username"])
                text = f"Reset to the catalog defaults for {' and '.join(done)}, as new versions."
            else:
                text = "Nothing was done: unknown action."
    except planner.SaveRefused as refused:
        return _planner_note("strategies", f"Not saved: {refused}", key)
    return _planner_note("strategies", text, key)


@app.get("/planners/export")
def planners_export(request: Request, key: str):
    """Export (PLR-021): the user's current values of one strategy as a JSON file."""
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    with user_session(user["user_id"]) as c:
        s = planner.strategy_page(c, key)
    if s is None:
        return RedirectResponse("/planners?tab=strategies", status_code=303)
    body = json.dumps({"strategy": s["key"], "rule_version": s["rule_version"], "versions": s["versions"], "values": s["values"]},
                      indent=1, default=str)
    return Response(body, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{s["key"]}_values.json"'})


# ------------------------------------------------------------------ Settings (FSD section 12.5)
def _settings_note(screen: str, text: str) -> RedirectResponse:
    return RedirectResponse(f"/settings?screen={screen}&note={quote_plus(text)}", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request, screen: str = "profile", key: str = "", note: str | None = None):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    mine, system = dict(settings_page.MINE), dict(settings_page.SYSTEM)
    if screen not in mine and not (screen in system and user["role"] == "admin"):
        screen = "profile"                                   # System pages are for the admin only (SET-001)
    token_id = auth._session_id(request.cookies.get(COOKIE, ""))
    context = {"screen": screen, "note": note, "mine": settings_page.MINE, "system": settings_page.SYSTEM,
               "heading": (mine | system)[screen], "events": settings_page.EVENTS, "system_events": settings_page.SYSTEM_EVENTS}
    with user_session(user["user_id"]) as c:
        all_runs = queries.runs(c)
        chosen = viewed(request, all_runs)
        context.update(runs=all_runs, run=chosen)
        if screen == "broker":
            context["d"] = settings_page.broker(c, chosen)
        elif screen == "agents":
            context["d"] = settings_page.agents(c, user["user_id"])
        elif screen == "guardrails":
            context["d"] = settings_page.guardrails(c, chosen)
    if screen == "profile" or screen in system:
        with connect() as conn:                              # the system connection: users, catalog, loads; no trading data
            context["d"] = {"profile": lambda: settings_page.profile(conn, user, token_id),
                            "users": lambda: settings_page.users(conn), "catalog": lambda: settings_page.catalog(conn, key),
                            "data": lambda: settings_page.data(conn), "llm": lambda: settings_page.llm_page(conn),
                            "security": lambda: settings_page.security(conn), "setup": lambda: settings_page.setup(conn),
                            }.get(screen, dict)()
    return page(request, user, "settings", "settings.html", **context)


@app.post("/settings/do")
async def settings_do(request: Request):
    """Every change made on a Settings page. The role is checked before anything is touched."""
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    f = {k: str(v) for k, v in (await request.form()).items()}
    action, screen = f.get("action", ""), f.get("screen", "profile")
    token_id = auth._session_id(request.cookies.get(COOKIE, ""))
    try:
        if action in ("profile_save", "password_change", "sessions_others"):
            with connect() as conn:
                if action == "profile_save":
                    settings_page.save_profile(conn, user, f.get("display_name", ""), f.get("email", ""))
                    text = "Profile saved."
                elif action == "password_change":
                    settings_page.change_password(conn, user, f.get("current", ""), f.get("new", ""), f.get("confirm", ""), token_id)
                    text = "Password changed. Your other sessions were signed out."
                else:
                    text = f"{settings_page.sign_out_others(conn, user, token_id)} other session(s) signed out."
        elif action == "agents_save":
            if user["role"] not in CAN_TRADE:
                raise settings_page.Refused("your role is read-only")
            with user_session(user["user_id"]) as c:
                settings_page.save_agents(c, user["user_id"], f.get("enabled") == "on", f.get("day_usd", ""), f.get("month_usd", ""))
            text = "Agent settings saved."
        elif action == "account_link":
            if user["role"] not in CAN_TRADE:
                raise settings_page.Refused("your role is read-only")
            with user_session(user["user_id"]) as c:
                text = settings_page.link_account(c, user["user_id"], f.get("horizon", ""), f.get("allocated", ""))
        elif user["role"] != "admin":
            raise settings_page.Refused("this is a system setting, managed by the admin")
        elif action == "llm_test":
            with connect() as conn:
                text = settings_page.test_llm(conn, user)
        else:
            with connect() as conn:
                text = settings_page.admin_action(conn, user, action, f)
    except settings_page.Refused as refused:
        return _settings_note(screen, f"Not done: {refused}")
    return _settings_note(screen, text)


@app.get("/{name}", response_class=HTMLResponse)
def not_built_yet(request: Request, name: str):
    user = signed_in(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if name not in PAGES:
        return page(request, user, "", "soon.html", title="Page not found", note="There is no page at this address.")
    return page(request, user, name, "soon.html", title=name.capitalize(),
                note="This page is built in a later layer.")
