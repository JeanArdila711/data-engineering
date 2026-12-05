"""Acceso a Postgres: conexión, migraciones y escrituras idempotentes."""

import hashlib
import logging
import traceback
from datetime import date, datetime
from pathlib import Path

import psycopg
from psycopg import sql

from pipeline.config import Catalog
from pipeline.glosario import Glosario
from pipeline.roadmap import Roadmap
from pipeline.sources.github import ReleaseRecord

logger = logging.getLogger("de_radar.db")

_MIGRATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename   TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, autocommit=True)


def apply_migrations(conn: psycopg.Connection, directory: Path = Path("migrations")) -> None:
    """Aplica las migraciones pendientes. Correrlo dos veces no cambia nada."""
    with conn.cursor() as cur:
        cur.execute(_MIGRATIONS_TABLE)
        cur.execute("SELECT filename FROM schema_migrations")
        applied = {row[0] for row in cur.fetchall()}

    for path in sorted(directory.glob("*.sql")):
        if path.name in applied:
            continue
        with conn.cursor() as cur:
            cur.execute(path.read_text())
            cur.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (path.name,))


_TRACKED_ATTRIBUTES = ("name", "category", "vendor", "repo", "homepage")


def sync_catalog(conn: psycopg.Connection, catalog: Catalog, now: datetime) -> None:
    """Sincroniza el catálogo a dim_tool como SCD Tipo 2.

    Una fila nueva solo se crea cuando cambia un atributo rastreado; correrlo
    con el catálogo sin cambios no altera la tabla. Una herramienta que sale
    del catálogo cierra su fila vigente (is_current=FALSE) sin insertar
    reemplazo — el catálogo sigue siendo la única fuente de qué existe.
    """
    with conn.cursor() as cur:
        for tool in catalog.tools:
            cur.execute(
                "SELECT name, category, vendor, repo, homepage FROM dim_tool "
                "WHERE slug = %s AND is_current",
                (tool.slug,),
            )
            current = cur.fetchone()
            incoming = tuple(getattr(tool, attr) for attr in _TRACKED_ATTRIBUTES)

            if current is not None and tuple(current) == incoming:
                continue

            if current is not None:
                cur.execute(
                    "UPDATE dim_tool SET effective_to = %s, is_current = FALSE "
                    "WHERE slug = %s AND is_current",
                    (now, tool.slug),
                )

            cur.execute(
                "INSERT INTO dim_tool "
                "(slug, name, category, vendor, repo, homepage, effective_from, is_current) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)",
                (tool.slug, *incoming, now),
            )

        cur.execute(
            "UPDATE dim_tool SET effective_to = %s, is_current = FALSE "
            "WHERE is_current AND NOT (slug = ANY(%s))",
            (now, [tool.slug for tool in catalog.tools]),
        )

        # Atributo de operación, fuera de _TRACKED_ATTRIBUTES: se actualiza en la
        # fila vigente sin abrir una versión nueva (ver migración 012).
        for tool in catalog.tools:
            cur.execute(
                "UPDATE dim_tool SET github_releases = %s WHERE slug = %s AND is_current",
                (tool.github_releases, tool.slug),
            )


def sync_sources(conn: psycopg.Connection, catalog: Catalog) -> dict[str, int]:
    """Registra una fuente github_releases por herramienta y devuelve sus ids."""
    ids: dict[str, int] = {}
    with conn.cursor() as cur:
        for tool in catalog.tools:
            if not tool.repo or not tool.github_releases:
                continue
            cur.execute(
                "INSERT INTO sources (tool_slug, kind, url) VALUES (%s, 'github_releases', %s) "
                "ON CONFLICT (tool_slug, kind, url) DO UPDATE SET url = EXCLUDED.url "
                "RETURNING id",
                (tool.slug, f"https://api.github.com/repos/{tool.repo}/releases"),
            )
            ids[tool.slug] = cur.fetchone()[0]
    return ids


