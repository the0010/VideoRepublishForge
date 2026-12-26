"""Bounded UTF-8 JSONL and request routing shared by the synthetic host.

No transport callback calls application services implicitly: the owner dispatches
decoded requests on its application thread. Errors never echo untrusted frames.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from typing import Any

PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
MAX_FRAME_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 32
MAX_ARRAY_ITEMS = 10_000
MAX_OBJECT_FIELDS = 256
MAX_CAPABILITIES = 512
MAX_STRING_LENGTH = 262_144
_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}\Z")
_METHOD = re.compile(r"[a-z][a-z0-9_.]{0,127}\Z")
_COMMON = {"type", "protocol_major", "protocol_minor", "session_id"}
_IDENTITIES = {"request_id", "operation_id", "task_id", "run_id", "document_id", "stream_id"}
_OPTIONAL = _IDENTITIES | {"revision", "expected_revision", "sequence"}
_FIELDS = {
    "hello": _COMMON | {"payload"},
    "request": _COMMON | _OPTIONAL | {"method", "payload"},
    "response": _COMMON | _OPTIONAL | {"ok", "payload", "error"},
    "event": _COMMON | _OPTIONAL | {"event", "payload"},
}


class ProtocolError(ValueError):
    """An intentionally public error; callers must not include private inputs."""

    #: A rejected setting names the field it is about as an ``actions`` entry ``field:<key>`` (C-H02). The error object keeps its
    #: three fixed members, so an older client simply ignores the entry and shows the message as before.
    FIELD_ACTION_PREFIX = "field:"

    def __init__(self, code: str, message: str, actions: Iterable[str] = (), field: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.actions = tuple(actions)
        self.field = field if isinstance(field, str) and re.fullmatch(r"[a-z][a-z0-9_.]{0,63}", field) else None

    def to_dict(self) -> dict[str, Any]:
        actions = [action for action in self.actions if not action.startswith(self.FIELD_ACTION_PREFIX)]
        if self.field is not None:
            actions.append(self.FIELD_ACTION_PREFIX + self.field)
        return {"code": self.code, "message": self.message, "actions": actions}


def _invalid(message: str = "消息字段不符合通信契约。") -> ProtocolError:
    return ProtocolError("invalid_message", message)


def _integer(value: Any, *, minimum: int = 0, maximum: int = 2**63 - 1) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _json_value(value: Any, depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ProtocolError("json_limit", "消息的嵌套层级超过限制。")
    if value is None or type(value) is bool:
        return
    if type(value) is int:
        if not -(2**63) <= value <= 2**63 - 1:
            raise _invalid("整数超出通信范围。")
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise _invalid("通信数值必须是有限值。")
        return
    if type(value) is str:
        if len(value) > MAX_STRING_LENGTH or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise ProtocolError("json_limit", "消息文字超过限制或包含无效 Unicode。")
        return
    if type(value) is list:
        if len(value) > MAX_ARRAY_ITEMS:
            raise ProtocolError("json_limit", "消息数组超过限制。")
        for item in value:
            _json_value(item, depth + 1)
        return
    if type(value) is dict:
        if len(value) > MAX_OBJECT_FIELDS:
            raise ProtocolError("json_limit", "消息对象字段超过限制。")
        for key, item in value.items():
            if type(key) is not str or len(key) > 128:
                raise _invalid("消息对象键不合法。")
            _json_value(key, depth + 1)
            _json_value(item, depth + 1)
        return
    raise _invalid("消息包含不支持的类型。")


def validate_message(message: Any) -> dict[str, Any]:
    _json_value(message)
    if type(message) is not dict:
        raise _invalid("通信消息必须是对象。")
    kind = message.get("type")
    if type(kind) is not str or kind not in _FIELDS:
        raise _invalid("未知的通信消息类型。")
    if set(message) - _FIELDS[kind] or not _COMMON.issubset(message):
        raise _invalid()
    if not _integer(message["protocol_major"], minimum=1, maximum=65535):
        raise _invalid("协议主版本不合法。")
    if not _integer(message["protocol_minor"], maximum=65535):
        raise _invalid("协议次版本不合法。")
    if type(message["session_id"]) is not str or not _IDENTITY.fullmatch(message["session_id"]):
        raise _invalid("会话身份不合法。")
    for key in _IDENTITIES & message.keys():
        if type(message[key]) is not str or not _IDENTITY.fullmatch(message[key]):
            raise _invalid("对象或请求身份不合法。")
    for key in {"revision", "expected_revision", "sequence"} & message.keys():
        if not _integer(message[key], minimum=1 if key == "sequence" else 0):
            raise _invalid("修订号或事件序号不合法。")
    if "payload" in message and type(message["payload"]) is not dict:
        raise _invalid("消息内容必须是对象。")
    if kind in {"hello", "request", "event"} and "payload" not in message:
        raise _invalid("消息缺少内容对象。")
    if kind == "request":
        if "request_id" not in message or type(message.get("method")) is not str or not _METHOD.fullmatch(message["method"]):
            raise _invalid("请求身份或命令名不合法。")
    if kind == "response":
        if "request_id" not in message or type(message.get("ok")) is not bool:
            raise _invalid("响应缺少请求身份或结果。")
        if message["ok"]:
            if "payload" not in message or "error" in message:
                raise _invalid("成功响应必须包含内容。")
        else:
            error = message.get("error")
            if "payload" in message or type(error) is not dict or set(error) != {"code", "message", "actions"}:
                raise _invalid("失败响应格式不合法。")
            if type(error["code"]) is not str or not _METHOD.fullmatch(error["code"]):
                raise _invalid("错误代码不合法。")
            if type(error["message"]) is not str or not error["message"] or len(error["message"]) > 4096:
                raise _invalid("错误说明不合法。")
            if type(error["actions"]) is not list or len(error["actions"]) > 16 or any(type(action) is not str or len(action) > 256 for action in error["actions"]):
                raise _invalid("错误操作建议不合法。")
    if kind == "event":
        if type(message.get("event")) is not str or not _METHOD.fullmatch(message["event"]):
            raise _invalid("事件名不合法。")
        if not {"stream_id", "sequence"}.issubset(message):
            raise _invalid("事件缺少流身份或序号。")
    return message


def make_message(kind: str, session_id: str, **fields: Any) -> dict[str, Any]:
    return validate_message({
        "type": kind, "protocol_major": PROTOCOL_MAJOR,
        "protocol_minor": PROTOCOL_MINOR, "session_id": session_id, **fields,
    })


def encode_message(message: dict[str, Any]) -> bytes:
    validate_message(message)
    raw = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > MAX_FRAME_BYTES:
        raise ProtocolError("frame_too_large", "通信帧超过字节上限。")
    return raw + b"\n"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _invalid("消息包含重复字段。")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise _invalid("通信数值必须是有限值。")


def decode_message(raw: bytes) -> dict[str, Any]:
    if not isinstance(raw, bytes):
        raise TypeError("raw must be bytes")
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    if raw.endswith(b"\r"):
        raw = raw[:-1]
    if len(raw) > MAX_FRAME_BYTES:
        raise ProtocolError("frame_too_large", "通信帧超过字节上限。")
    if not raw or b"\n" in raw or b"\r" in raw:
        raise ProtocolError("invalid_json", "通信帧为空或包含未转义的换行。")
    try:
        message = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        if isinstance(exc, ProtocolError):
            raise
        raise ProtocolError("invalid_json", "通信帧不是有效的 UTF-8 JSON。") from None
    return validate_message(message)


class JsonlDecoder:
    """Incremental decoder; an incomplete final frame is an explicit error."""

    def __init__(self, max_frame_bytes: int = MAX_FRAME_BYTES):
        if not _integer(max_frame_bytes, minimum=1, maximum=MAX_FRAME_BYTES):
            raise ValueError("invalid frame limit")
        self.max_frame_bytes = max_frame_bytes
        self._buffer = bytearray()
        self._finished = False

    def feed(self, data: bytes) -> list[dict[str, Any]]:
        if self._finished:
            raise ProtocolError("stream_closed", "通信流已经关闭。")
        if not isinstance(data, bytes):
            raise TypeError("data must be bytes")
        messages = []
        # Copy at most one bounded frame at a time, even for a very large read.
        start = 0
        while start < len(data):
            end = data.find(b"\n", start)
            stop = len(data) if end < 0 else end
            extra = stop - start
            if len(self._buffer) + extra > self.max_frame_bytes + 1:
                self._buffer.clear()
                self._finished = True
                raise ProtocolError("frame_too_large", "通信帧超过字节上限。")
            self._buffer.extend(data[start:stop])
            if end < 0:
                # The extra byte is only allowed for a CR immediately before LF.
                if len(self._buffer) > self.max_frame_bytes and not self._buffer.endswith(b"\r"):
                    self._buffer.clear()
                    self._finished = True
                    raise ProtocolError("frame_too_large", "通信帧超过字节上限。")
                break
            raw = bytes(self._buffer)
            self._buffer.clear()
            if len(raw.removesuffix(b"\r")) > self.max_frame_bytes:
                self._finished = True
                raise ProtocolError("frame_too_large", "通信帧超过字节上限。")
            try:
                messages.append(decode_message(raw))
            except ProtocolError:
                self._finished = True
                raise
            start = end + 1
        return messages

    def finish(self) -> None:
        self._finished = True
        if self._buffer:
            self._buffer.clear()
            raise ProtocolError("incomplete_frame", "通信在完整帧到达前中断。")


def negotiate_hello(peer: dict[str, Any], session_id: str, capabilities: Iterable[str]) -> dict[str, Any]:
    validate_message(peer)
    if peer["type"] != "hello" or peer["session_id"] != session_id:
        raise ProtocolError("invalid_session", "握手会话不匹配。")
    if peer["protocol_major"] != PROTOCOL_MAJOR:
        raise ProtocolError("incompatible_version", "前后端协议主版本不兼容。", ("从同一版本的入口重新启动",))
    offered = peer["payload"].get("capabilities")
    if type(offered) is not list or len(offered) > MAX_CAPABILITIES or any(type(item) is not str or not _METHOD.fullmatch(item) for item in offered):
        raise _invalid("握手能力列表不合法。")
    result = make_message("hello", session_id, payload={
        "app_version": "synthetic-prototype", "capabilities": sorted(set(offered) & set(capabilities)),
        "max_frame_bytes": MAX_FRAME_BYTES, "default_page_rows": 200,
    })
    result["protocol_minor"] = min(PROTOCOL_MINOR, peer["protocol_minor"])
    return result


class RequestRouter:
    """Single-thread-owned allowlist with bounded request/operation replay caches.

    Operation identities are retained until the session ends. Once the bounded
    operation registry is full, new mutations are refused before dispatch. An
    application with durable external side effects still needs its own durable
    operation registry; this in-memory router makes no cross-restart guarantee.
    """

    def __init__(self, session_id: str, handlers: Mapping[str, Callable[[dict[str, Any]], dict[str, Any]]], *, side_effect_methods: Iterable[str] = (), cache_size: int = 256, max_cache_bytes: int = 16 * 1024 * 1024):
        make_message("hello", session_id, payload={})
        if not _integer(cache_size, minimum=1, maximum=100_000):
            raise ValueError("invalid cache size")
        if not _integer(max_cache_bytes, minimum=MAX_FRAME_BYTES + 256, maximum=1024 * 1024 * 1024):
            raise ValueError("invalid cache byte limit")
        if any(type(method) is not str or not _METHOD.fullmatch(method) or not callable(handler) for method, handler in handlers.items()):
            raise ValueError("invalid handlers")
        self.session_id = session_id
        self.handlers = dict(handlers)
        self.side_effect_methods = frozenset(side_effect_methods)
        if not self.side_effect_methods.issubset(self.handlers):
            raise ValueError("side effect methods must be routed")
        self.cache_size = cache_size
        self.max_cache_bytes = max_cache_bytes
        self._requests: OrderedDict[str, tuple[str, dict[str, Any], int]] = OrderedDict()
        self._operations: OrderedDict[str, tuple[str, dict[str, Any], int]] = OrderedDict()
        self._request_bytes = 0
        self._operation_bytes = 0

    @property
    def cached_wire_bytes(self) -> int:
        """Serialized cache budget; object-count bounds also limit overhead."""
        return self._request_bytes + self._operation_bytes

    def _evict_request(self) -> None:
        _, (_, _, size) = self._requests.popitem(last=False)
        self._request_bytes -= size

    def _remember(self, cache: OrderedDict, key: str, fingerprint: str, response: dict[str, Any]) -> None:
        size = len(encode_message(response)) + len(key) + len(fingerprint)
        if cache is self._requests and key in cache:
            self._request_bytes -= cache.pop(key)[2]
        while self._requests and (self.cached_wire_bytes + size > self.max_cache_bytes or (cache is self._requests and len(cache) >= self.cache_size)):
            self._evict_request()
        if self.cached_wire_bytes + size > self.max_cache_bytes:
            # A mutation reply was reserved before dispatch; only replaceable
            # read/request replay entries can reach this branch.
            if cache is self._operations:
                raise ProtocolError("operation_history_full", "操作结果预算不足，通信必须停止。")
            return
        cache[key] = (fingerprint, copy.deepcopy(response), size)
        cache.move_to_end(key)
        if cache is self._requests:
            self._request_bytes += size
        else:
            self._operation_bytes += size

    def _response(self, request: dict[str, Any], *, payload: dict[str, Any] | None = None, error: ProtocolError | None = None) -> dict[str, Any]:
        fields: dict[str, Any] = {"request_id": request["request_id"], "ok": error is None}
        if "operation_id" in request:
            fields["operation_id"] = request["operation_id"]
        if error is None:
            fields["payload"] = copy.deepcopy(payload) if payload is not None else {}
        else:
            fields["error"] = error.to_dict()
        return make_message("response", self.session_id, **fields)

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        validate_message(request)
        if request["type"] != "request":
            raise _invalid("路由只接受请求。")
        if request["session_id"] != self.session_id:
            raise ProtocolError("invalid_session", "请求会话不匹配。")
        if request["protocol_major"] != PROTOCOL_MAJOR or request["protocol_minor"] > PROTOCOL_MINOR:
            raise ProtocolError("incompatible_version", "请求协议版本不兼容。")
        method = request["method"]
        if method not in self.handlers:
            return self._response(request, error=ProtocolError("unknown_method", "宿主不支持该命令。"))
        if method in self.side_effect_methods and "operation_id" not in request:
            return self._response(request, error=ProtocolError("operation_required", "修改命令需要操作身份。"))
        semantic = {key: value for key, value in request.items() if key not in {"request_id", "protocol_minor"}}
        fingerprint = hashlib.sha256(json.dumps(semantic, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        for cache, key in ((self._requests, request["request_id"]), (self._operations, request.get("operation_id"))):
            if key is None or key not in cache:
                continue
            previous_fingerprint, previous_response, _ = cache[key]
            if previous_fingerprint != fingerprint:
                return self._response(request, error=ProtocolError("identity_conflict", "请求或操作身份已用于不同内容。", ("查询原操作结果",)))
            response = copy.deepcopy(previous_response)
            response["request_id"] = request["request_id"]
            self._remember(self._requests, request["request_id"], fingerprint, response)
            return response
        if "operation_id" in request and len(self._operations) >= self.cache_size:
            return self._response(request, error=ProtocolError("operation_history_full", "本次会话的操作记录已满，请结束会话后重新启动。", ("重新启动合成会话",)))
        if "operation_id" in request:
            # Reserve one maximum-size result before any mutation can run.
            # Request cache entries can be evicted; mutation results cannot.
            reserve = MAX_FRAME_BYTES + 256
            while self._requests and self.cached_wire_bytes + reserve > self.max_cache_bytes:
                self._evict_request()
            if self.cached_wire_bytes + reserve > self.max_cache_bytes:
                return self._response(request, error=ProtocolError("operation_history_full", "本次会话的操作结果预算已满，请结束会话后重新启动。", ("重新启动合成会话",)))
        try:
            payload = self.handlers[method](copy.deepcopy(request["payload"]))
            response = self._response(request, payload=payload)
            # Validate byte size before reporting success or caching the reply.
            encode_message(response)
        except ProtocolError as exc:
            response = self._response(request, error=exc)
        except Exception:
            response = self._response(request, error=ProtocolError("internal_error", "宿主未能完成请求，请查看诊断日志。", ("查看宿主诊断",)))
        if "operation_id" in request:
            self._remember(self._operations, request["operation_id"], fingerprint, response)
        self._remember(self._requests, request["request_id"], fingerprint, response)
        return response
