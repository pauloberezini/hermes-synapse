"""Regression: POST /api/upload must not write outside data/uploads."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.auth import active_sessions
from backend.main import app

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_UPLOADS_DIR = (_BACKEND_DIR / "data" / "uploads").resolve()
_DATA_DIR = _UPLOADS_DIR.parent

client = TestClient(app)
client.headers = {"Authorization": "Bearer test-token"}
active_sessions.add("test-token")

_TRAVERSAL_NAMES = [
    "../qa_traversal.txt",
    "..\\qa_traversal.txt",
    "/etc/qa_upload_abs.txt",
    "a/../../qa_traversal.txt",
    "a\\..\\..\\qa_traversal.txt",
]


def _outside_targets() -> list[Path]:
    return [
        _DATA_DIR / "qa_traversal.txt",
        _DATA_DIR / "qa_upload_abs.txt",
        Path("/etc/qa_upload_abs.txt"),
        Path("/tmp/qa_upload_escape.txt"),
    ]


def _snapshot_outside() -> dict[Path, tuple[bool, bytes | None]]:
    snap: dict[Path, tuple[bool, bytes | None]] = {}
    for path in _outside_targets():
        exists = path.exists()
        content = path.read_bytes() if exists and path.is_file() else None
        snap[path] = (exists, content)
    return snap


def _assert_nothing_written_outside(before: dict[Path, tuple[bool, bytes | None]]) -> None:
    for path, (existed, content) in before.items():
        if not existed:
            assert not path.exists(), f"upload wrote outside uploads_dir: {path}"
        elif content is not None and path.is_file():
            assert path.read_bytes() == content, f"upload mutated file outside uploads_dir: {path}"


def _assert_stored_inside_uploads(response) -> None:
    stored: list[Path] = []
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    for key in ("filename", "stored_as", "stored_filename"):
        name = body.get(key)
        if isinstance(name, str) and name and name not in (".", "..") and "/" not in name and "\\" not in name:
            candidate = (_UPLOADS_DIR / name).resolve()
            if candidate.is_file():
                stored.append(candidate)
    filepath = body.get("filepath")
    if isinstance(filepath, str) and filepath:
        stored.append(Path(filepath).resolve())
    assert stored, f"200 upload did not report a stored path: {body}"
    for path in stored:
        assert path.is_relative_to(_UPLOADS_DIR), f"stored path escaped uploads_dir: {path}"
        assert path.is_file()
        assert not path.is_symlink()


def _post_upload(filename: str, content: bytes = b"pwned"):
    return client.post(
        "/api/upload",
        files={"file": (filename, io.BytesIO(content), "text/plain")},
    )


def _post_raw_upload(filename: str, content: bytes = b"pwned"):
    boundary = "----HermesUploadBoundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: text/plain\r\n"
        f"\r\n"
    ).encode("latin-1") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
    return client.post(
        "/api/upload",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )


def _cleanup_uploads(*names: str) -> None:
    for name in names:
        path = _UPLOADS_DIR / name
        if path.is_file() or path.is_symlink():
            path.unlink()


@pytest.mark.parametrize("filename", _TRAVERSAL_NAMES)
def test_upload_traversal_filename_stays_inside_uploads(filename: str) -> None:
    before = _snapshot_outside()
    created: list[Path] = []
    if _UPLOADS_DIR.is_dir():
        created = [p.resolve() for p in _UPLOADS_DIR.iterdir()]
    try:
        response = _post_upload(filename)
        assert response.status_code in (200, 400)
        _assert_nothing_written_outside(before)
        if response.status_code == 200:
            _assert_stored_inside_uploads(response)
    finally:
        _assert_nothing_written_outside(before)
        if _UPLOADS_DIR.is_dir():
            for path in _UPLOADS_DIR.iterdir():
                resolved = path.resolve()
                if resolved not in created and resolved.is_file():
                    resolved.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "filename",
    [
        "%2e%2e%2fqa_traversal.txt",
        "%2e%2e/%2e%2e/qa_traversal.txt",
        "..%2fqa_traversal.txt",
        "..%5cqa_traversal.txt",
    ],
)
def test_upload_url_encoded_traversal_stays_inside_uploads(filename: str) -> None:
    before = _snapshot_outside()
    created: list[Path] = []
    if _UPLOADS_DIR.is_dir():
        created = [p.resolve() for p in _UPLOADS_DIR.iterdir()]
    try:
        response = _post_raw_upload(filename)
        assert response.status_code in (200, 400)
        _assert_nothing_written_outside(before)
        if response.status_code == 200:
            _assert_stored_inside_uploads(response)
    finally:
        _assert_nothing_written_outside(before)
        if _UPLOADS_DIR.is_dir():
            for path in _UPLOADS_DIR.iterdir():
                resolved = path.resolve()
                if resolved not in created and resolved.is_file():
                    resolved.unlink(missing_ok=True)


def test_upload_nul_filename_rejected_or_safe() -> None:
    before = _snapshot_outside()
    created: list[Path] = []
    if _UPLOADS_DIR.is_dir():
        created = [p.resolve() for p in _UPLOADS_DIR.iterdir()]
    try:
        response = _post_raw_upload("qa_nul\x00.txt")
        assert response.status_code in (200, 400)
        _assert_nothing_written_outside(before)
        if response.status_code == 200:
            _assert_stored_inside_uploads(response)
            body = response.json()
            for key in ("filename", "original_filename", "stored_as"):
                value = body.get(key)
                if isinstance(value, str):
                    assert "\x00" not in value
    finally:
        _assert_nothing_written_outside(before)
        if _UPLOADS_DIR.is_dir():
            for path in _UPLOADS_DIR.iterdir():
                resolved = path.resolve()
                if resolved not in created and resolved.is_file():
                    resolved.unlink(missing_ok=True)


def test_upload_rejects_dot_and_empty_names() -> None:
    before = _snapshot_outside()
    try:
        for filename in ("", ".", ".."):
            response = _post_upload(filename)
            assert response.status_code in (400, 422)
            _assert_nothing_written_outside(before)
    finally:
        _assert_nothing_written_outside(before)


def test_upload_does_not_follow_symlink_out_of_uploads() -> None:
    _UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    outside = _DATA_DIR / "qa_symlink_target.txt"
    if outside.exists():
        outside.unlink()
    link = _UPLOADS_DIR / "innocent.txt"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(outside)
    response = None
    try:
        response = _post_upload("innocent.txt", b"pwned-via-symlink")
        assert response.status_code in (200, 400)
        assert not outside.exists() or outside.read_bytes() != b"pwned-via-symlink"
        if response.status_code == 200:
            _assert_stored_inside_uploads(response)
    finally:
        if link.exists() or link.is_symlink():
            link.unlink()
        if outside.exists():
            outside.unlink()
        _cleanup_uploads("innocent.txt")
        if response is not None and response.status_code == 200:
            body = response.json()
            for key in ("filename", "stored_as", "stored_filename"):
                name = body.get(key)
                if isinstance(name, str):
                    _cleanup_uploads(name)


def test_normal_upload_still_works() -> None:
    content = b"month,revenue\nJan,100\n"
    file_name = "safe_sales.csv"
    _cleanup_uploads(file_name)
    _UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    before = {p.resolve() for p in _UPLOADS_DIR.iterdir()} if _UPLOADS_DIR.is_dir() else set()
    try:
        response = _post_upload(file_name, content)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        _assert_stored_inside_uploads(response)
        listed = client.get("/api/uploads")
        assert listed.status_code == 200
        names = {row["name"] for row in listed.json()}
        stored_name = data.get("filename")
        assert stored_name in names
        stored_path = (_UPLOADS_DIR / stored_name).resolve()
        assert stored_path.is_relative_to(_UPLOADS_DIR)
        assert stored_path.read_bytes() == content
        original = data.get("original_filename", stored_name)
        assert original == file_name or stored_name == file_name
    finally:
        after = {p.resolve() for p in _UPLOADS_DIR.iterdir()} if _UPLOADS_DIR.is_dir() else set()
        for path in after - before:
            if path.is_file():
                path.unlink()
        _cleanup_uploads(file_name)
