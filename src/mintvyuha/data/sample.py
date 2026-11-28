"""A small sample of the market data, so that anyone can run the system without the full database.

  export_sample   on a full database: write the stocks one stored run traded, with the bars that run needs
  apply_schema    on an empty database: create every table (the SQL files in db/, in order)
  load_sample     load the sample files into the market tables

The sample holds daily bars and 5-minute bars only, for a few dozen stocks. Results on it differ from results on
the full market: fewer stocks to choose from means different plans. It is for seeing the system work end to end.
"""
import gzip
import json
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg

FILES = {            # file -> (table, columns)
    "instruments": ("market.instruments", "symbol, name, series, isin, industry"),
    "trading_calendar": ("market.trading_calendar", "trade_date, is_trading, holiday_name"),
    "bars_1d": ("market.bars_1d", "symbol, ts, open, high, low, close, volume"),
    "bars_5m": ("market.bars_5m", "symbol, ts, open, high, low, close, volume"),
    "quality_daily": ("market.quality_daily", "symbol, trade_date, timeframe, expected, received, loaded, dropped, fixed"),
}
KEYS = {"instruments": "symbol", "trading_calendar": "trade_date", "bars_1d": "symbol, ts", "bars_5m": "symbol, ts",
        "quality_daily": "symbol, trade_date, timeframe"}
DAILY_HISTORY_DAYS = 800      # daily bars kept before the run's first session: zones, indicators and the regime need them


def _copy_out(conn, query: str, args: tuple, path: Path) -> int:
    """Write a query's rows to a gzipped CSV file with a header. Returns the number of rows."""
    statement = psycopg.ClientCursor(conn).mogrify(f"COPY ({query}) TO STDOUT WITH (FORMAT csv, HEADER true)", args)
    rows = -1                                                  # the header line is not a row
    with gzip.open(path, "wb", compresslevel=9) as out, conn.cursor().copy(statement) as copy:
        for chunk in copy:
            out.write(chunk)
            rows += bytes(chunk).count(b"\n")
    return max(rows, 0)


def export_sample(conn, symbols: list[str], date_from: date, date_to: date, out_dir: str | Path) -> dict:
    """Write the sample files for these stocks and this period. `conn` is the system connection (market data is shared)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    counts = {
        "instruments": _copy_out(conn, f"SELECT {FILES['instruments'][1]} FROM market.instruments WHERE symbol = ANY(%s) ORDER BY 1",
                                 (symbols,), out / "instruments.csv.gz"),
        "trading_calendar": _copy_out(conn, f"SELECT {FILES['trading_calendar'][1]} FROM market.trading_calendar ORDER BY 1", (),
                                      out / "trading_calendar.csv.gz"),
        "bars_1d": _copy_out(conn, f"SELECT {FILES['bars_1d'][1]} FROM market.bars_1d WHERE symbol = ANY(%s) "
                                   "AND ts >= %s::date - %s AND ts < %s::date + 1 ORDER BY 1, 2",
                             (symbols, date_from, DAILY_HISTORY_DAYS, date_to), out / "bars_1d.csv.gz"),
        "bars_5m": _copy_out(conn, f"SELECT {FILES['bars_5m'][1]} FROM market.bars_5m WHERE symbol = ANY(%s) "
                                   "AND ts >= %s::date AND ts < %s::date + 1 ORDER BY 1, 2",
                             (symbols, date_from, date_to), out / "bars_5m.csv.gz"),
        "quality_daily": _copy_out(conn, f"SELECT {FILES['quality_daily'][1]} FROM market.quality_daily WHERE symbol = ANY(%s) "
                                         "AND trade_date BETWEEN %s AND %s AND upper(timeframe) = '5M' ORDER BY 1, 2, 3",
                                   (symbols, date_from, date_to), out / "quality_daily.csv.gz"),
    }
    about = {"stocks": len(symbols), "from": str(date_from), "to": str(date_to), "daily_history_days": DAILY_HISTORY_DAYS,
             "rows": counts, "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "note": "Daily and 5-minute bars for the stocks one backtest traded. Timestamps are stored with their offset."}
    (out / "about.json").write_text(json.dumps(about, indent=1))
    return about


def traded_symbols(c, run_id: int, limit: int) -> list[str]:
    """The stocks a stored run opened positions in, most-traded first. `c` is the owner's own session."""
    return [r[0] for r in c.execute(
        "SELECT symbol FROM usr.positions WHERE run_id = %s GROUP BY symbol ORDER BY count(*) DESC, symbol LIMIT %s",
        (run_id, limit)).fetchall()]


SNAPSHOT_ONLY = ("002_", "004_")   # these two files import the original raw snapshot; a sample database has no raw files


def apply_schema(conn, db_dir: str | Path, skip: tuple[str, ...] = ()) -> list[str]:
    """Create every table in an empty database from the SQL files in db/, in order. Returns the files applied.

    The files that import the raw market snapshot are left out, and of 003 only its first part (the table) is
    run: the rest of it counts rows of the raw snapshot. `skip` leaves out lines containing any of these words
    (the tests use it where the TimescaleDB extension is not installed)."""
    applied = []
    for path in sorted(Path(db_dir).glob("[0-9][0-9][0-9]_*.sql")):
        if path.name.startswith(SNAPSHOT_ONLY):
            continue
        sql = path.read_text()
        if path.name.startswith("003_"):
            sql = sql.split("\n-- Part 2", 1)[0]
        if skip:
            sql = "\n".join(line for line in sql.splitlines() if not any(word in line for word in skip))
        conn.execute(sql)
        conn.commit()
        applied.append(path.name)
    return applied


def load_sample(conn, sample_dir: str | Path) -> dict:
    """Load the sample files into the market tables. Rows already present are left alone, so it can be run again."""
    folder, counts = Path(sample_dir), {}
    if not (folder / "about.json").exists():
        raise FileNotFoundError(f"{folder} holds no sample (about.json is missing)")
    for name, (table, columns) in FILES.items():
        path = folder / f"{name}.csv.gz"
        if not path.exists():
            continue
        started = datetime.now(timezone.utc)
        conn.execute(f"CREATE TEMP TABLE sample_in (LIKE {table} INCLUDING DEFAULTS) ON COMMIT DROP")
        if name == "quality_daily":
            conn.execute("ALTER TABLE sample_in DROP COLUMN status")          # worked out by the table itself
        with gzip.open(path, "rb") as source, conn.cursor().copy(
                f"COPY sample_in ({columns}) FROM STDIN WITH (FORMAT csv, HEADER true)") as copy:
            while chunk := source.read(1 << 20):
                copy.write(chunk)
        read = conn.execute("SELECT count(*) FROM sample_in").fetchone()[0]
        stored = conn.execute(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM sample_in "
                              f"ON CONFLICT ({KEYS[name]}) DO NOTHING").rowcount
        if name.startswith("bars_"):
            conn.execute("INSERT INTO market.load_runs (source, timeframe, started_at, finished_at, rows_read, rows_loaded, status) "
                         "VALUES (%s, %s, %s, now(), %s, %s, 'done')", (f"sample/{path.name}", name[5:].upper(), started, read, stored))
        conn.commit()
        counts[name] = {"read": read, "stored": stored}
    return counts
