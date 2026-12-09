import ast
import json
import threading
from datetime import date

import pytest

from godspeed_crypto_bot import news, news_book, news_score, records

PRICES = {"BTC": {"perp": 100, "spot": 99}, "ETH": {"perp": 50, "spot": 49},
          "SOL": {"perp": 10, "spot": 9}}


def bed(tmp_path):
    return records.Store(tmp_path / "bot.sqlite", "paper", "mainnet")


def scored(store, source, source_id, asset, direction, fetched_at, scored_at=None, published_at=None, **overrides):
    published_at = fetched_at - 10 if published_at is None else published_at
    event = news._event(source, source_id, f"https://{source}.test/{source_id}", "Event", "Body",
                        published_at, fetched_at)
    news.archive(store, [event])
    row = store.db.execute("SELECT * FROM news_events WHERE source=? AND source_id=?", (source, source_id)).fetchone()
    score = {"asset": asset, "event_type": "regulation", "direction": direction, "novelty": 0.8,
             "certainty": 0.8, "horizon": "next_day", "confidence": 0.8, "source_quality": 0.8,
             **overrides}
    store.db.execute(
        "INSERT INTO news_scores(event_id, scored_at, prompt_version, prompt_hash, helper_path, helper_hash, raw_hash, "
        "model_route, status, detail, asset, event_type, direction, novelty, certainty, horizon, confidence, "
        "source_quality) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row["id"], fetched_at if scored_at is None else scored_at, news_score.PROMPT_VERSION,
         news_score.PROMPT_HASH, "/helper", "h", "r", "fake", "valid", None, score["asset"], score["event_type"],
         score["direction"], score["novelty"], score["certainty"], score["horizon"], score["confidence"],
         score["source_quality"]),
    )


def test_two_sources_thresholds_and_scoring_cutoff_are_required(tmp_path):
    store = bed(tmp_path)
    scored(store, "one", "1", "BTC", "positive", 150)
    scored(store, "two", "2", "BTC", "positive", 160, scored_at=201)
    assert news_book.qualifying_scores(store, 100, 200)[:2] == (set(), set())
    store.db.execute("UPDATE news_scores SET scored_at=199 WHERE id=2")
    scored(store, "three", "3", "ETH", "negative", 170, confidence=0.64)
    scored(store, "four", "4", "ETH", "negative", 180)
    positive, adverse, ids = news_book.qualifying_scores(store, 100, 200)
    assert positive == {"BTC"} and adverse == set() and len(ids) == 2
    assert news_book.qualifying_scores(store, 160, 200)[0] == set()


def test_historical_or_out_of_window_news_never_becomes_a_current_signal(tmp_path):
    store = bed(tmp_path)
    scored(store, "old-one", "1", "BTC", "positive", 150, published_at=50)
    scored(store, "old-two", "2", "BTC", "positive", 160, published_at=60)
    scored(store, "future-one", "3", "ETH", "positive", 170, published_at=201)
    scored(store, "future-two", "4", "ETH", "positive", 180, published_at=202)
    scored(store, "early-one", "5", "SOL", "positive", 170, scored_at=99, published_at=150)
    scored(store, "early-two", "6", "SOL", "positive", 180, scored_at=99, published_at=160)
    assert news_book.qualifying_scores(store, 100, 200)[:2] == (set(), set())


def test_first_run_historical_feed_backlog_never_places_a_current_day_paper_trade(tmp_path):
    store = bed(tmp_path)
    scored(store, "archive-one", "1", "BTC", "positive", 99_950, published_at=50)
    scored(store, "archive-two", "2", "BTC", "positive", 99_960, published_at=60)
    out = news_book.run_day(store, date(2026, 12, 9), 100_000, PRICES, {}, {})
    assert out["positive_assets"] == []
    decision = store.db.execute("SELECT trades FROM news_book_decisions WHERE book='news'").fetchone()
    assert json.loads(decision["trades"]) == []

    for source, source_id in (("missing-one", "7"), ("missing-two", "8")):
        event = news._event(source, source_id, f"https://{source}.test/{source_id}", "Event", "Body", None, 190)
        news.archive(store, [event])
        row = store.db.execute("SELECT id FROM news_events WHERE source=?", (source,)).fetchone()
        store.db.execute(
            "INSERT INTO news_scores(event_id,scored_at,prompt_version,prompt_hash,helper_path,status,asset,event_type,"
            "direction,novelty,certainty,horizon,confidence,source_quality) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["id"], 195, news_score.PROMPT_VERSION, "p", "/helper", "valid", "BTC", "regulation",
             "positive", 0.8, 0.8, "next_day", 0.8, 0.8),
        )
    assert news_book.qualifying_scores(store, 100, 200)[:2] == (set(), set())


def test_news_book_is_long_only_unlevered_and_reserves_costs(tmp_path):
    store = bed(tmp_path)
    for source, asset in (("one", "BTC"), ("two", "BTC"), ("three", "ETH"), ("four", "ETH")):
        scored(store, source, source, asset, "positive", 150)
    out = news_book.run_day(store, date(2026, 12, 9), 200, PRICES, {}, {})
    assert out["positive_assets"] == ["BTC", "ETH"] and out["adverse_assets"] == []
    row = store.db.execute("SELECT * FROM news_book_decisions WHERE book='news'").fetchone()
    targets = json.loads(row["targets"])
    assert targets["BTC:news_perp"] > 0 and targets["ETH:news_perp"] > 0
    assert row["fees"] > 0 and row["slippage"] > 0 and row["equity"] < 2_000
    state = store.db.execute("SELECT * FROM news_book_state WHERE book='news'").fetchone()
    assert state["cash"] >= 0
    assert all(value >= 0 for value in json.loads(row["after_positions"]).values())


