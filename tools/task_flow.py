#!/usr/bin/env python3
"""
task_flow.py - OPC Team 任务状态机

功能：
- 创建任务
- 任务定级（L1/L2/L3/L4）
- 状态流转（状态机约束）
- 进度上报
- SLA 检查与自动升级
"""

from datetime import datetime, timedelta
from enum import Enum
import argparse

from config import get_config
from runtime import (
    emit_json, emit_error, require_writable,
    generate_task_id, log_operation, operation_lock, validate_id
)
from storage import get_storage


# ==================== 枚举定义 ====================

class TaskLevel(str, Enum):
    L1 = "L1_SIMPLE"
    L2 = "L2_JUDGMENT"
    L3 = "L3_STRATEGY"
    L4 = "L4_DEBATE"


class TaskState(str, Enum):
    CREATED = "created"
    ASSESSED = "assessed"
    IN_STRATEGY = "in_strategy"
    IN_EXECUTION = "in_execution"
    IN_DEBATE = "in_debate"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"


# ==================== 状态转换规则 ====================

STATE_TRANSITIONS = {
    TaskState.CREATED: [TaskState.ASSESSED],
    TaskState.ASSESSED: [TaskState.IN_EXECUTION, TaskState.IN_STRATEGY, TaskState.IN_DEBATE],
    TaskState.IN_STRATEGY: [TaskState.IN_EXECUTION, TaskState.COMPLETED, TaskState.BLOCKED],
    TaskState.IN_EXECUTION: [TaskState.COMPLETED, TaskState.BLOCKED, TaskState.ESCALATED],
    TaskState.IN_DEBATE: [TaskState.IN_EXECUTION, TaskState.COMPLETED, TaskState.BLOCKED],
    TaskState.BLOCKED: [TaskState.IN_STRATEGY, TaskState.IN_EXECUTION, TaskState.ESCALATED],
    # escalated 不是死胡同：升级处理后可恢复执行，也可以显式取消。
    TaskState.ESCALATED: [TaskState.IN_EXECUTION, TaskState.CANCELLED],
}

# 终态：无出边，SLA 检查跳过。
TERMINAL_STATES = {TaskState.COMPLETED.value, TaskState.CANCELLED.value}

# SLA 时间限制
SLA_LIMITS = {
    TaskLevel.L1: timedelta(minutes=5),
    TaskLevel.L2: timedelta(minutes=30),
    TaskLevel.L3: timedelta(hours=2),
    TaskLevel.L4: timedelta(hours=4),
}


def _task_write_lock(config, task_id: str):
    """同一任务的读-改-写必须串行化，避免并发 CLI 更新互相覆盖。"""
    return operation_lock(config.get_path("tasks_dir") / f".{task_id}.lock")


# ==================== 核心功能 ====================

def create_task(title: str, ceo_input: str) -> str:
    """创建任务"""
    if not require_writable("创建任务"):
        return ""

    config = get_config()
    backend = config.get("storage.backend", "file")
    storage = get_storage("tasks", {"backend": backend, "base_dir": config.get_path("tasks_dir")})

    task_id = generate_task_id()

    task = {
        "task_id": task_id,
        "title": title,
        "ceo_input": ceo_input,
        "level": None,
        "state": TaskState.CREATED.value,
        "created_at": datetime.now().isoformat(),
        "updated_at": datetime.now().isoformat(),
        "actors": [],
        "progress": 0,
        "progress_log": [],
        "orchestration_profile": None,
        "recommended_sub_agents": [],
        "recommended_role_count": 1,
        "assessment_reason": None
    }

    storage.save(task_id, task)
    log_operation("create", task_id, "task", {"title": title})

    try:
        from agent_ops import get_main_agent_id, sync_agent_from_task
        sync_agent_from_task(task, agent_id=get_main_agent_id(), message=f"收到新任务：{title}")
    except (Exception, SystemExit):
        # sync_agent_from_task / sync_to_memory_md call emit_error which raises
        # SystemExit. SystemExit is not an Exception so a bare `except Exception`
        # leaks it past best-effort hooks and aborts the caller mid-stream.
        pass

    emit_json(True, task_id=task_id, message=f"任务 {task_id} 创建成功")
    return task_id


