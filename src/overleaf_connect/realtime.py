from __future__ import annotations

import json
import logging
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import requests
import websocket

from .errors import RealtimeError
from .parse import root_doc_id_from_join, root_folder_from_join

logger = logging.getLogger("overleaf_connect")

_JOIN_TIMEOUT_S = 20.0
_JOIN_EVENT = '5:::{{"name":"joinProject","args":[{{"project_id":"{project_id}"}}]}}'


def _cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def _decode_event(message: str) -> tuple[str, list[Any]] | None:
    """Parse a Socket.IO 0.9 event frame (`5:::{"name":...,"args":...}`)."""
    if not message.startswith("5:"):
        return None
    payload = message.split(":", 3)[-1]
    if not payload:
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "name" not in data:
        return None
    args = data.get("args") or []
    if not isinstance(args, list):
        args = [args]
    return str(data["name"]), args


def split_xhr_payload(data: str) -> list[str]:
    """Split a Socket.IO 0.9 xhr-polling payload into frames."""
    if not data:
        return []
    marker = "\ufffd" if data[0] == "\ufffd" else "\u00fd" if data[0] == "\u00fd" else None
    if marker is None:
        return [data]
    frames: list[str] = []
    i = 1
    while i < len(data):
        length_chars: list[str] = []
        while i < len(data) and data[i] != marker:
            length_chars.append(data[i])
            i += 1
        if i >= len(data):
            break
        i += 1
        try:
            length = int("".join(length_chars))
        except ValueError:
            break
        frames.append(data[i : i + length])
        i += length
        if i < len(data) and data[i] == marker:
            i += 1
    return frames


def _joined(payload: Any) -> tuple[dict[str, Any], str | None]:
    """The root folder plus the main-document id from one joinProject payload."""
    return root_folder_from_join(payload), root_doc_id_from_join(payload)


def _join_from_frames(frames: list[str]) -> tuple[dict[str, Any], str | None] | None:
    for raw in frames:
        event = _decode_event(raw)
        if event is None:
            if "rootFolder" in raw:
                try:
                    return _joined(json.loads(raw.split(":", 3)[-1]))
                except Exception:
                    continue
            continue
        name, args = event
        if name in {"joinProjectResponse", "joinProject"} and args:
            try:
                return _joined(args[0] if len(args) == 1 else args)
            except Exception:
                continue
        if "rootFolder" in raw:
            try:
                return _joined(args[0] if args else json.loads(raw.split(":", 3)[-1]))
            except Exception:
                continue
    return None


def _handshake(session: requests.Session, base: str, project_id: str) -> str:
    params = {"t": int(time.time() * 1000), "projectId": project_id}
    handshake = session.get(f"{base}/socket.io/1/", params=params, timeout=15)
    if handshake.status_code != 200:
        raise RealtimeError(
            f"Socket.IO handshake failed: HTTP {handshake.status_code}. "
            "The session cookie may be expired."
        )
    sid = handshake.text.split(":", 1)[0].strip()
    if not sid:
        raise RealtimeError("Socket.IO handshake did not return a session id.")
    return sid


def _join_via_websocket(
    session: requests.Session, base: str, project_id: str, sid: str
) -> tuple[dict[str, Any], str | None]:
    parsed = urlparse(base)
    params = {"t": int(time.time() * 1000), "projectId": project_id}
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    ws_url = f"{ws_scheme}://{parsed.netloc}/socket.io/1/websocket/{sid}?{urlencode(params)}"
    header = [
        f"Cookie: {_cookie_header(session.cookies.get_dict())}",
        f"Origin: {base}",
    ]
    ws = websocket.create_connection(ws_url, header=header, timeout=_JOIN_TIMEOUT_S)
    deadline = time.monotonic() + _JOIN_TIMEOUT_S
    emitted_join = False
    try:
        while time.monotonic() < deadline:
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException as exc:
                raise RealtimeError("Timed out waiting for joinProjectResponse.") from exc
            if not isinstance(raw, str):
                continue
            if raw.startswith("2"):
                ws.send("2::")
                continue
            if raw.startswith("1::") and not emitted_join:
                ws.send(_JOIN_EVENT.format(project_id=project_id))
                emitted_join = True
            joined = _join_from_frames([raw])
            if joined is not None:
                return joined
        raise RealtimeError("Timed out waiting for joinProjectResponse.")
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _join_via_xhr(
    session: requests.Session, base: str, project_id: str, sid: str
) -> tuple[dict[str, Any], str | None]:
    """HTTP long-poll fallback when the websocket upgrade is blocked (502)."""
    deadline = time.monotonic() + _JOIN_TIMEOUT_S
    emitted_join = False
    while time.monotonic() < deadline:
        poll = session.get(
            f"{base}/socket.io/1/xhr-polling/{sid}",
            params={"t": int(time.time() * 1000), "projectId": project_id},
            timeout=_JOIN_TIMEOUT_S,
        )
        if poll.status_code != 200:
            raise RealtimeError(f"xhr-polling failed: HTTP {poll.status_code}")
        frames = split_xhr_payload(poll.text)
        joined = _join_from_frames(frames)
        if joined is not None:
            return joined
        if any(frame.startswith("1::") for frame in frames) and not emitted_join:
            posted = session.post(
                f"{base}/socket.io/1/xhr-polling/{sid}",
                params={"t": int(time.time() * 1000), "projectId": project_id},
                data=_JOIN_EVENT.format(project_id=project_id),
                timeout=15,
            )
            if posted.status_code != 200:
                raise RealtimeError(f"joinProject post failed: HTTP {posted.status_code}")
            emitted_join = True
    raise RealtimeError("Timed out waiting for joinProjectResponse over xhr-polling.")


def join_project_tree(
    session: requests.Session, base_url: str, project_id: str
) -> tuple[dict[str, Any], str | None]:
    """Join Overleaf's legacy Socket.IO channel and return the root folder.

    Returns the root folder and the project's main-document id (`rootDoc_id`),
    which write_file needs so replacing the main document does not leave the
    project without one.

    Overleaf still speaks Socket.IO 0.9 here. Folder ids from this tree are
    required for uploads. Websocket is tried first; Google's frontend often
    returns 502 on the upgrade, so xhr-polling is the reliable fallback.
    """
    base = base_url.rstrip("/")
    sid = _handshake(session, base, project_id)
    try:
        return _join_via_websocket(session, base, project_id, sid)
    except Exception as exc:
        logger.info("Websocket join failed (%s); trying xhr-polling.", exc)
        sid = _handshake(session, base, project_id)
        return _join_via_xhr(session, base, project_id, sid)
