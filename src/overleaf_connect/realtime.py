from __future__ import annotations

import json
import logging
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import requests
import websocket

from .errors import RealtimeError
from .parse import root_folder_from_join

logger = logging.getLogger("overleaf_connect")

_JOIN_TIMEOUT_S = 20.0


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


def join_project_tree(session: requests.Session, base_url: str, project_id: str) -> dict[str, Any]:
    """Join Overleaf's legacy Socket.IO channel and return the root folder.

    Overleaf still speaks Socket.IO 0.9 here. The handshake is HTTP; the
    project tree arrives as `joinProjectResponse` (or as the ack to
    `joinProject`). Folder ids from this tree are required for uploads.
    """
    base = base_url.rstrip("/")
    parsed = urlparse(base)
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

    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    ws_url = f"{ws_scheme}://{parsed.netloc}/socket.io/1/websocket/{sid}?{urlencode(params)}"
    header = [
        f"Cookie: {_cookie_header(session.cookies.get_dict())}",
        f"Origin: {base}",
    ]
    try:
        ws = websocket.create_connection(ws_url, header=header, timeout=_JOIN_TIMEOUT_S)
    except Exception as exc:
        raise RealtimeError(
            f"Could not open the Overleaf realtime websocket for {project_id}: {exc}"
        ) from exc

    project_payload: dict[str, Any] | None = None
    deadline = time.monotonic() + _JOIN_TIMEOUT_S
    emitted_join = False
    try:
        while time.monotonic() < deadline:
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                break
            if not isinstance(raw, str):
                continue
            if raw.startswith("2"):
                ws.send("2::")
                continue
            if raw.startswith("1::") and not emitted_join:
                ws.send(f'5:::{{"name":"joinProject","args":[{{"project_id":"{project_id}"}}]}}')
                emitted_join = True
                continue
            event = _decode_event(raw)
            if event is None:
                continue
            name, args = event
            if name in {"joinProjectResponse", "joinProject"} and args:
                try:
                    project_payload = root_folder_from_join(args[0] if len(args) == 1 else args)
                    break
                except Exception:
                    logger.debug("Ignored unusable join payload: %s", name)
                    continue
            if "rootFolder" in raw:
                try:
                    project_payload = root_folder_from_join(args[0] if args else json.loads(raw.split(":", 3)[-1]))
                    break
                except Exception:
                    continue
        if project_payload is None:
            raise RealtimeError(
                f"Overleaf did not return a file tree for project {project_id}. "
                "Check the project id and that OVERLEAF_SESSION is still valid."
            )
        return project_payload
    finally:
        try:
            ws.close()
        except Exception:
            pass
