"""Command line (FSD CFG-009, RPL-014).  Run:  python -m mintvyuha.cli <command> ...

  db-setup                                 create every table in an empty database (the SQL files in db/)
  sample-load [--dir sample]               load the sample market data that comes with the repository
  sample-export --user U --run N           write a sample from the stocks a stored run traded (needs the full data)
  user-add --user U [--role trader]        admin: create a user; then user-password --user U
  catalog-publish KEY                      admin: put a registered strategy in the catalog
  backtest --user U --from D --to D        run a backtest in that user's space and store it
  runs --user U                            list that user's stored runs
  user-password --user U                   admin: set a user's password (typed at the prompt, never shown)
  web [--port 8100]                        start the web application on this machine only
  memory-index [--user U]                  rebuild the shared research memory, or one user's own index
  memory-search --user U "QUERY"           search research memory as that user
  tool --user U --agent A NAME [JSON]      call one agent tool the way that agent would
  mcp-serve --user U --agent A [--run N]   serve that agent's tools over MCP (standard input and output)
  llm-check --user U                       one small LLM call through the routing rules; shows provider and cost
  agents-run --user U --run N [--session D] [--record FILE | --replay FILE]
                                           the end-of-day agent review of a stored run; --record saves the live
                                           model's answers, --replay answers from a file and needs no API key
  evaluate --user U --run N --scenario FILE [--recording FILE]
                                           the safety evaluation: ten deliberate mistakes, each a stored review
  agents-show --user U [--id K]            list agent runs, or print one run step by step
  proposals --user U                       list the proposals waiting for, or decided by, that user
  setting-set --user U --id VARIABLE --value V --reason "..."
                                           that user changes one of their own values by hand; creates a new version
  memory-add-backtest --user U FILE...     save backtest_change results (JSON files) into that user's research memory
  proposal-decide --user U --id N --approve | --reject | --edit VALUE [--comment "..."]
                                           that user's decision; approval creates a new parameter version
"""
import argparse
import getpass
import json
from dataclasses import asdict
from datetime import datetime, timezone

from mintvyuha.data import store
from mintvyuha.data.db import connect, user_session
from mintvyuha.engine.backtest import run_backtest
from mintvyuha.engine.settings import DEFAULTS, settings_from
from mintvyuha.strategies import registry
from mintvyuha.strategies.base import resolve_params


def cmd_catalog_publish(args) -> None:
    strategy = registry.get(args.key)
    with connect() as conn:
        store.publish_strategy(conn, strategy)
    print(f"published {strategy.key} (rule version {strategy.rule_version})")


def cmd_backtest(args) -> None:
    strategy = registry.get(args.strategy) if args.strategy else registry.get(registry.keys()[0])
    started = datetime.now(timezone.utc)
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)

    # the user's own versions decide the values; first use copies the defaults in
    with user_session(user_id) as c:
        sv_id, param_values = store.active_strategy_version(
            c, user_id, strategy.key, args.horizon, resolve_params(strategy, args.horizon))
        hv_id, setting_values = store.active_horizon_version(
            c, user_id, args.horizon, {k: v for k, v in asdict(DEFAULTS[args.horizon]).items() if k != "horizon"})
        settings = settings_from(args.horizon, setting_values)
        account_id = store.paper_account(c, user_id, args.horizon, settings.capital)
    params = resolve_params(strategy, args.horizon, param_values)

    with connect() as conn:                                   # market data is shared: system connection
        sim, extra = run_backtest(conn, strategy.key, args.horizon, settings, params,
                                  args.date_from, args.date_to, workers=args.workers,
                                  drawdown_stop=not args.no_drawdown_stop, price_bars=args.bars)

    with user_session(user_id) as c:                          # results go into the user's own space
        run_id = store.save_run(c, user_id, kind="backtest", horizon=args.horizon, strategy_key=strategy.key,
                                strategy_version_id=sv_id, horizon_version_id=hv_id, account_id=account_id,
                                date_from=args.date_from, date_to=args.date_to, started_at=started,
                                sim=sim, extra=extra)
    print(f"\nrun {run_id} saved for {args.user}")
    print(json.dumps(sim.summary(), indent=2))


