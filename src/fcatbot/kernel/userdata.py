"""统一用户数据（框架级基础设施）：挂在**统一 uid** 上的命名空间键值。

设计
====

- 数据按 ``uid`` 存放，结构是 **uid → 命名空间 → 字段** 三层嵌套::

      _data[uid][namespace][field] = value

- 多个平台账号绑定到同一个 uid 后，**天然指向同一份数据**。
- 账号合并（由 AccountLink 插件触发）时，:meth:`UserDataStore.migrate` 把
  被并入 uid 的数据搬到保留的 uid 上。每个命名空间可注册自己的合并方案
  （:meth:`set_merge_strategy`）：``strategy(target, source) -> merged``；
  未注册的按「同键保留目标、新键迁入」合并。

分层
====

- **底层**：``_data``、锁、原子写、``userdata.json`` —— 仅本模块内部。
- **中间层**：:class:`UserDataStore`（key 形如 ``"ns.field"``）—— 框架内部、
  管理插件（经 ``user.data`` 服务）使用，含 ``migrate / drop / summary``。
- **高层**：:class:`ScopedUserData` —— 插件通过 ``self.userdata`` 拿到，
  绑定到 ``self.name``，**不接受 ns 参数**，只能读写自己的命名空间。

持久化：``<data_dir>/userdata.json``（原子写；``bind()`` 之前只驻内存）。
文件格式::

    {"version": 2, "users": {"U-xxxx": {"WordsLetters": {"words": 10}}}}

"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("fcatbot.userdata")

USERDATA_FILE_VERSION = 2

#: 合并方案签名：(目标命名空间字段, 来源命名空间字段) -> 合并后的字段
MergeStrategy = Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]


def _split_key(key: str) -> tuple[str, str]:
    """把 ``"<命名空间>.<字段>"`` 拆成 ``(ns, field)``。

    只按第一个点拆：``"MyPlugin.history.last"`` → ``("MyPlugin", "history.last")``。
    无点裸键、空命名空间、空字段一律拒绝。
    """
    ns, sep, field = key.partition(".")
    if not sep or not ns or not field:
        raise ValueError(f"键必须是 '<命名空间>.<字段>' 形式: {key!r}")
    return ns, field


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, "utf-8")
    os.replace(tmp, path)


def default_merge_strategy(
    target: dict[str, Any], source: dict[str, Any]
) -> dict[str, Any]:
    """默认合并方案：同键保留目标值，来源独有的键迁入。"""
    for key, value in source.items():
        target.setdefault(key, value)
    return target


# ======================================================================
# 中间层：UserDataStore
# ======================================================================


class UserDataStore:
    """用户数据仓库：``{uid: {namespace: {field: value}}}``。

    框架内部与管理插件使用；普通插件请通过 :class:`ScopedUserData`。
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self._lock = threading.RLock()
        # uid -> namespace -> field -> value
        self._data: dict[str, dict[str, dict[str, Any]]] = {}
        self._strategies: dict[str, MergeStrategy] = {}
        if path is not None:
            self._load()

    # ---------- 持久化 ----------

    def bind(self, path: Path) -> None:
        """绑定存储路径并加载（数据目录就绪后调用）。"""
        self._path = path
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text("utf-8"))
        except Exception:
            log.exception("用户数据文件读取失败，按空处理: %s", self._path)
            return
        if not isinstance(raw, dict):
            return
        version = raw.get("version")
        if version is not None and version != USERDATA_FILE_VERSION:
            log.warning(
                "用户数据文件版本 %r 与当前版本 %r 不一致，按当前结构解析",
                version,
                USERDATA_FILE_VERSION,
            )
        users = raw.get("users") if "users" in raw else raw
        if not isinstance(users, dict):
            return
        data: dict[str, dict[str, dict[str, Any]]] = {}
        for uid, payload in users.items():
            if not isinstance(payload, dict):
                continue
            nested: dict[str, dict[str, Any]] = {}
            for ns, fields in payload.items():
                if isinstance(fields, dict):
                    nested[ns] = dict(fields)
                else:
                    log.warning("忽略非嵌套的用户数据条目：uid=%s ns=%r", uid, ns)
            if nested:
                data[uid] = nested
        self._data = data

    def save(self) -> None:
        if self._path is None:
            return
        with self._lock:
            try:
                _atomic_write(
                    self._path,
                    json.dumps(
                        {"version": USERDATA_FILE_VERSION, "users": self._data},
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    ),
                )
            except Exception:
                log.exception("用户数据文件写入失败: %s", self._path)

    # ---------- 单字段（key 形如 "ns.field"）----------

    def get(self, uid: str, key: str, default: Any = None) -> Any:
        ns, field = _split_key(key)
        return self._data.get(uid, {}).get(ns, {}).get(field, default)

    def set(self, uid: str, key: str, value: Any) -> None:
        ns, field = _split_key(key)
        self._data.setdefault(uid, {}).setdefault(ns, {})[field] = value

    def delete(self, uid: str, key: str) -> bool:
        ns, field = _split_key(key)
        fields = self._data.get(uid, {}).get(ns)
        if fields and field in fields:
            del fields[field]
            return True
        return False

    def incr(self, uid: str, key: str, delta: float = 1) -> float:
        """数值自增（原值非数字按 0 起），返回自增后的值。"""
        current = self.get(uid, key, 0)
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            current = 0
        value = current + delta
        self.set(uid, key, value)
        return value

    def keys(self, uid: str, prefix: str = "") -> list[str]:
        """列出该 uid 下的平铺键 ``"ns.field"``，按 ``prefix`` 过滤。"""
        result: list[str] = []
        for ns, fields in self._data.get(uid, {}).items():
            for field in fields:
                k = f"{ns}.{field}"
                if k.startswith(prefix):
                    result.append(k)
        return sorted(result)

    # ---------- 命名空间 ----------

    def namespace(self, uid: str, ns: str) -> dict[str, Any]:
        """返回某命名空间下的字段字典（**真实引用**，不存在则创建空字典）。"""
        return self._data.setdefault(uid, {}).setdefault(ns, {})

    def set_namespace(self, uid: str, ns: str, fields: dict[str, Any]) -> None:
        """整体写入某命名空间（替换该命名空间下全部字段）。"""
        self._data.setdefault(uid, {})[ns] = dict(fields)

    def all(self, uid: str) -> dict[str, dict[str, Any]]:
        """某 uid 全部数据的深拷贝：``{namespace: {field: value}}``。"""
        return {ns: dict(fields) for ns, fields in self._data.get(uid, {}).items()}

    def uids(self) -> list[str]:
        """有数据的 uid 列表（含至少一个非空命名空间）。"""
        return sorted(
            uid
            for uid, bucket in self._data.items()
            if any(fields for fields in bucket.values())
        )

    def uids_in(self, namespace: str) -> list[str]:
        """在某命名空间下有字段的 uid 列表（按 uid 排序）。"""
        return sorted(
            uid for uid, bucket in self._data.items() if bucket.get(namespace)
        )

    # ---------- 合并方案 ----------

    def set_merge_strategy(self, namespace: str, strategy: MergeStrategy) -> None:
        self._strategies[namespace] = strategy

    def merge_strategy_of(self, namespace: str) -> MergeStrategy:
        return self._strategies.get(namespace, default_merge_strategy)

    def migrate(self, from_uid: str, to_uid: str) -> dict[str, int]:
        """把 ``from_uid`` 的数据并入 ``to_uid``，返回 ``{命名空间: 迁移字段数}``。

        策略返回 ``None`` 时保留目标方原有数据（防插件漏写 ``return`` 清空）。
        """
        with self._lock:
            src = self._data.pop(from_uid, None)
            if not src:
                return {}
            dst = self._data.setdefault(to_uid, {})
            report: dict[str, int] = {}
            for ns, src_fields in src.items():
                dst_fields = dst.get(ns) or {}
                strategy = self.merge_strategy_of(ns)
                try:
                    merged = strategy(dict(dst_fields), dict(src_fields))
                except Exception:
                    log.exception("命名空间 %s 的合并方案执行失败，改用默认规则", ns)
                    merged = default_merge_strategy(dict(dst_fields), dict(src_fields))
                if merged is None:
                    log.error(
                        "命名空间 %s 的合并方案返回 None；保留目标方数据不覆盖", ns
                    )
                    merged = dict(dst_fields)
                dst[ns] = dict(merged)
                report[ns] = len(src_fields)
            return report

    def drop(self, uid: str) -> int:
        """删除某 uid 的全部数据，返回字段总数。"""
        bucket = self._data.pop(uid, None)
        if not bucket:
            return 0
        return sum(len(fields) for fields in bucket.values())

    def summary(self) -> dict[str, int]:
        """每个 uid 的字段总数（跳过空 uid）。"""
        result: dict[str, int] = {}
        for uid, bucket in sorted(self._data.items()):
            count = sum(len(fields) for fields in bucket.values())
            if count:
                result[uid] = count
        return result


