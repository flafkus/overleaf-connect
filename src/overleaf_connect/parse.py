from __future__ import annotations

import json
import re
from typing import Any

from bs4 import BeautifulSoup

from .errors import AuthenticationError, EditError, OverleafError

_PROJECT_ID_RE = re.compile(r"^[0-9a-f]{24}$")
_LINE_ERROR_RE = re.compile(r"^l\.(\d+)", re.MULTILINE)
_FILE_LINE_RE = re.compile(
    r"^(?P<file>\S+?):(?P<line>\d+):\s+(?P<message>.+)$",
    re.MULTILINE,
)
_BANG_ERROR_RE = re.compile(r"^!\s+(?P<message>.+)$", re.MULTILINE)


def looks_like_project_id(value: str) -> bool:
    return bool(_PROJECT_ID_RE.match(value.strip()))


def extract_csrf(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    meta = soup.find("meta", {"name": "ol-csrfToken"})
    if meta and meta.get("content"):
        return str(meta["content"])
    match = re.search(r"window\.csrfToken\s*=\s*\"([^\"]+)\"", html)
    if match:
        return match.group(1)
    blob_meta = soup.find("meta", {"name": "ol-prefetchedProjectsBlob"})
    if blob_meta and blob_meta.get("content"):
        try:
            data = json.loads(blob_meta["content"])
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict) and data.get("csrfToken"):
            return str(data["csrfToken"])
    raise AuthenticationError(
        "Could not find a CSRF token on the Overleaf dashboard. "
        "The session cookie may be expired, or Overleaf changed its markup."
    )


def extract_projects(html: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    meta = soup.find("meta", {"name": "ol-prefetchedProjectsBlob"})
    if meta is None or not meta.get("content"):
        raise OverleafError(
            "Could not find the project list on the Overleaf dashboard "
            "(missing ol-prefetchedProjectsBlob)."
        )
    try:
        data = json.loads(meta["content"])
    except json.JSONDecodeError as exc:
        raise OverleafError("Overleaf project list was not valid JSON.") from exc
    raw = data.get("projects", []) if isinstance(data, dict) else []
    projects: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        owner = entry.get("owner") or {}
        projects.append(
            {
                "id": str(entry["id"]),
                "name": str(entry.get("name") or ""),
                "last_updated": entry.get("lastUpdated"),
                "archived": bool(entry.get("archived")),
                "trashed": bool(entry.get("trashed")),
                "owner_email": owner.get("email") if isinstance(owner, dict) else None,
            }
        )
    return projects


def parse_latex_errors(log: str, limit: int = 20) -> list[dict[str, str | int | None]]:
    """Pull a short list of errors out of a TeX log."""
    errors: list[dict[str, str | int | None]] = []

    for match in _FILE_LINE_RE.finditer(log):
        errors.append(
            {
                "file": match.group("file"),
                "line": int(match.group("line")),
                "message": match.group("message").strip(),
            }
        )
        if len(errors) >= limit:
            return errors

    if errors:
        return errors[:limit]

    bangs = list(_BANG_ERROR_RE.finditer(log))
    lines = list(_LINE_ERROR_RE.finditer(log))
    for index, bang in enumerate(bangs):
        line_no = None
        if index < len(lines):
            line_no = int(lines[index].group(1))
        errors.append(
            {
                "file": None,
                "line": line_no,
                "message": bang.group("message").strip(),
            }
        )
        if len(errors) >= limit:
            break
    return errors


def flatten_folder(folder: dict[str, Any], prefix: str = "") -> list[dict[str, Any]]:
    """Walk an Overleaf `rootFolder` node into path/id/type rows."""
    rows: list[dict[str, Any]] = []
    for doc in folder.get("docs") or []:
        name = doc.get("name")
        if not name:
            continue
        rows.append(
            {
                "path": f"{prefix}{name}",
                "id": doc.get("_id"),
                "type": "doc",
            }
        )
    for file_ref in folder.get("fileRefs") or []:
        name = file_ref.get("name")
        if not name:
            continue
        rows.append(
            {
                "path": f"{prefix}{name}",
                "id": file_ref.get("_id"),
                "type": "file",
                "hash": file_ref.get("hash"),
            }
        )
    for sub in folder.get("folders") or []:
        name = sub.get("name")
        if not name:
            continue
        rows.append(
            {
                "path": f"{prefix}{name}",
                "id": sub.get("_id"),
                "type": "folder",
            }
        )
        rows.extend(flatten_folder(sub, f"{prefix}{name}/"))
    return rows


def project_from_join(payload: Any) -> dict[str, Any]:
    """Unwrap a joinProject payload down to the project object."""
    if isinstance(payload, list) and payload:
        payload = payload[0]
    if not isinstance(payload, dict):
        raise OverleafError("Unexpected joinProject payload.")
    if isinstance(payload.get("project"), dict):
        payload = payload["project"]
    return payload


def root_doc_id_from_join(payload: Any) -> str | None:
    """The id of the project's main document, if the payload carried one."""
    try:
        project = project_from_join(payload)
    except OverleafError:
        return None
    value = project.get("rootDoc_id")
    return str(value) if value else None


def root_folder_from_join(payload: Any) -> dict[str, Any]:
    payload = project_from_join(payload)
    root = payload.get("rootFolder", payload)
    if isinstance(root, list):
        if not root:
            raise OverleafError("Project has no root folder.")
        root = root[0]
    if not isinstance(root, dict) or "_id" not in root:
        raise OverleafError("joinProject response did not include a root folder id.")
    return root


def replace_exactly(content: str, old: str, new: str, replace_all: bool = False) -> tuple[str, int]:
    """Replace `old` with `new`. Fail if missing, or if it appears more than once."""
    if not old:
        raise EditError("old text must not be empty.")
    count = content.count(old)
    if count == 0:
        snippet = old if len(old) <= 80 else old[:77] + "..."
        raise EditError(f"old text not found: {snippet!r}")
    if count > 1 and not replace_all:
        raise EditError(
            f"old text found {count} times; pass replace_all=True or use a more specific snippet."
        )
    return content.replace(old, new), count
