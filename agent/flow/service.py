# date: 2026-12-16 22:06
# author: cody
# description: 流程编排服务：加载流程、权限判定、创建任务与审批、超时和版本作废

from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple

from agent.flow import config as fc
from agent.flow.crypto import FlowCryptoError, encrypt_params
from agent.flow.identity import CONSOLE_IDENTITY, identity_from_context
from agent.task import store as st
from common.log import logger


class FlowError(ValueError):
    pass


def _skill_manager(agent=None, agent_id: str = ""):
    manager = getattr(agent, "skill_manager", None) if agent is not None else None
    if manager is not None:
        return manager
    from agent.skills.manager import build_skill_manager

    return build_skill_manager(agent_id=agent_id or None)


def _check_version(manager, skill_name: str, flow: fc.Flow) -> None:
    """flow.json 版本与 skills_config 记录版本不一致时按配置错误处理。"""
    config = getattr(manager, "skills_config", None)
    if not isinstance(config, dict):
        return
    entry = config.get(skill_name)
    if not isinstance(entry, dict):
        return
    recorded = str(entry.get("version") or "").strip()
    if recorded and recorded != flow.version:
        raise fc.FlowConfigError(
            f"flow.json version {flow.version} 与 skills_config version {recorded} 不一致"
        )


def _bound_entries(manager) -> List[Any]:
    try:
        return manager.filter_skills()
    except Exception as e:
        logger.warning(f"[Flow] Could not read bound skills: {e}")
        return []


def is_group_context(context) -> bool:
    """判断当前对话上下文是否来自群聊。"""
    if context is None:
        return False
    try:
        if bool(context.get("isgroup", False)):
            return True
        access = context.get("access")
        if access is not None and bool(getattr(access, "is_group", False)):
            return True
    except Exception:
        return False
    return False


def list_flows(agent=None, context=None) -> Dict[str, List[Dict[str, Any]]]:
    """返回当前数字员工绑定且校验通过的流程，以及配置错误列表。"""
    manager = _skill_manager(agent)
    flows: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    in_group = is_group_context(context)
    for entry in _bound_entries(manager):
        skill = entry.skill
        base_dir = skill.base_dir
        if not fc.has_flow_file(base_dir):
            continue
        try:
            flow = fc.load_flow(skill.name, base_dir)
            _check_version(manager, skill.name, flow)
        except fc.FlowConfigError as e:
            errors.append({"flow": skill.name, "error": str(e)})
            continue
        if in_group and flow.permissions.private_only:
            continue
        flows.append(_flow_public(flow))
    return {"flows": flows, "errors": errors}


def _flow_public(flow: fc.Flow) -> Dict[str, Any]:
    params = {}
    for name, spec in flow.params.items():
        item = {
            "name": name,
            "type": spec.type,
            "required": spec.required,
            "label": spec.display_label(),
            "sensitive": spec.sensitive,
        }
        if spec.type == "enum":
            item["values"] = list(spec.values)
        if spec.type == "file":
            item["multiple"] = spec.multiple
        if spec.has_default:
            item["default"] = spec.default
        params[name] = item
    return {
        "name": flow.skill_name,
        "title": flow.title,
        "description": flow.description,
        "version": flow.version,
        "params": params,
        "summary_fields": list(flow.summary_fields),
        "submit_mode": flow.submit_mode,
    }


def _load_bound_flow(agent, flow_name: str) -> fc.Flow:
    manager = _skill_manager(agent)
    target = None
    for entry in _bound_entries(manager):
        if entry.skill.name == flow_name:
            target = entry
            break
    if target is None:
        raise FlowError(f"流程不存在或未绑定到当前数字员工: {flow_name}")
    try:
        flow = fc.load_flow(flow_name, target.skill.base_dir)
        _check_version(manager, flow_name, flow)
        return flow
    except fc.FlowConfigError as e:
        raise FlowError(f"流程配置错误: {e}") from e


