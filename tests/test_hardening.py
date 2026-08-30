"""v4.8.1 加固回归测试。

覆盖升级审查发现的 P0/P1 修复：
- 原子持久化（序列化失败不破坏旧文件、symlink 不被跟随写）
- task-id 路径穿越拦截
- check_sla 不再绕过状态机白名单
- L3/L4 完成门禁拦截全证伪 + 回填失败的决策
- cancelled 任务禁止上报进度
- sqlite LIKE 通配符转义
- readonly_mode 拦截 config 写
- MEMORY.md Markdown 结构注入防护
- dashboard 写接口 Content-Type / Origin 校验
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer

import pytest


def _last_json(capsys):
    lines = capsys.readouterr().out.strip().splitlines()
    return json.loads(lines[-1]) if lines else None


def _drain(capsys):
    capsys.readouterr()


# ==================== 原子持久化 ====================

def test_atomic_save_survives_serialization_failure(opc_env):
    storage = pytest.importorskip("storage")
    fs = storage.FileStorage(opc_env["data_dir"] / "tasks")
    fs.save("T001", {"task_id": "T001", "title": "旧标题"})

    with pytest.raises(TypeError):
        fs.save("T001", {"task_id": "T001", "title": "新标题", "bad": {1, 2}})

    loaded = fs.load("T001")
    assert loaded["title"] == "旧标题", "序列化失败必须保留旧内容，不允许半截写入"


def test_save_does_not_follow_symlink(opc_env):
    storage = pytest.importorskip("storage")
    tasks_dir = opc_env["data_dir"] / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)

    victim = opc_env["data_dir"] / "victim.txt"
    victim.write_text("重要内容", encoding="utf-8")
    link = tasks_dir / "T001.json"
    link.symlink_to(victim)

    fs = storage.FileStorage(tasks_dir)
    fs.save("T001", {"task_id": "T001", "title": "新任务"})

    assert victim.read_text("utf-8") == "重要内容", "预置 symlink 不应被写穿透"
    loaded = fs.load("T001")
    assert loaded is not None and loaded["task_id"] == "T001"


# ==================== 路径穿越拦截 ====================

def test_task_id_traversal_blocked(opc_env, capjson):
    task_flow = pytest.importorskip("task_flow")

    with pytest.raises(SystemExit):
        task_flow.assess_task("../../evil", "L1", "穿越尝试")
    payload = capjson()
    assert payload["success"] is False
    assert "非法字符" in payload["error"]

    # data 目录之外不得产生任何新文件
    escaped = list((opc_env["data_dir"].parent).glob("evil*"))
    assert escaped == []


def test_storage_key_traversal_blocked(opc_env):
    storage = pytest.importorskip("storage")
    fs = storage.FileStorage(opc_env["data_dir"] / "tasks")

    with pytest.raises(ValueError):
        fs.save("../evil", {"a": 1})
    with pytest.raises(ValueError):
        fs.save("sub/../evil", {"a": 1})


# ==================== check_sla 状态机白名单 ====================

def test_check_sla_does_not_escalate_from_assessed(opc_env, capsys):
    task_flow = pytest.importorskip("task_flow")
    tid = task_flow.create_task("assessed 状态升级测试", "")
    _drain(capsys)
    task_flow.assess_task(tid, "L1", "简单类")
    _drain(capsys)

    path = opc_env["data_dir"] / "tasks" / f"{tid}.json"
    task = json.loads(path.read_text("utf-8"))
    task["created_at"] = (datetime.now() - timedelta(hours=1)).isoformat()
    path.write_text(json.dumps(task), encoding="utf-8")

    task_flow.check_sla(tid)
    payload = _last_json(capsys)
    assert payload["action"] == "none", "assessed 状态没有 escalated 出边，不允许自动升级"
    assert payload["reason"] == "escalation_not_allowed"

    refreshed = json.loads(path.read_text("utf-8"))
    assert refreshed["state"] == "assessed"


# ==================== L3 完成门禁 ====================

def _prepare_l3_task(task_flow, capsys):
    tid = task_flow.create_task("L3 门禁测试", "")
    _drain(capsys)
    task_flow.assess_task(tid, "L3", "需要策略")
    _drain(capsys)
    task_flow.transition_state(tid, "in_strategy", actor="COO")
    _drain(capsys)
    return tid


def test_l3_gate_blocks_falsified_decision(opc_env, capsys):
    task_flow = pytest.importorskip("task_flow")
    decision_log = pytest.importorskip("decision_log")
    tid = _prepare_l3_task(task_flow, capsys)

    decision_log.create_decision(tid, "D001", "决策", "A,B", "A", "理由", "假设1:描述")
    _drain(capsys)
    decision_log.update_assumption("D001", 1, "证伪", task_id=tid)
    _drain(capsys)
    decision_log.backfill_result("D001", "失败", task_id=tid)
    _drain(capsys)

    with pytest.raises(SystemExit):
        task_flow.transition_state(tid, "completed", actor="COO")
    payload = _last_json(capsys)
    assert payload["success"] is False, "全证伪且回填失败的决策不应放行完成"
    assert "证伪" in payload["error"]


def test_l3_gate_passes_live_decision(opc_env, capsys):
    task_flow = pytest.importorskip("task_flow")
    decision_log = pytest.importorskip("decision_log")
    tid = _prepare_l3_task(task_flow, capsys)

    decision_log.create_decision(tid, "D001", "决策", "A,B", "A", "理由", "假设1:描述,假设2:另一条")
    _drain(capsys)
    decision_log.update_assumption("D001", 1, "证伪", task_id=tid)
    _drain(capsys)
    decision_log.update_assumption("D001", 2, "验证", task_id=tid)
    _drain(capsys)

    task_flow.transition_state(tid, "completed", actor="COO")
    payload = _last_json(capsys)
    assert payload["success"] is True, "存在未整体证伪的决策应放行"


# ==================== 进度上报状态限制 ====================

def test_progress_blocked_on_cancelled(opc_env, capsys):
    task_flow = pytest.importorskip("task_flow")
    tid = task_flow.create_task("取消后进度测试", "")
    _drain(capsys)
    task_flow.assess_task(tid, "L1", "简单类")
    _drain(capsys)
    task_flow.transition_state(tid, "in_execution", actor="COO")
    _drain(capsys)
    task_flow.transition_state(tid, "blocked", actor="COO")
    _drain(capsys)
    # blocked 无 cancelled 出边，直接改状态模拟已取消任务
    import json as _json
    path = opc_env["data_dir"] / "tasks" / f"{tid}.json"
    task = _json.loads(path.read_text("utf-8"))
    task["state"] = "cancelled"
    path.write_text(_json.dumps(task), encoding="utf-8")

    with pytest.raises(SystemExit):
        task_flow.report_progress(tid, "已取消还报进度", 50)
    payload = _last_json(capsys)
    assert payload["success"] is False


# ==================== sqlite LIKE 转义 ====================

def test_sqlite_like_wildcards_escaped(tmp_path):
    storage = pytest.importorskip("storage")
    s = storage.SQLiteStorage(tmp_path / "opc.db", namespace="decisions")
    s.save("TA1_D1", {"id": "TA1_D1"})
    s.save("T001_D1", {"id": "T001_D1"})

    assert s.list("T001_D*") == ["T001_D1"], "_ 不能当通配符"
    assert s.list("T_1_D*") == [], "用户输入的 _ 不得跨任务匹配"
    assert sorted(s.list("*_D1")) == ["T001_D1", "TA1_D1"]


# ==================== readonly 拦截 config 写 ====================

def test_config_set_rejected_under_readonly(opc_env):
    config_path = opc_env["config_path"]
    cfg = json.loads(config_path.read_text("utf-8"))
    cfg["features"]["readonly_mode"] = True
    config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    config = pytest.importorskip("config")
    from config import Config
    fresh = Config(str(config_path))
    with pytest.raises(PermissionError):
        fresh.set("platform", "cursor")


# ==================== MEMORY.md 注入防护 ====================

def test_memory_md_newline_injection_flattened(opc_env, capsys):
    memory_sync = pytest.importorskip("memory_sync")
    memory_sync.compress_to_l1("T001", "正常摘要\n## 伪造标题\n**注入**")
    _drain(capsys)

    memory_file = opc_env["data_dir"] / "MEMORY.md"
    memory_sync.write_memory_entry("T001")
    _drain(capsys)

    content = memory_file.read_text("utf-8")
    # 换行被压平：注入文本并入摘要行，不再形成独立 Markdown 标题结构
    summary_line = next(line for line in content.splitlines() if "**摘要**" in line)
    assert "伪造标题" in summary_line
    assert not any(line.strip() == "## 伪造标题" for line in content.splitlines())


# ==================== dashboard 写接口防护 ====================

@pytest.fixture
def dashboard_server(opc_env):
    dashboard = pytest.importorskip("dashboard")
    server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_dashboard_rejects_text_plain_write(dashboard_server):
    request = urllib.request.Request(
        f"{dashboard_server}/api/agents/coo/status",
        data=json.dumps({"status": "running"}).encode("utf-8"),
        headers={"Content-Type": "text/plain"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(request, timeout=5)
    assert excinfo.value.code == 415


def test_dashboard_rejects_foreign_origin(dashboard_server):
    request = urllib.request.Request(
        f"{dashboard_server}/api/agents/coo/status",
        data=json.dumps({"status": "running"}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(request, timeout=5)
    assert excinfo.value.code == 403


def test_dashboard_accepts_same_origin_json(dashboard_server):
    request = urllib.request.Request(
        f"{dashboard_server}/api/agents/coo/status",
        data=json.dumps({"status": "idle"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    response = urllib.request.urlopen(request, timeout=5)
    payload = json.loads(response.read().decode("utf-8"))
    assert payload["success"] is True


# ==================== 决策并发锁存在性 ====================

def test_decision_update_lock_files_created(opc_env, capsys):
    """update-assumption 走键级写锁：锁文件应出现在 decisions 目录。"""
    task_flow = pytest.importorskip("task_flow")
    decision_log = pytest.importorskip("decision_log")
    tid = _prepare_l3_task(task_flow, capsys)

    decision_log.create_decision(tid, "D001", "决策", "A,B", "A", "理由", "假设1:描述")
    _drain(capsys)
    decision_log.update_assumption("D001", 1, "验证", task_id=tid)
    _drain(capsys)

    lock_files = list((opc_env["data_dir"] / "decisions").glob(".T001_D001.lock"))
    assert lock_files, "决策更新应产生键级锁文件"
