#!/usr/bin/env python3
"""
dashboard.py - OPC Team 主从 Agent 集成看板

功能：
- 聚合 tasks / decisions / risks / agents / assignments 数据
- 导出看板摘要 JSON
- 提供本地 HTTP 服务
- 支持从看板直接派发任务、调整状态和模型路由
"""

import argparse
import json
import logging
import mimetypes
import traceback
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse

from agent_catalog import list_agent_packs
from agent_ops import (
    build_orchestration_snapshot,
    dispatch_assignment,
    get_default_model_config,
    get_agent_pack,
    get_main_agent_id,
    list_agents,
    list_assignments,
    list_registered_custom_models,
    register_custom_model,
    set_agent_model,
    set_default_model,
    update_agent_status
)
from config import get_config
from storage import get_storage
from task_flow import SLA_LIMITS, TaskLevel


REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_ROOT = REPO_ROOT / "dashboard"


def _entity_storage(storage_type: str, path_key: str):
    config = get_config()
    return get_storage(storage_type, {
        "backend": config.get("storage.backend", "file"),
        "base_dir": config.get_path(path_key),
        "use_lock": config.get("storage.file_lock", True),
        "auto_backup": config.get("storage.auto_backup", False)
    })


def _load_entities(storage_type: str, path_key: str) -> List[Dict]:
    storage = _entity_storage(storage_type, path_key)
    items = []
    for key in storage.list("*"):
        item = storage.load(key)
        if item:
            items.append(item)
    return items


def _safe_iso(dt_text: Optional[str]) -> datetime:
    if not dt_text:
        return datetime.min
    try:
        return datetime.fromisoformat(dt_text)
    except ValueError:
        return datetime.min


def _task_sla_status(task: Dict) -> str:
    level_value = task.get("level")
    if not level_value:
        return "未定级"

    try:
        level = TaskLevel(level_value)
    except ValueError:
        return "未知"

    sla_limit = SLA_LIMITS.get(level)
    if not sla_limit:
        return "未知"

    created_at = _safe_iso(task.get("created_at"))
    if created_at == datetime.min:
        return "未知"

    elapsed = datetime.now() - created_at
    if elapsed > sla_limit * 2:
        return "严重超期"
    if elapsed > sla_limit:
        return "超期"
    return "正常"