def sync_roadmap(conn: psycopg.Connection, roadmap: Roadmap) -> None:
    """Sincroniza el grafo de la ruta. Reemplaza en vez de historizar.

    A diferencia de sync_catalog (SCD2), acá no hay historial que conservar:
    cuando una arista se corrige, la versión vieja estaba mal. Git ya guarda
    ese historial. Borrar los nodos que salieron del YAML arrastra aristas,
    experiencias, fuentes e implementaciones por ON DELETE CASCADE.

    También sincroniza las opciones del wizard (Fase 2), con el mismo
    criterio de reemplazo.
    """
    slugs = [node.slug for node in roadmap.nodes]

    with conn.cursor() as cur:
        niveles_vigentes = list(roadmap.niveles.keys())
        cur.execute("DELETE FROM roadmap_level WHERE NOT (nivel = ANY(%s::int[]))", (niveles_vigentes,))
        for nivel, nombre in roadmap.niveles.items():
            cur.execute(
                "INSERT INTO roadmap_level (nivel, nombre) VALUES (%s, %s) "
                "ON CONFLICT (nivel) DO UPDATE SET nombre = EXCLUDED.nombre",
                (nivel, nombre),
            )

        cur.execute("DELETE FROM roadmap_node WHERE NOT (slug = ANY(%s))", (slugs,))

        for node in roadmap.nodes:
            cur.execute(
                "INSERT INTO roadmap_node "
                "(slug, tipo, nombre, resuelve, dominado_cuando, nivel, orden_sugerido) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (slug) DO UPDATE SET "
                "tipo = EXCLUDED.tipo, nombre = EXCLUDED.nombre, "
                "resuelve = EXCLUDED.resuelve, dominado_cuando = EXCLUDED.dominado_cuando, "
                "nivel = EXCLUDED.nivel, orden_sugerido = EXCLUDED.orden_sugerido",
                (node.slug, node.tipo, node.nombre, node.resuelve,
                 node.dominado_cuando, node.nivel, node.orden_sugerido),
            )

        # Los hijos se reemplazan enteros por nodo: son listas cortas y
        # calcular el diff costaría más que reescribirlas.
        for node in roadmap.nodes:
            cur.execute("DELETE FROM roadmap_edge WHERE to_slug = %s", (node.slug,))
            for previo in node.prerequisitos:
                cur.execute(
                    "INSERT INTO roadmap_edge (from_slug, to_slug) VALUES (%s, %s)",
                    (previo, node.slug),
                )

            cur.execute("DELETE FROM roadmap_experience WHERE node_slug = %s", (node.slug,))
            if node.lo_vi_romperse is not None:
                cur.execute(
                    "INSERT INTO roadmap_experience (node_slug, texto, link) VALUES (%s, %s, %s)",
                    (node.slug, node.lo_vi_romperse.texto, node.lo_vi_romperse.link),
                )

            cur.execute("DELETE FROM roadmap_source WHERE node_slug = %s", (node.slug,))
            for fuente in node.fuentes:
                cur.execute(
                    "INSERT INTO roadmap_source (node_slug, url, por_que) VALUES (%s, %s, %s)",
                    (node.slug, fuente.url, fuente.por_que),
                )

            cur.execute("DELETE FROM roadmap_implementation WHERE node_slug = %s", (node.slug,))
            for impl in node.implementaciones:
                cur.execute(
                    "INSERT INTO roadmap_implementation "
                    "(node_slug, nombre, tool_slug, proveedor, equivalencia, nota) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (node.slug, impl.nombre, impl.tool_slug,
                     impl.proveedor, impl.equivalencia, impl.nota),
                )

            cur.execute("DELETE FROM roadmap_practice_resource WHERE node_slug = %s", (node.slug,))
            for recurso in node.practica_externa:
                cur.execute(
                    "INSERT INTO roadmap_practice_resource (node_slug, nombre, url, por_que) "
                    "VALUES (%s, %s, %s, %s)",
                    (node.slug, recurso.nombre, recurso.url, recurso.por_que),
                )

        # Las opciones del wizard. El orden del YAML es el orden de la UI:
        # no hace falta otro campo para expresarlo.
        opciones = [
            ("objetivo", o.slug, o.nombre, o.descripcion, i, o.metas)
            for i, o in enumerate(roadmap.objetivos)
        ] + [
            ("partida", p.slug, p.nombre, p.descripcion, i, p.conocidos)
            for i, p in enumerate(roadmap.puntos_de_partida)
        ]
        for kind in ("objetivo", "partida"):
            vigentes = [slug for k, slug, *_ in opciones if k == kind]
            # ::text[] explícito: `vigentes` puede ser una lista vacía (un grafo
            # sin objetivos, como en los fixtures de la Fase 1) y Postgres no
            # puede inferir el tipo de un array vacío sin ayuda.
            cur.execute(
                "DELETE FROM roadmap_wizard_option WHERE kind = %s AND NOT (slug = ANY(%s::text[]))",
                (kind, vigentes),
            )
        for kind, slug, nombre, descripcion, orden, nodos in opciones:
            cur.execute(
                "INSERT INTO roadmap_wizard_option (kind, slug, nombre, descripcion, orden) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (kind, slug) DO UPDATE SET nombre = EXCLUDED.nombre, "
                "descripcion = EXCLUDED.descripcion, orden = EXCLUDED.orden",
                (kind, slug, nombre, descripcion, orden),
            )
            cur.execute(
                "DELETE FROM roadmap_wizard_option_node WHERE kind = %s AND slug = %s",
                (kind, slug),
            )
            for node_slug in nodos:
                cur.execute(
                    "INSERT INTO roadmap_wizard_option_node (kind, slug, node_slug) VALUES (%s, %s, %s)",
                    (kind, slug, node_slug),
                )

        # Reto por objetivo (Fase 1 de Guía de Práctica). Va después del
        # bloque de arriba porque roadmap_challenge tiene una FK compuesta
        # contra roadmap_wizard_option, que recién existe una vez sincronizada.
        objetivos_vigentes = [o.slug for o in roadmap.objetivos]
        cur.execute(
            "DELETE FROM roadmap_challenge WHERE NOT (objetivo_slug = ANY(%s::text[]))",
            (objetivos_vigentes,),
        )
        for objetivo in roadmap.objetivos:
            escenario = objetivo.reto.escenario if objetivo.reto else None
            cur.execute(
                "INSERT INTO roadmap_challenge (objetivo_slug, escenario, motivo_ausencia) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (objetivo_slug) DO UPDATE SET "
                "escenario = EXCLUDED.escenario, motivo_ausencia = EXCLUDED.motivo_ausencia",
                (objetivo.slug, escenario, objetivo.reto_ausente),
            )
            cur.execute("DELETE FROM roadmap_challenge_check WHERE objetivo_slug = %s", (objetivo.slug,))
            if objetivo.reto:
                for orden, node_slug in enumerate(objetivo.reto.checklist):
                    cur.execute(
                        "INSERT INTO roadmap_challenge_check (objetivo_slug, node_slug, orden) "
                        "VALUES (%s, %s, %s)",
                        (objetivo.slug, node_slug, orden),
                    )


