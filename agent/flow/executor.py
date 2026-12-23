# date: 2026-12-16 22:06
# author: cody
# description: 流程入口脚本执行器：stdin 传参、超时/取消终止、脱敏日志落盘

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from agent.flow import config as fc
from agent.flow.crypto import FlowCryptoError, decrypt_params
from agent.flow.identity import parse_member
from agent.task import store as st
from common.log import logger

MAX_LOG_BYTES = 5 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
_processes: Dict[int, subprocess.Popen] = {}
_cancelled: set = set()
_lock = threading.Lock()


def cancel_process(task_id: int) -> bool:
    with _lock:
        _cancelled.add(int(task_id))
        proc = _processes.get(int(task_id))
    if proc is None:
        return False
    try:
        _terminate(proc)
        return True
    except Exception as e:
        logger.warning(f"[Flow] Could not terminate process of task #{task_id}: {e}")
        return False


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.terminate()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=1.5)
        return
    except Exception:
        pass
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _decode_output(raw: bytes) -> str:
    data = raw or b""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        import locale
        for encoding in (locale.getpreferredencoding(False), "gbk", "latin-1"):
            try:
                return data.decode(encoding)
            except Exception:
                continue
        return data.decode("utf-8", errors="replace")


def _mask(text: str, secrets: List[str]) -> str:
    masked = text or ""
    for secret in secrets:
        if secret:
            masked = masked.replace(secret, "***")
    return masked


def _clip(text: str, limit: int = MAX_LOG_BYTES) -> str:
    raw = (text or "").encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text or ""
    clipped = raw[:limit].decode("utf-8", errors="ignore")
    return clipped + "\n...[日志超出上限，已截断]"


def _interpreter(script_path: str) -> List[str]:
    lower = script_path.lower()
    if lower.endswith(".py"):
        return [sys.executable, script_path]
    if lower.endswith(".sh"):
        return ["sh", script_path]
    raise ValueError("入口脚本只支持 .py 或 .sh")


def _latest_approver(task_id: int) -> str:
    try:
        approvals = st.get_task_store().list_approvals(task_id=task_id, limit=50)
    except Exception:
        return ""
    for approval in reversed(approvals):
        if approval.get("kind") == "flow" and approval.get("status") == st.APPROVED:
            return str(approval.get("decided_by") or "")
    return ""


