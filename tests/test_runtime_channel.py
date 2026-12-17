# date: 2026-12-16 22:06
# author: cody
# description: 测试系统提示词运行时渠道取当前会话而不是全局配置

from types import SimpleNamespace

from agent.protocol.agent import Agent


def test_runtime_info_uses_current_context_channel():
    agent = Agent.__new__(Agent)
    agent.runtime_info = {
        "channel": "wecom_bot",
        "workspace": "/tmp/ws",
    }
    agent._current_context = SimpleNamespace(get=lambda key, default=None: {
        "channel_type": "dingtalk",
    }.get(key, default))
    info = agent._runtime_info_for_prompt()
    assert info["channel"] == "dingtalk"
    # Original runtime_info not mutated for other sessions/agents
    assert agent.runtime_info["channel"] == "wecom_bot"


def test_runtime_info_ignores_task_channel():
    agent = Agent.__new__(Agent)
    agent.runtime_info = {"channel": "wecom_bot"}
    agent._current_context = SimpleNamespace(get=lambda key, default=None: {
        "channel_type": "task",
    }.get(key, default))
    info = agent._runtime_info_for_prompt()
    assert info["channel"] == "wecom_bot"
