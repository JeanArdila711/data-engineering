"""Envía alertas del pipeline como issues de GitHub: fuentes degradadas y
candidatos de descubrimiento que cruzaron el umbral (decisión 14).

Paso propio de GitHub Actions, separado de la ingesta: un fallo acá nunca
debe tumbar `run.py` ni `run_articles.py`. Usa GITHUB_TOKEN (el que Actions
inyecta con permiso sobre ESTE repo), no GH_API_TOKEN — ese es para leer
releases de repos externos (pipeline/sources/github.py), un scope distinto.
"""

import logging
import os
import sys
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

from pipeline.db import (
    ANCHOR_REJECTION_ALERT_RATE,
    ANCHOR_REJECTION_MIN_ATTEMPTS,
    ANCHOR_REJECTION_WINDOW_DAYS,
    DATA_STALE_AFTER_DAYS,
    DEGRADED_AFTER_FAILURES,
    alert_sent_within,
    anchor_rejection_stats,
    connect,
    mark_alert_sent,
    newest_ingest_at,
    degraded_sources_needing_alert,
    mark_candidate_proposed,
    mark_glossary_candidate_proposed,
    mark_source_alerted,
    pending_candidates_over_threshold,
    pending_glossary_candidates_over_threshold,
)

logger = logging.getLogger("de_radar.alerts")


def _open_issue(repo: str, token: str, title: str, body: str, labels: list[str]) -> None:
    # Sin retry/backoff a propósito: crear un issue NO es idempotente (dos POSTs
    # exitosos crean dos issues), y acá no hay forma de distinguir "se perdió la
    # respuesta pero el issue sí se creó" de "el request nunca llegó". Reintentar
    # a ciegas arriesga duplicar el issue, que es peor que un fallo visible. Si
    # falla, el paso de CI queda en rojo (visible, no silencioso) y el estado en
    # DB (alerted_at / status) no se marca, así que la próxima corrida lo reintenta
    # solo — igual que decisión 15 acepta que el pipeline siga si el LLM está caído.
    response = httpx.post(
        f"https://api.github.com/repos/{repo}/issues",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        json={"title": title, "body": body, "labels": labels},
        timeout=30.0,
    )
    response.raise_for_status()


def send_source_alerts(conn, repo: str, token: str, now: datetime, opener=_open_issue) -> int:
    """Abre un issue por fuente degradada sin alertar. Devuelve cuántos abrió."""
    sent = 0
    for source_id, tool_slug, kind in degraded_sources_needing_alert(conn):
        opener(
            repo, token,
            title=f"Fuente degradada: {tool_slug} ({kind})",
            body=f"La fuente `{tool_slug}:{kind}` lleva {DEGRADED_AFTER_FAILURES} o más corridas fallando seguidas.",
            labels=["source-health"],
        )
        mark_source_alerted(conn, source_id, now)
        sent += 1
    return sent


def send_candidate_alerts(conn, repo: str, token: str, opener=_open_issue) -> int:
    """Abre un issue por candidato que cruzó el umbral. Devuelve cuántos abrió."""
    sent = 0
    for candidate_id, name, mentions, url in pending_candidates_over_threshold(conn):
        opener(
            repo, token,
            title=f"Candidato de catálogo: {name}",
            body=(
                f"`{name}` apareció mencionado en {mentions} artículos sin estar en el catálogo.\n\n"
                f"Ejemplo: {url}\n\nSi aplica, agregalo a `catalog/tools.yaml`."
            ),
            labels=["catalog-candidate"],
        )
        mark_candidate_proposed(conn, candidate_id)
        sent += 1
    return sent


def send_glossary_candidate_alerts(conn, repo: str, token: str, opener=_open_issue) -> int:
    """Abre un issue por término candidato al glosario que cruzó el umbral. Devuelve cuántos abrió."""
    sent = 0
    for candidate_id, term, mentions, url in pending_glossary_candidates_over_threshold(conn):
        opener(
            repo, token,
            title=f"Candidato de glosario: {term}",
            body=(
                f"`{term}` apareció mencionado en {mentions} artículos y todavía no está en el glosario.\n\n"
                f"Ejemplo: {url}\n\nSi pasa la regla de curación (evidencia de uso real + fuente primaria), "
                f"agregalo a `catalog/glosario.yaml`."
            ),
            labels=["glossary-candidate"],
        )
        mark_glossary_candidate_proposed(conn, candidate_id)
        sent += 1
    return sent


