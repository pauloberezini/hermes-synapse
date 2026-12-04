"""Headless run of the 7-minute demo stand. No LLM keys, no real side effects."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from backend.governance import ApprovalQueue, HIGH_RISK_TOOLS

_ROOT = Path(__file__).resolve().parents[2]


def _demo():
    spec = importlib.util.spec_from_file_location("hermes_demo_stand", _ROOT / "scripts" / "demo.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_demo_flow_headless(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    demo = _demo()
    assert "execute_command" in HIGH_RISK_TOOLS
    assert "execute_code" in HIGH_RISK_TOOLS
    # Pilot default is fail-safe false. The stand must not depend on it.
    monkeypatch.setenv("CODE_AGENTS_ENABLED", "false")

    result = demo.run_demo_flow(export_dir=tmp_path, log=lambda *_a, **_k: None)

    assert result.reject_retry_status == "REJECTED"
    assert ApprovalQueue.get_status(result.reject_request_id) == "REJECTED"
    assert result.command_calls == 0

    assert result.approve_status_after_resolve == "APPROVED"
    assert ApprovalQueue.get_status(result.approve_request_id) == "CONSUMED"
    assert result.sandbox_posts == 1

    assert result.replay_status == "PENDING_APPROVAL"
    assert result.replay_request_id != result.approve_request_id
    assert ApprovalQueue.get_status(result.replay_request_id) == "PENDING"

    assert result.kill_switch_status == "DISABLED"
    assert result.kill_switch_sandbox_posts == 1

    events = [event for _seq, event, _actor in result.events]
    assert events.count("REQUESTED") >= 3
    assert "REJECTED" in events
    assert "APPROVED" in events
    assert "CONSUMED" in events

    assert result.verify_ok is True
    assert result.verify_checked == len(result.events)
    assert len(result.head_hash) == 64
    assert result.offline_ok.startswith("ok checked=")
    assert result.head_hash in result.offline_ok
    assert "entry_hash mismatch" in result.offline_tamper
    assert result.export_path is not None and result.export_path.is_file()
    assert result.tamper_path is not None and result.tamper_path.is_file()
    assert result.signed_export_path is not None and result.signed_export_path.is_file()
    assert result.signed_export_path.name == "export.signed.json"
    assert result.signed_ok.startswith("ok checked=")
    assert "fingerprint=" in result.signed_ok
    assert len(result.bundle_hash_reject) == 64
    assert result.bundle_hash_reject != result.bundle_hash_approve


def test_demo_cli_headless(tmp_path: Path) -> None:
    db = tmp_path / "hermes-demo.db"
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    env = os.environ.copy()
    env["DATABASE_URL"] = ""
    env["HERMES_DEMO_DB"] = str(db)
    env["HERMES_DEMO_EXPORT"] = str(export_dir)
    env["PYTHONPATH"] = str(_ROOT)
    env["CODE_AGENTS_ENABLED"] = "false"
    proc = subprocess.run(
        [sys.executable, str(_ROOT / "scripts" / "demo.py")],
        cwd=str(_ROOT),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "[demo] DEMO_OK" in proc.stdout
    assert "SCRIPTED AGENT" in proc.stdout
    assert "exports.partner.example/v1/customers" in proc.stdout
    assert "rm -rf" not in proc.stdout
    assert "status=REJECTED" in proc.stdout
    assert "status=CONSUMED" in proc.stdout
    assert "entry_hash mismatch" in proc.stdout
    assert "R1-2 gate_tool stopped execute_code" in proc.stdout
    assert "CODE_AGENTS_ENABLED=true (explicit, approval path)" in proc.stdout
    assert "CODE_AGENTS_ENABLED=true (explicit, consume path)" in proc.stdout
    assert "CODE_AGENTS_ENABLED=false (explicit, kill switch)" in proc.stdout
    assert "status=DISABLED" in proc.stdout
    assert "export.signed.json" in proc.stdout
    assert "hermes_audit_verify" in proc.stdout
    assert "fingerprint=" in proc.stdout
    recap = " ".join(proc.stdout.split())
    assert (
        "The zip export is tamper-evident when you pin the head hash and carries no signatures. "
        "The JSON export carries signatures on checkpoints. "
        "The private key lives on the same host as the log."
    ) in recap
    assert "chain is tamper-evident, not signed" not in proc.stdout
    recap_src = (_ROOT / "scripts" / "demo.py").read_text(encoding="utf-8")
    assert "The zip export is tamper-evident when you pin the head hash" in recap_src
    start = recap_src.index("The zip export is tamper-evident")
    snippet = recap_src[start : start + 400]
    assert "\u2013" not in snippet and "\u2014" not in snippet


def test_makefile_has_demo_targets() -> None:
    text = (_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "demo:" in text
    assert "demo-reset:" in text
    assert "evidence:" in text
    assert "evidence-rebuild:" in text
    assert "--force-rebuild" in text
    assert ".PHONY: demo demo-reset evidence evidence-rebuild evidence-repack" in text


def test_demo_offline_verify_goes_through_wrapper() -> None:
    demo = (_ROOT / "scripts" / "demo.py").read_text(encoding="utf-8")
    assert "demo_verify.py" in demo
    assert "verify_decision_log.py" not in demo
    assert "hermes_audit_verify" in demo
    assert "export.signed.json" in demo
    wrapper = (_ROOT / "scripts" / "demo_verify.py").read_text(encoding="utf-8")
    assert "HERMES_DEMO_VERIFIER" in wrapper
    assert "verify_decision_log.py" in wrapper


def test_demo_ephemeral_signing_key_is_0600(monkeypatch: pytest.MonkeyPatch) -> None:
    import stat as statmod

    from backend.audit_signing import reset_for_tests

    demo = _demo()
    monkeypatch.delenv("HERMES_AUDIT_KEY_PATH", raising=False)
    monkeypatch.setattr("backend.audit_signing.DEFAULT_KEY_NAME", "missing-demo-audit.key")
    reset_for_tests()
    try:
        path = demo.ensure_demo_signing_key(log=lambda *_a, **_k: None)
        assert path.is_file()
        assert (path.stat().st_mode & 0o777) == statmod.S_IRUSR | statmod.S_IWUSR
        assert "hermes-demo-audit-" in str(path)
        assert path.resolve() != (_ROOT / "backend" / "data" / "audit_ed25519.key").resolve()
    finally:
        reset_for_tests()


def test_demo_media_files_exist() -> None:
    media = _ROOT / "docs" / "demo" / "media"
    names = (
        "make-demo.cast",
        "make-demo.gif",
        "make-demo.svg",
        "ui-pending-execute-code.png",
        "ui-approved-rejected.png",
        "kill-switch-disabled.png",
        "verify-ok-tamper-fail.png",
    )
    for name in names:
        path = media / name
        assert path.is_file(), name
        assert path.stat().st_size > 100, name
    gif = (media / "make-demo.gif").read_bytes()
    assert len(gif) < 3 * 1024 * 1024
    assert gif[:6] in (b"GIF87a", b"GIF89a")
    width = int.from_bytes(gif[6:8], "little")
    height = int.from_bytes(gif[8:10], "little")
    frames = gif.count(b"\x2c")
    assert width >= 600 and height >= 200, (width, height)
    assert frames >= 10, frames


def test_demo_recap_wraps_to_terminal_width() -> None:
    demo = _demo()
    lines = demo.wrap_demo_line(demo.RECAP_SIGNING, width=demo.TERMINAL_WIDTH)
    assert lines
    assert all(len(line) <= demo.TERMINAL_WIDTH for line in lines)
    assert " ".join(lines) == demo.RECAP_SIGNING
    assert all("\u2013" not in line and "\u2014" not in line for line in lines)


def test_demo_media_has_no_vm_paths() -> None:
    media = _ROOT / "docs" / "demo" / "media"
    banned = ("/agent/repos", "/home/ubuntu", "cursor.com/agents")
    for path in media.iterdir():
        if path.suffix.lower() in {".png", ".gif"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in banned:
            assert needle not in text, f"{path.name} contains {needle}"


def _evidence():
    spec = importlib.util.spec_from_file_location(
        "hermes_demo_evidence", _ROOT / "scripts" / "demo_evidence.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


SAMPLE_NAME = "hermes-evidence-sample.zip"

G13_SCREENSHOTS = {
    "screenshots/01-pending-approval.png": "docs/demo/media/ui-pending-execute-code.png",
    "screenshots/02-approved-and-rejected.png": "docs/demo/media/ui-approved-rejected.png",
    "screenshots/03-kill-switch-disabled.png": "docs/demo/media/kill-switch-disabled.png",
    "screenshots/04-verify-ok-and-tamper-fail.png": "docs/demo/media/verify-ok-tamper-fail.png",
}
G13_RUNBOOK_HEADINGS = (
    "Time to first approval",
    "Enabling code agents (explicit)",
    "Offline verification of the hash-chained log",
)
A6_BANNED = (
    "/agent/repos",
    "/home/ubuntu",
    "/Users/",
    "cursor.com/agents",
    "@gmail.com",
    "sk-",
)
SCREENSHOT_BANNED = (
    "/agent/repos",
    "/home/ubuntu",
    "/workspace",
    "/Users/",
    "cursor.com/agents",
    "@gmail.com",
)


def _h2_section(text: str, heading: str) -> str:
    needle = f"## {heading}\n"
    start = text.index(needle)
    nxt = re.search(r"(?m)^## (?!#)", text[start + len(needle) :])
    if nxt is None:
        return text[start:]
    return text[start : start + len(needle) + nxt.start()]


def _assert_g13(out: Path, readme: str) -> None:
    excerpt_path = out / "runbook" / "pilot-runbook-excerpt.md"
    assert excerpt_path.is_file(), "missing runbook/pilot-runbook-excerpt.md"
    excerpt = excerpt_path.read_text(encoding="utf-8")
    header = excerpt.splitlines()[0]
    assert "docs/pilot-runbook.md" in header, header
    sha = re.search(r"\b[0-9a-f]{40}\b", header)
    assert sha, header
    source = (_ROOT / "docs" / "pilot-runbook.md").read_text(encoding="utf-8")
    for heading in G13_RUNBOOK_HEADINGS:
        section = _h2_section(source, heading)
        assert section, heading
        assert section in excerpt, heading
        assert excerpt.count(section) == 1, heading
    for rel, media_rel in G13_SCREENSHOTS.items():
        packed = out / rel
        media = _ROOT / media_rel
        assert packed.is_file(), rel
        assert packed.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", rel
        assert packed.read_bytes() == media.read_bytes(), rel
        blob = packed.read_bytes()
        lowered = blob.lower()
        for needle in SCREENSHOT_BANNED:
            raw = needle.encode()
            assert raw not in blob and raw.lower() not in lowered, f"{rel} contains {needle!r}"
    for marker in (
        "/var/lib/crm/customers.csv",
        "exports.partner.example",
        "demo-operator",
        "demo-approve",
        "demo-reject",
        "by alice",
        "Approver:",
        "synthetic",
    ):
        assert marker in readme, marker
    assert "screenshots/01-pending-approval.png" in readme
    assert "screenshots/03-kill-switch-disabled.png" in readme


def _assert_a6_redaction(out: Path) -> None:
    for path in sorted(out.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() in {".png", ".gif", ".pdf", ".zip"}:
            continue
        if path.name in {SAMPLE_NAME, "SPEC.md"}:
            continue
        if path.relative_to(out).parts[0] == "src":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        lowered = text.lower()
        for needle in A6_BANNED:
            assert needle.lower() not in lowered, f"{path.relative_to(out)} contains {needle!r}"
        if path.name == "pilot-runbook-excerpt.md":
            continue
        assert "bearer " not in lowered, path.name


README_GATEWAY_HOOK = (
    "This branch also has a PreToolUse hook for Claude Code / Cursor builtins"
)


def _assert_summary_matches_readme_gateway(summary: str, readme: str) -> None:
    assert "not legal advice" in summary.lower()
    assert "does not make you compliant" in summary.lower()
    assert "no gateway" not in summary.lower(), summary
    assert README_GATEWAY_HOOK in readme
    assert README_GATEWAY_HOOK in summary
    for needle in (
        "7d78419",
        "SQLite",
        "Postgres",
        "docker-compose",
        "HERMES_GATEWAY_BIND",
        "macOS",
    ):
        assert needle in summary, needle
    assert "**" not in summary
    assert "\u2013" not in summary and "\u2014" not in summary


def _assert_evidence_layout(out: Path) -> None:
    import hashlib
    import json
    import zipfile

    readme = (out / "README.md").read_text(encoding="utf-8")
    summary = (out / "SUMMARY.md").read_text(encoding="utf-8")
    for doc in (readme, summary):
        assert "not legal advice" in doc.lower()
        assert "does not make you compliant" in doc.lower()
    _assert_summary_matches_readme_gateway(summary, readme)
    limits = (out / "limits" / "known-limits.md").read_text(encoding="utf-8")
    assert limits.count("\n") >= 10
    for needle in (
        "RBAC",
        "signatures",
        "SOC 2",
        "gateway",
        "off by default",
        "scripted agent",
        "mocked",
    ):
        assert needle in readme, needle
        assert needle.lower() in limits.lower() or needle in limits or needle in readme
    assert "recorded and not enforced" in readme
    assert "off-host" in readme
    pin = (out / "pinned-head-hash.txt").read_text(encoding="utf-8").strip()
    assert len(pin) == 64 and all(ch in "0123456789abcdef" for ch in pin)
    ok = (out / "verifier-ok.txt").read_text(encoding="utf-8")
    fail = (out / "negative-control-expected-output.txt").read_text(encoding="utf-8")
    assert ok.startswith("ok checked=")
    assert "FAIL seq=1 entry_hash mismatch" in fail
    assert "exit 1" in fail
    assert "reason of seq 1" in fail
    cfg = json.loads((out / "config" / "config-snapshot.json").read_text(encoding="utf-8"))
    assert cfg["CODE_AGENTS_ENABLED"]["pilot_default"] is False
    read_from = cfg["CODE_AGENTS_ENABLED"]["read_from"]
    assert read_from[".env.example"]["value"] == "false"
    assert read_from["docker-compose.yml"]["value"] == "false"
    assert read_from["backend/subagents.py:code_agents_enabled"]["unset_fallback"] == "false"
    assert "approval_path" not in cfg["CODE_AGENTS_ENABLED"]
    assert "demo_pinned_for_approval_step" in cfg["CODE_AGENTS_ENABLED"]
    assert "execute_code" in cfg["high_risk_tools"]
    assert cfg["commit"]
    assert "mcp_rule" in cfg
    bundled = (out / "verifier" / "verify_decision_log.py").read_bytes()
    assert bundled == (_ROOT / "scripts" / "verify_decision_log.py").read_bytes()
    with zipfile.ZipFile(out / "decision-log.zip") as archive:
        log_rows = [
            json.loads(line)
            for line in archive.read("decisions.jsonl").decode().splitlines()
            if line.strip()
        ]
    calls = json.loads((out / "approvals" / "calls.json").read_text(encoding="utf-8"))
    assert len(calls) == len(log_rows) == 6
    events = {row["event"] for row in calls}
    assert events >= {"REQUESTED", "APPROVED", "REJECTED", "CONSUMED"}
    by_seq = {int(row["seq"]): row for row in log_rows}
    for row in calls:
        src = by_seq[int(row["seq"])]
        assert int(row["request_id"]) == int(src["request_id"])
        assert row["event"] == src["event"]
        assert row["actor_subject"] == src["actor_subject"]
        assert row["actor_roles"] == src["actor_roles"]
        assert row["auth_method"] == src["auth_method"]
        assert row["occurred_at"] == src["occurred_at"]
        assert row["synthetic"] is True
        assert row["role_status"] == "recorded, not verified"
        assert "UTC" in (out / "approvals" / "calls.md").read_text(encoding="utf-8")
    manifest = json.loads((out / "MANIFEST.json").read_text(encoding="utf-8"))
    sample = out / "hermes-evidence-sample.zip"
    with zipfile.ZipFile(sample) as archive:
        names = set(archive.namelist())
    assert "SPEC.md" not in names
    assert "hermes-evidence-sample.zip" not in names
    assert "verifier/verify_decision_log.py" in names
    for rel, meta in manifest["files"].items():
        path = out / rel
        assert path.is_file(), rel
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest == meta["sha256"], rel
        assert path.stat().st_size == meta["size"]
        assert rel in names
    for name in names:
        if name != "MANIFEST.json":
            assert name in manifest["files"], name
    blob = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in out.rglob("*")
        if path.is_file()
        and path.suffix in {".md", ".json", ".csv", ".txt", ".py"}
        and path.name != "SPEC.md"
        and path.name != SAMPLE_NAME
        and path.relative_to(out).parts[0] != "src"
    )
    for banned in ("ed25519", "audit-log"):
        assert banned not in blob.lower(), banned
    assert "synthetic" in readme.lower()
    verifier = out / "verifier" / "verify_decision_log.py"
    proc_ok = subprocess.run(
        [sys.executable, str(verifier), str(out / "decision-log.zip"), "--pin", pin],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(out),
    )
    assert proc_ok.returncode == 0, proc_ok.stderr + proc_ok.stdout
    proc_fail = subprocess.run(
        [sys.executable, str(verifier), str(out / "decision-log.tampered.zip")],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(out),
    )
    assert proc_fail.returncode == 1
    assert "entry_hash mismatch" in (proc_fail.stderr or proc_fail.stdout)
    _assert_g13(out, readme)
    _assert_a6_redaction(out)


def test_evidence_pack_from_demo_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    demo = _demo()
    monkeypatch.setenv("CODE_AGENTS_ENABLED", "false")
    demo.run_demo_flow(export_dir=tmp_path, log=lambda *_a, **_k: None)
    out = tmp_path / "evidence"
    sample = _evidence().assemble(export_dir=tmp_path, out_dir=out)
    assert sample.is_file()
    _assert_evidence_layout(out)


PMM_G6 = {
    "README.md": "6afdce409421b8f314dccf96cf408de9465bc8db74ce77257c6ba5c00990ebd2",
    "SUMMARY.md": "80d1b767239b0b52936d0df3eb6592325a03b8594696d15c4a1b030fd22ff244",
    "SUMMARY.pdf": "bff06ff23c11dccdc3b3d208cac73f456af125fae1866b4e5b6b118ee6e6c843",
}


def test_committed_evidence_sample() -> None:
    folder = _ROOT / "docs" / "demo" / "evidence"
    assert (folder / "hermes-evidence-sample.zip").is_file()
    assert (folder / "SPEC.md").is_file()
    assert (folder / "SUMMARY.pdf").is_file()
    for name, digest in PMM_G6.items():
        assert hashlib.sha256((folder / name).read_bytes()).hexdigest() == digest, name
    _assert_evidence_layout(folder)


def test_assemble_keeps_pmm_files_and_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    demo = _demo()
    monkeypatch.setenv("CODE_AGENTS_ENABLED", "false")
    demo.run_demo_flow(export_dir=tmp_path, log=lambda *_a, **_k: None)
    out = tmp_path / "evidence"
    _evidence().assemble(export_dir=tmp_path, out_dir=out)
    log_sha = hashlib.sha256((out / "decision-log.zip").read_bytes()).hexdigest()
    tamp_sha = hashlib.sha256((out / "decision-log.tampered.zip").read_bytes()).hexdigest()
    readme = (out / "README.md").read_bytes() + b"\n# PMM-KEEP\n"
    summary = (out / "SUMMARY.md").read_bytes()
    pdf = b"%PDF-1.4 PMM-KEEP\n"
    (out / "README.md").write_bytes(readme)
    (out / "SUMMARY.pdf").write_bytes(pdf)
    _evidence().assemble(export_dir=tmp_path, out_dir=out)
    assert hashlib.sha256((out / "decision-log.zip").read_bytes()).hexdigest() == log_sha
    assert hashlib.sha256((out / "decision-log.tampered.zip").read_bytes()).hexdigest() == tamp_sha
    assert (out / "README.md").read_bytes() == readme
    assert (out / "SUMMARY.md").read_bytes() == summary
    assert (out / "SUMMARY.pdf").read_bytes() == pdf


def test_repack_rebuilds_manifest_and_zip_only(tmp_path: Path) -> None:
    src = _ROOT / "docs" / "demo" / "evidence"
    dest = tmp_path / "evidence"
    shutil.copytree(src, dest)
    log_sha = hashlib.sha256((dest / "decision-log.zip").read_bytes()).hexdigest()
    tamp_sha = hashlib.sha256((dest / "decision-log.tampered.zip").read_bytes()).hexdigest()
    pmm = {name: (dest / name).read_bytes() for name in PMM_G6}
    sample = _evidence().repack(dest)
    assert hashlib.sha256((dest / "decision-log.zip").read_bytes()).hexdigest() == log_sha
    assert hashlib.sha256((dest / "decision-log.tampered.zip").read_bytes()).hexdigest() == tamp_sha
    for name, data in pmm.items():
        assert (dest / name).read_bytes() == data
    manifest = json.loads((dest / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["files"]["SUMMARY.pdf"]["sha256"] == PMM_G6["SUMMARY.pdf"]
    with zipfile.ZipFile(sample) as archive:
        names = set(archive.namelist())
    assert "SUMMARY.pdf" in names
    assert "SPEC.md" not in names
    assert "src/summary.css" not in names
    assert "hermes-evidence-sample.zip" not in names


def test_verify_committed_pack_ok() -> None:
    _evidence().verify_committed_pack(_ROOT / "docs" / "demo" / "evidence")


def test_verify_committed_pack_reports_drift(tmp_path: Path) -> None:
    dest = tmp_path / "evidence"
    shutil.copytree(_ROOT / "docs" / "demo" / "evidence", dest)
    (dest / "README.md").write_bytes((dest / "README.md").read_bytes() + b"\n# drift\n")
    with pytest.raises(SystemExit, match="drift") as caught:
        _evidence().verify_committed_pack(dest)
    assert "README.md" in str(caught.value)


def test_evidence_default_does_not_rewrite_committed_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "evidence"
    shutil.copytree(_ROOT / "docs" / "demo" / "evidence", dest)
    before = {
        path.relative_to(dest).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in dest.rglob("*")
        if path.is_file()
    }
    mod = _evidence()
    monkeypatch.setattr(mod, "OUT_DEFAULT", dest)
    assert mod.main([]) == 0
    after = {
        path.relative_to(dest).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in dest.rglob("*")
        if path.is_file()
    }
    assert before == after


def test_summary_has_no_no_gateway_claim_and_matches_readme() -> None:
    from pypdf import PdfReader

    folder = _ROOT / "docs" / "demo" / "evidence"
    readme = (folder / "README.md").read_text(encoding="utf-8")
    summary = (folder / "SUMMARY.md").read_text(encoding="utf-8")
    _assert_summary_matches_readme_gateway(summary, readme)
    generated = _evidence()._summary([], "ok checked=0 head=" + "a" * 64)
    _assert_summary_matches_readme_gateway(generated, readme)
    reader = PdfReader(folder / "SUMMARY.pdf")
    assert len(reader.pages) == 1
    pdf_text = reader.pages[0].extract_text() or ""
    compact = pdf_text.replace(" ", "").replace("\n", "")
    assert "no gateway" not in pdf_text.lower(), pdf_text
    assert "PreToolUse" in compact
    for needle in ("7d78419", "SQLite", "Postgres", "HERMES_GATEWAY_BIND", "macOS"):
        assert needle in pdf_text, needle


def test_live_check_records_dod_known_limits() -> None:
    live = (_ROOT / "docs" / "gateway" / "live-check.md").read_text(encoding="utf-8")
    limits = (_ROOT / "docs" / "demo" / "evidence" / "limits" / "known-limits.md").read_text(
        encoding="utf-8"
    )
    generated = _evidence().KNOWN_LIMITS
    for blob in (live, limits, generated):
        assert "7d78419" in blob
        assert "2026-12-04" in blob
        assert "535 passed" in blob
        assert "6 skipped" in blob
        assert "SQLite" in blob
        assert "Postgres" in blob
        assert "docker-compose" in blob
        assert "HERMES_GATEWAY_BIND" in blob
        assert "macOS" in blob
    assert "Not verified" in live or "not verified" in live.lower()
    assert "open DoD" in live or "open DoD" in limits or "Not verified" in limits


def test_demo_guide_drops_false_security_claims() -> None:
    guide = (_ROOT / "docs" / "demo" / "DEMO.md").read_text(encoding="utf-8")
    assert "make demo" in guide
    assert "scripted" in guide.lower()
    assert "R1-2" in guide
    assert "CODE_AGENTS_ENABLED=false" in guide
    assert "CODE_AGENTS_ENABLED=true" in guide
    assert "./media/" in guide
    for banned in ("chain intact", "encrypted", "signed manifest", "rm -rf"):
        assert banned not in guide, banned
