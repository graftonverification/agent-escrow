"""An alert that was opened for a held call is closed however the call ends."""

import asyncio
import json

import httpx
import pytest

from conftest import wait_until_held
from proxy import db, notifications, proxy_engine
from proxy.main import app, lifespan


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """What PagerDuty and the webhook would have received: (event, action id, status)."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "alerts.db")
    db.init_db()
    monkeypatch.setenv("PAGERDUTY_ROUTING_KEY", "made-up-key")
    monkeypatch.setenv("NOTIFICATION_WEBHOOK_URL", "http://hook.test/x")
    seen: list[tuple] = []

    def receive(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "event_action" in body:
            seen.append((body["event_action"], body["dedup_key"], str(request.url)))
        else:
            seen.append((body["event"], body["action_id"], body.get("status")))
        return httpx.Response(202)

    monkeypatch.setattr(notifications, "_test_transport", httpx.MockTransport(receive))
    yield seen
    proxy_engine.EXECUTION_WAITERS.clear()


def _call(tool: str = "delete_user") -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {"id": 1}}}


async def _hold() -> tuple[asyncio.Task, str]:
    task = asyncio.create_task(proxy_engine.process_mcp_call(_call(), submitted_by="bot", hold_mode="wait"))
    await wait_until_held()
    return task, db.get_pending_actions()[0]["id"]


def _alert(sent: list[tuple], action_id: str) -> list[str]:
    return [event for event, about, _ in sent if about == action_id and event in ("trigger", "resolve")]


def _told(sent: list[tuple], action_id: str) -> list[tuple]:
    return [(event, status) for event, about, status in sent if about == action_id and event.startswith("action.")]


async def test_the_agent_disconnects(sent):
    task, action_id = await _hold()
    task.cancel()
    await asyncio.wait({task})
    await notifications.finish()
    assert _alert(sent, action_id) == ["trigger", "resolve"]
    assert _told(sent, action_id) == [("action.held", None), ("action.resolved", "CANCELLED")]


async def test_the_agent_withdraws_the_call(sent):
    task, action_id = await _hold()
    assert proxy_engine.withdraw_cancelled("bot", None, 1, None) is True
    await task
    await notifications.finish()
    assert _alert(sent, action_id) == ["trigger", "resolve"]
    assert _told(sent, action_id)[-1] == ("action.resolved", "CANCELLED")


async def test_the_server_restarts(sent):
    db.insert_action(
        action_id="act_lost",
        rpc_id="1",
        tool_name="delete_user",
        category="DESTRUCTIVE",
        risk_level="CRITICAL",
        reason="",
        args={},
    )
    async with lifespan(app):
        await notifications.finish()
        assert _alert(sent, "act_lost") == ["resolve"]
        assert _told(sent, "act_lost") == [("action.resolved", "REJECTED")]


async def test_a_call_that_a_person_approved_is_not_reported_as_withdrawn(sent):
    task, action_id = await _hold()
    assert db.update_action_status(action_id, "APPROVED", resolved_by="alice")
    assert proxy_engine.withdraw_cancelled("bot", None, 1, None) is False
    task.cancel()
    await asyncio.wait({task})
    await notifications.finish()
    assert "resolve" not in _alert(sent, action_id)  # /api/resolve sends that one


async def test_the_alert_is_open_before_it_is_closed(sent, monkeypatch):
    """PagerDuty ignores a "resolve" for an alert it does not know, and the "trigger" that
    arrives later would then stay open for good."""
    receive = notifications._test_transport.handler

    async def slow_to_open(request: httpx.Request) -> httpx.Response:
        if b'"trigger"' in request.content:
            await asyncio.sleep(0.1)
        return receive(request)

    monkeypatch.setattr(notifications, "_test_transport", httpx.MockTransport(slow_to_open))
    task, action_id = await _hold()
    task.cancel()
    await asyncio.wait({task})
    await notifications.finish()
    assert _alert(sent, action_id) == ["trigger", "resolve"]
    assert notifications._opening == {}


async def test_the_address_of_pagerduty_can_be_set(sent, monkeypatch):
    async def urls() -> set:
        sent.clear()
        about = {"action_id": "act_1", "tool_name": "t"}
        await notifications.notify_action_added(**about, risk_level="HIGH", category="SYSTEM", reason="")
        await notifications.notify_action_resolved(**about, status="REJECTED", resolved_by="alice")
        return {url for event, _, url in sent if event in ("trigger", "resolve")}

    assert await urls() == {"https://events.pagerduty.com/v2/enqueue"}
    monkeypatch.setenv("PAGERDUTY_EVENTS_URL", "https://events.eu.pagerduty.com/v2/enqueue")
    assert await urls() == {"https://events.eu.pagerduty.com/v2/enqueue"}
    monkeypatch.setenv("PAGERDUTY_EVENTS_URL", "")
    assert await urls() == {"https://events.pagerduty.com/v2/enqueue"}


async def test_a_shutdown_does_not_wait_long_for_a_dead_address(sent, monkeypatch):
    async def never(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        return httpx.Response(202)

    monkeypatch.setattr(notifications, "_test_transport", httpx.MockTransport(never))
    task = notifications.schedule(
        notifications.notify_action_resolved(action_id="a", tool_name="t", status="REJECTED", resolved_by="x")
    )
    await asyncio.wait_for(notifications.finish(timeout=0.05), timeout=1)
    assert not task.done()
    task.cancel()
