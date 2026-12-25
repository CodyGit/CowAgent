# date: 2026-12-16 22:06
# author: cody
# description: 解析、校验数字员工流程 skill 的 flow.json 并定义参数校验工具

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

FLOW_FILE = "flow.json"
PARAM_TYPES = ("string", "number", "boolean", "enum", "file")
SCRIPT_SUFFIXES = (".py", ".sh")
#: How a submission is acknowledged in the chat (see ``Flow.submit_mode``).
#: ``fast`` sends only the result; ``slow`` sends a submitted notice then the result.
SUBMIT_MODES = ("fast", "slow")
_VERSION_RE = re.compile(r"^\d+\.\d+$")
_MEMBER_RE = re.compile(r"^[^\s:*?]+:[^\s:*?]+$")


class FlowConfigError(ValueError):
    """flow.json 不合法或无法加载。"""


@dataclass(frozen=True)
class ParamSpec:
    name: str
    type: str
    required: bool = False
    label: str = ""
    sensitive: bool = False
    values: Tuple[Any, ...] = ()
    default: Any = None
    has_default: bool = False
    multiple: bool = False

    def display_label(self) -> str:
        return self.label or self.name


@dataclass(frozen=True)
class FlowPermissions:
    #: None 表示 allow 字段未填写，除 deny 外均可发起。
    allow: Optional[Tuple[str, ...]] = None
    deny: Tuple[str, ...] = ()
    admins: Tuple[str, ...] = ()
    approvers: Tuple[str, ...] = ()
    approval_required: bool = True
    approval_mode: str = "any"
    approval_timeout: int = 1800
    #: 仅允许在私聊中发起，群聊中隐藏并拒绝。
    private_only: bool = False


@dataclass(frozen=True)
class Flow:
    skill_name: str
    base_dir: str
    version: str
    title: str
    description: str = ""
    params: Dict[str, ParamSpec] = field(default_factory=dict)
    summary_fields: Tuple[str, ...] = ()
    script: str = ""
    script_path: str = ""
    script_timeout: int = 60
    permissions: FlowPermissions = field(default_factory=FlowPermissions)
    #: ``fast``: the task's result/failure notice is the only message; no
    #: submitted notice is sent.
    #: ``slow``: acknowledge right on submission; the result follows later.
    submit_mode: str = "fast"

    def validate_params(self, raw: Any) -> Tuple[Dict[str, Any], List[str]]:
        """校验并规范化参数：补默认值、拒绝未知参数和类型不匹配。"""
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            return {}, ["参数必须是 JSON 对象"]
        errors: List[str] = []
        for key in raw:
            if key not in self.params:
                errors.append(f"未知参数: {key}")
        normalized: Dict[str, Any] = {}
        for name, spec in self.params.items():
            if name in raw and raw[name] is not None:
                value = raw[name]
                if spec.type == "file" and spec.multiple and isinstance(value, str):
                    value = [value]
                ok, reason = _check_value(spec, value)
                if not ok:
                    errors.append(f"参数 {name}（{spec.display_label()}）: {reason}")
                else:
                    normalized[name] = value
            elif spec.has_default:
                normalized[name] = spec.default
            elif spec.required:
                errors.append(f"缺少必填参数: {name}（{spec.display_label()}）")
        return normalized, errors

    def summary_items(self, params: Dict[str, Any]) -> List[Dict[str, str]]:
        items = []
        for name in self.summary_fields:
            spec = self.params.get(name)
            if spec is None or spec.sensitive:
                continue
            if name not in params:
                continue
            if spec.type == "file":
                value = _file_display(params[name])
            else:
                value = _stringify(params[name])
            items.append({"label": spec.display_label(), "value": value})
        return items

    def sensitive_values(self, params: Dict[str, Any]) -> List[str]:
        values = []
        for name, spec in self.params.items():
            if spec.sensitive and name in params:
                value = _stringify(params[name])
                if value:
                    values.append(value)
        return values


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return str(value)


def _file_display(value: Any) -> str:
    values = value if isinstance(value, list) else [value]
    names = []
    for item in values:
        text = str(item or "").strip()
        if text.startswith("http://") or text.startswith("https://"):
            from urllib.parse import unquote, urlparse

            name = unquote(urlparse(text).path.rsplit("/", 1)[-1]) or text
        else:
            name = os.path.basename(text.rstrip("/\\")) or text
        if name:
            names.append(name)
    return "、".join(names) if names else "-"