ANCHOR_ALERT_KEY = "anchor-rejection-rate"


def send_anchor_rejection_alert(conn, repo: str, token: str, now: datetime, opener=_open_issue) -> int:
    """Abre un issue si la tasa de rechazo por anclaje de la ventana es anormal.
    Como mucho uno por ventana mientras la tasa siga alta. Devuelve 1 si abrió."""
    rejected, accepted = anchor_rejection_stats(conn, now)
    attempts = rejected + accepted
    if attempts < ANCHOR_REJECTION_MIN_ATTEMPTS:
        return 0
    rate = rejected / attempts
    if rate <= ANCHOR_REJECTION_ALERT_RATE:
        return 0
    if alert_sent_within(conn, ANCHOR_ALERT_KEY, now, ANCHOR_REJECTION_WINDOW_DAYS):
        return 0
    opener(
        repo, token,
        title=f"Anclaje: {rate:.0%} de los resúmenes rechazados (últimos {ANCHOR_REJECTION_WINDOW_DAYS} días)",
        body=(
            f"{rejected} de {attempts} intentos de resumen fueron rechazados por el validador de anclaje "
            f"(umbral {ANCHOR_REJECTION_ALERT_RATE:.0%}). Suele ser el documento y no el LLM: markup, "
            "entidades o un feed que cambió de formato.\n\n"
            "Ver `quarantine` con `stage = 'anchor'`: `error` trae la cita y `payload` el resumen descartado."
        ),
        labels=["anchor-rejection"],
    )
    mark_alert_sent(conn, ANCHOR_ALERT_KEY, now)
    return 1


STALENESS_ALERT_KEY = "data-staleness"
_STALENESS_NOMBRE = {"articles": "artículos", "fct_release": "releases"}


def send_staleness_alert(conn, repo: str, token: str, now: datetime, opener=_open_issue) -> int:
    """Abre un issue por tabla (releases, artículos) en la que no entró nada en
    su umbral de DATA_STALE_AFTER_DAYS. Cada tabla tiene su ventana en
    alert_state: como mucho uno por tabla y ventana. Una tabla vacía no alerta.
    Devuelve cuántos abrió."""
    opened = 0
    for table, stale_after in DATA_STALE_AFTER_DAYS.items():
        newest = newest_ingest_at(conn, table)
        if newest is None:
            continue
        age_days = (now - newest).days
        key = f"{STALENESS_ALERT_KEY}:{table}"
        if age_days < stale_after or alert_sent_within(conn, key, now, stale_after):
            continue
        nombre = _STALENESS_NOMBRE[table]
        opener(
            repo, token,
            title=f"Sin {nombre} nuevos hace {age_days} días",
            body=(
                f"No entró ningún registro en `{table}` en {age_days} días (umbral {stale_after}). "
                "El pipeline corre en verde, así que no es un fallo ruidoso: revisá si alguna fuente cambió de "
                f"formato o dejó de publicar (`sources.last_success_at` y las filas nuevas de `{table}`)."
            ),
            labels=["data-staleness"],
        )
        mark_alert_sent(conn, key, now)
        opened += 1
    return opened


def main() -> int:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)

    now = datetime.now(timezone.utc)
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GITHUB_TOKEN"]
    conn = connect(os.environ["DATABASE_URL"])
    try:
        sources_alerted = send_source_alerts(conn, repo, token, now)
        candidates_alerted = send_candidate_alerts(conn, repo, token)
        glossary_candidates_alerted = send_glossary_candidate_alerts(conn, repo, token)
        anchor_alerted = send_anchor_rejection_alert(conn, repo, token, now)
        stale_alerted = send_staleness_alert(conn, repo, token, now)
    finally:
        conn.close()

    logger.info(
        "alertas enviadas | fuentes=%d candidatos=%d candidatos_glosario=%d anclaje=%d frescura=%d",
        sources_alerted, candidates_alerted, glossary_candidates_alerted, anchor_alerted, stale_alerted,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
