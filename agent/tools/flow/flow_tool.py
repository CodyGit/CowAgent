# date: 2026-12-16 22:06
# author: cody
# description: 提供给模型的统一流程工具，支持 list、run、query、withdraw

from __future__ import annotations

import json
from typing import Any, Dict

from agent.flow.identity import CONSOLE_IDENTITY, identity_from_context
from agent.tools.base_tool import BaseTool, ToolResult


class FlowTool(BaseTool):
    """数字员工使用受控流程的唯一入口。"""

    name: str = "flow"
    description: str = (
        "使用当前数字员工绑定的受控流程（SOP）。流程的权限校验、审批和脚本执行由系统完成，"
        "不要尝试直接执行流程目录下的脚本。\n"
        "- list：列出可用流程及参数定义；\n"
        "- run：提交流程执行，flow 为流程名称，params 为参数对象；\n"
        "- query：查询当前用户发起的流程任务；\n"
        "- withdraw：撤回自己待审批的申请，传 approval_id。"
    )
    params: dict = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "run", "query", "withdraw"],
                "description": "操作类型",
            },
            "flow": {
                "type": "string",
                "description": "run 时的流程名称",
            },
            "params": {
                "type": "object",
                "description": "run 时的参数对象，字段按 list 返回的定义填写",
            },
            "approval_id": {
                "type": "integer",
                "description": "withdraw 时的审批编号",
            },
        },
        "required": ["action"],
    }
    secret_params = ("params",)

    def __init__(self, config: dict = None):
        self.config = config or {}

    def execute(self, args: Dict[str, Any]) -> ToolResult:
        from agent.flow import service

        action = str(args.get("action") or "").strip().lower()
        agent = getattr(self, "context", None)
        context = getattr(agent, "_current_context", None)
        try:
            if action == "list":
                result = service.list_flows(agent)
                return ToolResult.success(json.dumps(result, ensure_ascii=False))
            if action == "run":
                flow_name = str(args.get("flow") or "").strip()
                if not flow_name:
                    return ToolResult.fail("Error: flow 参数必填")
                raw_params = args.get("params")
                if raw_params is None:
                    raw_params = {}
                outcome = service.run_flow(flow_name, raw_params, agent=agent, context=context)
                if not outcome.get("ok"):
                    return ToolResult.fail(f"Error: {outcome.get('error') or '流程执行失败'}")
                return ToolResult.success(outcome.get("message") or "已提交")
            if action == "query":
                identity = identity_from_context(context)
                include_all = identity == CONSOLE_IDENTITY
                rows = service.query_flows(identity, include_all=include_all)
                return ToolResult.success(json.dumps(rows, ensure_ascii=False))
            if action == "withdraw":
                aid = args.get("approval_id")
                if aid is None:
                    return ToolResult.fail("Error: approval_id 必填")
                identity = identity_from_context(context)
                service.withdraw_approval(int(aid), identity)
                return ToolResult.success(f"已撤回审批 #{int(aid)}")
            return ToolResult.fail(f"Error: 不支持的操作: {action}")
        except Exception as e:
            return ToolResult.fail(f"Error: {e}")