def assess_task(task_id: str, level: str, reason: str, agent_profile: str = None, actor: str = None):
    """任务定级"""
    task_id = validate_id(task_id, "task-id")
    # 预设角色名只做默认兜底，--actor 显式传入时记录实际操作者。
    actor = (actor or "").strip() or "COO魏明远"
    config = get_config()
    backend = config.get("storage.backend", "file")
    storage = get_storage("tasks", {"backend": backend, "base_dir": config.get_path("tasks_dir")})

    with _task_write_lock(config, task_id):
        task = storage.load(task_id)
        if not task:
            emit_error(f"任务 {task_id} 不存在")
            return

        if task["state"] != TaskState.CREATED.value:
            emit_error(f"任务状态必须是 created，当前是 {task['state']}")
            return

        if not require_writable("任务定级"):
            return

        # 标准化 level 格式；非法定级直接拒绝，避免落库后 SLA 检查静默失效
        level_map = {
            "L1": TaskLevel.L1.value,
            "L2": TaskLevel.L2.value,
            "L3": TaskLevel.L3.value,
            "L4": TaskLevel.L4.value,
        }
        if level not in level_map:
            emit_error(f"非法定级 {level}，可选值：{', '.join(level_map)}")
            return
        task["level"] = level_map[level]
        task["state"] = TaskState.ASSESSED.value
        task["updated_at"] = datetime.now().isoformat()
        task["assessment_reason"] = reason
        task["actors"].append({
            "actor": actor,
            "action": "定级",
            "level": level,
            "orchestration_profile": agent_profile,
            "reason": reason,
            "timestamp": datetime.now().isoformat()
        })

        try:
            from agent_ops import describe_orchestration_plan
            plan = describe_orchestration_plan(
                task=task,
                requested_profile=agent_profile,
                reason=reason
            )
            task["orchestration_profile"] = plan["profile_id"]
            task["recommended_sub_agents"] = plan["selected_sub_agent_ids"]
            task["recommended_role_count"] = plan["selected_role_count"]
        except (Exception, SystemExit):
            if agent_profile:
                task["orchestration_profile"] = agent_profile

        storage.save(task_id, task)
    log_operation("assess", task_id, "task", {"level": level, "reason": reason})

    try:
        from agent_ops import sync_agent_from_task
        sync_agent_from_task(task, actor=actor, message=f"完成任务定级：{reason}")
    except (Exception, SystemExit):
        # sync_agent_from_task / sync_to_memory_md call emit_error which raises
        # SystemExit. SystemExit is not an Exception so a bare `except Exception`
        # leaks it past best-effort hooks and aborts the caller mid-stream.
        pass

    try:
        from agent_ops import get_main_agent_id, sync_agent_from_task
        sync_agent_from_task(task, agent_id=get_main_agent_id(), message=f"主 agent 完成任务定级：{reason}")
    except (Exception, SystemExit):
        # sync_agent_from_task / sync_to_memory_md call emit_error which raises
        # SystemExit. SystemExit is not an Exception so a bare `except Exception`
        # leaks it past best-effort hooks and aborts the caller mid-stream.
        pass

    emit_json(
        True,
        task_id=task_id,
        level=level,
        orchestration_profile=task.get("orchestration_profile"),
        recommended_sub_agents=task.get("recommended_sub_agents", []),
        recommended_role_count=task.get("recommended_role_count", 1),
        message=f"任务 {task_id} 定级为 {level}"
    )


