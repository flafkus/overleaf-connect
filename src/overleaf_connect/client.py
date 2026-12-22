from __future__ import annotations

import hashlib
import io
import logging
import os
import time
import zipfile
from pathlib import Path
from threading import Lock, RLock
from typing import Any, NamedTuple
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .auth import (
    SESSION_COOKIE,
    cookies_from_jar,
    load_cookies,
    persist_session,
    session_file,
)
from .errors import (
    AuthenticationError,
    CompileError,
    OverleafError,
    PermissionDeniedError,
    ProjectNotFoundError,
    RemoteFileNotFoundError,
    WriteConflictError,
)
from .parse import (
    extract_csrf,
    extract_projects,
    flatten_folder,
    looks_like_project_id,
    parse_latex_log,
    replace_exactly,
)
from .realtime import join_project_tree

logger = logging.getLogger("overleaf_connect")

DEFAULT_BASE_URL = "https://www.overleaf.com"
DASHBOARD_PATH = "/project"
CSRF_HEADER = "X-CSRF-TOKEN"
OUTPUT_DIR_ENV = "OVERLEAF_OUTPUT_DIR"
MAX_READ_CHARS = 100_000
TREE_TTL_S = 15.0
# Overleaf answers only once the compile ends; paid plans allow 240s, plus queueing.
COMPILE_TIMEOUT_S = 300.0


class ReadState(NamedTuple):
    """What the caller last saw for a file, used to guard the next write.

    `truncated` means the caller has not seen the whole file.
    """

    digest: str
    truncated: bool


def content_digest(text: str) -> str:
    """SHA-256 of `text` with line endings and trailing newlines normalised.

    Overleaf re-joins uploaded docs with `\\n`, so a CRLF file is not byte-identical
    on the next read; comparing the canonical form keeps that from looking like an
    outside edit.
    """
    canonical = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def cache_dir(project_id: str) -> Path:
    override = os.environ.get("OVERLEAF_CACHE_DIR")
    if override:
        root = Path(override)
    elif os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "overleaf-connect"
    else:
        root = Path.home() / ".cache" / "overleaf-connect"
    path = root / project_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_output_dir() -> Path:
    """A writable per-user folder for downloaded PDFs.

    Under Downloads (or Documents), not the process working directory, which for
    a client-launched MCP server is often unwritable (e.g. C:\\Windows\\System32).
    """
    home = Path.home()
    for name in ("Downloads", "Documents"):
        if (home / name).is_dir():
            return home / name / "overleaf-connect"
    return home / "overleaf-connect"


def output_dir() -> Path:
    configured = os.environ.get(OUTPUT_DIR_ENV, "").strip()
    root = Path(configured).expanduser() if configured else default_output_dir()
    return root.resolve()


