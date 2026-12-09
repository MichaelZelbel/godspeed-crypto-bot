import json
import urllib.request

from godspeed_crypto_bot import news, records

RSS = b"""<?xml version="1.0"?><rss><channel><item>
<guid>event-1</guid><link>https://example.test/one</link><title>ETF approved</title>
<description><![CDATA[<p>A first body.</p>]]></description><pubDate>Tue, 08 Dec 2026 10:00:00 GMT</pubDate>
</item></channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>event-2</id>
<link href="https://example.test/two"/><title>Network upgrade</title><summary>Upgrade done.</summary>
<published>2026-12-08T11:00:00Z</published></entry></feed>"""
STATUS = json.dumps({"incidents": [{"id": "inc-1", "name": "API delayed", "created_at": "2026-12-08T12:00:00Z",
                                     "shortlink": "https://stspg.io/x", "incident_updates": [{"body": "Investigating"}]}]}).encode()
CFTC = b'''<html><body><table><tbody><tr><td><time datetime="2026-12-07T21:28:15Z">12/07/2026</time></td>
<td><a href="/PressRoom/PressReleases/9335-26" hreflang="en">A CFTC release</a>, 9335-26</td></tr></tbody></table></body></html>'''


def store(tmp_path):
    return records.Store(tmp_path / "bot.sqlite", "paper", "mainnet")


def test_rss_atom_and_statuspage_are_parsed(tmp_path):
    s = store(tmp_path)
    sources = (
        news.FeedSource("rss", "https://fixed.test/rss"),
        news.FeedSource("atom", "https://fixed.test/atom"),
        news.FeedSource("status", "https://fixed.test/status", "statuspage"),
    )
    payloads = {"rss": RSS, "atom": ATOM, "status": STATUS}

    out = news.collect(s, sources, lambda source: payloads[source.name], now=1_800_000_000)

    assert out == {"sources": 3, "events": 3, "inserted": 3, "failed": 0}
    rows = s.db.execute("SELECT * FROM news_events ORDER BY source").fetchall()
    assert [r["source_id"] for r in rows] == ["event-2", "event-1", "inc-1"]
    assert rows[1]["body"] == "A first body."
    assert all(len(r["content_hash"]) == 64 for r in rows)


def test_the_first_copy_can_never_be_rewritten(tmp_path):
    s = store(tmp_path)
    source = news.FeedSource("rss", "https://fixed.test/rss")
    assert news.collect(s, (source,), lambda _source: RSS, now=100)["inserted"] == 1
    before = dict(s.db.execute("SELECT * FROM news_events").fetchone())
    edited = RSS.replace(b"A first body.", b"A later rewritten body.").replace(b"10:00:00", b"12:00:00")

    assert news.collect(s, (source,), lambda _source: edited, now=200)["inserted"] == 0
    assert dict(s.db.execute("SELECT * FROM news_events").fetchone()) == before


def test_one_bad_source_does_not_hide_the_others(tmp_path):
    s = store(tmp_path)
    bad = news.FeedSource("bad", "https://fixed.test/bad")
    good = news.FeedSource("good", "https://fixed.test/good")

    def get(source):
        if source is bad:
            raise TimeoutError("slow")
        return RSS

    out = news.collect(s, (bad, good), get, now=100)
    assert out == {"sources": 1, "events": 1, "inserted": 1, "failed": 1}
    failures = s.db.execute("SELECT * FROM news_fetches WHERE ok=0").fetchall()
    assert len(failures) == 1 and "TimeoutError" in failures[0]["detail"]


def test_each_source_is_stamped_after_its_own_response(tmp_path):
    s = store(tmp_path)
    sources = (news.FeedSource("first", "https://fixed.test/first"),
               news.FeedSource("second", "https://fixed.test/second"))
    ticks = iter((101, 202))
    out = news.collect(s, sources, lambda _source: RSS, now=lambda: next(ticks))
    assert out["inserted"] == 2
    rows = s.db.execute("SELECT source, fetched_at FROM news_events ORDER BY id").fetchall()
    assert [(r["source"], r["fetched_at"]) for r in rows] == [("first", 101), ("second", 202)]


def test_html_is_not_accepted_as_an_empty_feed(tmp_path):
    s = store(tmp_path)
    source = news.FeedSource("not-a-feed", "https://fixed.test/page")
    out = news.collect(s, (source,), lambda _source: b"<html><body>No feed here</body></html>", now=100)
    assert out["failed"] == 1 and out["sources"] == 0
    failure = s.db.execute("SELECT detail FROM news_fetches").fetchone()[0]
    assert "not RSS or Atom" in failure


def test_the_official_cftc_listing_is_bounded_point_in_time_html(tmp_path):
    s = store(tmp_path)
    source = news.FeedSource("cftc", "https://www.cftc.gov/PressRoom/PressReleases", "cftc_html")
    out = news.collect(s, (source,), lambda _source: CFTC, now=100)
    assert out == {"sources": 1, "events": 1, "inserted": 1, "failed": 0}
    row = s.db.execute("SELECT * FROM news_events").fetchone()
    assert row["source_id"] == "9335-26" and row["title"] == "A CFTC release"
    assert row["url"] == "https://www.cftc.gov/PressRoom/PressReleases/9335-26"
    assert row["published_at"] == 1796678895


def test_cftc_structure_changes_are_recorded_as_a_parse_failure(tmp_path):
    s = store(tmp_path)
    source = news.FeedSource("cftc", "https://www.cftc.gov/PressRoom/PressReleases", "cftc_html")
    out = news.collect(s, (source,), lambda _source: b"<html><body>changed</body></html>", now=100)
    assert out["failed"] == 1 and out["events"] == 0
    assert "contained no press releases" in s.db.execute("SELECT detail FROM news_fetches").fetchone()[0]


def test_bls_has_a_source_specific_identifying_user_agent(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return RSS

    def open_(request, timeout):
        seen.update(url=request.full_url, user_agent=request.get_header("User-agent"), timeout=timeout)
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", open_)
    bls = next(source for source in news.SOURCES if source.name == "bls")
    assert news.fetch(bls) == RSS
    assert seen["url"] == bls.url
    assert seen["user_agent"] != news.USER_AGENT
    assert news.CONTACT_EMAIL in seen["user_agent"]


def test_oversized_and_malformed_payloads_fail_without_events(tmp_path):
    s = store(tmp_path)
    sources = (news.FeedSource("large", "https://fixed.test/large"),
               news.FeedSource("broken", "https://fixed.test/broken"))
    payloads = {"large": b"x" * (news.MAX_RESPONSE_BYTES + 1), "broken": b"<rss>"}
    out = news.collect(s, sources, lambda source: payloads[source.name], now=100)
    assert out["failed"] == 2
    assert s.db.execute("SELECT COUNT(*) FROM news_events").fetchone()[0] == 0