def _recent_events(limit: int = 14) -> List[Dict]:
    log_dir = get_config().get_path("logs_dir")
    if not log_dir.exists():
        return []

    events = []
    for log_file in sorted(log_dir.glob("*.log"), reverse=True)[:3]:
        try:
            with open(log_file, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue

    events.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    return events[:limit]


def build_summary() -> Dict:
    config = get_config()
    tasks = _load_entities("tasks", "tasks_dir")
    decisions = _load_entities("decisions", "decisions_dir")
    risks = _load_entities("risks", "risks_dir")
    agents = list_agents()
    assignments = list_assignments()
    orchestration = build_orchestration_snapshot(tasks)

    tasks.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "", reverse=True)
    task_map = {task["task_id"]: task for task in tasks if task.get("task_id")}
    assignment_map = {assignment["assignment_id"]: assignment for assignment in assignments}

    decisions_by_task = Counter()
    for decision in decisions:
        task_id = decision.get("task_id")
        if task_id:
            decisions_by_task[task_id] += 1

    risks_by_task = Counter()
    high_risks_by_task = Counter()
    for risk in risks:
        task_id = risk.get("task_id")
        if not task_id:
            continue
        risks_by_task[task_id] += 1
        if int(risk.get("level", 0) or 0) >= 4:
            high_risks_by_task[task_id] += 1

    assignments_by_task = defaultdict(list)
    assignments_by_agent = defaultdict(list)
    dispatch_count_by_agent = Counter()
    for assignment in assignments:
        task_id = assignment.get("task_id")
        if task_id:
            assignments_by_task[task_id].append({
                "assignment_id": assignment["assignment_id"],
                "title": assignment.get("title"),
                "to_agent_name": assignment.get("to_agent_name"),
                "status": assignment.get("status"),
                "status_label": assignment.get("status_label")
            })
        assignments_by_agent[assignment.get("to_agent_id")].append(assignment)
        dispatch_count_by_agent[assignment.get("from_agent_id")] += 1

    agents_by_task = defaultdict(list)
    enriched_agents = []
    main_agent_id = get_main_agent_id()
    daily_agent_ids = set(orchestration["profiles"]["daily"]["selected_sub_agent_ids"])
    important_agent_ids = set(orchestration["profiles"]["important"]["selected_sub_agent_ids"])
    current_agent_ids = set(orchestration["current_profile"]["selected_sub_agent_ids"])
    activation_labels = {
        "main": "主控",
        "resident": "常驻",
        "core": "扩展",
        "reserve": "预备"
    }

    for agent in agents:
        current_task_id = agent.get("current_task_id")
        task = task_map.get(current_task_id) if current_task_id else None
        current_assignment = assignment_map.get(agent.get("current_assignment_id"))

        if task:
            agent["current_task_title"] = task.get("title")
            agent["task_state"] = task.get("state")
            agent["task_level"] = task.get("level")
            agent["progress"] = task.get("progress", agent.get("progress"))
            agents_by_task[current_task_id].append({
                "agent_id": agent["agent_id"],
                "name": agent.get("name"),
                "status": agent.get("status"),
                "status_label": agent.get("status_label")
            })

        agent["risk_count"] = risks_by_task.get(current_task_id, 0)
        agent["high_risk_count"] = high_risks_by_task.get(current_task_id, 0)
        agent["dispatch_count"] = dispatch_count_by_agent.get(agent["agent_id"], 0)
        agent["open_assignments"] = sum(
            1 for item in assignments_by_agent.get(agent["agent_id"], [])
            if item.get("status") in {"queued", "running", "blocked"}
        )
        agent["current_assignment"] = current_assignment
        agent["is_main_agent"] = agent["agent_id"] == main_agent_id
        if agent["is_main_agent"]:
            agent["activation_lane"] = "main"
            agent["activation_label"] = activation_labels["main"]
            agent["recommended_active"] = True
            agent["activation_rank"] = 0
        else:
            if agent["agent_id"] in daily_agent_ids:
                activation_lane = "resident"
            elif agent["agent_id"] in important_agent_ids:
                activation_lane = "core"
            else:
                activation_lane = "reserve"
            agent["activation_lane"] = activation_lane
            agent["activation_label"] = activation_labels[activation_lane]
            agent["recommended_active"] = agent["agent_id"] in current_agent_ids
            agent["activation_rank"] = 0 if agent["recommended_active"] else {
                "resident": 1,
                "core": 2,
                "reserve": 3
            }[activation_lane]
        enriched_agents.append(agent)

    task_cards = []
    for task in tasks:
        task_id = task["task_id"]
        task_cards.append({
            "task_id": task_id,
            "title": task.get("title"),
            "state": task.get("state"),
            "level": task.get("level"),
            "progress": task.get("progress", 0),
            "sla_status": _task_sla_status(task),
            "updated_at": task.get("updated_at"),
            "created_at": task.get("created_at"),
            "decision_count": decisions_by_task.get(task_id, 0),
            "risk_count": risks_by_task.get(task_id, 0),
            "high_risk_count": high_risks_by_task.get(task_id, 0),
            "agents": agents_by_task.get(task_id, []),
            "assignments": assignments_by_task.get(task_id, []),
            "latest_progress": (task.get("progress_log") or [{}])[-1] if task.get("progress_log") else None,
            "orchestration_profile": task.get("orchestration_profile"),
            "recommended_sub_agents": task.get("recommended_sub_agents", []),
            "recommended_role_count": task.get("recommended_role_count")
        })

    task_states = Counter(task.get("state", "unknown") for task in tasks)
    agent_states = Counter(agent.get("status", "unknown") for agent in enriched_agents)
    assignment_states = Counter(assignment.get("status", "unknown") for assignment in assignments)
    main_agent = next((agent for agent in enriched_agents if agent["agent_id"] == main_agent_id), None)
    custom_models = list_registered_custom_models()

    return {
        "generated_at": datetime.now().isoformat(),
        "refresh_seconds": config.get("dashboard.refresh_seconds", 8),
        "defaults": {
            "main_agent_id": main_agent_id,
            "default_model": get_default_model_config()
        },
        "catalog": {
            "current_pack": get_agent_pack(),
            "available_packs": list_agent_packs()
        },
        "model_catalog": {
            "custom_models": custom_models,
            "switching_enabled": bool(custom_models)
        },
        "metrics": {
            "agents_total": len(enriched_agents),
            "sub_agents_total": sum(1 for agent in enriched_agents if agent.get("agent_type") == "sub"),
            "agents_active": sum(1 for agent in enriched_agents if agent.get("status") in {"running", "waiting", "blocked"}),
            "agents_recommended": orchestration["current_profile"]["selected_role_count"],
            "tasks_total": len(tasks),
            "tasks_in_progress": sum(1 for task in tasks if task.get("state") in {"in_strategy", "in_execution", "in_debate", "assessed"}),
            "tasks_blocked": task_states.get("blocked", 0) + task_states.get("escalated", 0),
            "high_risk_tasks": sum(1 for task_id in task_map if high_risks_by_task.get(task_id, 0) > 0),
            "assignments_open": sum(1 for assignment in assignments if assignment.get("status") in {"queued", "running", "blocked"})
        },
        "state_breakdown": {
            "tasks": dict(task_states),
            "agents": dict(agent_states),
            "assignments": dict(assignment_states)
        },
        "main_agent": main_agent,
        "orchestration": orchestration,
        "agents": enriched_agents,
        "tasks": task_cards,
        "decisions": sorted(
            decisions,
            key=lambda item: item.get("updated_at") or item.get("created_at") or "",
            reverse=True
        )[:40],
        "risks": sorted(
            risks,
            key=lambda item: (item.get("level") or 0, item.get("updated_at") or ""),
            reverse=True
        )[:40],
        "assignments": assignments[:16],
        "events": _recent_events()
    }


