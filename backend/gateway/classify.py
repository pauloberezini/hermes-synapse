"""Classify a tool call as allow, deny, or approval.

Unknown names, mcp__* tools, and letter-case variants of risky tools never
auto-allow. Read-only host builtins are an explicit allowlist (env-overridable).
"""

from __future__ import annotations

import os
import unicodedata

from backend.governance import HIGH_RISK_TOOLS, _high_risk_names

# Claude Code built-ins. They do not go through an MCP proxy.
CLAUDE_HIGH_RISK_TOOLS = frozenset({
    "Bash",
    "Edit",
    "Write",
    "NotebookEdit",
    "MultiEdit",
    "WebFetch",
    "WebSearch",
    "Task",
})

# Cursor agent names from https://cursor.com/docs/hooks (not exercised in this VM).
CURSOR_HIGH_RISK_TOOLS = frozenset({
    "Shell",
    "Write",
    "Delete",
})

# Host builtins that may auto-allow. Override with HERMES_GATEWAY_SAFE_TOOLS.
SAFE_TOOLS_DEFAULT = frozenset({
    "Read",
    "Grep",
    "Glob",
    "LS",
})
SAFE_TOOLS_ENV = "HERMES_GATEWAY_SAFE_TOOLS"

DECISION_ALLOW = "allow"
DECISION_DENY = "deny"
DECISION_APPROVAL = "approval"


def _has_embedded_control(name: str) -> bool:
    return any(unicodedata.category(c) == "Cc" for c in name)


def normalize_tool_name(name: str | None) -> str | None:
    """Strip surrounding whitespace. Empty or remaining control chars → None (deny)."""
    if not isinstance(name, str):
        return None
    stripped = name.strip()
    if not stripped or _has_embedded_control(stripped):
        return None
    return stripped


def safe_tools() -> frozenset[str]:
    raw = os.environ.get(SAFE_TOOLS_ENV)
    if raw is None or not str(raw).strip():
        return SAFE_TOOLS_DEFAULT
    return frozenset(p.strip() for p in str(raw).split(",") if p.strip())


def _casefold_in(name: str, names: frozenset[str] | set[str]) -> bool:
    folded = name.casefold()
    return any(n.casefold() == folded for n in names)


def _risky_names() -> frozenset[str]:
    return frozenset(
        _high_risk_names() | HIGH_RISK_TOOLS | CLAUDE_HIGH_RISK_TOOLS | CURSOR_HIGH_RISK_TOOLS
    )


def mcp_annotations_need_approval(annotations: dict | None) -> bool:
    """Same rule as ``mcp_tool_needs_approval``, without the global registry.

    Omitted annotations follow MCP defaults: readOnlyHint false, destructiveHint true.
    Opt out with readOnlyHint true or destructiveHint false.
    """
    ann = annotations or {}
    if ann.get("readOnlyHint") is True:
        return False
    return ann.get("destructiveHint", True) is not False


def classify(
    name: str,
    annotations: dict | None = None,
    *,
    known_mcp: bool = False,
) -> str:
    """Return allow, deny, or approval. Unknown names never return allow."""
    normalized = normalize_tool_name(name)
    if normalized is None:
        return DECISION_DENY
    if normalized.casefold().startswith("mcp__"):
        return DECISION_APPROVAL
    if _casefold_in(normalized, _risky_names()):
        return DECISION_APPROVAL
    if known_mcp:
        return DECISION_APPROVAL if mcp_annotations_need_approval(annotations) else DECISION_ALLOW
    if _casefold_in(normalized, safe_tools()):
        return DECISION_ALLOW
    return DECISION_APPROVAL


def needs_approval(
    name: str,
    annotations: dict | None = None,
    *,
    known_mcp: bool = False,
) -> bool:
    """True when the gateway/hook must create or match an ApprovalQueue row."""
    return classify(name, annotations, known_mcp=known_mcp) == DECISION_APPROVAL
