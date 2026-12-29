"""The stored calls and the audit log must tell the same story.

The action table is an ordinary table.  Someone who can write to the database could change
the amount of a payment after a reviewer approved it, and get a signed receipt for the new
amount.  So nothing relies on a stored call before it has been compared with the audit log.
"""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import proxy.forwarder as forwarder_module
from conftest import wait_until_held
from proxy import agent_identity, checkpoint, db, logs, main, proxy_engine
from proxy.main import app
from proxy.proxy_engine import execute_approved_async, process_mcp_call

PAYMENT = {"to": "ACME-0042", "amount": 250}


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "record.db")
    monkeypatch.setenv("ESCROW_AUDIT_KEY", "not-in-the-database")
    checkpoint.keygen(tmp_path / "audit.key")
    monkeypatch.setenv("ESCROW_AUDIT_SIGNING_KEY", str(tmp_path / "audit.key"))
    monkeypatch.setenv("MCP_UPSTREAM_URL", "http://upstream.test/mcp")
    db.init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    forwarder_module._test_transport = None
    db._conn = None


def _upstream(answer=None) -> list[dict]:
    """A fake upstream. Returns the list of the calls that reach it."""
    seen: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body["params"])
        if answer is not None:
            return answer(request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"content": []}})

    forwarder_module._test_transport = httpx.MockTransport(handle)
    return seen


def _call(arguments: dict | None = None, tool: str = "send_payment") -> dict:
    params = {"name": tool, "arguments": arguments or PAYMENT}
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}


async def _hold(mode: str = "async", **more) -> tuple[str, asyncio.Task]:
    task = asyncio.create_task(process_mcp_call(_call(), submitted_by="billing", hold_mode=mode, **more))
    await wait_until_held()
    return db.get_pending_actions()[0]["id"], task


async def _decide(client, action_id: str, decision: str = "APPROVED") -> httpx.Response:
    return await client.post("/api/resolve", json={"action_id": action_id, "decision": decision})


async def _outcome(action_id: str) -> dict:
    for _ in range(300):
        row = db.get_action(action_id) or {}
        if row.get("execution_status"):
            return row
        await asyncio.sleep(0.01)
    raise AssertionError("the call never got an outcome")


def _change(action_id: str, **columns) -> None:
    """Change a stored action the way somebody with access to the database would."""
    conn = db.get_conn()
    for column, value in columns.items():
        conn.execute(f"UPDATE pending_actions SET {column} = ? WHERE id = ?", (value, action_id))  # noqa: S608
    conn.commit()


def _events(action_id: str) -> list[str]:
    return [entry["event_type"] for entry in reversed(db.get_audit_log(action_id=action_id))]


# --- 1. A call that was changed in the database --------------------------------------------


async def test_no_receipt_for_an_amount_nobody_approved(client):
    """The worst case found: 250 was approved, 2500 got the signed receipt, and the check said ok."""
    _upstream()
    action_id, task = await _hold()
    assert (await _decide(client, action_id)).status_code == 200
    await task
    await _outcome(action_id)
    receipt = await client.get(f"/api/actions/{action_id}/receipt")
    assert receipt.status_code == 200
    created = db.get_audit_log(action_id=action_id, event_type="action.created")[0]
    assert created["detail"]["arguments_sha256"] == receipt.json()["arguments_sha256"]
    assert (await client.get("/api/audit/verify")).json()["ok"] is True

    _change(action_id, raw_arguments=json.dumps({**PAYMENT, "amount": 2500}))
    refused = await client.get(f"/api/actions/{action_id}/receipt")
    assert refused.status_code == 409 and "changed after it was held" in refused.json()["detail"]
    found = (await client.get("/api/audit/verify")).json()
    assert found["ok"] is False and found["first_bad_id"] is None  # the log is whole, the call is not
    assert found["changed_actions"] == [{"action_id": action_id, "problem": "the call was changed after it was held"}]


async def test_a_change_to_anything_stored_with_the_call_is_found(client):
    _upstream()
    action_id, _ = await _hold()
    await _decide(client, action_id)
    row = await _outcome(action_id)
    assert db.record_problem(row) is None
    # What is not compared: the outcome's text and time, and the reason of a rejection.
    for column in row.keys() - {"execution_result", "executed_at", "rejection_reason"}:
        assert db.record_problem({**row, column: "something else"}), column


