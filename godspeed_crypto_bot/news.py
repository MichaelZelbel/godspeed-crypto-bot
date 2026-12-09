"""Point-in-time news collection for the paper-only AI news experiment.

Only the fixed sources in ``SOURCES`` are fetched. An event is inserted once under its source id;
later feed edits and repeated collection can never replace the first text, timestamps or hash.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin

from .names import CONTACT_EMAIL, NAME, REPOSITORY_URL

USER_AGENT = f"{NAME}/0.4 (+{REPOSITORY_URL})"
MAX_RESPONSE_BYTES = 2_000_000
MAX_TEXT_CHARS = 12_000


@dataclass(frozen=True)
class FeedSource:
    name: str
    url: str
    kind: str = "feed"
    user_agent: str | None = None


@dataclass(frozen=True)
class NewsEvent:
    source: str
    source_id: str
    url: str
    title: str
    body: str
    published_at: float | None
    fetched_at: float
    content_hash: str


SOURCES = (
    FeedSource("coindesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    FeedSource("decrypt", "https://decrypt.co/feed"),
    FeedSource("sec", "https://www.sec.gov/news/pressreleases.rss"),
    FeedSource("cftc", "https://www.cftc.gov/PressRoom/PressReleases", "cftc_html"),
    FeedSource("federal-reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    FeedSource("bls", "https://www.bls.gov/feed/bls_latest.rss", user_agent=f"GodspeedCryptoBot/1.0 {CONTACT_EMAIL}"),
    FeedSource("ethereum", "https://blog.ethereum.org/feed.xml"),
    FeedSource("solana-status", "https://status.solana.com/api/v2/incidents.json", "statuspage"),
    FeedSource("hyperliquid-status", "https://hyperliquid.statuspage.io/api/v2/incidents.json", "statuspage"),
)


def _text(value) -> str:
    value = html.unescape(re.sub(r"<[^>]*>", " ", str(value or "")))
    return re.sub(r"\s+", " ", value).strip()[:MAX_TEXT_CHARS]


def _published(value) -> float | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _first(node, names):
    wanted = {n.lower() for n in names}
    for child in list(node):
        if child.tag.rsplit("}", 1)[-1].lower() in wanted:
            if child.tag.rsplit("}", 1)[-1].lower() == "link" and child.attrib.get("href"):
                return child.attrib["href"]
            return "".join(child.itertext())
    return ""


def _event(source: str, source_id: str, url: str, title: str, body: str, published_at, fetched_at) -> NewsEvent:
    title, body, url = _text(title), _text(body), str(url or "").strip()[:2_000]
    source_id = _text(source_id)[:1_000] or hashlib.sha256(
        f"{url}\0{title}\0{published_at}".encode("utf-8")
    ).hexdigest()
    digest = hashlib.sha256(
        json.dumps([source, source_id, url, title, body, published_at], ensure_ascii=False,
                   separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return NewsEvent(source, source_id, url, title, body, published_at, fetched_at, digest)


def parse_feed(source: FeedSource, payload: bytes, fetched_at: float) -> list[NewsEvent]:
    root = ET.fromstring(payload)
    root_kind = root.tag.rsplit("}", 1)[-1].lower()
    if root_kind not in ("rss", "rdf", "feed"):
        raise ValueError(f"{source.name} returned {root_kind or 'an unknown document'}, not RSS or Atom")
    nodes = [n for n in root.iter() if n.tag.rsplit("}", 1)[-1].lower() in ("item", "entry")]
    out = []
    for node in nodes:
        title = _first(node, ("title",))
        url = _first(node, ("link",))
        source_id = _first(node, ("guid", "id")) or url
        published = _first(node, ("pubdate", "published", "updated", "date"))
        body = _first(node, ("description", "summary", "content", "encoded"))
        if title or body:
            out.append(_event(source.name, source_id, url, title, body, _published(published), fetched_at))
    return out


def parse_statuspage(source: FeedSource, payload: bytes, fetched_at: float) -> list[NewsEvent]:
    doc = json.loads(payload)
    out = []
    for incident in doc.get("incidents", []):
        if not isinstance(incident, dict) or not incident.get("id"):
            continue
        updates = incident.get("incident_updates") or []
        body = " ".join(str(u.get("body", "")) for u in updates if isinstance(u, dict))
        out.append(_event(source.name, str(incident["id"]), incident.get("shortlink") or "",
                          incident.get("name") or "", body, _published(incident.get("created_at")), fetched_at))
    return out


class _CftcParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.published = None
        self.link = None
        self.title = []
        self.items = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "time" and attrs.get("datetime"):
            self.published = attrs["datetime"]
        if tag == "a" and re.fullmatch(r"/PressRoom/PressReleases/[0-9]+-[0-9]+", attrs.get("href", "")):
            self.link = attrs["href"]
            self.title = []

    def handle_data(self, data):
        if self.link is not None:
            self.title.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.link is not None:
            self.items.append((self.link, "".join(self.title), self.published))
            self.link = None
            self.title = []


def parse_cftc(source: FeedSource, payload: bytes, fetched_at: float) -> list[NewsEvent]:
    parser = _CftcParser()
    parser.feed(payload.decode("utf-8", errors="replace"))
    if not parser.items:
        raise ValueError("the CFTC press-release page contained no press releases")
    return [_event(source.name, href.rsplit("/", 1)[-1], urljoin(source.url, href), title, "",
                   _published(published), fetched_at) for href, title, published in parser.items]


def parse(source: FeedSource, payload: bytes, fetched_at: float) -> list[NewsEvent]:
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError(f"response is larger than {MAX_RESPONSE_BYTES} bytes")
    if source.kind == "statuspage":
        return parse_statuspage(source, payload, fetched_at)
    if source.kind == "cftc_html":
        return parse_cftc(source, payload, fetched_at)
    return parse_feed(source, payload, fetched_at)


def fetch(source: FeedSource, timeout: float = 20.0) -> bytes:
    request = urllib.request.Request(
        source.url,
        headers={"User-Agent": source.user_agent or USER_AGENT,
                 "Accept": "application/json, application/xml, text/xml, application/rss+xml"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - the URL is from SOURCES only
        data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError(f"response is larger than {MAX_RESPONSE_BYTES} bytes")
    return data


def archive(store, events: list[NewsEvent]) -> int:
    inserted = 0
    with store.tx():
        for event in events:
            cur = store.db.execute(
                "INSERT OR IGNORE INTO news_events(source, source_id, url, title, body, published_at, fetched_at, "
                "content_hash) VALUES (?,?,?,?,?,?,?,?)",
                (event.source, event.source_id, event.url, event.title, event.body, event.published_at,
                 event.fetched_at, event.content_hash),
            )
            inserted += cur.rowcount
    return inserted


def collect(store, sources=SOURCES, fetcher=fetch, now=None) -> dict:
    clock = time.time if now is None else now if callable(now) else lambda: now
    result = {"sources": 0, "events": 0, "inserted": 0, "failed": 0}
    for source in sources:
        try:
            payload = fetcher(source)
            fetched_at = float(clock())  # after this source's response completed, never before the request
            events = parse(source, payload, fetched_at)
            inserted = archive(store, events)
            store.db.execute(
                "INSERT INTO news_fetches(source, fetched_at, ok, status, detail) VALUES (?,?,?,?,?)",
                (source.name, fetched_at, 1, "ok", json.dumps({"events": len(events), "inserted": inserted})),
            )
            result["sources"] += 1
            result["events"] += len(events)
            result["inserted"] += inserted
        except Exception as exc:  # noqa: BLE001 - one bad outside source must not hide the other eight
            failed_at = float(clock())
            store.db.execute(
                "INSERT INTO news_fetches(source, fetched_at, ok, status, detail) VALUES (?,?,?,?,?)",
                (source.name, failed_at, 0, "failed", f"{type(exc).__name__}: {exc}"[:2_000]),
            )
            result["failed"] += 1
    return result


__all__ = ["FeedSource", "NewsEvent", "SOURCES", "archive", "collect", "fetch", "parse"]
