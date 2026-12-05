from datetime import timezone
from pathlib import Path

import pytest

from pipeline.fetch import PermanentError
from pipeline.sources.rss import ArticleRecord, parse_articles

FIXTURE = Path("tests/fixtures/rss_duckdb.xml")


def test_parse_articles_returns_records():
    records = parse_articles(FIXTURE.read_text())
    assert records
    assert all(isinstance(r, ArticleRecord) for r in records)


def test_parse_articles_has_utc_dates():
    records = parse_articles(FIXTURE.read_text())
    assert all(r.published_at.tzinfo is not None for r in records)
    assert all(r.published_at.astimezone(timezone.utc) == r.published_at for r in records)


def test_parse_articles_skips_entries_without_link_or_date():
    payload = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item><title>Sin fecha</title><link>https://x.com/a</link></item>
    </channel></rss>"""
    assert parse_articles(payload) == []


def test_parse_articles_keeps_raw_summary_text():
    payload = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item>
        <title>Post</title>
        <link>https://x.com/a</link>
        <pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate>
        <description>texto original exacto</description>
      </item>
    </channel></rss>"""
    assert parse_articles(payload)[0].summary_text == "texto original exacto"


def test_parse_articles_logs_discarded_entries(caplog):
    payload = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item><title>Sin fecha</title><link>https://x.com/a</link></item>
      <item><title>Sin link</title><pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate></item>
    </channel></rss>"""
    with caplog.at_level("WARNING", logger="de_radar.rss"):
        assert parse_articles(payload) == []
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1  # uno por feed, no uno por entrada
    assert "2 de 2 entradas descartadas" in caplog.text
    assert "falta fecha" in caplog.text and "https://x.com/a" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        "<html><body><p>Página movida</p></body></html>",  # bien formado: no marca bozo
        "<!DOCTYPE html><html><body><p>a<br>b</p></body></html>",  # bozo
    ],
)
def test_parse_articles_raises_on_unreadable_feed_without_entries(payload):
    # Feed mudado que responde 200 con HTML: debe contar como falla de la
    # fuente (run_articles llama a record_source_failure), no como éxito vacío.
    with pytest.raises(PermanentError, match="feed ilegible"):
        parse_articles(payload)


def test_parse_articles_accepts_valid_empty_feed():
    payload = '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>'
    assert parse_articles(payload) == []


def test_parse_articles_keeps_entries_of_malformed_feed(caplog):
    payload = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item>
        <title>Post</title>
        <link>https://x.com/a</link>
        <pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate>
      </item>
    </channel>"""  # sin </rss>: bozo, pero la entrada es legible
    with caplog.at_level("WARNING", logger="de_radar.rss"):
        records = parse_articles(payload)
    assert [r.url for r in records] == ["https://x.com/a"]
    assert "feed mal formado" in caplog.text
