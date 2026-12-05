"""Adaptador de feeds RSS/Atom al modelo interno.

feedparser normaliza RSS 2.0 y Atom a la misma estructura de entrada; este
módulo solo traduce esa estructura a ArticleRecord y descarta lo que no
tiene lo mínimo indispensable (link y fecha).
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from time import struct_time

import feedparser

from pipeline.fetch import PermanentError, fetch

logger = logging.getLogger("de_radar.rss")


@dataclass(frozen=True)
class ArticleRecord:
    url: str
    title: str
    author: str | None
    published_at: datetime
    summary_text: str


def _to_utc(parsed: struct_time | None) -> datetime | None:
    if parsed is None:
        return None
    return datetime(*parsed[:6], tzinfo=timezone.utc)


def parse_articles(payload: str) -> list[ArticleRecord]:
    feed = feedparser.parse(payload)
    # Un feed mudado que responde 200 con HTML parsea a cero entradas: sin esto
    # quedaba como fuente sana, con last_success_at al día. HTML bien formado no
    # marca bozo, pero feedparser tampoco le reconoce versión ("rss20", "atom10").
    if not feed.entries and (feed.bozo or not feed.get("version")):
        raise PermanentError(
            f"feed ilegible sin entradas | version={feed.get('version')!r} error={feed.get('bozo_exception')!r}"
        )
    if feed.bozo:
        logger.warning("feed mal formado, se usan las entradas legibles | error=%r", feed.bozo_exception)
    records: list[ArticleRecord] = []
    discarded: list[tuple[str, str | None]] = []

    for entry in feed.entries:
        published_at = _to_utc(entry.get("published_parsed") or entry.get("updated_parsed"))
        link = entry.get("link")
        if not link or published_at is None:
            discarded.append(("link" if not link else "fecha", link or entry.get("title")))
            continue

        summary_text = entry.get("content", [{}])[0].get("value") if entry.get("content") else None
        summary_text = summary_text or entry.get("summary") or ""

        records.append(
            ArticleRecord(
                url=link,
                title=entry.get("title") or "",
                author=entry.get("author"),
                published_at=published_at,
                summary_text=summary_text,
            )
        )

    if discarded:
        # Un formato de fecha nuevo vaciaría el feed sin que nada lo diga; un
        # warning por feed con el conteo y el primer caso, no uno por entrada.
        motivo, ejemplo = discarded[0]
        logger.warning(
            "%d de %d entradas descartadas | primera: falta %s, %r",
            len(discarded), len(feed.entries), motivo, ejemplo,
        )
    return records


def fetch_articles(url: str, **kwargs) -> tuple[str, list[ArticleRecord]]:
    result = fetch(url, **kwargs)
    try:
        return result.body, parse_articles(result.body)
    except PermanentError as error:
        error.payload = result.body  # raw primero: run_articles lo guarda igual
        raise
