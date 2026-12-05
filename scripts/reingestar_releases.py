"""Borra y vuelve a ingerir los releases de algunas herramientas.

Corrige filas guardadas con una normalización vieja (p. ej. una beta que ocupó
la clave del release final): `upsert_releases` hace DO NOTHING, así que una
corrida normal nunca las reescribe. Todo va en una transacción. Sin --aplicar
hace rollback y solo muestra los conteos.

    GH_API_TOKEN=$(gh auth token) uv run --no-sync python -m scripts.reingestar_releases dbt-core dagster
    GH_API_TOKEN=$(gh auth token) uv run --no-sync python -m scripts.reingestar_releases dbt-core dagster --aplicar

Después correr dbt y revalidar el sitio (o esperar al cron).
"""

import argparse
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from pipeline.config import load_catalog
from pipeline.db import replace_releases
from pipeline.sources.github import fetch_releases


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("slugs", nargs="+")
    parser.add_argument("--aplicar", action="store_true", help="commit; sin esto hace rollback")
    args = parser.parse_args()

    load_dotenv()
    tools = {t.slug: t for t in load_catalog(Path("catalog/tools.yaml")).tools}
    unknown = set(args.slugs) - tools.keys()
    if unknown:
        parser.error(f"slugs fuera del catálogo: {', '.join(sorted(unknown))}")

    # Fetch antes de abrir la transacción: un fallo de red no deja nada a medias.
    token = os.environ["GH_API_TOKEN"]
    fetched = {slug: fetch_releases(tools[slug], token)[1] for slug in args.slugs}

    # Una sola transacción externa: las de replace_releases quedan como
    # savepoints. Ojo: sin ella, cada conn.transaction() hace su propio COMMIT
    # y un rollback posterior no deshace nada.
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        with conn.transaction():
            for slug, records in fetched.items():
                before, after = replace_releases(conn, slug, records)
                print(f"{slug}: {before} filas antes, {after} después")
            if not args.aplicar:
                print("en seco: rollback (usar --aplicar para guardar)")
                raise psycopg.Rollback()
        if args.aplicar:
            print("aplicado")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
