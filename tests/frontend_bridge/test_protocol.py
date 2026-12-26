"""Contract tests use only public synthetic frames and isolated handlers."""

import json
from pathlib import Path

import pytest

from subforge_app.frontend_bridge.protocol import (
    JsonlDecoder,
    MAX_FRAME_BYTES,
    ProtocolError,
    RequestRouter,
    decode_message,
    encode_message,
    make_message,
    negotiate_hello,
    validate_message,
)

FIXTURES = Path(__file__).resolve().parents[2] / "resources" / "frontend_protocol"


def request(request_id="request-1", operation_id=None, method="documents.edit", **payload):
    fields = {"request_id": request_id, "method": method, "payload": payload}
    if operation_id is not None:
        fields["operation_id"] = operation_id
    return make_message("request", "session-1", **fields)


@pytest.mark.parametrize("line", (FIXTURES / "valid-messages.jsonl").read_bytes().splitlines())
def test_shared_valid_contract_frames(line):
    message = decode_message(line)
    assert decode_message(encode_message(message)) == message


@pytest.mark.parametrize("sample", json.loads((FIXTURES / "invalid-messages.json").read_text(encoding="utf-8")), ids=lambda sample: sample["name"])
def test_shared_invalid_contract_frames(sample):
    with pytest.raises(ProtocolError) as caught:
        decode_message(sample["frame"].encode("utf-8"))
    assert caught.value.code == sample["expected_code"]


def test_decoder_split_utf8_multiline_and_consecutive_frames():
    first = request(method="documents.rows", value="中文\n第二行")
    second = request("request-2", method="app.bootstrap")
    raw = encode_message(first) + encode_message(second)
    decoder = JsonlDecoder()
    decoded = []
    for byte in raw:
        decoded.extend(decoder.feed(bytes([byte])))
    decoder.finish()
    assert decoded == [first, second]


def test_decoder_crlf_and_exact_byte_limit():
    message = request(method="app.bootstrap")
    raw = encode_message(message).removesuffix(b"\n")
    decoder = JsonlDecoder(max_frame_bytes=len(raw))
    assert decoder.feed(raw + b"\r") == []
    assert decoder.feed(b"\n") == [message]
    decoder.finish()


@pytest.mark.parametrize("suffix", [b"x", b"\r\r", b"x\n"])
def test_decoder_rejects_oversized_frame_and_closes(suffix):
    decoder = JsonlDecoder(max_frame_bytes=4)
    with pytest.raises(ProtocolError, match="上限"):
        decoder.feed(b"1234" + suffix)
    with pytest.raises(ProtocolError) as caught:
        decoder.feed(b"\n")
    assert caught.value.code == "stream_closed"


def test_decoder_eof_rejects_half_frame():
    decoder = JsonlDecoder()
    decoder.feed(b'{"type":')
    with pytest.raises(ProtocolError) as caught:
        decoder.finish()
    assert caught.value.code == "incomplete_frame"


def test_decoder_invalid_frame_closes_instead_of_resynchronizing():
    decoder = JsonlDecoder()
    with pytest.raises(ProtocolError):
        decoder.feed(b"invalid\n")
    with pytest.raises(ProtocolError) as caught:
        decoder.feed(encode_message(request()))
    assert caught.value.code == "stream_closed"


def test_encoder_rejects_oversized_utf8_bytes():
    message = request(method="app.bootstrap", values=["中" * 200_000, "中" * 200_000])
    with pytest.raises(ProtocolError) as caught:
        encode_message(message)
    assert caught.value.code == "frame_too_large"
    assert MAX_FRAME_BYTES == 1024 * 1024


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), 2**63, -(2**63) - 1, object(), (1, 2), "\ud800"])
def test_json_value_bounds(bad):
    with pytest.raises(ProtocolError):
        request(method="app.bootstrap", value=bad)


def test_json_depth_and_array_limits():
    nested = {}
    for _ in range(33):
        nested = {"nested": nested}
    with pytest.raises(ProtocolError) as caught:
        request(method="app.bootstrap", nested=nested)
    assert caught.value.code == "json_limit"
    with pytest.raises(ProtocolError):
        request(method="app.bootstrap", values=[None] * 10_001)


def test_hello_negotiates_capabilities_and_minor():
    peer = make_message("hello", "session-1", payload={"capabilities": ["app.bootstrap", "unknown.feature"]})
    peer["protocol_minor"] = 4
    reply = negotiate_hello(peer, "session-1", ["app.bootstrap", "documents.rows"])
    assert reply["protocol_minor"] == 0
    assert reply["payload"]["capabilities"] == ["app.bootstrap"]


@pytest.mark.parametrize("change,code", [({"protocol_major": 2}, "incompatible_version"), ({"session_id": "session-2"}, "invalid_session"), ({"payload": {"capabilities": [True]}}, "invalid_message")])
def test_hello_refuses_incompatible_or_invalid_peer(change, code):
    peer = make_message("hello", "session-1", payload={"capabilities": ["app.bootstrap"]})
    peer.update(change)
    with pytest.raises(ProtocolError) as caught:
        negotiate_hello(peer, "session-1", ["app.bootstrap"])
    assert caught.value.code == code


def test_router_operation_replay_uses_current_request_id_without_reexecution():
    calls = []
    router = RequestRouter("session-1", {"documents.edit": lambda payload: calls.append(payload) or {"revision": 1}}, side_effect_methods={"documents.edit"})
    first = router.handle(request(operation_id="operation-1", value="用户内容"))
    second = router.handle(request("request-2", "operation-1", value="用户内容"))
    assert first["request_id"] == "request-1"
    assert second["request_id"] == "request-2"
    assert second["payload"] == {"revision": 1}
    assert len(calls) == 1


