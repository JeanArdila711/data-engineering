import pytest

from pipeline.versions import normalize_version


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("v3.1.0", "3.1.0"),
        ("3.1.0", "3.1.0"),
        ("3.1", "3.1.0"),
        ("3", "3.0.0"),
        ("V2.10.4", "2.10.4"),
        ("release-1.2.3", "1.2.3"),
        ("  1.2.3  ", "1.2.3"),
        ("1.2.3-rc1", "1.2.3-rc1"),
        ("v1.2.3-beta.2", "1.2.3-beta.2"),
        ("airflow-2.9.1", "2.9.1"),
        # PEP 440: el prerelease va pegado al número, sin "-" (dbt, airflow, dagster).
        ("v1.12.0b1", "1.12.0-b1"),
        ("v1.12.0rc2", "1.12.0-rc2"),
        ("v1.10.0a1", "1.10.0-a1"),
        ("3.1.0rc1", "3.1.0-rc1"),
        ("1.9.0.pre0", "1.9.0-pre0"),
        ("1.0.0.post1", "1.0.0-post1"),
        ("v1.12.0.dev0", "1.12.0-dev0"),
        ("1.0.0RC1", "1.0.0-rc1"),
        # Palabras que empiezan como un sufijo PEP 440 pero no lo son.
        ("1.2.3.backport", "1.2.3"),
        ("v2.0.0abc", "2.0.0"),
    ],
)
def test_normalize_version_canonicalizes(raw: str, expected: str):
    assert normalize_version(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "nightly", "latest", "sin-numeros"])
def test_normalize_version_returns_none_when_unparseable(raw: str):
    assert normalize_version(raw) is None


def test_normalize_version_collapses_equivalent_forms():
    assert normalize_version("v3.1") == normalize_version("3.1.0")


def test_normalize_version_keeps_prerelease_apart_from_final():
    # Si la beta y el final normalizan igual, el final choca con la clave
    # UNIQUE(tool_slug, version) y se descarta: el changelog pierde el release.
    assert normalize_version("v1.13.0b1") != normalize_version("v1.13.0")
    assert normalize_version("1.11.0rc1") != normalize_version("1.11.0rc2")