class OverleafClient:
    def __init__(
        self,
        cookies: dict[str, str] | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._csrf: str | None = None
        self._tree_cache: dict[str, tuple[float, dict[str, Any], list[dict[str, Any]]]] = {}
        self._read_hashes: dict[tuple[str, str], ReadState] = {}
        self._root_doc_ids: dict[str, str | None] = {}
        self._locks_guard = Lock()
        self._project_locks: dict[str, RLock] = {}
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "overleaf-connect/0.1",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            status=3,
            backoff_factor=0.4,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self._set_cookies(cookies or load_cookies())

    def close(self) -> None:
        self.session.close()

    def _set_cookies(self, cookies: dict[str, str]) -> None:
        for name, value in cookies.items():
            self.session.cookies.set(name, value, domain="www.overleaf.com", path="/")

    def adopt_cookies(self, cookies: dict[str, str]) -> None:
        """Switch to a different session cookie, keeping what the caller has read.

        A no-op when `cookies` is just this client's own rolled value coming back
        from the session file.
        """
        if cookies == cookies_from_jar(self.session):
            return
        for cookie in list(self.session.cookies):
            if cookie.name == SESSION_COOKIE:
                self.session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        self._set_cookies(cookies)
        self._csrf = None

    def _project_lock(self, project_id: str) -> RLock:
        """Serialises writes to one project; MCP runs tool calls on parallel threads."""
        with self._locks_guard:
            return self._project_locks.setdefault(project_id, RLock())

    def _url(self, path: str) -> str:
        return urljoin(self.base_url + "/", path.lstrip("/"))

    def _raise_if_logged_out(self, response: requests.Response) -> None:
        if response.status_code == 401 or "/login" in response.url:
            raise AuthenticationError(
                "Overleaf session is missing or expired. Use the login tool or run "
                "`uvx overleaf-connect login` to sign in again, or set OVERLEAF_SESSION "
                "to a fresh cookie."
            )

    def _send(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        try:
            response = self.session.request(method, self._url(path), **kwargs)
        except requests.RequestException as exc:
            raise OverleafError(f"Overleaf {method.upper()} request failed: {exc}") from exc
        self._raise_if_logged_out(response)
        return response

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", self.timeout)
        response = self._send(method, path, **kwargs)
        if response.status_code == 403:
            response = self._recover_from_forbidden(method, path, kwargs)
        if response.ok:
            persist_session(self.session)
        return response

    def _recover_from_forbidden(
        self, method: str, path: str, kwargs: dict[str, Any]
    ) -> requests.Response:
        """Work out what a 403 means: expired login, stale CSRF token, or no access.

        Reloading the dashboard raises AuthenticationError if the login is gone and
        otherwise yields a fresh CSRF token. A 403 is refused before Overleaf acts on
        it, so repeating a write once with the new token is safe.
        """
        if path == DASHBOARD_PATH:
            raise AuthenticationError(
                "Overleaf refused to load the project dashboard (HTTP 403). The session "
                "may be expired; use the login tool or run `uvx overleaf-connect login`."
            )
        self.fetch_dashboard()
        headers = kwargs.get("headers") or {}
        if CSRF_HEADER in headers:
            kwargs = {**kwargs, "headers": {**headers, CSRF_HEADER: self.ensure_csrf()}}
            response = self._send(method, path, **kwargs)
            if response.status_code != 403:
                return response
        raise PermissionDeniedError(
            f"Overleaf refused this {method.upper()} request (HTTP 403). The session is "
            "valid, so this account probably lacks permission, e.g. a view-only project."
        )

    def _mutating_headers(self) -> dict[str, str]:
        csrf = self.ensure_csrf()
        return {
            CSRF_HEADER: csrf,
            "Referer": f"{self.base_url}/project",
        }

    def fetch_dashboard(self) -> str:
        response = self._request("GET", DASHBOARD_PATH)
        response.raise_for_status()
        html = response.text
        self._csrf = extract_csrf(html)
        return html

    def ensure_csrf(self) -> str:
        if not self._csrf:
            self.fetch_dashboard()
        if not self._csrf:
            raise AuthenticationError("Could not obtain a CSRF token.")
        return self._csrf

    def status(self) -> dict[str, Any]:
        try:
            projects = self.list_projects()
        except AuthenticationError as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "project_count": len(projects),
            "base_url": self.base_url,
            "session_file": str(session_file()),
        }

    def list_projects(
        self,
        include_archived: bool = False,
        include_trashed: bool = False,
    ) -> list[dict[str, Any]]:
        return [
            project
            for project in extract_projects(self.fetch_dashboard())
            if (include_archived or not project["archived"])
            and (include_trashed or not project["trashed"])
        ]

    def resolve_project_id(self, name_or_id: str) -> str:
        value = name_or_id.strip()
        if looks_like_project_id(value):
            return value
        matches = [p for p in self.list_projects(include_archived=True, include_trashed=True) if p["name"] == value]
        if not matches:
            raise ProjectNotFoundError(
                f"No project named {value!r}. Use list_projects to see ids and names."
            )
        if len(matches) > 1:
            raise ProjectNotFoundError(
                f"Found {len(matches)} projects named {value!r}. Use the project id instead."
            )
        return matches[0]["id"]

    def create_project(self, name: str, template: str = "blank") -> dict[str, Any]:
        response = self._request(
            "POST",
            "/project/new",
            json={"projectName": name, "template": template},
            headers=self._mutating_headers(),
        )
        if not response.ok:
            raise OverleafError(f"Create project failed: HTTP {response.status_code} {response.text[:200]}")
        data = response.json()
        project_id = data.get("project_id") or data.get("projectId") or data.get("id")
        if not project_id:
            raise OverleafError(f"Create project returned no id: {data}")
        return {
            "id": str(project_id),
            "name": name,
            "url": f"{self.base_url}/project/{project_id}",
        }

    def duplicate_project(self, project_id: str, name: str) -> dict[str, Any]:
        project_id = self.resolve_project_id(project_id)
        response = self._request(
            "POST",
            f"/Project/{project_id}/clone",
            json={"projectName": name},
            headers=self._mutating_headers(),
        )
        if not response.ok:
            raise OverleafError(f"Duplicate project failed: HTTP {response.status_code} {response.text[:200]}")
        data = response.json()
        new_id = data.get("project_id") or data.get("projectId") or data.get("id")
        if not new_id:
            raise OverleafError(f"Duplicate project returned no id: {data}")
        return {
            "id": str(new_id),
            "name": data.get("name") or name,
            "url": f"{self.base_url}/project/{new_id}",
            "source_id": project_id,
        }

    def _tree(self, project_id: str, refresh: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        cached = self._tree_cache.get(project_id)
        if cached and not refresh and time.monotonic() - cached[0] < TREE_TTL_S:
            return cached[1], cached[2]
        root, root_doc_id = join_project_tree(self.session, self.base_url, project_id)
        files = flatten_folder(root)
        self._tree_cache[project_id] = (time.monotonic(), root, files)
        self._root_doc_ids[project_id] = root_doc_id
        return root, files

    def invalidate_tree(self, project_id: str) -> None:
        self._tree_cache.pop(project_id, None)

    def list_files(self, project_id: str) -> dict[str, Any]:
        project_id = self.resolve_project_id(project_id)
        try:
            _, files = self._tree(project_id)
            return {"files": files, "source": "realtime", "warning": None}
        except Exception as exc:
            logger.info("Realtime tree failed (%s); falling back to zip listing.", exc)
            names = self._zip_names(project_id)
            return {
                "files": [{"path": name, "id": None, "type": "file"} for name in names],
                "source": "zip",
                "warning": (
                    "Realtime file metadata was unavailable. This listing came from the "
                    "project ZIP, so entity ids are missing and writes may fail."
                ),
            }

    def _zip_bytes(self, project_id: str) -> bytes:
        response = self._request("GET", f"/Project/{project_id}/download/zip")
        if not response.ok:
            raise OverleafError(f"Zip download failed: HTTP {response.status_code}")
        return response.content

    def _zip_names(self, project_id: str) -> list[str]:
        with zipfile.ZipFile(io.BytesIO(self._zip_bytes(project_id))) as archive:
            return [name for name in archive.namelist() if not name.endswith("/")]

    def _zip_file_bytes(self, project_id: str, path: str) -> bytes:
        with zipfile.ZipFile(io.BytesIO(self._zip_bytes(project_id))) as archive:
            try:
                return archive.read(path)
            except KeyError as exc:
                names = [name for name in archive.namelist() if not name.endswith("/")]
                raise RemoteFileNotFoundError(
                    f"{path!r} was not found in the project archive. Closest: {names[:8]}"
                ) from exc

    def read_file(self, project_id: str, path: str, full: bool = False) -> dict[str, Any]:
        project_id = self.resolve_project_id(project_id)
        path = path.lstrip("/")
        content, source = self._fetch_text(project_id, path)
        truncated = len(content) > MAX_READ_CHARS and not full
        self._read_hashes[(project_id, path)] = ReadState(content_digest(content), truncated)
        return {
            "path": path,
            "content": content if full else content[:MAX_READ_CHARS],
            "truncated": truncated,
            "chars": len(content),
            "source": source,
            "warning": (
                "Realtime document access was unavailable; content was read from the project ZIP."
                if source == "zip"
                else None
            ),
        }

    def _fetch_text(self, project_id: str, path: str) -> tuple[str, str]:
        """Current text of a file and where it came from.

        Unlike read_file this leaves the write guard alone, because the caller has
        not been shown the content.
        """
        content: str | None = None
        source = "realtime"
        try:
            _, files = self._tree(project_id)
            match = next((row for row in files if row["path"] == path and row["type"] == "doc"), None)
            if match and match.get("id"):
                response = self._request("GET", f"/Project/{project_id}/doc/{match['id']}/download")
                if response.ok:
                    content = response.text
        except Exception as exc:
            logger.info("Doc download via tree failed (%s); using zip.", exc)

        if content is None:
            source = "zip"
            try:
                content = self._zip_file_bytes(project_id, path).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise OverleafError(f"{path!r} is not a UTF-8 text file.") from exc

        return content, source

    def _find_folder_id(self, folder: dict[str, Any], parts: list[str], project_id: str) -> str:
        folder_id = str(folder["_id"])
        siblings = folder.setdefault("folders", [])
        for part in parts:
            match = next((child for child in siblings if child.get("name") == part), None)
            if match is None:
                match = self.create_folder(project_id, folder_id, part)
                siblings.append(match)
            folder_id = str(match["_id"])
            siblings = match.setdefault("folders", [])
        return folder_id

    def create_folder(self, project_id: str, parent_folder_id: str, name: str) -> dict[str, Any]:
        response = self._request(
            "POST",
            f"/project/{project_id}/folder",
            json={"parent_folder_id": parent_folder_id, "name": name},
            headers=self._mutating_headers(),
        )
        if not response.ok:
            raise OverleafError(f"Create folder {name!r} failed: HTTP {response.status_code} {response.text[:200]}")
        data = response.json()
        data.setdefault("folders", [])
        data.setdefault("docs", [])
        data.setdefault("fileRefs", [])
        return data

    def write_file(self, project_id: str, path: str, content: str, force: bool = False) -> dict[str, Any]:
        project_id = self.resolve_project_id(project_id)
        path = path.lstrip("/")
        with self._project_lock(project_id):
            previous = self._read_hashes.get((project_id, path))
            if previous and not force:
                self._check_unchanged(project_id, path, previous)
            written = self._replace_file(
                project_id, path, content, allow_unread=force or previous is not None
            )
            self._read_hashes[(project_id, path)] = ReadState(content_digest(content), False)
            return written

    def _check_unchanged(self, project_id: str, path: str, previous: ReadState) -> None:
        if previous.truncated:
            raise WriteConflictError(
                f"{path!r} has not been read in full, so replacing it could silently "
                "drop text you have not seen. Use edit_file for a targeted change, "
                "read it with full=True, or pass force=True to replace the whole file."
            )
        try:
            current, _ = self._fetch_text(project_id, path)
        except RemoteFileNotFoundError as exc:
            raise WriteConflictError(
                f"{path!r} was deleted on Overleaf since the last read. "
                "Pass force=True to recreate it."
            ) from exc
        if content_digest(current) != previous.digest:
            raise WriteConflictError(
                f"{path!r} changed on Overleaf since the last read. "
                "Read it again, or pass force=True to overwrite."
            )

    def _replace_file(
        self, project_id: str, path: str, content: str, allow_unread: bool
    ) -> dict[str, Any]:
        """Upload `content` to `path`, creating folders as needed.

        Overleaf replaces a same-named document in place, keeping its id, history and
        comments. Never delete the old one first: a failed upload would lose it.
        """
        root, files = self._tree(project_id, refresh=True)
        existing = next((row for row in files if row["path"] == path and row["type"] != "folder"), None)
        if existing and not allow_unread:
            raise WriteConflictError(
                f"{path!r} already exists and has not been read. Read it first, "
                "or pass force=True to replace it."
            )
        root_doc_id = self._root_doc_ids.get(project_id)
        *dir_parts, filename = path.split("/")
        data = content.encode("utf-8")
        try:
            folder_id = self._find_folder_id(root, dir_parts, project_id)
            payload = self._upload_bytes(project_id, folder_id, filename, data, "text/plain")
        finally:
            self.invalidate_tree(project_id)

        warning = None
        new_id = payload.get("entity_id")
        if (
            existing
            and root_doc_id
            and str(existing["id"]) == str(root_doc_id)
            and new_id
            and str(new_id) != str(root_doc_id)
        ):
            warning = self._point_root_doc_at(project_id, str(new_id))
        return {"path": path, "bytes": len(data), "entity": payload, "warning": warning}

    def _point_root_doc_at(self, project_id: str, entity_id: str) -> str | None:
        """Re-point the project's main document at a new entity id.

        Only needed if Overleaf gave the replaced file a new id. Without a main
        document it guesses which `.tex` to compile, so a multi-file project can
        silently compile the wrong one.
        Returns a warning to surface to the caller, or None on success.
        """
        response = self._request(
            "POST",
            f"/project/{project_id}/settings",
            json={"rootDocId": entity_id},
            headers=self._mutating_headers(),
        )
        if response.status_code not in (200, 204):
            logger.warning(
                "Could not restore main document for %s: HTTP %s",
                project_id,
                response.status_code,
            )
            return (
                "This file was the project's main document and restoring that "
                f"setting failed (HTTP {response.status_code}). Set the main document "
                "in Overleaf, or compiles may use the wrong file."
            )
        self._root_doc_ids[project_id] = entity_id
        return None

    def _upload_bytes(
        self,
        project_id: str,
        folder_id: str,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        response = self._request(
            "POST",
            f"/Project/{project_id}/upload",
            params={"folder_id": folder_id},
            data={"name": filename},
            files={"qqfile": (filename, content, content_type)},
            headers=self._mutating_headers(),
        )
        if not response.ok:
            raise OverleafError(
                f"Upload of {filename!r} failed: HTTP {response.status_code} {response.text[:200]}"
            )
        payload = response.json()
        if payload.get("success") is False:
            raise OverleafError(f"Overleaf rejected upload of {filename!r}: {payload}")
        return payload

    def edit_file(
        self,
        project_id: str,
        path: str,
        old: str,
        new: str,
        replace_all: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Replace an exact substring and upload the whole file."""
        project_id = self.resolve_project_id(project_id)
        path = path.lstrip("/")
        with self._project_lock(project_id):
            previous = self._read_hashes.get((project_id, path))
            current, _ = self._fetch_text(project_id, path)
            if previous and not force and content_digest(current) != previous.digest:
                raise WriteConflictError(
                    f"{path!r} changed on Overleaf since the last read. "
                    "Read it again, or pass force=True to edit it anyway."
                )
            updated, count = replace_exactly(current, old, new, replace_all=replace_all)
            written = self._replace_file(project_id, path, updated, allow_unread=True)
            # An edit does not show the caller the rest of the file, so a file that was
            # unread or partly read stays that way for write_file.
            unseen = previous is None or previous.truncated
            self._read_hashes[(project_id, path)] = ReadState(content_digest(updated), unseen)
        return {
            "path": path,
            "replacements": count,
            "bytes": written["bytes"],
            "warning": written["warning"],
        }

    def trash_project(self, project_id: str) -> dict[str, Any]:
        """Move a project to Overleaf trash (recoverable from the dashboard)."""
        project_id = self.resolve_project_id(project_id)
        response = self._request(
            "POST",
            f"/project/{project_id}/trash",
            headers=self._mutating_headers(),
        )
        if response.status_code not in (204, 200):
            raise OverleafError(
                f"Trash project failed: HTTP {response.status_code} {response.text[:200]}"
            )
        return {
            "id": project_id,
            "trashed": True,
            "url": f"{self.base_url}/project/{project_id}",
        }

    def download_pdf(self, project_id: str, dest: str) -> dict[str, Any]:
        """Compile and copy the PDF to dest (file path or directory)."""
        allowed_root = output_dir()
        requested = Path(dest).expanduser()
        dest_path = requested.resolve() if requested.is_absolute() else (allowed_root / requested).resolve()
        try:
            dest_path.relative_to(allowed_root)
        except ValueError as exc:
            raise OverleafError(
                f"PDF destination must be inside {allowed_root}. "
                f"Set {OUTPUT_DIR_ENV} to choose a different allowed directory."
            ) from exc

        compiled = self.compile(project_id)
        if compiled.get("status") != "success" or not compiled.get("pdf_path"):
            raise CompileError(
                f"Project did not compile successfully (status={compiled.get('status')}). "
                f"Errors: {compiled.get('errors')}"
            )
        if dest_path.suffix.lower() == ".pdf":
            dest_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            dest_path.mkdir(parents=True, exist_ok=True)
            dest_path = dest_path / "output.pdf"
        dest_path.write_bytes(Path(compiled["pdf_path"]).read_bytes())
        compiled["pdf_path"] = str(dest_path.resolve())
        return compiled

    def compile(self, project_id: str) -> dict[str, Any]:
        project_id = self.resolve_project_id(project_id)
        response = self._request(
            "POST",
            f"/project/{project_id}/compile",
            params={"enable_pdf_caching": "true"},
            json={
                "check": "silent",
                "draft": False,
                "incrementalCompilesEnabled": True,
                "stopOnFirstError": False,
            },
            headers=self._mutating_headers(),
            timeout=(self.timeout, COMPILE_TIMEOUT_S),
        )
        if not response.ok:
            raise CompileError(f"Compile request failed: HTTP {response.status_code} {response.text[:200]}")
        data = response.json()
        output_files = data.get("outputFiles") or []
        pdf_file = next((item for item in output_files if item.get("type") == "pdf"), None)
        log_file = next((item for item in output_files if item.get("type") == "log"), None)
        status = data.get("status", "unknown")
        output_params = {"clsiserverid": data.get("clsiServerId")}
        if data.get("compileGroup"):
            output_params["compileGroup"] = data["compileGroup"]

        log_text = self._download_output_text(log_file, output_params) if log_file else ""
        errors, warnings = parse_latex_log(log_text)
        pdf_path = None
        if status == "success" and pdf_file:
            pdf_path = str(self._save_pdf(project_id, pdf_file, output_params))

        return {
            "project_id": project_id,
            "status": status,
            "pdf_path": pdf_path,
            "errors": errors,
            "warnings": warnings,
            "log_excerpt": log_text[-4000:] if log_text else None,
        }

    def _absolute_output_url(self, item: dict[str, Any]) -> str:
        url = item.get("url") or ""
        if url.startswith(("http://", "https://")):
            return url
        return self._url(url)

    def _download_output_text(self, item: dict[str, Any], params: dict[str, Any]) -> str:
        url = self._absolute_output_url(item)
        response = self._request("GET", url, params=params)
        if not response.ok:
            logger.warning("Compile log download failed: HTTP %s", response.status_code)
            return ""
        return response.text

    def _save_pdf(self, project_id: str, item: dict[str, Any], params: dict[str, Any]) -> Path:
        url = self._absolute_output_url(item)
        response = self._request("GET", url, params=params)
        if not response.ok:
            raise CompileError(f"PDF download failed: HTTP {response.status_code}")
        dest = cache_dir(project_id) / "output.pdf"
        dest.write_bytes(response.content)
        return dest
