"""The trend gate's practice book: a known 12-day sequence with the gate switching on and off gives exact rows, trades,
costs and equity; a re-run and a missed-day catch-up give identical records; the book with fills at the close equals
``trend_gate.walk`` day for day; hold matches a hand calculation; the module cannot reach an exchange, a key or live
mode; the fill rule (a stale or far-off price is not used); the one gap that decides the verdict; the price cache
(a missing or short day is never locked in); and the command ends in one sentence, never a traceback."""

import ast
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from godspeed_crypto_bot import backtest, cli, records
from godspeed_crypto_bot import trend_gate as tg
from godspeed_crypto_bot import trend_gate_book as book
from godspeed_crypto_bot.venue.base import Candle, Instrument

COINS = tg.COINS
HIST = 412  # days of history before the 12-day sequence is over: 28 + 364 values exist from day 392
FIRST = date(2024, 1, 1)
RATE = tg.PERP_FEE + tg.MODEL_SLIPPAGE["BTC"]
assert tg.MODEL_SLIPPAGE["BTC"] == tg.MODEL_SLIPPAGE["ETH"]


def make_closes():
    """Accelerating growth (every r28 a new high: gate on) for 7 days, so tranches 0 and 1 are re-decided long while
    already long (day 5, 6), then a crash (gate off, three tranches sell) and a spike (gate on again)."""
    import math

    btc, eth = [], []
    for k in range(HIST):
        g = math.exp(0.00004 * k * k)
        if k >= 400:  # the 12 days of the test: day 400 is the first of them
            step = k - 400
            g *= {0: 1.0, 1: 1.02, 2: 1.03, 3: 1.04, 4: 1.05, 5: 1.06, 6: 1.07, 7: 0.5, 8: 0.45, 9: 0.4, 10: 3.0, 11: 5.0}[step]
        btc.append(100.0 * g)
        eth.append(10.0 * g * (1 + 0.05 * math.sin(k)))
    return {"BTC": btc, "ETH": eth}


CLOSES = make_closes()
ALL_DAYS = [FIRST + timedelta(days=k) for k in range(HIST)]
START = 400  # index of the book's first day


def history(upto):
    """The history through index ``upto`` (inclusive): what the book may see on the day after it."""
    return ALL_DAYS[: upto + 1], {c: CLOSES[c][: upto + 1] for c in COINS}


def close_time(k):
    """00:00 UTC after day k: the moment its daily candle closes."""
    return datetime(ALL_DAYS[k].year, ALL_DAYS[k].month, ALL_DAYS[k].day, tzinfo=timezone.utc) + timedelta(days=1)


def read(k, minutes=5):
    return close_time(k) + timedelta(minutes=minutes)


def today_after(upto):
    return ALL_DAYS[upto] + timedelta(days=1)


def funding_for(days_idx):
    return {c: {ALL_DAYS[k]: (0.0001 * (1 + (k % 3)), 24) for k in days_idx} for c in COINS}


FUND = funding_for(range(HIST))


def store(tmp_path, name="s.db"):
    return records.Store(tmp_path / name, "paper", "mainnet")


def rows(st):
    return [dict(r) for r in st.db.execute("SELECT * FROM trend_gate_days ORDER BY day")]


def close_px(k):
    return {c: CLOSES[c][k] for c in COINS}


# ---- the known sequence

