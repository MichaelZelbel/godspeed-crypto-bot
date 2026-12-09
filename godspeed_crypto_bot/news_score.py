"""One permanent, bounded model score for each immutable news event.

The model describes an event. It never names an order, size or account. The first attempt is stored
whether it succeeds or fails, so a retry can never replace an earlier answer.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path

PROMPT_VERSION = "ai-news-event-v1"
MAX_OUTPUT_CHARS = 20_000
MAX_ERROR_CHARS = 8_000
MAX_EVENTS_PER_RUN = 50
MODEL_TIMEOUT_SECONDS = 130
ASSETS = {"BTC", "ETH", "SOL", "NONE"}
EVENT_TYPES = {"macro", "regulation", "protocol", "exchange", "security", "adoption", "market", "other"}
DIRECTIONS = {"negative", "neutral", "positive"}
HORIZONS = {"immediate", "next_day", "multi_day", "irrelevant"}
FIELDS = {"asset", "event_type", "direction", "novelty", "certainty", "horizon", "confidence", "source_quality"}
SYSTEM = (
    "Classify one timestamped crypto news event. Return exactly one JSON object and no prose. "
    "Do not propose a trade, order, quantity, account action, price target or instruction."
)
SCHEMA = (
    '{"asset":"BTC|ETH|SOL|NONE","event_type":"macro|regulation|protocol|exchange|security|adoption|market|other",'
    '"direction":"negative|neutral|positive","novelty":0.0,"certainty":0.0,'
    '"horizon":"immediate|next_day|multi_day|irrelevant","confidence":0.0,"source_quality":0.0}'
)
PROMPT_TEMPLATE = (
    "Required schema: {schema}\nSource: {source}\nPublished UTC seconds: {published_at}\n"
    "First fetched UTC seconds: {fetched_at}\nTitle: {title}\nBody: {body}"
)
PROMPT_HASH = hashlib.sha256(f"{PROMPT_VERSION}\0{SYSTEM}\0{PROMPT_TEMPLATE}\0{SCHEMA}".encode()).hexdigest()


def _sha(data: bytes | str) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def _helper_hash(path: Path) -> str | None:
    try:
        return _sha(path.read_bytes())
    except OSError:
        return None


def prompt(event) -> str:
    return PROMPT_TEMPLATE.format(schema=SCHEMA, **{field: event[field] for field in
                                                   ("source", "published_at", "fetched_at", "title", "body")})


def prompt_hash(event) -> str:
    return _sha(f"{PROMPT_HASH}\0{prompt(event)}")


def _valid_score(value) -> dict:
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError("the answer does not have exactly the score fields")
    if value["asset"] not in ASSETS or value["event_type"] not in EVENT_TYPES:
        raise ValueError("the answer names an unsupported asset or event type")
    if value["direction"] not in DIRECTIONS or value["horizon"] not in HORIZONS:
        raise ValueError("the answer names an unsupported direction or horizon")
    for field in ("novelty", "certainty", "confidence", "source_quality"):
        number = value[field]
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not 0 <= number <= 1:
            raise ValueError(f"{field} is not between zero and one")
    return {**value, **{field: float(value[field]) for field in ("novelty", "certainty", "confidence", "source_quality")}}


def _read_bounded(stream, limit, chunks, process, overflow):
    total = 0
    while True:
        chunk = stream.read(4096)
        if not chunk:
            return
        total += len(chunk)
        if total > limit:
            overflow.set()
            process.kill()
            return
        chunks.append(chunk)


def run_helper(helper: Path, workspace: Path, event) -> tuple[str, str | None]:
    payload = json.dumps({"system": SYSTEM, "prompt": prompt(event), "max_tokens": 500,
                          "timeout_ms": 120_000}, separators=(",", ":"))
    process = subprocess.Popen(
        ["node", str(helper), "--workspace", str(workspace)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, shell=False,
    )
    stdout_chunks, stderr_chunks, output_overflow, error_overflow = [], [], threading.Event(), threading.Event()
    readers = [threading.Thread(target=_read_bounded, args=(process.stdout, MAX_OUTPUT_CHARS, stdout_chunks,
                                                            process, output_overflow), daemon=True),
               threading.Thread(target=_read_bounded, args=(process.stderr, MAX_ERROR_CHARS, stderr_chunks,
                                                            process, error_overflow), daemon=True)]
    for reader in readers:
        reader.start()
    try:
        process.stdin.write(payload.encode())
        process.stdin.close()
        process.wait(timeout=MODEL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise
    finally:
        for reader in readers:
            reader.join(timeout=2)
    if output_overflow.is_set() or error_overflow.is_set():
        raise ValueError("the Godspeed model helper returned too much text")
    stdout = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    if process.returncode != 0:
        raise RuntimeError("the Godspeed model helper did not answer")
    outer = json.loads(stdout)
    if not isinstance(outer, dict) or not isinstance(outer.get("text"), str):
        raise ValueError("the Godspeed model helper returned no text")
    route = f"{outer.get('provider', 'unknown')}/{outer.get('model', 'unknown')}"
    if outer.get("backup") is True:
        route += "/backup"
    return outer["text"], route


def _claim(store, event, scored_at, helper, helper_hash) -> bool:
    cur = store.db.execute(
        "INSERT OR IGNORE INTO news_scores(event_id, scored_at, prompt_version, prompt_hash, helper_path, "
        "helper_hash, status, detail) VALUES (?,?,?,?,?,?,?,?)",
        (event["id"], scored_at, PROMPT_VERSION, prompt_hash(event), str(helper), helper_hash, "running",
         "the first scoring attempt was claimed"),
    )
    return cur.rowcount == 1


def _finish(store, event_id, raw_hash, route, status, detail, score=None):
    score = score or {}
    store.db.execute(
        "UPDATE news_scores SET raw_hash=?, model_route=?, status=?, detail=?, asset=?, event_type=?, direction=?, "
        "novelty=?, certainty=?, horizon=?, confidence=?, source_quality=? WHERE event_id=? AND status='running'",
        (raw_hash, route, status, detail, score.get("asset"), score.get("event_type"), score.get("direction"),
         score.get("novelty"), score.get("certainty"), score.get("horizon"), score.get("confidence"),
         score.get("source_quality"), event_id),
    )


def score_event(store, event, helper_path, workspace, runner=run_helper, now=None) -> str:
    helper = Path(helper_path)
    helper_hash = _helper_hash(helper)
    scored_at = float(time.time() if now is None else now)
    if not _claim(store, event, scored_at, helper, helper_hash):
        return store.db.execute("SELECT status FROM news_scores WHERE event_id=?", (event["id"],)).fetchone()[0]
    raw_hash = route = None
    try:
        if helper_hash is None:
            raise FileNotFoundError("the Godspeed model helper is missing")
        raw, route = runner(helper, Path(workspace), event)
        if not isinstance(raw, str) or len(raw) > MAX_OUTPUT_CHARS:
            raise ValueError("the model answer is not bounded text")
        raw_hash = _sha(raw)
        score = _valid_score(json.loads(raw))
        _finish(store, event["id"], raw_hash, route, "valid", None, score)
        return "valid"
    except Exception as exc:  # noqa: BLE001 - every outside-model failure is a permanent failed attempt
        detail = f"{type(exc).__name__}: {exc}"[:500]
        _finish(store, event["id"], raw_hash, route, "failed", detail)
        return "failed"


def score_unscored(store, helper_path, workspace, runner=run_helper, now=None, limit=MAX_EVENTS_PER_RUN) -> dict:
    events = store.db.execute(
        "SELECT e.* FROM news_events e LEFT JOIN news_scores s ON s.event_id=e.id WHERE s.id IS NULL "
        "ORDER BY e.published_at IS NULL, e.published_at DESC, e.fetched_at DESC, e.id DESC LIMIT ?", (int(limit),),
    ).fetchall()
    out = {"events": len(events), "valid": 0, "failed": 0}
    for event in events:
        status = score_event(store, event, helper_path, workspace, runner=runner, now=now)
        out[status] += 1
    return out


__all__ = ["PROMPT_HASH", "PROMPT_VERSION", "prompt", "prompt_hash", "run_helper", "score_event", "score_unscored"]
