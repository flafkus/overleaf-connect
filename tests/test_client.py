from __future__ import annotations

import hashlib
from typing import Any

import pytest

from overleaf_connect.client import OverleafClient
from overleaf_connect.errors import OverleafError


PROJECT_ID = "64b7a81751e4d5f6a88f3980"


def _client() -> OverleafClient:
    return OverleafClient(cookies={"overleaf_session2": "test"})


def test_write_conflict_check_reads_full_large_file(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    content = "x" * 100_001
    client._read_hashes[(PROJECT_ID, "main.tex")] = hashlib.sha256(
        content.encode("utf-8")
    ).hexdigest()
    full_flags: list[bool] = []

    def fake_read_file(project_id: str, path: str, full: bool = False) -> dict[str, Any]:
        full_flags.append(full)
        return {"path": path, "content": content if full else content[:100_000]}

    monkeypatch.setattr(client, "resolve_project_id", lambda value: PROJECT_ID)
    monkeypatch.setattr(client, "read_file", fake_read_file)
    monkeypatch.setattr(
        client,
        "_tree",
        lambda project_id, refresh=False: (
            {"_id": "root", "folders": []},
            [],
        ),
    )
    monkeypatch.setattr(client, "_find_folder_id", lambda *args: "root")
    monkeypatch.setattr(client, "_upload_bytes", lambda *args: {"success": True})

    client.write_file(PROJECT_ID, "main.tex", "replacement")

    assert full_flags == [True]


def test_write_restores_original_when_replacement_upload_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    uploads: list[bytes] = []

    monkeypatch.setattr(client, "resolve_project_id", lambda value: PROJECT_ID)
    monkeypatch.setattr(
        client,
        "_tree",
        lambda project_id, refresh=False: (
            {"_id": "root", "folders": []},
            [{"path": "main.tex", "id": "doc-1", "type": "doc"}],
        ),
    )
    monkeypatch.setattr(client, "_find_folder_id", lambda *args: "root")
    monkeypatch.setattr(client, "_zip_file_bytes", lambda *args: b"original")
    monkeypatch.setattr(client, "_delete_entity", lambda *args: None)

    def fake_upload(
        project_id: str,
        folder_id: str,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        uploads.append(content)
        if len(uploads) == 1:
            raise OverleafError("temporary upload failure")
        return {"success": True}

    monkeypatch.setattr(client, "_upload_bytes", fake_upload)

    with pytest.raises(OverleafError, match="original file was restored"):
        client.write_file(PROJECT_ID, "main.tex", "replacement")

    assert uploads == [b"replacement", b"original"]


def test_write_does_not_delete_when_backup_cannot_be_downloaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    deleted = False

    monkeypatch.setattr(client, "resolve_project_id", lambda value: PROJECT_ID)
    monkeypatch.setattr(
        client,
        "_tree",
        lambda project_id, refresh=False: (
            {"_id": "root", "folders": []},
            [{"path": "main.tex", "id": "doc-1", "type": "doc"}],
        ),
    )
    monkeypatch.setattr(client, "_find_folder_id", lambda *args: "root")

    def fail_backup(*args: Any) -> bytes:
        raise OverleafError("backup failed")

    def mark_deleted(*args: Any) -> None:
        nonlocal deleted
        deleted = True

    monkeypatch.setattr(client, "_zip_file_bytes", fail_backup)
    monkeypatch.setattr(client, "_delete_entity", mark_deleted)

    with pytest.raises(OverleafError, match="backup failed"):
        client.write_file(PROJECT_ID, "main.tex", "replacement")

    assert not deleted


def test_duplicate_project_names_require_an_id(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    monkeypatch.setattr(
        client,
        "list_projects",
        lambda **kwargs: [
            {"id": PROJECT_ID, "name": "Paper"},
            {"id": "74b7a81751e4d5f6a88f3981", "name": "Paper"},
        ],
    )

    with pytest.raises(OverleafError, match="Use the project id"):
        client.resolve_project_id("Paper")


def test_list_files_reports_zip_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    monkeypatch.setattr(client, "resolve_project_id", lambda value: PROJECT_ID)
    monkeypatch.setattr(
        client,
        "_tree",
        lambda project_id: (_ for _ in ()).throw(OverleafError("realtime unavailable")),
    )
    monkeypatch.setattr(client, "_zip_names", lambda project_id: ["main.tex"])

    result = client.list_files(PROJECT_ID)

    assert result["source"] == "zip"
    assert result["files"] == [{"path": "main.tex", "id": None, "type": "file"}]
    assert "writes may fail" in result["warning"]


def test_compile_artifact_download_uses_authenticated_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    calls: list[tuple[str, str]] = []

    class _Response:
        ok = True
        text = "compile log"

    def fake_request(method: str, path: str, **kwargs: Any) -> _Response:
        calls.append((method, path))
        return _Response()

    monkeypatch.setattr(client, "_request", fake_request)

    result = client._download_output_text(
        {"url": "https://www.overleaf.com/output/log"},
        {"clsiserverid": "server-1"},
    )

    assert result == "compile log"
    assert calls == [("GET", "https://www.overleaf.com/output/log")]


def test_client_retries_only_idempotent_http_methods() -> None:
    client = _client()
    retry = client.session.get_adapter("https://").max_retries

    assert retry.total == 3
    assert 429 in retry.status_forcelist
    assert "GET" in retry.allowed_methods
    assert "POST" not in retry.allowed_methods


def test_list_projects_redacts_owner_email_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    monkeypatch.setattr(client, "fetch_dashboard", lambda: "<html></html>")
    monkeypatch.setattr(
        "overleaf_connect.client.extract_projects",
        lambda html: [
            {
                "id": PROJECT_ID,
                "name": "Paper",
                "archived": False,
                "trashed": False,
                "owner_email": "owner@example.com",
            }
        ],
    )

    redacted = client.list_projects()
    included = client.list_projects(include_owner_email=True)

    assert "owner_email" not in redacted[0]
    assert included[0]["owner_email"] == "owner@example.com"


def test_download_pdf_rejects_destination_outside_allowed_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    client = _client()
    allowed = tmp_path / "allowed"
    monkeypatch.setenv("OVERLEAF_OUTPUT_DIR", str(allowed))
    monkeypatch.setattr(
        client,
        "compile",
        lambda project_id: pytest.fail("compile should not run for an invalid destination"),
    )

    with pytest.raises(OverleafError, match="must be inside"):
        client.download_pdf(PROJECT_ID, str(tmp_path / "outside.pdf"))


def test_download_pdf_resolves_relative_destination_under_allowed_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    client = _client()
    allowed = tmp_path / "allowed"
    cached = tmp_path / "cached.pdf"
    cached.write_bytes(b"%PDF-test")
    monkeypatch.setenv("OVERLEAF_OUTPUT_DIR", str(allowed))
    monkeypatch.setattr(
        client,
        "compile",
        lambda project_id: {
            "project_id": project_id,
            "status": "success",
            "pdf_path": str(cached),
            "errors": [],
        },
    )

    result = client.download_pdf(PROJECT_ID, "papers/result.pdf")

    expected = allowed / "papers" / "result.pdf"
    assert expected.read_bytes() == b"%PDF-test"
    assert result["pdf_path"] == str(expected.resolve())
