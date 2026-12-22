from pathlib import Path

import pytest

from overleaf_connect import auth
from overleaf_connect.auth import (
    load_session_file,
    parse_cookie_header,
    persist_session,
    save_session_file,
    seed_id,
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


def test_new_install_adopts_seed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "session.json"))
    monkeypatch.setenv("OVERLEAF_SESSION", "seed-cookie")

    assert auth.load_cookies()["overleaf_session2"] == "seed-cookie"


def test_spent_seed_yields_to_rotated_session_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_path = tmp_path / "session.json"
    save_session_file(
        {"overleaf_session2": "rotated"}, path=session_path, spent_seeds=[seed_id("seed-cookie")]
    )
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))
    monkeypatch.setenv("OVERLEAF_SESSION", "seed-cookie")

    assert auth.load_cookies()["overleaf_session2"] == "rotated"


def test_changed_seed_overrides_session_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_path = tmp_path / "session.json"
    save_session_file(
        {"overleaf_session2": "rotated"}, path=session_path, spent_seeds=[seed_id("old-seed")]
    )
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))
    monkeypatch.setenv("OVERLEAF_SESSION", "new-seed")

    assert auth.load_cookies()["overleaf_session2"] == "new-seed"


def test_seed_recorded_by_an_older_version_stays_spent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_path = tmp_path / "session.json"
    session_path.write_text('{"overleaf_session2": "rotated", "seed": "config-value"}')
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))
    monkeypatch.setenv("OVERLEAF_SESSION", "config-value")

    assert auth.load_cookies()["overleaf_session2"] == "rotated"


@pytest.mark.parametrize("other_seed", ["", "other-paste"])
def test_another_server_does_not_revive_a_spent_seed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, other_seed: str
) -> None:
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "session.json"))
    monkeypatch.setenv("OVERLEAF_SESSION", "old-paste")
    persist_session(_FakeJar([_FakeCookie("overleaf_session2", "rolled-1")]))

    # A second server shares the session file but is configured differently.
    monkeypatch.setenv("OVERLEAF_SESSION", other_seed)
    persist_session(_FakeJar([_FakeCookie("overleaf_session2", "rolled-2")]))

    monkeypatch.setenv("OVERLEAF_SESSION", "old-paste")
    assert auth.load_cookies()["overleaf_session2"] == "rolled-2"


def test_persist_session_writes_rolled_cookie_and_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "session.json"
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))
    monkeypatch.setenv("OVERLEAF_SESSION", "seed-cookie")

    persist_session(
        _FakeJar(
            [
                _FakeCookie("overleaf_session2", "rolled", expires=1789062408),
                _FakeCookie("GCLB", "lb"),
                _FakeCookie("other", "ignore"),
            ]
        )
    )

    cookies, spent = load_session_file(session_path)
    assert cookies == {"overleaf_session2": "rolled"}
    assert spent == [seed_id("seed-cookie")]
    assert "seed-cookie" not in session_path.read_text()


def test_seed_roundtrip_then_new_paste(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "session.json"
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(session_path))

    # First start: adopt the pasted cookie.
    monkeypatch.setenv("OVERLEAF_SESSION", "first-paste")
    assert auth.load_cookies()["overleaf_session2"] == "first-paste"

    # Server rolls the cookie after a successful request.
    persist_session(_FakeJar([_FakeCookie("overleaf_session2", "rolled-1")]))

    # Next start with the same config value: the rolled cookie wins.
    assert auth.load_cookies()["overleaf_session2"] == "rolled-1"

    # A genuinely new pasted value is adopted.
    monkeypatch.setenv("OVERLEAF_SESSION", "second-paste")
    assert auth.load_cookies()["overleaf_session2"] == "second-paste"


def test_paste_after_running_without_a_seed_is_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OVERLEAF_SESSION_FILE", str(tmp_path / "session.json"))
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)

    # Signed in with a browser, then used by a server with no OVERLEAF_SESSION.
    save_session_file({"overleaf_session2": "signed-in"})
    persist_session(_FakeJar([_FakeCookie("overleaf_session2", "rolled")]))

    monkeypatch.setenv("OVERLEAF_SESSION", "later-paste")
    assert auth.load_cookies()["overleaf_session2"] == "later-paste"
