from __future__ import annotations

import json
import logging
import os
import stat
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from .errors import AuthenticationError

logger = logging.getLogger("overleaf_connect")

SESSION_ENV = "OVERLEAF_SESSION"
HOME_DIR_ENV = "OVERLEAF_HOME_DIR"
SESSION_FILE_ENV = "OVERLEAF_SESSION_FILE"
TRACKED_COOKIES = ("overleaf_session2", "GCLB")


def dotenv_cookies() -> tuple[dict[str, str], float | None]:
    """Read the first configured `.env` cookie without mutating process env."""
    repo_root = Path(__file__).resolve().parents[2]
    paths = [Path.cwd() / ".env", repo_root / ".env"]
    seen: set[Path] = set()
    for path in paths:
        resolved = path.resolve()
        if resolved in seen or not path.exists():
            continue
        seen.add(resolved)
        raw = str(dotenv_values(path).get(SESSION_ENV) or "").strip()
        if raw:
            return cookies_from_raw(raw), path.stat().st_mtime
    return {}, None


def home_dir() -> Path:
    override = os.environ.get(HOME_DIR_ENV, "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "overleaf-connect"
    return Path.home() / ".overleaf-connect"


def session_file() -> Path:
    override = os.environ.get(SESSION_FILE_ENV, "").strip()
    if override:
        return Path(override)
    return home_dir() / "session.json"


def parse_cookie_header(raw: str) -> dict[str, str]:
    jar = SimpleCookie()
    jar.load(raw.strip())
    return {key: morsel.value for key, morsel in jar.items()}


def cookies_from_raw(raw: str) -> dict[str, str]:
    raw = raw.strip()
    if not raw:
        return {}
    if "=" in raw or ";" in raw:
        parsed = parse_cookie_header(raw)
        cookies = {key: value for key, value in parsed.items() if key in TRACKED_COOKIES and value}
        if "overleaf_session2" not in cookies and raw:
            cookies["overleaf_session2"] = raw
        return cookies
    return {"overleaf_session2": raw}


def cookies_from_env() -> dict[str, str]:
    return cookies_from_raw(os.environ.get(SESSION_ENV, ""))


def load_session_file(path: Path | None = None) -> tuple[dict[str, str], float | None, int | None]:
    target = path or session_file()
    if not target.exists():
        return {}, None, None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read session file %s: %s", target, exc)
        return {}, None, None
    cookies = {
        key: str(data[key])
        for key in TRACKED_COOKIES
        if data.get(key)
    }
    expires = data.get("expires")
    try:
        expires_at = int(expires) if expires is not None else None
    except (TypeError, ValueError):
        expires_at = None
    return cookies, target.stat().st_mtime, expires_at


def save_session_file(cookies: dict[str, str], expires: int | None = None, path: Path | None = None) -> Path:
    target = path or session_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        key: cookies[key]
        for key in TRACKED_COOKIES
        if cookies.get(key)
    }
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    if expires is not None:
        payload["expires"] = expires
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        target.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return target


def cookies_from_jar(session: Any) -> tuple[dict[str, str], int | None]:
    """Pick the newest overleaf_session2 / GCLB values from a Requests cookie jar."""
    best: dict[str, str] = {}
    best_expires: dict[str, int] = {}
    latest_session_expires: int | None = None
    for cookie in session.cookies:
        if cookie.name not in TRACKED_COOKIES or not cookie.value:
            continue
        expires = int(cookie.expires) if cookie.expires else 0
        if cookie.name not in best or expires >= best_expires.get(cookie.name, 0):
            best[cookie.name] = cookie.value
            best_expires[cookie.name] = expires
        if cookie.name == "overleaf_session2" and expires:
            latest_session_expires = expires
    return best, latest_session_expires


def persist_session(session: Any) -> Path | None:
    """Write rolled Set-Cookie values so the next process starts with them."""
    cookies, expires = cookies_from_jar(session)
    if "overleaf_session2" not in cookies:
        return None
    existing, _, existing_expires = load_session_file()
    if existing == cookies and existing_expires == expires:
        return session_file()
    path = save_session_file(cookies, expires)
    logger.info("Persisted rolled Overleaf session to %s", path)
    return path


def load_cookies() -> dict[str, str]:
    """Load cookies from process env, the persisted session, or `.env`.

    An explicit process environment value always wins. Otherwise, the session
    file wins while it is the rolled session, unless `.env` is newer.
    """
    process_cookies = cookies_from_env()
    if process_cookies.get("overleaf_session2"):
        return process_cookies

    env_cookies, env_mtime = dotenv_cookies()
    file_cookies, file_mtime, _expires = load_session_file()

    if file_cookies.get("overleaf_session2") and env_cookies.get("overleaf_session2"):
        if file_cookies["overleaf_session2"] != env_cookies["overleaf_session2"]:
            if env_mtime is not None and file_mtime is not None and env_mtime > file_mtime:
                return env_cookies
        return file_cookies
    if file_cookies.get("overleaf_session2"):
        return file_cookies
    if env_cookies.get("overleaf_session2"):
        return env_cookies
    raise AuthenticationError(
        "No Overleaf session cookie found. Copy `overleaf_session2` from a "
        "logged-in browser (DevTools → Application → Cookies → "
        "https://www.overleaf.com) and set OVERLEAF_SESSION in `.env`."
    )


def session_status() -> dict[str, Any]:
    """Public metadata about the stored session (never includes cookie values)."""
    path = session_file()
    _cookies, _mtime, expires = load_session_file(path)
    info: dict[str, Any] = {
        "session_file": str(path),
        "session_file_exists": path.exists(),
    }
    if expires:
        info["expires_at"] = datetime.fromtimestamp(expires, timezone.utc).isoformat()
    return info
