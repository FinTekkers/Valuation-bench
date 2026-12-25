"""The one HTTP path to the market-data sources.

Only `sec.gov` and `home.treasury.gov` hosts are allowed, so no price store or FRED can be reached.
Every request carries the declared `User-Agent` from `VB_SEC_USER_AGENT` and the client spaces
requests so no 1-second window holds 10 (SEC fair-access rules), retries included.
"""
from __future__ import annotations

import gzip
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

ALLOWED_HOSTS = frozenset({"www.sec.gov", "data.sec.gov", "home.treasury.gov"})
USER_AGENT_ENV = "VB_SEC_USER_AGENT"
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRIES = 3
TIMEOUT = 60


class HostNotAllowed(Exception):
    pass


class MissingUserAgent(Exception):
    pass


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


class Transport(Protocol):
    def __call__(self, url: str, headers: dict[str, str]) -> Response: ...


class UrllibTransport:
    """The live transport. Only the CLI builds one; tests replay recorded responses."""

    def __call__(self, url: str, headers: dict[str, str]) -> Response:
        req = urllib.request.Request(url, headers={**headers, "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                status, hdrs, body = r.status, dict(r.headers.items()), r.read()
        except urllib.error.HTTPError as e:
            status, hdrs, body = e.code, dict(e.headers.items()), e.read()
        if hdrs.get("Content-Encoding", "").lower() == "gzip":
            body = gzip.decompress(body)
        return Response(status, {"Content-Type": hdrs.get("Content-Type", "")}, body)


def check_host(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
        raise HostNotAllowed(f"{url}: only https on {', '.join(sorted(ALLOWED_HOSTS))} is allowed")


class Client:
    def __init__(self, user_agent: str, transport: Transport, max_rps: float = 8.0,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        if not user_agent or not user_agent.strip():
            raise MissingUserAgent(f"a declared User-Agent is required (set {USER_AGENT_ENV})")
        if not 0 < max_rps < 10:
            raise ValueError("max_rps must be above 0 and under 10 (SEC fair access)")
        self.user_agent, self.transport = user_agent.strip(), transport
        self.interval, self.clock, self.sleep = 1.0 / max_rps, clock, sleep
        self._last: float | None = None

    def _send(self, url: str) -> Response:
        if self._last is not None:
            wait = self._last + self.interval - self.clock()
            if wait > 0:
                self.sleep(wait)
        self._last = self.clock()
        return self.transport(url, {"User-Agent": self.user_agent})

    def get(self, url: str) -> Response:
        """GET `url`. Retries 429, 5xx and connection errors; any other status is returned as is."""
        check_host(url)
        for attempt in range(RETRIES + 1):
            try:
                resp = self._send(url)
            except OSError as e:
                if attempt == RETRIES:
                    raise FetchError(f"{url}: {e}") from e
            else:
                if resp.status not in RETRY_STATUS or attempt == RETRIES:
                    return resp
            self.sleep(2 ** attempt)
        raise AssertionError("unreachable")


def client_from_env(transport: Transport | None = None, **kw) -> Client:
    ua = os.environ.get(USER_AGENT_ENV, "")
    if not ua.strip():
        raise MissingUserAgent(f"set {USER_AGENT_ENV} to a declared User-Agent with a contact address")
    return Client(ua, transport if transport is not None else UrllibTransport(), **kw)
