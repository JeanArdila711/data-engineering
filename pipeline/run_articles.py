"""Entrypoint de artículos: filtra, deduplica, puntúa, resume y traduce.

Separado de run.py (releases) a propósito — Fase 1 no debe arriesgarse a
regresiones por cambios de Fase 2. Comparten fetch.py y db.py.
"""

import logging
import os
import sys
import traceback
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import psycopg
import yaml
from dotenv import load_dotenv

from pipeline.config import Catalog, load_catalog
from pipeline.db import (
    apply_migrations,
    connect,
    find_duplicate_article,
    quarantine,
    record_source_failure,
    record_source_success,
    save_raw_fetch,
    sync_feed_sources,
    upsert_article,
    upsert_candidate,
    upsert_glossary_candidate,
    upsert_mentions,
)
from pipeline.dedup import content_fingerprint, normalize_url
from pipeline.discovery import extract_candidate_names, extract_glossary_term_candidates
from pipeline.entailment import compute_error_rate, sampling_rate_for, select_sample
from pipeline.glosario import Glosario, GlosarioError, load_glosario
from pipeline.llm import GeminiClient
from pipeline.mentions import detect_mentions
from pipeline.roadmap import Roadmap, RoadmapError, load_roadmap
from pipeline.scoring import score_article
from pipeline.sources.rss import fetch_articles
from pipeline.summarize import summarize_article
from pipeline.translate import translate_summary

TOP_N_FOR_SUMMARY = 15
CANDIDATE_MINING_MAX_AGE_DAYS = 3
SUMMARY_RETRY_WINDOW_DAYS = 3
MAX_CONSECUTIVE_JUDGE_FAILURES = 2

logger = logging.getLogger("de_radar.articles")


@dataclass
class RunArticlesSummary:
    feeds_processed: int = 0
    articles_inserted: int = 0
    duplicates_skipped: int = 0
    summaries_accepted: int = 0
    summaries_rejected: int = 0
    failures: int = 0


def _has_recent_release(conn: psycopg.Connection, tool_slugs: set[str], now: datetime) -> bool:
    if not tool_slugs:
        return False
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM fct_release WHERE tool_slug = ANY(%s) "
            "AND published_at > %s - interval '3 days' LIMIT 1",
            (list(tool_slugs), now),
        )
        return cur.fetchone() is not None


def _recent_entailment_error_rate(conn: psycopg.Connection, now: datetime) -> float:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT is_entailed FROM entailment_checks WHERE checked_at > %s - interval '7 days'",
            (now,),
        )
        results = [row[0] for row in cur.fetchall()]
    return compute_error_rate(results)


