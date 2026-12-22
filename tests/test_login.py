from __future__ import annotations

import sys
from pathlib import Path
from threading import Event
from typing import Any, Self

import pytest

from overleaf_connect import auth, login, server
from overleaf_connect.errors import AuthenticationError, LoginError

LOGIN_PAGE = "https://www.overleaf.com/login?"
DASHBOARD = "https://www.overleaf.com/project"


class _FakeBrowser:
    """Shows each list of page URLs in turn, then stays on the last one."""

    def __init__(self, *pages: list[str], cookies: tuple[str, ...] = ("signed-in",)) -> None:
        self.pages = list(pages)
        self.cookies = list(cookies)
        self.closed = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.closed = True

    def page_urls(self) -> list[str]:
        return self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]

    def session_cookie(self) -> str | None:
        return self.cookies.pop(0) if len(self.cookies) > 1 else self.cookies[0]


class _Cookie:
    name = "overleaf_session2"
    expires = None

    def __init__(self, value: str) -> None:
        self.value = value


class _Ok:
    ok = True


class _FakeClient:
    error: Exception | None = None

    def __init__(self, cookies: dict[str, str]) -> None:
        self.cookies = cookies
        self.session = type("Session", (), {"cookies": [_Cookie(cookies["overleaf_session2"])]})()

    def _request(self, method: str, path: str) -> _Ok:
        if self.cookies["overleaf_session2"] == "signed-out":
            raise AuthenticationError("redirected to /login")
        return _Ok()

    def list_projects(self) -> list[dict[str, Any]]:
        if self.error:
            raise self.error
        return [{"id": "a"}, {"id": "b"}]

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(login, "_POLL_INTERVAL_S", 0)
    monkeypatch.setattr(login, "_RECHECK_INTERVAL_S", 0)
    monkeypatch.setattr(login, "OverleafClient", _FakeClient)
    monkeypatch.setattr(auth, "dotenv_raw", lambda: "")
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "session.json"))
    monkeypatch.setattr(server, "_login_thread", None)
    monkeypatch.setattr(server, "_login_error", None)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (DASHBOARD, True),
        (DASHBOARD + "/64b7a81751e4d5f6a88f3980", True),
        (LOGIN_PAGE, False),
        ("https://www.overleaf.com/projects-info", False),
        ("https://accounts.example.com/project", False),
        ("about:blank", False),
    ],
)
def test_is_dashboard(url: str, expected: bool) -> None:
    assert login._is_dashboard(url) is expected


def test_waits_for_the_dashboard() -> None:
    browser = _FakeBrowser(["about:blank"], [LOGIN_PAGE], [LOGIN_PAGE, DASHBOARD])

    assert login._wait_for_session(browser, timeout=5) == "signed-in"
    assert browser.pages == [[LOGIN_PAGE, DASHBOARD]]


def test_signed_out_cookie_is_refused_while_the_dashboard_redirects() -> None:
    browser = _FakeBrowser(
        [DASHBOARD], [LOGIN_PAGE], [DASHBOARD], cookies=("signed-out", "signed-in")
    )

    assert login._wait_for_session(browser, timeout=5) == "signed-in"
    assert browser.pages == [[DASHBOARD]]


def test_waits_for_the_first_window_to_open() -> None:
    browser = _FakeBrowser([], [], [DASHBOARD])

    assert login._wait_for_session(browser, timeout=5) == "signed-in"


def test_a_window_that_never_opens_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(login, "_START_TIMEOUT_S", 0)

    with pytest.raises(LoginError, match="did not open a window"):
        login._wait_for_session(_FakeBrowser([]), timeout=5)


def test_closing_the_window_ends_the_wait() -> None:
    with pytest.raises(LoginError, match="closed"):
        login._wait_for_session(_FakeBrowser([LOGIN_PAGE], []), timeout=5)


def test_wait_times_out() -> None:
    with pytest.raises(LoginError, match="not finished"):
        login._wait_for_session(_FakeBrowser([LOGIN_PAGE]), timeout=0.01)


