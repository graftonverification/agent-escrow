from __future__ import annotations

import hmac
import os
import re
from dataclasses import dataclass

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import db, settings
from .logs import log

_PUBLIC_PREFIXES = ("/ui", "/health", "/docs", "/openapi.json", "/redoc")
_VALID_ROLES = ("agent", "viewer", "approver", "admin")
_SENDING_ROLES = ("agent", "admin")
_APPROVING_ROLES = ("approver", "admin")

# Only an agent with a label like this can have a signing key (see agent_identity.register).
SIGNING_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# Part of every key in .env.example, so everybody knows them.
EXAMPLE_KEY = "CHANGE_ME"
SHORT_KEY = 16

# EventSource can't send headers, so the SSE stream is the only endpoint that
# accepts the key as ?api_key=.  Everywhere else a key in the URL is ignored,
# so keys don't end up in access logs or browser history.
_QUERY_KEY_PATHS = ("/api/events",)


@dataclass
class _KeyInfo:
    label: str
    role: str


def load_keys() -> dict[str, _KeyInfo]:
    """Parse ESCROW_KEYS (pipe-separated label:role:key triples) and the
    legacy ESCROW_API_KEY (treated as admin) into a lookup table."""
    keys: dict[str, _KeyInfo] = {}

    for entry in os.environ.get("ESCROW_KEYS", "").split("|"):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":", 2)
        if len(parts) == 3:
            label, role, key = (p.strip() for p in parts)
            if role in _VALID_ROLES and key:
                keys[key] = _KeyInfo(label=label, role=role)

    legacy = os.environ.get("ESCROW_API_KEY", "").strip()
    if legacy and legacy not in keys:
        keys[legacy] = _KeyInfo(label="legacy-admin", role="admin")

    return keys


# Kept for callers that used the old private name.
_load_keys = load_keys


def key_mistakes() -> list[str]:
    """What is wrong with ESCROW_KEYS. By number only: a mistyped entry can have its key anywhere."""
    mistakes: list[str] = []
    seen: dict[str, int] = {}
    signing = settings.agent_signature_mode() != "off"
    entries = [e.strip() for e in os.environ.get("ESCROW_KEYS", "").split("|") if e.strip()]
    for number, entry in enumerate(entries, 1):
        label, role, key = ([p.strip() for p in entry.split(":", 2)] + ["", "", ""])[:3]
        name = f"entry {number} of ESCROW_KEYS"
        if not (label and role and key):
            mistakes.append(f"{name} is not label:role:key")
        elif role not in _VALID_ROLES:
            mistakes.append(f"{name} has a role that is not one of {', '.join(_VALID_ROLES)}")
        elif label.lower() in db.NOT_A_REVIEWER:
            mistakes.append(f"{name} has a label that the record uses for 'no reviewer' (system or unknown)")
        elif re.search(rf":\s*({'|'.join(_VALID_ROLES)})\s*:", key):
            mistakes.append(f"{name} has another entry inside its key: only | separates entries")
        elif key in seen:
            mistakes.append(f"{name} has the same key as entry {seen[key]}")
        elif signing and role == "agent" and not SIGNING_LABEL.fullmatch(label):
            mistakes.append(
                f"{name} is an agent that can never sign (ESCROW_AGENT_SIGNATURES is on): its label may have "
                "only letters, digits, dot, dash and underscore, and at most 64 of them"
            )
        seen.setdefault(key, number)
    return mistakes


def short_keys() -> list[str]:
    """Which keys are short enough to guess.  By number only, as in `key_mistakes`: with label
    and key swapped, what looks like the label is the key."""
    entries = [e.strip().split(":", 2) for e in os.environ.get("ESCROW_KEYS", "").split("|") if e.strip()]
    short = [
        f"entry {number} of ESCROW_KEYS"
        for number, entry in enumerate(entries, 1)
        if len(entry[-1].strip()) < SHORT_KEY
    ]
    if 0 < len(os.environ.get("ESCROW_API_KEY", "").strip()) < SHORT_KEY:
        short.append("ESCROW_API_KEY")
    return short


