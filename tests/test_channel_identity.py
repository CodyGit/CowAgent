# date: 2026-12-18 10:30
# author: cody
# description: 测试渠道用户唯一 ID 的统一解析及各渠道取值规则

import json
from types import SimpleNamespace

from agent.channel_identity import channel_user_id
from channel.feishu.feishu_message import FeishuMessage


def _event(sender_ids, message_type="text", content=None):
    return {
        "app_id": "bot",
        "sender": {"sender_id": sender_ids},
        "message": {
            "message_id": "message-1",
            "chat_id": "chat-1",
            "message_type": message_type,
            "content": json.dumps(content or {"text": "hi"}),
        },
    }


def test_channel_method_wins_then_message_attribute_then_staff_id_then_fallback():
    channel = SimpleNamespace(channel_user_id=lambda msg: "from-channel")
    msg = SimpleNamespace(channel_user_id="from-msg", sender_staff_id="staff-1")
    assert channel_user_id(channel, "dingtalk", msg, "route-1") == "from-channel"
    assert channel_user_id(None, "feishu", msg, "route-1") == "from-msg"
    staff_only = SimpleNamespace(sender_staff_id="0626081110775803")
    assert channel_user_id(None, "dingtalk", staff_only, "$:LWCP_v1:$abc") == "0626081110775803"
    assert channel_user_id(None, "telegram", SimpleNamespace(), "12345") == "12345"


def test_feishu_prefers_tenant_user_id_and_falls_back_to_open_id():
    with_user_id = FeishuMessage(
        _event({"open_id": "ou_1", "user_id": "emp_1"}), access_token="token"
    )
    assert with_user_id.from_user_id == "ou_1"
    assert with_user_id.channel_user_id == "emp_1"

    open_id_only = FeishuMessage(
        _event({"open_id": "ou_2"}), access_token="token"
    )
    assert open_id_only.channel_user_id == "ou_2"
