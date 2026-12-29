"""Settings: what an operator writes down is what the proxy does, or it does not start."""

import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from proxy import auth, main, settings

ROOT = Path(__file__).parent
NAMES = r"(?:ESCROW|MCP|PAGERDUTY|SLACK|NOTIFICATION|DASHBOARD|FORWARDED)_[A-Z_]+"
# Read by the program on the agent's machine, or by `python -m proxy` only.
NOT_FOR_THE_CONTAINER = {"ESCROW_HOST", "ESCROW_PORT", "ESCROW_RELOAD"}
# Read by Docker Compose itself.
FOR_COMPOSE = {"ESCROW_BIND", "ESCROW_DOMAIN"}


def _example() -> dict[str, str]:
    lines = (ROOT / ".env.example").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if re.match(r"[A-Z_]+=", line))


def _real_keys() -> str:
    """The example keys, with a real secret in place of each published one."""
    return re.sub(r"sk_CHANGE_ME_(\d)", r"sk_0123456789abcdef\1", _example()["ESCROW_KEYS"])


# --- every setting takes effect -----------------------------------------------------------------


def test_every_setting_reaches_the_container_and_is_documented():
    """Regression: six settings in .env.example were not passed on by docker-compose.yml, so
    ESCROW_AGENT_SIGNATURES=required in .env did nothing."""
    code = "".join(p.read_text() for p in (ROOT / "proxy").glob("*.py") if p.name != "signer.py")
    read = set(re.findall(rf'"({NAMES})"', code)) - NOT_FOR_THE_CONTAINER
    passed_on = set(re.findall(rf"^ +- ({NAMES})=\$\{{\1:-", (ROOT / "docker-compose.yml").read_text(), re.M))
    example = set(re.findall(rf"^(?:# )?({NAMES})=", (ROOT / ".env.example").read_text(), re.M)) - FOR_COMPOSE
    readme = set(re.findall(rf"`({NAMES})`", (ROOT / "README.md").read_text()))

    assert {"ESCROW_AGENT_SIGNATURES", "ESCROW_HOLD_TIMEOUT", "MCP_UPSTREAM_TIMEOUT"} <= read
    assert read <= passed_on, "docker-compose.yml"
    assert example <= passed_on, "docker-compose.yml"
    assert read - {"ESCROW_MODE", "ESCROW_API_KEY", "ESCROW_LOG_LEVEL"} <= example, ".env.example"
    assert read <= readme, "README.md"


def test_the_example_file_starts_once_the_keys_are_real(monkeypatch):
    """As it is, blanks included, as with `docker run --env-file`."""
    for name, value in {**_example(), "ESCROW_KEYS": _real_keys(), "ESCROW_MODE": "production"}.items():
        monkeypatch.setenv(name, value)
    settings.validate_startup()
    assert settings.auto_approve_mode() == "verbs" and settings.agent_signature_mode() == "off"


def test_blank_means_the_default(monkeypatch):
    for name in (*settings._CHOICES, *settings._SECONDS, "ESCROW_MAX_BODY_BYTES", "ESCROW_MODE"):
        monkeypatch.setenv(name, "  ")
    monkeypatch.setenv("ESCROW_KEYS", "bot:agent:0123456789abcdef")
    monkeypatch.setenv("MCP_UPSTREAM_URL", "http://up/mcp")
    settings.validate_startup()
    assert (settings.mode(), settings.hold_mode(), settings.auto_approve_mode()) == ("production", "wait", "verbs")
    assert (settings.rejection_style(), settings.agent_signature_mode()) == ("error", "off")
    assert (settings.hold_timeout(), settings.upstream_timeout(), settings.heartbeat_seconds()) == (300, 30, 15)
    assert settings.max_body_bytes() == settings.DEFAULT_MAX_BODY_BYTES
    assert settings.log_level() == "INFO"  # regression: blank stopped the start without a reason


