"""Image pip freeze must match uv.lock export (same dependency groups)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _mod():
    spec = importlib.util.spec_from_file_location(
        "check_image_lock", _ROOT / "scripts" / "check_image_lock.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_version_mismatch_fails() -> None:
    check = _mod()
    errors = check.diff_pins(
        lock_text="fastapi==0.136.3\nqdrant-client==1.18.0\nh2==4.4.1\n",
        image_text="fastapi==0.165.1\nqdrant-client==1.20.0\nh2==4.3.0\n",
    )
    joined = "\n".join(errors)
    assert "fastapi" in joined
    assert "0.136.3" in joined and "0.165.1" in joined
    assert "qdrant-client" in joined
    assert "h2" in joined


def test_identical_pins_pass() -> None:
    check = _mod()
    text = "fastapi==0.136.3\nqdrant-client==1.18.0\n"
    assert check.diff_pins(lock_text=text, image_text=text) == []


def test_missing_lock_package_fails() -> None:
    check = _mod()
    errors = check.diff_pins(
        lock_text="fastapi==0.136.3\nstarlette==1.3.1\n",
        image_text="fastapi==0.136.3\n",
    )
    joined = "\n".join(errors)
    assert "starlette" in joined
    assert "missing" in joined.lower()


def test_extra_image_package_fails() -> None:
    check = _mod()
    errors = check.diff_pins(
        lock_text="fastapi==0.136.3\n",
        image_text="fastapi==0.136.3\npsutil==7.0.0\n",
    )
    joined = "\n".join(errors)
    assert "psutil" in joined
    assert "extra" in joined.lower()


def test_installer_and_project_packages_are_ignored() -> None:
    check = _mod()
    errors = check.diff_pins(
        lock_text="fastapi==0.136.3\n",
        image_text=(
            "fastapi==0.136.3\n"
            "pip==24.0\n"
            "setuptools==70.0.0\n"
            "wheel==0.45.1\n"
            "uv==0.9.7\n"
            "hermes-backend==1.5.0\n"
        ),
    )
    assert errors == []


def test_normalizes_name_underscores_and_case() -> None:
    check = _mod()
    errors = check.diff_pins(
        lock_text="Qdrant_Client==1.18.0\n",
        image_text="qdrant-client==1.18.0\n",
    )
    assert errors == []


def test_strips_env_markers_and_extras() -> None:
    check = _mod()
    errors = check.diff_pins(
        lock_text="uvloop==0.21.0 ; sys_platform != 'win32'\nhttpx[http2]==0.28.1\n",
        image_text="uvloop==0.21.0\nhttpx==0.28.1\n",
    )
    assert errors == []


def test_skips_pins_whose_markers_do_not_match_linux_311() -> None:
    check = _mod()
    errors = check.diff_pins(
        lock_text=(
            "colorama==0.4.6 ; sys_platform == 'win32'\n"
            "numpy==2.2.6 ; python_full_version < '3.11'\n"
            "numpy==2.4.6 ; python_full_version >= '3.11'\n"
            "greenlet==3.5.3 ; platform_machine == 'x86_64'\n"
        ),
        image_text="numpy==2.4.6\ngreenlet==3.5.3\n",
    )
    assert errors == []


def test_empty_lock_export_fails() -> None:
    check = _mod()
    errors = check.diff_pins(lock_text="# header only\n", image_text="fastapi==0.136.3\n")
    assert errors
    assert any("empty" in e.lower() for e in errors)


def test_unparsed_requirement_line_fails() -> None:
    check = _mod()
    errors = check.diff_pins(
        lock_text="fastapi==0.136.3\n",
        image_text="fastapi==0.136.3\nsneaky @ https://example.invalid/sneaky.whl\n",
    )
    joined = "\n".join(errors)
    assert "unparsed" in joined.lower()
    assert "sneaky" in joined


def test_main_exits_nonzero_on_mismatch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = _mod()
    lock = tmp_path / "lock.txt"
    image = tmp_path / "image.txt"
    lock.write_text("fastapi==0.136.3\n", encoding="utf-8")
    image.write_text("fastapi==0.165.1\n", encoding="utf-8")
    rc = check.main([str(lock), str(image)])
    assert rc == 1
    out = capsys.readouterr().out + capsys.readouterr().err
    assert "fastapi" in out
