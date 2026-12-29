"""Runtime settings read from the environment.

ESCROW_MODE
    "production" (default) — refuses to start without API keys and an
    upstream MCP server; never fakes tool results.
    "dev" — no keys means open access, and a missing MCP_UPSTREAM_URL returns
    mock results.  `python -m proxy` and the test suite set this.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import re
from pathlib import Path

import httpx


def _value(name: str, default: str) -> str:
    """A setting, or its default when it is not set or left blank, as in a copied .env.example."""
    return os.environ.get(name, "").strip() or default


def mode() -> str:
    return _value("ESCROW_MODE", "production").lower()


def is_dev() -> bool:
    return mode() == "dev"


# Settings that are a number of seconds, and their defaults.  Startup refuses any other value.
_SECONDS = {"ESCROW_HOLD_TIMEOUT": 300.0, "ESCROW_HEARTBEAT_SECONDS": 15.0, "MCP_UPSTREAM_TIMEOUT": 30.0}


def _seconds(name: str) -> float:
    try:
        return float(_value(name, str(_SECONDS[name])))
    except ValueError:
        return _SECONDS[name]


def hold_timeout() -> float:
    """Seconds an action waits for a human before it is auto-rejected."""
    return _seconds("ESCROW_HOLD_TIMEOUT")


def upstream_url() -> str:
    """The MCP server that approved calls are sent to.  Empty when there is none."""
    return _value("MCP_UPSTREAM_URL", "")


def upstream_timeout() -> float:
    """Seconds to wait for the upstream's answer."""
    return _seconds("MCP_UPSTREAM_TIMEOUT")


DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024


def max_body_bytes() -> int:
    """Largest request body an agent may POST (ESCROW_MAX_BODY_BYTES).

    4 MiB by default: the official Python MCP SDK's own limit, and what the real
    MCP servers in our trials answer 413 for.  Without a limit an agent can write
    a body of any size into the action row *and* into the hash-chained audit log,
    which is never deleted.  A value below 1 KiB, or one that is not a number, is
    a configuration mistake and falls back to the default rather than wedging
    every request.
    """
    try:
        value = int(_value("ESCROW_MAX_BODY_BYTES", str(DEFAULT_MAX_BODY_BYTES)))
    except ValueError:
        return DEFAULT_MAX_BODY_BYTES
    return value if value >= 1024 else DEFAULT_MAX_BODY_BYTES


HOLD_MODES = ("wait", "async")


def hold_mode() -> str:
    """How a held tools/call is answered.

    "wait"  (default) keep the request open until a human decides.  Clients
            that accept SSE get a stream with progress notifications every
            ESCROW_HEARTBEAT_SECONDS, so clients that reset their timeout on
            progress stay connected.
    "async" answer at once with "held as act_…"; the agent calls the
            escrow_get_result tool to get the outcome.  Works with any client
            timeout.
            tools/list then shows no outputSchema, because the "held"
            answer is not the tool's output.
    """
    mode = _value("ESCROW_HOLD_MODE", "wait").lower()
    return mode if mode in HOLD_MODES else "wait"


AUTO_APPROVE_MODES = ("verbs", "listed")


def auto_approve_mode() -> str:
    """Which tool calls may run without a person (ESCROW_AUTO_APPROVE).

    "verbs"   (default) names on `always_allow`, plus names that start with a read verb
              ("get_user"). Convenient, but it trusts tool names to mean what they say.
    "listed"  only names on `always_allow`. Everything else is held, whatever it is called.

    In both modes an argument `allow` rule in the policy file lets the calls it matches through.
    An unrecognised value is treated as "listed": when in doubt, hold.
    """
    mode = _value("ESCROW_AUTO_APPROVE", "verbs").lower()
    return mode if mode in AUTO_APPROVE_MODES else "listed"


AGENT_SIGNATURE_MODES = ("off", "warn", "required")


def agent_signature_mode() -> str:
    """Whether agents must sign their requests (ESCROW_AGENT_SIGNATURES).

    "off"       (default) signatures are ignored.
    "warn"      a missing or bad signature is recorded and reported; the call goes on.
    "required"  a missing or bad signature is refused.

    An unrecognised value is treated as "required": when in doubt, refuse. Startup refuses
    such a value outright, so this only matters if the setting changes underneath a
    running process.
    """
    mode = _value("ESCROW_AGENT_SIGNATURES", "off").lower()
    return mode if mode in AGENT_SIGNATURE_MODES else "required"


REJECTION_STYLES = ("error", "tool_result")


def rejection_style() -> str:
    """How a held call that will not run is reported to the agent (wait mode).

    error        a JSON-RPC error (the default, and what earlier versions did). Most client
                 libraries raise an exception, which can end an agent's run.
    tool_result  a normal tool result marked isError, with the reviewer's reason as text, so
                 the model can read why and carry on.

    Either way the call does not run. An unknown value refuses to start (validate_startup).
    """
    style = _value("ESCROW_REJECTION_STYLE", "error").lower()
    return style if style in REJECTION_STYLES else "error"


def policy_path() -> Path | None:
    """The operator's own policy file (ESCROW_POLICY_PATH), or None for the shipped one.

    The named file replaces the shipped policy completely.  If it is missing, unreadable or
    has a mistake in it the proxy refuses to start; it never falls back to the shipped file.
    """
    raw = os.environ.get("ESCROW_POLICY_PATH", "").strip()
    if not raw:
        return None
    try:
        return Path(raw).expanduser()
    except RuntimeError:  # "~nobody/policy.yaml": no such user
        return Path(raw)  # not a file that exists, so loading it refuses


