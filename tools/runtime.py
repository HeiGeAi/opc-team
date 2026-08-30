#!/usr/bin/env python3
"""
runtime.py - OPC Team 统一运行时

功能：
- 统一的 JSON 输出
- 统一的错误处理
- 只读模式检查
- 原子 ID 生成
- 统一日志
"""

import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict

from config import get_config

# ID 白名单：只允许字母、数字、下划线、连字符。
# 路径分隔符（/）和 .. 会让存储键落到数据目录之外；glob 元字符（* ? [ ]）
# 会让按 ID 查找时跨界匹配。decision_log 原有的校验推广到所有工具共用。
VALID_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


def validate_id(value: str, field: str) -> str:
    """校验 ID 输入，含非法字符直接报错退出。"""
    value = (value or "").strip()
    if not VALID_ID_PATTERN.match(value):
        emit_error(f"{field} 含非法字符，只允许字母、数字、下划线、连字符: {value!r}")
    return value


def atomic_write_text(path: Path, content: str, mode: int = 0o644) -> None:
    """原子写文本文件：同目录临时文件 + fsync + os.replace。

    进程在任何时刻被杀，目标路径要么是旧内容要么是新内容，不会出现半截文件；
    os.replace 直接替换目标目录项，不会跟随已存在的 symlink 写入目标文件。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

# In-process serialisation. fcntl.flock() guards cross-process access but its
# behaviour for separate file descriptors held by threads in the same process
# is platform-dependent (observed flaky on macOS / Python 3.9). The thread lock
# below covers the within-process case so reserve_id() is safe under both
# threading and multi-process load.
_counter_thread_locks: Dict[str, threading.Lock] = {}
_counter_thread_locks_guard = threading.Lock()


def _get_counter_thread_lock(counter_type: str) -> threading.Lock:
    with _counter_thread_locks_guard:
        lock = _counter_thread_locks.get(counter_type)
        if lock is None:
            lock = threading.Lock()
            _counter_thread_locks[counter_type] = lock
        return lock

HAS_FILELOCK = False
try:
    import fcntl
    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False
    try:
        import filelock
        HAS_FILELOCK = True
    except ImportError:
        HAS_FILELOCK = False


# ==================== 统一输出 ====================

def emit_json(success: bool, **kwargs) -> None:
    """统一 JSON 输出"""
    result = {"success": success}
    result.update(kwargs)
    print(json.dumps(result, ensure_ascii=False))


def emit_error(message: str, **kwargs) -> None:
    """统一错误输出"""
    result = {"success": False, "error": message}
    result.update(kwargs)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(1)


def lock_file(file_obj, shared: bool = False):
    """跨平台文件锁。"""
    if HAS_FCNTL:
        lock_type = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(file_obj.fileno(), lock_type)
    elif HAS_FILELOCK:
        import filelock
        lock_path = str(file_obj.name) + ".lock"
        lock = filelock.FileLock(lock_path)
        lock.acquire()
        setattr(file_obj, "_opc_lock", lock)


def unlock_file(file_obj):
    """跨平台解锁。"""
    if HAS_FCNTL:
        fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)
    elif HAS_FILELOCK:
        lock = getattr(file_obj, "_opc_lock", None)
        if lock is not None:
            lock.release()
            delattr(file_obj, "_opc_lock")


@contextmanager
def operation_lock(lock_path: Path):
    """对一段读-改-写操作加锁，避免单独 load/save 锁导致更新丢失。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as f:
        lock_file(f)
        try:
            yield
        finally:
            unlock_file(f)


# ==================== 只读模式检查 ====================

def require_writable(operation: str = "操作") -> bool:
    """检查是否允许写操作，只读模式下拒绝。

    兼容两种配置写法：推荐的 features.readonly_mode 和顶层 readonly_mode。
    """
    config = get_config()
    if config.get("features.readonly_mode", False) or config.get("readonly_mode", False):
        emit_error(f"{operation}在只读模式下被拒绝（readonly_mode=true）")
        return False
    return True


# ==================== 原子 ID 生成 ====================

def get_counter_path(counter_type: str) -> Path:
    """获取计数器文件路径"""
    config = get_config()
    data_dir = config.get_path("data_dir")
    counter_dir = data_dir / ".counters"
    counter_dir.mkdir(parents=True, exist_ok=True)
    return counter_dir / f"{counter_type}_counter"


