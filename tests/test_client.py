from __future__ import annotations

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
    client._read_hashes[(PROJECT_ID, "main.tex")] = __import__("hashlib").sha256(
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