def transition_state(task_id: str, to_state: str, actor: str):
    """状态流转"""
    task_id = validate_id(task_id, "task-id")
    config = get_config()
    backend = config.get("storage.backend", "file")
    storage = get_storage("tasks", {"backend": backend, "base_dir": config.get_path("tasks_dir")})

    with _task_write_lock(config, task_id):
        task = storage.load(task_id)
        if not task:
            emit_error(f"任务 {task_id} 不存在")
            return

        from_state = task["state"]

        # 验证状态转换是否合法
        allowed_states = STATE_TRANSITIONS.get(TaskState(from_state), [])
        allowed_state_values = [s.value for s in allowed_states]
        if to_state not in allowed_state_values:
            allowed_list = ", ".join(allowed_state_values)
            emit_error(f"非法状态转换: {from_state} -> {to_state}。允许的目标状态: {allowed_list}")
            return

        # L3 及以上任务完成前必须有决策履历，且履历不能是「全证伪 + 回填失败」
        # 的死决策，否则门禁只拦「没写过决策」拦不住「决策已被推翻」。
        if to_state == TaskState.COMPLETED.value and task.get("level") in (TaskLevel.L3.value, TaskLevel.L4.value):
            decision_storage = get_storage("decisions", {
                "backend": config.get("storage.backend", "file"),
                "base_dir": config.get_path("decisions_dir")
            })
            task_decisions = decision_storage.list(f"{task_id}_D*")
            if not task_decisions:
                emit_error("L3 及以上任务必须创建决策履历才能完成")
                return
            has_live_decision = False
            for key in task_decisions:
                decision = decision_storage.load(key)
                if not decision:
                    continue
                if decision.get("result") and decision["result"].get("outcome") == "失败":
                    continue
                assumptions = decision.get("assumptions") or []
                falsified = [a for a in assumptions if a.get("status") == "证伪"]
                if assumptions and len(falsified) == len(assumptions):
                    continue
                has_live_decision = True
                break
            if not has_live_decision:
                emit_error("L3/L4 决策履历已全部证伪或回填失败，请重新决策后再完成任务")
                return

        if not require_writable("状态流转"):
            return

        task["state"] = to_state
        if to_state == TaskState.COMPLETED.value and task.get("progress", 0) < 100:
            # 完成态自动收敛到 100%，避免状态与进度语义不一致。
            task["progress"] = 100
            task["progress_log"].append({
                "message": "任务完成",
                "progress": 100,
                "timestamp": datetime.now().isoformat()
            })
        task["updated_at"] = datetime.now().isoformat()
        task["actors"].append({
            "actor": actor,
            "action": f"状态流转: {from_state} -> {to_state}",
            "timestamp": datetime.now().isoformat()
        })

        storage.save(task_id, task)
    log_operation("transition", task_id, "task", {"from": from_state, "to": to_state, "actor": actor})

    try:
        from agent_ops import sync_agent_from_task
        sync_agent_from_task(task, actor=actor, message=f"状态流转至 {to_state}")
    except (Exception, SystemExit):
        # sync_agent_from_task / sync_to_memory_md call emit_error which raises
        # SystemExit. SystemExit is not an Exception so a bare `except Exception`
        # leaks it past best-effort hooks and aborts the caller mid-stream.
        pass

    # 如果开启了 auto_sync_memory 且任务完成，同步到 MEMORY.md。
    # 同步结果内嵌到本次 transition 的 JSON 输出里，保持 stdout 单 JSON 对象契约。
    sync_result = None
    if to_state == TaskState.COMPLETED.value and config.get("features.auto_sync_memory", False):
        try:
            from memory_sync import write_memory_entry
            sync_result = {"success": True, **write_memory_entry(task_id)}
        except (Exception, SystemExit):
            sync_result = {"success": False, "error": "记忆同步失败"}

    extra = {"memory_sync": sync_result} if sync_result is not None else {}
    emit_json(True, task_id=task_id, from_state=from_state, to_state=to_state,
              message=f"任务 {task_id} 状态已更新", **extra)


def report_progress(task_id: str, message: str, progress: int, agent_id: str = None):
    """上报进度"""
    task_id = validate_id(task_id, "task-id")
    if not 0 <= progress <= 100:
        emit_error("进度百分比必须在 0-100 之间")

    config = get_config()
    backend = config.get("storage.backend", "file")
    storage = get_storage("tasks", {"backend": backend, "base_dir": config.get_path("tasks_dir")})

    with _task_write_lock(config, task_id):
        task = storage.load(task_id)
        if not task:
            emit_error(f"任务 {task_id} 不存在")
            return

        if task["state"] == TaskState.COMPLETED.value and progress < 100:
            emit_error("已完成任务不能回退到 100% 以下进度")
            return

        if task["state"] in (TaskState.CANCELLED.value, TaskState.ESCALATED.value):
            emit_error(f"任务状态为 {task['state']}，不能上报进度")
            return

        if not require_writable("进度上报"):
            return

        task["progress"] = progress
        task["updated_at"] = datetime.now().isoformat()
        task["progress_log"].append({
            "message": message,
            "progress": progress,
            "timestamp": datetime.now().isoformat()
        })

        storage.save(task_id, task)
    log_operation("progress", task_id, "task", {"message": message, "progress": progress})

    if agent_id:
        try:
            from agent_ops import sync_agent_from_task
            sync_agent_from_task(task, agent_id=agent_id, message=message)
        except (Exception, SystemExit):
            pass

    # 生成进度条
    bar_length = 10
    filled = int(bar_length * progress / 100)
    bar = "▓" * filled + "░" * (bar_length - filled)

    emit_json(True, task_id=task_id, progress=progress, bar=f"{bar} {progress}%", message=message)


