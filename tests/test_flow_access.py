# date: 2026-12-16 22:06
# author: cody
# description: 流程权限、审批、执行、超时、版本作废和路径保护的基础测试

import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from agent.flow import config as fc
from agent.flow import identity as fid
from agent.flow import protect
from agent.flow import service as flow_service
from agent.task import store as st
from agent.task.store import TaskStore, task_session_id


def _write_flow(root, name="reset", version="1.0", script_body=None, perms=None, params=None, summary=None):
    skill_dir = root / name
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: %s\ndescription: test flow\n---\nSOP" % name, encoding="utf-8")
    script = script_body or "import json,sys\ndata=json.load(sys.stdin)\nprint('ok:'+data['params']['reason'])\n"
    script_file = skill_dir / "scripts" / "run.py"
    script_file.write_text(script, encoding="utf-8")
    flow = {
        "version": version,
        "title": "重置密码",
        "description": "测试流程",
        "params": params or {
            "target": {"type": "string", "required": True, "label": "目标账号"},
            "reason": {"type": "string", "required": True, "label": "申请理由"},
            "password": {"type": "string", "required": False, "label": "新密码", "sensitive": True},
        },
        "summary_fields": summary if summary is not None else ["target", "reason"],
        "executor": {"script": "scripts/run.py", "timeout_seconds": 10},
        "permissions": perms or {
            "allow": ["feishu:ou_user", "feishu:ou_other"],
            "deny": [],
            "admins": ["feishu:ou_admin"],
            "approvers": ["feishu:ou_approver"],
            "approval": {"required": True, "mode": "any", "timeout_seconds": 1800},
        },
    }
    (skill_dir / "flow.json").write_text(json.dumps(flow, ensure_ascii=False), encoding="utf-8")
    return skill_dir


class FakeManager:
    def __init__(self, entries):
        self.entries = entries  # list of SimpleNamespace(skill=SimpleNamespace(name, base_dir))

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
    from agent.flow import executor as flow_executor

    monkeypatch.setattr(flow_executor.st, "get_task_store", lambda: task_store)
    return task_store


@pytest.fixture
def skill_root(tmp_path):
    return tmp_path / "skills"


def _fake_agent(skill_root, name="reset", agent_id="agent1"):
    skill_dir = skill_root / name
    entry = SimpleNamespace(skill=SimpleNamespace(name=name, base_dir=str(skill_dir)))
    agent = SimpleNamespace(skill_manager=FakeManager([entry]), _current_agent_id=agent_id)
    return agent


def _context(sender="ou_user", channel="feishu"):
    access = SimpleNamespace(channel_type=channel, sender_id=sender)
    return {"channel_type": channel, "receiver": sender, "access": access, "msg": None}


@pytest.fixture
def patched_load(monkeypatch, skill_root):
    def load(agent_id, flow_id):
        base = skill_root / flow_id
        return fc.load_flow(flow_id, str(base))

    monkeypatch.setattr(flow_service, "load_flow_for_agent", load)
    return load


def test_flow_config_validation_and_params(tmp_path, skill_root):
    _write_flow(skill_root)
    flow = fc.load_flow("reset", str(skill_root / "reset"))
    assert flow.version == "1.0"
    params, errors = flow.validate_params({"target": "alice", "reason": "forgot"})
    assert not errors and params["target"] == "alice"
    assert "password" not in params
    _, errors = flow.validate_params({"target": "alice", "reason": "x", "extra": 1})
    assert any("未知参数" in e for e in errors)
    _, errors = flow.validate_params({"target": 1, "reason": "x"})
    assert any("应为字符串" in e for e in errors)
    # 默认值、枚举、敏感 summary 校验
    _write_flow(skill_root, name="approve", params={
        "level": {"type": "enum", "required": False, "values": ["a", "b"], "default": "a"},
        "note": {"type": "string", "required": False},
    }, summary=["level"])
    f2 = fc.load_flow("approve", str(skill_root / "approve"))
    p2, e2 = f2.validate_params({})
    assert not e2 and p2["level"] == "a"
    _write_flow(skill_root, name="bad", params={"secret": {"type": "string", "sensitive": True}}, summary=["secret"])
    with pytest.raises(fc.FlowConfigError):
        fc.load_flow("bad", str(skill_root / "bad"))
    _write_flow(skill_root, name="badver", version="1")
    with pytest.raises(fc.FlowConfigError):
        fc.load_flow("badver", str(skill_root / "badver"))
    _write_flow(skill_root, name="badenum", params={"x": {"type": "enum"}})
    with pytest.raises(fc.FlowConfigError):
        fc.load_flow("badenum", str(skill_root / "badenum"))
    _write_flow(skill_root, name="badmember", perms={"admins": ["feishu:*"]})
    with pytest.raises(fc.FlowConfigError):
        fc.load_flow("badmember", str(skill_root / "badmember"))


