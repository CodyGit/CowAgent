# date: 2026-12-16 22:06
# author: cody
# description: 写入会话记录前脱敏 flow 工具入参中的敏感参数字段

from __future__ import annotations

import copy
import json
import os
from typing import Any, Dict, Set

_FALLBACK_SENSITIVE = {"password", "secret", "token", "api_key", "private_key"}


def _sensitive_map() -> Dict[str, Set[str]]:
    mapping: Dict[str, Set[str]] = {}
    try:
        from agent.flow import protect
        from agent.flow.config import load_flow

        for root in protect._flow_roots():
            name = os.path.basename(root)
            try:
                flow = load_flow(name, root)
            except Exception:
                continue
            mapping[flow.skill_name] = {n for n, spec in flow.params.items() if spec.sensitive}
    except Exception:
        pass
    return mapping


def _redact_flow_input(raw: Any, mapping: Dict[str, Set[str]]) -> Any:
    if not isinstance(raw, dict):
        return raw
    flow_name = str(raw.get("flow") or raw.get("name") or "")
    params = raw.get("params")
    if not isinstance(params, dict):
        return raw
    sensitive = mapping.get(flow_name, set()) | _FALLBACK_SENSITIVE
    changed = False
    redacted = {}
    for key, value in params.items():
        if key in sensitive:
            redacted[key] = "***"
            changed = True
        else:
            redacted[key] = value
    if not changed:
        return raw
    out = dict(raw)
    out["params"] = redacted
    return out


def redact_flow_messages(messages: list, mapping: Dict[str, Set[str]] = None) -> list:
    """Return a copy of messages with sensitive flow tool arguments masked."""
    mapping = _sensitive_map() if mapping is None else mapping
    result = copy.deepcopy(messages)
    for message in result:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name") == "flow":
                    block["input"] = _redact_flow_input(block.get("input"), mapping)
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else call
                if fn.get("name") != "flow":
                    continue
                arguments = fn.get("arguments")
                if isinstance(arguments, str):
                    try:
                        parsed = json.loads(arguments)
                    except Exception:
                        continue
                    updated = _redact_flow_input(parsed, mapping)
                    if updated is not parsed:
                        fn["arguments"] = json.dumps(updated, ensure_ascii=False)
                elif isinstance(arguments, dict):
                    fn["arguments"] = _redact_flow_input(arguments, mapping)
    return result
