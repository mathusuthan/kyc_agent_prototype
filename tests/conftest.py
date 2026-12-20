"""Safety guard for the whole test suite: no real keys, no ``.env``, no network.

Tests run on fakes only. On 2026-12-19 a CLI test loaded the owner's ``.env`` and
made live, paid calls to a model vendor. This file makes that impossible:

1. Vendor credentials are removed from the process environment before any test
   module is imported (child processes inherit the cleaned environment).
2. ``AGENTZ_DISABLE_DOTENV`` stops ``load_settings`` reading a ``.env`` file, here
   and in any child process.
3. Every outbound socket connection to a non-loopback address raises.
"""

from __future__ import annotations

import os
import socket
from typing import Any

import pytest

VENDOR_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_BASE_URL",
    "TYPESAFE_API_KEY",
    "TYPESAFE_BASE_URL",
    "TYPESAFE_DEFAULT_MODEL",
)
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

for _var in VENDOR_ENV_VARS:
    os.environ.pop(_var, None)
for _var in [name for name in os.environ if name.startswith("AGENTZ_")]:
    del os.environ[_var]
os.environ["AGENTZ_DISABLE_DOTENV"] = "1"


class NetworkBlockedError(RuntimeError):
    """A test tried to open a real network connection."""


def _is_loopback(address: Any) -> bool:
    if isinstance(address, (str, bytes)):  # unix domain socket path
        return True
    return isinstance(address, tuple) and bool(address) and address[0] in _LOOPBACK_HOSTS


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise NetworkBlockedError(f"tests must not use the network (tried {address!r})")
        return real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> Any:
        if not _is_loopback(address):
            raise NetworkBlockedError(f"tests must not use the network (tried {address!r})")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)


@pytest.fixture(autouse=True)
def _no_vendor_keys() -> None:
    leaked = [name for name in VENDOR_ENV_VARS if os.environ.get(name)]
    assert not leaked, f"vendor credentials must not be present during tests: {leaked}"
