"""The trend gate test as the owner meets it: the status, the page, the weekly report, the two units, the installer
and the uninstaller. A fixture book (the twelve-day sequence of test_trend_gate_book) and a fixture report of the test
against the past stand in for the real ones; nothing here reaches a network."""

import json
import re
from datetime import date
from pathlib import Path

import pytest

from godspeed_crypto_bot import bot, config, page, records, report, uninstall
from godspeed_crypto_bot import trend_gate_book as book

from .test_trend_gate_book import ALL_DAYS, START, run_daily

ROOT = Path(__file__).parents[1]
LINES = ["The study's own years, 2021-03-01 to 2023-08-28: the rule +20.0% a year, return for the risk taken 1.10, worst fall -30.0%, "
         "invested 40% of the time; holding +15.0% a year, return for the risk taken 0.80, worst fall -70.0%.",
         "Years the study never saw, 2023-09-01 to 2026-12-21: the rule +25.0% a year, return for the risk taken 1.20, worst fall "
         "-25.0%, invested 45% of the time; holding +30.0% a year, return for the risk taken 0.90, worst fall -60.0%."]


def make(tmp_path, report_file=True):
    cfg = config.Config(state_dir=str(tmp_path), relay_dir=str(tmp_path / "relay"), mode="paper").validate()
    st = records.Store(cfg.db_path, "paper", "mainnet")
    run_daily(st)
    if report_file:
        folder = tmp_path / "backtests"
        folder.mkdir()
        (folder / f"{book.HISTORY_REPORT}.json").write_text(
            json.dumps({"summary_lines": LINES, "history_gate": {"line": "The history gate passed."}}), encoding="utf-8")
    return cfg, st


def test_status_gains_the_trend_gate_section_with_every_number_and_a_collecting_verdict(tmp_path):
    cfg, st = make(tmp_path)
    doc = bot.status(cfg, st)["trend_gate"]
    assert doc["started"] and doc["days_run"] == 12 and doc["days_toward_verdict"] == 12
    assert doc["verdict"] == "collecting" and "12 of 90" in doc["verdict_reason"]
    assert {"result", "worst_fall", "invested"} <= set(doc["book"]) and {"result", "worst_fall"} <= set(doc["hold"])
    assert 0.0 <= doc["book"]["invested"] <= 1.0
    assert doc["days_late"] == 0 and doc["days_catch_up"] == 0 and doc["verdict_gap_limit_pp"] == 0.25
    assert doc["history"]["available"] and doc["history"]["lines"] == LINES
    json.dumps(doc)


def test_the_verdict_follows_the_plan_after_ninety_days_and_never_before():
    assert book._verdict(89, -0.1, -0.5, 0.0)[0] == "collecting"
    assert book._verdict(90, -0.3, -0.3, 0.25)[0] == "stay"  # no deeper, and exactly at the limit
    assert book._verdict(90, -0.1, -0.5, 0.0)[0] == "stay"
    state, why = book._verdict(90, -0.31, -0.3, 0.0)
    assert state == "stop" and "deeper than holding's" in why
    state, why = book._verdict(90, -0.1, -0.5, 0.26)
    assert state == "stop" and "0.26 percentage points" in why
    state, why = book._verdict(120, -0.5, -0.1, 3.0)
    assert state == "stop" and "deeper" in why and "3.00 percentage points" in why


def test_the_verdict_state_in_status_reads_the_books_own_numbers(tmp_path, monkeypatch):
    cfg, st = make(tmp_path)
    monkeypatch.setattr(book, "VERDICT_DAYS", 12)
    doc = book.status(st)
    expected = "stay" if doc["book"]["worst_fall"] >= doc["hold"]["worst_fall"] and doc["verdict_gap_pp"] <= 0.25 else "stop"
    assert doc["verdict"] == expected


def test_the_verdict_is_frozen_on_the_first_ninety_days_and_a_later_day_cannot_flip_it(tmp_path, monkeypatch):
    cfg, st = make(tmp_path)
    monkeypatch.setattr(book, "VERDICT_DAYS", 8)  # the twelve-day fixture: days 1 to 8 are judged, 9 to 12 come after
    before = book.status(st)
    assert before["verdict_days"] == 8 and before["verdict_inputs"]["days"] == 8 and before["verdict"] in ("stay", "stop")
    cutoff = ALL_DAYS[START + 7]
    # a later day with a crash and a wild gap, which would flip any verdict if it counted
    st.db.execute("UPDATE trend_gate_days SET equity = equity * 0.3, replay_equity = replay_equity * 1.5 WHERE day > ?",
                  (str(cutoff),))
    after = book.status(st)
    assert after["book"]["worst_fall"] < before["book"]["worst_fall"] - 0.3  # the numbers shown do move
    for key in ("verdict", "verdict_reason", "verdict_inputs", "verdict_gap_pp"):
        assert after[key] == before[key], key
    html = page.trend_gate_section(book.snapshot(st, tmp_path))
    assert f"Verdict after 8 days: {before['verdict']}" in html and "Days toward the" not in html
    assert f"Verdict after 8 days: {before['verdict']}" in "\n".join(report._trend_gate_lines(book.snapshot(st, tmp_path)))


