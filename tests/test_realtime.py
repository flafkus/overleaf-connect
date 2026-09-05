from overleaf_connect.realtime import _decode_event, split_xhr_payload


def test_split_single_frame() -> None:
    assert split_xhr_payload("1::") == ["1::"]


def test_split_multiplexed_frames() -> None:
    first = "1::"
    second = '5:::{"name":"joinProjectResponse","args":[{}]}'
    payload = f"\ufffd{len(first)}\ufffd{first}\ufffd{len(second)}\ufffd{second}"
    assert split_xhr_payload(payload) == [first, second]


def test_decode_join_event() -> None:
    frame = '5:::{"name":"joinProjectResponse","args":[{"rootFolder":[{"_id":"r"}]}]}'
    event = _decode_event(frame)
    assert event is not None
    name, args = event
    assert name == "joinProjectResponse"
    assert args[0]["rootFolder"][0]["_id"] == "r"


def test_ignore_heartbeat() -> None:
    assert _decode_event("2::") is None
