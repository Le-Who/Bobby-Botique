"""Contracts for reproducible project dependency metadata."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
LOCKFILE = ROOT / "uv.lock"
PYTEST_INI = ROOT / "pytest.ini"

EXPECTED_PRODUCTION = {
    "openai",
    "anyio",
    "asyncpg",
    "cachetools",
    "cryptography",
    "ephem",
    "geonamescache",
    "google-genai",
    "httpx",
    "httpx2",
    "hypercorn",
    "pillow",
    "psutil",
    "pydantic",
    "pypdf",
    "python-docx",
    "python-telegram-bot",
    "quart",
    "redis",
    "structlog",
    "tenacity",
    "tzdata",
    "uvloop",
    "werkzeug",
}

EXPECTED_DEV = {
    "itsdangerous",
    "jinja2",
    "mypy",
    "packaging",
    "pip-audit",
    "pre-commit",
    "pygments",
    "pytest",
    "pytest-asyncio",
    "pytest-timeout",
    "pytest-xdist",
    "python-dotenv",
    "pyyaml",
    "ruff",
    "ty",
}


def _metadata() -> dict[str, object]:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def _names(requirements: list[str]) -> list[str]:
    return [canonicalize_name(Requirement(item).name) for item in requirements]


def test_pyproject_is_the_single_dependency_manifest() -> None:
    metadata = _metadata()
    project = metadata["project"]
    dependency_groups = metadata["dependency-groups"]

    assert project["requires-python"] == ">=3.14,<3.15"
    assert set(_names(project["dependencies"])) == EXPECTED_PRODUCTION
    assert set(_names(dependency_groups["dev"])) == EXPECTED_DEV
    assert not (ROOT / "requirements.txt").exists()
    assert not (ROOT / "requirements-dev.txt").exists()


def test_direct_dependency_names_are_unique_across_scopes() -> None:
    metadata = _metadata()
    production = _names(metadata["project"]["dependencies"])
    development = _names(metadata["dependency-groups"]["dev"])

    assert len(production) == len(set(production))
    assert len(development) == len(set(development))
    assert set(production).isdisjoint(development)


def test_direct_dependency_names_are_canonical_for_dependabot_replacement() -> None:
    metadata = _metadata()
    requirements = metadata["project"]["dependencies"] + metadata["dependency-groups"]["dev"]

    for item in requirements:
        name = Requirement(item).name
        assert name == canonicalize_name(name), f"Dependabot cannot reliably replace {name!r} in pyproject.toml"


def test_core_dependencies_use_the_validated_major_ranges() -> None:
    metadata = _metadata()
    requirements = {Requirement(item).name: Requirement(item) for item in metadata["project"]["dependencies"]}

    google_range = requirements["google-genai"].specifier
    structlog_range = requirements["structlog"].specifier
    pdf_range = requirements["pypdf"].specifier
    assert Version("7.1.1") not in pdf_range
    assert Version("7.2.0") in pdf_range
    assert Version("8.0.0") not in pdf_range
    assert Version("3.6.1") in google_range
    assert Version("3.7.0") in google_range
    assert Version("3.6.0") not in google_range
    assert Version("4.0.0") not in google_range
    openai_range = requirements["openai"].specifier
    assert Version("3.59.0") in openai_range
    assert Version("3.60.0") in openai_range
    assert Version("3.58.0") not in openai_range
    assert Version("4.0.0") not in openai_range
    assert Version("26.1.0") in structlog_range
    assert Version("26.0.99") not in structlog_range
    assert Version("27.0.0") not in structlog_range
    assert "rich" not in {canonicalize_name(name) for name in requirements}


def test_uv_and_frontier_policy_are_explicit() -> None:
    metadata = _metadata()

    assert metadata["tool"]["uv"]["package"] is False
    assert SpecifierSet(metadata["tool"]["uv"]["required-version"]) == SpecifierSet(">=0.13.5")
    assert metadata["tool"]["dependency-frontier"] == {
        "python-version": "3.14",
        "production-platform": "x86_64-manylinux_2_28",
        "resolution-platforms": ["x86_64-manylinux_2_28", "x86_64-pc-windows-msvc"],
        "cooldown-days": 7,
        "allowed-source-builds": [],
        "license-denylist": [],
    }


def test_uv_lock_contains_a_real_dependency_graph() -> None:
    lock = tomllib.loads(LOCKFILE.read_text(encoding="utf-8"))
    packages = lock.get("package", [])
    locked_names = {canonicalize_name(package["name"]) for package in packages}

    assert len(packages) > len(EXPECTED_PRODUCTION)
    assert EXPECTED_PRODUCTION - {"uvloop"} <= locked_names


def test_pytest_collection_is_confined_to_repository_tests() -> None:
    pytest_config = PYTEST_INI.read_text(encoding="utf-8")

    assert "testpaths = tests" in pytest_config