# ======================================================================
# 高层：ScopedUserData
# ======================================================================


class ScopedUserData:
    """绑定到某个命名空间的 :class:`UserDataStore` 视图（插件侧唯一入口）。

    通过 ``FcatbotPlugin.userdata`` 拿到；命名空间由框架用 ``self.name``
    自动绑定，**所有方法都不接受命名空间参数**，因此插件在类型层面
    无法读写其他插件的数据。

    - 单字段读写：:meth:`get` / :meth:`set` / :meth:`delete` / :meth:`incr`
    - 整块访问：:meth:`namespace` 返回本命名空间的**真实字段字典**
      （直接修改即生效，改完自行 :meth:`save`）
    - 遍历自己的用户：:meth:`uids`（本命名空间下有数据的 uid）、
      :meth:`all`（``{uid: {字段: 值}}``）——排行榜、批量统计用
    - 合并方案：:meth:`set_merge_strategy`
    - 持久化：:meth:`save`

    不暴露 ``migrate / drop / summary`` —— 那些是跨命名空间的管理操作，
    由 AccountLink 这类管理插件经 ``user.data`` 服务取得 :class:`UserDataStore`。
    """

    __slots__ = ("_store", "_ns")

    def __init__(self, store: UserDataStore, ns: str) -> None:
        if not ns or "." in ns:
            raise ValueError(f"命名空间不能为空或含点: {ns!r}")
        self._store = store
        self._ns = ns

    @property
    def namespace_name(self) -> str:
        """本视图绑定的命名空间（即插件名）。"""
        return self._ns

    def _key(self, field: str) -> str:
        if not field:
            raise ValueError("字段名不能为空")
        return f"{self._ns}.{field}"

    # ---- 单字段 ----

    def get(self, uid: str, field: str, default: Any = None) -> Any:
        """读本插件在某 uid 下的字段。"""
        return self._store.get(uid, self._key(field), default)

    def set(self, uid: str, field: str, value: Any) -> None:
        """写本插件在某 uid 下的字段。"""
        self._store.set(uid, self._key(field), value)

    def delete(self, uid: str, field: str) -> bool:
        """删本插件在某 uid 下的字段；返回是否真的删除了。"""
        return self._store.delete(uid, self._key(field))

    def incr(self, uid: str, field: str, delta: float = 1) -> float:
        """本插件某数值字段自增，返回自增后的值。"""
        return self._store.incr(uid, self._key(field), delta)

    # ---- 整块 ----

    def namespace(self, uid: str) -> dict[str, Any]:
        """本插件在某 uid 下的全部字段（**真实引用**，不存在则创建空字典）。

        直接修改即生效，例如 ``ns["words"] += 1``；改完在合适时机调
        :meth:`save` 持久化。不要跨 ``set_namespace`` / 账号合并持有该引用
        ——底层字典对象可能被替换。
        """
        return self._store.namespace(uid, self._ns)

    def set_namespace(self, uid: str, fields: dict[str, Any]) -> None:
        """整体替换本插件在某 uid 下的字段。"""
        self._store.set_namespace(uid, self._ns, fields)

    def keys(self, uid: str, prefix: str = "") -> list[str]:
        """本插件在某 uid 下的字段名列表（可加前缀过滤）。"""
        full_prefix = f"{self._ns}.{prefix}"
        cut = len(self._ns) + 1
        return sorted(k[cut:] for k in self._store.keys(uid, full_prefix))

    def uids(self) -> list[str]:
        """在本插件命名空间下**有数据**的 uid 列表（排行榜 / 遍历自己的用户用）。

        只看本命名空间：别的插件为某个 uid 写了数据、而本插件没写过，该 uid
        不会出现在结果里；本命名空间下字段被删空的 uid 同样不出现。
        """
        return self._store.uids_in(self._ns)

    def all(self) -> dict[str, dict[str, Any]]:
        """``{uid: {字段: 值}}``——本插件命名空间下全部用户的全部字段（拷贝）。"""
        return {uid: dict(self._store.namespace(uid, self._ns)) for uid in self.uids()}

    # ---- 合并方案 / 持久化 ----

    def set_merge_strategy(self, strategy: MergeStrategy) -> None:
        """为本插件命名空间注册合并方案（账号合并时由框架调用）。

        ``strategy(target_fields, source_fields) -> merged_fields``；
        不注册时按「同键保留目标、新键迁入」处理。
        """
        self._store.set_merge_strategy(self._ns, strategy)

    def save(self) -> None:
        """把用户数据落盘（全局保存；不按命名空间分文件）。"""
        self._store.save()

    def __repr__(self) -> str:
        return f"<ScopedUserData ns={self._ns!r}>"
