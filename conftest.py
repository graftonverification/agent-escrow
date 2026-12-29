"""Test-wide defaults: run the proxy in dev mode with no keys or upstream, and keep it on this computer."""

import ipaddress
import os
import socket
import sys

import pytest

os.environ["ESCROW_MODE"] = "dev"
for var in (
    "ESCROW_KEYS",
    "ESCROW_API_KEY",
    "MCP_UPSTREAM_URL",
    "MCP_UPSTREAM_TOKEN",
    "SLACK_WEBHOOK_URL",
    "NOTIFICATION_WEBHOOK_URL",
    "PAGERDUTY_ROUTING_KEY",
    "PAGERDUTY_EVENTS_URL",
    "ESCROW_CORS_ORIGINS",
    "ESCROW_AUDIT_KEY",
    "ESCROW_AUDIT_SIGNING_KEY",
    "ESCROW_AUTO_APPROVE",
    "ESCROW_AGENT_SIGNATURES",
    "ESCROW_PUBLIC_AUTHORITY",
    "ESCROW_POLICY_PATH",
):
    os.environ.pop(var, None)

# Hosts outside this computer that something in this process tried to reach.
_outside: list[str] = []
_CONNECTIONS = ("socket.connect", "socket.sendto", "socket.sendmsg")


def _is_this_computer(name: str) -> bool:
    name = name.split("%")[0]
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return name == "localhost"
    if address.is_loopback:
        return True
    # Its own address in the local network counts too: only a computer's own addresses can be bound.
    try:
        with socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET) as s:
            s.bind((name, 0))
    except OSError:
        return False
    return True


def _stay_on_this_computer(event: str, args: tuple) -> None:
    """Refuse every look-up of, and connection to, another computer.

    The alert code never lets a failed webhook break anything, so an alert that a test sends
    by mistake would leave no trace. It is noted here, and the test that did it fails.
    """
    if event == "socket.getaddrinfo":
        host = args[0]
    elif event in _CONNECTIONS and isinstance(args[1], tuple):  # not a Unix socket
        if event == "socket.connect" and args[0].type == socket.SOCK_DGRAM:
            return  # sends nothing: a way to ask for this computer's own address
        host = args[1][0]
    else:
        return
    name = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host or "localhost")
    if not _is_this_computer(name):
        _outside.append(name)
        raise ConnectionRefusedError(f"tests may not connect to another computer ({name})")


sys.addaudithook(_stay_on_this_computer)


@pytest.fixture(autouse=True)
def nothing_leaves_this_computer():
    _outside.clear()
    yield
    assert not _outside, f"this test tried to reach {sorted(set(_outside))}: use a mock transport or a local server"


async def wait_until_held(count: int = 1, seconds: float = 5.0) -> None:
    """Wait until a call is held for review, instead of sleeping a fixed time and hoping.

    A fixed 50 ms was usually enough and sometimes not, on a loaded CI runner. This returns as
    soon as the database has `count` pending actions, and fails loudly if they do not appear.
    """
    import asyncio

    from proxy import db

    waited = 0.0
    while len(db.get_pending_actions()) < count:
        if waited >= seconds:
            raise AssertionError(f"fewer than {count} call(s) were held for review within {seconds} seconds")
        await asyncio.sleep(0.01)
        waited += 0.01


def machine_baseline() -> float:
    """Seconds this machine takes for a fixed, plainly linear job (regex, split, JSON).

    Speed tests are written as a multiple of this, not in seconds, so they hold the same
    bar on a fast laptop and on a CI runner that is twice as slow. Best of three, to keep
    one hiccup from loosening the limit.
    """
    import json
    import re
    import time

    text = "select x from t where y = 'a b' -- c\n" * 2_700
    word = re.compile(r"[a-z]+")
    best = float("inf")
    for _ in range(3):
        start = time.perf_counter()
        for _ in range(20):
            words = word.findall(text)
            json.dumps({"w": words, "n": text.lower().split()})
        best = min(best, time.perf_counter() - start)
    return best