def test_no_browser_points_to_the_manual_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_MAC_BROWSERS", "_WINDOWS_BROWSERS", "_LINUX_BROWSERS"):
        monkeypatch.setattr(login, name, ())

    with pytest.raises(LoginError, match="OVERLEAF_SESSION"):
        login.find_browser()


def _use_fakes(monkeypatch: pytest.MonkeyPatch, browser: _FakeBrowser) -> None:
    monkeypatch.setattr(login, "find_browser", lambda: Path("browser"))
    monkeypatch.setattr(login, "_Browser", lambda *_: browser)


def test_login_replaces_an_expired_session(monkeypatch: pytest.MonkeyPatch) -> None:
    auth.save_session_file({"overleaf_session2": "expired"})
    browser = _FakeBrowser([DASHBOARD])
    _use_fakes(monkeypatch, browser)

    assert login.login()["project_count"] == 2
    assert browser.closed
    assert auth.load_cookies() == {"overleaf_session2": "signed-in"}


def test_login_tool_refuses_while_the_env_session_would_be_used_instead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OVERLEAF_SESSION", "pasted")
    monkeypatch.setattr(server, "browser_login", lambda: pytest.fail("opened a browser"))

    result = server.login()

    assert result["ok"] is False
    assert "Remove it" in result["error"]


def test_login_command_warns_that_the_env_session_is_used_instead(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = {"project_count": 2, "session_file": "session.json"}
    monkeypatch.setattr(server, "browser_login", lambda: result)

    assert server._login_command() == 0
    assert "Note:" not in capsys.readouterr().err
    monkeypatch.setenv("OVERLEAF_SESSION", "pasted")
    assert server._login_command() == 0
    assert "Note:" in capsys.readouterr().err


def test_login_keeps_the_saved_session_if_the_new_one_does_not_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth.save_session_file({"overleaf_session2": "previous"})
    _use_fakes(monkeypatch, _FakeBrowser([DASHBOARD]))
    monkeypatch.setattr(_FakeClient, "error", AuthenticationError("nope"))

    with pytest.raises(AuthenticationError):
        login.login()
    assert auth.load_cookies() == {"overleaf_session2": "previous"}


def test_login_tool_returns_while_sign_in_is_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    release = Event()
    calls: list[int] = []

    def fake_login() -> None:
        calls.append(1)
        release.wait(5)
        raise LoginError("window closed")

    monkeypatch.setattr(server, "find_browser", lambda: Path("browser"))
    monkeypatch.setattr(server, "browser_login", fake_login)

    assert server.login()["ok"] is True
    assert server.login()["ok"] is True  # does not open a second window
    pending = server.status()
    release.set()
    server._login_thread.join(5)
    failed = server.status()

    assert calls == [1]
    assert pending["ok"] is False
    assert "Waiting" in pending["login"]
    assert "window closed" in failed["login"]


def test_login_tool_reports_a_missing_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> Path:
        raise LoginError("none found")

    monkeypatch.setattr(server, "find_browser", missing)

    assert server.login()["error_type"] == "LoginError"


@pytest.mark.parametrize(("error", "code"), [(None, 0), (LoginError("closed"), 1)])
def test_login_command_exit_code(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None, code: int
) -> None:
    def fake_login() -> dict[str, Any]:
        if error:
            raise error
        return {"project_count": 2, "session_file": "session.json"}

    monkeypatch.setattr(server, "browser_login", fake_login)
    monkeypatch.setattr(sys, "argv", ["overleaf-connect", "login"])

    with pytest.raises(SystemExit) as exit_info:
        server.main()
    assert exit_info.value.code == code


def test_no_arguments_still_runs_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[bool] = []
    monkeypatch.setattr(server.mcp, "run", lambda: ran.append(True))
    monkeypatch.setattr(sys, "argv", ["overleaf-connect"])

    server.main()

    assert ran == [True]
