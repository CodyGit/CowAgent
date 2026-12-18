# date: 2026-12-18 10:30
# author: cody
# description: 统一解析渠道用户唯一 ID，各渠道可通过 channel_user_id 或消息对象的 channel_user_id 提供

from __future__ import annotations

from typing import Any


def channel_user_id(channel: Any, channel_type: str, msg: Any, fallback: str = "") -> str:
    """返回发送者的渠道用户唯一 ID，拿不到时退回消息里的路由发送者 ID。"""
    lookup = getattr(channel, "channel_user_id", None)
    if callable(lookup):
        try:
            value = lookup(msg)
        except Exception:
            value = ""
        value = str(value or "").strip()
        if value:
            return value
    if msg is not None:
        value = str(getattr(msg, "channel_user_id", "") or "").strip()
        if value:
            return value
        if channel_type == "dingtalk":
            value = str(getattr(msg, "sender_staff_id", "") or "").strip()
            if value:
                return value
    return str(fallback or "").strip()