# ==================== 周报生成 ====================

def build_weekly_report(days: int = 7) -> str:
    """把近 N 天的任务、决策、风险、日志蒸馏成一份 Markdown 周报。"""
    now = datetime.now()
    since = now - timedelta(days=days)

    tasks = _load_entities("tasks", "tasks_dir")
    decisions = _load_entities("decisions", "decisions_dir")
    risks = _load_entities("risks", "risks_dir")
    events = _recent_events(300)

    def _in_window(item: Dict, key: str = "updated_at") -> bool:
        raw = item.get(key) or item.get("created_at") or ""
        try:
            return datetime.fromisoformat(raw) >= since
        except (TypeError, ValueError):
            return False

    active_states = {"created", "assessed", "in_strategy", "in_execution", "in_debate", "blocked", "escalated"}
    completed = [t for t in tasks if t.get("state") == "completed" and _in_window(t)]
    in_progress = [t for t in tasks if t.get("state") in active_states]
    overdue = [t for t in tasks if _task_sla_status(t) not in ("正常", "未定级", "未知") and t.get("state") in active_states]
    decisions_by_task: Dict[str, int] = {}
    for d in decisions:
        tid = d.get("task_id")
        if tid:
            decisions_by_task[tid] = decisions_by_task.get(tid, 0) + 1
    week_decisions = [d for d in decisions if _in_window(d)]
    high_risks = [r for r in risks if (r.get("level") or 0) >= 4 and r.get("status") != "已缓解"]

    lines = [
        f"# OPC 作战周报（{since.strftime('%Y-%m-%d')} ~ {now.strftime('%Y-%m-%d')}）",
        "",
        f"> 生成时间：{now.strftime('%Y-%m-%d %H:%M')} · 覆盖近 {days} 天",
        "",
        "## 一、总览",
        "",
        f"- 任务总数 {len(tasks)}：进行中 {len(in_progress)}，本周完成 {len(completed)}，超期在办 {len(overdue)}",
        f"- 决策履历：本周新增/更新 {len(week_decisions)} 条，累计 {len(decisions)} 条",
        f"- 风险台账：累计 {len(risks)} 条，其中高危未缓解 {len(high_risks)} 条",
        "",
    ]

    lines.append("## 二、本周完成任务")
    if completed:
        for task in completed:
            lines.append(f"- **{task.get('task_id')} {task.get('title')}**（{task.get('level') or '未定级'}，决策 {decisions_by_task.get(task.get('task_id'), 0)} 条）")
    else:
        lines.append("- 本周无完成任务")
    lines.append("")

    lines.append("## 三、在办任务")
    if in_progress:
        for task in in_progress:
            lines.append(
                f"- **{task.get('task_id')} {task.get('title')}**：{task.get('state')}，"
                f"进度 {task.get('progress', 0)}%，更新于 {(task.get('updated_at') or '')[:16]}"
            )
    else:
        lines.append("- 当前无在办任务")
    lines.append("")

    lines.append("## 四、决策履历")
    if week_decisions:
        for d in week_decisions:
            result = d.get("result")
            result_text = result.get("outcome") if isinstance(result, dict) else "待回填"
            lines.append(f"- **#{d.get('decision_id')} {d.get('title')}**（任务 {d.get('task_id')}）：选定「{d.get('chosen')}」，结果 {result_text}")
            for assumption in d.get("assumptions", []):
                mark = {"验证": "✅", "证伪": "❌", "部分验证": "◐"}.get(assumption.get("status"), "▫️")
                lines.append(f"  - {mark} 假设{assumption.get('id')}：{assumption.get('description')}（{assumption.get('status')}）")
    else:
        lines.append("- 本周无决策动态")
    lines.append("")

    lines.append("## 五、风险台账")
    if high_risks or risks:
        for risk in (high_risks + [r for r in risks if r not in high_risks])[:12]:
            alert = "⚠️" if (risk.get("level") or 0) >= 4 else "·"
            lines.append(
                f"- {alert} **{risk.get('risk_id')} {risk.get('name')}**（任务 {risk.get('task_id')}）："
                f"等级 {risk.get('level')}，{risk.get('status')}"
                + (f"，预案：{risk.get('mitigation')}" if risk.get("mitigation") else "")
            )
    else:
        lines.append("- 暂无风险记录")
    lines.append("")

    lines.append("## 六、需要关注的信号")
    signals = []
    if overdue:
        signals.extend(f"任务 {t.get('task_id')} {t.get('title')} SLA {_task_sla_status(t)}" for t in overdue)
    if high_risks:
        signals.extend(f"高危风险未缓解：{r.get('risk_id')} {r.get('name')}" for r in high_risks)
    falsified = [
        (d, a)
        for d in week_decisions
        for a in d.get("assumptions", [])
        if a.get("status") == "证伪"
    ]
    for d, a in falsified[:5]:
        signals.append(f"决策 #{d.get('decision_id')} 假设{a.get('id')}已证伪，需重审")
    if signals:
        for signal in signals[:10]:
            lines.append(f"- ⚠️ {signal}")
    else:
        lines.append("- 无异常信号，各战线正常")
    lines.append("")

    lines.append("## 七、近期大事记")
    for event in events[:10]:
        details = event.get("details") or {}
        entity = event.get("entity_id") or "-"
        message = details.get("message") or details.get("title") or details.get("status") or ""
        lines.append(
            f"- {(event.get('timestamp') or '')[:16]} {entity} {eventOperationLabel(event.get('operation'))} {message}".rstrip()
        )

    return "\n".join(lines) + "\n"


