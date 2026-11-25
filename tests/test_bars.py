"""Weekly bars built from daily bars (no database needed)."""
import pandas as pd

from mintvyuha.data.bars import IST, weekly_from_daily


def day(date, o, h, l, c, v=100):
    return {"ts": pd.Timestamp(date, tz=IST), "open": o, "high": h, "low": l, "close": c, "volume": v}


# Week 1: Mon 7 Sep - Fri 11 Sep 2026.  Week 2: Mon 14 Sep - Fri 18 Sep 2026.
WEEK1 = [day("2026-09-07", 10, 12, 9, 11), day("2026-09-08", 11, 15, 10, 14), day("2026-09-09", 14, 14, 8, 9),
         day("2026-09-10", 9, 11, 9, 10), day("2026-09-11", 10, 13, 10, 12)]
WEEK2 = [day("2026-09-14", 12, 13, 11, 13), day("2026-09-15", 13, 16, 12, 15), day("2026-09-16", 15, 17, 14, 16)]


def test_weekly_values():
    daily = pd.DataFrame(WEEK1 + WEEK2)
    weekly = weekly_from_daily(daily, as_of=pd.Timestamp("2026-09-21 09:00", tz=IST))
    first = weekly.iloc[0]
    assert first["ts"] == pd.Timestamp("2026-09-07", tz=IST)     # labelled by its Monday
    assert (first["open"], first["high"], first["low"], first["close"]) == (10, 15, 8, 12)
    assert first["volume"] == 500


def test_unfinished_week_is_hidden():
    daily = pd.DataFrame(WEEK1 + WEEK2)
    weekly = weekly_from_daily(daily, as_of=pd.Timestamp("2026-09-16 18:00", tz=IST))   # a Wednesday
    assert len(weekly) == 1                                       # only week 1
    weekly = weekly_from_daily(daily, as_of=pd.Timestamp("2026-09-18 15:30", tz=IST))   # Friday close
    assert len(weekly) == 2


def test_short_week_still_forms_one_bar():
    daily = pd.DataFrame(WEEK2)                                   # only three trading days
    weekly = weekly_from_daily(daily, as_of=pd.Timestamp("2026-09-19 10:00", tz=IST))
    assert len(weekly) == 1
    assert (weekly.iloc[0]["open"], weekly.iloc[0]["close"]) == (12, 16)