def get_status(task_id: str):
    """查询任务状态"""
    task_id = validate_id(task_id, "task-id")
    config = get_config()
    backend = config.get("storage.backend", "file")
    storage = get_storage("tasks", {"backend": backend, "base_dir": config.get_path("tasks_dir")})

    task = storage.load(task_id)
    if not task:
        emit_error(f"任务 {task_id} 不存在")
        return

    try:
        created_at = datetime.fromisoformat(task["created_at"])
    except (KeyError, TypeError, ValueError):
        emit_error(f"任务 {task_id} 的 created_at 字段缺失或非法")
        return
    elapsed = datetime.now() - created_at
    try:
        level = TaskLevel(task["level"]) if task["level"] else None
    except ValueError:
        level = None
    sla_limit = SLA_LIMITS.get(level) if level else None
    sla_status = "正常"

    if config.get("features.sla_check_enabled", True) and sla_limit:
        if elapsed > sla_limit:
            if elapsed > sla_limit * 2:
                sla_status = "严重超期"
            else:
                sla_status = "超期"

    emit_json(True, task=task, elapsed_minutes=int(elapsed.total_seconds() / 60), sla_status=sla_status)


def check_sla(task_id: str):
    """检查 SLA 并自动升级。

    每条路径都输出带状态字段的 JSON：
    - action=skipped / reason=sla_check_disabled：SLA 检查已关闭
    - 任务不存在：emit_error（success=false，退出码 1）
    - action=none / reason=terminal_or_escalated：任务已完成/已取消/已升级
    - action=none / reason=not_assessed：任务未定级，无 SLA 限制
    - action=none / sla_status=正常|超期：未达自动升级阈值（2 倍 SLA）
    - action=escalated：已自动升级
    """
    config = get_config()

    if not config.get("features.sla_check_enabled", True):
        emit_json(True, task_id=task_id, action="skipped", reason="sla_check_disabled",
                  message="SLA 检查已关闭（features.sla_check_enabled=false）")
        return

    backend = config.get("storage.backend", "file")
    storage = get_storage("tasks", {"backend": backend, "base_dir": config.get_path("tasks_dir")})

    with _task_write_lock(config, task_id):
        task = storage.load(task_id)
        if not task:
            emit_error(f"任务 {task_id} 不存在")
            return

        if task["state"] in [*TERMINAL_STATES, TaskState.ESCALATED.value]:
            emit_json(True, task_id=task_id, action="none", reason="terminal_or_escalated",
                      state=task["state"], message=f"任务 {task_id} 状态为 {task['state']}，无需 SLA 检查")
            return

        try:
            created_at = datetime.fromisoformat(task["created_at"])
        except (KeyError, TypeError, ValueError):
            emit_error(f"任务 {task_id} 的 created_at 字段缺失或非法")
            return
        elapsed = datetime.now() - created_at
        elapsed_minutes = int(elapsed.total_seconds() / 60)
        try:
            level = TaskLevel(task["level"]) if task["level"] else None
        except ValueError:
            level = None

        if not level:
            emit_json(True, task_id=task_id, action="none", reason="not_assessed",
                      message=f"任务 {task_id} 未定级，无 SLA 限制")
            return

        sla_limit = SLA_LIMITS[level]

        if elapsed > sla_limit * 2:
            # 超期 2 倍自动升级。升级和手动流转走同一张白名单：只有
            # in_execution / blocked 这两个有 escalated 出边的状态才允许，
            # created / assessed 等状态不会被绕过状态机强制升级。
            current_state = task["state"]
            allowed_targets = [s.value for s in STATE_TRANSITIONS.get(TaskState(current_state), [])]
            if TaskState.ESCALATED.value not in allowed_targets:
                emit_json(True, task_id=task_id, action="none", reason="escalation_not_allowed",
                          state=current_state, elapsed_minutes=elapsed_minutes,
                          message=f"任务 {task_id} 状态为 {current_state}，该状态不允许自动升级")
                return

            if not require_writable("SLA 自动升级"):
                return

            task["state"] = TaskState.ESCALATED.value
            task["updated_at"] = datetime.now().isoformat()
            task["actors"].append({
                "actor": "System",
                "action": "自动升级",
                "reason": f"SLA 超期 {elapsed_minutes} 分钟",
                "timestamp": datetime.now().isoformat()
            })
            storage.save(task_id, task)
            log_operation("escalate", task_id, "task", {"reason": "SLA超期"})

            emit_json(True, task_id=task_id, action="escalated", elapsed_minutes=elapsed_minutes,
                      message=f"任务 {task_id} 因 SLA 超期已自动升级")
            return

        sla_status = "超期" if elapsed > sla_limit else "正常"
        emit_json(True, task_id=task_id, action="none", reason="within_escalation_threshold",
                  sla_status=sla_status, elapsed_minutes=elapsed_minutes,
                  message=f"任务 {task_id} SLA 状态：{sla_status}，未达自动升级阈值")


