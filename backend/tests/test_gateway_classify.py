import hashlib

import pytest

from backend.gateway.classify import (
    CLAUDE_HIGH_RISK_TOOLS,
    mcp_annotations_need_approval,
    needs_approval,
)
from backend.gateway.decide import decide
from backend.governance import ApprovalQueue, HIGH_RISK_TOOLS


def _effect(name: str, **kwargs) -> str:
    sid = "cls_" + hashlib.sha256(repr(name).encode()).hexdigest()[:16]
    return decide(sid, name, {"probe": True}, wait=False, **kwargs).effect


def test_high_risk_tools_are_gated():
    for name in ("execute_command", "execute_code", "clear_decision_logs"):
        assert name in HIGH_RISK_TOOLS
        assert needs_approval(name) is True


def test_claude_builtins_are_gated_even_when_not_mcp():
    assert "Bash" not in HIGH_RISK_TOOLS
    for name in CLAUDE_HIGH_RISK_TOOLS:
        assert needs_approval(name) is True
    assert needs_approval("Read") is False
    assert needs_approval("Grep") is False


def test_mcp_annotation_defaults_and_opt_out():
    assert mcp_annotations_need_approval(None) is True
    assert mcp_annotations_need_approval({}) is True
    assert mcp_annotations_need_approval({"readOnlyHint": True}) is False
    assert mcp_annotations_need_approval({"destructiveHint": False}) is False
    assert mcp_annotations_need_approval({"readOnlyHint": False}) is True


def test_known_mcp_uses_annotations_unknown_host_name_needs_approval():
    assert needs_approval("search", {"readOnlyHint": True}, known_mcp=True) is False
    assert needs_approval("search", {}, known_mcp=True) is True
    assert needs_approval("search", {}, known_mcp=False) is True


@pytest.mark.parametrize(
    "name",
    [
        "bash",
        "BASH",
        "Bash ",
        "mcp__github__delete_repo",
        "Task",
        "WebFetch",
        "WebSearch",
        "bAsH",
        "  WebFetch  ",
        "task",
        "fnord_tool_xyz",
        "definitely-not-a-tool",
        "Ваsh",
        "Βash",
        "Bash\u200b",
        "\tBash\t",
    ],
)
def test_unknown_or_cased_never_allow(name):
    assert _effect(name) != "allow"
    assert needs_approval(name) is True


@pytest.mark.parametrize("name", ["Read", "Grep", "Glob", "LS", "read", "GREP", " glob "])
def test_allowlisted_read_tools_still_allow(name):
    assert _effect(name) == "allow"
    assert needs_approval(name) is False


@pytest.mark.parametrize(
    "name",
    ["", "   ", "\x00", "Read\x00", "Bash\x07", "\x1bGrep", "LS\x7f"],
)
def test_empty_or_control_chars_deny(name):
    d = decide("cls_ctrl", name, {"probe": True}, wait=False)
    assert d.effect == "deny"
    assert d.effect != "allow"


def test_case_variant_of_risky_matches_canonical():
    assert _effect("bash") == _effect("Bash")
    assert _effect("BASH") == _effect("Bash")
    assert _effect("Bash ") == _effect("Bash")
    assert _effect("bash") != "allow"


def test_mcp_prefix_never_allows_even_with_readonly_hint():
    assert _effect("mcp__github__delete_repo", annotations={"readOnlyHint": True}) != "allow"


def test_safe_tools_env_replaces_default(monkeypatch):
    monkeypatch.setenv("HERMES_GATEWAY_SAFE_TOOLS", "Read")
    assert _effect("Read") == "allow"
    assert _effect("Grep") != "allow"
    assert _effect("Glob") != "allow"


def test_allowlist_cannot_weaken_risky_tool(monkeypatch):
    monkeypatch.setenv("HERMES_GATEWAY_SAFE_TOOLS", "Bash,Read")
    assert _effect("Bash") != "allow"
    assert _effect("bash") != "allow"


def test_case_variant_approval_binds_exact_name_once():
    payload = {"command": "echo bind"}
    first = decide("s_bind_bash", "bash", payload, wait=False)
    assert first.effect == "pending"
    ApprovalQueue.resolve(first.request_id, "APPROVED")
    second = decide("s_bind_bash", "bash", payload, wait=False)
    assert second.effect == "allow"
    canonical = decide("s_bind_bash", "Bash", payload, wait=False)
    assert canonical.effect != "allow"
    replay = decide("s_bind_bash", "bash", payload, wait=False)
    assert replay.effect != "allow"
    assert replay.request_id != first.request_id

