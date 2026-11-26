"""Paper trading of one horizon, session by session (FSD sections 8 and 9.2). No database, no strategy.

The simulator is given each session's watch-list and price bars. It arms and fills entries through the
gate, manages every open position with the horizon's exit rule, and keeps the cash book. The same class
serves a backtest and a replay; only where the plans and bars come from differs.
"""
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from mintvyuha.engine import broker
from mintvyuha.engine.exits import atr_trail, expand_target
from mintvyuha.engine.gate import check_entry
from mintvyuha.engine.planner import Plan
from mintvyuha.engine.settings import HorizonSettings

ACCOUNT = "(account)"       # the name under which whole-account stops are logged
EXIT_ORDER = {"stop": ("sl_m", "trailing_stop"), "target": ("limit", "target"), "max_holding": ("market", "max_holding")}


@dataclass
class Position:
    plan: Plan
    symbol: str
    direction: str
    qty: int
    entry_price: float
    entry_ts: Any
    initial_stop: float
    stop: float
    target: float
    r: float                              # initial risk per share: the unit profit is measured in
    charges: float
    sessions_held: int = 0
    status: str = "open"
    exit_price: float | None = None
    exit_ts: Any = None
    exit_reason: str | None = None
    pnl: float | None = None
    pnl_r: float | None = None
    events: list[dict] = field(default_factory=list)      # every stop and target change (EXE-038)