def test_router_rejects_identity_conflict_and_preserves_original_result():
    calls = []
    router = RequestRouter("session-1", {"documents.edit": lambda payload: calls.append(payload) or payload}, side_effect_methods={"documents.edit"})
    router.handle(request(operation_id="operation-1", value="original"))
    result = router.handle(request("request-2", "operation-1", value="changed"))
    assert result["error"]["code"] == "identity_conflict"
    assert router.handle(request("request-3", "operation-1", value="original"))["payload"] == {"value": "original"}
    assert len(calls) == 1


def test_router_allowlist_missing_operation_and_wrong_session_do_not_dispatch():
    calls = []
    router = RequestRouter("session-1", {"documents.edit": lambda payload: calls.append(payload) or {}}, side_effect_methods={"documents.edit"})
    assert router.handle(request())["error"]["code"] == "operation_required"
    assert router.handle(request(method="unknown.method"))["error"]["code"] == "unknown_method"
    bad_session = request(operation_id="operation-1")
    bad_session["session_id"] = "session-2"
    with pytest.raises(ProtocolError) as caught:
        router.handle(bad_session)
    assert caught.value.code == "invalid_session"
    assert calls == []


def test_operation_history_stays_bounded_without_forgetting_side_effects():
    calls = []
    router = RequestRouter("session-1", {"documents.edit": lambda payload: calls.append(payload) or payload}, side_effect_methods={"documents.edit"}, cache_size=1)
    first = router.handle(request(operation_id="operation-1", value="first"))
    assert first["ok"]
    rejected = router.handle(request("request-2", "operation-2", value="second"))
    assert rejected["error"]["code"] == "operation_history_full"
    replay = router.handle(request("request-3", "operation-1", value="first"))
    assert replay["payload"] == {"value": "first"}
    assert len(calls) == 1


def test_router_does_not_echo_unexpected_exception_or_caller_data():
    def broken(_):
        raise RuntimeError("SECRET_API_KEY=example-do-not-echo")
    router = RequestRouter("session-1", {"app.bootstrap": broken})
    reply = router.handle(request(method="app.bootstrap", credential="PRIVATE_INPUT"))
    assert reply["error"]["code"] == "internal_error"
    encoded = encode_message(reply)
    assert b"SECRET" not in encoded and b"PRIVATE_INPUT" not in encoded


def test_router_cache_byte_budget_refuses_new_mutations_but_retains_replay():
    calls = []
    limit = MAX_FRAME_BYTES + 512
    router = RequestRouter("session-1", {"documents.edit": lambda payload: calls.append(payload) or {"text": "x" * 200_000}}, side_effect_methods={"documents.edit"}, max_cache_bytes=limit)
    assert router.handle(request(operation_id="operation-1"))["ok"]
    result = router.handle(request("request-2", "operation-2"))
    assert result["error"]["code"] == "operation_history_full"
    replay = router.handle(request("request-3", "operation-1"))
    assert replay["ok"]
    assert len(calls) == 1
    assert router.cached_wire_bytes <= limit


def test_router_preserves_intentional_domain_error_and_caches_failure():
    calls = []
    def conflict(payload):
        calls.append(payload)
        raise ProtocolError("revision_conflict", "内容已经更新。", ("保留输入并刷新",))
    router = RequestRouter("session-1", {"documents.edit": conflict}, side_effect_methods={"documents.edit"})
    first = router.handle(request(operation_id="operation-1"))
    second = router.handle(request("request-2", "operation-1"))
    assert first["error"] == second["error"] == {"code": "revision_conflict", "message": "内容已经更新。", "actions": ["保留输入并刷新"]}
    assert len(calls) == 1


def test_reply_mutation_does_not_corrupt_cached_or_application_state():
    original = {"rows": [{"translation": "retained"}]}
    router = RequestRouter("session-1", {"app.bootstrap": lambda payload: original})
    result = router.handle(request(method="app.bootstrap"))
    result["payload"]["rows"][0]["translation"] = "caller change"
    replay = router.handle(request(method="app.bootstrap"))
    assert replay["payload"]["rows"][0]["translation"] == "retained"
    # The cached response is isolated even if the application later changes state.
    original["rows"][0]["translation"] = "application change"
    assert router.handle(request(method="app.bootstrap"))["payload"]["rows"][0]["translation"] == "retained"


def test_required_event_sequence_is_a_real_positive_integer():
    event = make_message("event", "session-1", event="tasks.progress", stream_id="task-1", sequence=1, payload={})
    for bad in [True, False, 0, -1, 1.0]:
        event["sequence"] = bad
        with pytest.raises(ProtocolError):
            validate_message(event)


def test_a_field_error_keeps_the_fixed_error_shape_and_travels_as_an_action():
    error = ProtocolError("invalid_setting", "计算线程：必须在 1 到 1024 之间。", actions=("open_settings",), field="threads")
    assert error.to_dict() == {"code": "invalid_setting", "message": "计算线程：必须在 1 到 1024 之间。",
                               "actions": ["open_settings", "field:threads"]}
    response = make_message("response", "session-1", request_id="request-1", ok=False, error=error.to_dict())
    assert decode_message(encode_message(response)) == response  # the strict envelope accepts it
    assert ProtocolError("x", "y", field="not a key").field is None
    assert ProtocolError("x", "y", actions=("field:other",), field="threads").to_dict()["actions"] == ["field:threads"]