def load_flow_for_agent(agent_id: str, flow_id: str) -> fc.Flow:
    manager = _skill_manager(agent_id=agent_id)
    target = None
    for entry in _bound_entries(manager):
        if entry.skill.name == flow_id:
            target = entry
            break
    if target is None:
        raise FlowError(f"流程不存在或未绑定到当前数字员工: {flow_id}")
    try:
        flow = fc.load_flow(flow_id, target.skill.base_dir)
        _check_version(manager, flow_id, flow)
        return flow
    except fc.FlowConfigError as e:
        raise FlowError(f"流程配置错误: {e}") from e


def evaluate_policy(flow: fc.Flow, identity: Optional[str]) -> Tuple[str, str]:
    """返回 (action, reason)，action 为 execute / approval / deny。"""
    if not identity:
        return "deny", "无法识别发起人身份"
    perms = flow.permissions
    if identity in perms.deny:
        return "deny", "你在该流程的拒绝名单中"
    if identity == CONSOLE_IDENTITY or identity in perms.admins:
        return "execute", ""
    if perms.allow is not None and identity not in perms.allow:
        return "deny", "你没有发起该流程的权限"
    if not perms.approval_required:
        return "execute", ""
    if not perms.approvers:
        return "deny", "流程未配置审批人，默认拒绝执行"
    return "approval", ""


def _summary_text(flow: fc.Flow, initiator: str, items: List[Dict[str, str]],
                  created_at: float = 0, expires_at: float = 0) -> str:
    lines = [f"发起人：{initiator}", f"流程：{flow.title}"]
    for item in items:
        lines.append(f"{item['label']}：{item['value']}")
    if created_at:
        lines.append(f"申请时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime(created_at))}")
    if expires_at:
        lines.append(f"截止时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime(expires_at))}")
    return "\n".join(lines)


def _base_origin(context) -> Dict[str, Any]:
    if context is None:
        return {}
    try:
        from agent.task.origin import origin_from_context

        origin = origin_from_context(context)
    except Exception:
        origin = {}
    return origin


def _resolve_attachments(flow: fc.Flow, params: Dict[str, Any], agent) -> List[str]:
    errors: List[str] = []
    workspace = ""
    if agent is not None:
        workspace = str(getattr(agent, "workspace_dir", "") or getattr(agent, "effective_cwd", lambda: "")() or "")
    for name, spec in flow.params.items():
        if spec.type != "file" or name not in params:
            continue
        values = params[name] if isinstance(params[name], list) else [params[name]]
        resolved = []
        for value in values:
            text = str(value).strip()
            if text.startswith(("http://", "https://")):
                resolved.append(text)
                continue
            path = os.path.expanduser(text)
            if not os.path.isabs(path) and workspace:
                path = os.path.join(workspace, path)
            path = os.path.realpath(path)
            if not os.path.exists(path):
                errors.append(f"附件不存在: {text}")
                continue
            resolved.append(path)
        params[name] = resolved if spec.multiple else (resolved[0] if resolved else "")
    return errors