def eventOperationLabel(operation) -> str:
    mapping = {
        "create": "创建",
        "assess": "任务定级",
        "transition": "状态流转",
        "progress": "进度上报",
        "escalate": "自动升级",
        "status": "状态更新",
        "set_model": "模型切换",
        "dispatch": "任务派发",
    }
    return mapping.get(operation, operation or "记录")


def export_summary(output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as handle:
        json.dump(build_summary(), handle, ensure_ascii=False, indent=2)
    return output_path


def _coerce_optional_int(value):
    if value in (None, ""):
        return None
    return int(value)


def _coerce_optional_float(value):
    if value in (None, ""):
        return None
    return float(value)


logger = logging.getLogger("opc.dashboard")


def _safe_call(func, *args, **kwargs):
    func_name = getattr(func, "__name__", str(func))
    try:
        return func(*args, **kwargs), None
    except SystemExit as exc:
        # 工具层 emit_error 抛 SystemExit，错误 JSON 已打到 stdout；
        # 这里记录调用点和退出码，便于排查。
        logger.warning("dashboard 调用 %s 失败（SystemExit code=%s）", func_name, exc.code)
        return None, "操作失败，请检查输入参数。"
    except Exception as exc:  # pragma: no cover - 防御性兜底
        logger.error("dashboard 调用 %s 异常: %s\n%s", func_name, exc, traceback.format_exc())
        return None, str(exc)


class DashboardHandler(BaseHTTPRequestHandler):
    def _send_json(self, payload: Dict, status: int = 200):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, file_path: Path):
        if not file_path.exists() or not file_path.is_file():
            self._send_json({"success": False, "error": "not found"}, status=404)
            return

        content = file_path.read_bytes()
        content_type, _ = mimetypes.guess_type(str(file_path))
        self.send_response(200)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _check_request_origin(self) -> bool:
        """校验 Host 与 Origin，挡住跨站简单请求和 DNS rebinding。

        dashboard 无认证，写接口若不校验来源，用户浏览器里的恶意网页
        可以用 text/plain 简单请求（无 preflight）驱动本机看板改状态。
        """
        host = (self.headers.get("Host") or "").split(":")[0]
        allowed_hosts = {"127.0.0.1", "localhost", "::1"}
        bound_host = (self.server.server_address[0] if hasattr(self.server, "server_address") else "") or ""
        if bound_host:
            allowed_hosts.add(bound_host)
        if host not in allowed_hosts:
            self._send_json({"success": False, "error": "forbidden host"}, status=403)
            return False

        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.hostname not in allowed_hosts:
                self._send_json({"success": False, "error": "forbidden origin"}, status=403)
                return False
        return True

    def _read_json(self) -> Dict:
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._send_json({"success": False, "error": "content-type must be application/json"}, status=415)
            raise ValueError("bad content-type")

        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 1_000_000:
            self._send_json({"success": False, "error": "request body too large"}, status=413)
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if not raw:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json({"success": False, "error": "invalid json"}, status=400)
            raise ValueError("invalid json")
        if not isinstance(payload, dict):
            self._send_json({"success": False, "error": "json body must be an object"}, status=400)
            raise ValueError("invalid body")
        return payload

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/") and not self._check_request_origin():
            return

        if path == "/api/summary":
            self._send_json(build_summary())
            return

        if path == "/api/events":
            from urllib.parse import parse_qs
            qs = parse_qs(parsed.query)
            try:
                limit = int(qs.get("limit", ["200"])[0])
            except ValueError:
                limit = 200
            limit = max(1, min(limit, 500))
            self._send_json({"success": True, "events": _recent_events(limit)})
            return

        if path == "/api/report/weekly":
            from urllib.parse import parse_qs
            qs = parse_qs(parsed.query)
            try:
                days = int(qs.get("days", ["7"])[0])
            except ValueError:
                days = 7
            days = max(1, min(days, 90))
            self._send_json({"success": True, "markdown": build_weekly_report(days), "generated_at": datetime.now().isoformat()})
            return

        if path == "/api/health":
            self._send_json({"success": True, "status": "ok", "generated_at": datetime.now().isoformat()})
            return

        if path in {"/", ""}:
            self._send_file(DASHBOARD_ROOT / "index.html")
            return

        candidate = (DASHBOARD_ROOT / path.lstrip("/")).resolve()
        if DASHBOARD_ROOT.resolve() not in candidate.parents and candidate != DASHBOARD_ROOT.resolve():
            self._send_json({"success": False, "error": "forbidden"}, status=403)
            return

        self._send_file(candidate)

    def do_POST(self):
        if not self._check_request_origin():
            return

        parsed = urlparse(self.path)
        path = parsed.path
        parts = [part for part in path.split("/") if part]

        try:
            payload = self._read_json()
        except ValueError:
            return

        try:
            self._route_post(path, parts, payload)
        except ValueError:
            self._send_json({"success": False, "error": "invalid parameter"}, status=400)

    def _route_post(self, path: str, parts: list, payload: Dict):
        def _finish(result, error, extra_key: str, status=400):
            if error:
                self._send_json({"success": False, "error": error}, status=status)
            else:
                self._send_json({"success": True, extra_key: result, "summary": build_summary()})

        # ==================== 任务作战台 ====================

        if path == "/api/tasks/create":
            from task_flow import create_task
            result, error = _safe_call(
                create_task,
                title=payload.get("title"),
                ceo_input=payload.get("ceo_input") or payload.get("title") or ""
            )
            _finish(result, error, "task_id")
            return

        if path == "/api/tasks/assess":
            from task_flow import assess_task
            result, error = _safe_call(
                assess_task,
                task_id=payload.get("task_id"),
                level=payload.get("level"),
                reason=payload.get("reason") or "看板定级",
                actor=payload.get("actor") or "作战台"
            )
            _finish(result, error, "task_id")
            return

        if path == "/api/tasks/transition":
            from task_flow import transition_state
            result, error = _safe_call(
                transition_state,
                task_id=payload.get("task_id"),
                to_state=payload.get("to"),
                actor=payload.get("actor") or "作战台"
            )
            _finish(result, error, "task_id")
            return

        if path == "/api/tasks/progress":
            from task_flow import report_progress
            result, error = _safe_call(
                report_progress,
                task_id=payload.get("task_id"),
                message=payload.get("message") or "看板上报进度",
                progress=_coerce_optional_int(payload.get("progress")) or 0,
                agent_id=payload.get("agent_id") or None
            )
            _finish(result, error, "task_id")
            return

        # ==================== 决策履历 ====================

        if path == "/api/decisions/create":
            from decision_log import create_decision
            result, error = _safe_call(
                create_decision,
                task_id=payload.get("task_id"),
                decision_id=payload.get("decision_id") or None,
                title=payload.get("title"),
                options=payload.get("options") or "",
                chosen=payload.get("chosen") or "",
                reason=payload.get("reason") or "",
                assumptions=payload.get("assumptions") or ""
            )
            _finish(result, error, "decision")
            return

        if path == "/api/decisions/assumption":
            from decision_log import update_assumption
            result, error = _safe_call(
                update_assumption,
                decision_id=payload.get("decision_id"),
                assumption_id=_coerce_optional_int(payload.get("assumption_id")),
                status=payload.get("status"),
                actual=payload.get("actual") or None,
                trigger_review=bool(payload.get("trigger_review")),
                task_id=payload.get("task_id") or None
            )
            _finish(result, error, "decision")
            return

        if path == "/api/decisions/backfill":
            from decision_log import backfill_result
            result, error = _safe_call(
                backfill_result,
                decision_id=payload.get("decision_id"),
                result=payload.get("result"),
                metrics=payload.get("metrics") or None,
                lessons=payload.get("lessons") or None,
                task_id=payload.get("task_id") or None
            )
            _finish(result, error, "decision")
            return

        # ==================== 风险台账 ====================

        if path == "/api/risks/assess":
            from risk_score import assess_risk
            result, error = _safe_call(
                assess_risk,
                task_id=payload.get("task_id"),
                risk_name=payload.get("risk_name"),
                probability=_coerce_optional_int(payload.get("probability")) or 3,
                impact=_coerce_optional_int(payload.get("impact")) or 3,
                mitigation=payload.get("mitigation") or None
            )
            _finish(result, error, "risk")
            return

        if path == "/api/risks/update":
            from risk_score import update_risk
            result, error = _safe_call(
                update_risk,
                risk_id=payload.get("risk_id"),
                status=payload.get("status"),
                actual_impact=_coerce_optional_int(payload.get("actual_impact"))
            )
            _finish(result, error, "risk")
            return

        if path == "/api/dispatch":
            result, error = _safe_call(
                dispatch_assignment,
                from_agent_id=payload.get("from_agent"),
                to_agent_id=payload.get("to_agent"),
                title=payload.get("title"),
                brief=payload.get("brief"),
                task_id=payload.get("task_id") or None,
                task_title=payload.get("task_title") or None,
                auto_start=bool(payload.get("auto_start"))
            )
            if error:
                self._send_json({"success": False, "error": error}, status=400)
            else:
                self._send_json({"success": True, "assignment": result, "summary": build_summary()})
            return

        if path == "/api/default-model":
            result, error = _safe_call(
                set_default_model,
                source=payload.get("source"),
                provider=payload.get("provider") or None,
                model=payload.get("model") or None,
                api_base=payload.get("api_base") or None,
                api_key_env=payload.get("api_key_env") or None,
                temperature=_coerce_optional_float(payload.get("temperature")),
                max_tokens=_coerce_optional_int(payload.get("max_tokens")),
                headers=payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
            )
            if error:
                self._send_json({"success": False, "error": error}, status=400)
            else:
                self._send_json({"success": True, "model": result, "summary": build_summary()})
            return

        if path == "/api/model-catalog":
            result, error = _safe_call(
                register_custom_model,
                provider=payload.get("provider") or None,
                model=payload.get("model") or None,
                api_base=payload.get("api_base") or None,
                api_key_env=payload.get("api_key_env") or None,
                temperature=_coerce_optional_float(payload.get("temperature")),
                max_tokens=_coerce_optional_int(payload.get("max_tokens")),
                headers=payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
            )
            if error:
                self._send_json({"success": False, "error": error}, status=400)
            else:
                self._send_json({"success": True, "model": result, "summary": build_summary()})
            return

        if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "status":
            agent_id = parts[2]
            result, error = _safe_call(
                update_agent_status,
                agent_id=agent_id,
                status=payload.get("status"),
                task_id=payload.get("task_id") or None,
                task_title=payload.get("task_title") or None,
                task_state=payload.get("task_state") or None,
                task_level=payload.get("task_level") or None,
                progress=_coerce_optional_int(payload.get("progress")),
                message=payload.get("message") or None,
                assignment_id=payload.get("assignment_id") or None,
                assigned_by=payload.get("assigned_by") or None
            )
            if error:
                self._send_json({"success": False, "error": error}, status=400)
            else:
                self._send_json({"success": True, "agent": result, "summary": build_summary()})
            return

        if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "model":
            agent_id = parts[2]
            result, error = _safe_call(
                set_agent_model,
                agent_id=agent_id,
                source=payload.get("source"),
                provider=payload.get("provider") or None,
                model=payload.get("model") or None,
                api_base=payload.get("api_base") or None,
                api_key_env=payload.get("api_key_env") or None,
                temperature=_coerce_optional_float(payload.get("temperature")),
                max_tokens=_coerce_optional_int(payload.get("max_tokens")),
                headers=payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
            )
            if error:
                self._send_json({"success": False, "error": error}, status=400)
            else:
                self._send_json({"success": True, "agent": result, "summary": build_summary()})
            return

        self._send_json({"success": False, "error": "not found"}, status=404)

    def log_message(self, format: str, *args):
        return


