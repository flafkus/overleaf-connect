from __future__ import annotations

import json
import re
from typing import Any

from bs4 import BeautifulSoup

from .errors import AuthenticationError, EditError, OverleafError

_PROJECT_ID_RE = re.compile(r"^[0-9a-f]{24}$")
_LINE_ERROR_RE = re.compile(r"^l\.(\d+)")
_FILE_LINE_RE = re.compile(r"^(?P<file>\S+?\.[A-Za-z]\w*):(?P<line>\d+):\s+(?P<message>.+)$")
_WARNING_RE = re.compile(
    r"^(?:LaTeX|(?:Package|Class) (?P<source>\S+)) Warning:\s*(?P<message>.*)$"
)
_INPUT_LINE_RE = re.compile(r"on input line (\d+)")
_BOX_RE = re.compile(r"^(?:Over|Under)full \\[hv]box")
# "(" opens a file when a path follows. Only quoted or rooted paths may hold spaces.
_PAREN_RE = re.compile(
    r"""\((?:"(?P<quoted>[^"]+)"
        |(?P<rooted>\.{0,2}/[^()]*?\.[A-Za-z]\w*)(?=[\s()\[\]{}<>]|$)
        |(?P<bare>[^\s()"]+\.[A-Za-z]\w*)(?=[\s()\[\]{}<>]|$)
        )?|\)""",
    re.VERBOSE,
)
_LOG_WRAP = 79  # TeX hard-wraps log lines at this many bytes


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


def _unwrap_log(log: str) -> list[str]:
    """Split a TeX log into lines, rejoining those TeX wrapped at 79 bytes."""
    lines: list[str] = []
    joining = False
    for line in log.splitlines():
        if joining and line and not line.startswith("!"):
            lines[-1] += line
        else:
            lines.append(line)
        joining = _LOG_WRAP in (len(line), len(line.encode("utf-8")))
    return lines


def _project_path(path: str) -> str:
    """A log path as read_file expects it: relative to the project root."""
    return path.removeprefix("/compile/").removeprefix("./")


def _track_files(line: str, stack: list[str | None]) -> None:
    """Update the stack of open files from the parentheses in one log line."""
    for match in _PAREN_RE.finditer(line):
        if match.group() == ")":
            if stack:
                stack.pop()
            continue
        path = match["quoted"] or match["rooted"] or match["bare"]
        stack.append(_project_path(path) if path else None)


def _error_line(lines: list[str], start: int) -> tuple[int | None, int]:
    """The `l.<n>` line number of the error before `start`, and where to resume.

    Stops at the next error, so one without a line number cannot take another's.
    """
    for index in range(start, len(lines)):
        if lines[index].startswith("!") or _FILE_LINE_RE.match(lines[index]):
            break
        match = _LINE_ERROR_RE.match(lines[index])
        if match:
            # The next line is the rest of the source line, not log structure.
            return int(match.group(1)), index + 2
    return None, start


def parse_latex_log(
    log: str, limit: int = 20
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pull short lists of errors and warnings out of a TeX log.

    TeX names the current file only by nesting parentheses, so `file` is a best
    effort. Undefined citations and references are listed before other warnings.
    """
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    stack: list[str | None] = []
    lines = _unwrap_log(log)

    def add(rows: list[dict[str, Any]], file: str | None, line: int | None, message: str) -> None:
        row = {"file": file, "line": line, "message": message.strip()}
        if row not in rows:
            rows.append(row)

    def current_file() -> str | None:
        return next((path for path in reversed(stack) if path), None)

    index = 0
    while index < len(lines):
        text = lines[index]
        index += 1
        if match := _FILE_LINE_RE.match(text):
            add(errors, _project_path(match["file"]), int(match["line"]), match["message"])
            _, index = _error_line(lines, index)
        elif text.startswith("! "):
            line_no, index = _error_line(lines, index)
            message = text[2:].strip()
            # A missing file stops TeX: only the "Emergency stop" that follows has a line.
            if message.startswith("Emergency stop") and errors and errors[-1]["line"] is None:
                errors[-1]["line"] = line_no
            add(errors, current_file(), line_no, message)
        elif match := _WARNING_RE.match(text):
            message = match["message"]
            prefix = f"({match['source']})"
            while match["source"] and index < len(lines) and lines[index].startswith(prefix):
                message += " " + lines[index].removeprefix(prefix).strip()
                index += 1
            at = _INPUT_LINE_RE.search(message)
            add(warnings, current_file(), int(at.group(1)) if at else None, message)
        elif _BOX_RE.match(text):
            # Typeset text follows, up to a blank line; its parentheses are not files.
            while index < len(lines) and lines[index].strip():
                index += 1
        else:
            _track_files(text, stack)

    warnings.sort(key=lambda row: "undefined" not in row["message"])
    return errors[:limit], warnings[:limit]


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
