# date: 2026-12-25 18:07
# author: cody
# description: 流程任务在聊天中提交后的回执控制，按 submit.mode 区分快/慢流程并保证回执与结果顺序

"""Acknowledgement for a flow task submitted from a chat turn.

The flow's ``submit.mode`` decides how the submission is announced:

- ``fast`` (default): no submitted notice. The task runs and reports its
  result/failure through the runner, which is the only message the user gets.
- ``slow``: the notice "已提交{流程标题}任务 #编号" is sent right when the tool
  submits the task, then the result follows when it finishes.

The notice is sent only while the task is still active (a task that already
finished is left to its result notice), is claimed once via
``tasks.ack_sent_at``, and is sent under a per-conversation ``delivery_lock``
shared with the runner's result/failure delivery, so a notice can never
overtake the result or follow it.
"""

from __future__ import annotations

import threading
import weakref
from typing import Any, Dict, Optional

from agent.task import store as st
from common.log import logger

ACK_FAST = "fast"
ACK_SLOW = "slow"

_ACTIVE_STATUSES = st.ACTIVE_STATUSES

# One lock per conversation (channel/instance/receiver/session), not one
# global lock: a slow send in one conversation must not hold up the others.
# Weak references let idle conversations' locks be collected.
_delivery_locks: "weakref.WeakValueDictionary[str, threading.RLock]" = weakref.WeakValueDictionary()
_delivery_locks_guard = threading.Lock()


def _origin_key(origin: Optional[dict]) -> str:
    origin = origin or {}
    return "|".join(str(origin.get(k) or "") for k in (
        "channel_type", "instance_id", "receiver", "session_id",
    ))


def delivery_lock(origin: Optional[dict] = None) -> threading.RLock:
    """The lock guarding message order in ``origin``'s conversation."""
    key = _origin_key(origin)
    with _delivery_locks_guard:
        lock = _delivery_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _delivery_locks[key] = lock
        return lock


def is_chat_turn(context) -> bool:
    """Whether this flow run is submitted straight by a user chat turn (not
    inside a background task/scheduled run/delegated task, whose own reply is
    still handled by its runner)."""
    if context is None:
        return False
    if context.get("is_task") or context.get("is_scheduled_task") or context.get("task_source") == "task":
        return False
    if context.get("is_delegated_task"):
        return False
    return True


def submitted_ack_text(task: dict) -> str:
    title = str(task.get("title") or "").strip()
    return f"已提交{title}任务 #{task.get('id')}"


def ack_task_now(task: dict, origin: Optional[dict] = None) -> bool:
    """Submit-time notice for a slow flow. Returns True when it was sent.

    Runs under the conversation's ``delivery_lock`` so the state check, the
    claim and the send stay atomic with the runner's result/failure delivery.
    """
    task = task or {}
    task_id = task.get("id")
    if not task_id:
        return False
    origin = origin if origin is not None else (task.get("origin") or {})
    try:
        from agent.task.origin import is_deliverable, send_text_to_origin

        store = st.get_task_store()
        with delivery_lock(origin):
            latest = store.get_task(int(task_id))
            if not latest or latest.get("ack_sent_at"):
                return False
            if latest.get("status") not in _ACTIVE_STATUSES:
                # Finished/failed/cancelled: its result or failure notice owns
                # the message (sent or about to be); never add an ack after it.
                return False
            if not is_deliverable(origin):
                return False
            if not send_text_to_origin(origin, submitted_ack_text(latest)):
                return False
            store.mark_task_ack(int(task_id))
            return True
    except Exception as e:
        logger.warning(f"[Flow] Submitted ack for task #{task_id} failed: {e}")
        return False