def test_adverse_news_gates_new_risk_but_not_trend_reduction(tmp_path):
    store = bed(tmp_path)
    scored(store, "one", "1", "BTC", "negative", 150)
    scored(store, "two", "2", "BTC", "negative", 160)
    trend = {"BTC": 10, "ETH": -3, "SOL": -2}
    carry = {"SOL": {"perp": -2, "spot": 2}}
    news_book.run_day(store, date(2026, 12, 9), 200, PRICES, trend, carry)
    gate = store.db.execute("SELECT * FROM news_book_decisions WHERE book='risk_gate'").fetchone()
    reference = store.db.execute("SELECT * FROM news_book_decisions WHERE book='mix_reference'").fetchone()
    assert json.loads(gate["targets"])["BTC:trend_perp"] == 0
    assert json.loads(reference["targets"])["BTC:trend_perp"] == 10
    assert json.loads(gate["targets"])["ETH:trend_perp"] == -3
    assert json.loads(gate["targets"])["SOL:carry_spot"] == 2


def test_new_carry_pair_is_blocked_without_blocking_trend_reduction():
    current = {"SOL:trend_perp": 5}
    trend = {"SOL": 2}
    carry = {"SOL": {"perp": -5, "spot": 5}}
    gated_trend, gated_carry = news_book.risk_gated_targets(trend, carry, current, {"SOL"})
    assert gated_trend["SOL"] == 2
    assert gated_carry["SOL"] == {"perp": 0.0, "spot": 0.0}


def test_separate_marks_and_daily_funding_reproduce_reference(tmp_path):
    store = bed(tmp_path)
    carry = {"BTC": {"perp": -2, "spot": 2}}
    first = news_book.run_day(store, date(2026, 12, 8), 100, PRICES, {}, carry)
    changed = {**PRICES, "BTC": {"perp": 110, "spot": 101}}
    news_book.run_day(store, date(2026, 12, 9), 200, changed, {}, carry, {"BTC": 0.01})
    row = store.db.execute(
        "SELECT * FROM news_book_decisions WHERE day='2026-12-09' AND book='mix_reference'"
    ).fetchone()
    assert row["funding"] == pytest.approx(2.2)
    assert row["equity"] == pytest.approx(first["books"]["mix_reference"]["equity"] - 2 * (110 - 100)
                                           + 2 * (101 - 99) + 2.2)


def test_failed_day_rolls_back_and_can_resume(tmp_path, monkeypatch):
    store = bed(tmp_path)
    original = news_book._trade
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("crash")
        return original(*args, **kwargs)

    monkeypatch.setattr(news_book, "_trade", fail_second)
    with pytest.raises(RuntimeError, match="crash"):
        news_book.run_day(store, date(2026, 12, 9), 200, PRICES, {}, {})
    assert store.db.execute("SELECT COUNT(*) FROM news_book_runs").fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM news_book_decisions").fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM news_book_state").fetchone()[0] == 0
    monkeypatch.setattr(news_book, "_trade", original)
    assert news_book.run_day(store, date(2026, 12, 9), 200, PRICES, {}, {})["status"] == "complete"


def test_concurrent_claim_runs_day_once(tmp_path, monkeypatch):
    path = tmp_path / "bot.sqlite"
    bed(tmp_path).close()
    entered, release = threading.Event(), threading.Event()
    original = news_book._trade

    def pause_first(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(news_book, "_trade", pause_first)
    results, errors = [], []

    def worker():
        store = records.Store(path, "paper", "mainnet")
        try:
            results.append(news_book.run_day(store, date(2026, 12, 9), 200, PRICES, {}, {}))
        except BaseException as exc:
            errors.append(exc)
        finally:
            store.close()

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    assert entered.wait(5)
    t2.start()
    release.set()
    t1.join(5)
    t2.join(5)
    assert not errors
    assert sorted(result["status"] for result in results) == ["already complete", "complete"]
    store = bed(tmp_path)
    assert store.db.execute("SELECT COUNT(*) FROM news_book_runs WHERE status='complete'").fetchone()[0] == 1
    assert store.db.execute("SELECT COUNT(*) FROM news_book_decisions").fetchone()[0] == 3


def test_cutoff_and_rerun_are_immutable(tmp_path):
    store = bed(tmp_path)
    scored(store, "one", "1", "BTC", "positive", 201)
    scored(store, "two", "2", "BTC", "positive", 202)
    first = news_book.run_day(store, date(2026, 12, 9), 200, PRICES, {}, {})
    assert first["positive_assets"] == []
    again = news_book.run_day(store, date(2026, 12, 9), 300, PRICES, {}, {})
    assert again["status"] == "already complete"
    assert store.db.execute("SELECT COUNT(*) FROM news_book_decisions").fetchone()[0] == 3


def test_module_has_no_live_or_execution_path():
    tree = ast.parse(open(news_book.__file__, encoding="utf-8").read())
    imports = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    imports += [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    assert not any(name.endswith(("venue", "execution", "keys")) for name in imports)
