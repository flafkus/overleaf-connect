"""Browser sign-in: open Overleaf in a throwaway browser and keep its session cookie.

The user signs in by hand, so SSO and CAPTCHAs work as usual. The cookie is
HttpOnly, so it is read over the DevTools protocol rather than from page script.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlparse

import requests
import websocket

from .auth import SESSION_COOKIE, cookies_from_jar, save_session_file
from .client import DASHBOARD_PATH, DEFAULT_BASE_URL, OverleafClient
from .errors import AuthenticationError, LoginError, OverleafError

logger = logging.getLogger("overleaf_connect")

LOGIN_TIMEOUT_S = 300.0
_START_TIMEOUT_S = 20.0
_CALL_TIMEOUT_S = 10.0
_EXIT_TIMEOUT_S = 5.0
_POLL_INTERVAL_S = 0.5
_RECHECK_INTERVAL_S = 2.0

_MAC_BROWSERS = (
    "Google Chrome.app/Contents/MacOS/Google Chrome",
    "Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "Brave Browser.app/Contents/MacOS/Brave Browser",
    "Chromium.app/Contents/MacOS/Chromium",
)
_WINDOWS_BROWSERS = (
    "Google/Chrome/Application/chrome.exe",
    "Microsoft/Edge/Application/msedge.exe",
    "BraveSoftware/Brave-Browser/Application/brave.exe",
)
_LINUX_BROWSERS = (
    "google-chrome",
    "google-chrome-stable",
    "microsoft-edge",
    "brave-browser",
    "chromium",
    "chromium-browser",
)


def find_browser() -> Path:
    """The first installed Chromium-based browser."""
    candidates: list[Path] = []
    if sys.platform == "darwin":
        roots = [Path("/Applications"), Path.home() / "Applications"]
        candidates = [root / name for name in _MAC_BROWSERS for root in roots]
    elif os.name == "nt":
        variables = ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
        roots = [Path(os.environ[name]) for name in variables if os.environ.get(name)]
        candidates = [root / name for name in _WINDOWS_BROWSERS for root in roots]
    else:
        candidates = [Path(found) for name in _LINUX_BROWSERS if (found := shutil.which(name))]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise LoginError(
        "Browser sign-in needs Chrome, Edge, Brave, or Chromium, and none was found. "
        "Set OVERLEAF_SESSION to your overleaf_session2 cookie instead."
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Browser:
    """A browser window on a temporary profile, driven over the DevTools protocol."""

    def __init__(self, executable: Path, url: str) -> None:
        self._ws: websocket.WebSocket | None = None
        self._call_id = 0
        self._profile = Path(tempfile.mkdtemp(prefix="overleaf-connect-"))
        # Port 0 would make Chrome report itself as automated, which it is not here.
        port = _free_port()
        try:
            self._process = subprocess.Popen(
                [
                    str(executable),
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={self._profile}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    url,
                ],
                # The MCP server's own stdin and stdout carry the protocol.
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            shutil.rmtree(self._profile, ignore_errors=True)
            raise LoginError(f"Could not start {executable}: {exc}") from exc
        # The server signs in on a daemon thread, which is not unwound at exit.
        atexit.register(self.close)
        try:
            self._ws = self._connect(port)
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _connect(self, port: int) -> websocket.WebSocket:
        deadline = time.monotonic() + _START_TIMEOUT_S
        with requests.Session() as http:
            http.trust_env = False  # never send a localhost request through a proxy
            while time.monotonic() < deadline:
                if self._process.poll() is not None:
                    raise LoginError(
                        "The browser exited before sign-in could start. On a machine without "
                        "a display, set OVERLEAF_SESSION to your overleaf_session2 cookie instead."
                    )
                try:
                    info = http.get(f"http://127.0.0.1:{port}/json/version", timeout=2).json()
                    return websocket.create_connection(
                        info["webSocketDebuggerUrl"],
                        timeout=_CALL_TIMEOUT_S,
                        suppress_origin=True,  # Chrome refuses connections that send one
                        http_no_proxy=["127.0.0.1"],
                    )
                except (requests.RequestException, OSError, websocket.WebSocketException):
                    time.sleep(0.2)
        raise LoginError("The browser started but did not respond. Try signing in again.")

    def _call(self, method: str) -> dict[str, Any]:
        if self._ws is None:
            raise LoginError("The browser is not connected.")
        self._call_id += 1
        try:
            self._ws.send(json.dumps({"id": self._call_id, "method": method}))
            while True:
                message = json.loads(self._ws.recv() or "{}")
                if message.get("id") == self._call_id:
                    break
        except (OSError, ValueError, websocket.WebSocketException) as exc:
            raise LoginError("The browser was closed before sign-in finished.") from exc
        if "error" in message:
            raise LoginError(f"The browser refused {method}: {message['error'].get('message')}")
        return message["result"]

    def page_urls(self) -> list[str]:
        targets = self._call("Target.getTargets")["targetInfos"]
        return [target["url"] for target in targets if target["type"] == "page"]

    def session_cookie(self) -> str | None:
        host = urlparse(DEFAULT_BASE_URL).hostname or ""
        for cookie in self._call("Storage.getCookies")["cookies"]:
            domain = cookie["domain"].lstrip(".")
            if cookie["name"] == SESSION_COOKIE and f".{host}".endswith(f".{domain}"):
                return cookie["value"] or None
        return None

    def close(self) -> None:
        """Quit the browser and delete its profile, which holds the signed-in session."""
        atexit.unregister(self.close)
        if self._ws is not None:
            try:
                self._call("Browser.close")
            except LoginError:
                pass
            self._ws.close()
            self._ws = None
        else:
            self._process.terminate()
        try:
            self._process.wait(_EXIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        # Helper processes can hold or write profile files briefly after the main one exits.
        for _ in range(10):
            shutil.rmtree(self._profile, ignore_errors=True)
            if not self._profile.exists():
                return
            time.sleep(0.2)
        logger.warning("Could not delete the temporary browser profile %s", self._profile)


def _is_dashboard(url: str) -> bool:
    """Whether `url` is a page Overleaf only shows once signed in."""
    parsed = urlparse(url)
    return parsed.hostname == urlparse(DEFAULT_BASE_URL).hostname and (
        parsed.path == DASHBOARD_PATH or parsed.path.startswith(DASHBOARD_PATH + "/")
    )


def _is_signed_in(value: str) -> bool:
    """Whether Overleaf serves the dashboard for this session cookie."""
    client = OverleafClient({SESSION_COOKIE: value})
    try:
        response = client._request("GET", DASHBOARD_PATH)
    except AuthenticationError:
        return False
    finally:
        client.close()
    if not response.ok:
        raise OverleafError(f"Could not check the session: HTTP {response.status_code}. Try again.")
    return True


def _wait_for_session(browser: _Browser, timeout: float) -> str:
    """Block until the user reaches the dashboard, then return the session cookie.

    Overleaf gives signed-out visitors a session cookie too, and the browser shows
    the dashboard URL until the redirect to /login has loaded. Neither shows that
    sign-in is done, so the cookie is tried before it is accepted.
    """
    start = time.monotonic()
    had_window = False
    while time.monotonic() < start + timeout:
        pause = _POLL_INTERVAL_S
        urls = browser.page_urls()
        if urls:
            had_window = True
        elif had_window:  # on macOS the browser keeps running without a window
            raise LoginError("The browser window was closed before sign-in finished.")
        elif time.monotonic() >= start + _START_TIMEOUT_S:
            raise LoginError("The browser started but did not open a window. Try again.")
        if any(_is_dashboard(url) for url in urls):
            value = browser.session_cookie()
            if value:
                if _is_signed_in(value):
                    return value
                pause = _RECHECK_INTERVAL_S
        time.sleep(pause)
    raise LoginError(f"Sign-in was not finished within {timeout / 60:.0f} minutes. Try again.")


def login(timeout: float = LOGIN_TIMEOUT_S) -> dict[str, Any]:
    """Have the user sign in, check the session works, and save it."""
    with _Browser(find_browser(), DEFAULT_BASE_URL + DASHBOARD_PATH) as browser:
        value = _wait_for_session(browser, timeout)
    client = OverleafClient({SESSION_COOKIE: value})
    try:
        projects = client.list_projects()
        path = save_session_file(cookies_from_jar(client.session) or {SESSION_COOKIE: value})
    finally:
        client.close()
    return {"project_count": len(projects), "session_file": str(path)}
