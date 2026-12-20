# date: 2026-12-20 23:45
# author: cody
# description: 验证渠道消息的发送者昵称会写入 Agent 系统提示词的用户身份部分

from types import SimpleNamespace

from agent.protocol.agent import Agent
from bridge.agent_bridge import AgentBridge
from bridge.context import Context, ContextType


def _agent(tmp_path):
    return Agent(system_prompt="base", workspace_dir=str(tmp_path), enable_skills=False)


def test_single_chat_sender_nickname_in_system_prompt(tmp_path):
    agent = _agent(tmp_path)
    agent._current_context = {
        "isgroup": False,
        "msg": SimpleNamespace(
            from_user_id="staff-1",
            actual_user_id="staff-1",
            from_user_nickname="小明",
            actual_user_nickname="小明",
            sender_nickname="小明",
        ),
    }
    prompt = agent.get_full_system_prompt()
    assert "小明" in prompt
    assert "staff-1" in prompt


def test_group_chat_actual_sender_nickname_in_system_prompt(tmp_path):
    agent = _agent(tmp_path)
    agent._current_context = {
        "isgroup": True,
        "msg": SimpleNamespace(
            from_user_id="cid-group",
            actual_user_id="staff-2",
            from_user_nickname="群名",
            actual_user_nickname="小红",
            sender_nickname="小红",
        ),
    }
    prompt = agent.get_full_system_prompt()
    assert "小红" in prompt
    assert "staff-2" in prompt


def test_no_sender_nickname_still_reports_user_id(tmp_path):
    agent = _agent(tmp_path)
    agent._current_context = {
        "isgroup": False,
        "msg": SimpleNamespace(
            from_user_id="staff-3",
            actual_user_id="staff-3",
            from_user_nickname="",
            actual_user_nickname="",
            sender_nickname="",
        ),
    }
    prompt = agent.get_full_system_prompt()
    assert "## 👤 当前发言人" in prompt
    assert "staff-3" in prompt


def test_no_sender_identity_adds_no_identity_section(tmp_path):
    agent = _agent(tmp_path)
    agent._current_context = {
        "isgroup": False,
        "msg": SimpleNamespace(
            from_user_id="",
            actual_user_id="",
            from_user_nickname="",
            actual_user_nickname="",
            sender_nickname="",
        ),
    }
    prompt = agent.get_full_system_prompt()
    assert "## 👤 当前发言人" not in prompt


def _group_context(name="小红", sender="staff-2", **extra):
    return {
        "isgroup": True,
        "msg": SimpleNamespace(
            from_user_id="cid-group",
            actual_user_id=sender,
            from_user_nickname="群名",
            actual_user_nickname=name,
            sender_nickname=name,
        ),
        **extra,
    }


def test_group_query_is_prefixed_with_speaker_nickname():
    ctx = _group_context()
    assert AgentBridge._attribute_query("大家好", ctx) == "[小红(staff-2)] 大家好"


def test_group_query_falls_back_to_sender_id_when_nickname_missing():
    ctx = _group_context(name="火", sender="staff-9")
    ctx["msg"].actual_user_nickname = ""
    ctx["msg"].sender_nickname = ""
    assert AgentBridge._attribute_query("大家好", ctx) == "[staff-9] 大家好"


def test_single_chat_query_is_not_prefixed():
    ctx = {
        "isgroup": False,
        "msg": SimpleNamespace(
            from_user_id="staff-1",
            actual_user_id="staff-1",
            from_user_nickname="小明",
            actual_user_nickname="小明",
            sender_nickname="小明",
        ),
    }
    assert AgentBridge._attribute_query("大家好", ctx) == "大家好"


def test_scheduled_group_query_is_not_prefixed():
    ctx = _group_context(is_scheduled_task=True)
    assert AgentBridge._attribute_query("任务结果", ctx) == "任务结果"


def test_group_query_is_not_prefixed_twice():
    ctx = _group_context()
    assert AgentBridge._attribute_query("[小红(staff-2)] 大家好", ctx) == "[小红(staff-2)] 大家好"


def test_context_object_is_supported(tmp_path):
    """Channel messages arrive as bridge Context objects, not plain dicts."""
    msg = SimpleNamespace(
        from_user_id="staff-1",
        actual_user_id="staff-1",
        from_user_nickname="小明",
        actual_user_nickname="小明",
        sender_nickname="小明",
    )
    context = Context(ContextType.TEXT, "大家好", {"msg": msg, "isgroup": False})
    agent = _agent(tmp_path)
    agent._current_context = context
    prompt = agent.get_full_system_prompt()
    assert "小明" in prompt
    assert "staff-1" in prompt

    group_context = Context(ContextType.TEXT, "大家好", {
        "msg": SimpleNamespace(
            from_user_id="cid-group",
            actual_user_id="staff-2",
            from_user_nickname="群名",
            actual_user_nickname="小红",
            sender_nickname="小红",
        ),
        "isgroup": True,
    })
    assert AgentBridge._attribute_query("大家好", group_context) == \
        "[小红(staff-2)] 大家好"
