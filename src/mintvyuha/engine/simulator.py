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
    def __init__(self, s: HorizonSettings):
        self.s = s
        self.cash = s.capital
        self.open: dict[str, Position] = {}
        self.closed: list[Position] = []
        self.orders: list[dict] = []
        self.plan_log: list[dict] = []        # every plan of every session with what became of it
        self.equity_curve: list[tuple[Any, float]] = []
        self.halted = False                   # drawdown stop reached: no new entries

    # ------------------------------------------------------------------ one session
    def run_session(self, session, plans: list[Plan], intraday: dict[str, pd.DataFrame],
                    closes: dict[str, tuple[float, float]]) -> None:
        """`intraday`: symbol -> that session's price bars. `closes`: symbol -> (daily close, daily ATR)."""
        pending = {p.symbol: p for p in plans}
        outcome = {p.symbol: ["not_triggered", None] for p in plans}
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
                           entries_today=entries_today, halted=self.halted)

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
        pos.pnl_r = sign * (price - pos.entry_price) / pos.r
        order_type, source = EXIT_ORDER[reason]
        self._order(ts, pos.plan, "sell" if pos.direction == "long" else "buy", order_type, price, price,
                    "filled", source, None)
        del self.open[pos.symbol]
        self.closed.append(pos)

    def _after_close(self, session, closes: dict[str, tuple[float, float]]) -> None:
        """Once a day after the close: holding limit, swing trailing stop, equity and drawdown stop."""
        close_ts = pd.Timestamp(session).tz_localize("Asia/Kolkata") + pd.Timedelta(hours=15, minutes=30)
        equity = self.cash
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
            equity += pos.qty * pos.entry_price + sign * (close - pos.entry_price) * pos.qty
        self.equity_curve.append((session, equity))
        if equity <= self.s.capital * (1 - self.s.drawdown_stop_pct / 100):
            self.halted = True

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
            "halted": self.halted,
        }