async def test_a_call_changed_while_it_waits_is_marked_and_cannot_be_approved(client):
    seen = _upstream()
    action_id, task = await _hold("wait")
    _change(action_id, raw_arguments=json.dumps({**PAYMENT, "amount": 1}))

    shown = (await client.get("/api/pending")).json()[0]
    assert shown["raw_arguments"]["amount"] == 1 and "changed after it was held" in shown["problem"]
    refused = await _decide(client, action_id)
    assert refused.status_code == 409 and "only rejected" in refused.json()["detail"]
    assert (db.get_action(action_id) or {})["status"] == "PENDING" and seen == []
    assert _events(action_id) == ["action.created", "action.approval_refused"]

    assert (await _decide(client, action_id, "REJECTED")).status_code == 200
    assert "error" in await task and seen == []


async def test_the_request_that_is_sent_is_the_one_that_was_approved(client):
    seen = _upstream()
    await _hold()
    action_id = db.get_pending_actions()[0]["id"]
    db.update_action_status(action_id, "APPROVED", resolved_by="rita")
    # The arguments on the reviewer's page stay the same; only what would be sent is changed.
    _change(action_id, rpc_payload=json.dumps(_call({**PAYMENT, "to": "MALLORY"})))
    await execute_approved_async(action_id, "rita", None)
    row = db.get_action(action_id) or {}
    assert seen == [] and row["execution_status"] == "FAILED" and "did not run" in row["execution_result"]
    assert _events(action_id)[-1] == "action.not_sent"


async def test_a_decision_made_while_the_list_is_read_is_not_taken_for_a_change(client, monkeypatch):
    action_id, _ = await _hold()
    compare = db.record_problem
    decide = threading.Thread(target=db.update_action_status, args=(action_id, "REJECTED", "no", "sam"))

    def while_somebody_decides(action):
        decide.start()
        decide.join(0.2)
        return compare(action)

    monkeypatch.setattr(db, "record_problem", while_somebody_decides)
    assert [action["problem"] for action in db.get_pending_actions()] == [None]
    decide.join()
    assert db.get_pending_actions() == []


# --- 2. An approval nobody gave ------------------------------------------------------------


@pytest.mark.parametrize("mode", ["wait", "async"])
async def test_an_approval_written_into_the_database_does_not_run_the_call(client, mode):
    seen = _upstream()
    action_id, task = await _hold(mode, timeout=0.2)
    _change(action_id, status="APPROVED", resolved_by="rita", resolved_at="2026-01-01T00:00:00+00:00")
    if mode == "async":
        await execute_approved_async(action_id, "rita", None)
    await task
    assert seen == [] and _events(action_id)[-1] == "action.not_sent"
    assert (await client.get(f"/api/actions/{action_id}/receipt")).status_code == 409
    found = (await client.get("/api/audit/verify")).json()
    assert [action["action_id"] for action in found["changed_actions"]] == [action_id]


async def test_a_call_that_ran_cannot_be_put_back_and_approved_again(client):
    seen = _upstream()
    action_id, _ = await _hold()
    await _decide(client, action_id)
    await _outcome(action_id)
    _change(action_id, status="PENDING", resolved_by=None, resolved_at=None, execution_status=None)
    assert (await _decide(client, action_id)).status_code == 409
    assert len(seen) == 1


async def _ran(client) -> str:
    action_id, _ = await _hold()
    assert (await _decide(client, action_id)).status_code == 200
    await _outcome(action_id)
    return action_id


def _put_back(action_id: str) -> None:
    _change(action_id, status="PENDING", resolved_by=None, resolved_at=None, execution_status=None)


def _agent_hears_unknown(action_id: str) -> bool:
    told = proxy_engine.get_result(1, action_id, "billing", "agent")["result"]
    assert "may have run" in told["content"][0]["text"] and told["isError"] is True
    return told["structuredContent"] == {"status": "UNKNOWN", "action_id": action_id}