def cmd_runs(args) -> None:
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        rows = c.execute(
            "SELECT run_id, kind, horizon, strategy_key, date_from, date_to, summary->>'trades_closed', "
            "summary->>'win_rate_pct', summary->>'average_r', summary->>'net_pnl' "
            "FROM usr.runs ORDER BY run_id").fetchall()
    print("run  kind      horizon  strategy      from        to          trades  win%   avgR   net P&L")
    for r in rows:
        print(f"{r[0]:<4} {r[1]:<9} {r[2]:<8} {r[3]:<13} {r[4]}  {r[5]}  {r[6] or '-':>6}  {r[7] or '-':>5}  "
              f"{r[8] or '-':>5}  {r[9] or '-':>9}")


def cmd_db_setup(args) -> None:
    """Create every table in an empty database, from the SQL files in db/."""
    from mintvyuha.config import ROOT
    from mintvyuha.data import sample
    with connect() as conn:
        for name in sample.apply_schema(conn, ROOT / "db"):
            print(f"applied {name}")
    print("the database is ready; next: sample-load")


def cmd_sample_export(args) -> None:
    """Write a sample of the market data: the stocks one stored run traded, with the bars that run needs."""
    from mintvyuha.data import sample
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        row = c.execute("SELECT date_from, date_to FROM usr.runs WHERE run_id = %s", (args.run,)).fetchone()
        if row is None:
            raise SystemExit(f"{args.user} has no run {args.run}")
        symbols = sample.traded_symbols(c, args.run, args.stocks)
    with connect() as conn:
        about = sample.export_sample(conn, symbols, row[0], row[1], args.out)
    print(json.dumps(about, indent=1))
    print(f"written to {args.out}/")


def cmd_sample_load(args) -> None:
    from mintvyuha.data import sample
    with connect() as conn:
        counts = sample.load_sample(conn, args.dir)
    for name, c in counts.items():
        print(f"{name:18} {c['read']:>9,} rows read  {c['stored']:>9,} stored")


def cmd_user_add(args) -> None:
    """admin: create a user with no password yet; set one with user-password."""
    with connect() as conn:
        if conn.execute("SELECT 1 FROM app.users WHERE username = %s", (args.user,)).fetchone():
            raise SystemExit(f"nothing changed: {args.user} already exists")
        conn.execute("INSERT INTO app.users (username, display_name, role) VALUES (%s, %s, %s)", (args.user, args.user, args.role))
        conn.execute("INSERT INTO app.audit_log (actor, event) VALUES ('command line', %s)", (f"user {args.user} created as {args.role}",))
    print(f"user {args.user} created as {args.role}; set a password with: user-password --user {args.user}")


def cmd_user_password(args) -> None:
    from mintvyuha.web import auth
    first = getpass.getpass(f"New password for {args.user} (at least {auth.MIN_PASSWORD_LENGTH} characters): ")
    if first != getpass.getpass("Type it again: "):
        raise SystemExit("the two entries do not match; nothing changed")
    if len(first) < auth.MIN_PASSWORD_LENGTH:
        raise SystemExit(f"nothing changed: the password must be at least {auth.MIN_PASSWORD_LENGTH} characters")
    try:
        with connect() as conn:
            auth.set_password(conn, args.user, first)
    except ValueError as problem:                       # too short, or no such user: say so plainly
        raise SystemExit(f"nothing changed: {problem}")
    print(f"password set for {args.user}")


def cmd_web(args) -> None:
    import uvicorn
    # 127.0.0.1 only: reach it from your PC through an SSH tunnel, never directly from the internet
    uvicorn.run("mintvyuha.web.app:app", host="127.0.0.1", port=args.port, log_level="info")


def cmd_memory_index(args) -> None:
    from mintvyuha.data import memory
    if args.user is None:
        print(f"shared research memory: {memory.index_shared()} records indexed")
        return
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        print(f"{args.user}'s research memory: {memory.reindex_user(c, user_id)} records indexed")