def _check_value(spec: ParamSpec, value: Any) -> Tuple[bool, str]:
    if spec.type == "file":
        if spec.multiple:
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list):
                return False, "应为文件路径数组"
            if any(not isinstance(item, str) or not item.strip() for item in value):
                return False, "文件路径必须是非空字符串"
            return True, ""
        if not isinstance(value, str) or not value.strip():
            return False, "应为文件路径字符串"
        return True, ""
    if spec.type == "string":
        if not isinstance(value, str):
            return False, "应为字符串"
        return True, ""
    if spec.type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, "应为数字"
        return True, ""
    if spec.type == "boolean":
        if not isinstance(value, bool):
            return False, "应为布尔值"
        return True, ""
    if spec.type == "enum":
        if value not in spec.values:
            return False, f"取值必须是 {list(spec.values)} 之一"
        return True, ""
    return False, "不支持的参数类型"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _members(value: Any, field_name: str) -> Tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise FlowConfigError(f"{field_name} 必须是字符串数组")
    members: List[str] = []
    for item in value:
        if not isinstance(item, str) or not _MEMBER_RE.match(item.strip()):
            raise FlowConfigError(f"{field_name} 中的成员格式必须是 channel:user_id: {item!r}")
        member = item.strip()
        if member not in members:
            members.append(member)
    return tuple(members)


def _parse_params(raw: Any) -> Dict[str, ParamSpec]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise FlowConfigError("params 必须是对象")
    params: Dict[str, ParamSpec] = {}
    for name, spec_raw in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise FlowConfigError("参数名必须是非空字符串")
        if not isinstance(spec_raw, dict):
            raise FlowConfigError(f"参数 {name} 的定义必须是对象")
        ptype = spec_raw.get("type")
        if ptype == "attachment":
            ptype = "file"
        if ptype not in PARAM_TYPES:
            raise FlowConfigError(f"参数 {name} 的类型不支持: {ptype!r}")
        required = spec_raw.get("required", False)
        if not isinstance(required, bool):
            raise FlowConfigError(f"参数 {name} 的 required 必须是布尔值")
        sensitive = spec_raw.get("sensitive", False)
        if not isinstance(sensitive, bool):
            raise FlowConfigError(f"参数 {name} 的 sensitive 必须是布尔值")
        label = spec_raw.get("label", "")
        if label is not None and not isinstance(label, str):
            raise FlowConfigError(f"参数 {name} 的 label 必须是字符串")
        values: Tuple[Any, ...] = ()
        if ptype == "enum":
            raw_values = spec_raw.get("values")
            if not isinstance(raw_values, list) or not raw_values:
                raise FlowConfigError(f"enum 参数 {name} 必须配置非空的 values")
            values = tuple(raw_values)
        multiple = spec_raw.get("multiple", False)
        if not isinstance(multiple, bool):
            raise FlowConfigError(f"参数 {name} 的 multiple 必须是布尔值")
        if multiple and ptype != "file":
            raise FlowConfigError(f"只有 file 参数 {name} 可以配置 multiple")
        spec = ParamSpec(
            name=name,
            type=ptype,
            required=required,
            label=label or name,
            sensitive=sensitive,
            values=values,
            multiple=multiple,
        )
        if "default" in spec_raw:
            default = spec_raw["default"]
            copy = ParamSpec(
                name=name, type=ptype, required=required, label=label or name,
                sensitive=sensitive, values=values, default=default, has_default=True,
                multiple=multiple,
            )
            ok, reason = _check_value(copy, default)
            if not ok:
                raise FlowConfigError(f"参数 {name} 的默认值不合法: {reason}")
            spec = copy
        params[name] = spec
    return params


def _parse_summary_fields(raw: Any, params: Dict[str, ParamSpec]) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise FlowConfigError("summary_fields 必须是字符串数组")
    fields: List[str] = []
    for name in raw:
        if not isinstance(name, str) or name not in params:
            raise FlowConfigError(f"summary_fields 引用了不存在的参数: {name!r}")
        if params[name].sensitive:
            raise FlowConfigError(f"summary_fields 不能引用敏感参数: {name}")
        if name not in fields:
            fields.append(name)
    return tuple(fields)


