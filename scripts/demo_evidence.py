#!/usr/bin/env python3
"""Assemble or verify docs/demo/evidence/.

No backend/frontend edits. Uses the demo export zip as-is, plus a byte copy
of scripts/verify_decision_log.py on a clean copy and a tampered copy.

Default (`make evidence`): if a committed pack is already in the folder,
verify it and exit non-zero on drift. Do not rewrite.

`--force-rebuild` / `make evidence-rebuild`: assemble from a demo export.
`--repack` / `make evidence-repack`: rewrite only MANIFEST.json and the
sample zip from files already on disk.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

OUT_DEFAULT = _ROOT / "docs" / "demo" / "evidence"
SAMPLE_ZIP = "hermes-evidence-sample.zip"
DECISION_ZIP = "decision-log.zip"
TAMPER_ZIP = "decision-log.tampered.zip"
KEEP_ON_CLEAR = frozenset(
    {
        "SPEC.md",
        "README.md",
        "SUMMARY.md",
        "SUMMARY.pdf",
        DECISION_ZIP,
        TAMPER_ZIP,
    }
)
KEEP_DIRS = frozenset({"src"})
ZIP_SKIP_NAMES = frozenset({SAMPLE_ZIP, "SPEC.md", "APPLY.md"})
ZIP_SKIP_DIRS = frozenset({"src"})
BANNED = (
    "/agent/repos",
    "/agent",
    "/home",
    "/workspace",
    "/Users",
    "cursor.com/agents",
    "@gmail.com",
    "sk-",
    "Bearer",
    "token",
    "password",
    "ed25519",
    "audit-log",
)
CALL_FIELDS = (
    "seq",
    "request_id",
    "tool",
    "decision",
    "event",
    "actor_subject",
    "actor_roles",
    "auth_method",
    "reason",
    "occurred_at",
    "payload_sha256",
    "synthetic",
    "role_status",
)
KNOWN_LIMITS = """\
1. RBAC is not wired. The approve endpoint does not check roles. Any logged-in session can approve. Each decision records the approver's subject and login method, with the roles.
2. The log is tamper-evident when you pin its head hash. This sample pack does not include signed checkpoints; the zip log carries no signatures.
3. No SOC 2 or other certification. One maintainer. No named customers.
4. Approvals cover agents running in Hermes, including their calls to external MCP tools. On this branch a PreToolUse hook can also gate Claude Code / Cursor builtins (docs/gateway/). Live check with Claude Code on 7d78419, 2026-12-04, SQLite backend: pre-tool bind to the exact call and args, single-use approval, signed export with tamper cases, fail-closed; 535 passed / 6 skipped.
5. Code agents are off by default. When switched on, each `execute_code` call waits for an approval tied to the exact tool call and arguments, usable once.
6. Raw tool arguments remain in `approval_requests.payload` for matching. Evidence and HTTP responses are masked (R2-4).
7. `bundle_hash` does not cover the description, the links or the excerpts.
8. A rejected call stays rejected for that session with no cooldown (R2-2).
9. Secret redaction matches known formats and nothing else. There is no policy language and no built-in criteria such as order size.
10. The log covers gated actions and approval events, not every conversation turn. Seven-year retention and backups are the buyer's job.
11. The sample is built from a scripted agent with a mocked shell and sandbox.
12. Open DoD: Postgres + docker-compose run of the gateway hook is not verified.
13. Open DoD: HERMES_GATEWAY_BIND on macOS is not verified.
14. Gateway PreToolUse classifier is default-deny: unknown names, letter-case variants, and mcp__* never auto-allow. Empty or control-character names deny. See docs/gateway/.
"""
RUNBOOK_HEADINGS = (
    "Time to first approval",
    "Enabling code agents (explicit)",
    "Offline verification of the hash-chained log",
)
G13_SCREENSHOTS = (
    ("01-pending-approval.png", "ui-pending-execute-code.png"),
    ("02-approved-and-rejected.png", "ui-approved-rejected.png"),
    ("03-kill-switch-disabled.png", "kill-switch-disabled.png"),
    ("04-verify-ok-and-tamper-fail.png", "verify-ok-tamper-fail.png"),
)
EXCERPT_ALLOWED_NEEDLES = frozenset({"token", "Bearer"})


def demo_export_dir() -> Path:
    raw = os.environ.get("HERMES_DEMO_EXPORT", "").strip()
    return Path(raw) if raw else _ROOT / "backend" / "data" / "demo"


def find_export(export_dir: Path) -> Path:
    zips = sorted(
        (p for p in export_dir.glob("hermes-decisions-*.zip") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
    )
    if not zips:
        raise SystemExit("no demo export zip; run `make demo` first")
    return zips[-1]


def _git(ref: str) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", ref],
        cwd=str(_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    sha = (proc.stdout or "").strip()
    return sha if proc.returncode == 0 and len(sha) == 40 else "not recorded by product"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tamper(src: Path, dest: Path) -> None:
    with zipfile.ZipFile(src) as zin:
        files = {name: zin.read(name) for name in zin.namelist()}
    lines = [line for line in files["decisions.jsonl"].decode().splitlines() if line.strip()]
    row = json.loads(lines[0])
    row["reason"] = "tampered"
    lines[0] = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    files["decisions.jsonl"] = ("\n".join(lines) + "\n").encode()
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, data in files.items():
            zout.writestr(name, data)


def _verify(verifier: Path, archive: Path, pin: str | None = None) -> tuple[int, str]:
    argv = [sys.executable, str(verifier), str(archive)]
    if pin:
        argv.extend(["--pin", pin])
    proc = subprocess.run(argv, capture_output=True, text=True, check=False, cwd=str(archive.parent))
    text = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, text.strip() + "\n"


def _calls(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        event = str(row["event"])
        out.append(
            {
                "seq": int(row["seq"]),
                "request_id": int(row["request_id"]),
                "tool": str(row["action_name"]),
                "decision": event,
                "event": event,
                "actor_subject": str(row["actor_subject"]),
                "actor_roles": str(row["actor_roles"]),
                "auth_method": str(row["auth_method"]),
                "reason": str(row.get("reason") or ""),
                "occurred_at": str(row["occurred_at"]),
                "payload_sha256": str(row["payload_hash"]),
                "synthetic": True,
                "role_status": "recorded, not verified",
            }
        )
    return out


def _write_calls(out_dir: Path, calls: list[dict[str, Any]]) -> None:
    folder = out_dir / "approvals"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "calls.json").write_text(
        json.dumps(calls, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CALL_FIELDS))
    writer.writeheader()
    writer.writerows(calls)
    (folder / "calls.csv").write_text(buf.getvalue(), encoding="utf-8")
    header = (
        "| seq | request_id | tool | decision | event | actor_subject | actor_roles "
        "| auth_method | reason | occurred_at (UTC) | payload_sha256 | synthetic | role_status |"
    )
    sep = "| " + " | ".join("---" for _ in CALL_FIELDS) + " |"
    lines = [header, sep]
    for row in calls:
        lines.append(
            "| "
            + " | ".join(
                "`" + str(row[k]) + "`" if k == "payload_sha256" else str(row[k])
                for k in CALL_FIELDS
            )
            + " |"
        )
    (folder / "calls.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _read_code_agents_default() -> dict[str, Any]:
    """Read the process default from the files on this commit. Do not invent it."""
    env_line, env_val = None, None
    for i, line in enumerate((_ROOT / ".env.example").read_text(encoding="utf-8").splitlines(), 1):
        if line.startswith("CODE_AGENTS_ENABLED="):
            env_line = i
            env_val = line.split("=", 1)[1].strip().strip("\"'").lower()
            break
    compose_line, compose_val = None, None
    for i, line in enumerate((_ROOT / "docker-compose.yml").read_text(encoding="utf-8").splitlines(), 1):
        match = re.search(r"CODE_AGENTS_ENABLED:\s*\$\{CODE_AGENTS_ENABLED:-([^}]+)\}", line)
        if match:
            compose_line = i
            compose_val = match.group(1).strip().lower()
            break
    sub_src = (_ROOT / "backend" / "subagents.py").read_text(encoding="utf-8")
    match = re.search(
        r'def code_agents_enabled\(\)[\s\S]*?os\.getenv\("CODE_AGENTS_ENABLED"\) or "([^"]+)"',
        sub_src,
    )
    unset = match.group(1).lower() if match else None
    # JSON false means the kill switch defaults off (same as code_agents_enabled()).
    enabled_by_default = unset in ("1", "true", "yes", "on")
    return {
        "pilot_default": enabled_by_default,
        "read_from": {
            ".env.example": {"line": env_line, "value": env_val},
            "docker-compose.yml": {"line": compose_line, "value": compose_val},
            "backend/subagents.py:code_agents_enabled": {"unset_fallback": unset},
        },
    }


def _config_snapshot() -> dict[str, Any]:
    from backend.governance import _high_risk_names
    from backend.mcp_client import mcp_tool_needs_approval
    from backend.gateway.classify import SAFE_TOOLS_DEFAULT, SAFE_TOOLS_ENV

    code_agents = _read_code_agents_default()
    return {
        "commit": _git("HEAD"),
        "CODE_AGENTS_ENABLED": {
            "pilot_default": code_agents["pilot_default"],
            "read_from": code_agents["read_from"],
            "demo_pinned_for_approval_step": "true",
            "demo_pinned_for_kill_switch_step": "false",
            "accepted_on": ["1", "true", "yes", "on"],
        },
        "high_risk_tools": sorted(_high_risk_names()),
        "high_risk_tools_source": "backend.governance._high_risk_names()",
        "mcp_rule": (
            "an MCP tool needs approval unless it is marked readOnlyHint true or "
            "destructiveHint false; omitted annotations follow MCP defaults "
            "(readOnlyHint false, destructiveHint true)"
        ),
        "mcp_rule_source": "backend.mcp_client.mcp_tool_needs_approval",
        "mcp_rule_doc": (mcp_tool_needs_approval.__doc__ or "").strip().splitlines()[0],
        "gateway_classifier": {
            "default_unknown": "approval",
            "invalid_name": "deny",
            "mcp_prefix": "approval",
            "safe_tools_default": sorted(SAFE_TOOLS_DEFAULT),
            "safe_tools_env": SAFE_TOOLS_ENV,
            "source": "backend.gateway.classify.classify",
        },
    }


def _readme() -> str:
    return """# Hermes Synapse: sample evidence pack

