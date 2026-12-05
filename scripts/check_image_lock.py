#!/usr/bin/env python3
"""Fail if a Docker image pip freeze does not match a uv.lock export.

Usage:
  python3 scripts/check_image_lock.py <lock-export.txt> <image-freeze.txt>
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

# Installer tooling and the virtual project itself are not lock pins.
IGNORE = frozenset(
    {
        "pip",
        "setuptools",
        "wheel",
        "uv",
        "hermes-backend",
    }
)

_PIN = re.compile(r"^([A-Za-z0-9_.-]+?)(?:\[[^\]]+\])?==([^;\s]+)(?:\s*;\s*(.*))?$")

# python:3.11-slim on linux/amd64 (compose E2E / prod image).
# Use patch >=3.11.5 so forks like soupsieve 4.x (requires-python >=3.11.5) match the image.
_MARKER_ENV = {
    "sys_platform": "linux",
    "platform_machine": "x86_64",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
    "platform_system": "Linux",
    "os_name": "posix",
    "extra": "",
}


class _Ver:
    """Minimal PEP 440-ish numeric compare for python_version markers."""

    def __init__(self, value: str) -> None:
        self.parts = tuple(int(p) if p.isdigit() else 0 for p in str(value).split("."))

    def _cmp(self, other: object) -> tuple[tuple[int, ...], tuple[int, ...]]:
        other_parts = other.parts if isinstance(other, _Ver) else _Ver(str(other)).parts
        n = max(len(self.parts), len(other_parts))
        return (self.parts + (0,) * (n - len(self.parts)), other_parts + (0,) * (n - len(other_parts)))

    def __lt__(self, other: object) -> bool:
        a, b = self._cmp(other)
        return a < b

    def __le__(self, other: object) -> bool:
        a, b = self._cmp(other)
        return a <= b

    def __gt__(self, other: object) -> bool:
        a, b = self._cmp(other)
        return a > b

    def __ge__(self, other: object) -> bool:
        a, b = self._cmp(other)
        return a >= b

    def __eq__(self, other: object) -> bool:
        a, b = self._cmp(other)
        return a == b

    def __ne__(self, other: object) -> bool:
        return not self == other


_MARKER_ENV["python_version"] = _Ver("3.11")
_MARKER_ENV["python_full_version"] = _Ver("3.11.5")


def _norm_name(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _marker_applies(marker: str) -> bool:
    """Evaluate a PEP 508 environment marker for the production image.

    Input is `uv export` of a committed lockfile (trusted). Unknown or
    unsafe syntax keeps the pin so a mismatch still fails CI.
    """
    if not marker.strip():
        return True
    try:
        tree = ast.parse(marker, mode="eval")
    except SyntaxError:
        return True
    for node in ast.walk(tree):
        if isinstance(node, (ast.Call, ast.Attribute, ast.Subscript, ast.Lambda)):
            return True
        if isinstance(node, ast.Name) and node.id not in _MARKER_ENV:
            return True
    try:
        return bool(eval(compile(tree, "<marker>", "eval"), {"__builtins__": {}}, _MARKER_ENV))
    except Exception:
        return True


def parse_pins(text: str) -> tuple[dict[str, str], list[str]]:
    pins: dict[str, str] = {}
    unparsed: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        match = _PIN.match(line)
        if not match:
            unparsed.append(line)
            continue
        if match.group(3) and not _marker_applies(match.group(3)):
            continue
        pins[_norm_name(match.group(1))] = match.group(2).strip()
    return pins, unparsed


def diff_pins(*, lock_text: str, image_text: str) -> list[str]:
    lock, lock_unparsed = parse_pins(lock_text)
    image, image_unparsed = parse_pins(image_text)
    errors: list[str] = []
    if not lock:
        errors.append("empty lock export: no name==version pins")
    for line in lock_unparsed:
        errors.append(f"unparsed lock line: {line}")
    for line in image_unparsed:
        errors.append(f"unparsed image line: {line}")
    for name, version in sorted(lock.items()):
        if name in IGNORE:
            continue
        have = image.get(name)
        if have is None:
            errors.append(f"missing in image: {name}=={version}")
        elif have != version:
            errors.append(f"mismatch {name}: lock={version} image={have}")
    for name, version in sorted(image.items()):
        if name in IGNORE:
            continue
        if name not in lock:
            errors.append(f"extra in image: {name}=={version}")
    return errors


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: check_image_lock.py LOCK_EXPORT IMAGE_FREEZE", file=sys.stderr)
        return 2
    lock_text = Path(args[0]).read_text(encoding="utf-8")
    image_text = Path(args[1]).read_text(encoding="utf-8")
    errors = diff_pins(lock_text=lock_text, image_text=image_text)
    if errors:
        print("image packages do not match uv.lock:")
        print("\n".join(errors))
        return 1
    print("ok: image packages match uv.lock")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
