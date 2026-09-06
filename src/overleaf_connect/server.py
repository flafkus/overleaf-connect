from __future__ import annotations

import logging
import sys
from threading import Lock
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .auth import cookies_from_jar, load_cookies
from .client import OverleafClient
from .errors import AuthenticationError

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
logger = logging.getLogger("overleaf_connect")

mcp = MCPServer(
    "overleaf-connect",
    instructions=(
        "Free-tier Overleaf tools that use a browser session cookie "
        "(OVERLEAF_SESSION), not Git. Call status first if anything fails. "
        "compile_project writes a cache PDF; use download_pdf to copy it to a path. "
        "Prefer edit_file for small replacements. trash_project moves a project to trash."
    ),
)

_client: OverleafClient | None = None
_client_source_cookies: dict[str, str] = {}
_client_lock = Lock()


def _get_client() -> OverleafClient:
    global _client, _client_source_cookies
    cookies = load_cookies()
    with _client_lock:
        if _client is not None and cookies != _client_source_cookies:
            current, _expires = cookies_from_jar(_client.session)
            if all(current.get(name) == value for name, value in cookies.items()):
                _client_source_cookies = cookies.copy()
            else:
                _client.close()
                _client = None
        if _client is None:
            _client = OverleafClient(cookies)
            _client_source_cookies = cookies.copy()
        return _client


def _fail(exc: Exception) -> dict[str, Any]:
    return {"ok": False, "error": str(exc), "error_type": type(exc).__name__}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def status() -> dict[str, Any]:
    """Check whether OVERLEAF_SESSION is set and still a valid Overleaf login."""
    try:
        result = _get_client().status()
        result.setdefault("ok", True)
        return result
    except Exception as exc:
        return _fail(exc)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def list_projects(
    include_archived: Annotated[bool, Field(description="Include archived projects")] = False,
    include_trashed: Annotated[bool, Field(description="Include trashed projects")] = False,
    include_owner_email: Annotated[
        bool,
        Field(description="Include project owner email addresses in the response"),
    ] = False,
) -> dict[str, Any]:
    """List Overleaf projects (id, name, last updated)."""
    try:
        projects = _get_client().list_projects(
            include_archived=include_archived,
            include_trashed=include_trashed,
            include_owner_email=include_owner_email,
        )
        return {"ok": True, "projects": projects}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    )
)
def create_project(
    name: Annotated[str, Field(description="Name of the new blank project")],
) -> dict[str, Any]:
    """Create a new blank Overleaf project. Returns id and editor URL."""
    try:
        created = _get_client().create_project(name)
        return {"ok": True, **created}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    )
)
def duplicate_project(
    project: Annotated[str, Field(description="Source project id (24-char hex) or exact name")],
    name: Annotated[str, Field(description="Name for the copied project")],
) -> dict[str, Any]:
    """Duplicate an Overleaf project. Returns the new id and editor URL."""
    try:
        copied = _get_client().duplicate_project(project, name)
        return {"ok": True, **copied}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def list_files(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
) -> dict[str, Any]:
    """List file and folder paths in an Overleaf project."""
    try:
        data = _get_client().list_files(project)
        return {"ok": True, **data}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def read_file(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
    path: Annotated[str, Field(description="Path inside the project, e.g. main.tex")],
    full: Annotated[
        bool,
        Field(
            description=(
                "Return the whole file instead of the first 100000 characters. "
                "Needed before write_file can replace a large file; prefer edit_file "
                "for a targeted change."
            )
        ),
    ] = False,
) -> dict[str, Any]:
    """Read a text file from an Overleaf project.

    Files over 100000 characters are truncated unless full=True, and the response
    sets truncated=true. write_file refuses to replace a file that was only read
    in part, because the unseen tail would be lost.
    """
    try:
        data = _get_client().read_file(project, path, full=full)
        return {"ok": True, **data}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
def write_file(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
    path: Annotated[str, Field(description="Path inside the project, e.g. sections/intro.tex")],
    content: Annotated[str, Field(description="Full new file contents (whole-file replace)")],
    force: Annotated[
        bool,
        Field(description="Overwrite even if the file changed since the last read"),
    ] = False,
) -> dict[str, Any]:
    """Create or replace a text file. Missing folders are created.

    Refuses to overwrite a file that changed since the last read_file, or that was
    only read in part, unless force=True.
    """
    try:
        data = _get_client().write_file(project, path, content, force=force)
        return {"ok": True, **data}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
def edit_file(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
    path: Annotated[str, Field(description="Path inside the project, e.g. main.tex")],
    old: Annotated[str, Field(description="Exact text to find (must match once unless replace_all)")],
    new: Annotated[str, Field(description="Replacement text")],
    replace_all: Annotated[
        bool,
        Field(description="Replace every occurrence if old appears more than once"),
    ] = False,
    force: Annotated[
        bool,
        Field(description="Overwrite even if the file changed since the last read"),
    ] = False,
) -> dict[str, Any]:
    """Replace an exact substring in a project file and upload the result.

    Fails if old is missing, or if it appears more than once and replace_all is false.
    Prefer this over write_file for a paragraph or sentence change.
    """
    try:
        data = _get_client().edit_file(
            project, path, old, new, replace_all=replace_all, force=force
        )
        return {"ok": True, **data}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
def trash_project(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
) -> dict[str, Any]:
    """Move an Overleaf project to trash. Recoverable from the Overleaf dashboard."""
    try:
        data = _get_client().trash_project(project)
        return {"ok": True, **data}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
def download_pdf(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
    dest: Annotated[
        str,
        Field(
            description=(
                "Path relative to OVERLEAF_OUTPUT_DIR (default: a per-user "
                "Downloads/overleaf-connect folder), ending in .pdf or naming a "
                "directory for output.pdf"
            )
        ),
    ],
) -> dict[str, Any]:
    """Compile the project and copy the PDF to dest.

    If dest ends with .pdf it is the file path; otherwise dest is treated as a directory.
    """
    try:
        data = _get_client().download_pdf(project, dest)
        return {"ok": True, **data}
    except Exception as exc:
        return _fail(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
    )
)
def compile_project(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
) -> dict[str, Any]:
    """Compile the project on Overleaf and save output.pdf locally.

    Returns status, local pdf_path on success, and parsed LaTeX errors.
    """
    try:
        data = _get_client().compile(project)
        return {"ok": data.get("status") == "success", **data}
    except Exception as exc:
        return _fail(exc)


def main() -> None:
    try:
        load_cookies()
    except AuthenticationError as exc:
        logger.warning("%s", exc)
    mcp.run()


if __name__ == "__main__":
    main()
