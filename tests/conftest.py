"""Shared pytest options. `--venv` lives here because pytest reads options only from the root
conftest; tests/sandbox/conftest.py turns it into the `venv` parameter."""
import socket

import pytest

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex


def pytest_addoption(parser):
    parser.addoption("--venv", action="append", default=[], metavar="PATH",
                     help="a sandbox venv to run tests/sandbox against (repeatable; "
                          "default: $VB_SANDBOX_VENVS, colon-separated, else the default sandbox)")


def _local(sock, address) -> bool:
    return sock.family == getattr(socket, "AF_UNIX", None) or (
        isinstance(address, tuple) and str(address[0]) in LOOPBACK)


@pytest.fixture(autouse=True)
def no_live_network(monkeypatch):
    """Tests never reach a live site: any connect off this host raises. Loopback and Unix sockets
    (the sandbox and container probes' own listeners) still work."""
    def connect(self, address):
        if not _local(self, address):
            raise OSError(f"tests must not reach the network (connect to {address!r})")
        return _connect(self, address)

    def connect_ex(self, address):
        if not _local(self, address):
            raise OSError(f"tests must not reach the network (connect to {address!r})")
        return _connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