def reserve_id(prefix: str, counter_type: str) -> str:
    """
    原子方式预留 ID，避免并发冲突。

    三层保障：
    - 进程内：threading.Lock 保证同一进程多线程串行。
    - 进程间：flock 加在独立的 .lock sidecar 上（数据文件本身会被原子
      替换，锁在会被换掉的 inode 上等于没锁）。
    - 落盘：锁内 atomic_write_text 原子替换，崩溃不会留半截计数器；
      计数器丢失时按现有实体重建序号，避免 ID 回退重号覆盖旧记录。
    """
    counter_file = get_counter_path(counter_type)
    lock_path = Path(str(counter_file) + ".lock")

    with _get_counter_thread_lock(counter_type):
        with open(lock_path, "a+", encoding="utf-8") as lock_f:
            lock_file(lock_f)
            try:
                current = 0
                raw = counter_file.read_text(encoding="utf-8").strip() if counter_file.exists() else ""
                try:
                    # 文件缺失或内容为空同样走恢复：发号不能只信计数器文件
                    current = int(raw) if raw else _recover_counter_value(counter_type)
                except ValueError:
                    current = _recover_counter_value(counter_type)
                next_id = current + 1
                atomic_write_text(counter_file, str(next_id))
            finally:
                unlock_file(lock_f)

    return f"{prefix}{next_id:03d}"


def _recover_counter_value(counter_type: str) -> int:
    """按计数器类型扫描现有实体，返回已用的最大序号。

    tasks/assignments 的存储键是纯 ID（T001.json），decisions/risks 的键
    是 {task_id}_{id}（T001_D001.json），两种形状都要扫；sqlite 后端数据
    在 opc.db 里，同样要查。
    """
    config = get_config()
    dir_key = {
        "tasks": "tasks_dir",
        "decisions": "decisions_dir",
        "risks": "risks_dir",
        "assignments": "assignments_dir",
    }.get(counter_type)
    prefix = {"tasks": "T", "decisions": "D", "risks": "R", "assignments": "A"}.get(counter_type, "")
    if not dir_key:
        return 0

    # 形状一：T001.json；形状二：T001_D001.json（键带任务前缀）
    stem_pattern = re.compile(rf"^(?:[A-Za-z0-9_-]+_)?{prefix}(\d+)$")
    max_seq = 0

    try:
        target_dir = config.get_path(dir_key)
    except ValueError:
        target_dir = None
    if target_dir and target_dir.exists():
        for path in target_dir.rglob("*.json"):
            match = stem_pattern.match(path.stem)
            if match:
                max_seq = max(max_seq, int(match.group(1)))

    # sqlite 后端：从 opc.db 的对应 namespace 里扫键
    try:
        backend = config.get("storage.backend", "file")
    except Exception:
        backend = "file"
    if backend == "sqlite":
        import sqlite3
        db_path = config.get_path("data_dir") / "opc.db"
        if db_path.exists():
            try:
                conn = sqlite3.connect(db_path)
                rows = conn.execute(
                    "SELECT key FROM opc_data WHERE key LIKE ?",
                    (f"{counter_type}::%",)
                ).fetchall()
                conn.close()
                for (key,) in rows:
                    bare = key.split("::", 1)[1] if "::" in key else key
                    tail = bare.rsplit("_", 1)[-1] if "_" in bare else bare
                    match = re.match(rf"^{prefix}(\d+)$", tail)
                    if match:
                        max_seq = max(max_seq, int(match.group(1)))
            except sqlite3.Error:
                pass

    return max_seq


def generate_task_id() -> str:
    """生成任务 ID"""
    return reserve_id("T", "tasks")


def generate_decision_id() -> str:
    """生成决策 ID"""
    return reserve_id("D", "decisions")


def generate_risk_id() -> str:
    """生成风险 ID"""
    return reserve_id("R", "risks")


def generate_assignment_id() -> str:
    """生成派发任务 ID"""
    return reserve_id("A", "assignments")


# ==================== 统一日志 ====================

def get_log_dir() -> Path:
    """获取日志目录"""
    config = get_config()
    log_dir = config.get_path("logs_dir")
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def log_operation(operation: str, entity_id: str, entity_type: str, details: Dict) -> None:
    """
    统一日志记录

    Args:
        operation: 操作类型 (create, update, delete, transition, etc.)
        entity_id: 实体 ID (task_id, decision_id, risk_id)
        entity_type: 实体类型 (task, decision, risk)
        details: 详细信息
    """
    log_file = get_log_dir() / f"{datetime.now().strftime('%Y-%m-%d')}.log"
    log_entry = {
        "timestamp": datetime.now().isoformat(),
        "operation": operation,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "details": details
    }
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