This is not legal advice. This pack does not make you compliant.

This sample pack does not include signed checkpoints. The zip log
carries no signatures. In real use the pin is recorded off-host
(for example in the email that carries the export), and a pin stored
inside the same zip is a demonstration.

Every payload, every name and every file in this pack is synthetic
(`/var/lib/crm/customers.csv`, `exports.partner.example`, `demo-operator`,
`demo-approve`, `demo-reject`). Nothing came from a real install or client.
The Approvals UI shows the reviewer as **by alice** / **Approver: alice**
(synthetic demo principal, not a real person).

Built from `make demo` (scripted agent, mocked shell and sandbox).
Times in the lists are UTC (`occurred_at`). The role on each row is
recorded and not enforced.

## Known limits (short)

- The approve endpoint checks no role. Any logged-in session can approve, and the log records the subject, the roles and the login method. RBAC is not wired.
- The log in this sample pack is tamper-evident with a pinned head hash and carries no signatures.
- No SOC 2 and no named customers.
- Approvals cover agents running in Hermes. This branch also has a PreToolUse hook for Claude Code / Cursor builtins; see `docs/gateway/`.
- Code agents are off by default.
- This sample comes from a scripted agent with a mocked shell and sandbox.

Full list: `limits/known-limits.md`.

## What's inside

