import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from godspeed_crypto_bot import (
    bot,
    cli,
    config,
    news,
    news_book,
    news_score,
    page,
    records,
    report,
    uninstall,
)

ROOT = Path(__file__).parents[1]


def store_at(tmp_path):
    return records.Store(tmp_path / "bot.sqlite", "paper", "mainnet")


def daily_decision(store, day):
    run, _fresh = store.start_run(day)
    decision = {
        "scale": 2.0,
        "books_after": {
            "strategy": "mix",
            "trend": {"q": {"BTC": 1.0, "ETH": -2.0}},
            "carry": {"perp_q": {"SOL": -3.0}, "spot_q": {"SOL": 3.0}},
        },
    }
    store.update_run(run["id"], status="complete", finished_at=1.0, decision=decision, summary={"status": "complete"})


class Market:
    def mids(self):
        return {"@btc": 99.0, "@eth": 49.0, "@sol": 9.0}

    def perp_marks(self):
        return {"BTC": 100.0, "ETH": 50.0, "SOL": 10.0}

    def instruments(self):
        return {(coin, "spot"): SimpleNamespace(name=f"@{coin.lower()}") for coin in news_book.ASSETS}

    def funding_history(self, coin, start_ms, end_ms):
        assert end_ms - start_ms == 86_400_000
        return [(start_ms + 1, {"BTC": 0.001, "ETH": -0.002, "SOL": 0.003}[coin])]


def test_paper_command_copies_separate_strategy_books_and_public_marks(tmp_path, monkeypatch, capsys):
    store = store_at(tmp_path)
    daily_decision(store, date.today())
    monkeypatch.setattr(cli, "HyperliquidMarketData", lambda _network: Market())
    cfg = config.Config(state_dir=str(tmp_path)).validate()
    rec = {}
    assert cli._dispatch(SimpleNamespace(command="ai-news", action="run"), cfg, store, None, rec) == 0
    run = store.db.execute("SELECT * FROM news_book_runs").fetchone()
    assert json.loads(run["trend_targets"]) == {"BTC": 2.0, "ETH": -4.0, "SOL": 0.0}
    assert json.loads(run["carry_targets"])["SOL"] == {"perp": -6.0, "spot": 6.0}
    assert json.loads(run["prices"])["BTC"] == {"perp": 100.0, "spot": 99.0}
    assert json.loads(run["funding_rates"]) == {"BTC": 0.001, "ETH": -0.002, "SOL": 0.003}
    assert run["reference_strategy"] == "mix" and run["reference_run_id"] is not None
    assert "complete" in capsys.readouterr().out


def test_paper_command_never_reuses_yesterday_or_labels_another_strategy_as_mix(tmp_path, monkeypatch):
    store = store_at(tmp_path)
    daily_decision(store, date.today() - timedelta(days=1))
    monkeypatch.setattr(cli, "HyperliquidMarketData", lambda _network: Market())
    cfg = config.Config(state_dir=str(tmp_path)).validate()
    args = SimpleNamespace(command="ai-news", action="run")
    with pytest.raises(cli.DataNotReady, match="today's unchanged daily mix"):
        cli._dispatch(args, cfg, store, None, {})
    today, _fresh = store.start_run(date.today())
    bad = {"scale": 1.0, "books_after": {"strategy": "trend", "trend": {"q": {}},
                                          "carry": {"perp_q": {}, "spot_q": {}}}}
    store.update_run(today["id"], status="complete", finished_at=1.0, decision=bad, summary={})
    with pytest.raises(cli.DataNotReady, match="not the fixed unchanged mix"):
        cli._dispatch(args, cfg, store, None, {})