def public_authority() -> str:
    """The host agents sign, when it is not the Host header this process sees.

    Behind a proxy that rewrites the Host header, set ESCROW_PUBLIC_AUTHORITY to the host
    (and port, if not the default) that agents call.
    """
    return os.environ.get("ESCROW_PUBLIC_AUTHORITY", "").strip().lower()


def log_level() -> str:
    """How much is logged: a level as Python names them."""
    level = _value("ESCROW_LOG_LEVEL", "info").lower()
    return (level if level in _CHOICES["ESCROW_LOG_LEVEL"] else "info").upper()


def heartbeat_seconds() -> float:
    return max(1.0, _seconds("ESCROW_HEARTBEAT_SECONDS"))


def cors_origins() -> list[str]:
    """Origins allowed to call the API from a browser.

    ESCROW_CORS_ORIGINS is a comma-separated list.  Unset means the local
    Next.js dev server in dev mode, and same-origin only (the bundled
    dashboard) in production.  Never "*" by default: any website you visit
    could otherwise call a proxy running on your machine.
    """
    raw = os.environ.get("ESCROW_CORS_ORIGINS")
    if raw is None:
        return ["http://localhost:3000", "http://127.0.0.1:3000"] if is_dev() else []
    return [o.strip() for o in raw.split(",") if o.strip()]


class ConfigError(RuntimeError):
    pass


# Settings with a fixed set of values.  The first one is the default.
_CHOICES = {
    "ESCROW_HOLD_MODE": HOLD_MODES,
    "ESCROW_AUTO_APPROVE": AUTO_APPROVE_MODES,
    "ESCROW_REJECTION_STYLE": REJECTION_STYLES,
    "ESCROW_AGENT_SIGNATURES": AGENT_SIGNATURE_MODES,
    "ESCROW_LOG_LEVEL": ("info", *(n.lower() for n in logging.getLevelNamesMapping() if n not in ("INFO", "NOTSET"))),
}


def _check_values() -> None:
    """Refuse a value that means nothing: running on the default instead would go unnoticed."""
    for name, allowed in _CHOICES.items():
        value = _value(name, allowed[0]).lower()
        if value not in allowed:
            raise ConfigError(f"Refusing to start: {name} must be one of {', '.join(allowed)}, not {value!r}.")
    for name, default in _SECONDS.items():
        value = _value(name, str(default))
        try:
            usable = 0 < float(value) < math.inf
        except ValueError:
            usable = False
        if not usable:
            raise ConfigError(f"Refusing to start: {name} must be a number of seconds above 0, not {value!r}.")
    # The addresses are not repeated: one can have a password in it.
    if upstream_url() and not _is_web_address(upstream_url()):
        raise ConfigError(
            "Refusing to start: MCP_UPSTREAM_URL must be a whole address, such as https://mcp.example.com/mcp."
        )
    if public_authority() and not _HOST_AND_PORT.fullmatch(public_authority()):
        raise ConfigError(
            "Refusing to start: ESCROW_PUBLIC_AUTHORITY must be the host alone, or host:port, such as "
            "escrow.example.com. With https:// or a path in it no signature could ever fit."
        )


_HOST_AND_PORT = re.compile(r"([a-z0-9._-]+|\[[0-9a-f:.]+\])(:\d{1,5})?")


def _is_web_address(text: str) -> bool:
    try:
        url = httpx.URL(text)
    except httpx.InvalidURL:
        return False
    return url.scheme in ("http", "https") and bool(url.host) and (url.port is None or 0 < url.port < 65536)


def refuse_open_access(host: str) -> None:
    """Without API keys everybody is admin in dev mode, so only this computer may reach the proxy."""
    from .auth import load_keys  # local import to avoid a cycle

    try:
        this_computer = ipaddress.ip_address(host).is_loopback
    except ValueError:
        this_computer = host == "localhost"
    if is_dev() and not load_keys() and not this_computer:
        raise ConfigError(
            f"Refusing to start: without API keys everybody who can reach {host} would be admin. "
            "Set ESCROW_KEYS, or leave ESCROW_HOST at 127.0.0.1."
        )


def validate_startup() -> None:
    """Fail fast on unsafe production configuration."""
    from . import checkpoint  # local import to avoid a cycle

    # In every mode: a configured signing key that cannot be loaded is a mistake to fix now,
    # not when an auditor asks for a checkpoint.
    try:
        checkpoint.validate_startup()
    except checkpoint.CheckpointError as exc:
        raise ConfigError(f"Refusing to start: {exc}.") from exc
    # In every mode: the policy decides what runs without a person.  Read it now, from where
    # the operator said it is, and stop if it is missing or wrong.
    from . import config  # local import to avoid a cycle

    try:
        config.load_policy()
    except config.PolicyError as exc:
        raise ConfigError(f"Refusing to start: {exc}.") from exc
    _check_values()
    from . import auth  # local import to avoid a cycle

    # In every mode: an entry that is dropped is an agent or a reviewer who cannot get in, and
    # in dev mode, with no other entry left, a proxy where everybody is admin.
    mistakes = auth.key_mistakes()
    if mistakes:
        raise ConfigError("Refusing to start: " + "; ".join(mistakes) + ".")
    if is_dev():
        return

    problems = []
    keys = auth.load_keys()
    if not keys:
        problems.append("no API keys configured (set ESCROW_KEYS or ESCROW_API_KEY)")
    if any(auth.EXAMPLE_KEY in key for key in keys):
        problems.append("an API key is still the published example from .env.example")
    if not upstream_url():
        problems.append("MCP_UPSTREAM_URL is not set, so approved actions could not run")
    if problems:
        raise ConfigError(
            "Refusing to start in production mode: "
            + "; ".join(problems)
            + ".  Set ESCROW_MODE=dev for local development."
        )
