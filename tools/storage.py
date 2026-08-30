#!/usr/bin/env python3
"""
storage.py - OPC Team 存储抽象层

功能：
- 统一的存储接口
- 支持两种后端：文件系统（默认）/ SQLite
- 跨平台文件锁
- 自动备份
"""

import json
import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional, Dict, List, Any
from datetime import datetime


# 跨平台文件锁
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


class Storage(ABC):
    """存储接口基类"""

    @abstractmethod
    def save(self, key: str, data: Dict) -> None:
        """保存数据"""
        pass

    @abstractmethod
    def load(self, key: str) -> Optional[Dict]:
        """加载数据"""
        pass

    @abstractmethod
    def list(self, pattern: str = "*") -> List[str]:
        """列出所有键"""
        pass

    @abstractmethod
    def delete(self, key: str) -> bool:
        """删除数据"""
        pass

    @abstractmethod
    def exists(self, key: str) -> bool:
        """检查键是否存在"""
        pass


class FileStorage(Storage):
    """文件系统存储"""

    def __init__(self, base_dir: Path, use_lock: bool = True, auto_backup: bool = False):
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.use_lock = use_lock and (HAS_FCNTL or HAS_FILELOCK)
        self.auto_backup = auto_backup

    def _get_file_path(self, key: str) -> Path:
        """获取文件路径。

        key 只允许「id」或「子目录/id」两种形状，段内不得含路径穿越成分；
        解析出的最终路径必须仍落在 base_dir 内，否则直接拒绝，
        防止 task-id 之类的外部输入把读改写引到数据目录之外。
        """
        if "/" in key:
            parts = key.split("/")
            if len(parts) != 2 or not all(parts):
                raise ValueError(f"非法存储键: {key!r}")
            subdir, name = parts
        else:
            subdir, name = None, key

        from runtime import VALID_ID_PATTERN  # 延迟导入避免循环依赖
        for segment in filter(None, (subdir, name)):
            if not VALID_ID_PATTERN.match(segment):
                raise ValueError(f"非法存储键成分: {segment!r}（只允许字母、数字、下划线、连字符）")

        if subdir:
            target = self.base_dir / subdir / f"{name}.json"
        else:
            target = self.base_dir / f"{name}.json"

        # 目录级 containment 检查（只 resolve 父目录，不跟随文件位上的
        # symlink：保存走 os.replace，会整体替换掉预置 symlink，不会写穿）。
        base = self.base_dir.resolve()
        resolved_parent = target.parent.resolve()
        if base != resolved_parent and base not in resolved_parent.parents:
            raise ValueError(f"存储键越界: {key!r} 解析到 {target}")
        return target

    def _lock_file(self, file_obj):
        """文件锁（跨平台）"""
        if not self.use_lock:
            return

        if HAS_FCNTL:
            fcntl.flock(file_obj.fileno(), fcntl.LOCK_EX)
        elif HAS_FILELOCK:
            import filelock
            lock_path = str(file_obj.name) + ".lock"
            lock = filelock.FileLock(lock_path)
            lock.acquire()
            setattr(file_obj, "_opc_lock", lock)

    def _unlock_file(self, file_obj):
        """解锁文件"""
        if not self.use_lock:
            return

        if HAS_FCNTL:
            fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)
        elif HAS_FILELOCK:
            lock = getattr(file_obj, "_opc_lock", None)
            if lock is not None:
                lock.release()
                delattr(file_obj, "_opc_lock")

    def _normalize_list_pattern(self, pattern: str) -> str:
        """兼容带或不带 .json 后缀的查询模式。"""
        if pattern.endswith(".json"):
            return pattern[:-5]
        return pattern

    def _lock_sidecar(self, file_path: Path):
        """对独立锁文件加锁，串行化对同一目标路径的读写。

        锁加在 sidecar 文件而不是数据文件本身，这样保存改用「临时文件 +
        rename」原子替换后，并发读写方依然锁的是同一个 inode。
        """
        if not self.use_lock:
            return None
        lock_path = Path(str(file_path) + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        f = open(lock_path, "a+", encoding="utf-8")
        if HAS_FCNTL:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        elif HAS_FILELOCK:
            import filelock
            lock = filelock.FileLock(str(lock_path) + ".filelock")
            lock.acquire()
            setattr(f, "_opc_lock", lock)
        return f

    def _unlock_sidecar(self, f):
        if f is None:
            return
        if HAS_FCNTL:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        elif HAS_FILELOCK:
            lock = getattr(f, "_opc_lock", None)
            if lock is not None:
                lock.release()
                delattr(f, "_opc_lock")
        f.close()

    def save(self, key: str, data: Dict) -> None:
        """保存数据（原子替换写入）。

        写入走「同目录临时文件 + fsync + os.replace」：进程中途被杀不会留下
        半截 JSON，序列化失败也不会破坏旧文件；replace 只替换目录项本身，
        不会跟随预置 symlink 改写目标文件。
        """
        import json as _json

        file_path = self._get_file_path(key)
        payload = _json.dumps(data, ensure_ascii=False, indent=2)

        # 备份旧文件（先复制再原子替换，避免 rename 让并发读者拿到空窗）
        if self.auto_backup and file_path.exists():
            backup_path = file_path.with_suffix(f".{datetime.now().strftime('%Y%m%d%H%M%S')}.bak")
            backup_path.write_bytes(file_path.read_bytes())

        lock = self._lock_sidecar(file_path)
        try:
            from runtime import atomic_write_text
            atomic_write_text(file_path, payload + "\n")
        finally:
            self._unlock_sidecar(lock)

    def load(self, key: str) -> Optional[Dict]:
        """加载数据"""
        try:
            file_path = self._get_file_path(key)
        except ValueError:
            return None

        if not file_path.exists():
            return None

        lock = self._lock_sidecar(file_path)
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        finally:
            self._unlock_sidecar(lock)

    def list(self, pattern: str = "*") -> List[str]:
        """列出所有键"""
        pattern = self._normalize_list_pattern(pattern)

        # 支持子目录模式：tasks/* -> tasks/T001, tasks/T002
        if "/" in pattern:
            parts = pattern.split("/")
            subdir = self.base_dir / parts[0]
            if not subdir.exists():
                return []
            files = subdir.glob(f"{parts[1]}.json")
            return [f"{parts[0]}/{f.stem}" for f in files]

        files = self.base_dir.glob(f"{pattern}.json")
        return [f.stem for f in files]

    def delete(self, key: str) -> bool:
        """删除数据"""
        file_path = self._get_file_path(key)
        if file_path.exists():
            file_path.unlink()
            return True
        return False

    def exists(self, key: str) -> bool:
        """检查键是否存在"""
        return self._get_file_path(key).exists()


class SQLiteStorage(Storage):
    """SQLite 存储。

    All storage types share a single ``opc.db`` so that one file holds the
    whole workspace. To avoid key collisions across types (e.g. a task ``T001``
    vs. an agent record ``T001``), every storage type passes a distinct
    ``namespace`` which is transparently prefixed onto keys at the SQL layer.
    Callers continue to use bare keys (``T001``, ``default/ceo``) — the
    namespace is invisible to them.
    """

    NAMESPACE_SEP = "::"

    def __init__(self, db_path: Path, namespace: str = ""):
        self.db_path = db_path
        self.namespace = namespace
        self._init_db()

    def _scoped(self, key: str) -> str:
        if not self.namespace:
            return key
        return f"{self.namespace}{self.NAMESPACE_SEP}{key}"

    def _unscoped(self, scoped_key: str) -> str:
        prefix = f"{self.namespace}{self.NAMESPACE_SEP}" if self.namespace else ""
        if prefix and scoped_key.startswith(prefix):
            return scoped_key[len(prefix):]
        return scoped_key

    def _init_db(self):
        """初始化数据库"""
        import sqlite3
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS opc_data (
                key TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        conn.close()

    def save(self, key: str, data: Dict) -> None:
        """保存数据"""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO opc_data (key, data, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
        """, (self._scoped(key), json.dumps(data, ensure_ascii=False)))
        conn.commit()
        conn.close()

    def load(self, key: str) -> Optional[Dict]:
        """加载数据"""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT data FROM opc_data WHERE key = ?", (self._scoped(key),))
        row = cursor.fetchone()
        conn.close()

        if row:
            return json.loads(row[0])
        return None

    @staticmethod
    def _glob_to_like(pattern: str) -> str:
        """把通配符模式转成 LIKE 模式，转义 LIKE 自身的 % _ 和转义符。

        不转义的话，用户可控 ID 里的 _ 和 % 会被当成通配符，
        造成跨任务/跨实体的错误匹配（文件后端的 glob 没有这个问题）。
        """
        escaped = pattern.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return escaped.replace("*", "%")

    def list(self, pattern: str = "*") -> List[str]:
        """列出所有键"""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        if pattern == "*":
            scoped_pattern = self._scoped("%") if self.namespace else "%"
            cursor.execute("SELECT key FROM opc_data WHERE key LIKE ?", (scoped_pattern,))
        else:
            sql_pattern = self._scoped(self._glob_to_like(pattern)) if self.namespace else self._glob_to_like(pattern)
            cursor.execute(
                "SELECT key FROM opc_data WHERE key LIKE ? ESCAPE '\\'",
                (sql_pattern,)
            )

        keys = [self._unscoped(row[0]) for row in cursor.fetchall()]
        conn.close()
        return keys

    def delete(self, key: str) -> bool:
        """删除数据"""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM opc_data WHERE key = ?", (self._scoped(key),))
        affected = cursor.rowcount
        conn.commit()
        conn.close()
        return affected > 0

    def exists(self, key: str) -> bool:
        """检查键是否存在"""
        return self.load(key) is not None


class StorageFactory:
    """存储工厂"""

    @staticmethod
    def create(backend: str, **kwargs) -> Storage:
        """创建存储实例"""
        if backend == "file":
            base_dir = kwargs.get("base_dir", Path.cwd() / "data")
            use_lock = kwargs.get("use_lock", True)
            auto_backup = kwargs.get("auto_backup", False)
            return FileStorage(base_dir, use_lock, auto_backup)

        elif backend == "sqlite":
            db_path = kwargs.get("db_path")
            namespace = kwargs.get("namespace", "")
            if not db_path:
                # Callers (task_flow, decision_log, …) pass base_dir like
                # ``<data_dir>/tasks``. For sqlite we want a single shared
                # ``opc.db`` at the data root, so derive it from base_dir's
                # parent and use the directory name as the namespace so each
                # storage type lives in its own keyspace. Only fall back to
                # Path.cwd() when neither is set, because that fallback
                # silently breaks workspace isolation.
                base_dir = kwargs.get("base_dir")
                if base_dir:
                    base_dir_path = Path(base_dir)
                    db_path = base_dir_path.parent / "opc.db"
                    if not namespace:
                        namespace = base_dir_path.name
                else:
                    db_path = Path.cwd() / "data" / "opc.db"
            return SQLiteStorage(Path(db_path), namespace=namespace)

        else:
            raise ValueError(f"不支持的存储后端: {backend}")


# 全局存储实例（延迟初始化）
_storage_instances: Dict[str, Storage] = {}


def _storage_cache_key(storage_type: str, config: Optional[Dict]) -> str:
    """单例缓存键。同一 storage_type 以不同 base_dir/db_path 调用时必须拿到
    不同实例，否则先后切换工作区的调用会静默读写旧位置。"""
    if not config:
        return storage_type
    return f"{storage_type}::{sorted((k, str(v)) for k, v in config.items())}"


def get_storage(storage_type: str, config: Optional[Dict] = None) -> Storage:
    """获取存储实例（单例模式）"""
    cache_key = _storage_cache_key(storage_type, config)
    if cache_key not in _storage_instances:
        if config is None:
            # 使用默认配置
            from config import Config
            cfg = Config()
            backend = cfg.get("storage.backend", "file")

            if backend == "file":
                base_dir = cfg.get_path("data_dir")
                use_lock = cfg.get("storage.file_lock", True)
                auto_backup = cfg.get("storage.auto_backup", False)
                _storage_instances[cache_key] = FileStorage(base_dir / storage_type, use_lock, auto_backup)
            elif backend == "sqlite":
                db_path = cfg.get_path("data_dir") / "opc.db"
                _storage_instances[cache_key] = SQLiteStorage(db_path, namespace=storage_type)
        else:
            _storage_instances[cache_key] = StorageFactory.create(**config)

    return _storage_instances[cache_key]


def reset_storage_cache() -> None:
    """Drop cached storage singletons. Used by tests and by callers that need
    to switch backends or workspaces mid-process."""
    _storage_instances.clear()
