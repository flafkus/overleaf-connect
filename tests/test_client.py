from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from overleaf_connect.client import (
    COMPILE_TIMEOUT_S,
    MAX_READ_CHARS,
    OverleafClient,
    content_digest,
    output_dir,
)
from overleaf_connect.errors import (
    AuthenticationError,
    OverleafError,
    PermissionDeniedError,
    WriteConflictError,
)

PROJECT_ID = "64b7a81751e4d5f6a88f3980"


def _client() -> OverleafClient:
    return OverleafClient(cookies={"overleaf_session2": "test"})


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


def test_list_projects_includes_owner_email(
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

    assert client.list_projects()[0]["owner_email"] == "owner@example.com"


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

    with pytest.raises(WriteConflictError, match="not been read in full"):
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
    monkeypatch.setattr(client, "_upload_bytes", record_upload)

    whole = client.read_file(PROJECT_ID, "main.tex", full=True)

    assert whole["truncated"] is False

    client.write_file(PROJECT_ID, "main.tex", "short replacement")

    assert uploaded == [b"short replacement"]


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
    monkeypatch.setattr(client, "_mutating_headers", dict)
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

    result = client.write_file(PROJECT_ID, "main.tex", "new content", force=True)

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

    result = client.write_file(PROJECT_ID, "main.tex", "new content", force=True)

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

    result = client.write_file(PROJECT_ID, "main.tex", "new content", force=True)

    assert result["path"] == "main.tex"
    assert "main document" in result["warning"]
    assert "500" in result["warning"]


class _FakeProject:
    """In-memory stand-in for one project, wired in below the client's guards."""

    def __init__(self, client: OverleafClient, monkeypatch: pytest.MonkeyPatch, **files: str) -> None:
        self.files = {f"{name}.tex": text for name, text in files.items()}
        self.upload_error: Exception | None = None
        self.delay = 0.0
        monkeypatch.setattr(client, "resolve_project_id", lambda value: PROJECT_ID)
        monkeypatch.setattr(client, "_tree", self._tree)
        monkeypatch.setattr(client, "_fetch_text", self._fetch)
        monkeypatch.setattr(client, "_upload_bytes", self._upload)

    def _tree(self, project_id: str, refresh: bool = False) -> tuple[dict[str, Any], list[Any]]:
        rows = [{"path": path, "id": path, "type": "doc"} for path in self.files]
        return {"_id": "root", "folders": []}, rows

    def _fetch(self, project_id: str, path: str) -> tuple[str, str]:
        text = self.files[path]
        time.sleep(self.delay)
        return text, "realtime"

    def _upload(
        self, project_id: str, folder_id: str, filename: str, content: bytes, content_type: str
    ) -> dict[str, Any]:
        if self.upload_error:
            raise self.upload_error
        self.files[filename] = content.decode()
        return {"success": True, "entity_id": filename}


def test_overwrite_uploads_in_place_without_deleting(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    project = _FakeProject(client, monkeypatch, main="original")
    monkeypatch.setattr(
        client, "_request", lambda method, path, **kw: pytest.fail(f"unexpected {method} {path}")
    )

    client.write_file(PROJECT_ID, "main.tex", "new", force=True)
    assert project.files == {"main.tex": "new"}

    project.upload_error = OverleafError("temporary upload failure")
    with pytest.raises(OverleafError, match="temporary upload failure"):
        client.write_file(PROJECT_ID, "main.tex", "newer")
    assert project.files == {"main.tex": "new"}


def test_write_refuses_an_existing_unread_file(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    project = _FakeProject(client, monkeypatch, main="original")

    with pytest.raises(WriteConflictError, match="has not been read"):
        client.write_file(PROJECT_ID, "main.tex", "new")
    client.write_file(PROJECT_ID, "fresh.tex", "created")
    client.write_file(PROJECT_ID, "fresh.tex", "rewritten")

    assert project.files == {"main.tex": "original", "fresh.tex": "rewritten"}


def test_write_detects_an_outside_change(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    project = _FakeProject(client, monkeypatch, main="original")
    client.read_file(PROJECT_ID, "main.tex")
    project.files["main.tex"] = "somebody else"

    for _ in range(2):  # a refused write or edit must not disarm the guard
        with pytest.raises(WriteConflictError, match="changed on Overleaf"):
            client.write_file(PROJECT_ID, "main.tex", "new")
        with pytest.raises(WriteConflictError, match="changed on Overleaf"):
            client.edit_file(PROJECT_ID, "main.tex", "somebody", "nobody")


def test_edit_does_not_count_as_having_read_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    project = _FakeProject(client, monkeypatch, main="hello world")

    result = client.edit_file(PROJECT_ID, "main.tex", "world", "there")

    assert result["replacements"] == 1
    assert project.files["main.tex"] == "hello there"
    with pytest.raises(WriteConflictError, match="not been read in full"):
        client.write_file(PROJECT_ID, "main.tex", "new")


def test_parallel_edits_to_one_file_all_survive(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    project = _FakeProject(client, monkeypatch, main="a0 a1 a2 a3")
    project.delay = 0.02
    threads = [
        threading.Thread(target=client.edit_file, args=(PROJECT_ID, "main.tex", f"a{i}", f"b{i}"))
        for i in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert project.files["main.tex"] == "b0 b1 b2 b3"


class _HttpResponse:
    def __init__(self, status_code: int, text: str = "", url: str = "https://www.overleaf.com/x") -> None:
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = text
        self.url = url

    def raise_for_status(self) -> None:
        pass


def _serve(
    client: OverleafClient,
    monkeypatch: pytest.MonkeyPatch,
    dashboard: _HttpResponse,
    good_token: str | None,
) -> list[tuple[str, str]]:
    """Answer the dashboard as given, and everything else 403 unless the token is good."""
    calls: list[tuple[str, str]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _HttpResponse:
        calls.append((method, url.removeprefix("https://www.overleaf.com")))
        if url.endswith("/project"):
            return dashboard
        token = (kwargs.get("headers") or {}).get("X-CSRF-TOKEN")
        return _HttpResponse(200 if good_token and token == good_token else 403)

    monkeypatch.setattr(client.session, "request", fake)
    monkeypatch.setattr("overleaf_connect.client.persist_session", lambda session: None)
    client._csrf = "stale"
    return calls


FRESH_DASHBOARD = _HttpResponse(200, '<meta name="ol-csrfToken" content="fresh">')


def test_403_retries_once_with_a_fresh_csrf_token(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = _serve(client, monkeypatch, FRESH_DASHBOARD, good_token="fresh")

    assert client.trash_project(PROJECT_ID)["trashed"] is True
    trash = ("POST", f"/project/{PROJECT_ID}/trash")
    assert calls == [trash, ("GET", "/project"), trash]


def test_403_with_a_working_login_is_a_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    calls = _serve(client, monkeypatch, FRESH_DASHBOARD, good_token=None)

    with pytest.raises(PermissionDeniedError, match="lacks permission"):
        client.trash_project(PROJECT_ID)
    assert len(calls) == 3


def test_403_with_an_expired_login_is_an_authentication_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    login = _HttpResponse(200, url="https://www.overleaf.com/login")
    _serve(client, monkeypatch, login, good_token=None)

    with pytest.raises(AuthenticationError):
        client.trash_project(PROJECT_ID)


def test_compile_waits_longer_than_other_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    timeouts: list[Any] = []

    class _Response:
        ok = True

        def json(self) -> dict[str, Any]:
            return {"status": "failure", "outputFiles": []}

    def fake_request(method: str, path: str, **kwargs: Any) -> _Response:
        timeouts.append(kwargs.get("timeout"))
        return _Response()

    monkeypatch.setattr(client, "_mutating_headers", dict)
    monkeypatch.setattr(client, "_request", fake_request)

    result = client.compile(PROJECT_ID)

    assert timeouts == [(client.timeout, COMPILE_TIMEOUT_S)]
    assert result["errors"] == [] and result["warnings"] == []