def _sla_patrol_loop(interval_seconds: int = 60):
    """后台 SLA 巡检：周期性对非终态任务跑 check-sla，超期自动升级。

    升级走 task_flow.check_sla 的状态机白名单，动作会写操作日志，
    看板事件流和周报自然可见。features.sla_patrol_enabled=false 可关。
    """
    import threading
    import time as _time

    def _loop():
        from config import get_config as _get_config
        from storage import get_storage as _get_storage
        from task_flow import TERMINAL_STATES, check_sla

        while True:
            _time.sleep(interval_seconds)
            try:
                config = _get_config()
                if not config.get("features.sla_check_enabled", True):
                    continue
                if config.get("features.sla_patrol_enabled", True) is False:
                    continue
                backend = config.get("storage.backend", "file")
                storage = _get_storage("tasks", {
                    "backend": backend,
                    "base_dir": config.get_path("tasks_dir")
                })
                for key in storage.list("*"):
                    task = storage.load(key)
                    if not task or task.get("state") in TERMINAL_STATES:
                        continue
                    try:
                        check_sla(task.get("task_id") or key)
                    except SystemExit:
                        continue
                    except Exception:  # pragma: no cover - 单任务异常不阻断巡检
                        logger.exception("SLA 巡检任务 %s 失败", key)
            except Exception:  # pragma: no cover - 巡检整体异常下轮重试
                logger.exception("SLA 巡检轮次失败")

    thread = threading.Thread(target=_loop, name="sla-patrol", daemon=True)
    thread.start()
    return thread