@pytest.mark.parametrize("who", ["reviewer", "timeout", "restart"])
async def test_a_call_that_ran_is_not_decided_a_second_time(client, monkeypatch, who):
    """Regression: put back, it was rejected by the next timeout. Then the check said ok again,
    and the agent heard that the action did not run."""
    _upstream()
    action_id = await _ran(client)
    events = _events(action_id)
    _put_back(action_id)
    shown = (await client.get("/api/pending")).json()[0]
    assert shown["problem"] == "the audit log shows that it was already approved"
    if who == "reviewer":
        refused = await _decide(client, action_id, "REJECTED")
        assert refused.status_code == 409 and "cannot be decided any more" in refused.json()["detail"]
        events.append("action.rejection_refused")
    elif who == "timeout":
        monkeypatch.setenv("ESCROW_HOLD_TIMEOUT", "0.001")
        assert proxy_engine.expire_async_holds() == 0
    else:
        assert db.reject_stale_pending("Server restarted; action could not be held.") == []
    assert _events(action_id) == events
    assert [found["action_id"] for found in db.verify_audit_chain()["changed_actions"]] == [action_id]
    assert _agent_hears_unknown(action_id)


async def test_an_outcome_that_was_cleared_is_not_written_again(client):
    """Regression: after a restart the log had a second outcome, and the check said ok again."""
    _upstream()
    action_id = await _ran(client)
    events = _events(action_id)
    _change(action_id, execution_status=None, execution_result=None)
    assert proxy_engine.close_unfinished() == 0
    assert _events(action_id) == events
    assert "does not show the outcome" in db.verify_audit_chain()["changed_actions"][0]["problem"]
    assert _agent_hears_unknown(action_id)


async def test_two_decisions_in_the_log_are_a_problem(client):
    action_id, _ = await _hold()
    db.update_action_status(action_id, "REJECTED", "no", resolved_by="rita")
    row = db.get_action(action_id) or {}
    assert db.record_problem(row) is None
    db.insert_audit_log("action.rejected", action_id=action_id, actor="rita", created_at=row["resolved_at"])
    assert "more than one decision" in (db.record_problem(row) or "")


@pytest.mark.parametrize("how", ["entries deleted", "first entry moved", "as if it never happened"])
async def test_a_call_that_ran_is_not_decided_again_when_the_log_does_not_show_it(client, monkeypatch, how):
    """Regression: with its entries gone, a call that was put back looked like one that waits, was
    approved, and ran a second time. The proxy itself knows better."""
    seen = _upstream()
    await _ran(client)  # so that the log does not begin with the call
    action_id = await _ran(client)
    conn = db.get_conn()
    conn.execute("DELETE FROM audit_log WHERE action_id = ? AND event_type != 'action.created'", (action_id,))
    if how == "first entry moved":
        conn.execute("UPDATE audit_log SET id = id + 1000 WHERE action_id = ?", (action_id,))
    if how == "as if it never happened":
        conn.execute("UPDATE sqlite_sequence SET seq = (SELECT MAX(id) FROM audit_log) WHERE name = 'audit_log'")
    conn.commit()
    _put_back(action_id)
    assert db.verify_audit_chain()["ok"] is (how == "as if it never happened")
    shown = (await client.get("/api/pending")).json()[0]
    assert shown["problem"] == "the proxy does not hold this call any more"
    for decision in ("APPROVED", "REJECTED"):
        refused = await _decide(client, action_id, decision)
        assert refused.status_code == 409 and "cannot be decided any more" in refused.json()["detail"]
    monkeypatch.setenv("ESCROW_HOLD_TIMEOUT", "0.001")
    assert proxy_engine.expire_async_holds() == 0
    _change(action_id, hold_mode="wait")
    assert proxy_engine.withdraw_cancelled("billing", None, 1, None) is True  # nothing for the upstream
    assert _agent_hears_unknown(action_id)
    assert _events(action_id) == ["action.created", "action.approval_refused", "action.rejection_refused"]
    assert len(seen) == 2


