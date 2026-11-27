"""What the Planners page reads and saves (FSD section 12.3).

Nothing here names a setting or a strategy: fields come from the framework's own declaration (SETTING_DEFS) and
from each strategy's `param_defs()`, so a new setting or a new strategy appears on the page without a template change.
"""
from dataclasses import asdict
from typing import Any

from mintvyuha.data import store
from mintvyuha.engine.settings import CHOICES, DEFAULTS, SETTING_DEFS, check_settings, parse_setting
from mintvyuha.strategies import registry
from mintvyuha.strategies.base import HORIZONS, resolve_params

# The page's sections (FSD 7.2), each with the declaration groups it shows.
SECTIONS = (
    ("plan", "Plan & strategies", "what runs and where orders go", ()),
    ("universe", "Universe & timeframes", "which stocks and charts are scanned", ("Universe",)),
    ("filters", "Setup filters", "quality bar for a setup to become a plan", ("Setup filters",)),
    ("timing", "Holding & timing", "how long plans and positions live", ("Timing",)),
    ("capital", "Capital & risk", "how much is used and how much can be lost", ("Capital and risk",)),
    ("entry", "Entry, stop & target", "how a plan is armed and priced", ("Entry, stop and target",)),
    ("trailing", "Trailing & target management", "what happens after entry", ("Trailing and target",)),
    ("live", "Live execution", "real orders mirrored from paper plans", ("Paper fills",)),
)


class SaveRefused(ValueError):
    """The save was not allowed; the message says why in plain words."""


def _defaults(horizon: str) -> dict:
    return {k: v for k, v in asdict(DEFAULTS[horizon]).items() if k != "horizon"}


def _versions(c, table: str, column: str, horizon: str, strategy_key: str | None = None) -> list[dict]:
    where, args = ("AND strategy_key = %s", [horizon, strategy_key]) if strategy_key else ("", [horizon])
    rows = c.execute(f"SELECT version_id, version_no, {column}, reason, author, created_at FROM {table} "
                     f"WHERE horizon = %s {where} ORDER BY version_no DESC", args).fetchall()
    return [dict(zip(("version_id", "no", "values", "reason", "author", "at"), r)) for r in rows]


def _show(value: Any) -> str:
    """A value as the page shows it and as a form sends it back: plain digits, never an exponent."""
    if value is None:
        return "—"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    return str(int(value)) if float(value).is_integer() else f"{value:.6f}".rstrip("0").rstrip(".")


def _with_diffs(versions: list[dict], base: dict, labels: dict[str, str]) -> list[dict]:
    """Each version with what it changed against the one before it (the first against the defaults)."""
    for i, v in enumerate(versions):
        before = {**base, **(versions[i + 1]["values"] if i + 1 < len(versions) else {})}
        now = {**base, **v["values"]}
        v["diff"] = [{"label": labels.get(k, k), "key": k, "before": _show(before.get(k)), "after": _show(now.get(k))}
                     for k in sorted(now) if now.get(k) != before.get(k)]
    return versions


