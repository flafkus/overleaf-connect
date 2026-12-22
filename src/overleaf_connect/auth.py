from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from .errors import AuthenticationError

logger = logging.getLogger("overleaf_connect")

SESSION_ENV = "OVERLEAF_SESSION"
SESSION_FILE_ENV = "OVERLEAF_SESSION_FILE"
SESSION_COOKIE = "overleaf_session2"


def dotenv_raw() -> str:
    """OVERLEAF_SESSION from a `.env` in the working directory, if there is one."""
    return str(dotenv_values(Path.cwd() / ".env").get(SESSION_ENV) or "").strip()


def configured_raw_session() -> str:
    """OVERLEAF_SESSION: process environment first, then `.env`."""
    return os.environ.get(SESSION_ENV, "").strip() or dotenv_raw()


def session_file() -> Path:
    """Path of the session saved by `login`; OVERLEAF_SESSION_FILE overrides it."""
    override = os.environ.get(SESSION_FILE_ENV, "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "overleaf-connect"
    else:
        root = Path.home() / ".overleaf-connect"
    return root / "session.json"


def parse_cookie_header(raw: str) -> dict[str, str]:
    jar = SimpleCookie()
    jar.load(raw.strip())
    return {key: morsel.value for key, morsel in jar.items()}


def cookies_from_raw(raw: str) -> dict[str, str]:
    raw = raw.strip()
    if not raw:
        return {}
    if "=" in raw or ";" in raw:
        return {SESSION_COOKIE: parse_cookie_header(raw).get(SESSION_COOKIE) or raw}
    return {SESSION_COOKIE: raw}


def load_session_file(path: Path | None = None) -> dict[str, str]:
    """The cookies saved by `login`, if any."""
    target = path or session_file()
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read session file %s: %s", target, exc)
        return {}
    return {SESSION_COOKIE: str(data[SESSION_COOKIE])} if data.get(SESSION_COOKIE) else {}


def save_session_file(cookies: dict[str, str], path: Path | None = None) -> Path:
    target = path or session_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {}
    if cookies.get(SESSION_COOKIE):
        payload[SESSION_COOKIE] = cookies[SESSION_COOKIE]
    payload["updated_at"] = datetime.now(UTC).isoformat()
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        target.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return target


def cookies_from_jar(session: Any) -> dict[str, str]:
    """The newest overleaf_session2 value in a Requests cookie jar, if any."""
    best_value: str | None = None
    best_expires = -1
    for cookie in session.cookies:
        if cookie.name != SESSION_COOKIE or not cookie.value:
            continue
        expires = int(cookie.expires) if cookie.expires else 0
        if expires >= best_expires:
            best_value, best_expires = cookie.value, expires
    return {SESSION_COOKIE: best_value} if best_value else {}


def persist_session(session: Any) -> None:
    """Save the session cookie if Overleaf replaced it.

    Overleaf normally keeps the value and only extends its expiry on each request.
    A session from OVERLEAF_SESSION is never saved: the file belongs to `login`.
    """
    cookies = cookies_from_jar(session)
    if not cookies or configured_raw_session() or cookies == load_session_file():
        return
    logger.info("Saved the Overleaf session to %s", save_session_file(cookies))


def load_cookies() -> dict[str, str]:
    """The Overleaf cookies to use: OVERLEAF_SESSION if set, else the saved login."""
    cookies = cookies_from_raw(configured_raw_session()) or load_session_file()
    if not cookies:
        raise AuthenticationError(
            "Not signed in to Overleaf. Use the login tool or run "
            "`uvx overleaf-connect login` to sign in with a browser, or set "
            "OVERLEAF_SESSION to the `overleaf_session2` cookie of a logged-in browser."
        )
    return cookies


def expired_message() -> str:
    """What to do about a session Overleaf no longer accepts, depending on its source."""
    if configured_raw_session():
        return (
            "OVERLEAF_SESSION is set, but Overleaf no longer accepts it. Remove it from "
            "the MCP config (or `.env`) to use the login tool instead, or set it to a "
            "fresh cookie, then restart the server."
        )
    return (
        "Overleaf session is missing or expired. Use the login tool or run "
        "`uvx overleaf-connect login` to sign in again."
    )