async def test_a_decision_that_could_not_be_stored_can_be_taken_again(client, monkeypatch):
    seen = _upstream()
    action_id, _ = await _hold()
    with monkeypatch.context() as broken:
        broken.setattr(db, "_audit_digest", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            await _decide(client, action_id)
    assert (await client.get("/api/pending")).json()[0]["problem"] is None
    assert (await _decide(client, action_id)).status_code == 200
    await _outcome(action_id)
    assert len(seen) == 1


@pytest.mark.parametrize("status, outcome", [("REJECTED", None), ("REJECTED", "UNKNOWN"), ("PENDING", "UNKNOWN")])
async def test_the_agent_never_hears_that_a_call_did_not_run_when_it_did(client, status, outcome):
    """Regression: with UNKNOWN as its outcome, a call that ran was "rejected, did not run" for the agent."""
    _upstream()
    action_id = await _ran(client)
    _change(action_id, status=status, execution_status=outcome)
    assert _agent_hears_unknown(action_id)


async def test_an_entry_forged_without_the_key_does_not_count(client, monkeypatch):
    action_id, _ = await _hold()
    changed = {**(db.get_action(action_id) or {}), "raw_arguments": json.dumps({**PAYMENT, "amount": 2500})}
    _change(action_id, raw_arguments=changed["raw_arguments"])
    conn = db.get_conn()
    entry = dict(conn.execute("SELECT * FROM audit_log WHERE event_type = 'action.created'").fetchone())
    entry["detail"] = json.dumps({**json.loads(entry["detail"]), "record_sha256": db._fingerprint(changed)})
    with monkeypatch.context() as without_the_key:
        without_the_key.delenv("ESCROW_AUDIT_KEY")
        forged = db._audit_digest(entry["prev_hash"], entry)
    conn.execute("UPDATE audit_log SET detail = ?, hash = ? WHERE id = ?", (entry["detail"], forged, entry["id"]))
    conn.commit()
    assert "that entry was changed" in (db.record_problem(changed) or "")
    assert (await _decide(client, action_id)).status_code == 409


async def test_a_call_from_before_fingerprints_has_no_receipt_and_is_counted_not_accused(client):
    action_id, _ = await _hold()
    db.update_action_status(action_id, "APPROVED", resolved_by="rita")
    conn = db.get_conn()
    conn.execute("DELETE FROM audit_log")
    conn.execute("DELETE FROM sqlite_sequence")
    conn.commit()
    db.insert_audit_log("action.created", action_id=action_id, detail={"tool_name": "send_payment"})
    db.insert_audit_log("action.approved", action_id=action_id, actor="rita")
    refused = await client.get(f"/api/actions/{action_id}/receipt")
    assert refused.status_code == 409 and "older version" in refused.json()["detail"]
    found = (await client.get("/api/audit/verify")).json()
    assert (found["ok"], found["changed_actions"], found["actions_not_covered"]) == (True, [], 1)


# --- 3. The decision and its entry are one step --------------------------------------------


def _log_is_full(*args, **kwargs):
    raise RuntimeError("database or disk is full")


async def test_a_call_is_not_let_go_when_its_approval_cannot_be_logged(client, monkeypatch):
    seen = _upstream()
    action_id, task = await _hold("wait")
    with monkeypatch.context() as broken:
        broken.setattr(db, "insert_audit_log", _log_is_full)
        with pytest.raises(RuntimeError):
            await _decide(client, action_id)
        await asyncio.sleep(0.05)
        assert (db.get_action(action_id) or {})["status"] == "PENDING"
        assert not task.done() and seen == []
    # The log works again: the same call can still be approved, and runs once.
    assert (await _decide(client, action_id)).status_code == 200
    await task
    assert len(seen) == 1 and _events(action_id) == ["action.created", "action.approved", "action.executed"]


async def test_a_call_that_cannot_be_logged_is_not_held(client, monkeypatch):
    monkeypatch.setattr(db, "insert_audit_log", _log_is_full)
    with pytest.raises(RuntimeError):
        await process_mcp_call(_call(), submitted_by="billing", hold_mode="async")
    assert db.get_pending_actions() == []


async def test_no_receipt_and_no_signing_key_without_an_entry_in_the_log(client, monkeypatch, tmp_path):
    _upstream()
    action_id, _ = await _hold()
    await _decide(client, action_id)
    await _outcome(action_id)
    public_key = (tmp_path / "audit.key.pub").read_text()
    with monkeypatch.context() as broken:
        broken.setattr(db, "insert_audit_log", _log_is_full)
        with pytest.raises(RuntimeError):
            await client.get(f"/api/actions/{action_id}/receipt")
        with pytest.raises(RuntimeError):
            agent_identity.register(public_key, "billing")
    assert db.list_agent_keys() == []
    agent_identity.register(public_key, "billing")
    assert db.list_agent_keys()[0]["label"] == "billing"


async def test_every_call_lost_in_a_restart_has_its_own_entry(client):
    action_id, _ = await _hold()
    assert db.reject_stale_pending("Server restarted; action could not be held.") == [action_id]
    entry = db.get_audit_log(action_id=action_id, limit=1)[0]
    assert entry["event_type"] == "action.cancelled" and entry["detail"]["why"] == "server_restarted"
    assert db.verify_audit_chain()["ok"] is True


# --- 4. The log itself ---------------------------------------------------------------------


async def test_missing_newest_entries_are_found_also_after_new_ones_follow(client):
    for i in range(5):
        db.insert_audit_log("test.event", detail={"i": i})
    db.get_conn().execute("DELETE FROM audit_log WHERE id > 3")
    db.get_conn().commit()
    assert (await client.get("/api/audit/verify")).json()["first_bad_id"] == 4
    db.insert_audit_log("test.event")
    found = (await client.get("/api/audit/verify")).json()
    assert (found["ok"], found["first_bad_id"]) == (False, 4)


async def test_an_entry_without_a_hash_is_reported_wherever_it_is(client):
    """Regression: with every hash emptied the check said ok, as if all entries were from a
    version that made no hashes."""
    for _ in range(2):
        db.insert_audit_log("test.event")
    conn = db.get_conn()
    conn.execute("UPDATE audit_log SET hash = NULL, prev_hash = NULL")
    conn.commit()
    found = db.verify_audit_chain()
    assert (found["ok"], found["checked"], found["first_bad_id"]) == (False, 0, 1)
    db.insert_audit_log("test.event")
    assert db.verify_audit_chain()["first_bad_id"] == 1


async def test_the_start_says_when_the_log_was_written_with_another_key(client, monkeypatch, caplog):
    monkeypatch.setattr(logs, "_configured", True)  # setting up the log would take caplog's handler away

    async def warned() -> bool:
        caplog.clear()
        async with main.lifespan(app):
            return "audit.other_key" in caplog.text

    assert not await warned()
    monkeypatch.setenv("ESCROW_AUDIT_KEY", "another-key-altogether")
    assert await warned()


def test_two_programs_can_write_to_the_log_at_the_same_time(client):
    """The command line that registers signing keys writes while the proxy runs."""
    write = "from proxy import db\nfor i in range(150): db.insert_audit_log('test.event', detail={'i': i})"
    env = {**os.environ, "DB_PATH": str(db.DB_PATH)}
    writers = [subprocess.Popen([sys.executable, "-c", write], env=env) for _ in range(3)]
    assert [writer.wait(timeout=30) for writer in writers] == [0, 0, 0]
    found = db.verify_audit_chain()
    assert (found["ok"], found["checked"]) == (True, 450)


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
async def test_the_export_is_complete_and_an_end_date_includes_that_day(client, fmt):
    conn = db.get_conn()
    with db.transaction():
        for i in range(2_500):  # more than two pages
            day = "2026-12-28" if i < 1_000 else "2026-12-29"
            db.insert_audit_log("test.event", detail={"i": i}, created_at=f"{day}T10:00:00.000000+00:00")
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 2_500

    async def exported(query: str = "") -> int:
        r = await client.get(f"/api/audit/export?format={fmt}{query}")
        assert r.status_code == 200
        return r.text.count("test.event")

    assert await exported() == 2_500
    assert await exported("&until=2026-12-28") == 1_000
    assert await exported("&since=2026-12-29&until=2026-12-29") == 1_500
    assert await exported("&until=2026-12-27") == 0
    assert await exported("&limit=1200") == 1_200


# --- 5. What happened to an approved call --------------------------------------------------


def _raises(error):
    def answer(request):
        raise error("connection lost")

    return answer


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (_raises(httpx.ReadError), "UNKNOWN"),
        (_raises(httpx.WriteError), "UNKNOWN"),
        (_raises(httpx.RemoteProtocolError), "UNKNOWN"),
        (lambda r: httpx.Response(200, text="<html>oops</html>"), "UNKNOWN"),
        (lambda r: httpx.Response(200, json={}), "UNKNOWN"),
        (lambda r: httpx.Response(202), "UNKNOWN"),
        (lambda r: httpx.Response(502, text="Bad Gateway"), "UNKNOWN"),
        (lambda r: httpx.Response(504), "UNKNOWN"),
        # The upstream itself says it failed, or nothing was sent.
        (lambda r: httpx.Response(502, json={"error": {"code": -1, "message": "no such account"}}), "FAILED"),
        (lambda r: httpx.Response(503), "FAILED"),
        (_raises(httpx.ConnectError), "FAILED"),
        (_raises(httpx.ProxyError), "FAILED"),
        (_raises(httpx.LocalProtocolError), "FAILED"),
    ],
)
async def test_failed_is_only_said_when_the_call_cannot_have_run(client, answer, status):
    _upstream(answer)
    action_id, task = await _hold("wait")
    await _decide(client, action_id)
    told = (await task)["error"]
    assert (db.get_action(action_id) or {})["execution_status"] == status
    assert ("Do not retry blindly" in told["message"]) == (status == "UNKNOWN")
    assert _events(action_id)[-1] == ("action.execution_unknown" if status == "UNKNOWN" else "action.execution_failed")


