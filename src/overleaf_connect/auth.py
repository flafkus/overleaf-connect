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


def dotenv_raw() -> str:
    """First configured `.env` OVERLEAF_SESSION value, without mutating process env."""
    repo_root = Path(__file__).resolve().parents[2]
    seen: set[Path] = set()
    for path in (Path.cwd() / ".env", repo_root / ".env"):
        resolved = path.resolve()
        if resolved in seen or not path.exists():
            continue
        seen.add(resolved)
        raw = str(dotenv_values(path).get(SESSION_ENV) or "").strip()
        if raw:
            return raw
    return ""


def configured_raw_session() -> str:
    """The raw OVERLEAF_SESSION the user set, process environment before `.env`."""
    return os.environ.get(SESSION_ENV, "").strip() or dotenv_raw()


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


def load_session_file(
    path: Path | None = None,
) -> tuple[dict[str, str], float | None, int | None, str]:
    target = path or session_file()
    if not target.exists():
        return {}, None, None, ""
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read session file %s: %s", target, exc)
        return {}, None, None, ""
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
    seed = str(data.get("seed") or "")
    return cookies, target.stat().st_mtime, expires_at, seed


def save_session_file(
    cookies: dict[str, str],
    expires: int | None = None,
    path: Path | None = None,
    seed: str | None = None,
) -> Path:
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
    if seed:
        payload["seed"] = seed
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
    seed = configured_raw_session()
    existing, _, existing_expires, existing_seed = load_session_file()
    if existing == cookies and existing_expires == expires and existing_seed == seed:
        return session_file()
    path = save_session_file(cookies, expires, seed=seed)
    logger.info("Persisted rolled Overleaf session to %s", path)
    return path


def load_cookies() -> dict[str, str]:
    """Resolve the Overleaf cookies to use for a session.

    `OVERLEAF_SESSION` (from the process environment or a `.env` file) is a
    *seed*, not a permanent override. The server adopts it once, then rolls its
    own copy into `session.json` after every successful request and reads from
    there on later starts. A seed that still matches the one recorded in
    `session.json` is spent and is ignored, so the rotating cookie keeps winning
    even if you leave `OVERLEAF_SESSION` set. Set a new value, or delete
    `session.json`, to force a re-seed.
    """
    raw = configured_raw_session()
    seed_cookies = cookies_from_raw(raw)
    file_cookies, _mtime, _expires, recorded_seed = load_session_file()
    has_file = bool(file_cookies.get("overleaf_session2"))

    # Adopt the configured value only when it is demonstrably new: it differs
    # from a seed we recorded before, or there is no rotating cookie yet.
    if raw and raw != recorded_seed and (recorded_seed or not has_file):
        return seed_cookies
    if has_file:
        return file_cookies
    if seed_cookies.get("overleaf_session2"):
        return seed_cookies
    raise AuthenticationError(
        "No Overleaf session cookie found. Copy the `Cookie` request header "
        "(or just the `overleaf_session2` value) from a logged-in browser and "
        "set it as OVERLEAF_SESSION in your MCP client config or a `.env` file."
    )


def session_status() -> dict[str, Any]:
    """Public metadata about the stored session (never includes cookie values)."""
    path = session_file()
    _cookies, _mtime, expires, seed = load_session_file(path)
    info: dict[str, Any] = {
        "session_file": str(path),
        "session_file_exists": path.exists(),
        "seed_recorded": bool(seed),
    }
    if expires:
        info["expires_at"] = datetime.fromtimestamp(expires, timezone.utc).isoformat()
    return info
