from __future__ import annotations

import argparse
import functools
import logging
import sys
from collections.abc import Callable
from threading import Lock, Thread
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .auth import SESSION_COOKIE, load_cookies, load_session_file, spend_configured_seed
from .client import OverleafClient
from .errors import AuthenticationError, OverleafError
from .login import LOGIN_TIMEOUT_S, find_browser, is_signed_in
from .login import login as browser_login

logger = logging.getLogger("overleaf_connect")

mcp = MCPServer(
    "overleaf-connect",
    instructions=(
        "Free-tier Overleaf tools that use a browser session cookie, "
        "not Git. Call status first if anything fails, and login if the session is "
        "missing or expired. "
        "compile_project writes a cache PDF; use download_pdf to copy it to a path. "
        "Prefer edit_file for small replacements. trash_project moves a project to trash."
    ),
)

_client: OverleafClient | None = None
_client_source_cookies: dict[str, str] = {}
_client_lock = Lock()

_login_thread: Thread | None = None
_login_error: str | None = None
_login_lock = Lock()


def _resolve_cookies() -> dict[str, str]:
    """The cookies to use, trying a new OVERLEAF_SESSION before it replaces a saved session.

    A value that was never used can still be old, e.g. one that had already expired
    when the user gave up on it and signed in with a browser instead.
    """
    cookies = load_cookies()
    saved, _ = load_session_file()
    if not saved or cookies == saved:
        return cookies
    if not is_signed_in(cookies[SESSION_COOKIE]):
        logger.warning("Overleaf rejected OVERLEAF_SESSION; using the saved session instead.")
        spend_configured_seed()
    return load_cookies()


def _get_client() -> OverleafClient:
    global _client, _client_source_cookies
    with _client_lock:
        cookies = _resolve_cookies()
        if _client is None:
            _client = OverleafClient(cookies)
        elif cookies != _client_source_cookies:
            # Keep the client: it holds the read guards and write locks, and other
            # threads may be using it.
            _client.adopt_cookies(cookies)
        _client_source_cookies = cookies.copy()
        return _client


def _fail(exc: Exception) -> dict[str, Any]:
    return {"ok": False, "error": str(exc), "error_type": type(exc).__name__}


def _tool(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Report any uncaught exception from a tool body as a `_fail` result."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            return _fail(exc)

    return wrapper


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
@_tool
def status() -> dict[str, Any]:
    """Check whether there is a working Overleaf login, and how a started login is going."""
    try:
        result = _get_client().status()
    except AuthenticationError as exc:
        result = _fail(exc)
    if _login_thread is not None and _login_thread.is_alive():
        result["login"] = "Waiting for the user to sign in in the browser window."
    elif _login_error:
        result["login"] = f"The last sign-in failed: {_login_error}"
    return result


def _run_login() -> None:
    global _login_error
    try:
        browser_login()
    except Exception as exc:
        logger.warning("Browser sign-in failed: %s", exc)
        _login_error = str(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
    )
)
@_tool
def login() -> dict[str, Any]:
    """Open a browser window where the user signs in to Overleaf.

    Only needed when status reports a missing or expired session. Returns right away:
    ask the user to sign in in that window, then call status once they say they are done.
    """
    global _login_thread, _login_error
    # Clients give up on a tool call long before a person finishes signing in.
    with _login_lock:
        if _login_thread is None or not _login_thread.is_alive():
            find_browser()
            _login_error = None
            _login_thread = Thread(target=_run_login, name="overleaf-login", daemon=True)
            _login_thread.start()
    return {
        "ok": True,
        "message": (
            "A browser window is opening. Ask the user to sign in to Overleaf there within "
            f"{LOGIN_TIMEOUT_S / 60:.0f} minutes; it closes by itself. Then call status."
        ),
    }


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
@_tool
def list_projects(
    include_archived: Annotated[bool, Field(description="Include archived projects")] = False,
    include_trashed: Annotated[bool, Field(description="Include trashed projects")] = False,
) -> dict[str, Any]:
    """List Overleaf projects (id, name, owner email, last updated)."""
    projects = _get_client().list_projects(
        include_archived=include_archived,
        include_trashed=include_trashed,
    )
    return {"ok": True, "projects": projects}


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    )
)
@_tool
def create_project(
    name: Annotated[str, Field(description="Name of the new blank project")],
) -> dict[str, Any]:
    """Create a new blank Overleaf project. Returns id and editor URL."""
    return {"ok": True, **_get_client().create_project(name)}


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    )
)
@_tool
def duplicate_project(
    project: Annotated[str, Field(description="Source project id (24-char hex) or exact name")],
    name: Annotated[str, Field(description="Name for the copied project")],
) -> dict[str, Any]:
    """Duplicate an Overleaf project. Returns the new id and editor URL."""
    return {"ok": True, **_get_client().duplicate_project(project, name)}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
@_tool
def list_files(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
) -> dict[str, Any]:
    """List file and folder paths in an Overleaf project."""
    return {"ok": True, **_get_client().list_files(project)}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
@_tool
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
    return {"ok": True, **_get_client().read_file(project, path, full=full)}


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
@_tool
def write_file(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
    path: Annotated[str, Field(description="Path inside the project, e.g. sections/intro.tex")],
    content: Annotated[str, Field(description="Full new file contents (whole-file replace)")],
    force: Annotated[
        bool,
        Field(description="Overwrite even if the file is unread or changed since the last read"),
    ] = False,
) -> dict[str, Any]:
    """Create or replace a text file. Missing folders are created.

    Refuses to overwrite an existing file that was not read in full with read_file,
    or that changed since then, unless force=True.
    """
    return {"ok": True, **_get_client().write_file(project, path, content, force=force)}


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
@_tool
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
    return {
        "ok": True,
        **_get_client().edit_file(project, path, old, new, replace_all=replace_all, force=force),
    }


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
@_tool
def trash_project(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
) -> dict[str, Any]:
    """Move an Overleaf project to trash. Recoverable from the Overleaf dashboard."""
    return {"ok": True, **_get_client().trash_project(project)}


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )
)
@_tool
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
    return {"ok": True, **_get_client().download_pdf(project, dest)}


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
    )
)
@_tool
def compile_project(
    project: Annotated[str, Field(description="Project id (24-char hex) or exact name")],
) -> dict[str, Any]:
    """Compile the project on Overleaf and save output.pdf locally.

    Returns status, local pdf_path on success, and parsed LaTeX errors and warnings
    (including undefined citations and references). A PDF can be produced despite
    errors, so check errors even when ok is true.
    """
    data = _get_client().compile(project)
    return {"ok": data.get("status") == "success", **data}


def _login_command() -> int:
    print("Sign in to Overleaf in the browser window that opens. It closes by itself.")
    try:
        result = browser_login()
    except OverleafError as exc:
        print(f"Sign-in failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Sign-in cancelled.", file=sys.stderr)
        return 130
    print(f"Signed in ({result['project_count']} projects). Saved to {result['session_file']}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="overleaf-connect", description="MCP server for Overleaf. Runs it by default."
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("login", help="sign in to Overleaf in a browser and save the session")
    args = parser.parse_args()

    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    if args.command == "login":
        sys.exit(_login_command())
    try:
        load_cookies()
    except AuthenticationError as exc:
        logger.warning("%s", exc)
    mcp.run()


if __name__ == "__main__":
    main()
