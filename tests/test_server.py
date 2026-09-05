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