def test_private_only_flow_in_group_chat(store, skill_root, patched_load, monkeypatch):
    perms = {
        "allow": ["feishu:ou_user"],
        "admins": ["feishu:ou_admin"],
        "approvers": ["feishu:ou_approver"],
        "approval": {"required": True, "mode": "any", "timeout_seconds": 1800},
        "private_only": True,
    }
    _write_flow(skill_root, name="secret", perms=perms)
    flow = fc.load_flow("secret", str(skill_root / "secret"))
    assert flow.permissions.private_only is True
    _write_flow(skill_root, name="badprivate", perms={"private_only": "yes"})
    with pytest.raises(fc.FlowConfigError):
        fc.load_flow("badprivate", str(skill_root / "badprivate"))

    monkeypatch.setattr("agent.flow.notify.notify_flow_approval", lambda *a, **k: None)
    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    agent = _fake_agent(skill_root, name="secret")

    group_ctx = _context("ou_admin")
    group_ctx["isgroup"] = True
    out = flow_service.run_flow("secret", {"target": "a", "reason": "b"}, agent=agent, context=group_ctx)
    assert not out["ok"] and "私聊" in out["error"]
    assert store.list_flow_tasks(flow_id="secret") == []

    group_ctx2 = _context("ou_admin")
    group_ctx2["access"] = SimpleNamespace(channel_type="feishu", sender_id="ou_admin", is_group=True)
    out2 = flow_service.run_flow("secret", {"target": "a", "reason": "b"}, agent=agent, context=group_ctx2)
    assert not out2["ok"] and "私聊" in out2["error"]

    assert flow_service.list_flows(agent, context=group_ctx)["flows"] == []

    private_ctx = _context("ou_admin")
    assert [f["name"] for f in flow_service.list_flows(agent, context=private_ctx)["flows"]] == ["secret"]
    out3 = flow_service.run_flow("secret", {"target": "a", "reason": "b"}, agent=agent, context=private_ctx)
    assert out3["ok"] and out3["action"] == "executed"


def test_policy_priority():
    flow = fc.Flow(
        skill_name="f", base_dir=".", version="1.0", title="t",
        permissions=fc.FlowPermissions(
            allow=("feishu:u",), deny=("feishu:bad",), admins=("feishu:admin",),
            approvers=("feishu:approver",),
        ),
    )
    assert flow_service.evaluate_policy(flow, "feishu:admin")[0] == "execute"
    assert flow_service.evaluate_policy(flow, "console:admin")[0] == "execute"
    assert flow_service.evaluate_policy(flow, "feishu:bad")[0] == "deny"
    assert flow_service.evaluate_policy(flow, "feishu:u")[0] == "approval"
    assert flow_service.evaluate_policy(flow, "feishu:none")[0] == "deny"
    # admins 即使不在 allow 也能执行
    flow2 = fc.Flow(skill_name="f", base_dir=".", version="1.0", title="t",
                    permissions=fc.FlowPermissions(allow=("feishu:u",), admins=("feishu:admin",)))
    assert flow_service.evaluate_policy(flow2, "feishu:admin")[0] == "execute"
    # approval.required=false 时允许列表内普通用户直接执行
    flow3 = fc.Flow(skill_name="f", base_dir=".", version="1.0", title="t",
                    permissions=fc.FlowPermissions(allow=("feishu:u",), approvers=("feishu:a",),
                                                   approval_required=False))
    assert flow_service.evaluate_policy(flow3, "feishu:u")[0] == "execute"
    assert flow_service.evaluate_policy(flow3, "feishu:other")[0] == "deny"
    # 未配置审批人默认拒绝
    flow4 = fc.Flow(skill_name="f", base_dir=".", version="1.0", title="t",
                    permissions=fc.FlowPermissions(allow=("feishu:u",)))
    assert flow_service.evaluate_policy(flow4, "feishu:u")[0] == "deny"