def serve_dashboard(host: str, port: int):
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    _sla_patrol_loop()
    print(f"OPC Dashboard listening on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nOPC Dashboard stopped")
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description="OPC Team 主从 agent 集成看板")
    subparsers = parser.add_subparsers(dest="command")

    summary_parser = subparsers.add_parser("summary", help="输出看板摘要 JSON")
    summary_parser.add_argument("--pretty", action="store_true", help="格式化输出")

    export_parser = subparsers.add_parser("export", help="导出看板摘要 JSON 文件")
    export_parser.add_argument("--output", help="输出路径")

    serve_parser = subparsers.add_parser("serve", help="启动本地看板服务")
    serve_parser.add_argument("--host", help="监听地址")
    serve_parser.add_argument("--port", type=int, help="监听端口")
    serve_parser.add_argument("--allow-remote", action="store_true", help="确认绑定非回环地址（看板无认证，慎用）")

    report_parser = subparsers.add_parser("report", help="生成作战周报 Markdown")
    report_parser.add_argument("--days", type=int, default=7, help="统计周期天数（默认 7）")
    report_parser.add_argument("--output", help="输出路径（默认打印到 stdout）")

    args = parser.parse_args()
    config = get_config()

    if args.command == "summary":
        payload = build_summary()
        if args.pretty:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(payload, ensure_ascii=False))
    elif args.command == "export":
        output = Path(args.output) if args.output else config.get_path("dashboard_dir") / "summary.json"
        final_path = export_summary(output)
        print(json.dumps({
            "success": True,
            "output": str(final_path),
            "generated_at": datetime.now().isoformat()
        }, ensure_ascii=False))
    elif args.command == "serve":
        host = args.host or config.get("dashboard.host", "127.0.0.1")
        if host not in ("127.0.0.1", "localhost", "::1") and not args.allow_remote:
            print(json.dumps({
                "success": False,
                "error": f"看板无认证，绑定非回环地址 {host} 会把全部写接口（建任务、改状态、改模型路由）暴露给网络；确认要这样做请显式加 --allow-remote"
            }, ensure_ascii=False))
            raise SystemExit(2)
        serve_dashboard(
            host=host,
            port=args.port or int(config.get("dashboard.port", 8765))
        )
    elif args.command == "report":
        markdown = build_weekly_report(days=max(1, min(args.days, 90)))
        if args.output:
            output = Path(args.output)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(markdown, encoding="utf-8")
            print(json.dumps({
                "success": True,
                "output": str(output),
                "generated_at": datetime.now().isoformat()
            }, ensure_ascii=False))
        else:
            print(markdown)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
