"""Exercise offline fixture admission and compare accepted names to the pinned asyncpg parser."""

import ipaddress
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import dotenv
import pytest
from asyncpg import connect_utils

from tests import database_safety as safety
from tests.integration.contracts.conftest import contract_database_url


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch, tmp_path):
    for name in ("GITHUB_ACTIONS", "GEMAIBOT_TEST_DATABASE_IS_EPHEMERAL", "PGSERVICE", "PGPORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PGSERVICEFILE", str(tmp_path / "no-service"))
    monkeypatch.setenv("PGPASSFILE", str(tmp_path / "no-pass"))


@pytest.mark.parametrize(
    ("url", "pgport", "name", "expected_port"),
    [
        ("postgres://fixture.invalid/sample", None, "sample", 5432),
        ("postgresql://user%40fixture:p%3Aword@Fixture.Invalid./MiX", "5406", "MiX", 5406),
        ("postgresql://127.0.0.1:5407/test%5Fcase", "5406", "test_case", 5407),
        ("postgresql://[::1]/%D0%A2%D0%B5%D1%81%D1%82%20A?sslmode=disable", None, "Тест A", 5432),
        ("postgres://[2001:0db8::0001]:5434/test%2520", None, "test%20", 5434),
        ("postgresql://db.invalid/db%3F%23;v?sslmode=require", None, "db?#;v", 5432),
        ("postgresql://127.0.0.1/" + "a" * 63, None, "a" * 63, 5432),
    ],
)
def test_supported_targets_match_offline_driver(monkeypatch, tmp_path, url, pgport, name, expected_port):
    if pgport:
        monkeypatch.setenv("PGPORT", pgport)
    addrs, params = connect_utils._parse_connect_dsn_and_args(
        dsn=url,
        host=None,
        port=None,
        user="fixture",
        password="fixture",
        database=None,
        ssl=False,
        service=None,
        servicefile=tmp_path / "no-service",
        passfile=tmp_path / "no-pass",
        direct_tls=None,
        server_settings=None,
        target_session_attrs=None,
        krbsrvname=None,
        gsslib=None,
    )
    [[host, port]] = addrs
    try:
        canonical_host = str(ipaddress.ip_address(host))
    except ValueError:
        canonical_host = host.lower().rstrip(".")
    assert (params.database, port) == (name, expected_port)
    assert safety.database_identity(url) == (canonical_host, port, params.database)


@pytest.mark.parametrize(
    "bad",
    [
        " ",
        "db_only",
        "postgresql:///sample",
        "postgresql://db.invalid",
        "postgresql://db.invalid/",
        "postgresql://one.invalid,two.invalid/sample",
        "postgresql://[::1/sample",
        "postgresql://db.invalid:65536/test",
        "postgresql://db.invalid/%",
        "postgresql://db.invalid/%FF",
        "postgresql://db.invalid/t%00",
        "postgresql://db.invalid/a%2Fb",
        "postgresql://db.invalid/a%22b",
        "postgresql://db.invalid/" + "é" * 32,
        "postgresql://db.invalid/db?service=fixture",
        "postgresql://db.invalid/db?dbname=sample",
        "postgresql://db.invalid/db#note",
        "https://db.invalid/sample",
        "postgresql://%2Fsocket/sample",
        "postgresql://a@b@db.invalid/sample",
        "postgresql://db.invalid:0/sample",
    ],
)
def test_unrecognized_configured_target_refused_on_either_side(bad):
    valid = "postgresql://fixture.invalid/disposable"
    assert safety.database_target_is_forbidden(bad, None)
    assert safety.database_target_is_forbidden(valid, bad)
    assert not safety.database_target_is_forbidden(None, bad)


@pytest.mark.parametrize("port", ["0", "not-a-port", "5001,5002", "65536"])
def test_ambiguous_ambient_port_refused_before_driver(monkeypatch, port):
    monkeypatch.setenv("PGPORT", port)
    for authority in ("fixture.invalid", "fixture.invalid:5432"):
        assert safety.database_target_is_forbidden(f"postgresql://{authority}/disposable", None)