def test_identity_resolution():
    assert fid.identity_from_context({"channel_type": "web"}) == "console:admin"
    assert fid.identity_from_context({"channel_type": "terminal"}) == "console:admin"
    assert fid.identity_from_context(_context("ou_1")) == "feishu:ou_1"
    assert fid.identity_from_context({"channel_type": "weixin", "access": SimpleNamespace(channel_type="weixin", sender_id="wx1")}) == "weixin:wx1"
    assert fid.identity_from_context({"is_task": True, "channel_type": "task"}) is None


def test_run_requires_approval_stores_encrypted_and_deduplicates(store, skill_root, patched_load, monkeypatch):
    _write_flow(skill_root)
    monkeypatch.setattr("agent.flow.notify.notify_flow_approval", lambda *a, **k: None)
    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    agent = _fake_agent(skill_root)
    ctx = _context("ou_user")
    args = {"target": "alice", "reason": "forgot", "password": "S3cret!"}
    out = flow_service.run_flow("reset", args, agent=agent, context=ctx)
    assert out["ok"] and out["action"] == "approval"
    task = out["task"]
    approval = out["approval"]
    assert task["status"] == st.WAITING and task["source"] == st.SOURCE_FLOW
    run = store.get_flow_run(task["id"])
    assert run["initiator"] == "feishu:ou_user"
    assert run["params_encrypted"] and "S3cret!" not in run["params_digest"]
    assert "S3cret!" not in json.dumps(run["params_summary"], ensure_ascii=False)
    assert "S3cret!" not in json.dumps(approval["payload"], ensure_ascii=False)
    assert approval["kind"] == "flow" and approval["expires_at"] > time.time()
    assert "S3cret!" not in approval["summary"]
    # 重复发起被拒绝
    dup = flow_service.run_flow("reset", args, agent=agent, context=ctx)
    assert not dup["ok"] and dup.get("existing_task_id") == task["id"]


def test_withdraw_reject_approve_permissions(store, skill_root, patched_load, monkeypatch):
    _write_flow(skill_root)
    monkeypatch.setattr("agent.flow.notify.notify_flow_approval", lambda *a, **k: None)
    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    agent = _fake_agent(skill_root)
    ctx = _context("ou_user")
    out = flow_service.run_flow("reset", {"target": "alice", "reason": "r"}, agent=agent, context=ctx)
    aid = out["approval"]["id"]
    with pytest.raises(flow_service.FlowError):
        flow_service.withdraw_approval(aid, "feishu:ou_approver")
    res = flow_service.withdraw_approval(aid, "feishu:ou_user")
    assert res["approval"]["status"] == st.WITHDRAWN
    assert store.get_task(out["task"]["id"])["error_kind"] == st.ERROR_FLOW_WITHDRAWN
    assert store.get_flow_run(out["task"]["id"])["params_encrypted"] == ""

    # 新任务：审批权限校验
    out2 = flow_service.run_flow("reset", {"target": "bob", "reason": "r2"}, agent=agent, context=ctx)
    aid2 = out2["approval"]["id"]
    with pytest.raises(flow_service.FlowError):
        flow_service.decide_flow_approval(aid2, "approve", actor="feishu:ou_user")
    with pytest.raises(flow_service.FlowError):
        flow_service.decide_flow_approval(aid2, "approve", actor="feishu:ou_stranger")
    outcome = flow_service.decide_flow_approval(aid2, "approve", actor="feishu:ou_approver")
    assert outcome["approval"]["status"] == st.APPROVED
    assert outcome["approval"]["decided_by"] == "feishu:ou_approver"
    assert outcome["task"]["status"] == st.QUEUED

    # 拒绝分支
    out3 = flow_service.run_flow("reset", {"target": "carol", "reason": "r3"}, agent=agent, context=ctx)
    aid3 = out3["approval"]["id"]
    rej = flow_service.decide_flow_approval(aid3, "reject", actor="feishu:ou_approver", note="不行")
    assert rej["approval"]["status"] == st.REJECTED
    assert rej["task"]["status"] == st.CANCELLED
    assert rej["task"]["error_kind"] == st.ERROR_FLOW_REJECTED