def reference(first, last):
    """An independent, plain calculation of the rule from index ``first`` to ``last``, fills at the close."""
    days, closes = history(HIST - 1)
    gates = tg.gate_series(tg.index_series(closes))
    cash = [400.0] * 5
    qty = [{c: 0.0 for c in COINS} for _ in range(5)]
    out = []

    def move(j, c, to, px, trades):
        notional = abs(to - qty[j][c]) * px[c]
        cash[j] += (qty[j][c] - to) * px[c] - notional * RATE
        trades.append({"tranche": j, "coin": c, "from": qty[j][c], "to": to, "price": px[c],
                       "fee": notional * tg.PERP_FEE, "slippage": notional * tg.MODEL_SLIPPAGE[c]})
        qty[j][c] = to

    for k in range(first, last + 1):
        px = close_px(k)
        fund = 0.0
        trades = []
        if k > first:
            for c in COINS:
                for j in range(5):
                    pay = FUND[c][ALL_DAYS[k]][0] * qty[j][c] * px[c]
                    cash[j] -= pay
                    fund -= pay
        for j in range(5):  # funding out of the tranche's money pushed it below zero: it sells down a little
            if cash[j] < 0:
                held = sum(qty[j][c] * px[c] for c in COINS)
                keep = 1 - (-cash[j] / (1 - RATE)) / held
                for c in COINS:
                    move(j, c, qty[j][c] * keep, px, trades)
        j = (k - first) % 5
        stay = gates[k].on and any(qty[j][c] > 0 for c in COINS)
        if gates[k].on:
            if not stay:  # a tranche that stays long trades nothing
                put = cash[j] / (1 + RATE)
                total = sum(SUPPLY_PX(px)[c] for c in COINS)
                for c in COINS:
                    move(j, c, put * (SUPPLY_PX(px)[c] / total) / px[c], px, trades)
        else:
            for c in COINS:
                if qty[j][c]:
                    move(j, c, 0.0, px, trades)
        equity = sum(cash) + sum(qty[i][c] * px[c] for i in range(5) for c in COINS)
        out.append({"gate": gates[k].on, "equity": equity, "fees": sum(t["fee"] + t["slippage"] for t in trades),
                    "funding": fund, "trades": trades, "stayed_long": stay})
    return out


def SUPPLY_PX(px):
    return {c: tg.SUPPLY[c] * px[c] for c in COINS}


def run_daily(st, mids_as_close=True):
    for k in range(START, START + 12):
        days, closes = history(k)
        mids = close_px(k) if mids_as_close else None
        book.run(st, days, closes, FUND, mids, today_after(k), read_at=read(k))


def test_known_12_day_sequence_gate_switches_and_rows_match_an_independent_calculation(tmp_path):
    st = store(tmp_path)
    run_daily(st)
    got = rows(st)
    assert [r["day"] for r in got] == [str(ALL_DAYS[k]) for k in range(START, START + 12)]
    ref = reference(START, START + 11)
    gates = [bool(r["gate"]) for r in got]
    assert gates == [x["gate"] for x in ref]
    assert gates == [True] * 7 + [False] * 3 + [True] * 2
    # a tranche re-decided long while already long trades nothing: days 5, 6 (tranches 0, 1) and 10, 11 (0, 1 again)
    assert [bool(x["stayed_long"]) for x in ref] == [False] * 5 + [True, True] + [False] * 3 + [True, True]
    for r, x in zip(got, ref, strict=True):
        assert r["equity"] == pytest.approx(x["equity"], rel=1e-12)
        assert r["fees"] + r["slippage"] == pytest.approx(x["fees"], rel=1e-9, abs=1e-12)
        assert r["funding"] == pytest.approx(x["funding"], rel=1e-9, abs=1e-12)
        assert r["r28"] is not None and r["rank"] is not None and r["history_values"] > 365
        want = x["trades"]
        have = json.loads(r["trades"])
        assert [(t["tranche"], t["coin"]) for t in have] == [(t["tranche"], t["coin"]) for t in want]
        for h, w in zip(have, want, strict=True):  # coin, side, quantity, price, fee, slippage by content
            assert (h["to"] > h["from"]) == (w["to"] > w["from"])
            assert h["from"] == pytest.approx(w["from"], rel=1e-9, abs=1e-15) and h["to"] == pytest.approx(w["to"], rel=1e-9, abs=1e-15)
            assert h["price"] == pytest.approx(w["price"]) and h["fee"] == pytest.approx(w["fee"], rel=1e-9)
            assert h["slippage"] == pytest.approx(w["slippage"], rel=1e-9)
    stored = [dict(t) for t in st.db.execute("SELECT * FROM trend_gate_trades ORDER BY id")]
    flat = [(str(ALL_DAYS[START + i]), t) for i, x in enumerate(ref) for t in x["trades"]]
    assert len(stored) == len(flat)
    for row, (day, t) in zip(stored, flat, strict=True):
        assert (row["day"], row["tranche"], row["coin"]) == (day, t["tranche"], t["coin"])
        assert row["quantity_from"] == pytest.approx(t["from"], rel=1e-9, abs=1e-15)
        assert row["quantity_to"] == pytest.approx(t["to"], rel=1e-9, abs=1e-15)
        assert row["price"] == pytest.approx(t["price"]) and row["fee"] == pytest.approx(t["fee"], rel=1e-9)
    assert got[0]["gate"] and got[0]["equity"] == pytest.approx(2000.0 - 400.0 * RATE / (1 + RATE), rel=1e-12)
    assert all(-1e-12 <= r["exposure"] <= 1 + 1e-12 for r in got)  # never borrowed, never short
    assert [r["late"] for r in got] == [0] * 12 and [r["catch_up"] for r in got] == [0] * 12