def no_other_approver() -> bool:
    """True when the only name that sends calls is the only one that approves: every held call
    would time out, because nobody approves their own."""
    keys = load_keys().values()
    senders = {key.label for key in keys if key.role in _SENDING_ROLES}
    approvers = {key.label for key in keys if key.role in _APPROVING_ROLES}
    return len(approvers) == 1 and senders == approvers


def _lookup(keys: dict[str, _KeyInfo], token: str) -> _KeyInfo | None:
    """Constant-time comparison against every configured key."""
    found: _KeyInfo | None = None
    for key, info in keys.items():
        if hmac.compare_digest(key.encode(), token.encode()):
            found = info
    return found


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    hdr = request.headers.get("x-api-key", "").strip()
    if hdr:
        return hdr
    if request.url.path in _QUERY_KEY_PATHS:
        qp = request.query_params.get("api_key", "").strip()
        return qp or None
    return None


async def api_key_middleware(request: Request, call_next):
    """Authenticate every request and attach (role, key_label) to request.state.

    Precedence:
      CORS preflight (OPTIONS) → passed through (no credentials are sent)
      always-public paths      → role="public"
      no keys, dev mode        → role="admin"
      no keys, production      → 503 (misconfigured; never fail open)
      valid token              → role from key table
      missing token            → 401
      unknown token            → 403, and a line in the log
    """
    path = request.url.path

    if request.method == "OPTIONS":
        return await call_next(request)

    if path == "/" or any(path == p or path.startswith(p + "/") for p in _PUBLIC_PREFIXES):
        request.state.role = "public"
        request.state.key_label = ""
        return await call_next(request)

    keys = load_keys()
    if not keys:
        if settings.is_dev():
            request.state.role = "admin"
            request.state.key_label = "dev"
            return await call_next(request)
        return JSONResponse(
            status_code=503,
            content={"detail": "No API keys configured; refusing all requests in production mode."},
        )

    token = _extract_token(request)
    if not token:
        return JSONResponse(
            status_code=401,
            content={"detail": "Missing API key — use Authorization: Bearer <key> or X-Api-Key: <key>"},
        )

    info = _lookup(keys, token)
    if not info:
        # In the log only: anybody can cause this, and the audit log is never deleted.
        log.warning("auth.refused", extra={"ip_address": request.client.host if request.client else None})
        return JSONResponse(status_code=403, content={"detail": "Invalid API key"})

    request.state.role = info.role
    request.state.key_label = info.label
    return await call_next(request)


# ---------------------------------------------------------------------------
# FastAPI dependencies for route-level role enforcement
# ---------------------------------------------------------------------------


def _role(request: Request) -> str:
    # Default to no privileges if the middleware somehow didn't run.
    return getattr(request.state, "role", "public")


def is_own_call(request: Request, submitted_by: str | None) -> bool:
    """True when the call was sent with this key, or with another one that has the same label:
    the label is the name in the record.  Without keys (dev mode) everybody has the same name,
    and nobody could approve anything."""
    return submitted_by == request.state.key_label and bool(load_keys())


def require_viewer(request: Request) -> None:
    """viewer, approver, or admin."""
    if _role(request) not in ("viewer", "approver", "admin"):
        raise HTTPException(status_code=403, detail="viewer role or higher required")


def require_approver(request: Request) -> None:
    """approver or admin."""
    if _role(request) not in _APPROVING_ROLES:
        raise HTTPException(status_code=403, detail="approver role or higher required")


def require_admin(request: Request) -> None:
    if _role(request) != "admin":
        raise HTTPException(status_code=403, detail="admin role required")


def require_agent(request: Request) -> None:
    """agent or admin.  Human reviewer roles are intentionally excluded so a
    compromised reviewer key cannot trigger tool calls."""
    if _role(request) not in _SENDING_ROLES:
        raise HTTPException(status_code=403, detail="agent or admin role required")
