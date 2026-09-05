from __future__ import annotations

from typing import Any

import pytest

from overleaf_connect import server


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
