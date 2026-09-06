from __future__ import annotations

from typing import Any

import pytest

from pathlib import Path

from overleaf_connect.client import (
    MAX_READ_CHARS,
    OverleafClient,
    ReadState,
    content_digest,
    output_dir,
)
from overleaf_connect.errors import OverleafError, WriteConflictError


PROJECT_ID = "64b7a81751e4d5f6a88f3980"


def _client() -> OverleafClient:
    return OverleafClient(cookies={"overleaf_session2": "test"})


def test_write_conflict_check_reads_full_large_file(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    content = "x" * 100_001
    client._read_hashes[(PROJECT_ID, "main.tex")] = ReadState(
        content_digest(content), truncated=False
    )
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


def test_output_dir_defaults_under_the_user_home_not_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.delenv("OVERLEAF_OUTPUT_DIR", raising=False)
    home = tmp_path / "home"
    (home / "Downloads").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    resolved = output_dir()

    assert resolved == (home / "Downloads" / "overleaf-connect").resolve()
    assert Path.cwd() not in resolved.parents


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


def _doc_tree(client: OverleafClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "resolve_project_id", lambda value: PROJECT_ID)
    monkeypatch.setattr(
        client,
        "_tree",
        lambda project_id, refresh=False: (
            {"_id": "root", "folders": []},
            [{"path": "main.tex", "id": "doc-1", "type": "doc"}],
        ),
    )


def test_content_digest_ignores_overleaf_line_ending_normalisation() -> None:
    assert content_digest("a\r\nb\n") == content_digest("a\nb")
    assert content_digest("a\nb") != content_digest("a\nc")


def test_write_file_refuses_to_write_back_a_partially_read_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    content = "y" * (MAX_READ_CHARS + 500)

    class _Response:
        ok = True
        text = content

    _doc_tree(client, monkeypatch)
    monkeypatch.setattr(client, "_request", lambda method, path, **kwargs: _Response())

    partial = client.read_file(PROJECT_ID, "main.tex")

    assert partial["truncated"] is True
    assert len(partial["content"]) == MAX_READ_CHARS

    with pytest.raises(WriteConflictError, match="only read in part"):
        client.write_file(PROJECT_ID, "main.tex", partial["content"])


def test_full_read_clears_the_partial_read_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    content = "y" * (MAX_READ_CHARS + 500)
    uploaded: list[bytes] = []

    class _Response:
        ok = True
        text = content

    def record_upload(
        project_id: str,
        folder_id: str,
        filename: str,
        data: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        uploaded.append(data)
        return {"success": True}

    _doc_tree(client, monkeypatch)
    monkeypatch.setattr(client, "_request", lambda method, path, **kwargs: _Response())
    monkeypatch.setattr(client, "_find_folder_id", lambda *args: "root")
    monkeypatch.setattr(client, "_zip_file_bytes", lambda *args: b"original")
    monkeypatch.setattr(client, "_delete_entity", lambda *args: None)
    monkeypatch.setattr(client, "_upload_bytes", record_upload)

    whole = client.read_file(PROJECT_ID, "main.tex", full=True)

    assert whole["truncated"] is False

    client.write_file(PROJECT_ID, "main.tex", "short replacement")

    assert uploaded == [b"short replacement"]


def test_edit_file_reads_the_file_once(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    reads: list[bool] = []
    uploaded: list[bytes] = []

    def fake_read_file(project_id: str, path: str, full: bool = False) -> dict[str, Any]:
        reads.append(full)
        text = "hello world"
        client._read_hashes[(project_id, path)] = ReadState(content_digest(text), False)
        return {"path": path, "content": text}

    def record_upload(
        project_id: str,
        folder_id: str,
        filename: str,
        data: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        uploaded.append(data)
        return {"success": True}

    monkeypatch.setattr(client, "resolve_project_id", lambda value: PROJECT_ID)
    monkeypatch.setattr(client, "read_file", fake_read_file)
    monkeypatch.setattr(
        client,
        "_tree",
        lambda project_id, refresh=False: ({"_id": "root", "folders": []}, []),
    )
    monkeypatch.setattr(client, "_find_folder_id", lambda *args: "root")
    monkeypatch.setattr(client, "_upload_bytes", record_upload)

    result = client.edit_file(PROJECT_ID, "main.tex", "world", "there")

    assert reads == [True]
    assert uploaded == [b"hello there"]
    assert result["replacements"] == 1


def test_edit_file_detects_a_change_since_the_callers_last_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    monkeypatch.setattr(client, "resolve_project_id", lambda value: PROJECT_ID)
    client._read_hashes[(PROJECT_ID, "main.tex")] = ReadState(
        content_digest("what the caller saw"), False
    )
    monkeypatch.setattr(
        client,
        "read_file",
        lambda project_id, path, full=False: {
            "path": path,
            "content": "somebody else rewrote this",
        },
    )

    with pytest.raises(WriteConflictError, match="changed on Overleaf"):
        client.edit_file(PROJECT_ID, "main.tex", "somebody", "nobody")


class _SettingsResponse:
    def __init__(self, status_code: int = 204) -> None:
        self.status_code = status_code
        self.ok = status_code < 400


def _write_fixture(
    client: OverleafClient,
    monkeypatch: pytest.MonkeyPatch,
    root_doc_id: str | None,
    calls: list[tuple[str, str, Any]],
    status_code: int = 204,
) -> None:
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
    monkeypatch.setattr(client, "_mutating_headers", lambda: {})
    client._root_doc_ids[PROJECT_ID] = root_doc_id

    def fake_request(method: str, path: str, **kwargs: Any) -> _SettingsResponse:
        calls.append((method, path, kwargs.get("json")))
        return _SettingsResponse(status_code)

    monkeypatch.setattr(client, "_request", fake_request)


def test_replacing_the_main_document_repoints_it_at_the_new_entity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    calls: list[tuple[str, str, Any]] = []
    _write_fixture(client, monkeypatch, root_doc_id="doc-1", calls=calls)
    monkeypatch.setattr(
        client,
        "_upload_bytes",
        lambda *args: {"success": True, "entity_id": "doc-2", "entity_type": "doc"},
    )

    result = client.write_file(PROJECT_ID, "main.tex", "new content")

    assert result["warning"] is None
    assert calls == [("POST", f"/project/{PROJECT_ID}/settings", {"rootDocId": "doc-2"})]
    assert client._root_doc_ids[PROJECT_ID] == "doc-2"


def test_replacing_an_ordinary_file_leaves_the_main_document_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    calls: list[tuple[str, str, Any]] = []
    _write_fixture(client, monkeypatch, root_doc_id="some-other-doc", calls=calls)
    monkeypatch.setattr(
        client,
        "_upload_bytes",
        lambda *args: {"success": True, "entity_id": "doc-2", "entity_type": "doc"},
    )

    result = client.write_file(PROJECT_ID, "main.tex", "new content")

    assert result["warning"] is None
    assert calls == []
    assert client._root_doc_ids[PROJECT_ID] == "some-other-doc"


def test_a_failed_settings_call_warns_instead_of_failing_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    calls: list[tuple[str, str, Any]] = []
    _write_fixture(client, monkeypatch, root_doc_id="doc-1", calls=calls, status_code=500)
    monkeypatch.setattr(
        client,
        "_upload_bytes",
        lambda *args: {"success": True, "entity_id": "doc-2", "entity_type": "doc"},
    )

    result = client.write_file(PROJECT_ID, "main.tex", "new content")

    assert result["path"] == "main.tex"
    assert "main document" in result["warning"]
    assert "500" in result["warning"]


def test_restoring_a_backup_also_repoints_the_main_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    calls: list[tuple[str, str, Any]] = []
    uploads: list[bytes] = []
    _write_fixture(client, monkeypatch, root_doc_id="doc-1", calls=calls)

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
        return {"success": True, "entity_id": "doc-restored"}

    monkeypatch.setattr(client, "_upload_bytes", fake_upload)

    with pytest.raises(OverleafError, match="original file was restored"):
        client.write_file(PROJECT_ID, "main.tex", "replacement")

    assert uploads == [b"replacement", b"original"]
    assert calls == [
        ("POST", f"/project/{PROJECT_ID}/settings", {"rootDocId": "doc-restored"})
    ]