@pytest.mark.parametrize(
    "name, value",
    [
        ("ESCROW_HOLD_MODE", "asynch"),
        ("ESCROW_HOLD_TIMEOUT", "5m"),
        ("ESCROW_HOLD_TIMEOUT", "0"),
        ("ESCROW_HOLD_TIMEOUT", "-1"),
        ("ESCROW_HOLD_TIMEOUT", "nan"),
        ("MCP_UPSTREAM_TIMEOUT", "inf"),
        ("MCP_UPSTREAM_TIMEOUT", "30s"),
        ("ESCROW_HEARTBEAT_SECONDS", "often"),
        ("ESCROW_LOG_LEVEL", "loud"),
        # With one of these no signature can ever fit.
        ("ESCROW_PUBLIC_AUTHORITY", "https://escrow.example.com"),
        ("ESCROW_PUBLIC_AUTHORITY", "escrow.example.com/mcp"),
        ("ESCROW_PUBLIC_AUTHORITY", "escrow.example.com:port"),
        ("MCP_UPSTREAM_URL", "mcp.example.com/mcp"),
        ("MCP_UPSTREAM_URL", "ftp://mcp.example.com/mcp"),
        ("MCP_UPSTREAM_URL", "https:///mcp"),
        ("MCP_UPSTREAM_URL", "https://mcp.example.com:99999/mcp"),
        ("MCP_UPSTREAM_URL", "https://mcp.example.com:port/mcp"),
    ],
)
def test_a_value_that_means_nothing_stops_the_start(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(settings.ConfigError, match=name):
        settings.validate_startup()


def test_an_upstream_address_is_not_repeated_in_the_message(monkeypatch):
    monkeypatch.setenv("MCP_UPSTREAM_URL", "htps://user:password@mcp.example.com/mcp")
    with pytest.raises(settings.ConfigError) as refused:
        settings.validate_startup()
    assert "password" not in str(refused.value)


@pytest.mark.parametrize(
    "host", ["escrow.example.com", "Escrow.Example.com:8443", "10.0.0.5", "[::1]:4000", "escrow_1"]
)
def test_a_host_with_or_without_a_port_is_fine(monkeypatch, host):
    monkeypatch.setenv("ESCROW_PUBLIC_AUTHORITY", host)
    settings.validate_startup()


def test_a_blank_upstream_is_no_upstream(monkeypatch):
    monkeypatch.setenv("ESCROW_KEYS", "bot:agent:0123456789abcdef")
    monkeypatch.setenv("ESCROW_MODE", "production")
    monkeypatch.setenv("MCP_UPSTREAM_URL", "  ")
    with pytest.raises(settings.ConfigError, match="MCP_UPSTREAM_URL is not set"):
        settings.validate_startup()


# --- keys ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["dev", "production"])
@pytest.mark.parametrize(
    "keys, why",
    [
        ("bot:agent:sk_first|alice:aprover:sk_second", "entry 2 of ESCROW_KEYS has a role"),
        ("sk_first", "entry 1 of ESCROW_KEYS is not label:role:key"),
        ("bot:agent:", "entry 1 of ESCROW_KEYS is not label:role:key"),
        (":agent:sk_first", "entry 1 of ESCROW_KEYS is not label:role:key"),
        ("bot:sk_first:agent", "entry 1 of ESCROW_KEYS has a role"),
        ("bot:agent:sk_first|alice:admin:sk_first", "entry 2 of ESCROW_KEYS has the same key as entry 1"),
        ("bot:agent:sk_first,alice:approver:sk_second", "entry 1 of ESCROW_KEYS has another entry inside its key"),
        ("bot:agent:sk_first\nalice:approver:sk_second", "entry 1 of ESCROW_KEYS has another entry inside its key"),
        ("System:approver:sk_first", "entry 1 of ESCROW_KEYS has a label that the record uses"),
        ("unknown:approver:sk_first", "entry 1 of ESCROW_KEYS has a label that the record uses"),
    ],
)
def test_a_mistyped_key_entry_stops_the_start_and_shows_no_key(monkeypatch, mode, keys, why):
    monkeypatch.setenv("ESCROW_MODE", mode)
    monkeypatch.setenv("MCP_UPSTREAM_URL", "http://up/mcp")
    monkeypatch.setenv("ESCROW_KEYS", keys)
    with pytest.raises(settings.ConfigError) as refused:
        settings.validate_startup()
    assert why in str(refused.value)
    assert "sk_" not in str(refused.value)


def test_two_keys_for_one_label_are_fine(monkeypatch):
    """How a key is changed without a gap: old and new next to each other."""
    monkeypatch.setenv("ESCROW_KEYS", "bot:agent:sk_old | bot:agent:sk_new |")
    settings.validate_startup()
    assert [info.label for info in auth.load_keys().values()] == ["bot", "bot"]


def test_an_agent_that_could_never_sign_is_named_when_signatures_are_on(monkeypatch):
    monkeypatch.setenv("ESCROW_KEYS", "billing bot:agent:sk_first|Ann Lee:approver:sk_second")
    settings.validate_startup()
    monkeypatch.setenv("ESCROW_AGENT_SIGNATURES", "warn")
    with pytest.raises(settings.ConfigError, match="entry 1 of ESCROW_KEYS is an agent that can never sign") as refused:
        settings.validate_startup()
    assert "entry 2" not in str(refused.value)  # a reviewer does not sign


def test_the_published_example_keys_do_not_work_in_production(monkeypatch):
    monkeypatch.setenv("MCP_UPSTREAM_URL", "http://up/mcp")
    monkeypatch.setenv("ESCROW_KEYS", _example()["ESCROW_KEYS"])
    settings.validate_startup()  # dev mode
    monkeypatch.setenv("ESCROW_MODE", "production")
    with pytest.raises(settings.ConfigError, match="published example"):
        settings.validate_startup()


def test_weak_settings_are_named_at_the_start(monkeypatch, caplog):
    # In entry 3 label and key are swapped. Regression: the log showed the "label" of a short key.
    monkeypatch.setenv("ESCROW_KEYS", "bot:agent:short|alice:approver:0123456789abcdef|sk_0123456789abcdef:viewer:vik")
    monkeypatch.setenv("ESCROW_API_KEY", "shorter")
    monkeypatch.setenv("ESCROW_AGENT_SIGNATURES", "required")
    main._warn_about_weak_settings()
    events = {r.getMessage(): r for r in caplog.records}
    assert set(events) == {"audit.no_key", "auth.short_key", "agent.signature_any_host"}
    assert events["auth.short_key"].which == ["entry 1 of ESCROW_KEYS", "entry 3 of ESCROW_KEYS", "ESCROW_API_KEY"]
    assert "sk_" not in json.dumps([vars(r) for r in caplog.records], default=str)
    caplog.clear()
    monkeypatch.delenv("ESCROW_API_KEY")
    monkeypatch.setenv("ESCROW_KEYS", "bot:agent:0123456789abcdef")
    monkeypatch.setenv("ESCROW_PUBLIC_AUTHORITY", "escrow.example.com")
    for weak in ("x", "   ", "sk_CHANGE_ME_0123456789"):
        monkeypatch.setenv("ESCROW_AUDIT_KEY", weak)
        main._warn_about_weak_settings()
        assert [r.getMessage() for r in caplog.records] == ["audit.weak_key" if weak.strip() else "audit.no_key"]
        caplog.clear()
    monkeypatch.setenv("ESCROW_AUDIT_KEY", "0123456789abcdef")
    main._warn_about_weak_settings()
    assert not caplog.records


async def test_a_wrong_key_leaves_a_line_in_the_log_without_the_key(monkeypatch, caplog):
    monkeypatch.setenv("ESCROW_KEYS", "vik:viewer:0123456789abcdef")
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://testserver") as client:
        with caplog.at_level(logging.WARNING, logger="escrow"):
            assert (await client.get("/api/pending", headers={"X-Api-Key": "sk_guess"})).status_code == 403
            assert (await client.get("/api/pending")).status_code == 401  # nobody signed in yet
    (line,) = caplog.records
    assert (line.getMessage(), line.ip_address) == ("auth.refused", "127.0.0.1")
    assert "sk_guess" not in json.dumps(vars(line), default=str)


# --- everybody is admin in dev mode without keys ------------------------------------------------


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "my-laptop.local", ""])
def test_open_access_is_for_this_computer_only(monkeypatch, host):
    with pytest.raises(settings.ConfigError, match="everybody who can reach"):
        settings.refuse_open_access(host)
    monkeypatch.setenv("ESCROW_KEYS", "bot:agent:0123456789abcdef")
    settings.refuse_open_access(host)


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "localhost"])
def test_open_access_on_this_computer_is_what_dev_mode_is_for(host):
    settings.refuse_open_access(host)


def test_python_m_proxy_does_not_open_an_admin_door_to_the_network(tmp_path):
    env = {**os.environ, "ESCROW_HOST": "0.0.0.0", "DB_PATH": str(tmp_path / "x.db")}
    run = subprocess.run([sys.executable, "-m", "proxy"], env=env, capture_output=True, text=True, timeout=30)
    assert run.returncode == 1 and "Refusing to start: without API keys" in run.stderr
    assert "Traceback" not in run.stderr and not (tmp_path / "x.db").exists()