def run_flow(flow_name: str, raw_params: Any, agent=None, context=None) -> Dict[str, Any]:
    flow = _load_bound_flow(agent, flow_name)
    if flow.permissions.private_only and is_group_context(context):
        return {"ok": False, "error": "该流程仅支持在私聊中使用，请在私聊中发起"}
    params, errors = flow.validate_params(raw_params)
    if not errors:
        errors = _resolve_attachments(flow, params, agent)
    if errors:
        return {"ok": False, "error": "参数校验失败：" + "；".join(errors)}
    identity = identity_from_context(context)
    action, reason = evaluate_policy(flow, identity)
    if action == "deny":
        return {"ok": False, "error": reason or "无权限执行该流程"}

    try:
        encrypted = encrypt_params(params)
    except FlowCryptoError as e:
        return {"ok": False, "error": str(e)}
    digest = fc.digest_params(flow.skill_name, identity, params)
    items = flow.summary_items(params)
    origin = _base_origin(context)
    origin["flow_identity"] = identity
    agent_id = str(getattr(agent, "_current_agent_id", "") or origin.get("agent_id") or "")
    parent_id = 0
    task_id = 0
    if context is not None:
        if context.get("is_task") and context.get("task_id"):
            parent_id = int(context.get("task_id") or 0)
        elif context.get("task_source") == "task" and context.get("task_id"):
            parent_id = int(context.get("task_id") or 0)

    if action == "execute":
        task = st.get_task_store().create_flow_task(
            title=flow.title,
            agent_id=agent_id,
            origin=origin,
            flow_id=flow.skill_name,
            flow_version=flow.version,
            initiator=identity,
            params_digest=digest,
            params_encrypted=encrypted,
            params_summary=items,
            status=st.QUEUED,
            parent_id=parent_id,
        )
        if task.get("deduped"):
            return {"ok": False, "error": f"已有相同任务 #{task['id']}（{task['status']}）正在处理，请勿重复发起",
                    "existing_task_id": task["id"], "status": task["status"]}
        from agent.task.runner import wake_runner

        wake_runner()
        return {"ok": True, "action": "executed", "task": task,
                "submit_ack": flow.submit_mode,
                "message": f"已创建任务 #{task['id']}，正在执行"}

    # 普通用户需要审批：任务先等待，审批通过后再入队执行。
    now = time.time()
    expires_at = now + flow.permissions.approval_timeout
    task = st.get_task_store().create_flow_task(
        title=flow.title,
        agent_id=agent_id,
        origin=origin,
        flow_id=flow.skill_name,
        flow_version=flow.version,
        initiator=identity,
        params_digest=digest,
        params_encrypted=encrypted,
        params_summary=items,
        status=st.WAITING,
        parent_id=parent_id,
    )
    if task.get("deduped"):
        return {"ok": False, "error": f"已有相同任务 #{task['id']}（{task['status']}）正在处理，请勿重复发起",
                "existing_task_id": task["id"], "status": task["status"]}
    task_id = int(task["id"])
    payload = {
        "flow_id": flow.skill_name,
        "flow_version": flow.version,
        "initiator": identity,
        "approvers": list(flow.permissions.approvers),
        "summary_fields": items,
        "deadline": expires_at,
        "agent_id": agent_id,
    }
    summary = _summary_text(flow, identity, items, now, expires_at)
    approval = st.get_task_store().create_approval(
        task_id=task_id,
        label=flow.title,
        summary=summary,
        agent_id=agent_id,
        session_id=task.get("session_id") or st.task_session_id(task_id),
        origin=origin,
        kind="flow",
        payload=payload,
        expires_at=expires_at,
    )
    if not approval.pop("is_new", True):
        # 理论上不会发生（任务刚创建），退回等待。
        pass
    try:
        from agent.flow.notify import notify_flow_approval

        notify_flow_approval(approval, task, flow)
    except Exception as e:
        logger.warning(f"[Flow] Approval notification failed: {e}")
    approver_names = "、".join(flow.permissions.approvers)
    return {
        "ok": True,
        "action": "approval",
        "task": task,
        "approval": approval,
        "message": f"已提交给审批人 {approver_names}，编号 #{approval['id']}",
    }


def query_flows(identity: Optional[str], include_all: bool = False, limit: int = 50) -> List[Dict[str, Any]]:
    if not include_all and not identity:
        return []
    rows = st.get_task_store().list_flow_tasks(
        initiator=None if include_all else identity, limit=limit,
    )
    result = []
    for task in rows:
        result.append({
            "task_id": task["id"],
            "flow_id": task.get("flow_id") or "",
            "title": task.get("title") or "",
            "status": task.get("status") or "",
            "error_kind": task.get("error_kind") or "",
            "created_at": task.get("created_at") or 0,
            "updated_at": task.get("updated_at") or 0,
            "finished_at": task.get("finished_at") or 0,
            "summary": task.get("result") or task.get("error") or "",
        })
    return result