def test_book_with_fills_at_the_close_equals_walk_day_for_day(tmp_path):
    st = store(tmp_path)
    run_daily(st, mids_as_close=False)
    days, closes = ALL_DAYS, CLOSES
    on = [g.on for g in tg.gate_series(tg.index_series(closes))]
    w = tg.walk(days, closes, on, FUND, START, 2000.0, tg.BOT_COSTS)
    got = rows(st)
    last = START + 11
    assert [r["equity"] for r in got] == pytest.approx(w.equity[: last - START + 1], rel=1e-12)
    assert [r["exposure"] for r in got] == pytest.approx(w.exposure[: last - START + 1], abs=1e-12)
    assert [r["replay_equity"] for r in got] == pytest.approx([r["equity"] for r in got], rel=1e-12)
    h = tg.walk(days, closes, on, FUND, START, 2000.0, tg.BOT_COSTS, hold=True)
    assert [r["hold_equity"] for r in got] == pytest.approx(h.equity[:12], rel=1e-12)
    assert all(r["catch_up"] == 1 for r in got)  # no price read at run time: every fill was at a stored close


def test_rerun_changes_nothing_and_a_missed_day_catch_up_gives_identical_records(tmp_path):
    a = store(tmp_path, "a.db")
    run_daily(a)
    before = rows(a)
    days, closes = history(START + 11)
    assert book.run(a, days, closes, FUND, close_px(START + 11), today_after(START + 11),
                    read_at=read(START + 11)) == []
    assert rows(a) == before
    assert a.db.execute("SELECT COUNT(*) FROM trend_gate_trades").fetchone()[0] == sum(
        len(json.loads(r["trades"])) for r in before)
    # a second book that missed days 2..9 and is run once on day 11
    b = store(tmp_path, "b.db")
    for k in (START, START + 1):
        d, c = history(k)
        book.run(b, d, c, FUND, close_px(k), today_after(k), read_at=read(k))
    d, c = history(START + 11)
    assert len(book.run(b, d, c, FUND, close_px(START + 11), today_after(START + 11),
                          read_at=read(START + 11))) == 10
    caught = rows(b)

    def same(rs):
        return [{k: v for k, v in r.items() if k not in ("created_at", "catch_up", "mid_read_at", "mids")} for r in rs]

    assert same(caught) == same(before)
    assert [r["catch_up"] for r in caught] == [0, 0] + [1] * 9 + [0]  # only the newest day had a price at run time
    t = "SELECT day, tranche, coin, quantity_from, quantity_to, price, fee, slippage FROM trend_gate_trades ORDER BY id"
    assert [tuple(r) for r in b.db.execute(t)] == [tuple(r) for r in a.db.execute(t)]


