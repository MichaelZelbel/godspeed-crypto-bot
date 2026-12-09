"""The ICT setup on 5-minute candles: the rule is counted in candles, so the same cases give the same setups on a
shorter candle; a day needs 270 of its 288; the entry window is 12 candles; nothing uses a candle before it closed;
the 15-minute rule is unchanged beside it."""

from datetime import timedelta

import pytest

from godspeed_crypto_bot import ict
from godspeed_crypto_bot.ict import CANDLE_MS, Bar

from .test_ict import LONG, WED, build, five_minute, mirrored, ny_ms

M5, M15 = CANDLE_MS["5m"], CANDLE_MS["15m"]


def five(overrides=None, day=WED, n=132, prev_count=None):
    bars, _ = build(day, five_minute(LONG if overrides is None else overrides), n=n, prev_count=prev_count, step=M5)
    return bars


def now5(day=WED, n=132):
    return ny_ms(day) + n * M5


def found(bars, now, variant="ict"):
    return ict.find_setups("BTC", bars, now, variant, interval_ms=M5)


def test_the_book_rule_is_five_minutes_and_fifteen_stays_for_the_comparison():
    assert ict.BOOK_CANDLES == "5m" and ict.BOOK_INTERVAL_MS == M5 == 300_000
    assert M15 == 900_000
    assert ict.candles_per_day(M5) == 288 and ict.min_day_candles(M5) == 270
    assert ict.candles_per_day(M15) == 96 and ict.min_day_candles(M15) == 90


def test_the_textbook_long_on_five_minute_candles_is_the_same_setup_in_candles():
    [s5] = found(five(), now5())
    bars15, _ = build(WED, LONG)
    [s15] = ict.find_setups("BTC", bars15, ny_ms(WED) + 44 * M15, interval_ms=M15)
    midnight = ny_ms(WED)
    assert (s5.side, s5.variant, s5.level, s5.fvg, s5.entry) == (s15.side, s15.variant, s15.level, s15.fvg, s15.entry)
    assert (s5.stop, s5.target) == (s15.stop, s15.target)
    # the same three consecutive candles, and the shift candle closes at the same clock time
    assert s5.sweep_ts == midnight + 54 * M5 and s5.shift_ts == midnight + 56 * M5
    assert s5.shift_ts + M5 == s15.shift_ts + M15
    assert s5.interval_ms == M5 and s15.interval_ms == M15
    assert s5.session_end_ts == s15.session_end_ts == ny_ms(WED, 16)


def test_the_short_is_the_mirror_on_five_minute_candles():
    bars, _ = build(WED, five_minute(mirrored(LONG)), n=132, step=M5)
    [s] = found(bars, now5())
    assert s.side == "short" and s.level == 1010 and s.fvg == (1005, 1006) and s.entry == 1005.5


def test_the_entry_window_is_sixty_minutes_which_is_twelve_five_minute_candles():
    [s] = found(five(), now5())
    assert s.entry_until_ts == s.shift_ts + M5 + 3_600_000
    assert (s.entry_until_ts - (s.shift_ts + M5)) // M5 == 12
    assert ict.ENTRY_WINDOW_MS == 12 * M5 == 4 * M15  # an hour whatever the candle length


def test_a_day_with_269_candles_gives_no_setups_and_one_with_270_does():
    assert found(five(prev_count=269), now5()) == []
    [s] = found(five(prev_count=270), now5())
    assert s.side == "long"
    # 96 candles a day (the 15-minute count) is far too few on 5 minutes, and 288 is the whole day
    assert found(five(prev_count=96), now5()) == []
    assert len(found(five(prev_count=288), now5())) == 1


def test_a_fifteen_minute_day_count_does_not_pass_on_five_minutes_or_the_reverse():
    bars15, _ = build(WED, LONG, prev_count=90)
    assert len(ict.find_setups("BTC", bars15, ny_ms(WED) + 44 * M15, interval_ms=M15)) == 1
    bars15, _ = build(WED, LONG, prev_count=89)
    assert ict.find_setups("BTC", bars15, ny_ms(WED) + 44 * M15, interval_ms=M15) == []


def test_no_candle_is_used_before_it_has_closed():
    bars = five()
    midnight = ny_ms(WED)
    shift_close = midnight + 57 * M5
    assert found(bars, shift_close - 1) == []
    assert len(found(bars, shift_close)) == 1
    full = found(bars, now5())
    for n in range(40, 133, 4):
        cut_now = midnight + n * M5
        cut = found(bars, cut_now)
        for s in cut:
            assert s.shift_ts + M5 <= cut_now
        kept = [b for b in bars if b.t + M5 <= cut_now]
        assert found(kept, cut_now) == cut  # the candles after the cut cannot change it
        assert [s for s in full if s.shift_ts + M5 <= cut_now] == cut


