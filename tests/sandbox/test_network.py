"""Metric 2: no network inside the sandbox. Uses only the test's own ephemeral loopback port."""
from __future__ import annotations

import socket

import pytest
from sandbox_helpers import sandbox_json

pytestmark = pytest.mark.sandbox

PROBE = """
import json, socket
out = {}
try:
    socket.create_connection(("127.0.0.1", PORT), timeout=3).close()
    out["connect"] = "connected"
except OSError as e:
    out["connect"] = "OSError:" + type(e).__name__
try:
    socket.getaddrinfo("example.com", 443)
    out["dns"] = "resolved"
except socket.gaierror:
    out["dns"] = "gaierror"
out["ifaces"] = [name for _, name in socket.if_nameindex()]
print(json.dumps(out))
"""


def test_no_network(venv):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        # Control: the listener accepts a host connection.
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            conn, _ = listener.accept()
            conn.close()

        got = sandbox_json(f"PORT = {port}\n" + PROBE, venv=venv)

        listener.settimeout(0.5)
        with pytest.raises(TimeoutError):
            listener.accept()
    assert got["connect"].startswith("OSError:"), got["connect"]
    assert got["dns"] == "gaierror"
    assert set(got["ifaces"]) == {"lo"}
