# date: 2026-12-25 18:10
# author: cody
# description: 测试流程提交回执的配置驱动模式、状态保护与模型输出抑制

import json
from types import SimpleNamespace

import pytest

from agent.flow import ack as flow_ack
from agent.flow import config as fc
from agent.flow import service as flow_service
from agent.task import store as st
from agent.task.store import TaskStore


def _write_flow(root, name="quick", title="快速查询", submit=None):
    skill_dir = root / name
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: test flow\n---\nSOP", encoding="utf-8"
    )
    (skill_dir / "scripts" / "run.py").write_text("print('ok')\n", encoding="utf-8")
    flow = {
        "version": "1.0",
        "title": title,
        "description": "测试流程",
        "params": {"target": {"type": "string", "required": True}},
        "summary_fields": ["target"],
        "executor": {"script": "scripts/run.py", "timeout_seconds": 10},
        "permissions": {"allow": ["feishu:ou_user"], "approval": {"required": False}},
    }
    if submit is not None:
        flow["submit"] = submit
    (skill_dir / "flow.json").write_text(json.dumps(flow, ensure_ascii=False), encoding="utf-8")
    return skill_dir


class FakeManager:
    def __init__(self, entries):
        self.entries = entries

    def filter_skills(self):
        return self.entries

    def get_skill(self, name):
        for entry in self.entries:
            if entry.skill.name == name:
                return entry
        return None


@pytest.fixture
def store(tmp_path, monkeypatch):
    task_store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(st, "_store", task_store)
    monkeypatch.setattr(flow_service.st, "get_task_store", lambda: task_store)
    return task_store


@pytest.fixture
def skill_root(tmp_path):
    return tmp_path / "skills"


def _fake_agent(skill_root, name="quick", agent_id="agent1"):
    skill_dir = skill_root / name
    entry = SimpleNamespace(skill=SimpleNamespace(name=name, base_dir=str(skill_dir)))
    return SimpleNamespace(skill_manager=FakeManager([entry]), _current_agent_id=agent_id)


def _context(**extra):
    access = SimpleNamespace(channel_type="feishu", sender_id="ou_user")
    ctx = {"channel_type": "feishu", "receiver": "ou_user", "access": access, "msg": None}
    ctx.update(extra)
    return ctx


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def fake_send(origin, text):
        calls.append(text)
        return True

    monkeypatch.setattr("agent.task.origin.send_text_to_origin", fake_send)
    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    return calls


def _flow_task(store, store_origin=None):
    return store.create_flow_task(
        title="快速查询", agent_id="agent1", origin=store_origin or {},
        flow_id="quick", flow_version="1.0", initiator="feishu:ou_user",
        params_digest="digest-1", params_encrypted="ENC", params_summary=[],
    )


def test_submit_mode_config(skill_root):
    _write_flow(skill_root)
    assert fc.load_flow("quick", str(skill_root / "quick")).submit_mode == "fast"
    _write_flow(skill_root, name="slow", submit={"mode": "slow"})
    assert fc.load_flow("slow", str(skill_root / "slow")).submit_mode == "slow"
    _write_flow(skill_root, name="bad", submit={"mode": "instant"})
    with pytest.raises(fc.FlowConfigError):
        fc.load_flow("bad", str(skill_root / "bad"))


def test_is_chat_turn_excludes_background_contexts():
    assert flow_ack.is_chat_turn(_context()) is True
    assert flow_ack.is_chat_turn(None) is False
    assert flow_ack.is_chat_turn(_context(is_task=True)) is False
    assert flow_ack.is_chat_turn(_context(is_scheduled_task=True)) is False
    assert flow_ack.is_chat_turn(_context(task_source="task")) is False
    assert flow_ack.is_chat_turn(_context(is_delegated_task=True)) is False


def test_fast_flow_suppresses_reply_without_ack(store, skill_root, sent):
    from agent.tools.flow.flow_tool import FlowTool

    _write_flow(skill_root)
    ctx = _context()
    agent = _fake_agent(skill_root)
    agent._current_context = ctx
    tool = FlowTool()
    tool.context = agent

    res = tool.execute({"action": "run", "flow": "quick", "params": {"target": "a"}})

    assert res.status == "success"
    assert ctx.get("flow_reply_suppressed") is True
    assert ctx.get("flow_ack_text", "").startswith("已提交快速查询任务 #")
    assert sent == []