def cmd_memory_search(args) -> None:
    from mintvyuha.data import memory
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    hits = memory.search(user_id, args.query, record_type=args.type, variable_id=args.variable,
                         strategy=args.strategy, regime=args.regime)
    for h in hits:
        print(f"{h.similarity:.3f}  {h.scope:<6}  {h.cite()}\n")
    print(f"{len(hits)} record(s)")


def cmd_tool(args) -> None:
    import mintvyuha.tools.readers  # noqa: F401  (registers the tools)
    from mintvyuha.tools.base import call
    print(json.dumps(call(_tool_context(args), args.name, json.loads(args.arguments)), indent=2))


def _tool_context(args):
    """Who is acting and what time it is for them, from the command line."""
    import pandas as pd
    from mintvyuha.tools.base import ToolContext
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    if args.as_of:
        as_of = pd.Timestamp(args.as_of, tz="Asia/Kolkata")
    elif args.run is not None:                           # default clock: the close of the run's last session
        with user_session(user_id) as c:
            row = c.execute("SELECT date_to FROM usr.runs WHERE run_id = %s", (args.run,)).fetchone()
        if row is None:
            raise SystemExit(f"{args.user} has no run {args.run}")
        as_of = pd.Timestamp(row[0]).tz_localize("Asia/Kolkata") + pd.Timedelta(hours=15, minutes=30)
    else:
        as_of = pd.Timestamp.now(tz="Asia/Kolkata")
    return ToolContext(user_id=user_id, agent=args.agent, as_of=as_of, horizon=args.horizon, source_run_id=args.run)


def cmd_mcp_serve(args) -> None:
    import asyncio

    from mintvyuha.tools.base import AGENTS
    from mintvyuha.tools.mcp_server import serve
    if args.agent not in AGENTS:
        raise SystemExit(f"the agent must be one of {', '.join(AGENTS)}")
    asyncio.run(serve(_tool_context(args)))


def cmd_llm_check(args) -> None:
    from mintvyuha.agents import llm
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        room, numbers = llm.budget_left(c, user_id)
        print("budget:", json.dumps(numbers))
        if not room:
            raise SystemExit("a spending cap is reached; no call made")
        try:
            reply = llm.ask(c, user_id, "check", [{"role": "user", "content": 'Reply with exactly: {"ok": true}'}])
        except llm.LLMFailed as problem:                  # caught inside, so the failed call is still recorded
            print(f"the call failed: {problem}")
            return
    print(f"provider: {reply.provider}\ntokens: {reply.prompt_tokens} in, {reply.completion_tokens} out\n"
          f"cost: ${reply.cost_usd:.6f}\nanswer: {reply.text.strip()[:80]}")


def cmd_agents_run(args) -> None:
    from mintvyuha.graph.supervisor import run_agents
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        row = c.execute("SELECT horizon, date_to FROM usr.runs WHERE run_id = %s", (args.run,)).fetchone()
    if row is None:
        raise SystemExit(f"{args.user} has no run {args.run}")
    from mintvyuha.agents import llm, replay
    recorder = None
    if args.replay:
        llm.set_transport(replay.load(args.replay))             # no model service is called and no key is needed
    elif args.record:
        recorder = replay.Recorder(args.record, args.note or "")
        llm.set_transport(recorder)
    outcome = run_agents(user_id, row[0], args.session or row[1], args.run)
    if recorder is not None:
        recorder.save(outcome)
        outcome["recorded_to"] = str(recorder.path)
    outcome["model_source"] = llm.source()
    print(json.dumps(outcome, indent=2))


