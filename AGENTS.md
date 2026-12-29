# Rules for coding agents working on AgentEscrow

AgentEscrow is a **security product**: it holds risky AI-agent tool calls until a human approves them. A bug here means an agent does something nobody approved. Read this whole file before changing code.

## Workflow

- **Never commit to `main`.** Create a branch (`feat/…`, `fix/…`), open a PR, and let CI pass. `main` only changes through merged PRs.
- `git pull` / rebase on `main` before starting, so you don't build on old code.
- Small PRs: one roadmap item or one fix per PR. Check `ROADMAP.md` for priorities.
- Before every commit run:
  ```bash
  make check        # lint + type check + all tests, including end-to-end
  ```
  If `make check` fails, fix it. Don't skip, weaken or delete a test to make it pass.
- **Every bug fix gets a regression test. Every feature gets tests**, including one for the failure or unauthorized path.
- When behaviour or config changes, update `README.md`, `DEPLOY.md` and `.env.example` in the same PR. A new setting is read in `proxy/settings.py`, with blank as the default and a refusal to start for a value that means nothing, and is passed on in `docker-compose.yml` (`test_settings.py` compares the lists).
- **Tests and trials stay on this computer.** `conftest.py` refuses every connection to another computer and fails the test that tried. It cannot watch a server you start yourself: a made-up `PAGERDUTY_ROUTING_KEY` still sends to the real PagerDuty. Before you start one with alerts on, point `PAGERDUTY_EVENTS_URL`, `SLACK_WEBHOOK_URL` and `NOTIFICATION_WEBHOOK_URL` at a local address (`scripts/fake_upstream.py` accepts events at `/alerts`).

## Invariants — never break these

Each one is covered by tests in `test_audit_fixes.py`, `test_hold_modes.py`, `test_argument_rules.py`, `test_unstorable_input.py` and `test_e2e.py`. If a change makes one fail, the change is wrong, not the test.

1. **Listen before showing.** In `proxy/proxy_engine.py` the waiter is registered in `EXECUTION_WAITERS` *before* the action is inserted, broadcast or notified. Nothing slow (HTTP calls, notifications) may run between holding an action and waiting on it. Notifications go through `notifications.schedule(...)` (background), never `await`ed inline. Every way a held call can end sends `notify_action_resolved`, or its alert stays open (`test_alerts.py`).
2. **The database decides.** `db.update_action_status(...)` only changes a `PENDING` row and returns whether it did; the waiting request reads the final status from the database. Never trust in-memory state alone for a decision. It stores the decision together with its audit entry, and `insert_action` and `record_execution` do the same: write what belongs together in one `db.transaction()`, and let a call go only after that. A call gets one decision and one outcome: both functions look into the audit log, and store nothing when it already has one, whatever the row says. The proxy also remembers which calls it holds (`db.is_waiting`): that never allows a decision, it only refuses one for a call that waits in the database alone.
3. **Never forward caller credentials upstream.** The agent's `Authorization` / `X-Api-Key` is an *escrow* key. Upstream auth comes only from `MCP_UPSTREAM_TOKEN` (`proxy/forwarder.py`).
4. **Only allowlisted methods pass through unescrowed.** `PASSTHROUGH_METHODS` in `proxy/main.py`. Anything that can change state must go through `tools/call` escrow. Don't add a method to the allowlist unless the MCP spec defines it as read-only.
5. **Fail closed.**
   - Production mode (`ESCROW_MODE=production`) is the default. It must refuse to start without keys and an upstream, and must never return fake/mock results.
   - Unknown tools are **held**, never auto-approved.
   - A new route needs an explicit role dependency (`require_viewer` / `require_approver` / `require_admin` / `require_agent`). `request.state.role` defaults to no privileges.
