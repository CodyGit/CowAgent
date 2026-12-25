# date: 2026-12-24 17:42
# author: cody
# description: 测试 wecom_stream 渠道的消息映射、触发过滤、媒体缓存与发送请求

import itertools
import json
import queue
import threading
from pathlib import Path

import pytest

from bridge.context import Context, ContextType
from bridge.reply import Reply, ReplyType
from channel.file_cache import get_file_cache
from channel.wecom_stream.wecom_stream_channel import (
    WecomStreamChannel,
    WecomStreamError,
)
from channel.wecom_stream.wecom_stream_message import (
    WecomStreamMessage,
    classify_session,
)
from common.expired_dict import ExpiredDict
from config import conf


@pytest.fixture(autouse=True)
def chat_config():
    config = conf()
    keys = (
        "group_name_white_list",
        "group_name_keyword_white_list",
        "group_chat_prefix",
        "single_chat_prefix",
        "group_at_off",
        "group_shared_session",
    )
    saved = {key: config.get(key) for key in keys}
    config["group_name_white_list"] = ["ALL_GROUP"]
    config["group_name_keyword_white_list"] = []
    config["group_chat_prefix"] = ["@bot"]
    config["single_chat_prefix"] = [""]
    config["group_at_off"] = False
    config["group_shared_session"] = True
    yield
    for key, value in saved.items():
        config[key] = value


def _raw(
    conversation_id="S:100_200",
    message_id=1,
    content="你好",
    message_type="消息",
    sender_id=200,
    sender_name="张三",
    conversation_name="张三",
    is_self=False,
    attachments=None,
    quote=None,
):
    return {
        "message_id": message_id,
        "server_id": message_id + 1000,
        "sequence": message_id,
        "conversation_id": conversation_id,
        "conversation_name": conversation_name,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "is_self": is_self,
        "content_type": 0,
        "message_type": message_type,
        "content": content,
        "quote": quote,
        "attachments": attachments or [],
        "send_time": 1758000000 + message_id,
    }


def _channel(self_name="小助手", account_id="100"):
    ch = WecomStreamChannel.__new__(WecomStreamChannel)
    ch.channel_type = "wecom_stream"
    ch.name = self_name
    ch.user_id = account_id
    ch.instance_id = ""
    ch.bound_agent_id = ""
    ch._creds = {}
    ch.members = []
    ch.peers = []
    ch._account_id = account_id
    ch._self_name = self_name
    ch._session_types = {"single", "group", "wechat_contact"}
    ch._send_timeout = 90
    ch.received_msgs = ExpiredDict(3600)
    ch.produced = []
    ch.produce = ch.produced.append
    return ch


def _context(receiver="S:100_200"):
    context = Context(ContextType.TEXT, "question")
    context["receiver"] = receiver
    return context


# ---------------------------------------------------------------------------
# message mapping
# ---------------------------------------------------------------------------

def test_classify_session_prefixes():
    assert classify_session("R:1") == "group"
    assert classify_session("S:1_2") == "single"
    assert classify_session("M:1") == "wechat_contact"
    assert classify_session("O:1") == "app"
    assert classify_session("Y:1") == "system"
    assert classify_session("FILEASSIST") == "other"


def test_text_message_maps_sender_and_conversation():
    msg = WecomStreamMessage(_raw(), self_id="100", self_name="小助手")

    assert msg.ctype == ContextType.TEXT
    assert msg.content == "你好"
    assert msg.is_group is False
    assert msg.from_user_id == "200"
    assert msg.from_user_nickname == "张三"
    assert msg.other_user_id == "S:100_200"
    assert msg.other_user_nickname == "张三"
    assert msg.to_user_id == "100"
    assert msg.msg_id == "S:100_200:1"


def test_unsupported_message_type_has_no_ctype():
    msg = WecomStreamMessage(
        _raw(message_type="系统消息", content="群成员事件"),
        self_id="100",
    )

    assert msg.ctype is None