def save_raw_fetch(conn: psycopg.Connection, source_id: int, ds: date, payload: str) -> None:
    """Guarda el payload crudo, particionado por contenido en vez de por fecha.

    El free tier de Neon da 0.5 GB de storage; una fila diaria por fuente lo
    llenaría en meses cuando la mayoría de los días el payload no cambia. Si
    ya existe una fila con el mismo hash, solo se actualiza last_seen_ds.
    """
    content_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO raw_fetches (source_id, content_hash, first_seen_ds, last_seen_ds, payload) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (source_id, content_hash) DO UPDATE "
            "SET last_seen_ds = GREATEST(raw_fetches.last_seen_ds, EXCLUDED.last_seen_ds)",
            (source_id, content_hash, ds, ds, payload),
        )


def upsert_releases(
    conn: psycopg.Connection, records: list[ReleaseRecord], *, aislar: bool = True
) -> tuple[int, int]:
    """Inserta releases nuevos por clave natural. Devuelve (nuevos, fallidos).

    Cada release va con sus cambios en una transacción (un savepoint si ya hay
    una externa): si falla a mitad no queda el release sin cambios, que DO
    NOTHING no repararía nunca. Con `aislar`, el release que falla va a
    cuarentena y el resto sigue; sin él, la excepción sube.
    """
    inserted = failed = 0
    for record in records:
        try:
            with conn.transaction(), conn.cursor() as cur:
                inserted += _insert_release(cur, record)
        except Exception as error:
            if not aislar:
                raise
            logger.error("release falló | herramienta=%s tag=%s", record.tool_slug, record.raw_version, exc_info=True)
            quarantine(
                conn, f"{record.tool_slug}:{record.raw_version}", "upsert_release",
                f"{type(error).__name__}: {error}\n{traceback.format_exc()}",
            )
            failed += 1
    return inserted, failed