@pytest.mark.parametrize("header", ["mcp-session-id", "mcp-protocol-version"])
async def test_a_request_that_cannot_be_made_was_not_sent(client, header):
    """Regression: with text in a header that is not allowed there, the record said it may have run."""
    seen = _upstream()
    action_id, task = await _hold("wait", forward_headers={header: "caf\u00e9"})
    await _decide(client, action_id)
    assert "Nothing was forwarded" in (await task)["error"]["message"]
    assert (db.get_action(action_id) or {})["execution_status"] == "FAILED" and seen == []


@pytest.fixture
def other_program(client, monkeypatch):
    """Another program: with "BEGIN IMMEDIATE" it holds the database, and nothing can be written."""
    monkeypatch.setattr(proxy_engine, "_STORE_AGAIN_SECONDS", 0.05)
    db.get_conn().execute("PRAGMA busy_timeout = 1000")
    with closing(sqlite3.connect(db.DB_PATH)) as conn:
        yield conn


@pytest.mark.parametrize("agent_leaves", [False, True])
async def test_the_answer_of_a_tool_is_kept_until_the_database_can_be_written(client, other_program, agent_leaves):
    """Regression: the tool had run, and the agent got an error instead of its answer."""

    def answer(request):
        other_program.execute("BEGIN IMMEDIATE")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    _upstream(answer)
    action_id, task = await _hold("wait")
    await _decide(client, action_id)
    await asyncio.sleep(0.3)
    assert not task.done() and (db.get_action(action_id) or {})["execution_status"] is None
    if agent_leaves:
        task.cancel()
        await asyncio.wait([task])
    other_program.rollback()
    assert (await _outcome(action_id))["execution_status"] == "SUCCEEDED"
    detail = db.get_audit_log(event_type="action.executed")[0]["detail"]
    assert detail.get("result_delivered") is (False if agent_leaves else None)
    assert agent_leaves or "result" in await task
    assert db.verify_audit_chain()["ok"] is True


