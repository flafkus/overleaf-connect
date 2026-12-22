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
    """The OVERLEAF_SESSION seed: process environment first, then `.env`."""
    return os.environ.get(SESSION_ENV, "").strip() or dotenv_raw()


def session_file() -> Path:
    """Path of the cached rotating session; OVERLEAF_SESSION_FILE overrides it."""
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


def load_session_file(path: Path | None = None) -> tuple[dict[str, str], str | None]:
    """The cached cookies and the seed they came from.

    The seed is "" when OVERLEAF_SESSION was unset, and None when none was recorded,
    as after a browser sign-in.
    """
    target = path or session_file()
    if not target.exists():
        return {}, None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read session file %s: %s", target, exc)
        return {}, None
    cookies = {SESSION_COOKIE: str(data[SESSION_COOKIE])} if data.get(SESSION_COOKIE) else {}
    seed = data.get("seed")
    return cookies, None if seed is None else str(seed)


def save_session_file(
    cookies: dict[str, str],
    path: Path | None = None,
    seed: str | None = None,
) -> Path:
    target = path or session_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {}
    if cookies.get(SESSION_COOKIE):
        payload[SESSION_COOKIE] = cookies[SESSION_COOKIE]
    payload["updated_at"] = datetime.now(UTC).isoformat()
    if seed is not None:
        payload["seed"] = seed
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


def persist_session(session: Any) -> Path | None:
    """Write the rolled session cookie so the next process starts with it."""
    cookies = cookies_from_jar(session)
    if SESSION_COOKIE not in cookies:
        return None
    seed = configured_raw_session()
    existing, existing_seed = load_session_file()
    if existing == cookies and existing_seed == seed:
        return session_file()
    path = save_session_file(cookies, seed=seed)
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

    A browser sign-in writes `session.json` directly and records no seed, so it
    also wins over a value left in `OVERLEAF_SESSION`.
    """
    raw = configured_raw_session()
    seed_cookies = cookies_from_raw(raw)
    file_cookies, recorded_seed = load_session_file()
    has_file = bool(file_cookies.get(SESSION_COOKIE))

    # Adopt the configured value only when it is demonstrably new: it differs
    # from a seed we recorded before, or there is no rotating cookie yet.
    if raw and raw != recorded_seed and (recorded_seed is not None or not has_file):
        return seed_cookies
    if has_file:
        return file_cookies
    if seed_cookies.get(SESSION_COOKIE):
        return seed_cookies
    raise AuthenticationError(
        "Not signed in to Overleaf. Use the login tool or run "
        "`uvx overleaf-connect login` to sign in with a browser, or set "
        "OVERLEAF_SESSION to the `overleaf_session2` cookie of a logged-in browser."
    )