def _articles_to_summarize(conn: psycopg.Connection, now: datetime) -> list[int]:
    """Artículos sin ningún resumen, ingeridos dentro de la ventana de reintento.

    Resumir no puede depender de "lo insertado en esta corrida": si el LLM falla
    (cuota, JSON roto, cita que no ancla), al día siguiente el artículo ya es un
    duplicado y nunca se reintentaría. "No tiene resumen" es la condición, y la
    ventana evita reintentar para siempre lo que falla siempre.

    # ponytail: un artículo con resumen EN y sin ES (legado previo a la atomicidad)
    # no califica; se limpia a mano. Si reaparece, reanudar desde el EN.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT a.id FROM articles a "
            "WHERE a.ingested_at > %s - make_interval(days => %s) "
            "AND NOT EXISTS (SELECT 1 FROM summaries s WHERE s.article_id = a.id) "
            "ORDER BY a.relevance_score DESC, a.id DESC LIMIT %s",
            (now, SUMMARY_RETRY_WINDOW_DAYS, TOP_N_FOR_SUMMARY),
        )
        return [row[0] for row in cur.fetchall()]


def _summarize_batch(
    conn: psycopg.Connection,
    article_ids: list[int],
    tool_names_by_slug: dict[str, str],
    llm_client,
    quarantine_fn,
    summary: RunArticlesSummary,
) -> list[int]:
    """Resume y traduce cada artículo de `article_ids`. Devuelve los ids de los
    claims nuevos. Un fallo en un artículo no corta el resto."""
    new_claim_ids: list[int] = []
    for article_id in article_ids:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, summary_text FROM articles WHERE id = %s", (article_id,))
                row = cur.fetchone()
                cur.execute(
                    "SELECT tool_slug FROM fct_article_mention WHERE article_id = %s", (article_id,)
                )
                slugs = [r[0] for r in cur.fetchall()]

            class _Article:
                id = row[0]
                summary_text = row[1]

            tool_names = [tool_names_by_slug[s] for s in slugs]
            claim_ids: list[int] = []
            # Resumen EN, claims y traducción ES son todo o nada: si la traducción
            # falla, el EN no puede quedar solo, porque UNIQUE (article_id, idioma)
            # impediría reintentarlo. El rechazo por anclaje no levanta excepción:
            # su fila de cuarentena se confirma junto con la transacción.
            with conn.transaction():
                summary_id = summarize_article(_Article(), tool_names, llm_client, quarantine_fn, conn=conn)

                if summary_id is None:
                    summary.summaries_rejected += 1
                    continue

                with conn.cursor() as cur:
                    cur.execute("SELECT text FROM summaries WHERE id = %s", (summary_id,))
                    english_text = cur.fetchone()[0]
                    spanish_text = translate_summary(english_text, llm_client)
                    cur.execute(
                        "INSERT INTO summaries (article_id, idioma, text) VALUES (%s, 'es', %s)",
                        (article_id, spanish_text),
                    )
                    cur.execute("SELECT id FROM claims WHERE summary_id = %s", (summary_id,))
                    claim_ids = [r[0] for r in cur.fetchall()]
            new_claim_ids.extend(claim_ids)
        except Exception as error:
            # Un artículo con una respuesta rara del LLM (JSON mal formado, corte
            # de red, bloqueo de seguridad) no debe tumbar el resto de la corrida
            # — mismo criterio que el fetch por feed. La cuarentena se escribe
            # acá, ya fuera de la transacción revertida.
            logger.error("resumen de artículo falló | article_id=%s", article_id, exc_info=True)
            quarantine_fn(
                source_ref=f"article:{article_id}",
                stage="summarize",
                error=f"{type(error).__name__}: {error}\n{traceback.format_exc()}",
            )
            summary.failures += 1
            continue

        summary.summaries_accepted += 1
    return new_claim_ids


def run(
    conn: psycopg.Connection,
    catalog: Catalog,
    roadmap: Roadmap,
    glosario: Glosario,
    llm_client,
    ds: date,
    now: datetime,
    fetcher=fetch_articles,
    minar_glosario: bool = True,
) -> RunArticlesSummary:
    summary = RunArticlesSummary()
    feed_refs = sync_feed_sources(conn, catalog)
    tool_names_by_slug = {t.slug: t.name for t in catalog.tools}
    quarantine_fn = partial(quarantine, conn)

    scored_today: list[tuple[float, int]] = []
    known_names = [n for t in catalog.tools for n in (t.name, *t.aliases)]
    # Las herramientas del catálogo no son jerga de glosario: "Dagster" y "DuckDB"
    # abrieron issues de candidato. El slug cuenta ("Iceberg" es el slug de
    # "Apache Iceberg", cuyo alias es "apache iceberg").
    known_glossary_terms = [n.nombre for n in roadmap.nodes]
    known_glossary_terms += [n for t in catalog.tools for n in (t.name, t.slug, *t.aliases)]
    for t in glosario.terminos:
        known_glossary_terms.append(t.termino)
        base, _, resto = t.termino.partition(" (")
        if resto:
            known_glossary_terms.append(base)

    for tool_slug, source_id, url in feed_refs:
        summary.feeds_processed += 1
        try:
            payload, records = fetcher(url)
        except Exception as error:
            logger.error("fetch de feed falló | fuente=%s url=%s", tool_slug, url, exc_info=True)
            quarantine(conn, f"{tool_slug}:rss", "fetch", f"{type(error).__name__}: {error}\n{traceback.format_exc()}")
            # Un feed ilegible sí trajo respuesta: se guarda para ver qué devolvió.
            if (raw := getattr(error, "payload", None)) is not None:
                try:
                    save_raw_fetch(conn, source_id, ds, raw)
                except Exception:
                    logger.error("no se pudo guardar el raw del feed | fuente=%s", tool_slug, exc_info=True)
            record_source_failure(conn, source_id)
            summary.failures += 1
            continue

        save_raw_fetch(conn, source_id, ds, payload)
        record_source_success(conn, source_id, now)

        for record in records:
            text = f"{record.title} {record.summary_text}"
            mentions = detect_mentions(text, catalog)
            if not mentions:
                if llm_client is not None and (now - record.published_at) <= timedelta(days=CANDIDATE_MINING_MAX_AGE_DAYS):
                    try:
                        for name in extract_candidate_names(text, known_names, llm_client):
                            upsert_candidate(conn, name, normalize_url(record.url), now)
                    except Exception:
                        logger.error("extracción de candidatos falló | url=%s", record.url, exc_info=True)
                continue

            url_norm = normalize_url(record.url)
            fingerprint = content_fingerprint(record.summary_text)
            if find_duplicate_article(conn, fingerprint, record.summary_text) is not None:
                summary.duplicates_skipped += 1
                continue

            linked = _has_recent_release(conn, mentions, now)
            score = score_article(mentions, record.published_at, now, linked)

            # Artículo y menciones son todo o nada: un artículo sin menciones
            # queda fuera de los marts y find_duplicate_article lo da por visto,
            # así que nunca se repararía. Un fallo revierte solo este artículo.
            try:
                with conn.transaction():
                    article_id = upsert_article(conn, source_id, record, url_norm, fingerprint, score)
                    if article_id is not None:
                        upsert_mentions(conn, article_id, mentions)
            except Exception as error:
                logger.error("artículo falló | url=%s", record.url, exc_info=True)
                quarantine(conn, record.url, "upsert_article", f"{type(error).__name__}: {error}\n{traceback.format_exc()}")
                summary.failures += 1
                continue
            if article_id is None:
                continue

            summary.articles_inserted += 1
            scored_today.append((score, article_id))

    scored_today.sort(reverse=True)
    top_articles = scored_today[:TOP_N_FOR_SUMMARY]

    if llm_client is not None and minar_glosario:
        for _, article_id in top_articles:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT url_normalized, summary_text FROM articles WHERE id = %s", (article_id,)
                    )
                    url_normalized, text = cur.fetchone()
                for term in extract_glossary_term_candidates(text, known_glossary_terms, llm_client):
                    upsert_glossary_candidate(conn, term, url_normalized, now)
            except Exception:
                logger.error("extracción de términos de glosario falló | article_id=%s", article_id, exc_info=True)

    new_claim_ids = _summarize_batch(
        conn, _articles_to_summarize(conn, now), tool_names_by_slug, llm_client, quarantine_fn, summary,
    )

    if new_claim_ids:
        rate = sampling_rate_for(_recent_entailment_error_rate(conn, now))
        sample = select_sample(new_claim_ids, rate=rate)
        consecutive_failures = 0
        with conn.cursor() as cur:
            for claim_id in sample:
                try:
                    cur.execute("SELECT quoted_text FROM claims WHERE id = %s", (claim_id,))
                    quote = cur.fetchone()[0]
                    cur.execute("SELECT text FROM summaries WHERE id = (SELECT summary_id FROM claims WHERE id = %s)", (claim_id,))
                    summary_text = cur.fetchone()[0]
                    is_entailed = llm_client.judge_entailment(quote, summary_text)
                    cur.execute(
                        "INSERT INTO entailment_checks (claim_id, is_entailed) VALUES (%s, %s)",
                        (claim_id, is_entailed),
                    )
                    consecutive_failures = 0
                except Exception:
                    # Mismo criterio que el fetch por feed y el resumen por artículo:
                    # una falla del juez (p.ej. 429 de cuota) no debe tumbar la corrida,
                    # solo esa verificación queda sin registrar.
                    logger.error("verificación de entailment falló | claim_id=%s", claim_id, exc_info=True)
                    consecutive_failures += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_JUDGE_FAILURES:
                        # Dos seguidas = el juez no está disponible (cuota, caída), no una
                        # respuesta rara. Con los reintentos, cada claim restante costaría
                        # minutos antes de fallar igual; el muestreo es un control de
                        # calidad, no un requisito para publicar.
                        logger.warning("juez de entailment no disponible; se corta el muestreo de esta corrida")
                        break

    return summary


def main() -> int:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)

    now = datetime.now(timezone.utc)
    catalog = load_catalog(Path("catalog/tools.yaml"))

    minar_glosario = True
    try:
        roadmap = load_roadmap(Path("catalog/roadmap.yaml"), catalog)
        glosario = load_glosario(Path("catalog/glosario.yaml"), roadmap)
    except (RoadmapError, GlosarioError, yaml.YAMLError, OSError):
        logger.exception(
            "el grafo o el glosario no son válidos; minería de términos de glosario deshabilitada esta corrida"
        )
        roadmap, glosario = Roadmap(nodes=[]), Glosario(terminos=[])
        minar_glosario = False

    conn = connect(os.environ["DATABASE_URL"])
    llm_client = GeminiClient(
        api_key=os.environ["GEMINI_API_KEY"],
        summary_model=os.environ["GEMINI_MODEL_SUMMARY"],
        judge_model=os.environ["GEMINI_MODEL_JUDGE"],
    )
    try:
        apply_migrations(conn)
        summary = run(conn, catalog, roadmap, glosario, llm_client, now.date(), now, minar_glosario=minar_glosario)
    finally:
        conn.close()

    logger.info(
        "corrida de artículos terminada | feeds=%d artículos=%d duplicados=%d resúmenes_ok=%d resúmenes_rechazados=%d fallos=%d",
        summary.feeds_processed, summary.articles_inserted, summary.duplicates_skipped,
        summary.summaries_accepted, summary.summaries_rejected, summary.failures,
    )
    return 1 if summary.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
