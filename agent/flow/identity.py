# date: 2026-12-16 22:06
# author: cody
# description: 从对话上下文解析流程发起人、审批人的稳定身份

from __future__ import annotations

from typing import Any, Optional

CONSOLE_IDENTITY = "console:admin"
OWNER_CHANNELS = ("web", "terminal")


def _format(channel_type: str, sender_id: str) -> Optional[str]:
    channel = str(channel_type or "").strip()
    sender = str(sender_id or "").strip()
    if not channel or not sender or ":" in sender or any(c.isspace() for c in sender):
        return None
    return f"{channel}:{sender}"


def _sender_id(channel_type: str, access: Any, fallback: Any, msg: Any = None) -> str:
    from agent.channel_identity import channel_user_id

    if access is not None:
        value = str(getattr(access, "user_id", "") or "").strip()
        if value:
            return value
    return channel_user_id(None, channel_type, msg, str(fallback or ""))


def identity_from_context(context: Any) -> Optional[str]:
    """解析当前上下文的流程身份；解析不到返回 None。"""
    if context is None:
        return None
    get = context.get if hasattr(context, "get") else lambda k, d=None: None
    recorded = get("flow_identity")
    if recorded:
        return str(recorded)
    channel_type = str(get("channel_type") or "")
    if channel_type in OWNER_CHANNELS:
        return CONSOLE_IDENTITY
    if get("is_task") or get("is_scheduled_task"):
        # 任务内部调用流程只认创建时记录的原发起人身份，不重新按当前渠道猜测。
        return None
    msg = get("msg")
    access = get("access")
    if access is not None:
        access_channel = str(getattr(access, "channel_type", "") or channel_type)
        if access_channel in OWNER_CHANNELS:
            return CONSOLE_IDENTITY
        sender = _sender_id(access_channel, access, getattr(access, "sender_id", ""), msg)
        identity = _format(access_channel, sender)
        if identity:
            return identity
    if msg is not None:
        sender = getattr(msg, "other_user_id", None) or getattr(msg, "from_user_id", None)
        sender = _sender_id(channel_type, None, sender, msg)
        identity = _format(channel_type, sender)
        if identity:
            return identity
    if channel_type in OWNER_CHANNELS:
        return CONSOLE_IDENTITY
    return None


def identity_from_access(access: Any) -> Optional[str]:
    if access is None:
        return None
    channel_type = str(getattr(access, "channel_type", "") or "")
    if channel_type in OWNER_CHANNELS:
        return CONSOLE_IDENTITY
    return _format(channel_type, getattr(access, "user_id", "") or getattr(access, "sender_id", ""))


def parse_member(identity: Optional[str]):
    """把 channel:user_id 拆为 (channel, user_id)，非法时返回 None。"""
    value = str(identity or "").strip()
    if ":" not in value:
        return None
    channel, _, user_id = value.partition(":")
    if not channel or not user_id:
        return None
    return channel, user_id