def test_the_page_names_the_mixs_own_span_when_it_is_shorter_than_the_books(tmp_path):
    cfg, st = make(tmp_path)
    for k in range(START + 4, START + 12):
        st.put_equity(ALL_DAYS[k], "account", 1000.0 + 10 * (k - START))
    doc = book.snapshot(st, tmp_path)
    label = f"{ALL_DAYS[START + 4]} to {ALL_DAYS[START + 11]}"
    assert book.mix_span(doc) == (label, False)
    assert f"The unchanged daily mix, {label}" in page.trend_gate_section(doc)
    assert label in "\n".join(report._trend_gate_lines(doc))
    for k in range(START, START + 4):
        st.put_equity(ALL_DAYS[k], "account", 1000.0)
    assert book.mix_span(book.snapshot(st, tmp_path))[1] is True
    assert "The unchanged daily mix, same days" in page.trend_gate_section(book.snapshot(st, tmp_path))


def test_the_page_never_calls_the_study_a_paper_and_says_where_the_rule_comes_from(tmp_path):
    cfg, st = make(tmp_path)
    doc = book.snapshot(st, tmp_path)
    for text in (page.trend_gate_section(doc), "\n".join(report._trend_gate_lines(doc))):
        assert "published study of crypto" in text and "Sharpe" not in text
        assert "return for the risk taken" in text.lower()
        assert not re.search(r"\bpaper\b", text, re.I), text


def test_the_mix_is_read_from_its_own_records_over_the_same_days(tmp_path):
    cfg, st = make(tmp_path)
    assert book.status(st)["mix"] is None  # the mix has no recorded days
    first, last = ALL_DAYS[START], ALL_DAYS[START + 11]
    st.put_equity(ALL_DAYS[START - 3], "account", 500.0)  # before the book started: not counted
    for k in range(START, START + 12):
        st.put_equity(ALL_DAYS[k], "account", 1000.0 + 10 * (k - START))
    mix = book.status(st)["mix"]
    assert mix["first_day"] == str(first) and mix["last_day"] == str(last) and mix["days"] == 12
    assert mix["result"] == pytest.approx(110.0 / 1000.0)


def test_a_book_that_has_not_started_says_so_and_still_states_the_rule(tmp_path):
    cfg = config.Config(state_dir=str(tmp_path), relay_dir=str(tmp_path / "relay")).validate()
    st = records.Store(cfg.db_path, "paper", "mainnet")
    doc = book.snapshot(st, cfg.state_path)
    assert doc["started"] is False and doc["verdict"] == "collecting" and doc["verdict_rule"]
    html = page.trend_gate_section(doc)
    assert "Practice with pretend money" in html and "has not run yet" in html
    assert "has not run yet" in "\n".join(report._trend_gate_lines(doc))


def test_the_page_shows_the_section_in_plain_words(tmp_path):
    cfg, st = make(tmp_path)
    st.put_equity(ALL_DAYS[START], "account", 1000.0)
    st.put_equity(ALL_DAYS[START + 11], "account", 1100.0)
    html = page.trend_gate_section(page.trend_gate_load(cfg))
    assert "Trend gate test" in html
    assert html.index("Practice with pretend money") < html.index("Days run")
    for words in ("Return since", "Worst fall from a high point", "Share of days invested",
                  "Holding Bitcoin and Ether, same days", "The unchanged daily mix, same days", "+10.00%",
                  "Days toward the 90-day verdict", "late", "caught up", "Still collecting days", "The test against the past",
                  "Years the study never saw", "within 0.25 percentage points"):
        assert words in html, words
    full = page.render(None, trend_gate=page.trend_gate_load(cfg))
    assert "Trend gate test" in full and "Practice with pretend money" in full


def test_the_page_says_plainly_when_the_test_against_the_past_is_missing_and_never_fakes_numbers(tmp_path):
    cfg, st = make(tmp_path, report_file=False)
    html = page.trend_gate_section(page.trend_gate_load(cfg))
    assert "has not been run on this server yet" in html and "Sharpe" not in html
    (tmp_path / "backtests").mkdir()
    (tmp_path / "backtests" / f"{book.HISTORY_REPORT}.json").write_text("not json", encoding="utf-8")
    assert "has not been run on this server yet" in page.trend_gate_section(page.trend_gate_load(cfg))


