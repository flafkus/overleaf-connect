from overleaf_connect.auth import parse_cookie_header
from overleaf_connect.errors import AuthenticationError
from overleaf_connect.parse import looks_like_project_id
import pytest


def test_parse_full_cookie_header() -> None:
    cookies = parse_cookie_header("overleaf_session2=s%3Aabc; GCLB=xyz")
    assert cookies["overleaf_session2"] == "s%3Aabc"
    assert cookies["GCLB"] == "xyz"


def test_project_id_shape() -> None:
    assert looks_like_project_id("64b7a81751e4d5f6a88f3980")
    assert not looks_like_project_id("My Paper")


def test_missing_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OVERLEAF_SESSION", raising=False)
    monkeypatch.delenv("OVERLEAF_COOKIE", raising=False)
    monkeypatch.delenv("OVERLEAF_GCLB", raising=False)
    from overleaf_connect import auth

    monkeypatch.setattr(auth, "load_dotenv_files", lambda: None)
    with pytest.raises(AuthenticationError):
        auth.load_cookies()
