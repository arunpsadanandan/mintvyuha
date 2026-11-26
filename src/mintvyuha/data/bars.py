"""Read candles for one stock, and build weekly candles from daily ones."""
import pandas as pd

IST = "Asia/Kolkata"

TABLES = {"1D": "market.bars_1d", "1H": "market.bars_1h", "15M": "market.bars_15m", "5M": "market.bars_5m"}

# How long after its start time a bar is finished. A daily bar starts at 00:00 and closes at 15:30.
BAR_LENGTH = {
    "1D": pd.Timedelta(hours=15, minutes=30),
    "1H": pd.Timedelta(hours=1),
    "15M": pd.Timedelta(minutes=15),
    "5M": pd.Timedelta(minutes=5),
}


def load_bars(conn, symbol: str, timeframe: str, as_of: pd.Timestamp, lookback_days: int) -> pd.DataFrame:
    """Bars of one stock that had CLOSED by `as_of`, oldest first. Nothing later is ever returned."""
    latest_start = as_of - BAR_LENGTH[timeframe]
    earliest_start = as_of - pd.Timedelta(days=lookback_days)
    sql = f"""
        SELECT ts, open::float8 AS open, high::float8 AS high, low::float8 AS low,
               close::float8 AS close, volume
        FROM {TABLES[timeframe]}
        WHERE symbol = %s AND ts >= %s AND ts <= %s
        ORDER BY ts
    """
    with conn.cursor() as cur:
        cur.execute(sql, (symbol, earliest_start, latest_start))
        rows = cur.fetchall()
    bars = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    bars["ts"] = pd.to_datetime(bars["ts"], utc=True).dt.tz_convert(IST)
    return bars


def weekly_from_daily(daily: pd.DataFrame, as_of: pd.Timestamp) -> pd.DataFrame:
    """Weekly bars from daily bars. Only weeks that had finished by `as_of` (Friday 15:30) are returned."""
    week_start = (daily["ts"] - pd.to_timedelta(daily["ts"].dt.day_of_week, unit="D")).dt.normalize()
    weekly = (
        daily.groupby(week_start)
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
             close=("close", "last"), volume=("volume", "sum"))
        .rename_axis("ts")
        .reset_index()
    )
    week_close = weekly["ts"] + pd.Timedelta(days=4, hours=15, minutes=30)
    return weekly[week_close <= as_of].reset_index(drop=True)


def load_for_needs(conn, symbol: str, needs: dict[str, int], as_of) -> dict[str, pd.DataFrame]:
    """Closed bars for several timeframes at once: {timeframe: lookback_days} -> {timeframe: bars}.

    "1W" is not stored: it is built from completed daily bars.
    """
    out = {}
    for timeframe, days in needs.items():
        if timeframe == "1W":
            out[timeframe] = weekly_from_daily(load_bars(conn, symbol, "1D", as_of, days), as_of)
        else:
            out[timeframe] = load_bars(conn, symbol, timeframe, as_of, days)
    return out


def slice_as_of(bars: pd.DataFrame, timeframe: str, as_of: pd.Timestamp, lookback_days: int) -> pd.DataFrame:
    """The same rule as load_bars, applied to bars already in memory: closed by `as_of`, no older than the lookback."""
    ts = bars["ts"]
    keep = (ts <= as_of - BAR_LENGTH[timeframe]) & (ts >= as_of - pd.Timedelta(days=lookback_days))
    return bars[keep].reset_index(drop=True)


def load_daily_range(conn, start: pd.Timestamp, end: pd.Timestamp) -> dict[str, pd.DataFrame]:
    """Daily bars of every stock between two times, in one query: {symbol: bars}. Used by backtests."""
    sql = """
        SELECT symbol, ts, open::float8, high::float8, low::float8, close::float8, volume
        FROM market.bars_1d WHERE ts >= %s AND ts <= %s ORDER BY symbol, ts
    """
    with conn.cursor() as cur:
        cur.execute(sql, (start, end))
        rows = cur.fetchall()
    frame = pd.DataFrame(rows, columns=["symbol", "ts", "open", "high", "low", "close", "volume"])
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True).dt.tz_convert(IST)
    return {sym: g.drop(columns="symbol").reset_index(drop=True) for sym, g in frame.groupby("symbol", sort=True)}


def load_session(conn, timeframe: str, session, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """One session's intraday bars for a list of stocks: {symbol: bars}. Used by the price monitor."""
    if not symbols:
        return {}
    day = pd.Timestamp(session).tz_localize(IST)
    sql = f"""
        SELECT symbol, ts, open::float8, high::float8, low::float8, close::float8, volume
        FROM {TABLES[timeframe]}
        WHERE symbol = ANY(%s) AND ts >= %s AND ts < %s ORDER BY symbol, ts
    """
    with conn.cursor() as cur:
        cur.execute(sql, (list(symbols), day, day + pd.Timedelta(days=1)))
        rows = cur.fetchall()
    frame = pd.DataFrame(rows, columns=["symbol", "ts", "open", "high", "low", "close", "volume"])
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True).dt.tz_convert(IST)
    return {sym: g.drop(columns="symbol").reset_index(drop=True) for sym, g in frame.groupby("symbol", sort=True)}


def trading_days(conn, start, end) -> list:
    """Dates that have daily bars, oldest first."""
    sql = """
        SELECT DISTINCT (ts AT TIME ZONE 'Asia/Kolkata')::date FROM market.bars_1d
        WHERE ts >= %s AND ts < %s ORDER BY 1
    """
    lo = pd.Timestamp(start).tz_localize(IST)
    hi = pd.Timestamp(end).tz_localize(IST) + pd.Timedelta(days=1)
    with conn.cursor() as cur:
        cur.execute(sql, (lo, hi))
        return [r[0] for r in cur.fetchall()]


def window_start(c, session, sessions: int):
    """The first of the last `sessions` trading days up to `session`."""
    rows = c.execute(
        "SELECT DISTINCT (ts AT TIME ZONE 'Asia/Kolkata')::date AS day FROM market.bars_1d "
        "WHERE ts < %s::date + 1 AND ts >= %s::date - %s ORDER BY day DESC LIMIT %s",
        (session, session, sessions * 2 + 10, sessions)).fetchall()
    return rows[-1][0] if rows else session