# ----------------------------------------------------------------------------- horizon tabs
def horizon_page(c, horizon: str) -> dict:
    """Everything one horizon tab shows."""
    labels = {d.key: d.label for d in SETTING_DEFS}
    versions = _with_diffs(_versions(c, "usr.horizon_versions", "setting_values", horizon), _defaults(horizon), labels)
    if not versions:                                          # nothing saved yet: the defaults apply; reading writes nothing
        versions = [{"version_id": None, "no": 0, "values": {}, "reason": "system defaults, not saved yet", "author": "system",
                     "at": None, "diff": []}]
    values = {**_defaults(horizon), **versions[0]["values"]}
    sections = []
    for key, title, about, groups in SECTIONS:
        fields = []
        for d in SETTING_DEFS:
            if d.group not in groups or horizon not in d.default:
                continue
            number = d.key not in CHOICES
            fields.append({
                "key": d.key, "label": d.label, "unit": d.unit, "tier": d.tier, "low": d.low, "high": d.high, "step": d.max_step,
                "value": values.get(d.key), "shown": "" if values.get(d.key) is None else _show(values.get(d.key)),
                "default": _show(d.default[horizon]), "choices": CHOICES.get(d.key), "number": number,
                "help": (f"allowed {d.low:g} to {d.high:g}" if d.low is not None else "no fixed range")
                        + (f" · default {_show(d.default[horizon])}" if values.get(d.key) != d.default[horizon] else ""),
            })
        sections.append({"key": key, "title": title, "about": about, "fields": fields})
    accounts = c.execute(
        "SELECT p.label, p.broker, p.mode, p.allocated::float8 FROM usr.account_pairs p WHERE p.horizon = %s ORDER BY p.pair_id",
        (horizon,)).fetchall()
    enabled = c.execute(
        "SELECT sv.strategy_key, max(sv.version_no), sc.name FROM usr.strategy_versions sv JOIN app.strategy_catalog sc USING (strategy_key) "
        "WHERE sv.horizon = %s GROUP BY 1, 3 ORDER BY 1", (horizon,)).fetchall()
    s = values
    summary = [f"R {_show(s['target_r'])}", f"score ≥ {_show(s['min_score'])}" if s.get("min_score") is not None else "score: strategy's own",
               {"long": "long only", "short": "short only", "both": "long + short"}.get(s["direction"], s["direction"]),
               f"₹{s['capital'] / 1e5:g} L", f"{_show(s['risk_per_trade_pct'])} % / trade",
               f"ATR {_show(s['atr_multiplier'])}× trail" if s["trail_mode"] == "atr" else "ladder trail"]
    return {"horizon": horizon, "version": versions[0], "versions": versions, "sections": sections, "summary": summary,
            "accounts": [dict(zip(("label", "broker", "mode", "allocated"), a)) for a in accounts],
            "strategies": [dict(zip(("key", "version", "name"), e)) for e in enabled]}


def save_horizon(c, user_id: int, horizon: str, form: dict[str, str], reason: str, author: str) -> int:
    """Save the changed fields as the next version (PLR-008, PLR-009). Returns the new version number."""
    if horizon not in HORIZONS:
        raise SaveRefused("there is no such horizon")
    if not reason.strip():
        raise SaveRefused("a reason is needed: it is stored with the version")
    current = {**_defaults(horizon), **store.active_horizon_version(c, user_id, horizon, _defaults(horizon))[1]}
    changes = {}
    for d in SETTING_DEFS:
        if d.key not in form or horizon not in d.default:
            continue
        try:
            value = parse_setting(d.key, form[d.key], horizon)
        except ValueError:
            raise SaveRefused(f"{d.label}: '{form[d.key]}' is not a number") from None
        if value != current.get(d.key):
            changes[d.key] = value
    if not changes:
        raise SaveRefused("nothing was changed")
    problems = check_settings(horizon, {**current, **changes})
    if problems:
        raise SaveRefused("; ".join(problems))
    store.new_version(c, user_id, horizon, "framework", changes, None, reason.strip(), author, defaults=_defaults(horizon))
    c.execute("INSERT INTO usr.activity_log (user_id, event, detail) VALUES (%s, 'planner settings saved', %s)",
              (user_id, store.Jsonb({"horizon": horizon, "changes": store._plain(changes), "reason": reason.strip()})))
    return c.execute("SELECT max(version_no) FROM usr.horizon_versions WHERE horizon = %s", (horizon,)).fetchone()[0]


def restore_horizon(c, user_id: int, horizon: str, version_no: int, author: str) -> int:
    """Bring back an older version's values as a NEW version; history is never rewritten (PLR-011)."""
    row = c.execute("SELECT setting_values FROM usr.horizon_versions WHERE horizon = %s AND version_no = %s",
                    (horizon, version_no)).fetchone()
    if row is None:
        raise SaveRefused(f"there is no version {version_no}")
    current = {**_defaults(horizon), **store.active_horizon_version(c, user_id, horizon, _defaults(horizon))[1]}
    wanted = {**_defaults(horizon), **row[0]}
    changes = {k: v for k, v in wanted.items() if current.get(k) != v}
    if not changes:
        raise SaveRefused(f"version {version_no} has the same values as the current one")
    problems = check_settings(horizon, wanted)
    if problems:
        raise SaveRefused("; ".join(problems))
    store.new_version(c, user_id, horizon, "framework", changes, None, f"restored version {version_no}", author,
                      defaults=_defaults(horizon))
    return c.execute("SELECT max(version_no) FROM usr.horizon_versions WHERE horizon = %s", (horizon,)).fetchone()[0]


