import dataclasses
import psycopg
from datetime import date, datetime, timezone
from pathlib import Path

from pipeline.changes import ExtractedChange
from pipeline.config import Catalog, Tool
from pipeline.db import (
    apply_migrations,
    quarantine,
    replace_releases,
    save_raw_fetch,
    sync_catalog,
    sync_sources,
    upsert_releases,
)
from pipeline.dedup import content_fingerprint, normalize_url
from pipeline.db import (
    find_duplicate_article,
    sync_feed_sources,
    upsert_article,
    upsert_mentions,
)
from pipeline.sources.github import ReleaseRecord
from pipeline.sources.rss import ArticleRecord

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
T1 = datetime(2026, 2, 1, tzinfo=timezone.utc)
T2 = datetime(2026, 3, 1, tzinfo=timezone.utc)
DS = date(2026, 8, 4)
T_ARTICLE = datetime(2026, 8, 1, tzinfo=timezone.utc)


def _tables(conn) -> set[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
        return {row[0] for row in cur.fetchall()}


def test_migrations_create_expected_tables(db_conn):
    assert {
        "dim_tool",
        "sources",
        "raw_fetches",
        "fct_release",
        "release_changes",
        "quarantine",
        "schema_migrations",
    } <= _tables(db_conn)


def test_migrations_are_idempotent(db_conn):
    apply_migrations(db_conn, Path("migrations"))

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM schema_migrations")
        before = cur.fetchone()[0]

    apply_migrations(db_conn, Path("migrations"))

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM schema_migrations")
        assert cur.fetchone()[0] == before


def test_release_has_unique_constraint_on_natural_key(db_conn):
    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*) FROM pg_indexes
            WHERE tablename = 'fct_release' AND indexdef LIKE '%UNIQUE%'
              AND indexdef LIKE '%tool_slug%' AND indexdef LIKE '%version%'
            """
        )
        assert cur.fetchone()[0] >= 1


def test_dim_tool_has_scd2_columns(db_conn):
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'dim_tool'"
        )
        columns = {row[0] for row in cur.fetchall()}

    assert {"tool_key", "slug", "effective_from", "effective_to", "is_current"} <= columns


def _catalog(category: str = "query-engine") -> Catalog:
    return Catalog(tools=[Tool(slug="duckdb", name="DuckDB", category=category, repo="duckdb/duckdb")])


def _rows(conn):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT slug, category, effective_from, effective_to, is_current "
            "FROM dim_tool ORDER BY effective_from"
        )
        return cur.fetchall()


def test_sync_catalog_inserts_new_tool(db_conn):
    sync_catalog(db_conn, _catalog(), T0)

    rows = _rows(db_conn)
    assert len(rows) == 1
    assert rows[0][0] == "duckdb"
    assert rows[0][3] is None
    assert rows[0][4] is True


def test_sync_catalog_is_idempotent_when_nothing_changes(db_conn):
    sync_catalog(db_conn, _catalog(), T0)
    sync_catalog(db_conn, _catalog(), T1)

    assert len(_rows(db_conn)) == 1


def test_sync_catalog_closes_old_row_when_attribute_changes(db_conn):
    sync_catalog(db_conn, _catalog("query-engine"), T0)
    sync_catalog(db_conn, _catalog("olap-database"), T1)

    rows = _rows(db_conn)
    assert len(rows) == 2

    old, new = rows
    assert old[1] == "query-engine"
    assert old[3] == T1
    assert old[4] is False
    assert new[1] == "olap-database"
    assert new[4] is True


def test_sync_catalog_closes_row_when_tool_is_removed(db_conn):
    sync_catalog(db_conn, _catalog(), T0)
    sync_catalog(db_conn, Catalog(tools=[]), T1)

    rows = _rows(db_conn)
    assert len(rows) == 1
    assert rows[0][3] == T1
    assert rows[0][4] is False


def test_sync_catalog_removal_does_not_touch_remaining_tools(db_conn):
    two_tools = Catalog(
        tools=[
            Tool(slug="duckdb", name="DuckDB", category="query-engine", repo="duckdb/duckdb"),
            Tool(slug="polars", name="Polars", category="dataframe", repo="pola-rs/polars"),
        ]
    )
    sync_catalog(db_conn, two_tools, T0)
    sync_catalog(db_conn, _catalog(), T1)

    by_slug = {row[0]: row for row in _rows(db_conn)}
    assert by_slug["duckdb"][4] is True
    assert by_slug["duckdb"][3] is None
    assert by_slug["polars"][4] is False
    assert by_slug["polars"][3] == T1


def test_sync_catalog_removal_is_idempotent(db_conn):
    sync_catalog(db_conn, _catalog(), T0)
    sync_catalog(db_conn, Catalog(tools=[]), T1)
    sync_catalog(db_conn, Catalog(tools=[]), T2)

    rows = _rows(db_conn)
    assert len(rows) == 1
    assert rows[0][3] == T1


def test_sync_sources_returns_ids_and_is_idempotent(db_conn):
    first = sync_sources(db_conn, _catalog())
    second = sync_sources(db_conn, _catalog())

    assert first == second
    assert "duckdb" in first


def _record(version: str = "1.0.0", has_breaking: bool = False, raw_version: str | None = None) -> ReleaseRecord:
    return ReleaseRecord(
        tool_slug="duckdb",
        version=version,
        raw_version=raw_version if raw_version is not None else version,
        published_at=T0,
        source_url="https://example.com/r",
        body="cuerpo",
        has_breaking=has_breaking,
        changes=[ExtractedChange(kind="breaking", text="rompió algo")] if has_breaking else [],
    )


def test_save_raw_fetch_stores_new_payload(db_conn):
    source_id = sync_sources(db_conn, _catalog())["duckdb"]
    save_raw_fetch(db_conn, source_id, DS, "contenido")

    with db_conn.cursor() as cur:
        cur.execute("SELECT payload, first_seen_ds, last_seen_ds FROM raw_fetches WHERE source_id = %s", (source_id,))
        payload, first_seen, last_seen = cur.fetchone()

    assert payload == "contenido"
    assert first_seen == DS
    assert last_seen == DS


def test_save_raw_fetch_does_not_duplicate_identical_payload(db_conn):
    source_id = sync_sources(db_conn, _catalog())["duckdb"]
    later = date(2026, 8, 5)

    save_raw_fetch(db_conn, source_id, DS, "sin cambios")
    save_raw_fetch(db_conn, source_id, later, "sin cambios")

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM raw_fetches WHERE source_id = %s", (source_id,))
        assert cur.fetchone()[0] == 1

        cur.execute("SELECT first_seen_ds, last_seen_ds FROM raw_fetches WHERE source_id = %s", (source_id,))
        first_seen, last_seen = cur.fetchone()

    assert first_seen == DS
    assert last_seen == later


def test_save_raw_fetch_stores_content_hash(db_conn):
    source_id = sync_sources(db_conn, _catalog())["duckdb"]
    save_raw_fetch(db_conn, source_id, DS, "contenido")

    with db_conn.cursor() as cur:
        cur.execute("SELECT content_hash FROM raw_fetches WHERE source_id = %s", (source_id,))
        assert len(cur.fetchone()[0]) == 64


def test_upsert_releases_inserts_new(db_conn):
    assert upsert_releases(db_conn, [_record()]) == (1, 0)

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM fct_release")
        assert cur.fetchone()[0] == 1


def test_upsert_releases_is_idempotent(db_conn):
    upsert_releases(db_conn, [_record()])
    assert upsert_releases(db_conn, [_record()]) == (0, 0)

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM fct_release")
        assert cur.fetchone()[0] == 1


def test_upsert_releases_stores_raw_version_distinct_from_normalized(db_conn):
    upsert_releases(db_conn, [_record(version="483.0.0", raw_version="483")])

    with db_conn.cursor() as cur:
        cur.execute("SELECT version, raw_version FROM fct_release")
        assert cur.fetchone() == ("483.0.0", "483")


def test_upsert_releases_stores_changes_without_duplicating(db_conn):
    upsert_releases(db_conn, [_record(has_breaking=True)])
    upsert_releases(db_conn, [_record(has_breaking=True)])

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM release_changes")
        assert cur.fetchone()[0] == 1


def test_migrations_create_article_tables(db_conn):
    assert {
        "articles",
        "fct_article_mention",
        "summaries",
        "claims",
        "entailment_checks",
    } <= _tables(db_conn)


def test_sources_allows_multiple_urls_per_tool_and_kind(db_conn):
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sources (tool_slug, kind, url) VALUES ('duckdb', 'rss', 'https://a.com/feed')"
        )
        cur.execute(
            "INSERT INTO sources (tool_slug, kind, url) VALUES ('duckdb', 'rss', 'https://b.com/feed')"
        )
        cur.execute("SELECT count(*) FROM sources WHERE tool_slug = 'duckdb'")
        assert cur.fetchone()[0] == 2


def test_quarantine_records_error_with_payload(db_conn):
    quarantine(db_conn, "duckdb:github_releases", "parse", "esquema inesperado", "{}")

    with db_conn.cursor() as cur:
        cur.execute("SELECT source_ref, stage, error, payload FROM quarantine")
        row = cur.fetchone()

    assert row == ("duckdb:github_releases", "parse", "esquema inesperado", "{}")


def _catalog_with_feed() -> Catalog:
    return Catalog(
        tools=[
            Tool(
                slug="duckdb", name="DuckDB", category="query-engine",
                feeds=[{"kind": "rss", "url": "https://duckdb.org/feed.xml"}],
            )
        ]
    )


def _article_record(url: str = "https://duckdb.org/a", text: str = "contenido") -> ArticleRecord:
    return ArticleRecord(url=url, title="T", author=None, published_at=T_ARTICLE, summary_text=text)


def test_sync_feed_sources_registers_one_row_per_feed(db_conn):
    refs = sync_feed_sources(db_conn, _catalog_with_feed())
    assert refs == [("duckdb", refs[0][1], "https://duckdb.org/feed.xml")]


def test_sync_feed_sources_is_idempotent(db_conn):
    first = sync_feed_sources(db_conn, _catalog_with_feed())
    second = sync_feed_sources(db_conn, _catalog_with_feed())
    assert first == second


def _feed_source_id(conn) -> int:
    return sync_feed_sources(conn, _catalog_with_feed())[0][1]


def test_upsert_article_inserts_new(db_conn):
    source_id = _feed_source_id(db_conn)
    record = _article_record()

    article_id = upsert_article(
        db_conn, source_id, record, normalize_url(record.url), content_fingerprint(record.summary_text), 0.5
    )

    assert article_id is not None
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM articles")
        assert cur.fetchone()[0] == 1


def test_upsert_article_skips_duplicate_url(db_conn):
    source_id = _feed_source_id(db_conn)
    record = _article_record()
    url_norm = normalize_url(record.url)
    fp = content_fingerprint(record.summary_text)

    first = upsert_article(db_conn, source_id, record, url_norm, fp, 0.5)
    second = upsert_article(db_conn, source_id, record, url_norm, fp, 0.5)

    assert first is not None
    assert second is None


def test_upsert_mentions_links_tools_to_article(db_conn):
    source_id = _feed_source_id(db_conn)
    article_id = upsert_article(
        db_conn, source_id, _article_record(), normalize_url("https://duckdb.org/a"), "hash", 0.5
    )

    upsert_mentions(db_conn, article_id, {"duckdb", "polars"})

    with db_conn.cursor() as cur:
        cur.execute("SELECT tool_slug FROM fct_article_mention WHERE article_id = %s ORDER BY tool_slug", (article_id,))
        assert [row[0] for row in cur.fetchall()] == ["duckdb", "polars"]


def test_find_duplicate_article_matches_by_content_hash(db_conn):
    source_id = _feed_source_id(db_conn)
    text = "mismo contenido, otra url: " + "DuckDB 1.5 trae cambios en la API de extensiones. " * 2
    fp = content_fingerprint(text)
    upsert_article(db_conn, source_id, _article_record("https://a.com/1"), "https://a.com/1", fp, 0.5)

    duplicate = find_duplicate_article(db_conn, fp, text)

    assert duplicate is not None


def test_find_duplicate_article_returns_none_for_distinct_content(db_conn):
    source_id = _feed_source_id(db_conn)
    upsert_article(
        db_conn, source_id, _article_record("https://a.com/1"), "https://a.com/1",
        content_fingerprint("texto A"), 0.5,
    )

    unrelated = "texto B, sin relación"
    duplicate = find_duplicate_article(db_conn, content_fingerprint(unrelated), unrelated)

    assert duplicate is None


def test_find_duplicate_article_matches_by_content_similarity(db_conn):
    # Republicación real: mismo artículo en otro dominio, texto casi-idéntico
    # (hash exacto no matchea) pero por encima del umbral de trigramas.
    source_id = _feed_source_id(db_conn)
    original = (
        "DuckDB 1.5 rompe la API de extensiones de forma intencional y "
        "documentada en el changelog oficial del proyecto."
    )
    upsert_article(
        db_conn, source_id, _article_record("https://a.com/1", text=original), "https://a.com/1",
        content_fingerprint(original), 0.5,
    )

    near_duplicate = original + " Fuente: blog."
    duplicate = find_duplicate_article(db_conn, content_fingerprint(near_duplicate), near_duplicate)

    assert duplicate is not None


def test_record_source_failure_increments_and_degrades_after_threshold(db_conn):
    from pipeline.db import record_source_failure

    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sources (tool_slug, kind, url) VALUES ('duckdb', 'rss', 'https://x') RETURNING id"
        )
        source_id = cur.fetchone()[0]

    for _ in range(2):
        record_source_failure(db_conn, source_id)
    with db_conn.cursor() as cur:
        cur.execute("SELECT consecutive_failures, is_degraded FROM sources WHERE id = %s", (source_id,))
        failures, degraded = cur.fetchone()
    assert failures == 2
    assert degraded is False

    record_source_failure(db_conn, source_id)
    with db_conn.cursor() as cur:
        cur.execute("SELECT consecutive_failures, is_degraded FROM sources WHERE id = %s", (source_id,))
        failures, degraded = cur.fetchone()
    assert failures == 3
    assert degraded is True


def test_record_source_success_resets_failure_state_and_alert(db_conn):
    from datetime import datetime, timezone
    from pipeline.db import record_source_failure, record_source_success

    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sources (tool_slug, kind, url) VALUES ('duckdb', 'rss', 'https://x') RETURNING id"
        )
        source_id = cur.fetchone()[0]

    for _ in range(3):
        record_source_failure(db_conn, source_id)
    with db_conn.cursor() as cur:
        cur.execute("UPDATE sources SET alerted_at = now() WHERE id = %s", (source_id,))

    now = datetime(2026, 8, 26, tzinfo=timezone.utc)
    record_source_success(db_conn, source_id, now)

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT consecutive_failures, is_degraded, last_success_at, alerted_at "
            "FROM sources WHERE id = %s",
            (source_id,),
        )
        failures, degraded, last_success, alerted_at = cur.fetchone()
    assert failures == 0
    assert degraded is False
    assert last_success == now
    assert alerted_at is None


def test_migration_003_adds_alerted_at_and_tool_candidates(db_conn):
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'sources' AND column_name = 'alerted_at'"
        )
        assert cur.fetchone() is not None

        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'tool_candidates' "
            "ORDER BY column_name"
        )
        columns = {row[0] for row in cur.fetchall()}
        assert columns == {"display_name", "first_seen_at", "id", "last_seen_at", "normalized_name", "status"}

        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'tool_candidate_mentions' "
            "ORDER BY column_name"
        )
        columns = {row[0] for row in cur.fetchall()}
        assert columns == {"article_url", "candidate_id", "id"}


def test_upsert_candidate_is_idempotent_per_article(db_conn):
    from datetime import datetime, timezone
    from pipeline.db import upsert_candidate

    now = datetime(2026, 8, 26, tzinfo=timezone.utc)
    upsert_candidate(db_conn, "Fooflow", "https://a.example/1", now)
    upsert_candidate(db_conn, "fooflow", "https://a.example/1", now)  # mismo artículo, reintento

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM tool_candidate_mentions tcm "
            "JOIN tool_candidates tc ON tc.id = tcm.candidate_id "
            "WHERE tc.normalized_name = 'fooflow'"
        )
        assert cur.fetchone()[0] == 1  # no se duplica la mención del mismo artículo

    upsert_candidate(db_conn, "Fooflow", "https://a.example/2", now)  # artículo distinto, sí cuenta
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM tool_candidate_mentions tcm "
            "JOIN tool_candidates tc ON tc.id = tcm.candidate_id "
            "WHERE tc.normalized_name = 'fooflow'"
        )
        assert cur.fetchone()[0] == 2


def test_pending_candidates_over_threshold_respects_status(db_conn):
    from datetime import datetime, timezone
    from pipeline.db import pending_candidates_over_threshold, upsert_candidate

    now = datetime(2026, 8, 26, tzinfo=timezone.utc)
    upsert_candidate(db_conn, "Belowbar", "https://a.example/1", now)
    upsert_candidate(db_conn, "Overbar", "https://a.example/1", now)
    upsert_candidate(db_conn, "Overbar", "https://a.example/2", now)

    results = pending_candidates_over_threshold(db_conn, threshold=2)
    names = {row[1] for row in results}
    assert names == {"Overbar"}

    overbar_row = next(row for row in results if row[1] == "Overbar")
    assert overbar_row[2] == 2  # mention_count
    assert overbar_row[3] == "https://a.example/2"  # example_article_url: la mención más reciente


def test_mark_candidate_proposed_stops_it_from_reappearing(db_conn):
    from datetime import datetime, timezone
    from pipeline.db import mark_candidate_proposed, pending_candidates_over_threshold, upsert_candidate

    now = datetime(2026, 8, 26, tzinfo=timezone.utc)
    upsert_candidate(db_conn, "Bazstore", "https://a.example/1", now)
    upsert_candidate(db_conn, "Bazstore", "https://a.example/2", now)
    with db_conn.cursor() as cur:
        cur.execute("SELECT id FROM tool_candidates WHERE normalized_name = 'bazstore'")
        candidate_id = cur.fetchone()[0]

    mark_candidate_proposed(db_conn, candidate_id)
    upsert_candidate(db_conn, "Bazstore", "https://a.example/3", now)  # ya no debe sumar

    assert pending_candidates_over_threshold(db_conn, threshold=1) == []
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM tool_candidate_mentions WHERE candidate_id = %s", (candidate_id,))
        assert cur.fetchone()[0] == 2  # la tercera mención no se insertó, status ya no es 'pending'


def test_degraded_sources_needing_alert_and_mark_alerted(db_conn):
    from datetime import datetime, timezone
    from pipeline.db import degraded_sources_needing_alert, mark_source_alerted, record_source_failure

    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sources (tool_slug, kind, url) VALUES ('duckdb', 'rss', 'https://x') RETURNING id"
        )
        source_id = cur.fetchone()[0]

    for _ in range(3):
        record_source_failure(db_conn, source_id)

    pending = degraded_sources_needing_alert(db_conn)
    assert [row[0] for row in pending] == [source_id]

    mark_source_alerted(db_conn, source_id, datetime(2026, 8, 26, tzinfo=timezone.utc))
    assert degraded_sources_needing_alert(db_conn) == []


def test_migration_009_creates_glossary_candidate_tables(db_conn):
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'glossary_candidates' "
            "ORDER BY column_name"
        )
        columns = {row[0] for row in cur.fetchall()}
        assert columns == {"display_term", "first_seen_at", "id", "last_seen_at", "normalized_term", "status"}

        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'glossary_candidate_mentions' "
            "ORDER BY column_name"
        )
        columns = {row[0] for row in cur.fetchall()}
        assert columns == {"article_url", "candidate_id", "id"}


def test_upsert_glossary_candidate_is_idempotent_per_article(db_conn):
    from datetime import datetime, timezone
    from pipeline.db import upsert_glossary_candidate

    now = datetime(2026, 9, 8, tzinfo=timezone.utc)
    upsert_glossary_candidate(db_conn, "Circuit Breaker", "https://a.example/1", now)
    upsert_glossary_candidate(db_conn, "circuit breaker", "https://a.example/1", now)  # mismo artículo, reintento

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM glossary_candidate_mentions gcm "
            "JOIN glossary_candidates gc ON gc.id = gcm.candidate_id "
            "WHERE gc.normalized_term = 'circuit breaker'"
        )
        assert cur.fetchone()[0] == 1  # no se duplica la mención del mismo artículo

    upsert_glossary_candidate(db_conn, "Circuit Breaker", "https://a.example/2", now)  # artículo distinto, sí cuenta
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM glossary_candidate_mentions gcm "
            "JOIN glossary_candidates gc ON gc.id = gcm.candidate_id "
            "WHERE gc.normalized_term = 'circuit breaker'"
        )
        assert cur.fetchone()[0] == 2


def test_pending_glossary_candidates_over_threshold_respects_status(db_conn):
    from datetime import datetime, timezone
    from pipeline.db import pending_glossary_candidates_over_threshold, upsert_glossary_candidate

    now = datetime(2026, 9, 8, tzinfo=timezone.utc)
    upsert_glossary_candidate(db_conn, "belowbar term", "https://a.example/1", now)
    upsert_glossary_candidate(db_conn, "overbar term", "https://a.example/1", now)
    upsert_glossary_candidate(db_conn, "overbar term", "https://a.example/2", now)

    results = pending_glossary_candidates_over_threshold(db_conn, threshold=2)
    terms = {row[1] for row in results}
    assert terms == {"overbar term"}

    overbar_row = next(row for row in results if row[1] == "overbar term")
    assert overbar_row[2] == 2  # mention_count
    assert overbar_row[3] == "https://a.example/2"  # example_article_url: la mención más reciente


def test_mark_glossary_candidate_proposed_stops_it_from_reappearing(db_conn):
    from datetime import datetime, timezone
    from pipeline.db import (
        mark_glossary_candidate_proposed,
        pending_glossary_candidates_over_threshold,
        upsert_glossary_candidate,
    )

    now = datetime(2026, 9, 8, tzinfo=timezone.utc)
    upsert_glossary_candidate(db_conn, "bazstore term", "https://a.example/1", now)
    upsert_glossary_candidate(db_conn, "bazstore term", "https://a.example/2", now)
    with db_conn.cursor() as cur:
        cur.execute("SELECT id FROM glossary_candidates WHERE normalized_term = 'bazstore term'")
        candidate_id = cur.fetchone()[0]

    mark_glossary_candidate_proposed(db_conn, candidate_id)
    upsert_glossary_candidate(db_conn, "bazstore term", "https://a.example/3", now)  # ya no debe sumar

    assert pending_glossary_candidates_over_threshold(db_conn, threshold=1) == []
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM glossary_candidate_mentions WHERE candidate_id = %s", (candidate_id,))
        assert cur.fetchone()[0] == 2  # la tercera mención no se insertó, status ya no es 'pending'


def test_replace_releases_fixes_rows_saved_with_old_normalization(db_conn):
    # Con la normalización vieja, la beta quedó con la clave del final.
    upsert_releases(db_conn, [_record(version="1.12.0", raw_version="v1.12.0b1", has_breaking=True)])
    other = ReleaseRecord(**{**_record().__dict__, "tool_slug": "dagster"})
    upsert_releases(db_conn, [other])

    before, inserted = replace_releases(
        db_conn, "duckdb",
        [_record(version="1.12.0-b1", raw_version="v1.12.0b1"), _record(version="1.12.0", raw_version="v1.12.0")],
    )

    assert (before, inserted) == (1, 2)
    with db_conn.cursor() as cur:
        cur.execute("SELECT tool_slug, version, raw_version FROM fct_release ORDER BY tool_slug, version")
        assert cur.fetchall() == [
            ("dagster", "1.0.0", "1.0.0"),
            ("duckdb", "1.12.0", "v1.12.0"),
            ("duckdb", "1.12.0-b1", "v1.12.0b1"),
        ]
        cur.execute("SELECT count(*) FROM release_changes")
        assert cur.fetchone()[0] == 0  # los cambios de la fila borrada se van en cascada


def test_replace_releases_leaves_nothing_on_outer_rollback(db_conn):
    # scripts/reingestar_releases.py sin --aplicar no debe dejar nada escrito.
    # Mismo patrón que el script: transacción externa y psycopg.Rollback.
    upsert_releases(db_conn, [_record(version="1.12.0", raw_version="v1.12.0b1")])

    with db_conn.transaction():
        replace_releases(db_conn, "duckdb", [_record(version="1.12.0-b1", raw_version="v1.12.0b1")])
        raise psycopg.Rollback()

    with db_conn.cursor() as cur:
        cur.execute("SELECT version, raw_version FROM fct_release")
        assert cur.fetchall() == [("1.12.0", "v1.12.0b1")]


def test_upsert_releases_stores_every_change_of_a_release(db_conn):
    record = dataclasses.replace(
        _record(has_breaking=True),
        changes=[ExtractedChange(kind="breaking", text=f"cambio {i}") for i in range(3)],
    )

    upsert_releases(db_conn, [record])

    with db_conn.cursor() as cur:
        cur.execute("SELECT text FROM release_changes ORDER BY text")
        assert [r[0] for r in cur.fetchall()] == ["cambio 0", "cambio 1", "cambio 2"]


# ---- Un ítem que falla no deja nada a medias ni corta el resto ----

def test_upsert_releases_isolates_a_release_whose_changes_fail(db_conn):
    # Un NUL en el texto de un cambio revienta el INSERT de release_changes
    # después de insertar el release: sin transacción quedaba el release sin
    # cambios, y DO NOTHING no lo reparaba nunca.
    bad = dataclasses.replace(
        _record(version="2.0.0"), changes=[ExtractedChange(kind="breaking", text="roto\x00")],
    )

    result = upsert_releases(db_conn, [_record(version="1.0.0", has_breaking=True), bad, _record(version="3.0.0")])

    assert result == (2, 1)
    with db_conn.cursor() as cur:
        cur.execute("SELECT version FROM fct_release ORDER BY version")
        assert [r[0] for r in cur.fetchall()] == ["1.0.0", "3.0.0"]
        cur.execute("SELECT count(*) FROM release_changes")
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT source_ref, stage FROM quarantine")
        assert cur.fetchall() == [("duckdb:2.0.0", "upsert_release")]


def test_replace_releases_fails_whole_if_one_release_fails(db_conn):
    # El script de corrección no puede borrar y reinsertar a medias.
    upsert_releases(db_conn, [_record(version="1.0.0")])
    bad = dataclasses.replace(_record(version="2.0.0"), body="roto\x00")

    try:
        replace_releases(db_conn, "duckdb", [_record(version="1.0.1"), bad])
    except psycopg.DataError:
        pass
    else:
        raise AssertionError("replace_releases debió fallar")

    with db_conn.cursor() as cur:
        cur.execute("SELECT version FROM fct_release")
        assert cur.fetchall() == [("1.0.0",)]


# ---- Dedup por contenido: un texto corto no colapsa artículos distintos ----

def test_find_duplicate_article_ignores_empty_content(db_conn):
    source_id = _feed_source_id(db_conn)
    upsert_article(db_conn, source_id, _article_record("https://a.com/1", text=""), "https://a.com/1",
                   content_fingerprint(""), 0.5)

    assert find_duplicate_article(db_conn, content_fingerprint(""), "") is None


def test_find_duplicate_article_ignores_short_template_content(db_conn):
    source_id = _feed_source_id(db_conn)
    # Similitud trigram 0.96: dos releases distintos con la misma plantilla.
    first = "Polars 1.12.0 is out. Read the release notes on GitHub."
    upsert_article(db_conn, source_id, _article_record("https://a.com/1", text=first), "https://a.com/1",
                   content_fingerprint(first), 0.5)

    second = "Polars 1.12.1 is out. Read the release notes on GitHub."
    assert find_duplicate_article(db_conn, content_fingerprint(second), second) is None