def _parse_permissions(raw: Any) -> FlowPermissions:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise FlowConfigError("permissions 必须是对象")
    allow = None
    if "allow" in raw:
        allow = _members(raw.get("allow"), "permissions.allow")
    deny = _members(raw.get("deny"), "permissions.deny")
    admins = _members(raw.get("admins"), "permissions.admins")
    approvers = _members(raw.get("approvers"), "permissions.approvers") if "approvers" in raw else admins
    approval_raw = raw.get("approval", {})
    if approval_raw is None:
        approval_raw = {}
    if not isinstance(approval_raw, dict):
        raise FlowConfigError("permissions.approval 必须是对象")
    required = approval_raw.get("required", True)
    if not isinstance(required, bool):
        raise FlowConfigError("permissions.approval.required 必须是布尔值")
    mode = approval_raw.get("mode", "any")
    if mode != "any":
        raise FlowConfigError("MVP 审批模式只支持 any")
    timeout = approval_raw.get("timeout_seconds", 1800)
    if not _is_int(timeout) or timeout <= 0:
        raise FlowConfigError("permissions.approval.timeout_seconds 必须是正整数")
    private_only = raw.get("private_only", False)
    if not isinstance(private_only, bool):
        raise FlowConfigError("permissions.private_only 必须是布尔值")
    return FlowPermissions(
        allow=allow,
        deny=deny,
        admins=admins,
        approvers=approvers,
        approval_required=required,
        approval_mode=mode,
        approval_timeout=timeout,
        private_only=private_only,
    )


def _parse_submit(raw: Any) -> str:
    if raw is None:
        return "fast"
    if not isinstance(raw, dict):
        raise FlowConfigError("submit 必须是对象")
    mode = raw.get("mode", "fast")
    if mode not in SUBMIT_MODES:
        raise FlowConfigError(f"submit.mode 只能是 {list(SUBMIT_MODES)} 之一")
    return mode


def _parse_script(raw: Any, base_dir: str) -> Tuple[str, str, int]:
    if not isinstance(raw, dict):
        raise FlowConfigError("executor 必须是对象")
    script = raw.get("script")
    if not isinstance(script, str) or not script.strip():
        raise FlowConfigError("executor.script 必须是非空字符串")
    script = script.strip()
    if os.path.isabs(script):
        raise FlowConfigError("executor.script 必须是 skill 目录内的相对路径")
    base_real = os.path.realpath(base_dir)
    full_path = os.path.realpath(os.path.join(base_real, script))
    try:
        inside = os.path.commonpath([base_real, full_path]) == base_real
    except ValueError:
        inside = False
    if not inside:
        raise FlowConfigError("executor.script 必须位于 skill 目录内")
    if not os.path.isfile(full_path):
        raise FlowConfigError(f"入口脚本不存在: {script}")
    if not full_path.lower().endswith(SCRIPT_SUFFIXES):
        raise FlowConfigError("入口脚本只支持 .py 或 .sh")
    timeout = raw.get("timeout_seconds", 60)
    if not _is_int(timeout) or timeout <= 0:
        raise FlowConfigError("executor.timeout_seconds 必须是正整数")
    return script, full_path, timeout


def load_flow(skill_name: str, base_dir: str) -> Flow:
    """从 skill 根目录读取并校验 flow.json。"""
    path = os.path.join(base_dir, FLOW_FILE)
    if not os.path.exists(path):
        raise FlowConfigError("缺少 flow.json")
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
    except Exception as e:
        raise FlowConfigError(f"flow.json 解析失败: {e}") from e
    if not isinstance(raw, dict):
        raise FlowConfigError("flow.json 必须是对象")

    version = raw.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version.strip()):
        raise FlowConfigError("version 必须是两段式版本号，例如 1.0")
    version = version.strip()

    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise FlowConfigError("title 必须是非空字符串")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise FlowConfigError("description 必须是字符串")

    params = _parse_params(raw.get("params"))
    summary_fields = _parse_summary_fields(raw.get("summary_fields"), params)
    script, script_path, script_timeout = _parse_script(raw.get("executor"), base_dir)
    permissions = _parse_permissions(raw.get("permissions"))
    submit_mode = _parse_submit(raw.get("submit"))

    return Flow(
        skill_name=skill_name,
        base_dir=os.path.realpath(base_dir),
        version=version,
        title=title.strip(),
        description=description,
        params=params,
        summary_fields=summary_fields,
        script=script,
        script_path=script_path,
        script_timeout=script_timeout,
        permissions=permissions,
        submit_mode=submit_mode,
    )


def has_flow_file(base_dir: str) -> bool:
    return os.path.isfile(os.path.join(base_dir, FLOW_FILE))


def digest_params(flow_id: str, initiator: str, params: Dict[str, Any]) -> str:
    payload = {
        "flow": flow_id,
        "initiator": initiator,
        "params": params,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