def dry_run(c, run: dict | None, horizon: str) -> dict | None:
    """The planner's funnel on the last session of the run being viewed, with four figures (PLR-010)."""
    if run is None or run["horizon"] != horizon or not run["summary"].get("funnels"):
        return None
    funnel = run["summary"]["funnels"][-1]
    steps = sorted(((k, v) for k, v in funnel.items() if k != "session"), key=lambda s: (s[0] == "planned", -s[1]))
    top = max((v for _, v in steps), default=0) or 1
    plans, capital, risk, reward = c.execute(
        "SELECT count(*), COALESCE(sum(qty * entry), 0)::float8, COALESCE(sum(qty * risk_per_share), 0)::float8, "
        "avg(abs(target - entry) / NULLIF(risk_per_share, 0))::float8 FROM usr.plans WHERE run_id = %s AND session = %s",
        (run["run_id"], funnel["session"])).fetchone()
    return {"session": funnel["session"], "run_id": run["run_id"],
            "steps": [{"label": k.capitalize(), "count": v, "width": round(100 * v / top)} for k, v in steps],
            "plans": plans, "capital": capital, "risk": risk, "reward": reward}


# ----------------------------------------------------------------------------- strategies tab
def catalog(c) -> dict:
    """Published strategies, split into those the user has in their space and those they could enable (PLR-020)."""
    registry.load_plugins()
    mine = {}
    for key, horizon, number in c.execute(
            "SELECT strategy_key, horizon, max(version_no) FROM usr.strategy_versions GROUP BY 1, 2").fetchall():
        mine.setdefault(key, {})[horizon] = number
    enabled, available = [], []
    for key, name, rule_version in c.execute(
            "SELECT strategy_key, name, rule_version FROM app.strategy_catalog WHERE status = 'published' ORDER BY name").fetchall():
        if key not in registry.keys():
            continue
        strategy = registry.get(key)
        row = {"key": key, "name": name, "rule_version": rule_version, "horizons": strategy.horizons,
               "params": len(strategy.param_defs()), "versions": mine.get(key, {})}
        (enabled if key in mine else available).append(row)
    return {"enabled": enabled, "available": available}


def enable(c, user_id: int, key: str) -> None:
    """Copy the strategy's defaults into the user's space as version 1 for each horizon it supports (STF-060)."""
    registry.load_plugins()
    if key not in registry.keys():
        raise SaveRefused("there is no such strategy")
    strategy = registry.get(key)
    for horizon in strategy.horizons:
        store.active_strategy_version(c, user_id, key, horizon, resolve_params(strategy, horizon))


