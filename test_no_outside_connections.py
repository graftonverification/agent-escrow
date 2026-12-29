"""No test may reach another computer: a real PagerDuty or Slack would get the alert."""

import asyncio
import socket

import httpx
import pytest

import conftest
from proxy import notifications


async def test_an_alert_without_a_mock_is_refused_and_noticed(monkeypatch):
    monkeypatch.setenv("PAGERDUTY_ROUTING_KEY", "made-up-key")
    await notifications.notify_action_added(
        action_id="act_1", tool_name="t", risk_level="HIGH", category="SYSTEM", reason=""
    )
    assert conftest._outside == ["events.pagerduty.com"]
    conftest._outside.clear()


@pytest.mark.parametrize("address", [("192.0.2.1", 443), ("2001:db8::1", 443), ("10.255.255.254", 80)])
def test_a_plain_connection_is_refused(address):
    with (
        socket.socket(socket.AF_INET6 if ":" in address[0] else socket.AF_INET) as s,
        pytest.raises(ConnectionRefusedError),
    ):
        s.connect(address)
    assert conftest._outside.pop() == address[0]


def test_a_datagram_is_refused():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s, pytest.raises(ConnectionRefusedError):
        s.sendto(b"x", ("192.0.2.1", 514))
    assert conftest._outside.pop() == "192.0.2.1"


def test_the_own_address_in_the_local_network_is_this_computer():
    """Regression: a test that nothing listens there would have passed because of the guard."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))  # sends nothing
        except OSError:
            pytest.skip("this computer is in no network")
        address = probe.getsockname()[0]
    with pytest.raises(OSError) as refused:
        socket.create_connection((address, 1), timeout=2)
    assert "tests may not connect" not in str(refused.value)  # it was the system that answered
    assert conftest._outside == []


async def test_this_computer_can_be_reached():
    async def answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        for host in ("127.0.0.1", "localhost"):
            async with httpx.AsyncClient() as client:
                assert (await client.get(f"http://{host}:{port}/")).status_code == 204
