from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

from . import agent_identity as _agent_identity
from . import checkpoint as _checkpoint
from . import db
from . import metrics as _metrics
from . import receipt as _receipt
from . import safe_json as _safe_json
from . import settings as _settings
from .auth import SIGNING_LABEL, is_own_call, load_keys, require_admin, require_approver, require_viewer
from .db import get_audit_log, get_pending_actions, get_resolved_history
from .events import broadcast, subscribe
from .logs import log
from .notifications import notify_action_resolved, schedule
from .proxy_engine import execute_approved_async, resolve_waiter

router = APIRouter()


class ResolveRequest(BaseModel):
    action_id: str
    decision: str
    rejection_reason: str | None = None


@router.get("/api/pending", dependencies=[Depends(require_viewer)])
def list_pending(request: Request) -> JSONResponse:
    db.ensure_db()
    # Cleaned for display: one row that cannot be encoded must not hide every other row.
    rows = [
        {**action, "shown": _shown(action), "own_call": is_own_call(request, action["submitted_by"])}
        for action in _safe_json.clean(get_pending_actions())
    ]
    # A finished response: made from plain rows, a long call would keep every other request waiting.
    return JSONResponse(rows)


def _shown(action: dict) -> dict[str, str]:
    """What the pages print of a call, as finished text: an approval is for exactly this."""
    return {
        "tool_name": _safe_json.visible(action["tool_name"]),
        "reason": _safe_json.visible(action["reason"] or ""),
        "arguments": _safe_json.as_text(action["raw_arguments"]),
        "extra_inputs": _safe_json.as_text(action["extra_inputs"]) if action["extra_inputs"] else "",
    }


def _refusal(waiting: dict, decision: str, request: Request) -> str | None:
    """Why this decision cannot be taken: the call is not the one in the log, it was decided, or
    it would be approved by its own sender."""
    problem = db.record_problem(waiting)
    if not db.is_waiting(waiting["id"]):
        return f"{problem}. It cannot be decided any more."
    if decision != "APPROVED":
        return None
    if problem:
        return f"{problem}. It cannot be approved, only rejected."
    # Only now: the comparison above says that `submitted_by` is the name that sent it.
    if is_own_call(request, waiting["submitted_by"]):
        return f"this call was sent under the same name ({waiting['submitted_by']}). Somebody else has to approve it."
    return None


@router.post("/api/resolve", dependencies=[Depends(require_approver)])
async def resolve_action(req: ResolveRequest, request: Request):
    db.ensure_db()
    if req.decision not in ["APPROVED", "REJECTED"]:
        raise HTTPException(status_code=400, detail="Decision must be APPROVED or REJECTED")

    resolved_by = getattr(request.state, "key_label", None) or "unknown"
    rejection_reason = req.rejection_reason if req.decision == "REJECTED" else None
    # The reason is stored, audited and shown to reviewers and to the agent: refuse text that cannot be.
    if not _safe_json.encodable(req.action_id) or not _safe_json.encodable(rejection_reason):
        raise HTTPException(status_code=422, detail="The request holds text that cannot be stored.")

    client_ip = request.client.host if request.client else None
    refusal, updated = None, False
    refused = "action.approval_refused" if req.decision == "APPROVED" else "action.rejection_refused"
    # One step, so that nothing can change the call between the check and the decision.
    with db.transaction():
        waiting = db.get_action(req.action_id)
        if waiting and waiting["status"] == "PENDING":
            refusal = _refusal(waiting, req.decision, request)
        if refusal:
            db.insert_audit_log(
                refused,
                action_id=req.action_id,
                actor=resolved_by,
                ip_address=client_ip,
                detail={"why": refusal},
            )
        else:
            # The conditional UPDATE (WHERE status='PENDING') is the single point of
            # truth: exactly one reviewer wins, and the waiting agent reads the
            # decision from the database.  It is stored together with its audit entry,
            # before anything below lets the call go.
            updated = db.update_action_status(
                req.action_id, req.decision, rejection_reason, resolved_by=resolved_by, ip_address=client_ip
            )
    if refusal:
        log.error(refused, extra={"action_id": req.action_id, "why": refusal})
        raise HTTPException(status_code=409, detail=refusal[0].upper() + refusal[1:])
    if not updated:
        raise HTTPException(status_code=404, detail="Action not found or already resolved")

    if not resolve_waiter(req.action_id, req.decision, rejection_reason) and req.decision == "APPROVED":
        # Async mode: nobody is waiting, so run the approved call in the background.
        schedule(execute_approved_async(req.action_id, resolved_by, client_ip))
    broadcast("action_resolved", {"action_id": req.action_id, "status": req.decision})
    log.info(
        "action.approved" if req.decision == "APPROVED" else "action.rejected",
        extra={"action_id": req.action_id, "actor": resolved_by},
    )

    row = db.get_action(req.action_id) or {}
    schedule(
        notify_action_resolved(
            action_id=req.action_id,
            tool_name=row.get("tool_name", ""),
            status=req.decision,
            resolved_by=resolved_by,
        )
    )

    return {"status": "ok", "action_id": req.action_id, "resolved_as": req.decision, "resolved_by": resolved_by}