def test_image_message_uses_attachment_path(tmp_path):
    image = tmp_path / "a.jpg"
    image.write_bytes(b"jpg")
    raw = _raw(
        message_type="图片",
        content="",
        attachments=[{"kind": "image", "path": str(image)}],
    )

    msg = WecomStreamMessage(raw, self_id="100")

    assert msg.ctype == ContextType.IMAGE
    assert msg.image_path == str(image)
    assert msg.content == str(image)


# ---------------------------------------------------------------------------
# event filtering and context building
# ---------------------------------------------------------------------------

def test_single_text_message_produces_context():
    ch = _channel()

    ch._handle_new_message(_raw(content="你好"))

    assert len(ch.produced) == 1
    context = ch.produced[0]
    assert context.type == ContextType.TEXT
    assert context.content == "你好"
    assert context["receiver"] == "S:100_200"
    assert context["session_id"] == "S:100_200"
    assert context["isgroup"] is False


def test_self_message_is_ignored():
    ch = _channel()

    ch._handle_new_message(_raw(is_self=True, content="我自己发的"))

    assert ch.produced == []


def test_external_wechat_contact_is_handled():
    ch = _channel()

    ch._handle_new_message(
        _raw(conversation_id="M:888", conversation_name="外部客户", sender_id=888)
    )

    assert len(ch.produced) == 1
    assert ch.produced[0]["receiver"] == "M:888"


def test_excluded_session_type_is_ignored():
    ch = _channel()

    ch._handle_new_message(_raw(conversation_id="O:123", conversation_name="应用"))

    assert ch.produced == []


def test_group_mention_reaches_agent_and_is_stripped():
    ch = _channel()
    raw = _raw(
        conversation_id="R:999",
        conversation_name="测试群",
        content="@小助手 你好",
        sender_id=200,
    )

    ch._handle_new_message(raw)

    assert len(ch.produced) == 1
    context = ch.produced[0]
    assert context["isgroup"] is True
    assert context["receiver"] == "R:999"
    assert context.content == "你好"
    assert context["msg"].is_at is True


def test_group_without_mention_is_ignored():
    ch = _channel()
    raw = _raw(
        conversation_id="R:999",
        conversation_name="测试群",
        content="大家好",
    )

    ch._handle_new_message(raw)

    assert ch.produced == []


def test_group_quote_of_bot_message_counts_as_mention():
    ch = _channel()
    raw = _raw(
        conversation_id="R:999",
        conversation_name="测试群",
        content="展开说说",
        quote={"sender": "小助手", "content": "上一轮回复"},
    )

    ch._handle_new_message(raw)

    assert len(ch.produced) == 1
    assert ch.produced[0]["msg"].is_at is True


def test_duplicate_message_is_dropped():
    ch = _channel()
    raw = _raw(message_id=7)

    ch._handle_new_message(raw)
    ch._handle_new_message(dict(raw))

    assert len(ch.produced) == 1


def test_cached_image_is_attached_to_next_text(tmp_path):
    image = tmp_path / "a.png"
    image.write_bytes(b"png")
    ch = _channel()
    session_id = "S:100_200"
    get_file_cache().clear(session_id)
    try:
        ch._handle_new_message(
            _raw(
                message_id=1,
                message_type="图片",
                content="",
                attachments=[{"kind": "image", "path": str(image)}],
            )
        )
        assert ch.produced == []

        ch._handle_new_message(_raw(message_id=2, content="看看这张图"))

        assert len(ch.produced) == 1
        assert ch.produced[0].content == f"看看这张图\n[图片: {image}]"
    finally:
        get_file_cache().clear(session_id)


def test_group_image_outside_whitelist_is_not_cached(tmp_path):
    conf()["group_name_white_list"] = ["测试群"]
    image = tmp_path / "a.png"
    image.write_bytes(b"png")
    ch = _channel()
    session_id = "R:999"
    get_file_cache().clear(session_id)
    try:
        ch._handle_new_message(
            _raw(
                conversation_id="R:999",
                conversation_name="别的群",
                message_type="图片",
                content="",
                attachments=[{"kind": "image", "path": str(image)}],
            )
        )

        assert get_file_cache().get(session_id) == []
    finally:
        get_file_cache().clear(session_id)