def test_fills_use_the_run_time_price_and_store_the_close(tmp_path):
    st = store(tmp_path)
    mid = {c: CLOSES[c][START] * 1.01 for c in COINS}
    d, c = history(START)
    book.run(st, d, c, FUND, mid, today_after(START), read_at=read(START))
    r = rows(st)[0]
    assert json.loads(r["closes"]) == pytest.approx(close_px(START)) and json.loads(r["fills"]) == pytest.approx(mid)
    assert r["catch_up"] == 0
    for t in st.db.execute("SELECT * FROM trend_gate_trades"):
        assert t["price"] == pytest.approx(mid[t["coin"]])
    # filled above the close, marked at the close: the book starts a little under the replay line
    assert r["equity"] < r["replay_equity"]


def test_a_decision_never_reads_a_later_close_and_an_open_day_is_refused(tmp_path):
    k = START + 1
    plain = store(tmp_path, "plain.db")
    d0, c0 = history(START)
    book.run(plain, d0, c0, FUND, None, today_after(START))
    d, c = history(START + 3)
    book.run(plain, d, c, FUND, None, today_after(START + 3))
    # the same history, but every close after day k is a different future (the crash comes earlier, prices differ)
    future = {x: [v if i <= k else v * (0.3 if i % 2 else 2.5) for i, v in enumerate(CLOSES[x][: START + 4])] for x in COINS}
    other = store(tmp_path, "other.db")
    book.run(other, d0, c0, FUND, None, today_after(START))
    book.run(other, d, future, FUND, None, today_after(START + 3))
    a, b = rows(plain), rows(other)
    ignore = ("created_at",)

    def clean(r):
        return {key: v for key, v in r.items() if key not in ignore}

    assert clean(a[0]) == clean(b[0]) and clean(a[1]) == clean(b[1])  # days START and k: identical
    assert clean(a[3]) != clean(b[3])  # the day whose own close differs does differ
    assert a[1]["r28"] == b[1]["r28"] and a[1]["rank"] == b[1]["rank"] and a[1]["trades"] == b[1]["trades"]
    with pytest.raises(book.BookError):
        book.run(store(tmp_path, "y.db"), d, c, FUND, None, d[-1])  # that day is not closed yet


def test_hold_matches_a_hand_calculation(tmp_path):
    st = store(tmp_path)
    run_daily(st, mids_as_close=False)
    got = rows(st)
    invested = 2000.0 / (1 + RATE)  # money = invested + its cost
    index = tg.index_series(CLOSES)
    nofund = store(tmp_path, "nf.db")
    for k in range(START, START + 12):
        d, c = history(k)
        book.run(nofund, d, c, {}, None, today_after(k))
    for r, k in zip(rows(nofund), range(START, START + 12), strict=True):
        assert r["hold_equity"] == pytest.approx(invested * index[k] / index[START], rel=1e-12)
    assert got[0]["hold_equity"] == pytest.approx(invested, rel=1e-12)
    assert got[0]["hold_exposure"] == pytest.approx(invested / invested)


def test_status_reports_the_book_hold_replay_and_the_gaps(tmp_path):
    st = store(tmp_path)
    assert book.status(st)["started"] is False
    run_daily(st)
    s = book.status(st)
    got = rows(st)[-1]
    assert s["last_day"] == got["day"] and s["days_run"] == 12 and s["days_toward_verdict"] == 12
    assert s["days_needed_for_verdict"] == 90 and s["starting_money"] == 2000.0
    assert s["book"]["equity"] == got["equity"] and s["hold"]["equity"] == got["hold_equity"]
    assert s["replay"]["equity"] == got["replay_equity"]
    assert s["cumulative_gap_pp"] == pytest.approx((got["equity"] - got["replay_equity"]) / 2000.0 * 100)
    assert s["verdict_gap_limit_pp"] == 0.25 and s["verdict_gap_pp"] == pytest.approx(0.0, abs=1e-9)  # fills at the close
    assert not {"gap_to_replay_pp", "largest_gap_to_replay_pp", "largest_daily_gap_to_replay_pp"} & set(s)
    assert (s["days_late"], s["days_catch_up"], s["days_funding_short"]) == (0, 0, 0)
    assert "worst_fall" in s["book"] and "worst_fall" in s["hold"]
    assert set(s["book"]) >= {"equity", "exposure", "gate", "rank", "r28", "targets"}
    json.dumps(s)