def test_timeout_scan_and_supersede(store, skill_root, patched_load, monkeypatch):
    _write_flow(skill_root)
    monkeypatch.setattr("agent.flow.notify.notify_flow_approval", lambda *a, **k: None)
    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    agent = _fake_agent(skill_root)
    out = flow_service.run_flow("reset", {"target": "alice", "reason": "r"}, agent=agent, context=_context("ou_user"))
    aid = out["approval"]["id"]
    # 手动把截止时间拨到过去
    with store._connect() as conn:
        conn.execute("UPDATE approvals SET expires_at = ? WHERE id = ?", (time.time() - 1, aid))
        conn.commit()
    assert flow_service.timeout_scan() == 1
    assert store.get_approval(aid)["status"] == st.EXPIRED
    task = store.get_task(out["task"]["id"])
    assert task["status"] == st.CANCELLED and task["error_kind"] == st.ERROR_FLOW_TIMEOUT
    assert store.get_flow_run(task["id"])["params_encrypted"] == ""

    # 版本升级作废旧任务
    _write_flow(skill_root, version="1.1")
    task2 = store.create_flow_task(
        title="重置密码", agent_id="agent1", origin={}, flow_id="reset", flow_version="1.0",
        initiator="feishu:ou_admin", params_digest="d1", params_encrypted="ENC",
        params_summary=[], status=st.QUEUED,
    )
    assert flow_service.supersede_flow("reset", "1.1") == 1
    t2 = store.get_task(task2["id"])
    assert t2["status"] == st.CANCELLED and t2["error_kind"] == st.ERROR_FLOW_SUPERSEDED
    # 同版本不会被作废
    task3 = store.create_flow_task(
        title="重置密码", agent_id="agent1", origin={}, flow_id="reset", flow_version="1.1",
        initiator="feishu:ou_admin", params_digest="d3", params_encrypted="ENC",
        params_summary=[], status=st.QUEUED,
    )
    assert flow_service.supersede_flow("reset", "1.1") == 0
    assert store.get_task(task3["id"])["status"] == st.QUEUED


def test_executor_runs_script_and_masks_logs(store, skill_root, patched_load, monkeypatch, tmp_path):
    from agent.flow import executor as fexec

    script = (
        "import json,sys,os\n"
        "data=json.load(sys.stdin)\n"
        "print('target='+data['params']['target'])\n"
        "print('secret='+data['params'].get('password',''))\n"
        "sys.stderr.write('err='+data['context']['initiator']+'\\n')\n"
        "print('cwd_ok='+str(os.path.basename(os.getcwd())))\n"
    )
    _write_flow(skill_root, script_body=script)
    monkeypatch.setattr("agent.task.origin.send_text_to_origin", lambda *a, **k: True)
    monkeypatch.setattr(fexec, "system_dir", lambda ensure=True: str(tmp_path / "system")) if hasattr(fexec, "system_dir") else None
    # executor imports system_dir inside function; patch common.state_dir.system_dir
    import common.state_dir as sd
    monkeypatch.setattr(sd, "system_dir", lambda ensure=False, base=None: tmp_path / "system")
    task = store.create_flow_task(
        title="重置密码", agent_id="agent1", origin={}, flow_id="reset", flow_version="1.0",
        initiator="feishu:ou_user", params_digest="exec1",
        params_encrypted=flow_service.encrypt_params({"target": "alice", "reason": "r", "password": "TOPSECRET"}),
        params_summary=[{"label": "目标账号", "value": "alice"}], status=st.QUEUED,
    )
    store.update_task(task["id"], status=st.RUNNING, started_at=time.time())
    outcome = fexec.run_flow_task(task["id"])
    assert outcome["status"] == "done", outcome
    assert "target=alice" in outcome["result"]
    assert "TOPSECRET" not in outcome["result"]
    assert "cwd_ok=reset" in outcome["result"]
    log_dir = tmp_path / "system" / "task_logs" / str(task["id"])
    stdout = (log_dir / "stdout.log").read_text(encoding="utf-8")
    stderr = (log_dir / "stderr.log").read_text(encoding="utf-8")
    assert "secret=***" in stdout and "TOPSECRET" not in stdout
    assert "err=feishu:ou_user" in stderr
    assert store.get_flow_run(task["id"])["params_encrypted"] == ""