def _insert_release(cur: psycopg.Cursor, record: ReleaseRecord) -> int:
    cur.execute(
        "INSERT INTO fct_release "
        "(tool_slug, version, raw_version, published_at, source_url, has_breaking, body) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (tool_slug, version) DO NOTHING "
        "RETURNING id",
        (
            record.tool_slug,
            record.version,
            record.raw_version,
            record.published_at,
            record.source_url,
            record.has_breaking,
            record.body,
        ),
    )
    row = cur.fetchone()
    if row is None:
        return 0
    # En lote: un release de Airflow trae ~40 cambios y, uno por uno,
    # cada uno era un viaje de ida y vuelta a Neon.
    cur.executemany(
        "INSERT INTO release_changes (release_id, kind, text) VALUES (%s, %s, %s) "
        "ON CONFLICT (release_id, kind, text) DO NOTHING",
        [(row[0], change.kind, change.text) for change in record.changes],
    )
    return 1


def replace_releases(conn: psycopg.Connection, tool_slug: str, records: list[ReleaseRecord]) -> tuple[int, int]:
    """Borra los releases de una herramienta y guarda `records` en su lugar.

    Para corregir filas que `upsert_releases` nunca reescribe (DO NOTHING),
    p. ej. las guardadas con una normalización de versión vieja. Atómico:
    si algo falla no queda la herramienta sin releases ni con una parte, por
    eso no aísla por release. Devuelve (antes, después).
    """
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM fct_release WHERE tool_slug = %s", (tool_slug,))
        before = cur.rowcount
        return before, upsert_releases(conn, records, aislar=False)[0]


def sync_feed_sources(conn: psycopg.Connection, catalog: Catalog) -> list[tuple[str, int, str]]:
    """Registra una fuente 'rss' por feed declarado. Un tool puede tener varios feeds."""
    refs: list[tuple[str, int, str]] = []
    with conn.cursor() as cur:
        for tool in catalog.tools:
            for feed in tool.feeds:
                cur.execute(
                    "INSERT INTO sources (tool_slug, kind, url) VALUES (%s, %s, %s) "
                    "ON CONFLICT (tool_slug, kind, url) DO UPDATE SET url = EXCLUDED.url "
                    "RETURNING id",
                    (tool.slug, feed.kind, feed.url),
                )
                refs.append((tool.slug, cur.fetchone()[0], feed.url))
    return refs


# Un texto corto no identifica una pieza: todo artículo sin descripción tiene
# el mismo hash, y plantillas como "Polars 1.12.0 is out. Read the release
# notes on GitHub." superan 0.85 de similitud entre versiones distintas
# (decisión 13: dos coberturas distintas no son duplicados). Por debajo del
# piso solo deduplica la URL (UNIQUE url_normalized).
MIN_DEDUP_CONTENT_CHARS = 80


def find_duplicate_article(
    conn: psycopg.Connection,
    content_hash: str,
    summary_text: str,
    similarity_threshold: float = 0.85,
) -> int | None:
    """Busca una republicación literal: mismo hash exacto, o texto casi-idéntico por trigramas.

    El fallback compara `summary_text` (no la URL): el caso real de republicación
    es el mismo artículo con URLs de dominios distintos, así que el contenido es
    la señal que importa. `articles_content_trgm_idx` (migración 002) indexa esa
    columna para esta consulta. Un texto de menos de MIN_DEDUP_CONTENT_CHARS
    nunca es duplicado.
    """
    if len(" ".join(summary_text.split())) < MIN_DEDUP_CONTENT_CHARS:
        return None
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM articles WHERE content_hash = %s LIMIT 1", (content_hash,))
        row = cur.fetchone()
        if row:
            return row[0]

        cur.execute(
            "SELECT id FROM articles WHERE similarity(summary_text, %s) > %s "
            "ORDER BY similarity(summary_text, %s) DESC LIMIT 1",
            (summary_text, similarity_threshold, summary_text),
        )
        row = cur.fetchone()
        return row[0] if row else None