def run_flow_task(task_id: int) -> Dict[str, Any]:
    """Execute one flow task's script and return an outcome dict."""
    store = st.get_task_store()
    task = store.get_task(task_id)
    run = store.get_flow_run(task_id)
    if task is None or run is None:
        return {"status": "failed", "error": "流程任务记录不存在"}
    if task.get("status") == st.STOPPING or task_id in _cancelled:
        store.clear_flow_params(task_id)
        return {"status": "cancelled", "error": "任务已取消"}

    flow_id = str(run.get("flow_id") or task.get("flow_id") or "")
    try:
        flow = _load_flow(task, flow_id)
        params = decrypt_params(run.get("params_encrypted") or "")
    except (FlowCryptoError, Exception) as e:
        error = f"流程配置或参数不可用: {e}"
        store.update_flow_run(task_id, error=error, finished_at=time.time())
        store.clear_flow_params(task_id)
        return {"status": "failed", "error": error}

    from common.state_dir import system_dir

    log_dir = system_dir(ensure=True) / "task_logs" / str(task_id)
    os.makedirs(log_dir, exist_ok=True)
    output_dir = system_dir(ensure=True) / "flow_outputs" / str(task_id)
    os.makedirs(output_dir, exist_ok=True)
    stdout_path = os.path.join(str(log_dir), "stdout.log")
    stderr_path = os.path.join(str(log_dir), "stderr.log")
    started = time.time()
    store.update_flow_run(task_id, log_dir=str(log_dir), started_at=started)

    approver = _latest_approver(task_id)
    payload_approvers = []
    try:
        approvals = store.list_approvals(task_id=task_id, limit=20)
        for ap in approvals:
            if ap.get("kind") == "flow":
                payload_approvers = (ap.get("payload") or {}).get("approvers") or []
                break
    except Exception:
        pass
    stdin_payload = {
        "params": params,
        "context": {
            "task_id": int(task_id),
            "flow_id": flow_id,
            "skill_version": flow.version,
            "initiator": run.get("initiator") or "",
            "approver": approver,
            "approvers": list(payload_approvers or []),
            "output_dir": str(output_dir),
            "workspace": _agent_workspace(str(task.get("agent_id") or "")),
        },
    }
    secrets = flow.sensitive_values(params)
    env = os.environ.copy()
    # Keep Python scripts' stdout/stderr UTF-8 so Chinese output survives on Windows.
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    proc = None
    stdout_text = ""
    stderr_text = ""
    timed_out = False
    cancelled = False
    try:
        proc = subprocess.Popen(
            _interpreter(flow.script_path),
            cwd=flow.base_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            **kwargs,
        )
        with _lock:
            _processes[int(task_id)] = proc
        try:
            out_bytes, err_bytes = proc.communicate(
                input=json.dumps(stdin_payload, ensure_ascii=False).encode("utf-8"),
                timeout=flow.script_timeout,
            )
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate(proc)
            try:
                out_bytes, err_bytes = proc.communicate(timeout=2)
            except Exception:
                out_bytes, err_bytes = b"", b""
        stdout_text = _decode_output(out_bytes or b"")
        stderr_text = _decode_output(err_bytes or b"")
    except Exception as e:
        stderr_text = str(e)
        exit_code = -1
    finally:
        with _lock:
            _processes.pop(int(task_id), None)
            was_cancelled = int(task_id) in _cancelled
            _cancelled.discard(int(task_id))
    if proc is not None:
        exit_code = proc.returncode if proc.returncode is not None else -1
    else:
        exit_code = -1
    current = store.get_task(task_id) or {}
    cancelled = was_cancelled or timed_out is False and current.get("status") == st.STOPPING and exit_code != 0
    if current.get("status") == st.STOPPING:
        cancelled = True

    masked_out = _clip(_mask(stdout_text, secrets))
    masked_err = _clip(_mask(stderr_text, secrets))
    result_text = ""
    attachments: List[Dict[str, Any]] = []
    manifest_error = ""
    structured = None
    if exit_code == 0 and not timed_out and not cancelled:
        try:
            structured = _structured_result(stdout_text, str(output_dir), secrets)
        except Exception as e:
            manifest_error = str(e)
        else:
            if structured is not None:
                result_text, attachments = structured
            else:
                result_text = masked_out
    try:
        with open(stdout_path, "w", encoding="utf-8") as f:
            f.write(masked_out)
        with open(stderr_path, "w", encoding="utf-8") as f:
            f.write(masked_err)
    except Exception as e:
        logger.warning(f"[Flow] Could not write log files for task #{task_id}: {e}")

    finished = time.time()
    flow_error = "执行超时" if timed_out else ("已取消" if cancelled else manifest_error)
    store.update_flow_run(
        task_id,
        exit_code=int(exit_code),
        error=flow_error,
        attachments=attachments,
        finished_at=finished,
    )
    store.clear_flow_params(task_id)

    if cancelled:
        return {"status": "cancelled", "error": "任务已取消", "exit_code": exit_code,
                "log_dir": str(log_dir)}
    if timed_out:
        return {"status": "failed", "error": f"执行超时（超过 {flow.script_timeout} 秒）",
                "error_kind": st.ERROR_FLOW_EXEC_TIMEOUT, "exit_code": exit_code,
                "log_dir": str(log_dir)}
    if exit_code != 0:
        detail = masked_err.strip() or masked_out.strip()
        if len(detail) > 400:
            detail = detail[:400].rstrip() + "…"
        error = f"脚本执行失败（退出码 {exit_code}）" + (f"：{detail}" if detail else "")
        return {"status": "failed", "error": error, "exit_code": exit_code,
                "log_dir": str(log_dir)}
    if manifest_error:
        return {"status": "failed", "error": f"流程结果格式错误：{manifest_error}",
                "exit_code": exit_code, "log_dir": str(log_dir)}
    result = _mask(result_text, secrets).strip()
    if len(result) > 4000:
        result = result[:4000].rstrip() + "…"
    return {"status": "done", "result": result or "流程执行完成",
            "attachments": attachments, "exit_code": exit_code, "log_dir": str(log_dir)}


def _structured_result(stdout_text: str, output_dir: str, secrets: List[str]):
    stripped = (stdout_text or "").strip()
    if not stripped.startswith("{"):
        return None
    try:
        data = json.loads(stripped)
    except Exception:
        return None
    if not isinstance(data, dict) or not any(k in data for k in ("text", "attachments", "files")):
        return None
    text = str(data.get("text") or "")
    raw = data.get("attachments", data.get("files", []))
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raw = [raw]
    attachments = []
    for item in raw:
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            raise ValueError("附件项必须是对象")
        path = str(item.get("path") or "").strip()
        if not path:
            raise ValueError("附件缺少 path")
        if not os.path.isabs(path):
            path = os.path.join(output_dir, path)
        real = os.path.realpath(path)
        if not os.path.isfile(real):
            raise ValueError(f"附件不存在: {path}")
        if os.path.getsize(real) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"附件超过大小限制: {path}")
        atype = str(item.get("type") or "").strip().lower()
        if atype not in ("image", "file"):
            atype = "image" if real.lower().endswith(_IMAGE_EXTS) else "file"
        name = str(item.get("name") or os.path.basename(real))
        attachments.append({
            "path": real,
            "type": atype,
            "name": _mask(name, secrets) or os.path.basename(real),
        })
    return _mask(text, secrets), attachments


def _load_flow(task: dict, flow_id: str) -> fc.Flow:
    from agent.flow.service import load_flow_for_agent

    return load_flow_for_agent(str(task.get("agent_id") or ""), flow_id)


def _agent_workspace(agent_id: str) -> str:
    """当前智能体的文件工作空间（``<state root>/workspace``），流程脚本用它保存数据与日志。"""
    try:
        from agent.registry import get_agent_registry

        profile = get_agent_registry().get(agent_id or None, require_enabled=False)
        base = str(getattr(profile, "workspace", "") or "").strip()
        if base:
            return os.path.join(os.path.expanduser(base), "workspace")
    except Exception:
        pass
    return ""