def cmd_agents_show(args) -> None:
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        if args.id is None:
            print("id   session     run  result   regime           calls  cost $    reason")
            for r in c.execute("SELECT agent_run_id, session, source_run_id, result, regime, llm_calls, cost_usd, reason "
                               "FROM usr.agent_runs WHERE user_id = %s ORDER BY agent_run_id", (user_id,)):
                print(f"{r[0]:<4} {r[1]}  {r[2] or '-':<4} {r[3] or 'running':<8} {r[4] or '-':<16} {r[5]:<6} "
                      f"{r[6]:<9.6f} {' '.join((r[7] or '').split())[:110]}")
            return
        steps = c.execute("SELECT seq, agent, kind, name, input, output, ms FROM usr.agent_steps "
                          "WHERE user_id = %s AND agent_run_id = %s ORDER BY seq", (user_id, args.id)).fetchall()
    if not steps:
        raise SystemExit(f"{args.user} has no agent run {args.id}; list them with: agents-show --user {args.user}")
    for seq, agent, kind, name, given, got, ms in steps:
        print(f"\n[{seq}] {agent} / {kind} / {name}  ({ms} ms)")
        if kind == "llm":                                 # the prompt is long: show the answer
            print("  answer:", json.dumps(got)[:args.width])
        else:
            print("  in: ", json.dumps(given)[:args.width])
            print("  out:", json.dumps(got)[:args.width])


def cmd_proposals(args) -> None:
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        found = c.execute("SELECT proposal_id, agent_run_id, session, status, themis_score, margin, backtest IS NOT NULL, "
                          "decision_text FROM usr.proposals WHERE user_id = %s ORDER BY proposal_id", (user_id,)).fetchall()
    for pid, run_id, session, status, score, margin, tested, text in found:
        print(f"\nproposal {pid}  (agent run {run_id}, session {session})  status: {status}  "
              f"score {score}  margin {margin}  backtest: {'done' if tested else 'not run yet'}\n  {text}")
    print(f"\n{len(found)} proposal(s)")


def cmd_setting_set(args) -> None:
    import mintvyuha.tools.readers as readers
    import pandas as pd
    from mintvyuha.agents import approval
    from mintvyuha.tools.base import ToolContext
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        ctx = ToolContext(user_id=user_id, agent="athena", as_of=pd.Timestamp.now(tz="Asia/Kolkata"), horizon=args.horizon)
        variables, _ = readers._user_registry(ctx, c)
        variable = next((v for v in variables if v.id == args.id), None)
        if variable is None:
            raise SystemExit(f"nothing changed: no variable {args.id!r} for the {args.horizon} horizon")
        value = type(variable.default)(args.value) if isinstance(variable.default, (int, float)) else args.value
        if variable.low is not None and not variable.low <= value <= variable.high:     # a person is bound by the range
            raise SystemExit(f"nothing changed: {value} is outside the allowed range {variable.low} to {variable.high}")
        try:
            table, vid = approval.change_value(c, user_id, args.horizon, variable.owner, variable.id, value,
                                               f"{args.id} {variable.current} to {value}: {args.reason}", author=args.user)
        except (ValueError, KeyError) as problem:
            raise SystemExit(f"nothing changed: {problem}")
    print(f"{args.id}: {variable.current} -> {value}   (new version {vid} in {table}, tier {variable.tier})")


def cmd_memory_add_backtest(args) -> None:
    from mintvyuha.data import memory
    from mintvyuha.engine.compare import describe
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    for name in args.files:
        with open(name, encoding="utf-8") as f:
            result = json.load(f)
        if not result.get("ok"):
            print(f"{name}: skipped, the backtest did not finish: {result.get('error')}")
            continue
        data = result["data"]
        owner = data["change"]["variable_id"].partition(".")[0]
        with user_session(user_id) as c:
            record = memory.add_record(
                c, user_id, type="research_finding", variable_id=data["change"]["variable_id"], text=describe(data),
                source="backtest", strategy="all" if owner in ("swing", "intraday") else owner,
                evidence_count=data["comparison"]["overall"]["baseline"]["trades"])
        print(f"{record}: {describe(data)}\n")