| File | What |
| --- | --- |
| `decision-log.zip` | Unchanged demo export (`decisions.jsonl`, `evidence/*.json`, `manifest.json`) |
| `decision-log.tampered.zip` | Same archive with the reason of seq 1 edited to `tampered` |
| `verifier/verify_decision_log.py` | Byte copy of the repository checker |
| `verifier-ok.txt` | Checker output on the clean export |
| `negative-control-expected-output.txt` | Checker output and exit code on the tampered copy |
| `pinned-head-hash.txt` | 64 hex characters, one line, no prefix |
| `approvals/calls.json` / `.csv` / `.md` | All decision rows: tool, event, who, roles, login method, reason, UTC time, payload SHA-256 |
| `config/config-snapshot.json` | `HIGH_RISK_TOOLS` from `_high_risk_names()`, MCP rule, gateway classifier default-deny, `pilot_default` false, commit |
| `SUMMARY.md` | One-page compliance summary |
| `MANIFEST.json` | SHA-256 and size of every file in this pack |
| `limits/known-limits.md` | Known limits, including open DoD items |
| `runbook/pilot-runbook-excerpt.md` | Three verbatim sections of `docs/pilot-runbook.md` |
| `screenshots/01-pending-approval.png` | Pending `execute_code` for synthetic session `demo-approve` |
| `screenshots/02-approved-and-rejected.png` | All tab after approve/reject; UI shows **by alice** / **Approver: alice** |
| `screenshots/03-kill-switch-disabled.png` | `CODE_AGENTS_ENABLED=false` kill switch |
| `screenshots/04-verify-ok-and-tamper-fail.png` | Offline verify ok, then tamper FAIL |

