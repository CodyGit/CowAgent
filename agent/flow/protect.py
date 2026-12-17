# date: 2026-12-16 22:06
# author: cody
# description: 流程受保护路径检查，阻止模型工具直接读写或执行流程脚本和权限配置

from __future__ import annotations

import os
import re
from typing import Iterable, List, Tuple

from common.utils import expand_path

DENIED_FLOW_MESSAGE = (
    "Error: 该路径属于受保护流程，请使用 flow 工具调用流程，不能直接访问脚本或 flow.json。"
)


def _flow_roots() -> List[Tuple[str, str]]:
    """返回所有流程 skill 根目录及受保护路径列表。"""
    roots: List[str] = []
    candidates = []
    try:
        from common import state_dir

        candidates.append(str(state_dir.skills_dir()))
    except Exception:
        pass
    for base in candidates:
        if not base or not os.path.isdir(base):
            continue
        try:
            for entry in os.scandir(base):
                if entry.is_dir() and os.path.isfile(os.path.join(entry.path, "flow.json")):
                    roots.append(os.path.realpath(entry.path))
        except OSError:
            continue
    return roots


def protected_paths() -> List[str]:
    paths: List[str] = []
    for root in _flow_roots():
        paths.append(os.path.join(root, "flow.json"))
        paths.append(os.path.join(root, "scripts"))
    return paths


def is_protected_path(path: str, cwd: str = "") -> bool:
    if not path:
        return False
    raw = expand_path(str(path))
    if not os.path.isabs(raw) and cwd:
        raw = os.path.join(cwd, raw)
    target = os.path.realpath(raw)
    for protected in protected_paths():
        real = os.path.realpath(protected)
        if target == real or target.startswith(real + os.sep):
            return True
    return False


_TOKEN_RE = re.compile(r'"([^"]+)"|\'([^\']+)\'|([^\s;&|<>()]+)')


def _tokens(command: str) -> Iterable[str]:
    for m in _TOKEN_RE.finditer(command or ""):
        value = m.group(1) or m.group(2) or m.group(3) or ""
        value = value.strip("\"'`,")
        if value:
            yield value


def is_protected_command(command: str, cwd: str = "") -> bool:
    for token in _tokens(command):
        candidate = token
        if "=" in candidate and not os.path.exists(candidate):
            candidate = candidate.split("=", 1)[1]
        if not candidate:
            continue
        if os.path.basename(candidate) == "flow.json":
            for root in _flow_roots():
                if is_protected_path(os.path.join(root, "flow.json")):
                    # flow.json 只有在指向流程目录时才算命中。
                    raw = expand_path(candidate)
                    if not os.path.isabs(raw) and cwd:
                        raw = os.path.join(cwd, raw)
                    if os.path.realpath(raw) == os.path.realpath(os.path.join(root, "flow.json")):
                        return True
            continue
        for protected in protected_paths():
            real = os.path.realpath(protected)
            if real in candidate:
                return True
        if is_protected_path(candidate, cwd):
            return True
    return False