@router.get("/api/events", dependencies=[Depends(require_viewer)])
async def sse_events():
    """Server-Sent Events stream.  Auth handled by the middleware (including
    the ?api_key= query param, accepted only on this path)."""

    async def _stream():
        async for chunk in subscribe():
            yield chunk

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/history", dependencies=[Depends(require_viewer)])
def list_history(limit: int = Query(20, ge=1, le=1000)):
    db.ensure_db()
    return _safe_json.clean(get_resolved_history(limit))


@router.get("/api/audit", dependencies=[Depends(require_viewer)])
def list_audit(
    limit: int = Query(50, ge=1, le=1000),
    action_id: str | None = None,
    event_type: str | None = None,
):
    db.ensure_db()
    return _safe_json.clean(get_audit_log(limit=limit, action_id=action_id, event_type=event_type))


@router.get("/api/agent-identity", dependencies=[Depends(require_viewer)])
def agent_identity_overview(request: Request, limit: int = Query(25, ge=1, le=200)):
    """Whether agents must sign, which keys are registered, and the latest failed checks.

    Public keys are left out: the reviewer needs to know which agent has a key, not the key.
    """
    db.ensure_db()
    failures = []
    for event_type in ("agent.signature_rejected", "agent.signature_warning"):
        for row in get_audit_log(limit=limit, event_type=event_type):
            raw = row.get("detail")
            detail: dict = raw if isinstance(raw, dict) else {}
            failures.append(
                {
                    "id": row["id"],
                    "at": row["created_at"],
                    "agent": row.get("actor") or "",
                    "keyid": str(detail.get("keyid") or ""),
                    "reason": str(detail.get("reason") or ""),
                    "refused": event_type == "agent.signature_rejected",
                }
            )
    failures.sort(key=lambda f: f["id"], reverse=True)
    keys = [
        {
            "keyid": k["keyid"],
            "agent": k["label"],
            "registered_at": k["created_at"],
            "revoked_at": k["revoked_at"],
            "revoked_reason": k["revoked_reason"],
        }
        for k in db.list_agent_keys()
    ]
    return {
        "mode": _settings.agent_signature_mode(),
        "keys": keys,
        "failures": failures[:limit],
        # Labels only, never the API keys themselves: what a signing key can be registered for.
        "agents": sorted(
            {i.label for i in load_keys().values() if i.role == "agent" and SIGNING_LABEL.fullmatch(i.label)}
        ),
        "can_manage": getattr(request.state, "role", None) == "admin",
    }


class AgentKeyRequest(BaseModel):
    agent: str
    public_key: str


class AgentKeyRevokeRequest(BaseModel):
    reason: str


@router.post("/api/agent-keys", dependencies=[Depends(require_admin)], status_code=201)
def register_agent_key(req: AgentKeyRequest, request: Request):
    """Register an agent's public signing key. Only the public half ever comes here."""
    if len(req.public_key) > 4096:
        raise HTTPException(status_code=400, detail="that is not a public key in PEM form")
    if "PRIVATE KEY" in req.public_key:
        # Refuse without storing or echoing it; the person has to treat that key as exposed.
        raise HTTPException(
            status_code=400,
            detail="That is a private key. Paste the public key only, and make a new pair: this one has left the agent's machine.",
        )
    agent = req.agent.strip()
    if agent not in {info.label for info in load_keys().values() if info.role == "agent"}:
        raise HTTPException(status_code=400, detail="No agent API key has that label.")
    try:
        keyid = _agent_identity.register(
            req.public_key,
            agent,
            actor=getattr(request.state, "key_label", None) or "unknown",
            ip_address=request.client.host if request.client else None,
        )
    except _agent_identity.IdentityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    broadcast("agent_keys_changed", {})
    return {"keyid": keyid, "agent": agent}


@router.post("/api/agent-keys/{keyid}/revoke", dependencies=[Depends(require_admin)])
def revoke_agent_key(keyid: str, req: AgentKeyRevokeRequest, request: Request):
    """Stop accepting a signing key, at once. A revoked key stays listed and cannot be brought back."""
    if not req.reason.strip():
        raise HTTPException(status_code=400, detail="Say why the key is being revoked.")
    try:
        _agent_identity.revoke(
            keyid,
            req.reason,
            actor=getattr(request.state, "key_label", None) or "unknown",
            ip_address=request.client.host if request.client else None,
        )
    except _agent_identity.IdentityError as exc:
        raise HTTPException(status_code=404, detail="No key that is still in use has that id.") from exc
    broadcast("agent_keys_changed", {})
    return {"keyid": keyid, "revoked": True}


