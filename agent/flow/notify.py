# date: 2026-12-16 22:06
# author: cody
# description: 流程审批通知：向审批人私聊发送卡片或文字，失败只记录不影响审批单

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from agent.flow.identity import parse_member
from common.log import logger


def _target_origin(approval: dict, identity: str) -> Optional[Dict[str, Any]]:
    parsed = parse_member(identity)
    if parsed is None:
        return None
    channel, user_id = parsed
    if channel in ("console", "terminal", "web"):
        return None
    origin = approval.get("origin") or {}
    instance_id = origin.get("instance_id") if origin.get("channel_type") == channel else ""
    target = {
        "channel_type": channel,
        "receiver": user_id,
        "is_group": False,
        "session_id": user_id,
        "instance_id": instance_id or "",
        "agent_id": origin.get("agent_id") or "",
    }
    if channel == "dingtalk":
        target["dingtalk_sender_staff_id"] = user_id
    return target


def _fallback_text(approval: dict, task: Optional[dict]) -> str:
    aid = approval.get("id")
    label = approval.get("label") or ""
    summary = approval.get("summary") or ""
    from agent.task.notify import chat_details

    details = chat_details(summary)
    return (f"【待审批 #{aid}】{label}\n{details}\n\n"
            f"回复「同意 #{aid}」或「拒绝 #{aid} 原因」")


def notify_flow_approval(approval: dict, task: Optional[dict], flow) -> None:
    origin = approval.get("origin") or {}
    approvers = list(flow.permissions.approvers)
    for identity in approvers:
        target = _target_origin(approval, identity)
        if target is None:
            continue
        carded = False
        try:
            from agent.tools.scheduler.integration import _resolve_delivery_channel

            channel = _resolve_delivery_channel(
                target["channel_type"], target.get("instance_id") or "", target.get("receiver") or ""
            )
            sender = getattr(channel, "send_approval_card", None)
            if sender:
                carded = bool(sender(approval, task or {}, target))
        except Exception as e:
            logger.warning(f"[Flow] Approval card to {identity} failed: {e}")
        if carded:
            continue
        try:
            from agent.task.origin import send_text_to_origin

            send_text_to_origin(target, _fallback_text(approval, task))
        except Exception as e:
            logger.warning(f"[Flow] Approval notice to {identity} failed: {e}")


def notify_approvers_closed(approval: dict, text: str) -> None:
    payload = approval.get("payload") or {}
    approvers = payload.get("approvers") or []
    for identity in approvers:
        target = _target_origin(approval, str(identity))
        if target is None:
            continue
        try:
            from agent.task.origin import send_text_to_origin

            send_text_to_origin(target, f"【审批 #{approval.get('id')}】{text}")
        except Exception as e:
            logger.debug(f"[Flow] Closed notice to {identity} failed: {e}")


def notify_initiator(task: dict, text: str) -> None:
    origin = task.get("origin") or {}
    if not origin or origin.get("channel_type") in ("", "task"):
        return
    try:
        from agent.task.origin import is_deliverable, send_text_to_origin

        if is_deliverable(origin):
            send_text_to_origin(origin, f"【任务 #{task.get('id')}】{text}")
    except Exception as e:
        logger.debug(f"[Flow] Initiator notice for #{task.get('id')} failed: {e}")
