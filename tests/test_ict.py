"""The ICT setup rules on hand-built candles: textbook cases, every "no setup" reason, no look-ahead, daylight
saving, the trade walk, sizing and the daily limits."""

import os
import time as time_mod
from dataclasses import FrozenInstanceError
from datetime import date, datetime, time, timedelta, timezone

import pytest

from godspeed_crypto_bot import ict as _ict
from godspeed_crypto_bot.ict import (
    CANDLE_MS,
    NY,
    STATUSES,
    Bar,
    DayLimits,
    DayTrade,
    Setup,
    in_session,
    session_end_ts,
    size_for_risk,
    walk_trade,
)

# These cases are the 15-minute rule (kept for `backtest ict --candles 15m`); the same rule on 5-minute candles is
# tested in test_ict_five_minute.py. The wrappers only name the candle length.
INTERVAL_MS = CANDLE_MS["15m"]


def find_setups(coin, candles, now_ts, variant="ict"):
    return _ict.find_setups(coin, candles, now_ts, variant, interval_ms=INTERVAL_MS)


def find_setups_with_rejections(coin, candles, now_ts, variant="ict"):
    return _ict.find_setups_with_rejections(coin, candles, now_ts, variant, interval_ms=INTERVAL_MS)


def previous_day_levels(candles, ny_day):
    return _ict.previous_day_levels(candles, ny_day, INTERVAL_MS)


PREV_BASE = (1005, 1006, 1004, 1005)  # open, high, low, close; one candle of the day is (1005, 1010, 1000, 1005)
TODAY_BASE = (1005, 1006, 1004, 1005)
WED = date(2026, 1, 14)  # winter time, New York = UTC-5

# A textbook long on candle indexes counted from 00:00 New York: a swing high at 12 (03:00), the sweep at 16
# (04:00), the shift at 18 (candle 04:30 to 04:45, in the London session) closing above the swing high.
LONG = {
    12: (1005, 1007, 1004, 1005),
    16: (1003, 1004, 999, 1003),
    17: (1003, 1007, 1002, 1007),
    18: (1007, 1009.5, 1005, 1009),
}


def ny_ms(day, hour=0, minute=0):
    return int(datetime.combine(day, time(hour, minute), tzinfo=NY).timestamp() * 1000)


def five_minute(scenario):
    """A scenario written on 15-minute candle numbers (the textbook long: swing 12, sweep 16, shift 18 closing at
    04:45) as 5-minute candle numbers with the same clock times. The sweep-to-shift pattern keeps its three
    consecutive candles (numbers 18 and below move up by 38, so the shift candle is 56, 04:40 to 04:45); later
    candles keep their opening time (number i of 15 minutes is number 3 i of 5)."""
    return {(i + 38 if i <= 18 else 3 * i): c for i, c in scenario.items()}


def mirror(candle):
    o, h, lo, c = candle
    return (2010 - o, 2010 - lo, 2010 - h, 2010 - c)


def mirrored(overrides):
    return {i: mirror(c) for i, c in overrides.items()}


def shifted(overrides, by):
    return {i + by: c for i, c in overrides.items()}