# ---------------------------------------------------------------------------
# request/response correlation
# ---------------------------------------------------------------------------

class _FakeWs:
    def __init__(self, channel, response=None, error=None):
        self.channel = channel
        self.sent = []
        self.response = response
        self.error = error

    def send(self, raw):
        payload = json.loads(raw)
        self.sent.append(payload)
        message = {"id": payload["id"]}
        if self.error is not None:
            message.update({"ok": False, "error": self.error})
        else:
            message.update({"ok": True, "data": self.response or {}})
        self.channel._on_message(None, json.dumps(message))


def _request_channel(fake_ws=None, response=None, error=None):
    ch = _channel()
    ch._connected = True
    ch._pending = {}
    ch._pending_lock = threading.Lock()
    ch._send_lock = threading.Lock()
    ch._req_counter = itertools.count(1)
    ch._events = queue.Queue()
    ch._ws = fake_ws if fake_ws is not None else _FakeWs(ch, response=response, error=error)
    return ch


def test_request_returns_data_for_matching_id():
    ch = _request_channel(response={"wecom_running": True})

    data = ch._request("system.status", {}, timeout=2)

    assert data == {"wecom_running": True}
    assert ch._ws.sent[0]["action"] == "system.status"


def test_request_raises_service_error():
    ch = _request_channel(
        error={"code": "DESKTOP_LOCKED", "message": "桌面已锁定", "job_id": "j1"}
    )

    with pytest.raises(WecomStreamError) as exc_info:
        ch._request("message.send_text", {"conversation_id": "S:1", "text": "hi"}, timeout=2)

    assert exc_info.value.code == "DESKTOP_LOCKED"
    assert exc_info.value.job_id == "j1"


def test_build_url_appends_quoted_token():
    ch = _channel()
    ch._url = "ws://127.0.0.1:8766"
    ch._token = "a b&c"

    assert ch._build_url() == "ws://127.0.0.1:8766?token=a%20b%26c"


# ---------------------------------------------------------------------------
# send
# ---------------------------------------------------------------------------

def test_send_text_uses_conversation_id():
    ch = _channel()
    calls = []

    def fake_request(action, params=None, timeout=30.0):
        calls.append((action, params, timeout))
        return {"sent": True, "job_id": "j1"}

    ch._request = fake_request
    ch.send(Reply(ReplyType.TEXT, "回复内容"), _context("S:100_200"))

    assert len(calls) == 1
    action, params, timeout = calls[0]
    assert action == "message.send_text"
    assert params["conversation_id"] == "S:100_200"
    assert params["text"] == "回复内容"
    assert params["wait"] is True
    assert params["wait_timeout"] == 90
    assert timeout == 105.0


def test_send_image_sends_local_file(tmp_path):
    image = tmp_path / "reply.png"
    image.write_bytes(b"png")
    ch = _channel()
    calls = []
    ch._request = lambda action, params=None, timeout=30.0: (
        calls.append((action, params)) or {"sent": True, "job_id": "j2"}
    )

    ch.send(Reply(ReplyType.IMAGE_URL, f"file://{image}"), _context("R:999"))

    assert calls[0][0] == "message.send_image"
    assert calls[0][1]["conversation_id"] == "R:999"
    assert calls[0][1]["path"] == str(image)
    assert image.exists()


def test_send_failure_is_swallowed():
    ch = _channel()

    def fail_request(action, params=None, timeout=30.0):
        raise WecomStreamError("DESKTOP_LOCKED", "桌面已锁定")

    ch._request = fail_request

    ch.send(Reply(ReplyType.TEXT, "回复内容"), _context())  # must not raise


def test_send_missing_media_falls_back_to_text():
    ch = _channel()
    calls = []
    ch._request = lambda action, params=None, timeout=30.0: (
        calls.append((action, params)) or {"sent": True, "job_id": "j3"}
    )

    ch.send(Reply(ReplyType.IMAGE, str(Path("does-not-exist.png"))), _context())

    assert calls[0][0] == "message.send_text"
    assert "失败" in calls[0][1]["text"]