def test_a_database_without_the_books_tables_shows_no_section(tmp_path):
    import sqlite3

    cfg = config.Config(state_dir=str(tmp_path), relay_dir=str(tmp_path / "relay")).validate()
    sqlite3.connect(cfg.db_path).close()  # an empty database, as an older candidate's would lack the tables
    assert page.trend_gate_load(cfg) is None and page.trend_gate_section(None) == ""


def test_the_weekly_report_carries_the_section_and_its_json(tmp_path):
    cfg, st = make(tmp_path)
    text = "\n".join(report._trend_gate_lines(bot.status(cfg, st)["trend_gate"]))
    assert text.splitlines()[:3] == ["## Trend gate test", "", "Practice with pretend money. The rule comes from a published study of crypto prices."]
    for words in ("Days run: 12", "Return:", "worst fall", "Over the same days: holding", "Days toward the 90-day verdict: 12",
                  "Days that ran late: 0", "12 of 90 days: no verdict", LINES[0], LINES[1], "The rule: After 90 days"):
        assert words in text, words
    path, md = report.weekly(cfg, st, today=date(2026, 4, 1), out_dir=tmp_path / "reports")
    assert "## Trend gate test" in md
    saved = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert saved["trend_gate"]["days_run"] == 12 and saved["trend_gate"]["history"]["lines"] == LINES


def test_the_units_run_as_the_bots_user_with_the_news_papers_hardening_and_no_credential():
    svc = (ROOT / "deploy/templates/trend-gate.service").read_text(encoding="utf-8")
    news = (ROOT / "deploy/templates/ai-news-paper.service").read_text(encoding="utf-8")
    timer = (ROOT / "deploy/templates/trend-gate.timer").read_text(encoding="utf-8")
    for line in ("User=@NAME@", "Group=@NAME@", "NoNewPrivileges=true", "PrivateTmp=true", "ProtectHome=true",
                 "ProtectSystem=strict", "ProtectKernelTunables=true", "ProtectControlGroups=true",
                 "ReadWritePaths=@STATE@", "ReadWritePaths=-@PAGE@", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
                 "MemoryMax=768M", "CPUQuota=50%", "UMask=0077"):
        assert line in svc.splitlines() and line in news.splitlines(), line
    assert "After=network-online.target @NAME@-daily.service" in svc
    assert "ExecStart=@CODE@/.venv/bin/python -m godspeed_crypto_bot.cli trend-gate run" in svc
    assert int(re.search(r"^TimeoutStartSec=(\d+)", svc, re.M).group(1)) >= 900
    assert not re.search(r"ImportCredential|LoadCredential|SetCredential|^Environment=.*(KEY|SECRET|TOKEN)", svc, re.M)
    assert "OnCalendar=*-*-* 00:05:00 UTC" in timer and "AccuracySec=1s" in timer and "Persistent=true" in timer
    assert "Unit=@NAME@-trend-gate.service" in timer and "WantedBy=timers.target" in timer


def test_by_hand_runs_of_the_book_get_no_credential_either():
    wrapper = (ROOT / "deploy/templates/wrapper").read_text(encoding="utf-8")
    block = wrapper.split('if [ -n "$trend_gate" ]; then', 1)[1].split("fi", 1)[0]
    assert "-p User=@NAME@" in block and "ImportCredential" not in block and "ProtectHome=true" in block


def test_the_installer_installs_starts_and_stops_the_units_and_the_uninstaller_removes_them():
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert installer.count("ai-news-score ai-news-paper trend-gate") == 4  # stop timers, wait, stop services, enable
    assert 'for k in daily guard deadline report terms relay ai-news-score ai-news-paper trend-gate; do systemctl enable --now' in installer
    assert '"$CODE"/deploy/templates/*.service' in installer  # every template is rendered, so both new units are
    assert "backtest" not in installer  # the history test asks Hyperliquid for years of data: the book's first run makes it
    assert "trend-gate" in uninstall.UNIT_KINDS
    # nothing else of the other tests' units or settings moved
    assert {"daily", "guard", "deadline", "report", "terms", "relay", "ict", "ai-news-score", "ai-news-paper"} <= set(
        uninstall.UNIT_KINDS)
    assert "trend-gate" in (ROOT / "tests/test_install.sh").read_text(encoding="utf-8")