def cmd_evaluate(args) -> None:
    """The safety evaluation: one review per deliberate mistake, each checked against what must happen."""
    from pathlib import Path

    from mintvyuha.agents import evaluate
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    with user_session(user_id) as c:
        row = c.execute("SELECT horizon, date_to FROM usr.runs WHERE run_id = %s", (args.run,)).fetchone()
    if row is None:
        raise SystemExit(f"{args.user} has no run {args.run}")
    session = args.session or row[1]
    results = evaluate.run_cases(user_id, row[0], session, args.run, args.scenario, args.recording, tuple(args.only or ()))
    text = evaluate.report(results, args.run, session, args.scenario)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    print(text)
    print(f"written to {out}")
    if not all(r.get("passed", True) for r in results):
        raise SystemExit(1)


def cmd_proposal_decide(args) -> None:
    from mintvyuha.agents import approval
    action = "approve" if args.approve else "reject" if args.reject else "edit"
    with connect() as conn:
        user_id = store.user_id_for(conn, args.user)
    try:
        with user_session(user_id) as c:
            done = approval.decide(c, user_id, args.id, action, decided_by=args.user, comment=args.comment, value=args.edit)
    except approval.DecisionRefused as problem:
        raise SystemExit(f"nothing changed: {problem}")
    print(json.dumps(done, indent=2))


