#!/usr/bin/env python3
"""
memory_sync.py - OPC Team 三级记忆系统

功能：
- L0 即时记忆（当前会话）
- L1 短期记忆（任务摘要）
- L2 长期记忆（跨会话沉淀）
- 压缩提纯（L0 → L1）
- 归档沉淀（L1 → L2）
- 同步到 MEMORY.md
"""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, List
import argparse

from config import get_config
from runtime import (
    emit_json, emit_error, require_writable, log_operation,
    atomic_write_text, operation_lock, validate_id
)
from storage import get_storage


# ==================== 工具函数 ====================

def _sanitize_memory_text(text: str) -> str:
    """压平换行，防止用户可控文本在 MEMORY.md 里注入 Markdown 结构。"""
    import re as _re
    return _re.sub(r"[\r\n]+", " ", str(text))


def get_memory_dir() -> Path:
    """获取记忆目录"""
    memory_dir = get_config().get_path("memory_dir")
    memory_dir.mkdir(parents=True, exist_ok=True)
    return memory_dir


def _memory_lock():
    """L1/L2/MEMORY.md 是跨任务共享文件，读写统一走 data_dir 级锁。"""
    return operation_lock(get_config().get_path("data_dir") / ".memory.lock")


def get_memory_file() -> Path:
    """获取 MEMORY.md 文件路径"""
    return get_config().get_path("data_dir") / "MEMORY.md"