async def test_other_requests_go_on_while_outcomes_wait_for_the_database(client, other_program):
    """Regression: every attempt to store one kept the whole proxy waiting for the database."""

    def answer(request):
        if not other_program.in_transaction:
            other_program.execute("BEGIN IMMEDIATE")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    _upstream(answer)
    reads = [asyncio.create_task(process_mcp_call(_call({"id": n}, "get_user"))) for n in range(5)]
    begin, longest = time.perf_counter(), 0.0
    while time.perf_counter() - begin < 1:
        before = time.perf_counter()
        await asyncio.sleep(0.005)
        longest = max(longest, time.perf_counter() - before)
    assert longest < 0.5 and not any(task.done() for task in reads)
    other_program.rollback()
    assert all("result" in answer for answer in await asyncio.gather(*reads))
    assert len(db.get_audit_log(event_type="action.executed")) == 5


@pytest.mark.parametrize("end, event", [("timeout", "action.timeout"), ("agent leaves", "action.cancelled")])
async def test_a_hold_that_ends_while_the_database_is_held_leaves_no_call_behind(client, other_program, end, event):
    """Regression: the call stayed on the page. A reviewer could approve it, and it was never sent."""
    seen = _upstream()
    action_id, task = await _hold("wait", timeout=0.8 if end == "timeout" else 60)
    other_program.execute("BEGIN IMMEDIATE")
    if end == "agent leaves":
        task.cancel()
        await asyncio.wait([task])
        assert db.is_waiting(action_id) is False
    await asyncio.sleep(1)
    assert (db.get_action(action_id) or {})["status"] == "PENDING"
    other_program.rollback()
    for _ in range(300):
        if (db.get_action(action_id) or {})["status"] != "PENDING":
            break
        await asyncio.sleep(0.01)
    assert _events(action_id) == ["action.created", event]
    assert (await _decide(client, action_id)).status_code == 404 and seen == []
    if end == "timeout":
        assert "not approved by human in time" in (await task)["error"]["message"]
    assert db.verify_audit_chain()["ok"] is True