def build(day, overrides, n=44, prev_count=None, step=None):
    """The previous New York day (its real number of candles of ``step`` milliseconds, 15 minutes unless given, or
    prev_count) then n candles of `day`."""
    step = step or INTERVAL_MS
    start = ny_ms(day - timedelta(days=1))
    end = ny_ms(day)
    count = (end - start) // step
    if prev_count is not None:
        count = prev_count
    bars = [Bar(start + i * step, *(PREV_BASE if i != count // 2 else (1005, 1010, 1000, 1005)))
            for i in range(count)]
    for i in range(n):
        o, h, lo, c = overrides.get(i, TODAY_BASE)
        bars.append(Bar(end + i * step, o, h, lo, c))
    return bars, end


def now_of(day, n=44):
    return ny_ms(day) + n * INTERVAL_MS


def only(setups):
    assert len(setups) == 1, setups
    return setups[0]


def long_setup(day=WED, overrides=None):
    bars, _ = build(day, LONG if overrides is None else overrides)
    return only(find_setups("BTC", bars, now_of(day)))


# ---------------------------------------------------------------------------------------------
# Textbook cases


def test_textbook_long():
    s = long_setup()
    midnight = ny_ms(WED)
    assert s.coin == "BTC" and s.side == "long" and s.variant == "ict"
    assert s.sweep_ts == midnight + 16 * INTERVAL_MS
    assert s.shift_ts == midnight + 18 * INTERVAL_MS
    assert s.level == 1000
    assert s.fvg == (1004, 1005)
    assert s.entry == 1004.5
    assert s.stop == pytest.approx(999 * 0.9995)
    assert s.target == pytest.approx(1004.5 + 2 * (1004.5 - 999 * 0.9995))
    assert s.entry_until_ts == midnight + 19 * INTERVAL_MS + 3_600_000
    assert s.session_end_ts == ny_ms(WED, 16)


def test_textbook_short_is_the_mirror():
    bars, _ = build(WED, mirrored(LONG))
    s = only(find_setups("BTC", bars, now_of(WED)))
    assert s.side == "short"
    assert s.level == 1010
    assert s.fvg == (1005, 1006)
    assert s.entry == 1005.5
    assert s.stop == pytest.approx(1011 * 1.0005)
    assert s.target == pytest.approx(1005.5 - 2 * (1011 * 1.0005 - 1005.5))


def test_input_order_duplicates_and_unclosed_candles():
    bars, _ = build(WED, LONG)
    expected = find_setups("BTC", bars, now_of(WED))
    assert find_setups("BTC", list(reversed(bars)) + bars[:5], now_of(WED)) == expected
    # the shift candle (index 18, closing at 04:45) is not closed one millisecond before its close
    midnight = ny_ms(WED)
    assert find_setups("BTC", bars, midnight + 19 * INTERVAL_MS - 1) == []
    assert len(find_setups("BTC", bars, midnight + 19 * INTERVAL_MS)) == 1


# ---------------------------------------------------------------------------------------------
# No setup, and why


def reasons(overrides, day=WED, prev_count=None, variant="ict"):
    bars, _ = build(day, overrides, prev_count=prev_count)
    setups, rejections = find_setups_with_rejections("BTC", bars, now_of(day), variant)
    assert setups == []
    return sorted({r.reason for r in rejections if r.side == "long"})


def test_no_sweep():
    assert reasons({**LONG, 16: (1003, 1004, 1000.5, 1003)}) == []  # the low stays at or above 1000 -> no sweep
    assert reasons({**LONG, 16: (1003, 1004, 1000, 1003)}) == []  # touching the level is not below it


def test_no_shift_in_eight_candles():
    # the shift candle closes at the swing high, never above it, and nothing later closes above it either
    late = shifted({**LONG, 18: (1007, 1007, 1005, 1007)}, -8)  # swing 4, sweep 8, candles 9 to 16 follow
    assert reasons(late) == ["no_shift"]
    # a close above the swing high on the 9th candle after the sweep (index 17) is too late
    bars, _ = build(WED, {**late, 17: (1005, 1010, 1005, 1009)})
    assert find_setups("BTC", bars, now_of(WED)) == []
    # on the 8th candle after the sweep (index 16) it counts; a gap triple after the sweep exists at 14 to 16
    bars, _ = build(WED, {**late, 16: (1007, 1010, 1006, 1009), 14: (1005, 1005.5, 1004, 1005)})
    assert len(find_setups("BTC", bars, now_of(WED))) == 1


def test_no_swing_high():
    assert reasons({**LONG, 12: TODAY_BASE}) == ["no_swing_high"]


def test_swing_high_confirmed_after_the_sweep_is_not_used():
    # a swing high at 15 (higher than 12's) is only confirmed by candle 17, one after the sweep at 16
    base = {**LONG, 15: (1005, 1008, 1004, 1005), 18: (1007, 1009.5, 1005, 1007.5)}
    bars, _ = build(WED, base)
    s = only(find_setups("BTC", bars, now_of(WED)))
    assert s.shift_ts == ny_ms(WED) + 18 * INTERVAL_MS  # the shift is above 1007 (swing 12), not above 1008
    # and with only the late swing present there is no usable swing high at all
    assert reasons({**base, 12: TODAY_BASE}) == ["no_swing_high"]


def test_no_fair_value_gap():
    assert reasons({**LONG, 18: (1007, 1009.5, 1003, 1009)}) == ["no_fvg"]


def test_stop_too_tight():
    tight = {**LONG, 16: (1001, 1001.5, 999.9, 1001), 17: (1001, 1007, 1000.5, 1007), 18: (1007, 1009, 1001.8, 1009)}
    assert reasons(tight) == ["stop_too_tight"]


def test_stop_too_wide():
    assert reasons({**LONG, 16: (1003, 1004, 960, 1003)}) == ["stop_too_wide"]


def test_stop_distance_inside_the_limits_is_a_setup():
    s = long_setup(overrides={**LONG, 16: (1003, 1004, 985, 1003)})  # about 1.9%
    assert s.stop == pytest.approx(985 * 0.9995)


@pytest.mark.parametrize(
    "by, in_london_or_ny",
    [(-12, False), (-11, True), (-10, True), (-1, True), (1, False), (3, False), (8, False), (9, True),
     (20, True), (21, False)],
)
def test_sessions_follow_the_shift_candles_close(by, in_london_or_ny):
    # the shift candle (index 18 + by) closes at 04:45 + by*15 minutes; start inclusive, end exclusive
    bars, _ = build(WED, shifted(LONG, by))
    found = find_setups("BTC", bars, now_of(WED))
    assert (len(found) == 1) == in_london_or_ny
    if not in_london_or_ny:
        _, rej = find_setups_with_rejections("BTC", bars, now_of(WED))
        assert [r.reason for r in rej] == ["outside_session"]


def test_saturday_and_sunday_have_no_setups_and_friday_monday_do():
    for day, expected in [(date(2026, 1, 16), 1), (date(2026, 1, 17), 0), (date(2026, 1, 18), 0),
                          (date(2026, 1, 19), 1)]:
        bars, _ = build(day, LONG)
        found = find_setups("BTC", bars, now_of(day))
        assert len(found) == expected, day
    bars, _ = build(date(2026, 1, 17), LONG)
    _, rej = find_setups_with_rejections("BTC", bars, now_of(date(2026, 1, 17)))
    assert [r.reason for r in rej] == ["weekend"]


def test_previous_day_needs_90_of_96_candles():
    assert reasons(LONG, prev_count=89) == []
    bars, _ = build(WED, LONG, prev_count=89)
    assert previous_day_levels(bars, WED) is None
    bars, _ = build(WED, LONG, prev_count=90)
    assert previous_day_levels(bars, WED) == (1010, 1000)
    assert len(find_setups("BTC", bars, now_of(WED))) == 1


def test_sweep_and_shift_must_be_on_the_same_new_york_day():
    # sweep at 23:45 on Wednesday, shift candle 01:45 on Thursday (closes 02:00, inside London): it all looks like
    # a setup except that the sweep is on the day before
    overrides = {90: (1005, 1007, 1004, 1005), 95: (1003, 1004, 999, 1003), 101: (1003, 1004, 1002, 1003.5),
                 102: (1003.5, 1007, 1003, 1007), 103: (1007, 1009.5, 1005, 1009)}
    bars, _ = build(WED, overrides, n=120)
    assert find_setups("BTC", bars, now_of(WED, 120)) == []


def test_one_setup_per_sweep():
    # a second sweep candle straight after the first one, with its shift on the same candle, gives no second setup
    twice = {**LONG, 17: (1003, 1007, 998, 1007)}  # candle 17 sweeps too
    bars, _ = build(WED, twice)
    found = find_setups("BTC", bars, now_of(WED))
    assert len(found) == 1 and found[0].sweep_ts == ny_ms(WED) + 16 * INTERVAL_MS
    # a later sweep and shift candle after the first setup do not make a second setup for the same sweep
    bars, _ = build(WED, {**shifted({**LONG, 17: (1003, 1007, 998, 1007)}, 10), 29: (1009, 1012, 1008, 1011)})
    assert len(find_setups("BTC", bars, now_of(WED))) == 1
    # a new sweep after the first shift can make a second setup (a second gap, shift at 08:00 in the New York session)
    second = {
        **LONG,
        30: (1003, 1004, 998, 1003),
        31: (1003, 1007, 1002, 1007),
        32: (1007, 1010.5, 1005, 1010),
    }
    # the swing high at 18 (1009.5) is the most recent confirmed one; the second shift closes above it
    bars, _ = build(WED, second)
    found = find_setups("BTC", bars, now_of(WED))
    assert [s.shift_ts for s in found] == [ny_ms(WED) + 18 * INTERVAL_MS, ny_ms(WED) + 32 * INTERVAL_MS]


# ---------------------------------------------------------------------------------------------
# No look-ahead


def test_cutting_the_candles_never_shows_a_setup_that_needs_later_candles():
    for overrides in (LONG, mirrored(LONG), {**LONG, 30: (1003, 1004, 998, 1003), 31: (1003, 1007, 1002, 1007),
                                              32: (1007, 1010.5, 1005, 1010)}):
        bars, _ = build(WED, overrides)
        full = find_setups("BTC", bars, now_of(WED))
        assert full
        for n in range(0, 45):
            cut_now = ny_ms(WED) + n * INTERVAL_MS
            cut = find_setups("BTC", bars, cut_now)
            for s in cut:
                assert s in full
                assert s.shift_ts + INTERVAL_MS <= cut_now
            # the cut data (candles after cut_now removed) gives the same answer as the full data cut at cut_now
            kept = [b for b in bars if b.t + INTERVAL_MS <= cut_now]
            assert find_setups("BTC", kept, cut_now) == cut
            # and every full-data setup whose shift had closed by then is shown
            assert [s for s in full if s.shift_ts + INTERVAL_MS <= cut_now] == cut


# ---------------------------------------------------------------------------------------------
# Daylight saving and the machine's time zone


@pytest.mark.parametrize(
    "day, utc_hour",
    [
        (date(2026, 3, 4), 9),    # EST: 04:30 New York is 09:30 UTC
        (date(2026, 3, 11), 8),   # EDT after the clocks went forward on 8 March
        (date(2026, 10, 28), 8),  # EDT
        (date(2026, 11, 4), 9),   # EST after the clocks went back on 1 November
    ],
)
def test_the_session_follows_daylight_saving(day, utc_hour):
    s = long_setup(day)
    shift = datetime.fromtimestamp(s.shift_ts / 1000, tz=NY)
    assert (shift.hour, shift.minute) == (4, 30)
    assert datetime.fromtimestamp(s.shift_ts / 1000, tz=timezone.utc).hour == utc_hour
    assert s.session_end_ts == ny_ms(day, 16)
    assert datetime.fromtimestamp(s.session_end_ts / 1000, tz=timezone.utc).hour == utc_hour + 12


def test_session_boundaries_by_explicit_utc_timestamps():
    def utc(y, m, d, h, mi=0):
        return int(datetime(y, m, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000)

    assert in_session(utc(2026, 3, 11, 6, 0))       # 02:00 EDT
    assert not in_session(utc(2026, 3, 11, 5, 45))  # 01:45 EDT
    assert not in_session(utc(2026, 3, 4, 6, 0))    # 01:00 EST
    assert in_session(utc(2026, 3, 4, 7, 0))        # 02:00 EST
    assert not in_session(utc(2026, 3, 4, 10, 0))   # 05:00 EST, end exclusive


    assert not in_session(utc(2026, 3, 11, 10, 0))  # 06:00 EDT
    assert in_session(utc(2026, 3, 11, 11, 0))      # 07:00 EDT
    assert in_session(utc(2026, 3, 11, 13, 45))     # 09:45 EDT
    assert not in_session(utc(2026, 3, 11, 14, 0))  # 10:00 EDT
    assert in_session(utc(2026, 11, 4, 12, 0))      # 07:00 EST
    assert not in_session(utc(2026, 11, 4, 11, 0))  # 06:00 EST
    assert not in_session(utc(2026, 11, 1, 6, 0))   # 01:00 EST on the day the clocks went back
    assert in_session(utc(2026, 11, 1, 7, 0))       # 02:00 EST


def test_days_with_a_clock_change_still_work():
    # Monday 9 March 2026: the previous day (Sunday 8 March) has 92 candles; Monday 2 November: 100
    for day in (date(2026, 3, 9), date(2026, 11, 2)):
        bars, _ = build(day, LONG)
        assert previous_day_levels(bars, day) == (1010, 1000)
        assert len(find_setups("BTC", bars, now_of(day))) == 1


def test_the_result_does_not_depend_on_the_machines_time_zone():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    code = "from tests.test_ict import long_setup; print(repr(long_setup()))"
    outputs = set()
    for tz in ("Pacific/Auckland", "Asia/Tokyo", "America/Los_Angeles", "UTC"):
        env = {**os.environ, "TZ": tz}
        done = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        outputs.add(done.stdout.strip())
    assert outputs == {repr(long_setup()) }
    if hasattr(time_mod, "tzset"):
        old = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Pacific/Auckland"
            time_mod.tzset()
            assert repr(long_setup()) in outputs
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time_mod.tzset()


# ---------------------------------------------------------------------------------------------
# Variants


def test_variant_no_fvg_enters_at_the_shift_close():
    bars, _ = build(WED, LONG)
    s = only(find_setups("BTC", bars, now_of(WED), "ict-no-fvg"))
    assert s.variant == "ict-no-fvg" and s.fvg is None
    assert s.entry == 1009
    assert s.stop == pytest.approx(999 * 0.9995)
    assert s.target == pytest.approx(1009 + 2 * (1009 - 999 * 0.9995))
    assert s.shift_ts == long_setup().shift_ts
    # it still needs a sweep and still enforces the stop distance, and needs no gap
    bars, _ = build(WED, {**LONG, 18: (1007, 1009.5, 1003, 1009)})
    assert find_setups("BTC", bars, now_of(WED)) == []
    assert len(find_setups("BTC", bars, now_of(WED), "ict-no-fvg")) == 1
    bars, _ = build(WED, {**LONG, 16: (1003, 1004, 960, 1003)})
    assert find_setups("BTC", bars, now_of(WED), "ict-no-fvg") == []


def test_variant_no_fvg_short():
    bars, _ = build(WED, mirrored(LONG))
    s = only(find_setups("BTC", bars, now_of(WED), "ict-no-fvg"))
    assert s.side == "short" and s.entry == 1001
    assert s.stop == pytest.approx(1011 * 1.0005)


NO_SWEEP = {**LONG, 16: (1003, 1004, 1001, 1003)}  # the low stays above the previous day's low


def test_variant_no_sweep_needs_no_sweep():
    bars, _ = build(WED, NO_SWEEP)
    assert find_setups("BTC", bars, now_of(WED), "ict") == []
    s = only(find_setups("BTC", bars, now_of(WED), "ict-no-sweep"))
    assert s.variant == "ict-no-sweep"
    assert s.sweep_ts is None and s.level is None
    assert s.shift_ts == ny_ms(WED) + 18 * INTERVAL_MS
    assert s.fvg == (1004, 1005) and s.entry == 1004.5
    # the lowest low of the 8 candles before the shift (indexes 10 to 17), minus 0.05%
    assert s.stop == pytest.approx(1001 * 0.9995)
    assert s.target == pytest.approx(1004.5 + 2 * (1004.5 - 1001 * 0.9995))


def test_variant_no_sweep_short_and_rules():
    bars, _ = build(WED, mirrored(NO_SWEEP))
    s = only(find_setups("BTC", bars, now_of(WED), "ict-no-sweep"))
    assert s.side == "short" and s.entry == 1005.5
    assert s.stop == pytest.approx(1009 * 1.0005)
    # still needs the gap, the session and the weekday
    bars, _ = build(WED, {**NO_SWEEP, 18: (1007, 1009.5, 1003, 1009)})
    assert find_setups("BTC", bars, now_of(WED), "ict-no-sweep") == []
    bars, _ = build(WED, shifted(NO_SWEEP, 4))
    assert find_setups("BTC", bars, now_of(WED), "ict-no-sweep") == []
    bars, _ = build(date(2026, 1, 17), NO_SWEEP)
    assert find_setups("BTC", bars, now_of(date(2026, 1, 17)), "ict-no-sweep") == []


def test_variant_no_sweep_is_causal():
    bars, _ = build(WED, NO_SWEEP)
    full = find_setups("BTC", bars, now_of(WED), "ict-no-sweep")
    for n in range(45):
        cut = ny_ms(WED) + n * INTERVAL_MS
        assert find_setups("BTC", bars, cut, "ict-no-sweep") == [s for s in full if s.shift_ts + INTERVAL_MS <= cut]


def test_unknown_variant_is_refused():
    with pytest.raises(ValueError):
        find_setups("BTC", [], 0, "ict-fancy")


# ---------------------------------------------------------------------------------------------
# walk_trade


def candle(setup, offset_candles, o, h, lo, c):
    """A 15-minute candle `offset_candles` after the shift candle closed."""
    return Bar(setup.shift_ts + INTERVAL_MS * (1 + offset_candles), o, h, lo, c)


def test_walk_waiting_and_open():
    s = long_setup()
    assert walk_trade(s, []).status == "waiting"
    assert walk_trade(s, [Bar(s.shift_ts, 1, 2000, 0.1, 1)]).status == "waiting"  # the shift candle itself is skipped
    assert walk_trade(s, [candle(s, 0, 1008, 1010, 1006, 1009)]).status == "waiting"  # never reaches the entry
    out = walk_trade(s, [candle(s, 0, 1008, 1010, 1004, 1006)])
    assert out.status == "open"
    assert (out.entry_ts, out.entry_price) == (s.shift_ts + INTERVAL_MS, s.entry)
    assert out.exit_ts is None and out.r is None


def test_walk_won_and_lost():
    s = long_setup()
    out = walk_trade(s, [candle(s, 0, 1008, 1010, 1004, 1006), candle(s, 1, 1006, 1017, 1005, 1016)])
    assert out.status == "won" and out.exit_price == s.target and out.r == 2.0
    assert out.exit_ts == s.shift_ts + 2 * INTERVAL_MS
    out = walk_trade(s, [candle(s, 0, 1008, 1010, 1004, 1006), candle(s, 1, 1006, 1008, 998, 999)])
    assert out.status == "lost" and out.exit_price == s.stop and out.r == -1.0


def test_walk_stop_and_target_in_one_candle_is_the_stop():
    s = long_setup()
    out = walk_trade(s, [candle(s, 0, 1008, 1010, 1004, 1006), candle(s, 1, 1006, 1020, 990, 1000)])
    assert out.status == "lost" and out.r == -1.0


def test_walk_entry_candle_reaching_the_stop_is_a_loss():
    s = long_setup()
    out = walk_trade(s, [candle(s, 0, 1008, 1010, 990, 1000)])
    assert out.status == "lost" and out.entry_price == s.entry and out.exit_price == s.stop and out.r == -1.0
    assert out.entry_ts == out.exit_ts


def test_walk_entry_candle_reaching_the_target_does_not_win_it():
    s = long_setup()
    out = walk_trade(s, [candle(s, 0, 1008, 1020, 1004, 1018)])
    assert out.status == "open"


def test_walk_cancelled_before_entry():
    s = long_setup()
    out = walk_trade(s, [candle(s, 0, 1010, 1017, 1008, 1015)])  # the target is reached, the entry never was
    assert out.status == "cancelled_target_first" and out.exit_ts == s.shift_ts + INTERVAL_MS
    out = walk_trade(s, [candle(s, 0, 1017, 1018, 1016, 1017)])  # opens beyond the target
    assert out.status == "cancelled_target_first"
    out = walk_trade(s, [candle(s, 0, 997, 998, 996, 997)])  # opens beyond the stop
    assert out.status == "cancelled_stop_first" and out.entry_ts is None


def test_walk_expired():
    s = long_setup()
    late = Bar(s.entry_until_ts, 1008, 1010, 1004, 1006)  # would fill, but the window is over
    out = walk_trade(s, [candle(s, 0, 1008, 1010, 1006, 1009), late])
    assert out.status == "expired"
    last_inside = Bar(s.entry_until_ts - INTERVAL_MS, 1008, 1010, 1004, 1006)
    assert walk_trade(s, [last_inside]).status == "open"


def test_walk_session_end():
    s = long_setup()
    fill = candle(s, 0, 1008, 1010, 1004, 1006)
    close_candle = Bar(s.session_end_ts, 1010.5, 1012, 1009, 1011)
    out = walk_trade(s, [fill, Bar(s.session_end_ts - 3_600_000, 1006, 1012, 1005, 1010), close_candle])
    assert out.status == "session_end"
    assert out.exit_ts == s.session_end_ts and out.exit_price == 1010.5
    assert out.r == pytest.approx((1010.5 - s.entry) / (s.entry - s.stop))
    # candles of any interval work: one-minute candles after the fill
    minutes = [Bar(s.shift_ts + INTERVAL_MS * 2 + i * 60_000, 1006, 1007, 1005, 1006) for i in range(5)]
    assert walk_trade(s, [fill, *minutes]).status == "open"


def test_walk_short():
    bars, _ = build(WED, mirrored(LONG))
    s = only(find_setups("BTC", bars, now_of(WED)))
    assert walk_trade(s, [candle(s, 0, 1002, 1004, 1000, 1001)]).status == "waiting"
    fill = candle(s, 0, 1004, 1006, 1002, 1004)
    assert walk_trade(s, [fill]).status == "open"
    out = walk_trade(s, [fill, candle(s, 1, 1004, 1005, 990, 992)])
    assert out.status == "won" and out.r == 2.0 and out.exit_price == s.target
    out = walk_trade(s, [fill, candle(s, 1, 1004, 1013, 1003, 1012)])
    assert out.status == "lost" and out.r == -1.0
    assert walk_trade(s, [fill, candle(s, 1, 1004, 1013, 980, 1012)]).status == "lost"
    assert walk_trade(s, [candle(s, 0, 998, 1000, 990, 995)]).status == "cancelled_target_first"
    assert walk_trade(s, [candle(s, 0, 1015, 1016, 1014, 1015)]).status == "cancelled_stop_first"
    out = walk_trade(s, [fill, Bar(s.session_end_ts, 1003, 1004, 1002, 1003)])
    assert out.status == "session_end" and out.r == pytest.approx((s.entry - 1003) / (s.stop - s.entry))


def test_every_status_is_produced_by_the_walk():
    s = long_setup()
    fill = candle(s, 0, 1008, 1010, 1004, 1006)
    cases = {
        "waiting": [],
        "open": [fill],
        "won": [fill, candle(s, 1, 1006, 1017, 1005, 1016)],
        "lost": [fill, candle(s, 1, 1006, 1008, 998, 999)],
        "cancelled_target_first": [candle(s, 0, 1010, 1017, 1008, 1015)],
        "cancelled_stop_first": [candle(s, 0, 997, 998, 996, 997)],
        "expired": [Bar(s.entry_until_ts, 1008, 1010, 1004, 1006)],
        "session_end": [fill, Bar(s.session_end_ts, 1010.5, 1012, 1009, 1011)],
    }
    produced = {name: walk_trade(s, candles).status for name, candles in cases.items()}
    assert produced == {name: name for name in cases}
    assert set(produced.values()) == set(STATUSES)


def test_gap_through_the_stop_loses_more_than_one_r():
    s = long_setup()
    fill = candle(s, 0, 1008, 1010, 1004, 1006)
    out = walk_trade(s, [fill, candle(s, 1, 990, 995, 985, 986)])
    assert out.status == "lost" and out.exit_price == 990
    assert out.r == pytest.approx((990 - s.entry) / (s.entry - s.stop)) and out.r < -2
    bars, _ = build(WED, mirrored(LONG))
    sh = only(find_setups("BTC", bars, now_of(WED)))
    out = walk_trade(sh, [candle(sh, 0, 1004, 1006, 1002, 1004), candle(sh, 1, 1020, 1025, 1019, 1022)])
    assert out.status == "lost" and out.exit_price == 1020
    assert out.r == pytest.approx((sh.entry - 1020) / (sh.stop - sh.entry)) and out.r < -1
    # an ordinary stop touch is still exactly -1R
    out = walk_trade(s, [fill, candle(s, 1, 1006, 1008, 998, 999)])
    assert out.r == -1.0


# ---------------------------------------------------------------------------------------------
# size_for_risk and DayLimits


def test_size_for_risk():
    assert size_for_risk(1000, 100, 99) == pytest.approx(10)  # 1% of 1000 over a 1.0 stop
    assert size_for_risk(1000, 100, 101) == pytest.approx(10)  # short
    # 1% risk would be 100 units, 10,000 in position; the cap of 3x the money allows 30 units
    assert size_for_risk(1000, 100, 99.9) == pytest.approx(30)
    assert size_for_risk(1000, 100, 99.9, max_gross=1.0) == pytest.approx(10)
    assert size_for_risk(1000, 100, 99, risk_share=0.005) == pytest.approx(5)
    assert size_for_risk(1000, 100, 100) == 0.0
    assert size_for_risk(0, 100, 99) == 0.0


def test_day_limits():
    limits = DayLimits()
    money = 1000.0
    assert limits.allows("BTC", [], money)
    assert not limits.allows("BTC", [DayTrade("BTC", open=True)], money)  # one open trade per coin
    assert limits.allows("ETH", [DayTrade("BTC", open=True)], money)
    two = [DayTrade("BTC", pnl=5.0), DayTrade("BTC", pnl=-5.0)]
    assert not limits.allows("BTC", two, money)  # the third trade of the coin that day
    assert limits.refusal("BTC", two, money) is not None
    assert limits.allows("ETH", two, money)
    one = [DayTrade("BTC", pnl=-10.0)]
    assert limits.allows("BTC", one, money)  # 1% loss: still fine
    assert limits.allows("ETH", [DayTrade("BTC", pnl=-19.99)], money)
    assert not limits.allows("ETH", [DayTrade("BTC", pnl=-20.0)], money)  # 2% lost today, any coin
    assert limits.allows("ETH", [DayTrade("BTC", pnl=-30.0), DayTrade("BTC", pnl=15.0), DayTrade("ETH", pnl=3)], money)
    # an open trade's unrealised result is not counted as the day's loss
    assert limits.allows("ETH", [DayTrade("BTC", open=True, pnl=-50.0)], money)


def test_setup_is_a_frozen_value():
    s = long_setup()
    assert isinstance(s, Setup)
    with pytest.raises(FrozenInstanceError):
        s.entry = 1.0  # type: ignore[misc]
    assert session_end_ts(WED) == s.session_end_ts


# ---------------------------------------------------------------------------------------------
# Rules pinned by review


def test_a_shift_candle_is_judged_once_against_the_earliest_pending_sweep():
    overrides = {12: (1005, 1007, 1004, 1005), 15: (1003, 1004, 960, 1003), 16: (1003, 1004, 999, 1003),
                 17: (1003, 1007, 1002, 1007), 18: (1007, 1009.5, 1005, 1009)}
    bars, _ = build(WED, overrides)
    setups, rejections = find_setups_with_rejections("BTC", bars, now_of(WED))
    assert setups == []
    assert [(r.reason, r.sweep_ts, r.shift_ts) for r in rejections] == [
        ("stop_too_wide", ny_ms(WED) + 15 * INTERVAL_MS, ny_ms(WED) + 18 * INTERVAL_MS)]


def test_no_sweep_variant_also_needs_the_previous_day():
    for count in (0, 89):
        bars, _ = build(WED, NO_SWEEP, prev_count=count)
        assert find_setups("BTC", bars, now_of(WED), "ict-no-sweep") == []
    bars, _ = build(WED, NO_SWEEP, prev_count=90)
    assert len(find_setups("BTC", bars, now_of(WED), "ict-no-sweep")) == 1


def test_the_swing_look_back_is_32_candles_in_time_not_in_list_positions():
    def overrides(b):
        return {34 - b: (1005, 1007, 1004, 1005), 34: (1003, 1004, 999, 1003), 35: (1003, 1007, 1002, 1007),
                36: (1007, 1009.5, 1005, 1009)}

    bars, _ = build(WED, overrides(32))
    assert len(find_setups("BTC", bars, now_of(WED))) == 1
    assert reasons(overrides(33)) == ["no_swing_high"]
    # missing candles do not stretch the look-back: swing at 2, sweep at 36 (34 back), candles 5 to 28 absent
    ov = {2: (1005, 1007, 1004, 1005), 36: (1003, 1004, 999, 1003), 37: (1003, 1007, 1002, 1007),
          38: (1007, 1009.5, 1005, 1009)}
    bars, midnight = build(WED, ov)
    gappy = [b for b in bars if not midnight + 5 * INTERVAL_MS <= b.t < midnight + 29 * INTERVAL_MS]
    assert find_setups("BTC", gappy, now_of(WED)) == []


def test_a_swing_confirmed_by_the_sweep_candle_itself_is_used():
    bars, _ = build(WED, {**LONG, 12: TODAY_BASE, 14: (1005, 1007, 1004, 1005)})  # swing 14, sweep 16 = 14 + 2
    assert len(find_setups("BTC", bars, now_of(WED))) == 1


def test_the_latest_gap_is_used():
    ov = {10: (1005, 1007, 1004, 1005), 13: (1003, 1004, 999, 1003), 14: (1003, 1005.5, 1003, 1005.5),
          15: (1005.5, 1006, 1004.5, 1006), 16: (1006, 1007, 1005.5, 1007), 17: (1007, 1009.5, 1006.5, 1009)}
    bars, _ = build(WED, ov)
    s = only(find_setups("BTC", bars, now_of(WED)))
    assert s.fvg == (1006, 1006.5) and s.entry == 1006.25


def test_no_sweep_variant_takes_only_the_first_close_above_the_swing():
    bars, _ = build(WED, {**shifted(NO_SWEEP, -2), 17: (1009, 1010, 1008, 1009.8)})
    s = only(find_setups("BTC", bars, now_of(WED), "ict-no-sweep"))
    assert s.shift_ts == ny_ms(WED) + 16 * INTERVAL_MS


def test_no_sweep_stop_window_is_the_eight_candles_before_the_shift():
    bars, _ = build(WED, {**NO_SWEEP, 10: (1005, 1006, 990, 1005)})  # 8 before the shift at 18: inside
    assert only(find_setups("BTC", bars, now_of(WED), "ict-no-sweep")).stop == pytest.approx(990 * 0.9995)
    bars, _ = build(WED, {**NO_SWEEP, 9: (1005, 1006, 980, 1005)})  # 9 before: outside
    assert only(find_setups("BTC", bars, now_of(WED), "ict-no-sweep")).stop == pytest.approx(1001 * 0.9995)


@pytest.mark.parametrize("low, ok", [(974.5, False), (975.5, True)])
def test_stop_too_wide_boundary(low, ok):
    bars, _ = build(WED, {**LONG, 16: (1003, 1004, low, 1003)})
    assert (len(find_setups("BTC", bars, now_of(WED))) == 1) == ok


@pytest.mark.parametrize("low, ok", [(999.7, False), (999.6, True)])
def test_stop_too_tight_boundary(low, ok):
    ov = {**LONG, 16: (1001, 1001.5, low, 1001), 17: (1001, 1007, 1000.5, 1007), 18: (1007, 1009, 1001.8, 1009)}
    bars, _ = build(WED, ov)
    assert (len(find_setups("BTC", bars, now_of(WED))) == 1) == ok
