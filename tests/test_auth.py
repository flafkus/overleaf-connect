from pathlib import Path

import pytest

from overleaf_connect.auth import (
    load_session_file,
    parse_cookie_header,
    persist_session,
    save_session_file,
)
from overleaf_connect.errors import AuthenticationError
from overleaf_connect.parse import looks_like_project_id


class _FakeCookie:
    def __init__(self, name: str, value: str, expires: int | None = None) -> None:
        self.name = name
        self.value = value
        self.expires = expires


class _FakeJar:
    def __init__(self, cookies: list[_FakeCookie]) -> None:
        self.cookies = cookies


def test_parse_full_cookie_header() -> None:
    cookies = parse_cookie_header("overleaf_session2=s%3Aabc; GCLB=xyz")
    assert cookies["overleaf_session2"] == "s%3Aabc"
    assert cookies["GCLB"] == "xyz"


def test_project_id_shape() -> None:
    assert looks_like_project_id("64b7a81751e4d5f6a88f3980")
    assert not looks_like_project_id("My Paper")


def test_session_env_parses_full_cookie_header(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setenv(
        "OVERLEAF_SESSION",
        "overleaf_session2=s%3Aabc; GCLB=xyz; other=ignore",
    )
    from overleaf_connect import auth

    cookies = auth.load_cookies()
    assert cookies["overleaf_session2"] == "s%3Aabc"
    assert cookies["GCLB"] == "xyz"
    assert "other" not in cookies


def test_missing_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "missing.json"))
    from overleaf_connect import auth

    monkeypatch.setattr(auth, "dotenv_cookies", lambda: ({}, None))
    with pytest.raises(AuthenticationError):
        auth.load_cookies()


def test_session_file_beats_older_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    session_path = tmp_path / "session.json"
    save_session_file({"overleaf_session2": "from-file"}, path=session_path)
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)
    from overleaf_connect import auth

    monkeypatch.setattr(
        auth,
        "dotenv_cookies",
        lambda: ({"overleaf_session2": "from-env"}, session_path.stat().st_mtime - 100),
    )
    assert auth.load_cookies()["overleaf_session2"] == "from-file"


def test_newer_env_overrides_session_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    session_path = tmp_path / "session.json"
    save_session_file({"overleaf_session2": "from-file"}, path=session_path)
    import os

    os.utime(session_path, (1, 1))
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)
    from overleaf_connect import auth

    monkeypatch.setattr(
        auth,
        "dotenv_cookies",
        lambda: ({"overleaf_session2": "from-env"}, 100.0),
    )
    assert auth.load_cookies()["overleaf_session2"] == "from-env"


def test_process_env_overrides_session_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_path = tmp_path / "session.json"
    save_session_file({"overleaf_session2": "from-file"}, path=session_path)
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))
    monkeypatch.setenv("OVERLEAF_SESSION", "from-process")
    from overleaf_connect import auth

    assert auth.load_cookies()["overleaf_session2"] == "from-process"


def test_persist_session_writes_rolled_cookie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_path = tmp_path / "session.json"
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))
    persist_session(
        _FakeJar(
            [
                _FakeCookie("overleaf_session2", "rolled", expires=1789062408),
                _FakeCookie("GCLB", "lb"),
                _FakeCookie("other", "ignore"),
            ]
        )
    )
    cookies, _mtime, expires = load_session_file(session_path)
    assert cookies == {"overleaf_session2": "rolled", "GCLB": "lb"}
    assert expires == 1789062408