_EXPORT_COLUMNS = ["id", "created_at", "event_type", "action_id", "actor", "ip_address", "detail", "prev_hash", "hash"]


def _as_csv(pages: Iterable[list[dict]]) -> Iterator[str]:
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=_EXPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    yield text.getvalue()
    for page in pages:
        text.seek(0)
        text.truncate()
        for entry in page:
            if isinstance(entry.get("detail"), dict | list):
                entry["detail"] = json.dumps(entry["detail"], sort_keys=True)
            writer.writerow(entry)
        yield text.getvalue()


def _as_jsonl(pages: Iterable[list[dict]]) -> Iterator[str]:
    for page in pages:
        yield "".join(json.dumps(entry, default=str) + "\n" for entry in page)


@router.get("/api/audit/export", dependencies=[Depends(require_admin)])
def export_audit(
    format: str = Query("csv", pattern="^(csv|jsonl)$"),
    since: str | None = None,
    until: str | None = None,
    limit: int | None = Query(None, ge=1),
):
    """Download the audit log (oldest first) as CSV or JSON Lines, including
    each row's hash so the export can be checked against the chain.

    Every entry is in it unless you ask for less: `since` and `until` take a UTC time, or a
    date that then counts as the whole day; `limit` keeps only the newest entries."""
    db.ensure_db()
    pages = db.audit_log_pages(since=since, until=until, limit=limit)
    return StreamingResponse(
        # Escapes, rather than fails on, text that is not valid Unicode.
        (text.encode("utf-8", "backslashreplace") for text in (_as_csv if format == "csv" else _as_jsonl)(pages)),
        media_type="text/csv" if format == "csv" else "application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="escrow-audit.{format}"'},
    )


@router.get("/api/audit/checkpoint", dependencies=[Depends(require_admin)])
def audit_checkpoint(request: Request):
    """Sign the current head of the audit chain with the server's Ed25519 key.

    Hand the result to someone outside (an auditor, the system owner). It commits this
    server to the log as it stands now: a later export must still contain this row and hash.
    """
    db.ensure_db()
    if _checkpoint.signing_key_path() is None:
        raise HTTPException(status_code=409, detail="No audit signing key is configured (ESCROW_AUDIT_SIGNING_KEY)")
    # Recorded first, so the checkpoint covers the record of its own issue.
    db.insert_audit_log(
        "audit.checkpoint_issued",
        actor=getattr(request.state, "key_label", None) or "unknown",
        ip_address=request.client.host if request.client else None,
    )
    try:
        return _checkpoint.issue(db.audit_head())
    except _checkpoint.CheckpointError as exc:
        log.error("audit.checkpoint_failed", extra={"reason": str(exc)})
        raise HTTPException(status_code=500, detail="The audit checkpoint could not be signed") from exc


@router.get("/api/actions/{action_id}/receipt", dependencies=[Depends(require_viewer)])
def approval_receipt(action_id: str, request: Request):
    """A signed statement that a reviewer approved this exact call.

    For handing to whoever is asked to carry the action out. Only approved actions have one.
    """
    db.ensure_db()
    if _checkpoint.signing_key_path() is None:
        raise HTTPException(status_code=409, detail="No signing key is configured (ESCROW_AUDIT_SIGNING_KEY)")
    # One step: the call that was checked is the one that is signed, and no receipt leaves
    # without its audit entry.
    with db.transaction():
        action = db.get_action(action_id)
        if action is None:
            raise HTTPException(status_code=404, detail="Action not found")
        try:
            signed = _receipt.issue(action)
        except _receipt.NoReceipt as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except _receipt.ReceiptError as exc:
            log.error("receipt.failed", extra={"action_id": action_id, "reason": str(exc)})
            raise HTTPException(status_code=500, detail="The receipt could not be signed") from exc
        db.insert_audit_log(
            "action.receipt_issued",
            action_id=action_id,
            actor=getattr(request.state, "key_label", None) or "unknown",
            ip_address=request.client.host if request.client else None,
            detail={"arguments_sha256": signed["arguments_sha256"]},
        )
    return signed


@router.get("/api/audit/verify", dependencies=[Depends(require_admin)])
def verify_audit():
    """Recompute the audit hash chain, and report the first entry that was changed or is
    missing and every action that no longer says what the log says."""
    db.ensure_db()
    return db.verify_audit_chain()


@router.get("/metrics", dependencies=[Depends(require_viewer)])
def prometheus_metrics():
    db.ensure_db()
    return PlainTextResponse(
        _metrics.collect(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