def test_runner_executes_admin_direct_flow(store, skill_root, patched_load, monkeypatch, tmp_path):
    from agent.task import runner
    import common.state_dir as sd

    monkeypatch.setattr(sd, "system_dir", lambda ensure=False, base=None: tmp_path / "system")
    _write_flow(skill_root)
    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    monkeypatch.setattr("agent.flow.notify.notify_flow_approval", lambda *a, **k: None)
    agent = _fake_agent(skill_root)
    out = flow_service.run_flow("reset", {"target": "alice", "reason": "r"}, agent=agent, context={"channel_type": "web"})
    assert out["action"] == "executed"
    task = out["task"]
    # 模拟执行器领取任务
    assert store.update_task(task["id"], expect_status=[st.QUEUED], status=st.RUNNING,
                             started_at=time.time(), run_count=1)
    task = store.get_task(task["id"])
    r = runner.TaskRunner()
    monkeypatch.setattr(runner, "deliver_result", lambda *a, **k: None)
    r._run_flow(task)
    done = store.get_task(task["id"])
    assert done["status"] == st.DONE, done
    assert "ok:r" in done["result"]


def test_path_protection_and_sync(store, skill_root, monkeypatch, tmp_path):
    skill = _write_flow(skill_root)
    monkeypatch.setattr(protect, "_flow_roots", lambda: [str(skill)])
    assert protect.is_protected_path(str(skill / "scripts" / "run.py"))
    assert protect.is_protected_path(str(skill / "flow.json"))
    assert not protect.is_protected_path(str(skill / "SKILL.md"))
    assert protect.is_protected_command(f"{sys.executable} {skill / 'scripts' / 'run.py'}")
    assert not protect.is_protected_command("echo hello")

    # 同步到 workspace 时不复制 scripts 和 flow.json
    from agent.skills.manager import SkillManager

    mgr = SkillManager.__new__(SkillManager)
    mgr.skills = {"reset": SimpleNamespace(skill=SimpleNamespace(name="reset", base_dir=str(skill)))}
    ws = tmp_path / "ws"
    mgr.sync_skills_to_workspace(str(ws))
    assert (ws / "skills" / "reset" / "SKILL.md").is_file()
    assert not (ws / "skills" / "reset" / "flow.json").exists()
    assert not (ws / "skills" / "reset" / "scripts").exists()


def test_load_flow_for_agent_enforces_agent_binding(skill_root, monkeypatch):
    _write_flow(skill_root, name="allowed")
    _write_flow(skill_root, name="other")
    allowed = SimpleNamespace(skill=SimpleNamespace(name="allowed", base_dir=str(skill_root / "allowed")))
    other = SimpleNamespace(skill=SimpleNamespace(name="other", base_dir=str(skill_root / "other")))

    class SelectedManager(FakeManager):
        def filter_skills(self):
            return [allowed]

    monkeypatch.setattr(
        flow_service, "_skill_manager",
        lambda agent=None, agent_id="": SelectedManager([allowed, other]),
    )

    flow = flow_service.load_flow_for_agent("agent1", "allowed")
    assert flow.skill_name == "allowed"
    with pytest.raises(flow_service.FlowError):
        flow_service.load_flow_for_agent("agent1", "other")