## Screenshots (synthetic)

All names, paths and hosts in these frames are synthetic: `/var/lib/crm/customers.csv`, `exports.partner.example`, `demo-operator` / `demo-approve` / `demo-reject`. Alice (`by alice`, `Approver: alice`) is the synthetic reviewer in the demo UI. Nothing came from a real install.

The inner `VERIFY.md` still points at the repository copy of the checker, for comparison.

## Verify

From this unzipped folder (Python 3.11+ standard library, no Hermes install, no network):

```bash
python3 verifier/verify_decision_log.py decision-log.zip
python3 verifier/verify_decision_log.py decision-log.zip --pin "$(cat pinned-head-hash.txt)"
python3 verifier/verify_decision_log.py decision-log.tampered.zip
```

Expect exit 0 and `ok checked=N head=H` on the first two. Expect exit 1 and
`FAIL seq=1 entry_hash mismatch` on the third (see `negative-control-expected-output.txt`).

Regenerate from a checkout: `make evidence`.
"""


def _summary(calls: list[dict[str, Any]], ok_text: str) -> str:
    lines = [
        "# Compliance summary",
        "",
        "This is not legal advice. This pack does not make you compliant.",
        "",
        "This is a sample evidence pack from a scripted Hermes Synapse demo.",
        "It shows the format of an export you would build with a buyer in a pilot.",
        "It is not a claim that anyone is compliant. This sample pack does not include signed checkpoints; the zip log carries no signatures.",
        "Every payload, name and file here is synthetic.",
        "",
        "## What happened (six log rows)",
        "",
    ]
    for row in calls:
        ran = "ran once" if row["event"] == "CONSUMED" else "did not run in this row"
        lines.append(
            f"- Request {row['request_id']}, seq {row['seq']}: `{row['tool']}` "
            f"{row['event']} by `{row['actor_subject']}` "
            f"(login `{row['auth_method']}`, roles `{row['actor_roles']}`, "
            f"role recorded, not verified) at {row['occurred_at']} UTC. "
            f"Payload SHA-256 `{row['payload_sha256']}`. {ran}."
        )
        if row["reason"]:
            lines.append(f"  Reviewer note: {row['reason']}")
    lines += [
        "",
        "## Verification",
        "",
        f"Clean export: `{ok_text.strip()}`.",
        "Negative control (reason of seq 1 edited): `FAIL seq=1 entry_hash mismatch`, exit 1.",
        "",
        "From this unzipped folder:",
        "",
        "```bash",
        "python3 verifier/verify_decision_log.py decision-log.zip",
        'python3 verifier/verify_decision_log.py decision-log.zip --pin "$(cat pinned-head-hash.txt)"',
        "python3 verifier/verify_decision_log.py decision-log.tampered.zip",
        "```",
        "",
        "## Config (one line)",
        "",
        "Code agents off by default (`pilot_default` false); demo pins them on for the approve step and off for the kill-switch step; high-risk tools and MCP writes wait at `gate_tool`.",
        "",
        "## Limits (five lines)",
        "",
        "- The approve endpoint checks no role. Any logged-in session can approve; the log records subject, roles and login method. RBAC is not wired.",
        "- The log in this sample pack is tamper-evident with a pinned head hash and carries no signatures.",
        "- No SOC 2 and no named customers. Approvals cover agents running in Hermes. This branch also has a PreToolUse hook for Claude Code / Cursor builtins; see `docs/gateway/`. Live check with Claude Code on 7d78419, 2026-12-04, SQLite backend. Open DoD: Postgres + docker-compose run, and HERMES_GATEWAY_BIND on macOS.",
        "- Code agents are off by default.",
        "- This sample comes from a scripted agent with a mocked shell and sandbox.",
        "",
    ]
    return "\n".join(lines)


def _pack_paths(out_dir: Path) -> list[Path]:
    paths = []
    for path in sorted(out_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(out_dir)
        if rel.parts[0] in ZIP_SKIP_DIRS:
            continue
        if path.name in ZIP_SKIP_NAMES:
            continue
        paths.append(path)
    return paths


def _write_manifest(out_dir: Path, files: list[Path]) -> None:
    listed = {}
    for path in files:
        rel = path.relative_to(out_dir).as_posix()
        listed[rel] = {"sha256": _sha256(path), "size": path.stat().st_size}
    body = {
        "package": "hermes-evidence-sample",
        "build_time_utc": datetime.now(UTC).isoformat(),
        "main_commit": _git("origin/main"),
        "demo_commit": _git("HEAD"),
        "generator": "scripts/demo_evidence.py",
        "data_source": "scripted demo, mocked shell and sandbox",
        "python": sys.version.split()[0],
        "files": listed,
    }
    (out_dir / "MANIFEST.json").write_text(
        json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _h2_section(text: str, heading: str) -> str:
    needle = f"## {heading}\n"
    start = text.find(needle)
    if start < 0:
        raise SystemExit(f"runbook missing section {heading!r}")
    rest = text[start + len(needle) :]
    nxt = re.search(r"(?m)^## (?!#)", rest)
    return text[start:] if nxt is None else text[start : start + len(needle) + nxt.start()]


def _write_runbook_excerpt(out_dir: Path) -> None:
    source = _ROOT / "docs" / "pilot-runbook.md"
    text = source.read_text(encoding="utf-8")
    sha = _git("HEAD")
    chunks = [f"Source: docs/pilot-runbook.md @ {sha}\n\n"]
    for heading in RUNBOOK_HEADINGS:
        section = _h2_section(text, heading)
        chunks.append(section if section.endswith("\n") else section + "\n")
    dest = out_dir / "runbook"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "pilot-runbook-excerpt.md").write_text("".join(chunks), encoding="utf-8")


def _copy_g13_screenshots(out_dir: Path) -> None:
    dest = out_dir / "screenshots"
    dest.mkdir(parents=True, exist_ok=True)
    media = _ROOT / "docs" / "demo" / "media"
    for packed_name, media_name in G13_SCREENSHOTS:
        src = media / media_name
        if not src.is_file():
            raise SystemExit(f"missing screenshot source {src}")
        shutil.copyfile(src, dest / packed_name)


def _assert_anonymous(path: Path) -> None:
    if path.suffix.lower() == ".pdf":
        return
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            blob = b"".join(archive.read(name) for name in archive.namelist())
            blob += " ".join(archive.namelist()).encode()
    else:
        blob = path.read_bytes()
    lowered = blob.lower()
    for needle in BANNED:
        if path.name == "pilot-runbook-excerpt.md" and needle in EXCERPT_ALLOWED_NEEDLES:
            continue
        raw = needle.encode()
        if raw in blob or raw.lower() in lowered:
            raise SystemExit(f"{path} contains {needle!r}")


def _zip_sample(out_dir: Path, dest: Path) -> None:
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in _pack_paths(out_dir):
            archive.write(path, arcname=path.relative_to(out_dir).as_posix())


def committed_pack_present(out_dir: Path) -> bool:
    return all(
        (out_dir / name).is_file()
        for name in (SAMPLE_ZIP, "MANIFEST.json", DECISION_ZIP, TAMPER_ZIP, "README.md", "SUMMARY.md")
    )


def verify_committed_pack(out_dir: Path) -> None:
    """Check the committed pack. Raise SystemExit with a diff on drift."""
    problems: list[str] = []
    sample = out_dir / SAMPLE_ZIP
    manifest_path = out_dir / "MANIFEST.json"
    if not sample.is_file():
        problems.append(f"missing {SAMPLE_ZIP}")
    if not manifest_path.is_file():
        problems.append("missing MANIFEST.json")
    if problems:
        raise SystemExit("[evidence] drift:\n" + "\n".join(f"  - {p}" for p in problems))

    listed = json.loads(manifest_path.read_text(encoding="utf-8")).get("files") or {}
    on_disk = {
        path.relative_to(out_dir).as_posix()
        for path in _pack_paths(out_dir)
        if path.name != "MANIFEST.json"
    }
    for rel, meta in listed.items():
        path = out_dir / rel
        if not path.is_file():
            problems.append(f"MANIFEST lists {rel} but the file is missing")
            continue
        digest = _sha256(path)
        size = path.stat().st_size
        if digest != meta.get("sha256"):
            problems.append(f"{rel} sha256 disk={digest} manifest={meta.get('sha256')}")
        if size != meta.get("size"):
            problems.append(f"{rel} size disk={size} manifest={meta.get('size')}")
    for rel in sorted(on_disk - set(listed)):
        problems.append(f"on disk but not in MANIFEST: {rel}")
    for rel in sorted(set(listed) - on_disk):
        problems.append(f"in MANIFEST but not on disk: {rel}")

    pmm = ("README.md", "SUMMARY.md", "SUMMARY.pdf")
    logs = (DECISION_ZIP, TAMPER_ZIP)
    for name in (*pmm, *logs):
        if not (out_dir / name).is_file():
            problems.append(f"missing {name}")

    with zipfile.ZipFile(sample) as archive:
        names = set(archive.namelist())
        if "SPEC.md" in names:
            problems.append("zip contains SPEC.md")
        if any(name.startswith("src/") for name in names):
            problems.append("zip contains src/")
        if "MANIFEST.json" not in names:
            problems.append("zip missing MANIFEST.json")
        elif archive.read("MANIFEST.json") != manifest_path.read_bytes():
            problems.append("zip MANIFEST.json differs from disk")
        for rel in listed:
            if rel not in names:
                problems.append(f"zip missing {rel}")
                continue
            if not (out_dir / rel).is_file():
                continue
            if archive.read(rel) != (out_dir / rel).read_bytes():
                problems.append(f"zip differs from disk: {rel}")
        for rel in sorted(names - set(listed) - {"MANIFEST.json"}):
            problems.append(f"zip extra member {rel}")
        for name in (*pmm, *logs):
            if name in names and (out_dir / name).is_file():
                if archive.read(name) != (out_dir / name).read_bytes():
                    problems.append(f"zip {name} differs from disk")

    with tempfile.TemporaryDirectory() as tmp:
        extracted = Path(tmp)
        with zipfile.ZipFile(sample) as archive:
            archive.extractall(extracted)
        verifier = extracted / "verifier" / "verify_decision_log.py"
        pin = (extracted / "pinned-head-hash.txt").read_text(encoding="utf-8").strip()
        clean = extracted / DECISION_ZIP
        tampered = extracted / TAMPER_ZIP
        ok_code, ok_text = _verify(verifier, clean)
        pin_code, pin_text = _verify(verifier, clean, pin=pin)
        bad_code, _bad_text = _verify(verifier, clean, pin="a" * 64)
        fail_code, fail_text = _verify(verifier, tampered)
        expected_ok = f"ok checked=6 head={pin}\n"
        if (ok_code, pin_code, bad_code, fail_code) != (0, 0, 1, 1):
            problems.append(
                f"verifier exits {ok_code}/{pin_code}/{bad_code}/{fail_code}, expected 0/0/1/1"
            )
        if ok_text != expected_ok:
            problems.append(f"clean check output {ok_text.strip()!r}")
        if pin_text != expected_ok:
            problems.append(f"pinned check output {pin_text.strip()!r}")
        if "FAIL seq=1 entry_hash mismatch" not in fail_text:
            problems.append(f"tampered output {fail_text.strip()!r}")

    if problems:
        raise SystemExit("[evidence] drift:\n" + "\n".join(f"  - {p}" for p in problems))


def _clear(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for item in out_dir.iterdir():
        if item.name in KEEP_ON_CLEAR:
            continue
        if item.is_dir() and item.name in KEEP_DIRS:
            continue
        if item.is_file():
            item.unlink()
        else:
            shutil.rmtree(item)


def repack(out_dir: Path = OUT_DEFAULT) -> Path:
    """Rebuild MANIFEST.json and the sample zip from files already on disk."""
    hashed = [p for p in _pack_paths(out_dir) if p.name != "MANIFEST.json"]
    _write_manifest(out_dir, hashed)
    sample = out_dir / SAMPLE_ZIP
    _zip_sample(out_dir, sample)
    return sample


def assemble(*, export_dir: Path, out_dir: Path) -> Path:
    """Build the evidence folder from a demo export directory. Returns the sample zip."""
    src = find_export(export_dir)
    _clear(out_dir)

    dest = out_dir / DECISION_ZIP
    if not dest.exists():
        dest.write_bytes(src.read_bytes())
    tampered = out_dir / TAMPER_ZIP
    if not tampered.exists():
        _tamper(dest, tampered)

    verifier = out_dir / "verifier" / "verify_decision_log.py"
    verifier.parent.mkdir(parents=True, exist_ok=True)
    source_verifier = _ROOT / "scripts" / "verify_decision_log.py"
    verifier.write_bytes(source_verifier.read_bytes())

    with zipfile.ZipFile(dest) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        rows = [
            json.loads(line)
            for line in archive.read("decisions.jsonl").decode().splitlines()
            if line.strip()
        ]
    pin = str(manifest.get("head_hash") or "")
    if len(pin) != 64 or any(ch not in "0123456789abcdef" for ch in pin.lower()):
        raise SystemExit("export head hash is not 64 hex")
    (out_dir / "pinned-head-hash.txt").write_text(pin + "\n", encoding="utf-8")

    ok_code, ok_text = _verify(verifier, dest, pin=pin)
    fail_code, fail_text = _verify(verifier, tampered)
    if ok_code != 0:
        raise SystemExit(f"clean export must verify: {ok_text}")
    if fail_code == 0:
        raise SystemExit("tampered export must fail verification")
    (out_dir / "verifier-ok.txt").write_text(ok_text, encoding="utf-8")
    (out_dir / "negative-control-expected-output.txt").write_text(
        fail_text.rstrip() + f"\nexit {fail_code}\nedited: the reason of seq 1\n",
        encoding="utf-8",
    )

    calls = _calls(rows)
    _write_calls(out_dir, calls)
    (out_dir / "config").mkdir(parents=True, exist_ok=True)
    (out_dir / "config" / "config-snapshot.json").write_text(
        json.dumps(_config_snapshot(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_dir / "limits").mkdir(parents=True, exist_ok=True)
    (out_dir / "limits" / "known-limits.md").write_text(KNOWN_LIMITS, encoding="utf-8")
    _write_runbook_excerpt(out_dir)
    _copy_g13_screenshots(out_dir)
    if not (out_dir / "README.md").exists():
        (out_dir / "README.md").write_text(_readme(), encoding="utf-8")
    if not (out_dir / "SUMMARY.md").exists():
        (out_dir / "SUMMARY.md").write_text(_summary(calls, ok_text), encoding="utf-8")

    sample = repack(out_dir)
    for path in _pack_paths(out_dir):
        _assert_anonymous(path)
    return sample


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["--repack"], ["repack"]):
        sample = repack(OUT_DEFAULT)
        print(f"[evidence] repack {sample} bytes={sample.stat().st_size}")
        return 0
    if args in (["--force-rebuild"], ["--rebuild"]):
        sample = assemble(export_dir=demo_export_dir(), out_dir=OUT_DEFAULT)
        print(f"[evidence] rebuilt {sample} bytes={sample.stat().st_size}")
        return 0
    if args:
        raise SystemExit("usage: demo_evidence.py [--repack | --force-rebuild]")
    if committed_pack_present(OUT_DEFAULT):
        verify_committed_pack(OUT_DEFAULT)
        print(f"[evidence] committed pack ok {OUT_DEFAULT / SAMPLE_ZIP}")
        return 0
    sample = assemble(export_dir=demo_export_dir(), out_dir=OUT_DEFAULT)
    print(f"[evidence] wrote {sample} bytes={sample.stat().st_size}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
