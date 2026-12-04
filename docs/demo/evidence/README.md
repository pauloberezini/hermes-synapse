# Hermes Synapse: sample evidence pack

This is not legal advice. This pack does not make you compliant.

This sample pack does not include signed checkpoints; the zip log carries no signatures. In real use the pin is recorded off-host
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
- The zip log is tamper-evident with a pinned head hash. This sample pack does not include signed checkpoints; the zip log carries no signatures.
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
| `config/config-snapshot.json` | `HIGH_RISK_TOOLS` from `_high_risk_names()`, MCP rule, `pilot_default` false, commit |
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

Expect exit 0 and `ok checked=N head=H` on the clean check and the pinned check. Expect exit 1 and
`FAIL seq=1 entry_hash mismatch` on the third (see `negative-control-expected-output.txt`).

Regenerate from a checkout: `make evidence`.
