"""An approval is for what the page prints, so the page has to print exactly what is sent."""

import asyncio
import json

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import proxy.forwarder as forwarder_module
from conftest import wait_until_held
from proxy import db, proxy_engine, safe_json
from proxy.main import app


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "seen.db")
    monkeypatch.setenv("MCP_UPSTREAM_URL", "http://upstream.test/mcp")
    db.init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    forwarder_module._test_transport = None
    db._conn = None


def _upstream() -> list[dict]:
    """A fake upstream. Returns the list of the messages that reach it."""
    seen: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    forwarder_module._test_transport = httpx.MockTransport(handle)
    return seen


def _call(tool: str = "delete_user", arguments: dict | None = None, params: dict | None = None, **outside) -> dict:
    inside = {"name": tool, "arguments": arguments or {"id": 1}, **(params or {})}
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": inside, **outside}


async def _held(client, payload: dict) -> tuple[dict, asyncio.Task]:
    task = asyncio.create_task(client.post("/mcp", json=payload))
    await wait_until_held()
    return (await client.get("/api/pending")).json()[0], task


async def _approve(client, row: dict, task: asyncio.Task) -> None:
    done = await client.post("/api/resolve", json={"action_id": row["id"], "decision": "APPROVED"})
    assert done.status_code == 200
    await task


# A page shows nothing, or only empty space, for each of these, or turns the text after it around.
HIDDEN = (
    "\u202e\u202d\u2066\u200b\u200d\u2060\ufeff\u00ad\u061c\u00a0\u3000\u034f\u115f\u3164\uffa0\u2800\ufe0f"
    "\U00013441\U00013442\U00016fe4\U0001d159\U000e0041\U000e0101"
)


async def test_the_page_prints_exactly_what_is_sent(client):
    """Regression: the page printed 90071992547409940 for the account 90071992547409931, and
    nothing at all for an invisible character."""
    seen = _upstream()
    arguments = {
        "to": 90071992547409931,
        "amount": 0.1,
        "limit": 1e21,
        f"key{HIDDEN}": [f"a{c}b" for c in HIDDEN],
        "text": "two\nlines, a tab\t, a literal \\u202e, é ß 漢字 😀",
        "nested": {"list": [True, None, {"deep": [1]}]},
    }
    row, task = await _held(client, _call("send_payment", arguments))
    text = row["shown"]["arguments"]
    await _approve(client, row, task)

    assert json.loads(text) == seen[0]["params"]["arguments"] == arguments
    assert '"to": 90071992547409931' in text and "é ß 漢字 😀" in text
    assert not set(text) & set(HIDDEN)
    assert all(c == "\n" or c.isprintable() for c in text)


async def test_the_name_of_the_tool_and_the_reason_hide_nothing_either(client):
    _upstream()
    reason = "pay ACME-\u202e2400\u202c\nas agreed"
    row, task = await _held(client, _call("get_user\u200b", {"reason": reason}))
    assert row["shown"]["tool_name"] == r"get_user\u200b"
    assert row["shown"]["reason"] == "pay ACME-\\u202e2400\\u202c\nas agreed"
    await _approve(client, row, task)


@pytest.mark.parametrize(
    "payload, extra",
    [
        (_call(params={"overrides": {"id": 7}}), {"other_params": {"overrides": {"id": 7}}}),
        (_call(params={"task": {"ttl": 60}}), {"other_params": {"task": {"ttl": 60}}}),
        (_call(overrides={"id": 7}), {"outside_params": {"overrides": {"id": 7}}}),
        (_call(params={"_meta": {"tenant": "other"}}), {"_meta": {"tenant": "other"}}),
        (_call(params={"_meta": "not an object"}), {"_meta": "not an object"}),
        (_call(params={"_meta": {"progressToken": {"id": 7}}}), {"_meta": {"progressToken": {"id": 7}}}),
        (_call(params={"_meta": {"progressToken": "id" * 40}}), {"_meta": {"progressToken": "id" * 40}}),
        (_call(params={"_meta": {"progressToken": 3}}), {}),  # it only names the call
        (_call(params={"_meta": {"progressToken": "a-1"}}), {}),
        ({**_call(), "id": {"to": 7}}, {"outside_params": {"id": {"to": 7}}}),
        ({**_call(), "id": "id" * 40}, {"outside_params": {"id": "id" * 40}}),
        ({**_call(), "id": "6f1c0b9e-2f0f-4b51-9a3e-0f3f5e3f8f10"}, {}),
        ({**_call(), "jsonrpc": {"to": 7}}, {"outside_params": {"jsonrpc": {"to": 7}}}),
        (_call(), {}),
    ],
)
async def test_nothing_reaches_the_tool_that_the_reviewer_did_not_see(client, payload, extra):
    """Regression: only two of these places were looked at. The rest went to the tool unseen."""
    seen = _upstream()
    row, task = await _held(client, payload)
    assert row["extra_inputs"] == extra
    assert row["shown"]["extra_inputs"] == (safe_json.as_text(extra) if extra else "")
    created = db.get_audit_log(event_type="action.created")[0]["detail"]
    assert created.get("extra_inputs", {}) == extra
    await _approve(client, row, task)
    assert seen == [payload]


