from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from overleaf_connect import auth, server
from overleaf_connect.client import ReadState
from overleaf_connect.errors import OverleafError


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's own session out of these tests."""
    monkeypatch.setattr(auth, "dotenv_raw", lambda: "")
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "session.json"))


class _CompileClient:
    def __init__(self, status: str) -> None:
        self.status = status

    def compile(self, project: str) -> dict[str, Any]:
        return {
            "project_id": project,
            "status": self.status,
            "pdf_path": None,
            "errors": [],
            "log_excerpt": None,
        }


class _ListFilesClient:
    def list_files(self, project: str) -> dict[str, Any]:
        return {
            "files": [{"path": "main.tex", "id": None, "type": "file"}],
            "source": "zip",
            "warning": "Realtime metadata unavailable.",
        }


class _ListProjectsClient:
    def list_projects(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "project-id", "name": "Paper", "owner_email": "owner@example.com"}]


@pytest.mark.parametrize(
    ("status", "expected_ok"),
    [("success", True), ("error", False), ("unknown", False)],
)
def test_compile_project_ok_reflects_compile_status(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    expected_ok: bool,
) -> None:
    monkeypatch.setattr(server, "_get_client", lambda: _CompileClient(status))

    result = server.compile_project("project-id")

    assert result["ok"] is expected_ok


def test_list_files_preserves_source_and_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_get_client", lambda: _ListFilesClient())

    result = server.list_files("project-id")

    assert result["ok"] is True
    assert result["source"] == "zip"
    assert result["warning"] == "Realtime metadata unavailable."


def test_list_projects_returns_projects_with_owner_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_get_client", lambda: _ListProjectsClient())

    result = server.list_projects()

    assert result["ok"] is True
    assert result["projects"][0]["owner_email"] == "owner@example.com"


def test_get_client_adopts_changed_credentials_and_keeps_read_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    credentials = {"overleaf_session2": "first"}
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "load_cookies", lambda: credentials.copy())

    first = server._get_client()
    first._read_hashes[("project", "main.tex")] = ReadState("digest", False)
    first._csrf = "token for the first session"
    credentials["overleaf_session2"] = "second"
    second = server._get_client()

    assert second._read_hashes == {("project", "main.tex"): ReadState("digest", False)}
    assert second._csrf is None
    assert second.session.cookies.get("overleaf_session2") == "second"
    second.close()


def test_get_client_keeps_rolled_session_when_source_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_client_source_cookies", {})
    monkeypatch.setattr(
        server,
        "load_cookies",
        lambda: {"overleaf_session2": "configured"},
    )

    first = server._get_client()
    first.session.cookies.set(
        "overleaf_session2",
        "rolled",
        domain="www.overleaf.com",
        path="/",
    )
    second = server._get_client()

    assert second is first
    second.close()


def test_get_client_keeps_state_when_its_own_rolled_cookie_comes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = {"overleaf_session2": "seed"}
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "load_cookies", lambda: stored.copy())

    first = server._get_client()
    first._csrf = "token"
    first.session.cookies.set("overleaf_session2", "rolled", domain="www.overleaf.com", path="/")
    stored["overleaf_session2"] = "rolled"
    second = server._get_client()

    assert second is first
    assert second._csrf == "token"
    second.close()


@pytest.mark.parametrize(("accepted", "expected"), [(True, "new-paste"), (False, "saved")])
def test_new_seed_is_tried_before_it_replaces_the_saved_session(
    monkeypatch: pytest.MonkeyPatch, accepted: bool, expected: str
) -> None:
    auth.save_session_file({"overleaf_session2": "saved"})
    monkeypatch.setenv("OVERLEAF_SESSION", "new-paste")
    tried: list[str] = []

    def fake_check(value: str) -> bool:
        tried.append(value)
        if accepted:  # as the real request does
            auth.save_session_file({"overleaf_session2": value}, spent_seeds=[auth.seed_id(value)])
        return accepted

    monkeypatch.setattr(server, "is_signed_in", fake_check)

    for _ in range(2):  # the answer is remembered
        assert server._resolve_cookies() == {"overleaf_session2": expected}
    assert tried == ["new-paste"]


def test_a_failed_check_does_not_use_up_the_new_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    auth.save_session_file({"overleaf_session2": "saved"})
    monkeypatch.setenv("OVERLEAF_SESSION", "new-paste")

    def offline(value: str) -> bool:
        raise OverleafError("no network")

    monkeypatch.setattr(server, "is_signed_in", offline)

    with pytest.raises(OverleafError):
        server._resolve_cookies()
    assert auth.load_session_file() == ({"overleaf_session2": "saved"}, [])


def test_registered_tools_have_external_and_destructive_annotations() -> None:
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}

    assert tools["status"].annotations.open_world_hint is True
    assert tools["read_file"].annotations.read_only_hint is True
    assert tools["trash_project"].annotations.destructive_hint is True
    assert tools["download_pdf"].annotations.destructive_hint is True
