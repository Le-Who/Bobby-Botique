"""Offline identity guard for explicitly named single-host PostgreSQL test databases."""

from __future__ import annotations

import ipaddress
import os
import re
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

_LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


class DatabaseTarget(NamedTuple):
    host: str
    port: int
    database: str

    def literal_loopback(self, url: str) -> bool:
        return self.host in _LOCAL and urlsplit(url).hostname == self.host


def database_identity(value: str | None) -> DatabaseTarget | None:
    """Recognize explicit TCP URLs without consulting DNS, service files or credentials."""
    if not value or any(c.isspace() or not c.isprintable() for c in value) or "#" in value or "\\" in value:
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in {"postgres", "postgresql"} or url.netloc.count("@") > 1:
            return None
        if url.query and not re.fullmatch("sslmode=(disable|allow|prefer|require|verify-ca|verify-full)", url.query):
            return None
        authority = url.netloc.rpartition("@")[2]
        match = re.fullmatch(r"(?:\[([0-9a-fA-F:.]+)\]|([A-Za-z0-9.-]+))(?::([0-9]{1,5}))?", authority)
        if match is None or not url.path.startswith("/") or re.search(r"%(?![a-fA-F0-9]{2})", url.path):
            return None
        if ipv6 := match[1]:
            address = ipaddress.IPv6Address(ipv6)
            host = str(address.ipv4_mapped or address)
        else:
            host = match[2].lower().removesuffix(".")
            if not re.fullmatch(rf"{_LABEL}(?:\.{_LABEL})*", host) or len(host) > 253:
                return None
            if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", host.rsplit(".", 1)[-1]):
                host = str(ipaddress.IPv4Address(host))
        default_port = os.getenv("PGPORT") or "5432"
        if not re.fullmatch(r"[0-9]{1,5}", default_port) or not 0 < int(default_port) < 65536:
            return None
        port = int(match[3] or default_port)
        if not 0 < port < 65536:
            return None
        name = unquote(url.path[1:], encoding="utf-8", errors="strict")
        if not name or len(name.encode()) > 63 or any(not c.isprintable() or c in '/"\\' for c in name):
            return None
        return DatabaseTarget(host, port, name)
    except ValueError:
        return None


def database_target_is_forbidden(test_url: str | None, production_url: str | None) -> bool:
    """An absent test URL opts out; unresolved targets never authorize a connection."""
    if not test_url:
        return False
    test = database_identity(test_url)
    if test is None:
        return True
    if not production_url:
        return False
    production = database_identity(production_url)
    if production is None:
        return True
    if test.database != production.database:
        return False
    return not (
        test == production
        and test.literal_loopback(test_url)
        and production.literal_loopback(production_url)
        and urlsplit(test_url).path == urlsplit(production_url).path
        and os.getenv("GEMAIBOT_TEST_DATABASE_IS_EPHEMERAL", "").lower() == "true"
        and os.getenv("GITHUB_ACTIONS", "").lower() == "true"
    )