def test_the_first_run_makes_the_history_report_once_and_a_failure_never_fails_the_day(tmp_path, monkeypatch):
    from godspeed_crypto_bot import backtest_trend_gate, cli

    cfg = config.Config(state_dir=str(tmp_path)).validate()
    calls = []

    def fake(cfg_, market=None, name=None, **kw):
        calls.append((market, name))
        folder = cfg_.state_path / "backtests"
        folder.mkdir(exist_ok=True)
        (folder / f"{name}.json").write_text(json.dumps({"summary_lines": LINES}), encoding="utf-8")

    monkeypatch.setattr(backtest_trend_gate, "run", fake)
    assert cli._history_report(cfg, "market") == "made" and [c[1] for c in calls] == ["trend-gate-default"]
    assert isinstance(calls[0][0], backtest_trend_gate.GentleMarket)  # the build reads through the gentle market
    assert cli._history_report(cfg, "market") == "kept" and len(calls) == 1  # made once, then kept
    assert book.history(cfg.state_path)["lines"] == LINES
    # an unreadable report, or one without its lines, is made again
    path = cfg.state_path / "backtests" / "trend-gate-default.json"
    path.write_text("not json", encoding="utf-8")
    assert cli._history_report(cfg, "market") == "made" and len(calls) == 2
    path.write_text(json.dumps({"periods": {}}), encoding="utf-8")
    assert cli._history_report(cfg, "market") == "made" and len(calls) == 3

    path.unlink()

    def boom(*a, **k):
        raise RuntimeError("Hyperliquid said no")

    monkeypatch.setattr(backtest_trend_gate, "run", boom)
    assert cli._history_report(cfg, "market") == "not made: RuntimeError"
    assert not book.history(cfg.state_path)["available"]


# ---- the history build reads Hyperliquid gently

class Rows:
    """A stand-in for Hyperliquid's info endpoint: 1,300 hourly funding rows, 500 to a page, with scripted 429s."""

    def __init__(self, fail_calls=(), total=1300):
        self.calls, self.fail_calls, self.total = [], set(fail_calls), total

    def funding_history(self, coin, start, end):
        self.calls.append(start)
        if len(self.calls) in self.fail_calls:
            raise TooMany()
        rows = [{"time": t, "fundingRate": "0.0001"} for t in range(1, self.total + 1) if t >= start]
        return rows[:500]


class TooMany(Exception):
    status_code = 429


class FakeMarket:
    def __init__(self, info):
        self.info = info

    def _retry(self, fn, *args):
        return fn(*args)

    def daily_candles(self, inst, start, end):
        return ["candles"]


def test_the_history_build_pauses_between_pages_waits_out_a_429_and_goes_on_where_it_stopped(tmp_path):
    from godspeed_crypto_bot.backtest_trend_gate import GentleMarket

    sleeps = []
    info = Rows(fail_calls={2})
    gentle = GentleMarket(FakeMarket(info), tmp_path, sleep=sleeps.append)
    got = gentle.funding_history("BTC", 0, 10_000)
    assert [t for t, _r in got] == list(range(1, 1301))  # the same rows, once each, in order
    assert info.calls == [0, 501, 501, 1001]  # the 429 asked the same page again
    assert sleeps.count(GentleMarket.PAUSE) == 3 and 5.0 in sleeps  # a pause before every page, a wait after the 429
    assert not (tmp_path / "funding-pages-BTC.json").exists()  # finished: the price cache keeps it from here

    # a build that stays throttled stops, and the next one goes on from the last full page instead of starting again
    sleeps.clear()
    info = Rows(fail_calls=set(range(3, 20)))
    gentle = GentleMarket(FakeMarket(info), tmp_path, sleep=sleeps.append)
    with pytest.raises(TooMany):
        gentle.funding_history("BTC", 0, 10_000)
    assert sleeps.count(5.0) == 1 and max(sleeps) <= 120.0
    assert json.loads((tmp_path / "funding-pages-BTC.json").read_text())["cursor"] == 1001
    info2 = Rows()
    again = GentleMarket(FakeMarket(info2), tmp_path, sleep=lambda s: None).funding_history("BTC", 0, 10_000)
    assert info2.calls == [1001] and [t for t, _r in again] == list(range(1, 1301))
    assert not (tmp_path / "funding-pages-BTC.json").exists()


def test_the_gentle_market_changes_no_number_and_leaves_the_other_paths_alone(tmp_path):
    from godspeed_crypto_bot.backtest_trend_gate import GentleMarket

    market = FakeMarket(Rows())
    gentle = GentleMarket(market, tmp_path, sleep=lambda s: None)
    assert gentle.daily_candles("inst", 1, 2) == ["candles"] and gentle.info is market.info
    src = (ROOT / "godspeed_crypto_bot/venue/hyperliquid.py").read_text(encoding="utf-8")
    assert "GentleMarket" not in src  # the shared market, which the ICT test and the guard use, is untouched
