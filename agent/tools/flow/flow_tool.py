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
        "- query：查询当前用户发起的流程任务及其最新状态；\n"
        "- withdraw：撤回自己待审批的申请，传 approval_id。\n"
        "流程任务由系统异步执行，状态会随时变化。不要凭对话历史推测任务状态；"
        "用户询问任务进展、结果，或你要提到其他任务是否还在运行时，必须先调用 query 查看最新状态。"
        "run 提交成功后由系统直接向用户反馈（快流程只发送任务结果，慢流程会先发送“已提交…任务 #编号”再发送结果），"
        "此时本轮不要输出任何内容，也不要再说“已提交查询”“正在执行”或重复结果；"
        "调用 run 前也不要先输出“好的”“我来查一下”之类的过渡语，直接调用工具。"
        "run 返回只代表本次提交，不代表其他任务仍在执行；没有 query 结果时不要主动列出其他任务。"
        "消息中的 [图片: 路径]、[文件: 路径] 或 URL 可作为 file 类型参数传入，多个附件使用数组。"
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
        from agent.flow.ack import is_chat_turn

        action = str(args.get("action") or "").strip().lower()
        agent = getattr(self, "context", None)
        context = getattr(agent, "_current_context", None)
        try:
            if action == "list":
                result = service.list_flows(agent, context=context)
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
                if outcome.get("action") == "executed" and is_chat_turn(context):
                    from agent.flow import ack as flow_ack

                    task = outcome.get("task") or {}
                    origin = task.get("origin") or {}
                    if (outcome.get("submit_ack") or flow_ack.ACK_FAST) == flow_ack.ACK_SLOW:
                        # slow: announce immediately (still state-checked and
                        # ordered with the result delivery).
                        flow_ack.ack_task_now(task, origin)
                    # The task reports its result (and, for slow flows, its
                    # notice) on its own; this turn says nothing itself.
                    context["flow_reply_suppressed"] = True
                    context["flow_ack_text"] = flow_ack.submitted_ack_text(task)
                    return ToolResult.success(
                        f"任务 #{task.get('id')} 已创建。系统会直接向用户反馈结果"
                        "（慢流程会先发送“已提交…任务 #编号”）。"
                        "本轮不要输出任何内容：不要回复已提交或任务编号，不要调用工具，也不要重复结果。"
                    )
                message = outcome.get("message") or "已提交"
                if outcome.get("action") == "executed":
                    message += "。其他流程任务状态请先用 query 查询，不要凭历史推测。"
                return ToolResult.success(message)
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
