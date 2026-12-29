"""Nobody approves a call that was sent under their own name.

An admin key can send calls and approve calls.  Without this rule one key was enough to do both
for the same call, and the record named a reviewer although nobody else had looked at it.
"""

import asyncio
import json

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import proxy.forwarder as forwarder_module
from conftest import wait_until_held
from proxy import db, main
from proxy.main import app

# "ops" is changing its key, so it has two.  "alice" gave her agent her own name.
KEYS = (
    "bot:agent:k-bot|alice:approver:k-alice|alice:agent:k-alice-bot|"
    "ops:admin:k-ops|ops:admin:k-ops-new|root:admin:k-root|vik:viewer:k-vik"
)


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "own.db")
    monkeypatch.setenv("ESCROW_KEYS", KEYS)
    monkeypatch.setenv("MCP_UPSTREAM_URL", "http://upstream.test/mcp")
    db.init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    forwarder_module._test_transport = None
    db._conn = None


@pytest.fixture
def ran() -> list[str]:
    """The tools that really ran."""
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body["params"]["name"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"content": []}})

    forwarder_module._test_transport = httpx.MockTransport(handle)
    return seen


def _with(key: str) -> dict[str, str]:
    return {"X-Api-Key": key} if key else {}


async def _hold(client, key: str) -> tuple[str, asyncio.Task]:
    call = {"name": "send_payment", "arguments": {"amount": 250}}
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    task = asyncio.create_task(client.post("/mcp", json=payload, headers=_with(key)))
    await wait_until_held()
    return db.get_pending_actions()[0]["id"], task


async def _decide(client, key: str, action_id: str, decision: str = "APPROVED") -> httpx.Response:
    body = {"action_id": action_id, "decision": decision}
    return await client.post("/api/resolve", json=body, headers=_with(key))


async def _reject(client, key: str, action_id: str, task: asyncio.Task) -> None:
    """End a call that waits.  It fails here if that is refused: the call would wait for minutes."""
    assert (await _decide(client, key, action_id, "REJECTED")).status_code == 200
    await task


async def _outcome(action_id: str) -> dict:
    for _ in range(300):
        row = db.get_action(action_id) or {}
        if row.get("execution_status"):
            return row
        await asyncio.sleep(0.01)
    raise AssertionError("the call never got an outcome")


@pytest.mark.parametrize("mode", ["wait", "async"])
async def test_the_key_that_sent_a_call_cannot_approve_it(client, ran, monkeypatch, mode):
    monkeypatch.setenv("ESCROW_HOLD_MODE", mode)
    action_id, task = await _hold(client, "k-ops")

    refused = await _decide(client, "k-ops", action_id)
    assert refused.status_code == 409
    assert refused.json()["detail"] == (
        "This call was sent under the same name (ops). Somebody else has to approve it."
    )
    assert db.get_action(action_id)["status"] == "PENDING" and ran == []
    entry = db.get_audit_log(action_id=action_id)[0]
    assert (entry["event_type"], entry["actor"]) == ("action.approval_refused", "ops")
    assert "same name (ops)" in entry["detail"]["why"]

    # It still waits, and the approval of somebody else counts.
    assert (await _decide(client, "k-alice", action_id)).status_code == 200
    await task
    row = await _outcome(action_id)
    assert (row["submitted_by"], row["resolved_by"], row["execution_status"]) == ("ops", "alice", "SUCCEEDED")
    assert ran == ["send_payment"]
    assert db.verify_audit_chain()["ok"]


@pytest.mark.parametrize(
    ("sender", "reviewer", "status"),
    [
        ("k-ops", "k-ops-new", 409),  # the same name with its next key
        ("k-alice-bot", "k-alice", 409),  # the same name with another role
        ("k-ops", "k-root", 200),  # another admin
        ("k-bot", "k-ops", 200),  # an admin, for the call of an agent
    ],
)
async def test_the_name_counts_and_not_the_key(client, ran, sender, reviewer, status):
    action_id, task = await _hold(client, sender)
    assert (await _decide(client, reviewer, action_id)).status_code == status
    if status == 409:
        assert ran == []
        await _reject(client, "k-root", action_id, task)
    await task


async def test_the_sender_can_still_reject(client, ran):
    action_id, task = await _hold(client, "k-ops")
    await _reject(client, "k-ops", action_id, task)
    row = db.get_action(action_id)
    assert (row["status"], row["resolved_by"], ran) == ("REJECTED", "ops", [])


async def test_another_sender_written_into_the_database_opens_no_way(client, ran):
    action_id, task = await _hold(client, "k-ops")
    db.get_conn().execute("UPDATE pending_actions SET submitted_by = 'bot' WHERE id = ?", (action_id,))
    db.get_conn().commit()
    refused = await _decide(client, "k-ops", action_id)
    assert refused.status_code == 409 and "changed" in refused.json()["detail"]
    await _reject(client, "k-root", action_id, task)
    assert ran == []


async def test_the_page_hears_which_calls_are_its_own(client):
    action_id, task = await _hold(client, "k-ops")
    for key, own in {"k-ops": True, "k-ops-new": True, "k-root": False, "k-alice": False, "k-vik": False}.items():
        (row,) = (await client.get("/api/pending", headers=_with(key))).json()
        assert (key, row["own_call"]) == (key, own)
    await _reject(client, "k-root", action_id, task)


async def test_the_single_old_key_cannot_approve_its_own_calls(client, monkeypatch):
    monkeypatch.delenv("ESCROW_KEYS")
    monkeypatch.setenv("ESCROW_API_KEY", "k-only")
    action_id, task = await _hold(client, "k-only")
    assert (await _decide(client, "k-only", action_id)).status_code == 409
    await _reject(client, "k-only", action_id, task)


async def test_without_keys_everybody_may_approve(client, ran, monkeypatch):
    """Dev mode: there everybody has the name "dev".  A key with that name is a key like any other."""
    monkeypatch.delenv("ESCROW_KEYS")
    action_id, task = await _hold(client, "")
    assert (await client.get("/api/pending")).json()[0]["own_call"] is False
    assert (await _decide(client, "", action_id)).status_code == 200
    await task
    assert ran == ["send_payment"]

    monkeypatch.setenv("ESCROW_KEYS", "dev:admin:k-dev")
    action_id, task = await _hold(client, "k-dev")
    assert (await _decide(client, "k-dev", action_id)).status_code == 409
    await _reject(client, "k-dev", action_id, task)


@pytest.mark.parametrize(
    ("keys", "single", "nobody"),
    [
        ("", "k" * 16, True),  # one key for everything
        ("ops:admin:k1|vik:viewer:k2", "", True),
        ("ops:admin:k1|ops:admin:k2", "", True),  # one name with two keys
        ("team:agent:k1|team:approver:k2", "", True),
        ("bot:agent:k1|ops:admin:k2", "", False),
        ("ops:admin:k1|root:admin:k2", "", False),
        ("ops:admin:k1", "k" * 16, False),
        ("alice:approver:k1", "", False),  # nothing is sent
    ],
)
def test_the_start_says_when_nobody_else_can_approve(monkeypatch, caplog, keys, single, nobody):
    monkeypatch.setenv("ESCROW_KEYS", keys)
    monkeypatch.setenv("ESCROW_API_KEY", single)
    main._warn_about_weak_settings()
    assert ("auth.no_other_approver" in [r.getMessage() for r in caplog.records]) is nobody