def upsert_article(
    conn: psycopg.Connection,
    feed_source_id: int,
    record,
    url_normalized: str,
    content_hash: str,
    score: float,
) -> int | None:
    """Inserta un artículo nuevo por url_normalized. Devuelve None si ya existía."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO articles "
            "(feed_source_id, url, url_normalized, title, author, published_at, summary_text, "
            "content_hash, relevance_score) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (url_normalized) DO NOTHING RETURNING id",
            (
                feed_source_id, record.url, url_normalized, record.title, record.author,
                record.published_at, record.summary_text, content_hash, score,
            ),
        )
        row = cur.fetchone()
        return row[0] if row else None


def upsert_mentions(conn: psycopg.Connection, article_id: int, tool_slugs: set[str]) -> None:
    with conn.cursor() as cur:
        for slug in tool_slugs:
            cur.execute(
                "INSERT INTO fct_article_mention (article_id, tool_slug) VALUES (%s, %s) "
                "ON CONFLICT (article_id, tool_slug) DO NOTHING",
                (article_id, slug),
            )


def quarantine(
    conn: psycopg.Connection,
    source_ref: str,
    stage: str,
    error: str,
    payload: str | None = None,
) -> None:
    """Aísla lo que falló validación, con contexto suficiente para depurarlo."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO quarantine (source_ref, stage, error, payload) VALUES (%s, %s, %s, %s)",
            (source_ref, stage, error, payload),
        )


DEGRADED_AFTER_FAILURES = 3


def record_source_failure(conn: psycopg.Connection, source_id: int) -> None:
    """Incrementa consecutive_failures y marca is_degraded al cruzar el umbral."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE sources SET consecutive_failures = consecutive_failures + 1, "
            "is_degraded = (consecutive_failures + 1) >= %s WHERE id = %s",
            (DEGRADED_AFTER_FAILURES, source_id),
        )


def record_source_success(conn: psycopg.Connection, source_id: int, now: datetime) -> None:
    """Resetea el contador de fallos y limpia degradación/alerta al recuperarse."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE sources SET consecutive_failures = 0, is_degraded = FALSE, "
            "last_success_at = %s, alerted_at = NULL WHERE id = %s",
            (now, source_id),
        )


# Tasa de rechazo por anclaje: el 2026-09-30 había 12 resúmenes rechazados contra
# 19 aceptados (39%) y nadie lo notó, porque la cuarentena no avisaba. Los 12 eran
# falsos rechazos (markup HTML en el documento); una tasa real de citas inventadas
# es bastante menor. El volumen real es de ~12 intentos cada 14 días, así que una
# ventana de 7 días con piso de 10 nunca habría disparado: 14 días y piso de 8.
# Calibrar si el volumen cambia.
ANCHOR_REJECTION_ALERT_RATE = 0.20
ANCHOR_REJECTION_MIN_ATTEMPTS = 8
ANCHOR_REJECTION_WINDOW_DAYS = 14


