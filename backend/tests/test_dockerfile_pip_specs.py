"""Dockerfile RUN lines are /bin/sh: unquoted >= is stdout redirection."""
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def _pip_blocks(text: str) -> list[str]:
    lines = text.splitlines()
    blocks = []
    i = 0
    while i < len(lines):
        if lines[i].startswith("RUN pip install"):
            block = [lines[i]]
            while block[-1].rstrip().endswith("\\"):
                i += 1
                block.append(lines[i])
            blocks.append("\n".join(block))
        i += 1
    return blocks


def test_prod_dockerfile_syncs_from_lock_and_dev_quotes_pip_specs():
    prod = (BACKEND / "Dockerfile").read_text()
    dev = (BACKEND / "Dockerfile.dev").read_text()
    for text in (prod, dev):
        for block in _pip_blocks(text):
            for line in block.splitlines():
                if ">=" not in line:
                    continue
                spec = line.strip().rstrip("\\").strip()
                assert spec.startswith('"') and spec.endswith('"'), spec
    # Prod image installs from uv.lock (psycopg2-binary via --group postgres).
    assert "uv sync --frozen" in prod
    assert "uv.lock" in prod
    assert "--no-dev" in prod
    assert "--group postgres" in prod
    assert "ghcr.io/astral-sh/uv:0.13.13" in prod
    assert "git" in prod
    assert "/app/.venv/bin" in prod
    assert "RUN pip install" not in prod
    assert '"psycopg[binary]>=3.1.0"' not in prod
    # Dev image still uses pip + constraints.txt; keep quoted specs.
    assert "-c /tmp/constraints.txt" in dev


def test_e2e_ci_runs_zoneinfo_and_git_sanity_in_image():
    workflow = (BACKEND.parent / ".github/workflows/test.yml").read_text()
    assert "from zoneinfo import ZoneInfo" in workflow
    assert 'ZoneInfo("Asia/Jerusalem")' in workflow
    assert "git --version" in workflow
    assert "check_image_lock.py" in workflow


def test_pip_audit_ci_audits_image_marker_pins():
    """Marked uv.lock forks must be evaluated, not dropped by grep -v ';'."""
    workflow = (BACKEND.parent / ".github/workflows/pip-audit.yml").read_text()
    assert "grep -v ';'" not in workflow
    assert "grep -v \";\"" not in workflow
    assert "--no-dev" in workflow
    assert "--group postgres" in workflow
    assert "check_image_lock.py" in workflow
    assert "pip-audit" in workflow