class Simulator:
    def __init__(self, s: HorizonSettings, quotas: dict[str, float] | None = None, drawdown_stop: bool = True):
        self.s = s
        self.quotas = quotas or {}            # strategy key -> capital allotted to it
        self.drawdown_stop = drawdown_stop    # False = the stop is switched off for this run
        self.strategies: dict[str, dict] = {} # per-strategy book: quota, reference, realised P&L, frozen or not
        self.stop_events: list[dict] = []     # every stop and every resume, once each
        # the outer limit on the whole account: only its owner can lift it
        self.account = {"reference": s.capital, "equity": s.capital, "frozen": False, "stopped_on": None}
        self.cash = s.capital
        self.open: dict[str, Position] = {}
        self.closed: list[Position] = []
        self.orders: list[dict] = []
        self.plan_log: list[dict] = []        # every plan of every session with what became of it
        self.equity_curve: list[tuple[Any, float]] = []

    # ------------------------------------------------------------------ one session
    def run_session(self, session, plans: list[Plan], intraday: dict[str, pd.DataFrame],
                    closes: dict[str, tuple[float, float]]) -> None:
        """`intraday`: symbol -> that session's price bars. `closes`: symbol -> (daily close, daily ATR)."""
        pending, outcome = {}, {}
        for p in plans:
            book = self._book(p.strategy_key)
            if self.account["frozen"]:        # the outer limit freezes every strategy
                outcome[p.symbol] = ["frozen", f"account frozen by its limit on {self.account['stopped_on']}"]
            elif book["frozen"]:              # frozen strategies are not armed at all; nothing is sent to the gate
                outcome[p.symbol] = ["frozen", f"strategy frozen by its drawdown stop on {book['stopped_on']}"]
            else:
                pending[p.symbol] = p
                outcome[p.symbol] = ["not_triggered", None]
        rank = {p.symbol: p.rank for p in plans}
        entries_today = 0

        frames = [b.assign(symbol=sym) for sym, b in intraday.items() if len(b)]
        if frames:
            bars = pd.concat(frames, ignore_index=True)
            bars["rank"] = bars["symbol"].map(rank).fillna(0)
            bars = bars.sort_values(["ts", "rank"])           # in time order; within one bar, best rank first
            for bar in bars.itertuples(index=False):
                pos = self.open.get(bar.symbol)
                if pos is not None:
                    self._manage(pos, bar)
                elif bar.symbol in pending:
                    plan = pending[bar.symbol]
                    price = broker.entry_fill(plan.direction, plan.entry, bar.open, bar.high, bar.low)
                    if price is None:
                        continue
                    del pending[bar.symbol]
                    refusal = self._refusal(plan, price, entries_today)
                    if refusal:
                        outcome[plan.symbol] = ["rejected", refusal]
                        self._order(bar.ts, plan, "buy" if plan.direction == "long" else "sell", "limit",
                                    plan.entry, None, "rejected", "plan_entry", refusal)
                        continue
                    self._enter(plan, price, bar)
                    outcome[plan.symbol] = ["entered", None]
                    entries_today += 1

        for p in plans:
            self.plan_log.append({"session": session, "plan": p, "status": outcome[p.symbol][0],
                                  "status_reason": outcome[p.symbol][1]})
        self._after_close(session, closes)

    # ------------------------------------------------------------------ pieces
    def _refusal(self, plan: Plan, price: float, entries_today: int) -> str | None:
        beyond_stop = price <= plan.stop if plan.direction == "long" else price >= plan.stop
        if beyond_stop:
            return "opened beyond the stop"                   # gap rule: never enter a trade already wrong
        return check_entry(plan.qty * price, self.s, cash=self.cash, open_count=len(self.open),
                           entries_today=entries_today,
                           frozen=self.account["frozen"] or self._book(plan.strategy_key)["frozen"])

    def _enter(self, plan: Plan, price: float, bar) -> None:
        cost = broker.charges(plan.qty * price, self.s)
        self.cash -= plan.qty * price + cost
        pos = Position(plan, plan.symbol, plan.direction, plan.qty, price, bar.ts, plan.stop, plan.stop,
                       plan.target, abs(price - plan.stop), cost)
        self.open[plan.symbol] = pos
        self._order(bar.ts, plan, "buy" if plan.direction == "long" else "sell", "limit",
                    plan.entry, price, "filled", "plan_entry", None)
        # the entry bar can also take the stop out; the target is not granted on the entry bar
        hit = bar.low <= pos.stop if pos.direction == "long" else bar.high >= pos.stop
        if hit:
            slip = self.s.slippage_pct / 100 * (1 if pos.direction == "long" else -1)
            self._close(pos, "stop", pos.stop * (1 - slip), bar.ts)

    def _manage(self, pos: Position, bar) -> None:
        fill = broker.exit_fill(pos.direction, pos.stop, pos.target, bar.open, bar.high, bar.low, self.s)
        if fill:
            self._close(pos, fill[0], fill[1], bar.ts)
            return
        target = expand_target(pos.direction, pos.entry_price, pos.target, pos.r, bar.close, self.s)
        if target != pos.target:
            pos.events.append({"ts": bar.ts, "kind": "target_moved", "old": pos.target, "new": target,
                               "reason": "price covered the trail-start share of the way"})
            pos.target = target

    def _close(self, pos: Position, reason: str, price: float, ts) -> None:
        sign = 1 if pos.direction == "long" else -1
        gross = sign * (price - pos.entry_price) * pos.qty
        cost = broker.charges(pos.qty * price, self.s)
        self.cash += pos.qty * pos.entry_price + gross - cost
        pos.charges += cost
        pos.status, pos.exit_price, pos.exit_ts, pos.exit_reason = "closed", price, ts, reason
        pos.pnl = gross - pos.charges
        self._book(pos.plan.strategy_key)["realised"] += pos.pnl
        pos.pnl_r = sign * (price - pos.entry_price) / pos.r
        order_type, source = EXIT_ORDER[reason]
        self._order(ts, pos.plan, "sell" if pos.direction == "long" else "buy", order_type, price, price,
                    "filled", source, None)
        del self.open[pos.symbol]
        self.closed.append(pos)

    def _book(self, key: str) -> dict:
        """The running account of one strategy: its quota, its results and whether it is frozen."""
        if key not in self.strategies:
            quota = self.quotas.get(key, self.s.capital)
            self.strategies[key] = {"quota": quota, "reference": quota, "realised": 0.0, "equity": quota,
                                    "frozen": False, "stopped_on": None}
        return self.strategies[key]

    def _after_close(self, session, closes: dict[str, tuple[float, float]]) -> None:
        """Once a day after the close: holding limit, swing trailing stop, equity, and each strategy's drawdown stop."""
        close_ts = pd.Timestamp(session).tz_localize("Asia/Kolkata") + pd.Timedelta(hours=15, minutes=30)
        held = 0.0                                # market value of the positions still open after this close
        unrealised: dict[str, float] = {}
        for pos in list(self.open.values()):
            pos.sessions_held += 1
            close, atr = closes.get(pos.symbol, (pos.entry_price, 0.0))
            if pos.sessions_held >= self.s.max_holding_sessions:
                slip = self.s.slippage_pct / 100 * (1 if pos.direction == "long" else -1)
                self._close(pos, "max_holding", close * (1 - slip), close_ts)
                continue
            if self.s.trail_mode == "atr" and atr > 0:
                stop = atr_trail(pos.direction, pos.stop, close, atr, self.s)
                if stop != pos.stop:
                    pos.events.append({"ts": close_ts, "kind": "stop_moved", "old": pos.stop, "new": stop,
                                       "reason": "ATR trail after the close"})
                    pos.stop = stop
            sign = 1 if pos.direction == "long" else -1
            gain = sign * (close - pos.entry_price) * pos.qty
            held += pos.qty * pos.entry_price + gain
            key = pos.plan.strategy_key
            unrealised[key] = unrealised.get(key, 0.0) + gain - pos.charges    # entry charges are already spent
        equity = self.cash + held                 # cash is read after the loop: a holding-limit exit above has just paid into it
        self.equity_curve.append((session, equity))
        for key, book in self.strategies.items():
            book["equity"] = book["quota"] + book["realised"] + unrealised.get(key, 0.0)
            self._check_stop(session, key, book)
        self.account["equity"] = equity
        self._check_account_stop(session)

    def _check_account_stop(self, session) -> None:
        """Outer limit on the whole account (FSD PLN-104). It never lifts by itself, and agents cannot lift it."""
        a = self.account
        line = a["reference"] * (1 - self.s.account_stop_pct / 100)
        if self.drawdown_stop and not a["frozen"] and a["equity"] <= line:
            a["frozen"], a["stopped_on"] = True, session
            self._stop_event(session, ACCOUNT, "stop", "rule", a, f"account equity at or below the line of {line:,.0f}")

    def resume_account(self, session, by: str, note: str = "") -> bool:
        """Resume by the owner only. Not allowed on the stop day; resets the reference to current equity."""
        a = self.account
        if not a["frozen"] or session == a["stopped_on"]:
            return False
        a["frozen"], a["reference"] = False, a["equity"]
        self._stop_event(session, ACCOUNT, "resume", by, a, note or "reference reset to current equity")
        return True

    def _check_stop(self, session, key: str, book: dict) -> None:
        """Drawdown stop of ONE strategy (FSD PLN-090 to PLN-099). Open positions are never touched by it."""
        if not self.drawdown_stop:
            return
        line = book["reference"] * (1 - self.s.drawdown_stop_pct / 100)
        if not book["frozen"]:
            if book["equity"] <= line:
                book["frozen"], book["stopped_on"] = True, session
                self._stop_event(session, key, "stop", "rule", book, f"equity at or below the line of {line:,.0f}")
        elif session != book["stopped_on"]:
            # The session after the stop is the cool-off: nothing resumes before its close.
            recovered = line + book["reference"] * self.s.recovery_margin_pct / 100
            if book["equity"] >= recovered:
                book["frozen"] = False
                self._stop_event(session, key, "resume", "equity recovery", book,
                                 f"equity back above {recovered:,.0f}; the reference is unchanged")

    def resume(self, session, key: str, by: str, note: str = "") -> bool:
        """Resume by the agents or by the trader. Not allowed on the stop day; resets the reference to current equity."""
        book = self._book(key)
        if not book["frozen"] or session == book["stopped_on"]:
            return False
        book["frozen"], book["reference"] = False, book["equity"]
        self._stop_event(session, key, "resume", by, book, note or "reference reset to current equity")
        return True

    def _stop_event(self, session, key: str, kind: str, by: str, book: dict, note: str) -> None:
        self.stop_events.append({"session": session, "strategy_key": key, "kind": kind, "by": by,
                                 "equity": round(book["equity"], 2), "reference": round(book["reference"], 2),
                                 "note": note})

    def _order(self, ts, plan: Plan, side, order_type, price, fill_price, status, source, note) -> None:
        self.orders.append({"ts": ts, "plan": plan, "symbol": plan.symbol, "side": side, "order_type": order_type,
                            "qty": plan.qty, "price": price, "fill_price": fill_price, "status": status,
                            "source": source, "note": note})

    # ------------------------------------------------------------------ results
    def summary(self) -> dict:
        trades = self.closed
        wins = [t for t in trades if t.pnl > 0]
        equity = [e for _, e in self.equity_curve] or [self.s.capital]
        peak, drawdown = self.s.capital, 0.0
        for e in equity:
            peak = max(peak, e)
            drawdown = max(drawdown, (peak - e) / peak * 100)
        reasons: dict[str, int] = {}
        for t in trades:
            reasons[t.exit_reason] = reasons.get(t.exit_reason, 0) + 1
        statuses: dict[str, int] = {}
        for row in self.plan_log:
            statuses[row["status"]] = statuses.get(row["status"], 0) + 1
        return {
            "sessions": len(self.equity_curve),
            "plans": statuses,
            "trades_closed": len(trades),
            "trades_open": len(self.open),
            "win_rate_pct": round(100 * len(wins) / len(trades), 1) if trades else None,
            "average_r": round(sum(t.pnl_r for t in trades) / len(trades), 3) if trades else None,
            "net_pnl": round(sum(t.pnl for t in trades), 2),
            "final_equity": round(equity[-1], 2),
            "max_drawdown_pct": round(drawdown, 2),
            "exit_reasons": reasons,
            "entries_rejected": sum(1 for o in self.orders if o["status"] == "rejected"),
            "drawdown_stop": "on" if self.drawdown_stop else "off",
            "drawdown_events": [{**e, "session": str(e["session"])} for e in self.stop_events],
            "strategies": {k: {"quota": b["quota"], "equity": round(b["equity"], 2), "frozen": b["frozen"]}
                           for k, b in self.strategies.items()},
            "account": {"reference": round(self.account["reference"], 2), "frozen": self.account["frozen"]},
        }