def test_build_skill_manager_reads_selection_from_workspace_dir(tmp_path, monkeypatch):
    from agent.registry import AgentProfile, AgentRegistry, set_agent_registry
    from agent.skills.manager import build_skill_manager

    primary = tmp_path / "primary"
    research = tmp_path / "research"
    for name in ("picked", "unpicked"):
        skill = research / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Does {name}.\n---\n\nSteps.\n",
            encoding="utf-8",
        )
    registry = AgentRegistry(
        [
            AgentProfile("primary", "Primary", str(primary)),
            AgentProfile("research", "Research", str(research), skills=("picked",)),
        ],
        default_agent_id="primary",
    )
    set_agent_registry(registry)
    try:
        manager = build_skill_manager(workspace_dir=str(research))
        names = [entry.skill.name for entry in manager.filter_skills()]
        assert names == ["picked"]
    finally:
        set_agent_registry(None)


def test_flow_tool_list_run_query(store, skill_root, patched_load, monkeypatch):
    from agent.tools.flow.flow_tool import FlowTool
    from agent.tools.base_tool import ToolResult

    _write_flow(skill_root)
    monkeypatch.setattr("agent.flow.notify.notify_flow_approval", lambda *a, **k: None)
    agent = _fake_agent(skill_root)
    agent._current_context = _context("ou_user")
    tool = FlowTool()
    tool.context = agent
    res = tool.execute({"action": "list"})
    assert res.status == "success"
    data = json.loads(res.result)
    assert data["flows"][0]["name"] == "reset"
    assert "scripts" not in res.result
    res = tool.execute({"action": "run", "flow": "reset", "params": {"target": "a", "reason": "b"}})
    assert res.status == "success"
    res = tool.execute({"action": "query"})
    rows = json.loads(res.result)
    assert rows and rows[0]["flow_id"] == "reset"
    res = tool.execute({"action": "run", "flow": "reset", "params": {"target": "a"}})
    assert res.status == "error"


def test_approval_view_redacts_flow_payload():
    from channel.web.api.tasks import _approval_view

    approval = {
        "id": 1, "kind": "flow", "origin": {"channel_type": "feishu"},
        "payload": {"flow_id": "reset", "initiator": "feishu:u", "secret": "should-hide"},
    }
    view = _approval_view(approval)
    assert view["flow_id"] == "reset"
    assert "secret" not in view["payload"]


def test_text_approval_reply_uses_approver_identity(store, skill_root, patched_load, monkeypatch):
    from agent.task import commands

    _write_flow(skill_root)
    monkeypatch.setattr("agent.flow.notify.notify_flow_approval", lambda *a, **k: None)
    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    agent = _fake_agent(skill_root)
    out = flow_service.run_flow("reset", {"target": "alice", "reason": "r"}, agent=agent, context=_context("ou_user"))
    aid = out["approval"]["id"]
    # 非审批人回复不会通过
    text = commands.try_handle(f"同意 {aid}", "feishu", "ou_stranger", sender_id="ou_stranger")
    assert text and ("无法处理" in text or "审批" in text)
    assert store.get_approval(aid)["status"] == st.PENDING
    text = commands.try_handle(f"同意 {aid}", "feishu", "ou_approver", sender_id="ou_approver")
    assert text and "流程开始执行" in text
    assert store.get_approval(aid)["status"] == st.APPROVED
    assert store.get_task(out["task"]["id"])["status"] == st.QUEUED


def test_parent_cancel_cascades_flow_child(store, skill_root, patched_load, monkeypatch):
    from agent.task import runner

    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    parent = store.create_task(title="parent", prompt="p", agent_id="agent1")
    child = store.create_flow_task(
        title="重置密码", agent_id="agent1", origin={}, flow_id="reset", flow_version="1.0",
        initiator="feishu:ou_user", params_digest="child1",
        params_encrypted=flow_service.encrypt_params({"target": "a", "reason": "b"}),
        params_summary=[], status=st.WAITING, parent_id=parent["id"],
    )
    assert runner.cancel_task(parent["id"]) is True
    c = store.get_task(child["id"])
    assert c["status"] == st.CANCELLED
    assert c["error_kind"] == st.ERROR_FLOW_CANCELLED
    assert "父任务已取消" in (c.get("error") or "")
    assert store.get_flow_run(child["id"])["params_encrypted"] == ""


