import json
import subprocess
from pathlib import Path

import pytest

from godspeed_crypto_bot import news, news_score, records

VALID = {"asset": "BTC", "event_type": "regulation", "direction": "positive", "novelty": 0.8,
         "certainty": 0.9, "horizon": "next_day", "confidence": 0.7, "source_quality": 1.0}


def bed(tmp_path):
    store = records.Store(tmp_path / "bot.sqlite", "paper", "mainnet")
    event = news._event("sec", "one", "https://example.test/one", "Approved", "The filing was approved.",
                        1_700_000_000, 1_700_000_100)
    news.archive(store, [event])
    helper = tmp_path / "model.mjs"
    helper.write_text("// fixed fake helper", encoding="utf-8")
    row = store.db.execute("SELECT * FROM news_events").fetchone()
    return store, row, helper


def test_a_valid_score_is_stored_once_with_fingerprints(tmp_path):
    store, event, helper = bed(tmp_path)
    calls = []

    def runner(path, workspace, got):
        calls.append((path, workspace, got["id"]))
        return json.dumps(VALID), "custom/fixed-model"

    assert news_score.score_event(store, event, helper, tmp_path, runner=runner, now=200) == "valid"
    first = dict(store.db.execute("SELECT * FROM news_scores").fetchone())
    assert first["prompt_version"] == news_score.PROMPT_VERSION
    assert first["prompt_hash"] == news_score.PROMPT_HASH and len(first["helper_hash"]) == 64
    assert first["raw_hash"] and first["model_route"] == "custom/fixed-model"
    assert first["asset"] == "BTC" and first["confidence"] == 0.7

    assert news_score.score_event(store, event, helper, tmp_path, runner=runner, now=300) == "valid"
    assert dict(store.db.execute("SELECT * FROM news_scores").fetchone()) == first
    assert len(calls) == 1


@pytest.mark.parametrize("answer", [
    "not json",
    json.dumps({**VALID, "order": "buy"}),
    json.dumps({**VALID, "asset": "DOGE"}),
    json.dumps({**VALID, "confidence": 1.1}),
    "x" * (news_score.MAX_OUTPUT_CHARS + 1),
])
def test_invalid_answers_fail_closed_and_never_become_a_signal(tmp_path, answer):
    store, event, helper = bed(tmp_path)
    assert news_score.score_event(store, event, helper, tmp_path, runner=lambda *_args: (answer, "fake/model")) == "failed"
    row = store.db.execute("SELECT * FROM news_scores").fetchone()
    assert row["status"] == "failed" and row["asset"] is None


def test_missing_helper_and_helper_failure_are_permanent_failures(tmp_path):
    store, event, _helper = bed(tmp_path)
    missing = tmp_path / "missing.mjs"
    assert news_score.score_event(store, event, missing, tmp_path, runner=lambda *_args: pytest.fail("not called")) == "failed"
    before = dict(store.db.execute("SELECT * FROM news_scores").fetchone())
    assert news_score.score_event(store, event, missing, tmp_path, runner=lambda *_args: pytest.fail("not called")) == "failed"
    assert dict(store.db.execute("SELECT * FROM news_scores").fetchone()) == before


def test_run_helper_uses_exact_argv_stdin_and_timeout(tmp_path, monkeypatch):
    store, event, helper = bed(tmp_path)
    seen = {}

    def run(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        outer = {"text": json.dumps(VALID), "provider": "custom", "model": "fixed", "backup": True}
        return subprocess.CompletedProcess(argv, 0, json.dumps(outer), "")

    monkeypatch.setattr(subprocess, "run", run)
    raw, route = news_score.run_helper(helper, Path("/workspace"), event)
    payload = json.loads(seen["input"])
    assert seen["argv"] == ["node", str(helper), "--workspace", str(Path("/workspace"))]
    assert seen["shell"] is False and seen["timeout"] == news_score.MODEL_TIMEOUT_SECONDS
    assert payload["system"] == news_score.SYSTEM and "Approved" in payload["prompt"]
    assert json.loads(raw) == VALID and route == "custom/fixed/backup"


def test_timeout_and_nonzero_exit_fail_closed(tmp_path):
    for failure in (subprocess.TimeoutExpired("node", 1), RuntimeError("failed")):
        store, event, helper = bed(tmp_path / type(failure).__name__)

        def runner(*_args, failure=failure):
            raise failure

        assert news_score.score_event(store, event, helper, tmp_path, runner=runner) == "failed"
        assert store.db.execute("SELECT asset FROM news_scores").fetchone()[0] is None