# ---- nothing in it can trade

FORBIDDEN = {"venue", "execution", "keys", "safety", "golive", "bot", "cli", "selftest", "ict_book", "godspeed",
             "notify", "config", "uninstall", "chat_door", "outbox"}


def test_module_imports_nothing_that_can_sign_reach_an_order_endpoint_read_a_key_or_select_live_mode():
    path = Path(book.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names_ = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    names_ += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not any(part in FORBIDDEN for name in names_ for part in name.split("."))
    code = (
        "import sys, godspeed_crypto_bot.trend_gate_book as b\n"
        "mods = [m for m in sys.modules if m.startswith('godspeed_crypto_bot.')]\n"
        "bad = [m for m in mods if m.split('.')[1] in %r]\n"
        "net = [m for m in sys.modules if m.split('.')[0] in ('hyperliquid', 'eth_account', 'requests', 'websocket')]\n"
        "print(sorted(bad + net))" % (sorted(FORBIDDEN),)
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).resolve().parents[1])
    assert out.stdout.strip() == "[]", out.stdout


def test_command_is_wired_and_status_needs_no_network(tmp_path, capsys):
    from godspeed_crypto_bot import cli

    code = cli.main(["--state-dir", str(tmp_path), "trend-gate", "status"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["started"] is False


# ---- the fill rule: a stale or far-off price is never used

def start_row(tmp_path, mid, minutes, name="f.db"):
    st = store(tmp_path, name)
    d, c = history(START)
    book.run(st, d, c, FUND, mid, today_after(START), read_at=read(START, minutes))
    return rows(st)[0]


def test_a_fresh_mid_inside_the_limits_is_used(tmp_path):
    mid = {c: CLOSES[c][START] * 1.01 for c in COINS}
    r = start_row(tmp_path, mid, 29)
    assert json.loads(r["fills"]) == pytest.approx(mid) and r["late"] == 0 and r["catch_up"] == 0
    assert json.loads(r["mids"]) == pytest.approx(mid) and r["mid_read_at"] == read(START, 29).isoformat()
    assert json.loads(r["closes"]) == pytest.approx(close_px(START))
    assert r["equity"] < r["replay_equity"]  # filled above the close, marked at the close


def test_a_mid_read_45_minutes_late_is_filled_at_the_close_and_flagged_late(tmp_path):
    mid = {c: CLOSES[c][START] * 1.001 for c in COINS}
    r = start_row(tmp_path, mid, 45)
    assert r["late"] == 1 and r["catch_up"] == 0
    assert json.loads(r["fills"]) == pytest.approx(close_px(START))
    assert json.loads(r["mids"]) == pytest.approx(mid) and r["mid_read_at"] == read(START, 45).isoformat()
    assert r["equity"] == pytest.approx(r["replay_equity"], rel=1e-12)


def test_a_mid_3_percent_off_the_close_is_filled_at_the_close_and_flagged_late(tmp_path):
    mid = {c: CLOSES[c][START] * 1.03 for c in COINS}
    r = start_row(tmp_path, mid, 5)
    assert r["late"] == 1 and json.loads(r["fills"]) == pytest.approx(close_px(START))
    assert json.loads(r["mids"]) == pytest.approx(mid)
    one_off = {"BTC": CLOSES["BTC"][START], "ETH": CLOSES["ETH"][START] * 0.97}  # either coin is enough
    assert start_row(tmp_path, one_off, 5, "g.db")["late"] == 1
    assert start_row(tmp_path, {c: CLOSES[c][START] * 1.019 for c in COINS}, 5, "h.db")["late"] == 0


def test_a_mid_read_before_the_close_or_not_a_good_number_is_not_used(tmp_path):
    ok = {c: CLOSES[c][START] for c in COINS}
    assert start_row(tmp_path, ok, -1, "a.db")["late"] == 1  # before the close: not that day's close price
    assert start_row(tmp_path, ok, 30, "b.db")["late"] == 0 and start_row(tmp_path, ok, 31, "c.db")["late"] == 1
    for bad in (float("nan"), float("inf"), 0.0, -5.0, None, "x"):
        r = start_row(tmp_path, {"BTC": CLOSES["BTC"][START], "ETH": bad}, 5, f"bad{abs(hash(str(bad)))}.db")
        assert r["late"] == 1 and json.loads(r["fills"]) == pytest.approx(close_px(START))
        json.loads(r["mids"])  # stored as valid JSON whatever it was


def test_a_missing_read_time_with_a_mid_is_late(tmp_path):
    st = store(tmp_path)
    d, c = history(START)
    book.run(st, d, c, FUND, close_px(START), today_after(START))
    assert rows(st)[0]["late"] == 1


def test_short_funding_days_are_counted(tmp_path):
    st = store(tmp_path)
    d, c = history(START)
    short = {co: {ALL_DAYS[START]: (0.0001, 20)} for co in COINS}
    book.run(st, d, c, short, None, today_after(START))
    d, c = history(START + 1)
    book.run(st, d, c, FUND, None, today_after(START + 1))
    assert book.status(st)["days_funding_short"] == 1


def test_verdict_gap_is_the_largest_single_day_difference_in_returns(tmp_path):
    """Day 0 is filled 1% above the close, day 1 at the close; no funding. Hand calculation from the closed forms."""
    st = store(tmp_path)
    d, c = history(START)
    book.run(st, d, c, {}, {x: CLOSES[x][START] * 1.01 for x in COINS}, today_after(START), read_at=read(START))
    d, c = history(START + 1)
    book.run(st, d, c, {}, None, today_after(START + 1))
    index = tg.index_series(CLOSES)
    put = 400.0 / (1 + RATE)  # tranche 0's money after its entry cost
    v0, v1 = put * index[START] / index[START], put * index[START + 1] / index[START]  # value of a full-weight holding
    replay0 = 1600 + v0
    book0 = 1600 + v0 / 1.01  # the same money bought 1% dearer holds 1% less
    # day 1: tranche 1 buys at the close in both books (worth ``put`` once bought), tranche 0 moved with the market
    book1 = 1200 + put + v1 / 1.01
    replay1 = 1200 + put + v1
    day0 = abs((book0 / 2000 - 1) - (replay0 / 2000 - 1)) * 100
    day1 = abs((book1 / book0 - 1) - (replay1 / replay0 - 1)) * 100
    s = book.status(st)
    assert s["verdict_gap_pp"] == pytest.approx(max(day0, day1), rel=1e-9)
    assert day0 != pytest.approx(day1)  # the max is taken over days, not the last day or the sum
    assert s["cumulative_gap_pp"] == pytest.approx((book1 - replay1) / 2000 * 100, rel=1e-9)
    assert s["verdict_gap_limit_pp"] == 0.25 and "verdict_gap_is" in s


# ---- the price cache never locks in a missing or short day

class Market:
    """Hyperliquid's price calls with answers the test scripts."""

    RETRIES = []

    def __init__(self):
        self.candle_days, self.funding_counts, self.calls, self.mid_values = [], {}, [], {}

    def instruments(self):
        out = {}
        for coin in COINS:
            out[(coin, "perp")] = Instrument(coin, "perp", coin, 3, 2)
            out[(coin, "spot")] = Instrument(coin, "spot", "@" + coin.lower(), 3, 2, token="U" + coin)
        return out

    def daily_candles(self, inst, start, end):
        self.calls.append(("candles", inst.coin, start, end))
        return [Candle(d, CLOSES[inst.coin][ALL_DAYS.index(d)], 0, 0, CLOSES[inst.coin][ALL_DAYS.index(d)], 1, 5, True)
                for d in self.candle_days if start <= d <= end]

    def funding_history(self, coin, start_ms, end_ms):
        self.calls.append(("funding", coin, start_ms, end_ms))
        out = []
        for d, n in self.funding_counts.items():
            for h in range(n):
                t = int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000) + (h + 1) * 3_600_000
                if start_ms <= t <= end_ms:
                    out.append((t, 0.0001))
        return out

    def mids(self):
        self.calls.append(("mids",))
        return self.mid_values


def test_the_candle_cache_advances_only_to_the_last_day_received(tmp_path):
    m = Market()
    inst = m.instruments()[("BTC", "perp")]
    m.candle_days = ALL_DAYS[:30]
    cache = backtest.PriceCache(tmp_path, m, ALL_DAYS[39])
    assert max(cache.candles(inst)) == ALL_DAYS[29]  # the exchange had nothing newer: not locked in
    m.candle_days = ALL_DAYS[:40]
    assert max(backtest.PriceCache(tmp_path, m, ALL_DAYS[39]).candles(inst)) == ALL_DAYS[39]
    assert [c for c in m.calls if c[0] == "candles"][-1][2] == ALL_DAYS[30]  # asked again from the first missing day


def test_funding_short_days_are_retried_in_the_run_and_never_final(tmp_path):
    m = Market()
    last = ALL_DAYS[10]
    m.funding_counts = {ALL_DAYS[k]: 24 for k in range(0, 10)} | {last: 20}
    now = [close_time(10).timestamp() + 5 * 60]  # the day ended five minutes ago
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            m.funding_counts[last] = 24  # the exchange publishes the missing settlements

    cache = backtest.PriceCache(tmp_path, m, last, sleep=sleep, clock=lambda: now[0])
    got = cache.funding("BTC", ALL_DAYS[0], last)
    assert len(slept) == 3 and got[last][1] == 24  # retried inside the run until complete
    # a run later that finds the day short: it is booked with its count, and a later run completes it
    other = tmp_path / "other"
    m.funding_counts[last] = 20
    short_cache = backtest.PriceCache(other, m, last, sleep=lambda s: slept.append(s), clock=lambda: now[0])
    n = len(slept)
    got = short_cache.funding("BTC", ALL_DAYS[0], last)
    assert got[last][1] == 20 and len(slept) - n == backtest.RETRY_ATTEMPTS  # about ten minutes, then it goes on
    m.funding_counts[last] = 24
    now[0] += 3600  # no longer fresh: no waiting, but still not final
    n = len(slept)
    again = backtest.PriceCache(other, m, last, sleep=lambda s: slept.append(s), clock=lambda: now[0])
    assert again.funding("BTC", ALL_DAYS[0], last)[last][1] == 24 and len(slept) == n


def test_old_days_are_not_asked_for_again(tmp_path):
    m = Market()
    m.funding_counts = {ALL_DAYS[k]: 24 for k in range(0, 5)} | {ALL_DAYS[5]: 20}
    cache = backtest.PriceCache(tmp_path, m, ALL_DAYS[5], clock=lambda: close_time(400).timestamp())
    cache.funding("BTC", ALL_DAYS[0], ALL_DAYS[5])
    before = len(m.calls)
    cache.funding("BTC", ALL_DAYS[0], ALL_DAYS[5])
    assert len(m.calls) == before  # a historical short day is what it is


# ---- the command

class Clock:
    def __init__(self, when):
        self.when = when

    def __call__(self):
        return self.when


def command(tmp_path, monkeypatch, market, when, expect=0):
    def factory(*a, **k):
        return market

    factory.RETRIES = []
    monkeypatch.setattr(cli, "HyperliquidMarketData", factory)
    monkeypatch.setattr(cli, "_utc_now", Clock(when))
    monkeypatch.setattr(cli, "_history_report", lambda cfg, market: "kept")  # the history test has its own tests
    return cli.main(["--state-dir", str(tmp_path), "trend-gate", "run"])


def test_run_starts_on_the_newest_closed_day_asks_for_the_right_funding_window_and_reads_the_perp_mid(
        tmp_path, monkeypatch, capsys):
    m = Market()
    m.candle_days = ALL_DAYS[:HIST]
    m.funding_counts = {d: 24 for d in ALL_DAYS}
    k = START
    m.mid_values = {"BTC": CLOSES["BTC"][k] * 1.002, "ETH": CLOSES["ETH"][k] * 0.998,
                    "@btc": 1.0, "@eth": 2.0}  # the spot names carry other prices: only the perp name counts
    assert command(tmp_path, monkeypatch, m, close_time(k) + timedelta(minutes=10)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["booked"] == [str(ALL_DAYS[k])] and out["start_day"] == str(ALL_DAYS[k])
    window = [c for c in m.calls if c[0] == "funding" and c[1] == "BTC"]
    day_start = int(datetime(ALL_DAYS[k].year, ALL_DAYS[k].month, ALL_DAYS[k].day, tzinfo=timezone.utc).timestamp() * 1000)
    assert [(w[2], w[3]) for w in window] == [(day_start - 86_400_000, day_start + 86_400_000 + 60_000)]
    assert out["book"]["last_fill"]["mids"] == pytest.approx({"BTC": m.mid_values["BTC"], "ETH": m.mid_values["ETH"]})
    assert out["book"]["last_fill"]["late"] is False and out["days_late"] == 0
    # nothing new: no price is asked for at all
    m.calls.clear()
    assert command(tmp_path, monkeypatch, m, close_time(k) + timedelta(minutes=20)) == 0
    assert json.loads(capsys.readouterr().out)["booked"] == [] and m.calls == []
    # the next day: only that day's funding is asked for, and the day is booked
    m.mid_values = {"BTC": CLOSES["BTC"][k + 1], "ETH": CLOSES["ETH"][k + 1]}
    assert command(tmp_path, monkeypatch, m, close_time(k + 1) + timedelta(minutes=10)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["booked"] == [str(ALL_DAYS[k + 1])] and out["days_run"] == 2
    window = [c for c in m.calls if c[0] == "funding" and c[1] == "BTC"]
    next_start = day_start + 86_400_000
    assert [(w[2], w[3]) for w in window] == [(next_start - 86_400_000, next_start + 86_400_000 + 60_000)]


def test_run_hours_after_the_close_is_booked_late_at_the_close(tmp_path, monkeypatch, capsys):
    m = Market()
    m.candle_days = ALL_DAYS[:HIST]
    m.funding_counts = {d: 24 for d in ALL_DAYS}
    k = START
    m.mid_values = {c: CLOSES[c][k] * 1.001 for c in COINS}
    assert command(tmp_path, monkeypatch, m, close_time(k) + timedelta(hours=6)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["days_late"] == 1 and out["book"]["last_fill"]["late"] is True


def test_run_failures_end_in_one_sentence_and_a_failing_exit_code(tmp_path, monkeypatch, capsys):
    k = START
    when = close_time(k) + timedelta(minutes=10)

    class Down(Market):
        def daily_candles(self, inst, start, end):
            raise ConnectionError("connection reset")

    assert command(tmp_path, monkeypatch, Down(), when) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err and len(err.strip().splitlines()) == 1 and "ConnectionError" in err

    empty = Market()  # the exchange has no prices: a BacktestError
    assert command(tmp_path, monkeypatch, empty, when) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err and len(err.strip().splitlines()) == 1

    m = Market()
    m.candle_days = ALL_DAYS[:HIST]
    m.funding_counts = {d: 24 for d in ALL_DAYS}
    m.mid_values = {c: CLOSES[c][k] for c in COINS}

    def refuse(*a, **kw):
        raise book.BookError("The daily prices have a gap.")

    monkeypatch.setattr(book, "run", refuse)
    assert command(tmp_path, monkeypatch, m, when) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err and "The daily prices have a gap." in err and len(err.strip().splitlines()) == 1