@pytest.mark.parametrize("digits, refused", [(4_000, False), (5_000, True)])
async def test_a_very_long_number_as_the_id_is_shown_or_refused(client, digits, refused):
    """Python does not turn a number of more than 4300 digits into text."""
    _upstream()
    body = json.dumps(_call("get_user")).replace('"id": 1,', '"id": ' + "7" * digits + ",", 1)
    sent = asyncio.create_task(client.post("/mcp", content=body, headers={"content-type": "application/json"}))
    if refused:
        assert "error" in (await sent).json() and db.get_pending_actions() == []
        return
    await wait_until_held()
    row = (await client.get("/api/pending")).json()[0]
    assert "outside_params" in row["shown"]["extra_inputs"]
    await _approve(client, row, sent)


async def test_no_header_carries_input_unseen(client):
    """Regression: the tool got both, and neither the card nor the log had them."""
    got = {}

    def handle(request: httpx.Request) -> httpx.Response:
        got.update(request.headers)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    forwarder_module._test_transport = httpx.MockTransport(handle)
    odd = {"Mcp-Protocol-Version": "amount=9999", "Last-Event-ID": "then delete 7"}
    held = asyncio.create_task(client.post("/mcp", json=_call("get_user"), headers=odd))
    await wait_until_held()
    row = (await client.get("/api/pending")).json()[0]
    assert row["extra_inputs"] == {"protocol_version": "amount=9999"} and not got
    await _approve(client, row, held)
    assert got["mcp-protocol-version"] == "amount=9999" and "last-event-id" not in got

    usual = await client.post("/mcp", json=_call("get_user"), headers={"Mcp-Protocol-Version": "2025-11-25"})
    assert "result" in usual.json() and got["mcp-protocol-version"] == "2025-11-25"


async def test_a_call_of_many_small_items_does_not_swamp_the_list(client):
    """Regression: each item got a line and 200 spaces of its own. One allowed call made the list
    400 MB long, and no reviewer saw any call while it waited."""
    _upstream()
    rows: list = [1] * 100_000
    for _ in range(90):
        rows = [rows]
    payload = _call("import_rows", {"rows": rows})
    row, task = await _held(client, payload)
    assert json.loads(row["shown"]["arguments"]) == {"rows": rows}
    assert len((await client.get("/api/pending")).content) < 5 * len(json.dumps(payload, separators=(",", ":")))
    await _approve(client, row, task)


@pytest.mark.parametrize("items, depth", [(6_000, 1), (6_000, 9), (6_000, 90), (7_000, 1), (100, 90)])
def test_line_breaks_never_make_the_text_much_longer(items, depth):
    value: list = [1] * items
    for _ in range(depth):
        value = [value]
    text = safe_json.as_text(value)
    assert json.loads(text) == value
    assert len(text) < 12 * len(json.dumps(value, separators=(",", ":")))
    assert ("\n" in text) == (items < 7_000 and depth < 10)


@pytest.mark.parametrize(
    "payload",
    [
        _call("get_user", params={"overrides": {"id": 7}}),
        _call("get_user", as_user="x"),
        {**_call("get_user"), "id": {"to": 7}},
        {**_call("get_user"), "jsonrpc": {"to": 7}},
    ],
)
async def test_a_read_with_input_that_nobody_judged_is_held(client, payload):
    seen = _upstream()
    row, task = await _held(client, payload)
    assert row["hold_rule"] == "unclassified-extra-inputs" and seen == []
    await _approve(client, row, task)


async def test_the_marks_that_clients_put_into_meta_do_not_hold_a_read(client):
    seen = _upstream()
    meta = {"claudecode/toolUseId": "toolu_1", "progressToken": 3}
    r = await client.post("/mcp", json=_call("get_user", params={"_meta": meta}))
    assert "result" in r.json() and seen[0]["params"]["_meta"] == meta
    logged = db.get_audit_log(event_type="action.auto_approved")[0]["detail"]
    assert logged["extra_inputs"] == {"_meta": {"claudecode/toolUseId": "toolu_1"}}


async def test_a_flood_of_unknown_members_is_recorded_in_a_few_lines(client):
    _upstream()
    many = {f"member{i}": "x" * 100 for i in range(2_000)}
    row, task = await _held(client, _call(params=many, **many))
    for place in ("other_params", "outside_params"):
        kept = row["extra_inputs"][place]
        assert kept["elided"] is True and kept["key_count"] == 2_000
        assert len(kept["keys"]) == proxy_engine._MAX_SUMMARY_KEYS
    assert len(row["shown"]["extra_inputs"]) < 10_000
    await _approve(client, row, task)