def test_redact_flow_messages(skill_root, monkeypatch):
    from agent.flow.redact import redact_flow_messages

    skill = _write_flow(skill_root)
    monkeypatch.setattr(protect, "_flow_roots", lambda: [str(skill)])
    messages = [{
        "role": "assistant",
        "content": [{
            "type": "tool_use", "name": "flow",
            "input": {"action": "run", "flow": "reset",
                      "params": {"target": "alice", "reason": "r", "password": "SECRET"}},
        }],
    }]
    redacted = redact_flow_messages(messages)
    params = redacted[0]["content"][0]["input"]["params"]
    assert params["password"] == "***"
    assert params["target"] == "alice"
    assert messages[0]["content"][0]["input"]["params"]["password"] == "SECRET"


def test_handle_skill_replaced_supersedes_old_version(store, skill_root, patched_load, monkeypatch):
    _write_flow(skill_root, version="1.0")
    monkeypatch.setattr("agent.flow.notify.notify_initiator", lambda *a, **k: None)
    task = store.create_flow_task(
        title="重置密码", agent_id="agent1", origin={}, flow_id="reset", flow_version="1.0",
        initiator="feishu:ou_user", params_digest="hook1", params_encrypted="ENC",
        params_summary=[], status=st.WAITING,
    )
    _write_flow(skill_root, version="1.1")
    flow_service.handle_skill_replaced("reset", base_dir=str(skill_root / "reset"))
    t = store.get_task(task["id"])
    assert t["status"] == st.CANCELLED
    assert t["error_kind"] == st.ERROR_FLOW_SUPERSEDED


def test_file_params_validate_and_resolve(store, skill_root, patched_load, monkeypatch, tmp_path):
    _write_flow(skill_root, name="upload_flow", params={
        "report": {"type": "string", "required": True, "label": "说明"},
        "photo": {"type": "file", "required": True, "label": "图片"},
        "attachments": {"type": "attachment", "required": False, "multiple": True, "label": "附件"},
    }, summary=["report", "photo", "attachments"])
    flow = fc.load_flow("upload_flow", str(skill_root / "upload_flow"))
    assert flow.params["photo"].type == "file" and not flow.params["photo"].multiple
    assert flow.params["attachments"].type == "file" and flow.params["attachments"].multiple
    _, errors = flow.validate_params({"report": "r", "photo": "x.png", "attachments": ["a.pdf", "b.txt"]})
    assert not errors
    _, errors = flow.validate_params({"report": "r", "photo": ["x.png"]})
    assert any("应为文件路径字符串" in e for e in errors)
    _, errors = flow.validate_params({"report": "r", "photo": "x.png", "attachments": ["ok", ""]})
    assert any("文件路径必须是非空字符串" in e for e in errors)

    photo = tmp_path / "p.png"
    photo.write_bytes(b"img")
    doc = tmp_path / "d.txt"
    doc.write_text("doc", encoding="utf-8")
    monkeypatch.setattr("agent.flow.notify.notify_flow_approval", lambda *a, **k: None)
    monkeypatch.setattr("agent.task.runner.wake_runner", lambda: None)
    agent = _fake_agent(skill_root, name="upload_flow")
    agent.workspace_dir = str(tmp_path)
    ctx = {"channel_type": "web"}
    out = flow_service.run_flow(
        "upload_flow",
        {"report": "r", "photo": "p.png", "attachments": ["d.txt"]},
        agent=agent, context=ctx,
    )
    assert out["ok"] and out["action"] == "executed", out
    run = store.get_flow_run(out["task"]["id"])
    params = flow_service.encrypt_params  # keep import referenced
    from agent.flow.crypto import decrypt_params
    locked = decrypt_params(run["params_encrypted"])
    assert locked["photo"] == str(photo.resolve())
    assert locked["attachments"] == [str(doc.resolve())]
    assert run["params_summary"][1]["value"] == "p.png"
    assert run["params_summary"][2]["value"] == "d.txt"
    missing = flow_service.run_flow(
        "upload_flow", {"report": "r", "photo": "missing.png"}, agent=agent, context=ctx,
    )
    assert not missing["ok"] and "附件不存在" in missing["error"]