# ==================== CLI 入口 ====================

def main():
    parser = argparse.ArgumentParser(description="OPC Team 任务状态机")
    subparsers = parser.add_subparsers(dest="command", help="命令")

    # create
    create_parser = subparsers.add_parser("create", help="创建任务")
    create_parser.add_argument("--title", required=True, help="任务标题")
    create_parser.add_argument("--ceo-input", required=True, help="CEO 输入")

    # assess
    assess_parser = subparsers.add_parser("assess", help="任务定级")
    assess_parser.add_argument("--task-id", required=True, help="任务ID")
    assess_parser.add_argument("--level", required=True, choices=["L1", "L2", "L3", "L4"], help="任务级别")
    assess_parser.add_argument("--reason", required=True, help="定级原因")
    assess_parser.add_argument("--agent-profile", choices=["daily", "important", "full"], help="显式指定编组档位")
    assess_parser.add_argument("--actor", help="操作者（默认 COO魏明远）")

    # transition
    transition_parser = subparsers.add_parser("transition", help="状态流转")
    transition_parser.add_argument("--task-id", required=True, help="任务ID")
    transition_parser.add_argument("--to", required=True, help="目标状态")
    transition_parser.add_argument("--actor", required=True, help="操作者")

    # progress
    progress_parser = subparsers.add_parser("progress", help="上报进度")
    progress_parser.add_argument("--task-id", required=True, help="任务ID")
    progress_parser.add_argument("--message", required=True, help="进度消息")
    progress_parser.add_argument("--progress", type=int, required=True, help="进度百分比")
    progress_parser.add_argument("--agent-id", help="上报进度的 agent ID（可选，用于同步 agent 看板状态）")

    # status
    status_parser = subparsers.add_parser("status", help="查询状态")
    status_parser.add_argument("--task-id", required=True, help="任务ID")

    # check-sla
    sla_parser = subparsers.add_parser("check-sla", help="检查SLA")
    sla_parser.add_argument("--task-id", required=True, help="任务ID")

    args = parser.parse_args()

    if args.command == "create":
        create_task(args.title, args.ceo_input)
    elif args.command == "assess":
        assess_task(args.task_id, args.level, args.reason, agent_profile=args.agent_profile, actor=args.actor)
    elif args.command == "transition":
        transition_state(args.task_id, args.to, args.actor)
    elif args.command == "progress":
        report_progress(args.task_id, args.message, args.progress, args.agent_id)
    elif args.command == "status":
        get_status(args.task_id)
    elif args.command == "check-sla":
        check_sla(args.task_id)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
