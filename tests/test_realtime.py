from overleaf_connect.realtime import _decode_event


def test_decode_join_event() -> None:
    frame = '5:::{"name":"joinProjectResponse","args":[{"rootFolder":[{"_id":"r"}]}]}'
    event = _decode_event(frame)
    assert event is not None
    name, args = event
    assert name == "joinProjectResponse"
    assert args[0]["rootFolder"][0]["_id"] == "r"


def test_ignore_heartbeat() -> None:
    assert _decode_event("2::") is None