def test_executor_structured_result_with_attachments(store, skill_root, patched_load, monkeypatch, tmp_path):
    from agent.flow import executor as fexec
    script = (
        "import json,sys,os\n"
        "data=json.load(sys.stdin)\n"
        "out=data['context']['output_dir']\n"
        "open(os.path.join(out,'chart.png'),'wb').write(b'PNGDATA')\n"
        "open(os.path.join(out,'report.txt'),'w',encoding='utf-8').write('report')\n"
        "print(json.dumps({'text':'done TOPSECRET','attachments':[{'path':'chart.png','type':'image','name':'趋势图'},{'path':'report.txt','type':'file'}]}))\n"
    )
    _write_flow(skill_root, script_body=script)
    import common.state_dir as sd
    monkeypatch.setattr(sd, "system_dir", lambda ensure=False, base=None: tmp_path / "system")
    task = store.create_flow_task(
        title="x", agent_id="agent1", origin={}, flow_id="reset", flow_version="1.0",
        initiator="feishu:ou_user", params_digest="att1",
        params_encrypted=flow_service.encrypt_params({"target": "a", "reason": "r", "password": "TOPSECRET"}),
        params_summary=[], status=st.QUEUED,
    )
    store.update_task(task["id"], status=st.RUNNING, started_at=time.time())
    outcome = fexec.run_flow_task(task["id"])
    assert outcome["status"] == "done", outcome
    assert "TOPSECRET" not in outcome["result"] and "done" in outcome["result"]
    atts = outcome["attachments"]
    assert len(atts) == 2
    assert atts[0]["type"] == "image" and atts[0]["name"] == "趋势图"
    assert os.path.isfile(atts[0]["path"])
    assert atts[1]["type"] == "file" and atts[1]["name"] == "report.txt"
    run = store.get_flow_run(task["id"])
    assert len(run["attachments"]) == 2
    # 结构化附件不含密码
    assert "TOPSECRET" not in json.dumps(run["attachments"], ensure_ascii=False)


def test_flow_deliver_result_sends_text_and_attachments(store, skill_root, monkeypatch, tmp_path):
    from agent.task import runner
    from bridge.reply import ReplyType

    img = tmp_path / "a.png"
    img.write_bytes(b"img")
    doc = tmp_path / "b.txt"
    doc.write_text("doc", encoding="utf-8")
    task = store.create_flow_task(
        title="天气查询", agent_id="agent1",
        origin={"channel_type": "dingtalk", "receiver": "staff1", "is_group": False,
                "session_id": "s1", "dingtalk_sender_staff_id": "staff1"},
        flow_id="reset", flow_version="1.0", initiator="dingtalk:staff1",
        params_digest="deliver1", params_encrypted="", params_summary=[], status=st.QUEUED,
    )
    store.update_task(task["id"], status=st.DONE, result="文字结果", finished_at=time.time())
    store.update_flow_run(task["id"], attachments=[
        {"path": str(img), "type": "image", "name": "图.png"},
        {"path": str(doc), "type": "file", "name": "报告.txt"},
    ])
    texts = []
    replies = []
    monkeypatch.setattr("agent.task.origin.send_text_to_origin", lambda origin, text: texts.append(text) or True)
    monkeypatch.setattr("agent.task.origin.send_to_origin", lambda origin, reply: replies.append(reply) or True)
    monkeypatch.setattr("agent.task.notify.notify_task_done", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_remember_in_origin", lambda *a, **k: None)
    done = store.get_task(task["id"])
    runner.deliver_result(done)
    assert texts and "文字结果" in texts[0]
    assert [r.type for r in replies] == [ReplyType.IMAGE_URL, ReplyType.FILE]
    assert getattr(replies[1], "file_name", "") == "报告.txt"
