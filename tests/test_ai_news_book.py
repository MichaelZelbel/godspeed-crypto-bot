import ast
import json
from datetime import date

from godspeed_crypto_bot import news, news_book, news_score, records


def bed(tmp_path):
    return records.Store(tmp_path / "bot.sqlite", "paper", "mainnet")


def scored(store, source, source_id, asset, direction, fetched_at, **overrides):
    event = news._event(source, source_id, f"https://{source}.test/{source_id}", "Event", "Body",
                        fetched_at - 10, fetched_at)
    news.archive(store, [event])
    row = store.db.execute("SELECT * FROM news_events WHERE source=? AND source_id=?", (source, source_id)).fetchone()
    score = {"asset": asset, "event_type": "regulation", "direction": direction, "novelty": 0.8,
             "certainty": 0.8, "horizon": "next_day", "confidence": 0.8, "source_quality": 0.8,
             **overrides}
    store.db.execute(
        "INSERT INTO news_scores(event_id, scored_at, prompt_version, prompt_hash, helper_path, helper_hash, raw_hash, "
        "model_route, status, detail, asset, event_type, direction, novelty, certainty, horizon, confidence, "
        "source_quality) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row["id"], fetched_at, news_score.PROMPT_VERSION, news_score.PROMPT_HASH, "/helper", "h", "r", "fake",
         "valid", None, score["asset"], score["event_type"], score["direction"], score["novelty"],
         score["certainty"], score["horizon"], score["confidence"], score["source_quality"]),
    )


def test_two_independent_sources_and_every_threshold_are_required(tmp_path):
    store = bed(tmp_path)
    scored(store, "one", "1", "BTC", "positive", 150)
    positive, adverse, _ids = news_book.qualifying_scores(store, 100, 200)
    assert positive == adverse == set()
    scored(store, "two", "2", "BTC", "positive", 160)
    scored(store, "three", "3", "ETH", "negative", 170, confidence=0.64)
    scored(store, "four", "4", "ETH", "negative", 180)
    positive, adverse, ids = news_book.qualifying_scores(store, 100, 200)
    assert positive == {"BTC"} and adverse == set() and len(ids) == 2
    assert news_book.qualifying_scores(store, 160, 200)[0] == set()  # the first confirmation is before the cutoff


def test_news_book_is_long_only_equal_weight_and_charges_costs(tmp_path):
    store = bed(tmp_path)
    for source, asset in (("one", "BTC"), ("two", "BTC"), ("three", "ETH"), ("four", "ETH")):
        scored(store, source, source, asset, "positive", 150)
    out = news_book.run_day(store, date(2026, 12, 9), 200, {"BTC": 100, "ETH": 50, "SOL": 10}, {})
    assert out["positive_assets"] == ["BTC", "ETH"] and out["adverse_assets"] == []
    row = store.db.execute("SELECT * FROM news_book_decisions WHERE book='news'").fetchone()
    targets = json.loads(row["targets"])
    assert targets == {"BTC:perp": 10.0, "ETH:perp": 20.0, "SOL:perp": 0.0}
    assert row["fees"] > 0 and row["slippage"] > 0 and row["equity"] < 2_000
    assert all(value >= 0 for value in json.loads(row["after_positions"]).values())


def test_adverse_news_suppresses_only_new_positive_mix_exposure(tmp_path):
    store = bed(tmp_path)
    scored(store, "one", "1", "BTC", "negative", 150)
    scored(store, "two", "2", "BTC", "negative", 160)
    mix = {"BTC": {"perp": 10, "spot": 0}, "ETH": {"perp": -3, "spot": 0},
           "SOL": {"perp": -2, "spot": 2}}
    news_book.run_day(store, date(2026, 12, 9), 200, {"BTC": 100, "ETH": 50, "SOL": 10}, mix)
    gate = store.db.execute("SELECT * FROM news_book_decisions WHERE book='risk_gate'").fetchone()
    reference = store.db.execute("SELECT * FROM news_book_decisions WHERE book='mix_reference'").fetchone()
    assert json.loads(gate["targets"])["BTC:perp"] == 0
    assert json.loads(reference["targets"])["BTC:perp"] == 10
    assert json.loads(gate["targets"])["ETH:perp"] == -3  # a short is not suppressed
    assert json.loads(gate["targets"])["SOL:spot"] == 2  # an unaffected carry pair stays together


def test_adverse_news_keeps_a_new_carry_pair_together(tmp_path):
    current = {}
    mix = {"SOL": {"perp": -5, "spot": 5}}
    gated = news_book.risk_gated_targets(mix, current, {"SOL"})
    assert gated["SOL"] == {"perp": 0.0, "spot": 0.0}


def test_cutoff_and_rerun_are_immutable(tmp_path):
    store = bed(tmp_path)
    scored(store, "one", "1", "BTC", "positive", 201)
    scored(store, "two", "2", "BTC", "positive", 202)
    prices = {"BTC": 100, "ETH": 50, "SOL": 10}
    first = news_book.run_day(store, date(2026, 12, 9), 200, prices, {})
    assert first["positive_assets"] == []
    again = news_book.run_day(store, date(2026, 12, 9), 300, prices, {})
    assert again["status"] == "already complete"
    assert store.db.execute("SELECT COUNT(*) FROM news_book_decisions").fetchone()[0] == 3


def test_module_has_no_live_or_execution_path():
    tree = ast.parse(open(news_book.__file__, encoding="utf-8").read())
    imports = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    imports += [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    assert not any(name.endswith(("venue", "execution", "keys")) for name in imports)