def test_collect_score_is_root_only_and_uses_installed_helper(tmp_path, monkeypatch):
    store = store_at(tmp_path)
    cfg = config.Config(state_dir=str(tmp_path), godspeed_dir=str(tmp_path / "godspeed")).validate()
    args = SimpleNamespace(command="ai-news", action="collect-score")
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)
    with pytest.raises(PermissionError, match="root service"):
        cli._dispatch(args, cfg, store, None, {})
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cli.news, "collect", lambda _store: {"sources": 9})
    seen = {}

    def score(_store, helper, workspace):
        seen.update(helper=helper, workspace=workspace)
        return {"events": 1, "valid": 1, "failed": 0}

    monkeypatch.setattr(cli.news_score, "score_unscored", score)
    rec = {}
    assert cli._dispatch(args, cfg, store, None, rec) == 0
    assert seen["helper"] == Path(cfg.godspeed_dir) / ".godspeed" / "model.mjs"
    assert seen["workspace"] == Path(cfg.godspeed_dir)


def audit_fixture(store):
    start = date(2026, 1, 1)
    for book in news_book.BOOKS:
        store.db.execute(
            "INSERT INTO news_book_state(book,start_day,starting_capital,cash,positions,peak_equity,updated_at) "
            "VALUES (?,?,?,?,?,?,?)", (book, str(start), 100.0, 100.0, "{}", 120.0, 1.0),
        )
    for offset in range(90):
        day = start + timedelta(days=offset)
        run = store.db.execute(
            "INSERT INTO news_book_runs(day,decision_ts,previous_cutoff,reference_strategy,prices,trend_targets,carry_targets,"
            "funding_rates,positive_assets,adverse_assets,score_ids,status,created_at,finished_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(day), float(offset + 1), float(offset), "mix", "{}", "{}", "{}", "{}", "[]", "[]", "[]",
             "complete", 1.0, 2.0),
        ).lastrowid
        reference = 100.0
        selected = 100.0 + (10.0 * (offset + 1) / 45 if offset < 45 else 10.0 + 10.0 * (offset - 44) / 45)
        gated = 100.0 + (10.0 * (offset + 1) / 45 if offset < 45 else 10.0 - 5.0 * (offset - 44) / 45)
        for book, equity, drawdown in (("news", selected, 0.0), ("risk_gate", gated, max(0.0, 1 - gated / 110)),
                                       ("mix_reference", reference, 0.0)):
            store.db.execute(
                "INSERT INTO news_book_equity(day,book,equity,drawdown,funding,fees,slippage) VALUES (?,?,?,?,?,?,?)",
                (str(day), book, equity, drawdown, 0.1, 0.2, 0.3),
            )
            if book != "mix_reference":
                store.db.execute(
                    "INSERT INTO news_book_decisions(run_id,day,book,targets,before_positions,after_positions,trades,"
                    "funding,fees,slippage,equity,reasons) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run, str(day), book, "{}", "{}", "{}",
                     '[{"asset":"BTC","market":"perp","from":0,"to":1,"price":100}]', 0.1, 0.2, 0.3,
                     equity, '{"score_ids":[1]}'),
                )
    event = news._event("coindesk", "one", "https://example.test/one", "Frozen event", "Body", 1.0, 2.0)
    news.archive(store, [event])
    event_id = store.db.execute("SELECT id FROM news_events").fetchone()[0]
    store.db.execute(
        "INSERT INTO news_scores(event_id,scored_at,prompt_version,prompt_hash,helper_path,helper_hash,raw_hash,"
        "model_route,status,asset,event_type,direction,novelty,certainty,horizon,confidence,source_quality) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (event_id, 3.0, news_score.PROMPT_VERSION, "prompt-fingerprint", "/helper", "helper-fingerprint",
         "answer-fingerprint", "provider/model", "valid", "BTC", "regulation", "positive", 0.8, 0.8,
         "next_day", 0.8, 0.8),
    )
    store.db.execute(
        "INSERT INTO news_fetches(source,fetched_at,ok,status,detail) VALUES (?,?,?,?,?)",
        ("coindesk", 2.0, 1, "ok", '{"events":1}'),
    )