def test_slow_flow_sends_ack_on_submit(store, skill_root, sent):
    from agent.tools.flow.flow_tool import FlowTool

    _write_flow(skill_root, name="slow", title="慢流程", submit={"mode": "slow"})
    ctx = _context()
    agent = _fake_agent(skill_root, name="slow")
    agent._current_context = ctx
    tool = FlowTool()
    tool.context = agent

    res = tool.execute({"action": "run", "flow": "slow", "params": {"target": "a"}})

    assert res.status == "success"
    assert ctx.get("flow_reply_suppressed") is True
    assert len(sent) == 1 and sent[0].startswith("已提交慢流程任务 #")
    task = store.get_task(int(sent[0].rsplit("#", 1)[1]))
    assert task["ack_sent_at"] > 0


def test_scheduled_context_does_not_suppress_or_ack(store, skill_root, sent):
    from agent.tools.flow.flow_tool import FlowTool

    _write_flow(skill_root, submit={"mode": "slow"})
    ctx = _context(is_scheduled_task=True, flow_identity="feishu:ou_user")
    agent = _fake_agent(skill_root)
    agent._current_context = ctx
    tool = FlowTool()
    tool.context = agent

    res = tool.execute({"action": "run", "flow": "quick", "params": {"target": "a"}})

    assert res.status == "success"
    assert "flow_reply_suppressed" not in ctx
    assert sent == []


def test_ack_skips_finished_task_and_sends_once(store, sent):
    task = _flow_task(store)
    origin = {"channel_type": "feishu", "receiver": "ou_user"}

    assert flow_ack.ack_task_now(task, origin) is True
    assert flow_ack.ack_task_now(task, origin) is False
    assert len(sent) == 1

    finished = store.create_flow_task(
        title="已完成", agent_id="agent1", origin=origin,
        flow_id="quick", flow_version="1.0", initiator="feishu:ou_user",
        params_digest="digest-2", params_encrypted="ENC", params_summary=[],
    )
    store.update_task(finished["id"], status=st.DONE)
    before = len(sent)
    assert flow_ack.ack_task_now(finished, origin) is False
    assert len(sent) == before


def test_mark_task_ack_keeps_updated_at(store):
    task = _flow_task(store)
    before = task["updated_at"]
    assert store.mark_task_ack(task["id"]) is True
    after = store.get_task(task["id"])
    assert after["updated_at"] == before
    assert after["ack_sent_at"] > 0
    assert store.mark_task_ack(task["id"]) is False


def test_strip_suppressed_assistant_text_keeps_structure():
    from bridge.agent_bridge import _strip_suppressed_assistant_text

    messages = [
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "t"},
            {"type": "text", "text": "已提交"},
        ]},
        {"role": "assistant", "content": [{"type": "text", "text": "已提交"}]},
        {"role": "assistant", "content": [
            {"type": "text", "text": "好的"},
            {"type": "tool_use", "id": "1", "name": "flow", "input": {}},
        ]},
    ]
    cleaned = _strip_suppressed_assistant_text(messages, "已提交任务 #1")

    # A text-only reply becomes the submitted notice (keeps turn structure and extras).
    assert cleaned[0]["content"] == [
        {"type": "thinking", "thinking": "t"},
        {"type": "text", "text": "已提交任务 #1"},
    ]
    assert cleaned[1]["content"] == [{"type": "text", "text": "已提交任务 #1"}]
    # A tool call keeps the call and drops the model's preamble text.
    assert cleaned[2]["content"] == [{"type": "tool_use", "id": "1", "name": "flow", "input": {}}]
    # Live message dicts are never edited in place.
    assert messages[1]["content"] == [{"type": "text", "text": "已提交"}]


def test_event_handler_suppresses_final_response_events():
    from bridge.agent_event_handler import AgentEventHandler

    seen = []
    handler = AgentEventHandler(context={"flow_reply_suppressed": True}, original_callback=seen.append)

    handler.handle_event({"type": "message_update", "data": {"delta": "你好"}})
    handler.handle_event({"type": "message_end", "data": {"content": "你好", "tool_calls": [{"id": "1"}]}})
    handler.handle_event({"type": "agent_cancelled", "data": {"final_response": "你好"}})
    handler.handle_event({"type": "agent_end", "data": {"final_response": "你好", "cancelled": False}})

    assert seen[0]["data"]["delta"] == ""
    assert seen[1]["data"]["content"] == "" and seen[1]["data"]["tool_calls"] == [{"id": "1"}]
    assert seen[2]["data"]["final_response"] == "" and seen[2]["data"]["flow_suppressed"] is True
    assert seen[3]["data"]["final_response"] == "" and seen[3]["data"]["flow_suppressed"] is True
