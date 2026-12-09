"""The candle archive and the exchange's intraday candles (paged by time, at most 5,000 per request)."""

from godspeed_crypto_bot.candles import CandleArchive
from godspeed_crypto_bot.venue.base import IntradayCandle
from godspeed_crypto_bot.venue.hyperliquid import CANDLE_LIMIT, HyperliquidMarketData

STEP = 900_000


def c(t, close=100.0):
    return IntradayCandle(t, t + STEP - 1, close, close + 1, close - 1, close, 5.0, 3)


def test_the_archive_appends_deduplicates_and_reads_a_range(tmp_path):
    a = CandleArchive(tmp_path)
    assert a.last_open("BTC") is None and a.read("BTC") == []
    assert a.append("BTC", [c(STEP * 2), c(STEP * 1), c(STEP * 1)]) == 2
    assert a.append("BTC", [c(STEP * 1, close=999.0), c(STEP * 3)]) == 1  # a stored open time is never changed
    bars = a.read("BTC")
    assert [b.t for b in bars] == [STEP, STEP * 2, STEP * 3] and bars[0].close == 100.0
    assert [b.t for b in a.read("BTC", STEP * 2, STEP * 3)] == [STEP * 2, STEP * 3]
    assert [b.t for b in a.read("BTC", end_ms=STEP)] == [STEP]
    assert a.last_open("BTC") == STEP * 3
    assert a.read("ETH") == []  # a file per coin


def test_a_line_cut_short_by_a_crash_is_skipped_and_the_next_append_starts_a_fresh_line(tmp_path):
    a = CandleArchive(tmp_path)
    a.append("BTC", [c(STEP)])
    with open(a.path("BTC"), "a", encoding="utf-8") as fh:
        fh.write("1800000,100.0,10")  # half a line
    assert [b.t for b in a.read("BTC")] == [STEP]
    a.append("BTC", [c(STEP * 3)])
    assert [b.t for b in a.read("BTC")] == [STEP, STEP * 3]


def test_the_archive_reads_back_what_ict_takes(tmp_path):
    from godspeed_crypto_bot import ict

    a = CandleArchive(tmp_path)
    a.append("BTC", [c(0)])
    assert isinstance(a.read("BTC")[0], ict.Bar)


class Rows:
    """candleSnapshot as Hyperliquid answers it: at most 5,000 candles, the earliest or the latest of the range."""

    def __init__(self, first, last, latest=True):
        self.times = list(range(first, last + 1, STEP))
        self.latest, self.calls = latest, []

    def candles_snapshot(self, name, interval, start, end):
        self.calls.append((name, interval, start, end))
        inside = [t for t in self.times if start <= t <= end]
        inside = inside[-CANDLE_LIMIT:] if self.latest else inside[:CANDLE_LIMIT]
        return [{"t": t, "T": t + STEP - 1, "s": name, "i": interval, "o": "1", "c": "2", "h": "3", "l": "0.5",
                 "v": "7", "n": 4} for t in inside]


def md(info):
    return HyperliquidMarketData("mainnet", coins=("BTC",), info=info)


class Inst:
    name = "BTC"


def test_intraday_candles_are_paged_by_time_whichever_end_the_exchange_answers_with():
    n = CANDLE_LIMIT * 2 + 700
    for latest in (True, False):
        info = Rows(0, (n - 1) * STEP, latest)
        out = md(info).intraday_candles(Inst, "15m", 0, (n - 1) * STEP)
        assert [x.t for x in out] == list(range(0, n * STEP, STEP)), latest
        assert len(info.calls) == 3
        assert out[0].open == 1.0 and out[0].high == 3.0 and out[0].low == 0.5 and out[0].close_t == STEP - 1


def test_a_range_where_the_history_ends_stops_there_and_a_short_range_is_one_request():
    info = Rows(10 * STEP, 20 * STEP)  # the history starts at 10
    out = md(info).intraday_candles(Inst, "15m", 0, 100 * STEP)
    assert [x.t for x in out] == [t * STEP for t in range(10, 21)] and len(info.calls) == 1
    assert md(Rows(0, 0)).intraday_candles(Inst, "1m", 5 * STEP, 6 * STEP) == []


def test_only_the_two_intervals_are_known():
    import pytest

    with pytest.raises(ValueError):
        md(Rows(0, 0)).intraday_candles(Inst, "1h", 0, 1)