6. **Classifier precedence** (`proxy/config.py`): mutation rules can never be bypassed by a read prefix. Names with chaining words (`get_and_delete_x`) are held. Argument rules (`proxy/arg_rules.py`): `hold` rules only ever raise risk and fail closed on odd-typed arguments; `allow` rules need every argument present with the expected type and never override `always_hold`; a policy mistake must refuse to load. Test new rules against both bypass names/arguments and false positives (`test_argument_rules.py`).
7. **Everything that matters is audited** through `db.insert_audit_log` (hash-chained). Don't write to `audit_log` any other way, and never update or delete audit rows. **Nothing relies on a stored call before `db.record_problem` has compared it with the log**: not an approval, not the sending, not a receipt, not what the agent is told about it (`test_record_matches_log.py`). A new column of `pending_actions` that is written when the call is held belongs in `_FIXED_COLUMNS`.
8. **Agent-supplied text is untrusted.** Escape it in Slack/HTML/Markdown (`notifications._slack_escape`, `esc()` in `web/index.html`). Never render it as HTML, and never write a value into an `onclick`: the browser undoes the escaping before it runs the script (`web/src/plain.test.ts`). `/mcp` parses bodies only through `safe_json.parse_request`, which refuses half surrogate pairs, `NaN`/`Infinity`, overflowing numbers and nesting deeper than `safe_json.MAX_DEPTH` before anything is stored; never go back to a bare `json.loads` there. Reviewer responses built from stored rows go through `safe_json.clean`, so one bad row cannot make them fail.
9. **Hold modes** (`ESCROW_HOLD_MODE`). In `wait` mode a held call runs only inside the request that is waiting for it; if that request is cancelled (client disconnect, shutdown) the action is REJECTED. In `async` mode the approved call runs in the background from the stored request (`execute_approved_async`), and `escrow_get_result` only shows an action to the agent that submitted it (or an admin). Never execute an async action that is not `APPROVED`.
10. **No secrets in URLs or logs.** `?api_key=` is accepted only on `/api/events`. Don't log keys, tokens or full tool arguments at INFO level.
11. **Agent signatures** (`ESCROW_AGENT_SIGNATURES`, `proxy/agent_identity.py`). The check runs on the raw body before anything reads it. Every failure returns a reason and is audited; nothing an agent sends may raise. The one-time number is spent in the database, and only after the signature is good. A signing key counts only with the API key of the agent it is registered for. Only an admin registers or revokes a signing key, only the public half is ever accepted, and a revoked key never comes back. An unknown mode refuses to start. Signatures never replace holding a risky call.
12. **A decision is for the call the reviewer chose, with everything they approve in sight.** The dashboard keeps the selected call by its id, never by its place in the list, and selects nothing by itself (`web/src/keys.ts`, `web/src/keys.test.ts`). Whatever reaches the tool besides `arguments` is shown on the card too (`_extra_inputs` in `proxy/proxy_engine.py`). A page prints only `shown`, the text the server makes for it: JavaScript rounds long numbers, and a browser hides some characters (`test_what_the_reviewer_sees.py`).
13. **Nobody approves their own call.** `_refusal` in `proxy/routes_ui.py` compares the label of the reviewer's key with `submitted_by`, in the same transaction as the decision and only after `db.record_problem`. A new way to approve (Slack buttons, say) goes through the same check. Dev mode without keys is the only exception (`test_own_calls.py`).

## Project map

| Area | File |
|---|---|
| `/mcp` routing, method allowlist, middleware order | `proxy/main.py` |
| Hold / wait / execute | `proxy/proxy_engine.py` |
| Upstream MCP client (Streamable HTTP, SSE) | `proxy/forwarder.py` |
| Request body parsing, values refused at the door, cleaning stored rows for display | `proxy/safe_json.py` |
| Keys and roles | `proxy/auth.py` |
| Agent signing keys, signature checks | `proxy/agent_identity.py` |
| Local signer run beside an agent (never forwards the agent's own `Authorization`; `127.0.0.1` only) | `proxy/signer.py`, and the same thing as one Go program in `signer/main.go`. Change both together: `signer/main_test.go` pins the signed bytes to the Python code |
| Risk classifier + rules | `proxy/config.py`, `proxy/arg_rules.py`, `proxy/policies.yaml` |
| Storage, audit chain | `proxy/db.py` |
| Reviewer API, export, metrics route | `proxy/routes_ui.py` |
| Settings, startup checks | `proxy/settings.py` |
| Dashboard | `web/src/app/page.tsx`, `web/src/components/`, `web/src/keys.ts` (what a key press does), and `web/index.html`, the version that needs no build: change both |

## Commands

```bash
make install    # venv + Python dev deps + web deps
make dev        # proxy (dev mode) + fake MCP server, http://127.0.0.1:4000
make demo       # in another terminal: demo agent sends safe + risky calls
make test       # unit tests
make e2e        # end-to-end: real proxy + fake upstream processes
make lint       # ruff + pyright
make check      # everything CI runs
```

## Known limits (don't "fix" by accident)

- Single instance only: held calls wait in process memory, and startup rejects stale `PENDING` rows. Don't add multiple workers.
- The middleware order in `main.py` matters: auth is added first so CORS wraps it.
- Keep `--timeout-graceful-shutdown` on the uvicorn command (Dockerfile, `proxy/__main__.py`, `test_e2e.py`). Without it a restart hangs while any action is held.