def _approval_task(approval: dict) -> Optional[dict]:
    return st.get_task_store().get_task(int(approval.get("task_id") or 0))


def _notify_initiator(task: dict, text: str) -> None:
    try:
        from agent.flow.notify import notify_initiator

        notify_initiator(task, text)
    except Exception as e:
        logger.debug(f"[Flow] Initiator notice failed: {e}")


def withdraw_approval(approval_id: int, actor: Optional[str]) -> Dict[str, Any]:
    store = st.get_task_store()
    approval = store.get_approval(int(approval_id))
    if approval is None or approval.get("kind") != "flow":
        raise FlowError("审批单不存在")
    if approval.get("status") != st.PENDING:
        raise FlowError("审批已处理")
    payload = approval.get("payload") or {}
    if not actor or actor != payload.get("initiator"):
        raise FlowError("只有发起人可以撤回申请")
    if not store.decide_approval(int(approval_id), st.WITHDRAWN, via="withdraw", decided_by=actor):
        raise FlowError("审批已处理")
    task = _approval_task(approval)
    if task is not None:
        store.cancel_flow_task_state(task["id"], st.ERROR_FLOW_WITHDRAWN, error="发起人已撤回")
    try:
        from agent.flow.notify import notify_approvers_closed

        notify_approvers_closed(approval, "发起人已撤回申请，无需处理")
    except Exception:
        pass
    return {"ok": True, "approval": store.get_approval(int(approval_id))}


def decide_flow_approval(
    approval_id: int,
    decision: str,
    actor: Optional[str],
    note: str = "",
    via: str = "",
    choice: Any = None,
) -> Dict[str, Any]:
    store = st.get_task_store()
    approval = store.get_approval(int(approval_id))
    if approval is None or approval.get("kind") != "flow":
        raise FlowError("审批单不存在")
    if approval.get("status") != st.PENDING:
        raise FlowError("审批已经处理过了")
    if decision not in ("approve", "reject"):
        raise FlowError("无效的审批决定")
    payload = approval.get("payload") or {}
    initiator = str(payload.get("initiator") or "")
    if not actor:
        raise FlowError("无法识别审批人身份")
    if actor == initiator:
        raise FlowError("发起人不能审批自己的申请")
    task = _approval_task(approval)
    if task is None:
        raise FlowError("流程任务不存在")
    flow_id = str(payload.get("flow_id") or task.get("flow_id") or "")
    try:
        flow = load_flow_for_agent(str(task.get("agent_id") or ""), flow_id)
        approvers = flow.permissions.approvers
    except FlowError as e:
        raise FlowError(str(e)) from e
    if actor != CONSOLE_IDENTITY and actor not in approvers:
        raise FlowError("你不在当前流程的审批人列表中")

    status = st.APPROVED if decision == "approve" else st.REJECTED
    if not store.decide_approval(int(approval_id), status, note=note, via=via,
                                 choice=str(choice or ""), decided_by=actor):
        raise FlowError("审批已经处理过了")
    if decision == "approve":
        moved = store.update_task(task["id"], expect_status=[st.WAITING], status=st.QUEUED)
        if moved:
            from agent.task.runner import wake_runner

            wake_runner()
        _notify_initiator(task, f"审批 #{approval_id} 已通过，流程开始执行。")
    else:
        store.cancel_flow_task_state(task["id"], st.ERROR_FLOW_REJECTED,
                                     error=note or "审批已拒绝")
        _notify_initiator(task, f"审批 #{approval_id} 已拒绝" + (f"：{note}" if note else ""))
    return {"approval": store.get_approval(int(approval_id)), "task": store.get_task(task["id"])}