def test_distinct_names_not_aliases_are_isolation():
    production = "postgresql://one.invalid:5403/sample_name"
    for candidate in (
        "postgresql://one.invalid:5403/sample%5Fname",
        "postgresql://other@two.invalid:5404/sample_name",
        "postgresql://localhost/sample_name",
    ):
        assert safety.database_target_is_forbidden(candidate, production)
    for distinct in ("sample_Name", "sample%255Fname"):
        assert not safety.database_target_is_forbidden(f"postgresql://two.invalid/{distinct}", production)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_ci_exception_identical_literal_local_target_and_two_flags(monkeypatch, host):
    url = f"postgresql://{host}/fixture"
    same = f"postgresql://other@{host}:5432/fixture"
    for ci in ("true", "false"):
        for ephemeral in ("true", "false"):
            monkeypatch.setenv("GITHUB_ACTIONS", ci)
            monkeypatch.setenv("GEMAIBOT_TEST_DATABASE_IS_EPHEMERAL", ephemeral)
            assert safety.database_target_is_forbidden(url, same) is not (ci == ephemeral == "true")


@pytest.mark.parametrize(
    ("test", "production"),
    [
        ("localhost:5432/db", "127.0.0.1:5432/db"),
        ("localhost:5403/db", "localhost:5404/db"),
        ("localhost./db", "localhost/db"),
        ("[::ffff:127.0.0.1]/db", "127.0.0.1/db"),
        ("[0:0:0:0:0:0:0:1]/db", "[::1]/db"),
        ("localhost/%64b", "localhost/db"),
        ("localhost/db", "fixture.invalid/db"),
        ("one.invalid/db", "two.invalid/db"),
    ],
)
def test_ci_exception_does_not_cover_aliases(monkeypatch, test, production):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GEMAIBOT_TEST_DATABASE_IS_EPHEMERAL", "true")
    assert safety.database_target_is_forbidden("postgresql://" + test, "postgresql://" + production)


@pytest.mark.parametrize("suite", ["e2e", "integration"])
def test_suite_refuses_in_collection_without_connection_or_uri_disclosure(monkeypatch, suite):
    marker = "credential-marker"
    monkeypatch.setenv("TEST_DATABASE_URL", f"postgresql://fixture:{marker}@alias.invalid/target")
    monkeypatch.setenv("GEMAIBOT_TEST_ORIGINAL_DATABASE_URL", "postgresql://source.invalid/target")
    monkeypatch.setattr(dotenv, "dotenv_values", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(asyncpg, "connect", lambda *_a, **_kw: pytest.fail("connection invoked"))
    monkeypatch.setattr(asyncpg, "create_pool", lambda *_a, **_kw: pytest.fail("pool invoked"))
    with pytest.raises(RuntimeError) as error:
        runpy.run_path(str(Path(safety.__file__).parent / suite / "conftest.py"))
    assert marker not in str(error.value)
    assert ".invalid" not in str(error.value)


async def test_clone_uses_decoded_template_and_drops_only_its_generated_name(monkeypatch):
    monkeypatch.setenv("GEMAIBOT_TEST_DATABASE_IS_EPHEMERAL", "true")
    admin = SimpleNamespace(execute=AsyncMock(), close=AsyncMock())
    connect = AsyncMock(return_value=admin)
    monkeypatch.setattr(asyncpg, "connect", connect)
    urls = contract_database_url.__wrapped__("postgresql://localhost:5436/Team%20Test?sslmode=disable")
    clone = await anext(urls)
    await urls.aclose()
    name = clone.split("/")[-1].split("?")[0]
    assert name.startswith("gemaibot_test_contract_") and len(name.removeprefix("gemaibot_test_contract_")) == 32
    assert clone == f"postgresql://localhost:5436/{name}?sslmode=disable"
    assert [call.args for call in admin.execute.await_args_list] == [
        (f'CREATE DATABASE "{name}" TEMPLATE "Team Test"',),
        (f'DROP DATABASE "{name}" WITH (FORCE)',),
    ]
    connect.assert_awaited_once_with("postgresql://localhost:5436/postgres?sslmode=disable", statement_cache_size=0)
    admin.close.assert_awaited_once()


@pytest.mark.parametrize("url", ["postgresql://fixture.invalid/db", "postgresql://localhost/%22blocked"])
async def test_clone_refuses_unknown_or_unsafe_template_before_connect(monkeypatch, url):
    monkeypatch.setenv("GEMAIBOT_TEST_DATABASE_IS_EPHEMERAL", "true")
    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    with pytest.raises(pytest.fail.Exception):
        await anext(contract_database_url.__wrapped__(url))
    connect.assert_not_called()
