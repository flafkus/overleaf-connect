from __future__ import annotations

import os
from http.cookies import SimpleCookie
from pathlib import Path

from dotenv import load_dotenv

from .errors import AuthenticationError

SESSION_ENV = "OVERLEAF_SESSION"
COOKIE_ENV = "OVERLEAF_COOKIE"
GCLB_ENV = "OVERLEAF_GCLB"


def load_dotenv_files() -> None:
    """Load `.env` from cwd and the repo root without overriding real env vars."""
    load_dotenv()
    repo_root = Path(__file__).resolve().parents[2]
    load_dotenv(repo_root / ".env")


def parse_cookie_header(raw: str) -> dict[str, str]:
    jar = SimpleCookie()
    jar.load(raw.strip())
    return {key: morsel.value for key, morsel in jar.items()}


def load_cookies() -> dict[str, str]:
    """Read Overleaf cookies from the environment.

    Accepts either the raw `overleaf_session2` value (`OVERLEAF_SESSION`)
    or a full `Cookie:` header (`OVERLEAF_COOKIE`). Optional `OVERLEAF_GCLB`
    helps the load balancer keep compile/socket traffic sticky.
    """
    load_dotenv_files()
    cookies: dict[str, str] = {}

    raw_header = os.environ.get(COOKIE_ENV, "").strip()
    if raw_header:
        cookies.update(parse_cookie_header(raw_header))

    session = os.environ.get(SESSION_ENV, "").strip()
    if session:
        if "overleaf_session2=" in session or ";" in session:
            cookies.update(parse_cookie_header(session))
        else:
            cookies["overleaf_session2"] = session

    gclb = os.environ.get(GCLB_ENV, "").strip()
    if gclb:
        cookies["GCLB"] = gclb

    if "overleaf_session2" not in cookies:
        raise AuthenticationError(
            "No Overleaf session cookie found. Copy `overleaf_session2` from a "
            "logged-in browser (DevTools → Application → Cookies → "
            "https://www.overleaf.com) and set OVERLEAF_SESSION in `.env`."
        )
    return cookies