def strategy_page(c, key: str) -> dict | None:
    """One strategy's detail: description and one row per parameter with both horizons side by side (PLR-021, PLR-022)."""
    registry.load_plugins()
    if key not in registry.keys():
        return None
    strategy = registry.get(key)
    labels = {d.key: d.label for d in strategy.param_defs()}
    history = {h: _with_diffs(_versions(c, "usr.strategy_versions", "param_values", h, key), resolve_params(strategy, h), labels)
               for h in strategy.horizons}
    values = {h: {**resolve_params(strategy, h), **(history[h][0]["values"] if history[h] else {})} for h in strategy.horizons}
    last_change = {}
    for h in strategy.horizons:
        for v in reversed(history[h]):                       # oldest first, so the newest change wins
            if v["no"] > 1:
                for line in v["diff"]:
                    last_change[line["key"]] = {"at": v["at"], "author": v["author"]}
    rows, groups = [], []
    for d in strategy.param_defs():
        if d.group not in groups:
            groups.append(d.group)
        changed = {h: values[h][d.key] != d.default[h] for h in strategy.horizons}
        rows.append({"key": d.key, "label": d.label, "group": d.group, "unit": d.unit, "tier": d.tier, "low": d.low, "high": d.high,
                     "step": d.max_step, "editable": d.low is not None, "values": {h: _show(values[h][d.key]) for h in strategy.horizons},
                     "defaults": {h: _show(d.default[h]) for h in strategy.horizons}, "changed": changed,
                     "any_changed": any(changed.values()), "last": last_change.get(d.key)})
    trades = c.execute("SELECT count(*) FROM usr.positions p JOIN usr.plans pl USING (plan_id) WHERE pl.strategy_key = %s", (key,)).fetchone()[0]
    return {"key": key, "name": strategy.name, "rule_version": strategy.rule_version, "description": strategy.description,
            "horizons": strategy.horizons, "rows": rows, "groups": [(g, sum(1 for r in rows if r["group"] == g)) for g in groups],
            "versions": {h: (history[h][0]["no"] if history[h] else 0) for h in strategy.horizons}, "history": history,
            "trades": trades, "score_range": strategy.score_range, "values": values,
            "counts": {"all": len(rows), "tunable": sum(1 for r in rows if r["tier"] != "LOCK"),
                       "changed": sum(1 for r in rows if r["any_changed"])}}


def save_parameter(c, user_id: int, key: str, param: str, form: dict[str, str], reason: str, author: str) -> list[str]:
    """Save one parameter's edited values, a new version for each horizon whose value changed (PLR-025)."""
    registry.load_plugins()
    if key not in registry.keys():
        raise SaveRefused("there is no such strategy")
    strategy = registry.get(key)
    d = next((x for x in strategy.param_defs() if x.key == param), None)
    if d is None:
        raise SaveRefused("there is no such parameter")
    if d.low is None:
        raise SaveRefused(f"{d.label} is fixed by the strategy and cannot be changed")
    saved = []
    for horizon in strategy.horizons:
        text = (form.get(horizon) or "").strip()
        if text == "":
            continue
        try:
            number = float(text)
        except ValueError:
            raise SaveRefused(f"{d.label}: '{text}' is not a number") from None
        value = int(number) if isinstance(d.default[horizon], int) and number == int(number) else number
        current = store.active_strategy_version(c, user_id, key, horizon, resolve_params(strategy, horizon))[1]
        if {**resolve_params(strategy, horizon), **current}.get(param) == value:
            continue
        if not d.low <= value <= d.high:
            raise SaveRefused(f"{d.label} ({horizon}): {value:g} is outside the allowed range {d.low:g} to {d.high:g}")
        try:
            store.new_version(c, user_id, horizon, key, param, value, reason.strip() or f"{d.label} set to {value:g}", author,
                              defaults=resolve_params(strategy, horizon),
                              check=lambda values, h=horizon: resolve_params(strategy, h, values))
        except ValueError as exc:
            raise SaveRefused(str(exc)) from None
        saved.append(f"{horizon} {value:g}")
    if not saved:
        raise SaveRefused("nothing was changed")
    c.execute("INSERT INTO usr.activity_log (user_id, event, detail) VALUES (%s, 'strategy parameter saved', %s)",
              (user_id, store.Jsonb({"strategy": key, "parameter": param, "saved": saved})))
    return saved


def reset_strategy(c, user_id: int, key: str, author: str) -> list[str]:
    """Back to the catalog defaults, as a new version for each horizon that differs from them (PLR-021)."""
    registry.load_plugins()
    if key not in registry.keys():
        raise SaveRefused("there is no such strategy")
    strategy = registry.get(key)
    done = []
    for horizon in strategy.horizons:
        defaults = resolve_params(strategy, horizon)
        current = {**defaults, **store.active_strategy_version(c, user_id, key, horizon, defaults)[1]}
        changes = {k: v for k, v in defaults.items() if current.get(k) != v}
        if changes:
            store.new_version(c, user_id, horizon, key, changes, None, "reset to the catalog defaults", author, defaults=defaults,
                              check=lambda values, h=horizon: resolve_params(strategy, h, values))
            done.append(horizon)
    if not done:
        raise SaveRefused("every value is already the catalog default")
    return done