def test_the_look_back_and_the_shift_window_are_counted_in_candles_not_minutes():
    # the swing high 32 candles before the sweep still counts, one candle more does not (160 minutes on 5m)
    sweep = 54

    def pattern(swing_at, sweep_at, shift_after):
        s = sweep_at + shift_after
        return {swing_at: LONG[12], sweep_at: LONG[16], s - 2: (1003, 1004, 1002, 1003), s - 1: LONG[17], s: LONG[18]}

    near, _ = build(WED, pattern(sweep - 32, sweep, 3), n=140, step=M5)
    far, _ = build(WED, pattern(sweep - 33, sweep, 3), n=140, step=M5)
    assert len(found(near, now5(n=140))) == 1
    assert found(far, now5(n=140)) == []
    # the shift must close within 8 candles (40 minutes) of the sweep candle: the 8th counts, the 9th is too late
    sweep = 40
    eighth, _ = build(WED, pattern(sweep - 6, sweep, 8), n=140, step=M5)
    ninth, _ = build(WED, pattern(sweep - 6, sweep, 9), n=140, step=M5)
    assert len(found(eighth, now5(n=140))) == 1
    assert found(ninth, now5(n=140)) == []


def test_a_hole_in_the_candles_is_not_walked_across_on_five_minutes():
    bars = five()
    midnight = ny_ms(WED)
    gappy = [b for b in bars if not midnight + 40 * M5 <= b.t < midnight + 52 * M5]
    assert found(gappy, now5()) == []


def test_walk_trade_starts_after_the_shift_candle_closes_on_either_length():
    [s5] = found(five(), now5())
    fill = Bar(s5.shift_ts + M5, 1006, 1008, 1004, 1006)
    assert ict.walk_trade(s5, [Bar(s5.shift_ts, 1, 2000, 0.1, 1)]).status == "waiting"  # the shift candle is skipped
    assert ict.walk_trade(s5, [fill]).status == "open" and ict.walk_trade(s5, [fill]).entry_ts == s5.shift_ts + M5
    # the window ends 12 candles after the shift candle closed
    late = Bar(s5.shift_ts + M5 + 12 * M5, 1006, 1008, 1004, 1006)
    assert ict.walk_trade(s5, [late]).status == "expired"
    inside = Bar(s5.shift_ts + M5 + 11 * M5, 1006, 1008, 1004, 1006)
    assert ict.walk_trade(s5, [inside]).status == "open"


def test_an_unknown_candle_length_is_refused():
    with pytest.raises(ValueError):
        ict.find_setups("BTC", [], 0, interval_ms=60_000)


def test_the_variants_run_on_five_minutes_too():
    bars = five()
    assert len(found(bars, now5(), "ict-no-fvg")) == 1
    assert ict.previous_day_levels(bars, WED, M5) == (1010, 1000)
    assert ict.previous_day_levels(bars, WED + timedelta(days=1), M5) is None  # the next day has too few candles


def test_what_is_closed_depends_on_the_candle_length_given():
    bars = five()
    now = ny_ms(WED) + 60 * M5
    on_5 = ict._prepare(bars, now, M5)
    on_15 = ict._prepare(bars, now, M15)
    assert on_5[-1].t == now - M5  # a 5-minute candle is closed 5 minutes after it opened
    assert on_15[-1].t == now - M15  # the same list read as 15-minute candles: the last two have not closed
    assert len(on_5) - len(on_15) == 2


def test_a_hole_inside_the_look_back_stops_the_swing_by_time_not_by_candle_count():
    sweep = 54
    midnight = ny_ms(WED)

    def swing_at(j):
        return {j: LONG[12], sweep: LONG[16], sweep + 1: (1003, 1004, 1002, 1003), sweep + 2: LONG[17],
                sweep + 3: LONG[18]}

    # the swing high 32 candles back (160 minutes) counts
    bars, _ = build(WED, swing_at(sweep - 32), n=140, step=M5)
    assert len(found(bars, now5(n=140))) == 1
    # a hole of 16 candles: the swing is 18 list places away but 34 candles of time away
    bars, _ = build(WED, swing_at(sweep - 34), n=140, step=M5)
    long_gone = [b for b in bars if not midnight + 30 * M5 <= b.t < midnight + 46 * M5]
    assert found(long_gone, now5(n=140)) == []