async def test_a_call_that_its_agent_left_cannot_be_approved_before_that_is_stored(client, other_program, monkeypatch):
    seen = _upstream()
    action_id, task = await _hold("wait")
    later: list = []
    monkeypatch.setattr(proxy_engine, "schedule", later.append)
    other_program.execute("BEGIN IMMEDIATE")
    task.cancel()
    await asyncio.wait([task])
    other_program.rollback()
    refused = await _decide(client, action_id)
    assert refused.status_code == 409 and "does not hold this call any more" in refused.json()["detail"]
    while later:
        await later.pop(0)
    assert _events(action_id) == ["action.created", "action.approval_refused", "action.cancelled"] and seen == []


async def test_the_history_has_the_beginning_of_a_long_answer(client):
    _upstream()
    action_id = await _ran(client)

    async def in_the_history(answer: str | None) -> str | None:
        _change(action_id, execution_result=answer)
        (row,) = (await client.get("/api/history")).json()
        assert not {"rpc_payload", "session_id"} & row.keys() and row["execution_status"] == "SUCCEEDED"
        return row["execution_result"]

    assert await in_the_history("done \u2713") == "done \u2713"
    assert await in_the_history("\U0001f600" * 30_000) == "\U0001f600" * 20_000 + "…[truncated]"
    assert await in_the_history(None) is None


async def test_a_call_cut_off_by_a_kill_is_unknown_after_the_next_start(client, monkeypatch):
    monkeypatch.setenv("ESCROW_MODE", "dev")
    action_id, _ = await _hold()
    db.update_action_status(action_id, "APPROVED", resolved_by="rita")  # and then the process was killed
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO pending_actions (id, rpc_id, tool_name, category, risk_level, raw_arguments, status)"
        " VALUES ('act_before_outcomes_were_kept', '1', 't', 'c', 'HIGH', '{}', 'APPROVED')"
    )
    conn.commit()
    async with main.lifespan(app):
        row = db.get_action(action_id) or {}
        assert row["execution_status"] == "UNKNOWN" and _events(action_id)[-1] == "action.execution_interrupted"
        assert (db.get_action("act_before_outcomes_were_kept") or {})["execution_status"] is None
        told = proxy_engine.get_result(1, action_id, "billing", "agent")["result"]
        assert told["structuredContent"]["execution"] == "UNKNOWN" and "not known" in told["content"][0]["text"]


async def test_the_outcome_names_the_reviewer_with_the_reviewers_address(client):
    _upstream()
    action_id, task = await _hold("wait", ip_address="10.0.0.99")
    await _decide(client, action_id)
    await task
    created, approved, executed = reversed(db.get_audit_log(action_id=action_id))
    assert created["ip_address"] == "10.0.0.99"
    assert executed["actor"] == approved["actor"] and executed["ip_address"] == approved["ip_address"] == "127.0.0.1"


@pytest.mark.parametrize("why", ["Hold timed out after 300 seconds.", "Server restarted; action could not be held."])
async def test_the_agent_is_not_told_that_a_reviewer_rejected_what_nobody_looked_at(client, why):
    action_id, _ = await _hold()
    db.update_action_status(action_id, "REJECTED", why, resolved_by="system", event="action.timeout")
    text = proxy_engine.get_result(1, action_id, "billing", "agent")["result"]["content"][0]["text"]
    assert "No reviewer decided" in text and why in text and "REJECTED by reviewer" not in text


@pytest.mark.parametrize(
    "result", [{"content": [{"type": "text", "text": "x" * 50_000}]}, "done", ["a", 1], "", [], None, 0]
)
async def test_an_async_result_reaches_the_agent_as_the_tool_sent_it(client, result):
    _upstream(lambda r: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result}))
    action_id, _ = await _hold()
    await _decide(client, action_id)
    assert (await _outcome(action_id))["execution_status"] == "SUCCEEDED"
    told = proxy_engine.get_result(1, action_id, "billing", "agent")["result"]
    if isinstance(result, dict):
        assert told["_meta"].pop(proxy_engine.META_KEY)["execution"] == "SUCCEEDED"
        assert told.pop("_meta") == {}
    assert told == result
    # The reviewer's page still gets a short version.
    assert len((await client.get("/api/history")).json()[0]["execution_result"]) < 21_000