def test_status_page_and_report_show_gates_kill_rule_and_audit(tmp_path):
    store = store_at(tmp_path)
    audit_fixture(store)
    doc = news_book.snapshot(store)
    assert doc["ready"] is True and doc["decisions"] == 180 and doc["calendar_days"] == 90
    assert doc["verdicts"] == {"news": "pass", "risk_gate": "stop"}
    assert doc["books"]["risk_gate"]["excess_second_half_return"] < 0
    assert doc["events"][0]["prompt_hash"] == "prompt-fingerprint"
    html = page.ai_news_section(doc)
    assert "AI news test" in html and "Stop the test" in html and "prompt-fingerprint" in html
    markdown = "\n".join(report._ai_news_lines(doc))
    assert "180 of 100" in markdown and "verdict stop" in markdown and "answer-fingerprint" in markdown
    cfg = config.Config(state_dir=str(tmp_path), relay_dir=str(tmp_path / "relay")).validate()
    assert bot.status(cfg, store)["ai_news"]["verdicts"] == {"news": "pass", "risk_gate": "stop"}
    path, _text = report.weekly(cfg, store, today=date(2026, 4, 1), out_dir=tmp_path / "reports")
    saved = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert saved["ai_news"]["events"][0]["helper_hash"] == "helper-fingerprint"


def test_installer_units_keep_the_privilege_boundary_and_uninstall_them():
    score = (ROOT / "deploy/templates/ai-news-score.service").read_text(encoding="utf-8")
    paper = (ROOT / "deploy/templates/ai-news-paper.service").read_text(encoding="utf-8")
    wrapper = (ROOT / "deploy/templates/wrapper").read_text(encoding="utf-8")
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "ImportCredential" not in score and "User=@NAME@" not in score and "ProtectHome=read-only" in score
    assert "InaccessiblePaths=/etc/credstore.encrypted" in score
    assert 'ReadWritePaths="@GODSPEED@/.godspeed"' in score
    assert "@ASSISTANT_HOME_READ_WRITE@" in score
    assert "User=@NAME@" in paper and "ImportCredential" not in paper and "ProtectHome=true" in paper
    assert 'ai_news="collect-score"' in wrapper and 'ai_news="run"' in wrapper
    assert "InaccessiblePaths=/etc/credstore.encrypted" in wrapper
    assert 'ReadWritePaths="@GODSPEED@/.godspeed"' in wrapper
    assert "@ASSISTANT_HOME_TRANSIENT@" in wrapper
    assert 's|@GODSPEED@|$godspeed|g' in installer
    assert "assistant_service_write" in installer and "assistant_transient_write" in installer
    assert ".godspeed/assistant.json" in installer and '"verified"[[:space:]]*:[[:space:]]*true' in installer and "command -v node" not in installer
    assert "ai-news-score ai-news-paper" in installer
    assert {"ai-news-score", "ai-news-paper"}.issubset(uninstall.UNIT_KINDS)


def test_opening_pre_release_database_adds_reference_audit_columns(tmp_path):
    path = tmp_path / "bot.sqlite"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE news_book_runs (id INTEGER PRIMARY KEY, day TEXT NOT NULL UNIQUE, decision_ts REAL NOT NULL, "
        "previous_cutoff REAL NOT NULL, prices TEXT NOT NULL, trend_targets TEXT NOT NULL, carry_targets TEXT NOT NULL, "
        "funding_rates TEXT NOT NULL, positive_assets TEXT NOT NULL, adverse_assets TEXT NOT NULL, score_ids TEXT NOT "
        "NULL, status TEXT NOT NULL, created_at REAL NOT NULL, finished_at REAL, error TEXT)"
    )
    db.execute(
        "INSERT INTO news_book_runs(day,decision_ts,previous_cutoff,prices,trend_targets,carry_targets,funding_rates,"
        "positive_assets,adverse_assets,score_ids,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("2026-12-08", 2.0, 1.0, "{}", "{}", "{}", "{}", "[]", "[]", "[]", "complete", 1.0),
    )
    db.commit()
    db.close()
    store = records.Store(path, "paper", "mainnet")
    columns = {row[1] for row in store.db.execute("PRAGMA table_info(news_book_runs)")}
    assert {"reference_strategy", "reference_run_id"}.issubset(columns)
    row = store.db.execute("SELECT reference_strategy, reference_run_id FROM news_book_runs").fetchone()
    assert row["reference_strategy"] == "mix" and row["reference_run_id"] is None
