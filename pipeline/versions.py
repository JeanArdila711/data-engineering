"""Normalización de versiones a semver canónico.

Las fuentes escriben la misma versión de muchas formas. Sin esta
normalización, la clave natural (herramienta, versión) no deduplica nada.
"""

import re

_VERSION_RE = re.compile(
    r"(?P<major>\d+)"
    r"(?:\.(?P<minor>\d+))?"
    r"(?:\.(?P<patch>\d+))?"
    r"(?:[-+](?P<pre>[0-9A-Za-z][0-9A-Za-z.-]*)"
    # PEP 440 pega el sufijo al número (1.12.0b1, 3.1.0rc1, 1.9.0.pre0). Sin
    # esta rama, la beta normaliza igual que el final y le roba la clave.
    # Exige el número del sufijo para no tomar palabras como "backport".
    r"|\.?(?P<pep>(?:alpha|beta|rc|pre|dev|post|a|b)\d+)(?![A-Za-z]))?",
    re.IGNORECASE,
)


def normalize_version(raw: str) -> str | None:
    """Devuelve la versión como MAJOR.MINOR.PATCH[-PRERELEASE], o None."""
    if not raw or not raw.strip():
        return None

    match = _VERSION_RE.search(raw.strip())
    if not match:
        return None

    major = match.group("major")
    minor = match.group("minor") or "0"
    patch = match.group("patch") or "0"
    pep = match.group("pep")
    pre = match.group("pre") or (pep.lower() if pep else None)

    version = f"{major}.{minor}.{patch}"
    return f"{version}-{pre}" if pre else version