def anchor_rejection_stats(conn: psycopg.Connection, now: datetime) -> tuple[int, int]:
    """(rechazados, aceptados) por anclaje dentro de la ventana. Cada intento que
    llega a la validación termina en una fila de cuarentena o en un resumen EN."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT "
            "(SELECT count(*) FROM quarantine WHERE stage = 'anchor' "
            "  AND occurred_at > %(now)s - make_interval(days => %(days)s)), "
            "(SELECT count(*) FROM summaries WHERE idioma = 'en' "
            "  AND generated_at > %(now)s - make_interval(days => %(days)s))",
            {"now": now, "days": ANCHOR_REJECTION_WINDOW_DAYS},
        )
        rejected, accepted = cur.fetchone()
        return rejected, accepted


# Frescura por tabla: un feed que cambia de formato y devuelve 0 entradas no
# alerta mientras entren releases, ni al revés. Umbrales:
# - artículos: ~1-2 nuevos por día entre las 10 herramientas; una semana sin
#   ninguno no es una semana tranquila.
# - releases: 10 herramientas publican cada pocas semanas; dos sin ninguno es
#   un pipeline que corre en verde y no trae nada.
# Calibrar si el volumen cambia.
DATA_STALE_AFTER_DAYS = {"articles": 7, "fct_release": 14}


def newest_ingest_at(conn: psycopg.Connection, table: str) -> datetime | None:
    """Cuándo entró la última fila de `table`. None si está vacía."""
    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT max(ingested_at) FROM {}").format(sql.Identifier(table)))
        return cur.fetchone()[0]


def alert_sent_within(conn: psycopg.Connection, key: str, now: datetime, days: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM alert_state WHERE alert_key = %s AND alerted_at > %s - make_interval(days => %s)",
            (key, now, days),
        )
        return cur.fetchone() is not None


def mark_alert_sent(conn: psycopg.Connection, key: str, now: datetime) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO alert_state (alert_key, alerted_at) VALUES (%s, %s) "
            "ON CONFLICT (alert_key) DO UPDATE SET alerted_at = EXCLUDED.alerted_at",
            (key, now),
        )


CANDIDATE_THRESHOLD = 2


def upsert_candidate(conn: psycopg.Connection, name: str, article_url: str, now: datetime) -> None:
    """Registra la mención de un candidato. Idempotente: el mismo (candidato, artículo)
    nunca cuenta dos veces, sin importar cuántas veces se reprocese el artículo.
    Congelado si el candidato ya fue propuesto o descartado.
    """
    normalized = name.strip().casefold()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO tool_candidates (normalized_name, display_name, first_seen_at, last_seen_at) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (normalized_name) DO UPDATE SET last_seen_at = EXCLUDED.last_seen_at "
            "WHERE tool_candidates.status = 'pending' "
            "RETURNING id",
            (normalized, name.strip(), now, now),
        )
        row = cur.fetchone()
        if row is None:
            # Ya existe y no está en 'pending' (proposed/dismissed): no se registra la mención.
            return
        candidate_id = row[0]

        cur.execute(
            "INSERT INTO tool_candidate_mentions (candidate_id, article_url) VALUES (%s, %s) "
            "ON CONFLICT (candidate_id, article_url) DO NOTHING",
            (candidate_id, article_url),
        )


def pending_candidates_over_threshold(
    conn: psycopg.Connection, threshold: int = CANDIDATE_THRESHOLD
) -> list[tuple[int, str, int, str]]:
    """Devuelve (id, display_name, mention_count, example_article_url) listos para alertar.
    mention_count y example_article_url se calculan por join, nunca se guardan como
    columna propia — evita que un contador desincronizado mienta sobre el conteo real.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT tc.id, tc.display_name, count(tcm.id), "
            "(array_agg(tcm.article_url ORDER BY tcm.id DESC))[1] "
            "FROM tool_candidates tc "
            "JOIN tool_candidate_mentions tcm ON tcm.candidate_id = tc.id "
            "WHERE tc.status = 'pending' "
            "GROUP BY tc.id, tc.display_name "
            "HAVING count(tcm.id) >= %s",
            (threshold,),
        )
        return cur.fetchall()