def load_l0_memory(task_id: str) -> List[str]:
    """加载 L0 即时记忆"""
    task_id = validate_id(task_id, "task-id")
    l0_file = get_memory_dir() / f"L0_{task_id}.json"
    if not l0_file.exists():
        return []

    try:
        with open(l0_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError:
        emit_error(f"L0 记忆文件损坏，请手动修复或删除: {l0_file}")
        return []
    return data.get("entries", []) if isinstance(data, dict) else []


def save_l0_memory(task_id: str, entries: List[str]):
    """保存 L0 即时记忆"""
    task_id = validate_id(task_id, "task-id")
    l0_file = get_memory_dir() / f"L0_{task_id}.json"
    atomic_write_text(l0_file, json.dumps({
        "task_id": task_id,
        "entries": entries,
        "updated_at": datetime.now().isoformat()
    }, ensure_ascii=False, indent=2))


def load_l1_memory() -> Dict:
    """加载 L1 短期记忆"""
    l1_file = get_memory_dir() / "L1_short_term.json"
    if not l1_file.exists():
        return {}

    try:
        with open(l1_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError:
        emit_error(f"L1 记忆文件损坏，请手动修复或删除: {l1_file}")
        return {}
    return data if isinstance(data, dict) else {}


def save_l1_memory(l1_data: Dict):
    """保存 L1 短期记忆"""
    l1_file = get_memory_dir() / "L1_short_term.json"
    atomic_write_text(l1_file, json.dumps(l1_data, ensure_ascii=False, indent=2))


def load_l2_memory() -> Dict:
    """加载 L2 长期记忆"""
    l2_file = get_memory_dir() / "L2_long_term.json"
    if not l2_file.exists():
        return {
            "CEO偏好": [],
            "方法论": [],
            "避坑指南": [],
            "成功案例": []
        }

    try:
        with open(l2_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError:
        emit_error(f"L2 记忆文件损坏，请手动修复或删除: {l2_file}")
        return {}
    return data if isinstance(data, dict) else {
        "CEO偏好": [],
        "方法论": [],
        "避坑指南": [],
        "成功案例": []
    }


def save_l2_memory(l2_data: Dict):
    """保存 L2 长期记忆"""
    l2_file = get_memory_dir() / "L2_long_term.json"
    atomic_write_text(l2_file, json.dumps(l2_data, ensure_ascii=False, indent=2))


def init_memory_system():
    """初始化记忆系统"""
    config = get_config()
    config.ensure_dirs()

    memory_file = get_memory_file()
    if not memory_file.exists():
        with open(memory_file, "w", encoding="utf-8") as f:
            f.write("# OPC Team Memory\n")

    if not (get_memory_dir() / "L1_short_term.json").exists():
        save_l1_memory({})

    if not (get_memory_dir() / "L2_long_term.json").exists():
        save_l2_memory({
            "CEO偏好": [],
            "方法论": [],
            "避坑指南": [],
            "成功案例": []
        })

    log_operation("init_memory_system", "system", "memory", {"memory_file": str(memory_file)})

    emit_json(True, memory_dir=str(get_memory_dir()), memory_file=str(memory_file), message="记忆系统初始化成功")


# ==================== 核心功能 ====================

def write_l0(task_id: str, content: str):
    """写入 L0 即时记忆"""
    if not require_writable("写入L0"):
        return

    task_id = validate_id(task_id, "task-id")
    with operation_lock(get_memory_dir() / f".L0_{task_id}.lock"):
        entries = load_l0_memory(task_id)
        entries.append({
            "content": content,
            "timestamp": datetime.now().isoformat()
        })
        save_l0_memory(task_id, entries)

    log_operation("write_l0", f"L0_{task_id}", "memory", {"task_id": task_id})

    emit_json(True, level="L0", task_id=task_id, entries_count=len(entries), message="L0 即时记忆写入成功")


def compress_to_l1(task_id: str, summary: str):
    """压缩提纯到 L1"""
    task_id = validate_id(task_id, "task-id")
    if not require_writable("压缩到L1"):
        return

    with _memory_lock():
        l1_data = load_l1_memory()

        l1_data[task_id] = {
            "summary": summary,
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat()
        }

        save_l1_memory(l1_data)

        # 清理 L0
        l0_file = get_memory_dir() / f"L0_{task_id}.json"
        if l0_file.exists():
            l0_file.unlink()

    log_operation("compress_to_l1", f"L1_{task_id}", "memory", {"task_id": task_id})

    emit_json(True, level="L1", task_id=task_id, message="L0 已压缩提纯到 L1，L0 已清理")


def archive_to_l2(category: str, content: str):
    """归档到 L2 长期记忆"""
    valid_categories = ["CEO偏好", "方法论", "避坑指南", "成功案例"]
    if category not in valid_categories:
        emit_error(f"无效分类，必须是: {', '.join(valid_categories)}")
        return

    if not require_writable("归档到L2"):
        return

    with _memory_lock():
        l2_data = load_l2_memory()

        l2_data[category].append({
            "content": content,
            "archived_at": datetime.now().isoformat()
        })

        save_l2_memory(l2_data)
    log_operation("archive_to_l2", f"L2_{category}", "memory", {"category": category})

    emit_json(True, level="L2", category=category, message=f"已归档到 L2 长期记忆 - {category}")


def read_memory(level: str, task_id: Optional[str] = None, category: Optional[str] = None):
    """读取记忆"""
    if level == "L0":
        if not task_id:
            emit_error("L0 需要指定 task_id")
            return

        entries = load_l0_memory(task_id)
        emit_json(True, level="L0", task_id=task_id, entries=entries)

    elif level == "L1":
        l1_data = load_l1_memory()

        if task_id:
            result = l1_data.get(task_id)
            emit_json(True, level="L1", task_id=task_id, data=result)
        else:
            emit_json(True, level="L1", data=l1_data)

    elif level == "L2":
        l2_data = load_l2_memory()

        if category:
            result = l2_data.get(category, [])
            emit_json(True, level="L2", category=category, data=result)
        else:
            emit_json(True, level="L2", data=l2_data)


def build_memory_entry(task_id: str) -> str:
    """构建某个任务的 MEMORY.md 条目（摘要 + 决策履历）。

    决策履历通过 storage 抽象读取，文件后端与 SQLite 后端行为一致。
    """
    task_id = validate_id(task_id, "task-id")
    l1_data = load_l1_memory()
    task_summary = _sanitize_memory_text(l1_data.get(task_id, {}).get("summary", "无摘要") if isinstance(l1_data.get(task_id), dict) else "无摘要")

    config = get_config()
    backend = config.get("storage.backend", "file")
    storage = get_storage("decisions", {"backend": backend, "base_dir": config.get_path("decisions_dir")})

    decisions = []
    for key in sorted(storage.list(f"{task_id}_*")):
        dec = storage.load(key)
        if dec:
            decisions.append(
                f"- 决策 #{dec.get('decision_id')}: "
                f"{_sanitize_memory_text(dec.get('title', ''))} → {_sanitize_memory_text(dec.get('chosen', ''))}"
            )

    entry = f"## 任务 {task_id} ({datetime.now().strftime('%Y-%m-%d')})\n\n"
    entry += f"**摘要**: {task_summary}\n"

    if decisions:
        entry += "\n**决策履历**:\n"
        entry += "\n".join(decisions) + "\n"

    return entry


def write_memory_entry(task_id: str) -> Dict:
    """把任务条目写入 MEMORY.md（按 task_id 幂等：已有条目则替换，否则追加）。

    返回结果字典，不输出 JSON。供 task_flow 等调用方内嵌结果使用。
    """
    task_id = validate_id(task_id, "task-id")
    memory_file = get_memory_file()
    memory_file.parent.mkdir(parents=True, exist_ok=True)

    entry = build_memory_entry(task_id)

    with _memory_lock():
        content = memory_file.read_text(encoding="utf-8") if memory_file.exists() else ""

        # 匹配同一任务的旧条目：从 "## 任务 {task_id} (" 到下一个 "## " 标题或文件结尾。
        pattern = re.compile(
            rf"^## 任务 {re.escape(task_id)} \(.*?(?=^## |\Z)",
            re.MULTILINE | re.DOTALL
        )
        replaced = bool(pattern.search(content))

        if replaced:
            content = pattern.sub(lambda _m: entry + "\n", content, count=1)
        else:
            if content and not content.endswith("\n"):
                content += "\n"
            content += "\n" + entry

        atomic_write_text(memory_file, content)

    log_operation("sync_to_memory_md", task_id, "memory", {"task_id": task_id, "replaced": replaced})

    return {"task_id": task_id, "file": str(memory_file), "replaced": replaced}


def sync_to_memory_md(task_id: str):
    """同步到 MEMORY.md。"""
    if not require_writable("同步记忆"):
        return

    result = write_memory_entry(task_id)

    emit_json(True, **result, message=f"任务 {task_id} 已同步到 MEMORY.md")


# ==================== CLI 入口 ====================

def main():
    parser = argparse.ArgumentParser(description="OPC Team 三级记忆系统")
    subparsers = parser.add_subparsers(dest="command", help="命令")

    # init 命令
    subparsers.add_parser("init", help="初始化记忆系统")

    # write 命令
    write_parser = subparsers.add_parser("write", help="写入 L0 即时记忆")
    write_parser.add_argument("--level", required=True, choices=["L0"], help="记忆级别")
    write_parser.add_argument("--task-id", required=True, help="任务ID")
    write_parser.add_argument("--content", required=True, help="记忆内容")

    # compress 命令
    compress_parser = subparsers.add_parser("compress", help="压缩提纯到 L1")
    compress_parser.add_argument("--task-id", required=True, help="任务ID")
    compress_parser.add_argument("--summary", required=True, help="摘要")

    # archive 命令
    archive_parser = subparsers.add_parser("archive", help="归档到 L2")
    archive_parser.add_argument("--category", required=True, help="分类")
    archive_parser.add_argument("--content", required=True, help="内容")

    # read 命令
    read_parser = subparsers.add_parser("read", help="读取记忆")
    read_parser.add_argument("--level", required=True, choices=["L0", "L1", "L2"], help="记忆级别")
    read_parser.add_argument("--task-id", help="任务ID（L0/L1）")
    read_parser.add_argument("--category", help="分类（L2）")

    # sync 命令
    sync_parser = subparsers.add_parser("sync", help="同步到 MEMORY.md")
    sync_parser.add_argument("--task-id", required=True, help="任务ID")

    args = parser.parse_args()

    if args.command == "init":
        init_memory_system()
    elif args.command == "write":
        write_l0(args.task_id, args.content)
    elif args.command == "compress":
        compress_to_l1(args.task_id, args.summary)
    elif args.command == "archive":
        archive_to_l2(args.category, args.content)
    elif args.command == "read":
        read_memory(args.level, args.task_id, args.category)
    elif args.command == "sync":
        sync_to_memory_md(args.task_id)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