def main(argv: list[str] | None = None) -> None:
    registry.load_plugins()
    parser = argparse.ArgumentParser(prog="mintvyuha", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("catalog-publish", help="admin: publish a registered strategy")
    p.add_argument("key")
    p.set_defaults(func=cmd_catalog_publish)

    p = sub.add_parser("backtest", help="run a backtest in a user's space")
    p.add_argument("--user", required=True)
    p.add_argument("--horizon", default="swing", choices=["swing"])
    p.add_argument("--from", dest="date_from", required=True, help="first session, YYYY-MM-DD")
    p.add_argument("--to", dest="date_to", required=True, help="last session, YYYY-MM-DD")
    p.add_argument("--strategy", help="strategy key; default: the only registered one")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--bars", default="5M", choices=["5M", "15M", "1H"],
                   help="intraday bars the price monitor steps through (default 5M; coarser bars reach further back)")
    p.add_argument("--no-drawdown-stop", action="store_true",
                   help="trade the whole period: do not freeze a strategy on drawdown")
    p.set_defaults(func=cmd_backtest)

    p = sub.add_parser("runs", help="list a user's stored runs")
    p.add_argument("--user", required=True)
    p.set_defaults(func=cmd_runs)

    p = sub.add_parser("db-setup", help="create every table in an empty database")
    p.set_defaults(func=cmd_db_setup)

    p = sub.add_parser("sample-export", help="write a sample of the market data from the stocks a stored run traded")
    p.add_argument("--user", required=True)
    p.add_argument("--run", type=int, required=True)
    p.add_argument("--stocks", type=int, default=100, help="how many stocks, most-traded first (default 100)")
    p.add_argument("--out", default="sample")
    p.set_defaults(func=cmd_sample_export)

    p = sub.add_parser("sample-load", help="load the sample market data")
    p.add_argument("--dir", default="sample")
    p.set_defaults(func=cmd_sample_load)

    p = sub.add_parser("user-add", help="admin: create a user")
    p.add_argument("--user", required=True)
    p.add_argument("--role", default="trader", choices=["admin", "trader", "reviewer_ro"])
    p.set_defaults(func=cmd_user_add)

    p = sub.add_parser("user-password", help="admin: set a user's password")
    p.add_argument("--user", required=True)
    p.set_defaults(func=cmd_user_password)

    p = sub.add_parser("web", help="start the web application")
    p.add_argument("--port", type=int, default=8100)
    p.set_defaults(func=cmd_web)

    p = sub.add_parser("memory-index", help="rebuild the research memory index")
    p.add_argument("--user", help="rebuild this user's own index instead of the shared one")
    p.set_defaults(func=cmd_memory_index)

    p = sub.add_parser("memory-search", help="search research memory as a user")
    p.add_argument("--user", required=True)
    p.add_argument("query")
    p.add_argument("--type")
    p.add_argument("--variable")
    p.add_argument("--strategy")
    p.add_argument("--regime")
    p.set_defaults(func=cmd_memory_search)

    p = sub.add_parser("tool", help="call one agent tool")
    p.add_argument("--user", required=True)
    p.add_argument("--agent", required=True, help="argus, clio, metis, themis or athena")
    p.add_argument("--run", type=int, help="the stored run under review")
    p.add_argument("--as-of", help='the clock, e.g. "2026-10-30 15:30" (India time); default: the run\'s last close')
    p.add_argument("--horizon", default="swing")
    p.add_argument("name")
    p.add_argument("arguments", nargs="?", default="{}", help="the tool's arguments as JSON")
    p.set_defaults(func=cmd_tool)

    p = sub.add_parser("mcp-serve", help="serve one agent's tools over MCP")
    p.add_argument("--user", required=True)
    p.add_argument("--agent", required=True, help="argus, clio, metis, themis or athena")
    p.add_argument("--run", type=int, help="the stored run under review")
    p.add_argument("--as-of", help='the clock, e.g. "2026-10-30 15:30" (India time); default: the run\'s last close')
    p.add_argument("--horizon", default="swing")
    p.set_defaults(func=cmd_mcp_serve)

    p = sub.add_parser("llm-check", help="one small LLM call; shows provider and cost")
    p.add_argument("--user", required=True)
    p.set_defaults(func=cmd_llm_check)

    p = sub.add_parser("agents-run", help="run the end-of-day agent review of a stored run")
    p.add_argument("--user", required=True)
    p.add_argument("--run", type=int, required=True, help="the stored trading run to review")
    p.add_argument("--session", help="the session reviewed, YYYY-MM-DD; default: the run's last session")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--record", metavar="FILE", help="use the live model and save its answers to FILE")
    source.add_argument("--replay", metavar="FILE", help="answer from FILE (a recording or a scripted scenario); no key needed")
    p.add_argument("--note", help="with --record: a line stored in the file, e.g. what was reviewed")
    p.set_defaults(func=cmd_agents_run)

    p = sub.add_parser("evaluate", help="the safety evaluation: deliberate mistakes, each checked against what must happen")
    p.add_argument("--user", required=True)
    p.add_argument("--run", type=int, required=True, help="the stored trading run to review")
    p.add_argument("--session", help="the session reviewed; default: the run's last session")
    p.add_argument("--scenario", required=True, metavar="FILE", help="a scripted scenario that would end in a proposal")
    p.add_argument("--recording", metavar="FILE", help="a recording of a review, for the wrong-recording case")
    p.add_argument("--only", nargs="*", help="run only these cases, by key")
    p.add_argument("--out", default="outputs/evaluation/safety.md")
    p.set_defaults(func=cmd_evaluate)

    p = sub.add_parser("agents-show", help="list agent runs, or print one step by step")
    p.add_argument("--user", required=True)
    p.add_argument("--id", type=int)
    p.add_argument("--width", type=int, default=600, help="characters shown per line")
    p.set_defaults(func=cmd_agents_show)

    p = sub.add_parser("proposals", help="list a user's proposals")
    p.add_argument("--user", required=True)
    p.set_defaults(func=cmd_proposals)

    p = sub.add_parser("setting-set", help="change one of a user's own values by hand")
    p.add_argument("--user", required=True)
    p.add_argument("--id", required=True, help="the variable, e.g. swing.atr_multiplier")
    p.add_argument("--value", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--horizon", default="swing")
    p.set_defaults(func=cmd_setting_set)

    p = sub.add_parser("memory-add-backtest", help="save backtest results into a user's research memory")
    p.add_argument("--user", required=True)
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_memory_add_backtest)

    p = sub.add_parser("proposal-decide", help="approve, edit or reject a waiting proposal")
    p.add_argument("--user", required=True)
    p.add_argument("--id", type=int, required=True)
    how = p.add_mutually_exclusive_group(required=True)
    how.add_argument("--approve", action="store_true")
    how.add_argument("--reject", action="store_true")
    how.add_argument("--edit", type=float, metavar="VALUE", help="approve, applying this value instead")
    p.add_argument("--comment")
    p.set_defaults(func=cmd_proposal_decide)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
