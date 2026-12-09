import json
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
    assert first["prompt_hash"] == news_score.prompt_hash(event) and len(first["helper_hash"]) == 64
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


def test_run_helper_uses_exact_argv_stdin_and_timeout(tmp_path):
    _store, event, helper = bed(tmp_path)
    helper.write_text(
        "let s='';for await(const c of process.stdin)s+=c;const p=JSON.parse(s);"
        f"console.log(JSON.stringify({{text:JSON.stringify({json.dumps(VALID)}),provider:'custom',"
        "model:process.argv.slice(2).join('|'),backup:true,prompt:p.prompt}));", encoding="utf-8")
    raw, route = news_score.run_helper(helper, Path("/workspace"), event)
    assert json.loads(raw) == VALID and route == f"custom/--workspace|{Path('/workspace')}/backup"


def test_timeout_and_nonzero_exit_fail_closed(tmp_path):
    for failure in (TimeoutError("slow"), RuntimeError("failed")):
        store, event, helper = bed(tmp_path / type(failure).__name__)

        def runner(*_args, failure=failure):
            raise failure

        assert news_score.score_event(store, event, helper, tmp_path, runner=runner) == "failed"
        assert store.db.execute("SELECT asset FROM news_scores").fetchone()[0] is None


def test_claim_is_atomic_and_a_crash_stays_permanently_non_signal(tmp_path):
    store, event, helper = bed(tmp_path)
    other = records.Store(store.path, "paper", "mainnet")
    calls = []

    def first_runner(*_args):
        calls.append("first")
        assert news_score.score_event(other, event, helper, tmp_path,
                                      runner=lambda *_inner: pytest.fail("second helper call")) == "running"
        return json.dumps(VALID), "fake/model"

    assert news_score.score_event(store, event, helper, tmp_path, runner=first_runner) == "valid"
    assert calls == ["first"]

    store2, event2, helper2 = bed(tmp_path / "crash")

    def crash(*_args):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        news_score.score_event(store2, event2, helper2, tmp_path, runner=crash)
    assert tuple(store2.db.execute("SELECT status, asset FROM news_scores").fetchone()) == ("running", None)
    assert news_score.score_event(store2, event2, helper2, tmp_path,
                                  runner=lambda *_args: pytest.fail("a crash must not retry")) == "running"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_helper_output_is_killed_at_the_bound(tmp_path, stream):
    _store, event, helper = bed(tmp_path)
    helper.write_text(
        f"process.{stream}.write('x'.repeat({max(news_score.MAX_OUTPUT_CHARS, news_score.MAX_ERROR_CHARS) + 5000}));"
        "setTimeout(()=>{},60000);", encoding="utf-8")
    with pytest.raises(ValueError, match="too much text"):
        news_score.run_helper(helper, tmp_path, event)


def test_prompt_fingerprint_covers_the_template_and_event_fields(tmp_path):
    _store, event, _helper = bed(tmp_path)
    changed = dict(event)
    changed["title"] = "Different"
    assert all(field in news_score.PROMPT_TEMPLATE for field in ("{source}", "{published_at}", "{fetched_at}",
                                                                 "{title}", "{body}"))
    assert news_score.prompt_hash(event) != news_score.prompt_hash(changed)


def test_unscored_events_are_scored_newest_published_first(tmp_path):
    store = records.Store(tmp_path / "bot.sqlite", "paper", "mainnet")
    events = [
        news._event("feed", "old", "https://example.test/old", "Old", "Body", 100, 300),
        news._event("feed", "fresh", "https://example.test/fresh", "Fresh", "Body", 290, 295),
        news._event("feed", "missing", "https://example.test/missing", "Missing", "Body", None, 310),
    ]
    news.archive(store, events)
    helper = tmp_path / "model.mjs"
    helper.write_text("// fixed fake helper", encoding="utf-8")
    seen = []

    def runner(_helper, _workspace, event):
        seen.append(event["source_id"])
        return json.dumps(VALID), "fake/model"

    result = news_score.score_unscored(store, helper, tmp_path, runner=runner, limit=1)
    assert result == {"events": 1, "valid": 1, "failed": 0}
    assert seen == ["fresh"]
