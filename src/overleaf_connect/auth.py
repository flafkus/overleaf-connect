from __future__ import annotations

import hashlib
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
_MAX_SPENT_SEEDS = 20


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


def seed_id(raw: str) -> str:
    """How a used OVERLEAF_SESSION is recorded: a hash, as the value may still be valid."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_session_file(path: Path | None = None) -> tuple[dict[str, str], list[str]]:
    """The cached cookies and the `seed_id` of every OVERLEAF_SESSION already used."""
    target = path or session_file()
    if not target.exists():
        return {}, []
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read session file %s: %s", target, exc)
        return {}, []
    cookies = {SESSION_COOKIE: str(data[SESSION_COOKIE])} if data.get(SESSION_COOKIE) else {}
    spent = [str(item) for item in data.get("spent_seeds") or []]
    if data.get("seed"):  # versions up to 0.1.1 kept only the last one, as is
        spent.append(seed_id(str(data["seed"])))
    return cookies, spent


def save_session_file(
    cookies: dict[str, str],
    path: Path | None = None,
    spent_seeds: list[str] | None = None,
) -> Path:
    target = path or session_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {}
    if cookies.get(SESSION_COOKIE):
        payload[SESSION_COOKIE] = cookies[SESSION_COOKIE]
    payload["updated_at"] = datetime.now(UTC).isoformat()
    payload["spent_seeds"] = (spent_seeds or [])[-_MAX_SPENT_SEEDS:]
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


def _with_configured_seed(spent: list[str]) -> list[str]:
    raw = configured_raw_session()
    if not raw or seed_id(raw) in spent:
        return spent
    return [*spent, seed_id(raw)]


def persist_session(session: Any) -> Path | None:
    """Write the rolled session cookie so the next process starts with it.

    Also marks this process's OVERLEAF_SESSION as used. Values used by other
    processes stay on record, since several servers can share one session file.
    """
    cookies = cookies_from_jar(session)
    if SESSION_COOKIE not in cookies:
        return None
    existing, spent = load_session_file()
    updated = _with_configured_seed(spent)
    if existing == cookies and updated == spent:
        return session_file()
    path = save_session_file(cookies, spent_seeds=updated)
    logger.info("Persisted rolled Overleaf session to %s", path)
    return path


def spend_configured_seed() -> None:
    """Stop offering this process's OVERLEAF_SESSION, keeping the saved session."""
    cookies, spent = load_session_file()
    save_session_file(cookies, spent_seeds=_with_configured_seed(spent))


def load_cookies() -> dict[str, str]:
    """Resolve the Overleaf cookies to use for a session.

    `OVERLEAF_SESSION` (from the process environment or a `.env` file) is a
    *seed*, not a permanent override. The server adopts it once, then rolls its
    own copy into `session.json` after every successful request and reads from
    there on later starts. `session.json` also records which seeds were used;
    those are ignored, so the rotating cookie or a later browser sign-in keeps
    winning even if you leave `OVERLEAF_SESSION` set. Set a new value, or delete
    `session.json`, to force a re-seed.
    """
    raw = configured_raw_session()
    file_cookies, spent = load_session_file()
    if raw and (seed_id(raw) not in spent or not file_cookies):
        return cookies_from_raw(raw)
    if file_cookies:
        return file_cookies
    raise AuthenticationError(
        "Not signed in to Overleaf. Use the login tool or run "
        "`uvx overleaf-connect login` to sign in with a browser, or set "
        "OVERLEAF_SESSION to the `overleaf_session2` cookie of a logged-in browser."
    )