def mark_candidate_proposed(conn: psycopg.Connection, candidate_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE tool_candidates SET status = 'proposed' WHERE id = %s", (candidate_id,))


def upsert_glossary_candidate(conn: psycopg.Connection, term: str, article_url: str, now: datetime) -> None:
    """Registra la mención de un término candidato al glosario. Idempotente:
    el mismo (candidato, artículo) nunca cuenta dos veces, sin importar
    cuántas veces se reprocese el artículo. Congelado si el candidato ya fue
    propuesto o descartado.
    """
    normalized = term.strip().casefold()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO glossary_candidates (normalized_term, display_term, first_seen_at, last_seen_at) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (normalized_term) DO UPDATE SET last_seen_at = EXCLUDED.last_seen_at "
            "WHERE glossary_candidates.status = 'pending' "
            "RETURNING id",
            (normalized, term.strip(), now, now),
        )
        row = cur.fetchone()
        if row is None:
            # Ya existe y no está en 'pending' (proposed/dismissed): no se registra la mención.
            return
        candidate_id = row[0]

        cur.execute(
            "INSERT INTO glossary_candidate_mentions (candidate_id, article_url) VALUES (%s, %s) "
            "ON CONFLICT (candidate_id, article_url) DO NOTHING",
            (candidate_id, article_url),
        )


def pending_glossary_candidates_over_threshold(
    conn: psycopg.Connection, threshold: int = CANDIDATE_THRESHOLD
) -> list[tuple[int, str, int, str]]:
    """Devuelve (id, display_term, mention_count, example_article_url) listos para alertar.
    mention_count y example_article_url se calculan por join, nunca se guardan como
    columna propia — evita que un contador desincronizado mienta sobre el conteo real.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT gc.id, gc.display_term, count(gcm.id), "
            "(array_agg(gcm.article_url ORDER BY gcm.id DESC))[1] "
            "FROM glossary_candidates gc "
            "JOIN glossary_candidate_mentions gcm ON gcm.candidate_id = gc.id "
            "WHERE gc.status = 'pending' "
            "GROUP BY gc.id, gc.display_term "
            "HAVING count(gcm.id) >= %s",
            (threshold,),
        )
        return cur.fetchall()


def mark_glossary_candidate_proposed(conn: psycopg.Connection, candidate_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE glossary_candidates SET status = 'proposed' WHERE id = %s", (candidate_id,))


def degraded_sources_needing_alert(conn: psycopg.Connection) -> list[tuple[int, str, str]]:
    """Devuelve (id, tool_slug, kind) de fuentes degradadas sin alertar todavía."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, tool_slug, kind FROM sources WHERE is_degraded AND alerted_at IS NULL")
        return cur.fetchall()


def mark_source_alerted(conn: psycopg.Connection, source_id: int, now: datetime) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE sources SET alerted_at = %s WHERE id = %s", (now, source_id))


def sync_glosario(conn: psycopg.Connection, glosario: Glosario) -> None:
    """Sincroniza el glosario granular. Mismo patrón borrar-y-reinsertar que
    sync_roadmap: git ya guarda el historial de ediciones al YAML."""
    slugs = [t.slug for t in glosario.terminos]

    with conn.cursor() as cur:
        cur.execute("DELETE FROM glossary_term WHERE NOT (slug = ANY(%s::text[]))", (slugs,))

        for term in glosario.terminos:
            cur.execute(
                "INSERT INTO glossary_term "
                "(slug, termino, definicion, nivel, nodo_relacionado, uso_texto, uso_link) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (slug) DO UPDATE SET "
                "termino = EXCLUDED.termino, definicion = EXCLUDED.definicion, "
                "nivel = EXCLUDED.nivel, nodo_relacionado = EXCLUDED.nodo_relacionado, "
                "uso_texto = EXCLUDED.uso_texto, uso_link = EXCLUDED.uso_link",
                (term.slug, term.termino, term.definicion, term.nivel,
                 term.nodo_relacionado, term.uso_texto, term.uso_link),
            )

            cur.execute("DELETE FROM glossary_source WHERE term_slug = %s", (term.slug,))
            # Una URL repetida en el YAML conserva la primera: UNIQUE (term_slug, url).
            for fuente in term.fuentes:
                cur.execute(
                    "INSERT INTO glossary_source (term_slug, url, por_que) VALUES (%s, %s, %s) "
                    "ON CONFLICT (term_slug, url) DO NOTHING",
                    (term.slug, fuente.url, fuente.por_que),
                )
                if cur.rowcount == 0:
                    logger.warning("URL repetida en el glosario, se ignora | term=%s url=%s", term.slug, fuente.url)