def timeout_scan(now: Optional[float] = None) -> int:
    store = st.get_task_store()
    due = store.list_due_flow_approvals(now)
    expired = 0
    for approval in due:
        aid = int(approval["id"])
        if not store.decide_approval(aid, st.EXPIRED, via="system", decided_by="system"):
            continue
        expired += 1
        task = _approval_task(approval)
        if task is not None:
            store.cancel_flow_task_state(task["id"], st.ERROR_FLOW_TIMEOUT, error="审批超时")
            _notify_initiator(task, f"审批 #{aid} 已超时，请重新发起流程。")
        try:
            from agent.flow.notify import notify_approvers_closed

            notify_approvers_closed(approval, f"审批 #{aid} 已超时")
        except Exception:
            pass
    return expired


def supersede_flow(flow_id: str, new_version: Optional[str], removed: bool = False,
                   notify: bool = True) -> int:
    """作废旧版本所有未完成的流程任务（含执行中）。"""
    store = st.get_task_store()
    tasks = store.list_flow_tasks(
        flow_id=flow_id,
        statuses=[st.QUEUED, st.RUNNING, st.WAITING, st.STOPPING],
        limit=1000,
    )
    changed = 0
    for task in tasks:
        old_version = str(task.get("run_skill_version") or task.get("flow_version") or "")
        if not removed and old_version == str(new_version or ""):
            continue
        if task["status"] == st.RUNNING:
            try:
                from agent.flow.executor import cancel_process

                cancel_process(task["id"])
            except Exception:
                pass
        store.cancel_flow_task_state(
            task["id"], st.ERROR_FLOW_SUPERSEDED,
            error="流程已下线" if removed else "流程已更新",
        )
        changed += 1
        if notify:
            text = "流程已下线，请重新发起流程。" if removed else "流程已更新，请重新发起流程。"
            _notify_initiator(task, text)
    return changed


def handle_skill_replaced(skill_name: str, agent_id: str = "", base_dir: Optional[str] = None) -> None:
    """在 skill 上传/覆盖后比较 flow.json 版本并作废旧任务。"""
    try:
        if not base_dir:
            manager = _skill_manager(agent_id=agent_id)
            entry = manager.get_skill(skill_name)
            if entry is not None:
                base_dir = entry.skill.base_dir
        if not base_dir:
            from common import state_dir

            candidate = os.path.join(str(state_dir.skills_dir()), skill_name)
            if os.path.isdir(candidate):
                base_dir = candidate
        if not base_dir or not fc.has_flow_file(base_dir):
            if st.get_task_store().list_flow_tasks(
                    flow_id=skill_name, statuses=[st.QUEUED, st.RUNNING, st.WAITING, st.STOPPING], limit=1):
                supersede_flow(skill_name, None, removed=True)
            return
        try:
            flow = fc.load_flow(skill_name, base_dir)
            try:
                manager = _skill_manager(agent_id=agent_id)
                entry = getattr(manager, "skills_config", {}).get(skill_name)
                if isinstance(entry, dict) and entry.get("version") != flow.version:
                    entry["version"] = flow.version
                    if hasattr(manager, "_save_skills_config"):
                        manager._save_skills_config()
            except Exception:
                pass
            supersede_flow(skill_name, flow.version)
        except fc.FlowConfigError as e:
            logger.warning(f"[Flow] Updated skill {skill_name} has invalid flow.json: {e}")
            supersede_flow(skill_name, None, removed=True)
    except Exception as e:
        logger.warning(f"[Flow] Version check after skill install failed for {skill_name}: {e}")


def cleanup_logs(now: Optional[float] = None, retention_days: Optional[int] = None) -> int:
    try:
        from common.state_dir import system_dir

        root = system_dir() / "task_logs"
        if not root.exists():
            return 0
        if retention_days is None:
            try:
                from config import conf

                retention_days = int(conf().get("flow_log_retention_days", 30))
            except Exception:
                retention_days = 30
        cutoff = (time.time() if now is None else float(now)) - max(0, int(retention_days)) * 86400
        removed = 0
        for entry in root.iterdir():
            try:
                if entry.is_dir() and entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        return removed
    except Exception as e:
        logger.debug(f"[Flow] Log cleanup failed: {e}")
        return 0
