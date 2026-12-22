from pathlib import Path

import pytest

from overleaf_connect import auth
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


@pytest.fixture(autouse=True)
def _no_ambient_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's real `.env` out of the resolution under test."""
    monkeypatch.setattr(auth, "dotenv_raw", lambda: "")


def test_parse_full_cookie_header() -> None:
    cookies = parse_cookie_header("overleaf_session2=s%3Aabc; GCLB=xyz")
    assert cookies["overleaf_session2"] == "s%3Aabc"
    assert cookies["GCLB"] == "xyz"


def test_project_id_shape() -> None:
    assert looks_like_project_id("64b7a81751e4d5f6a88f3980")
    assert not looks_like_project_id("My Paper")


def test_session_env_parses_full_cookie_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setenv(
        "OVERLEAF_SESSION",
        "overleaf_session2=s%3Aabc; GCLB=xyz; other=ignore",
    )

    cookies = auth.load_cookies()
    assert cookies["overleaf_session2"] == "s%3Aabc"
    assert "GCLB" not in cookies
    assert "other" not in cookies


def test_missing_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "missing.json"))

    with pytest.raises(AuthenticationError):
        auth.load_cookies()


@pytest.fixture
def session_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "session.json"
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(path))
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)
    return path


def test_env_wins_over_the_saved_login_for_as_long_as_it_is_set(
    monkeypatch: pytest.MonkeyPatch, session_path: Path
) -> None:
    save_session_file({"overleaf_session2": "saved"})
    monkeypatch.setenv("OVERLEAF_SESSION", "pasted")
    assert auth.load_cookies() == {"overleaf_session2": "pasted"}

    # Another server without the variable shares the file; neither affects the other.
    monkeypatch.delenv("OVERLEAF_SESSION")
    persist_session(_FakeJar([_FakeCookie("overleaf_session2", "saved-2")]))
    assert auth.load_cookies() == {"overleaf_session2": "saved-2"}

    monkeypatch.setenv("OVERLEAF_SESSION", "pasted")
    assert auth.load_cookies() == {"overleaf_session2": "pasted"}


def test_session_file_from_an_older_version_is_read(session_path: Path) -> None:
    session_path.write_text('{"overleaf_session2": "saved", "seed": "old-paste"}')

    assert auth.load_cookies() == {"overleaf_session2": "saved"}


def test_persist_session_saves_a_replaced_cookie(session_path: Path) -> None:
    save_session_file({"overleaf_session2": "saved"})
    persist_session(
        _FakeJar(
            [
                _FakeCookie("overleaf_session2", "replaced", expires=1789062408),
                _FakeCookie("GCLB", "lb"),
            ]
        )
    )

    assert load_session_file() == {"overleaf_session2": "replaced"}


def test_persist_session_does_not_save_the_env_session(
    monkeypatch: pytest.MonkeyPatch, session_path: Path
) -> None:
    save_session_file({"overleaf_session2": "saved"})
    monkeypatch.setenv("OVERLEAF_SESSION", "pasted")
    persist_session(_FakeJar([_FakeCookie("overleaf_session2", "pasted")]))

    assert load_session_file() == {"overleaf_session2": "saved"}


def test_expired_message_names_the_session_that_expired(
    monkeypatch: pytest.MonkeyPatch, session_path: Path
) -> None:
    assert "OVERLEAF_SESSION" not in auth.expired_message()
    monkeypatch.setenv("OVERLEAF_SESSION", "pasted")
    assert "Remove it" in auth.expired_message()
