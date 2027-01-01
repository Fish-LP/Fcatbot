"""跨平台统一身份（框架级基础设施）。

每个平台都有自己的 id 体系（QQ 号 / openid / mock id…）；本模块把它们归到一个
**内部 uid**（``U-xxxxxxxx``）上：

- 一个 uid 可以绑定任意多个 ``(platform, account_id)``——跨平台的，也可以是
  **同平台的多个账号**（一个人两个 QQ 号）；
- :meth:`IdentityRegistry.ensure` 是幂等的登记入口（首次见到即建档）；
- 合并 / 解绑只是**最低层的原语**：框架不决定何时合并——「账号合并」是一个
  专门插件（AccountLink）提供的功能，它调用这里的 :meth:`merge` /
  :meth:`bind_account` 完成实际工作；
- 挂载在 uid 上的数据见 :mod:`fcatbot.kernel.userdata`（合并时由各插件注册的
  合并方案决定自己那部分数据怎么并）；
- **uid 也是权限主体**：``FcatbotPlugin.has_permission_for`` 把事件里的
  ``(platform, account_id)`` 归到 uid 再查权限，因此合并后的账号共享权限。

持久化：``<data_dir>/identity.json``（原子写；``bind()`` 之前只驻内存）。
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from fcatbot.kernel.ids import account_key

log = logging.getLogger("fcatbot.identity")

IDENTITY_FILE_VERSION = 1


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, "utf-8")
    os.replace(tmp, path)


def new_uid() -> str:
    """生成一个新的统一 uid（UUID v4，32 位十六进制；128 bit 中 122 bit 随机）。"""
    return "U-" + uuid.uuid4().hex


class IdentityRegistry:
    """统一身份注册表：``(platform, account_id)`` → ``uid``。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self._users: dict[str, dict[str, Any]] = {}
        self._index: dict[str, str] = {}
        self._dirty = False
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
            log.exception("身份文件读取失败，按空处理: %s", self._path)
            return
        self._users = raw.get("users") or {}
        self._index = {}
        for uid, user in self._users.items():
            for b in user.get("bindings") or []:
                self._index[f"{b['platform']}:{b['id']}"] = uid

    def save(self, *, force: bool = False) -> None:
        if self._path is None or (not self._dirty and not force):
            return
        try:
            _atomic_write(
                self._path,
                json.dumps(
                    {"version": IDENTITY_FILE_VERSION, "users": self._users},
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            self._dirty = False
        except Exception:
            log.exception("身份文件写入失败: %s", self._path)

    # ---------- 查询 ----------

    @staticmethod
    def key(platform: str, account_id: str) -> str:
        return account_key(platform, account_id)

    def resolve(self, platform: str, account_id: str) -> Optional[str]:
        """``(platform, id)`` → uid；未登记返回 ``None``。"""
        return self._index.get(self.key(platform, account_id))

    def find(self, query: str) -> Optional[str]:
        """按 uid 或 ``platform:id`` 找用户。"""
        if query in self._users:
            return query
        return self._index.get(query)

    def profile(self, uid: str) -> Optional[dict[str, Any]]:
        user = self._users.get(uid)
        if user is None:
            return None
        return {
            "uid": uid,
            "name": user.get("name") or "",
            "created_at": user.get("created_at") or 0,
            "last_seen": user.get("last_seen") or 0,
            "last_platform": user.get("last_platform") or "",
            "meta": dict(user.get("meta") or {}),
            "bindings": [dict(b) for b in user.get("bindings") or []],
        }

    def all_profiles(self) -> list[dict[str, Any]]:
        """全部用户档案，按最近活跃倒序。"""
        uids = [
            uid
            for uid, _ in sorted(
                self._users.items(), key=lambda kv: -(kv[1].get("last_seen") or 0)
            )
        ]
        return [p for p in (self.profile(uid) for uid in uids) if p is not None]

    def accounts_of(self, uid: str) -> list[tuple[str, str]]:
        user = self._users.get(uid)
        if user is None:
            return []
        return [(b["platform"], b["id"]) for b in user.get("bindings") or []]

    def account_of(self, uid: str) -> tuple[str, str] | None:
        """uid 最近一次活跃的 ``(platform, account_id)``；不存在返回 ``None``。"""
        user = self._users.get(uid)
        if user is None:
            return None
        platform = user.get("last_platform") or ""
        for b in user.get("bindings") or []:
            if b["platform"] == platform:
                return platform, b["id"]
        bindings = user.get("bindings") or []
        return (bindings[0]["platform"], bindings[0]["id"]) if bindings else None

    def __len__(self) -> int:
        return len(self._users)

    # ---------- 登记 ----------

    def ensure(self, platform: str, account_id: str, *, nickname: str = "") -> str:
        """取（或创建）账号对应的 uid，并刷新最近活跃信息（幂等）。"""
        if not platform or not account_id:
            raise ValueError("platform 与 account_id 不能为空")
        account_id = str(account_id)
        key = self.key(platform, account_id)
        uid = self._index.get(key)
        now = time.time()
        if uid is None:
            uid = new_uid()
            while uid in self._users:  # 几乎永不进循环，纯防御
                uid = new_uid()
            self._users[uid] = {
                "name": nickname or account_id,
                "created_at": now,
                "last_seen": now,
                "last_platform": platform,
                "meta": {},
                "bindings": [{"platform": platform, "id": account_id, "bound_at": now}],
            }
            self._index[key] = uid
            self._dirty = True
            log.debug("新用户 %s：%s", uid, key)
            return uid
        user = self._users[uid]
        user["last_seen"] = now
        user["last_platform"] = platform
        if nickname and not user.get("name"):
            user["name"] = nickname
        if not any(
            self.key(b["platform"], b["id"]) == key for b in user.get("bindings") or []
        ):
            user.setdefault("bindings", []).append(
                {"platform": platform, "id": account_id, "bound_at": now}
            )
        self._dirty = True
        return uid

    # ---------- 最低层原语（由账号合并插件调用）----------

    def bind_account(
        self, platform: str, account_id: str, target_uid: str, *, userdata: Any = None
    ) -> tuple[str, bool]:
        """把 ``(platform, id)`` 归到 ``target_uid``。

        该账号已属于另一个 uid 时触发 :meth:`merge`（保留较早创建者）。
        Returns: ``(最终 uid, 是否发生了合并)``。
        """
        account_id = str(account_id)
        current = self._index.get(self.key(platform, account_id))
        if current == target_uid:
            return target_uid, False
        if current is not None:
            return self.merge(current, target_uid, userdata=userdata)[0], True
        if target_uid not in self._users:
            raise KeyError(f"uid {target_uid!r} 不存在")
        now = time.time()
        self._users[target_uid].setdefault("bindings", []).append(
            {"platform": platform, "id": account_id, "bound_at": now}
        )
        self._index[self.key(platform, account_id)] = target_uid
        self._dirty = True
        return target_uid, False

    def merge(
        self,
        uid_a: str,
        uid_b: str,
        *,
        userdata: Any = None,
    ) -> tuple[str, list[str]]:
        """合并两个 uid（保留 ``created_at`` 较早者），返回 ``(保留的 uid, 迁移的账号键)``。

        ``userdata`` 需提供 ``migrate(from_uid, to_uid)``（通常是
        :class:`~fcatbot.kernel.userdata.UserDataStore`），它负责按各插件注册的
        合并方案迁移数据；不传则只合并身份。
        """
        a, b = self._users.get(uid_a), self._users.get(uid_b)
        if a is None or b is None:
            raise KeyError("两个 uid 都必须已存在")
        if uid_a == uid_b:
            return uid_a, []
        keep, drop = (
            (uid_a, uid_b)
            if (a.get("created_at") or 0) <= (b.get("created_at") or 0)
            else (uid_b, uid_a)
        )
        keeper, loser = self._users[keep], self._users[drop]
        moved: list[str] = []
        for binding in loser.get("bindings") or []:
            key = self.key(binding["platform"], binding["id"])
            if self._index.get(key) == keep:
                continue
            self._index[key] = keep
            keeper.setdefault("bindings", []).append(binding)
            moved.append(key)
        if not keeper.get("name") and loser.get("name"):
            keeper["name"] = loser["name"]
        keeper["last_seen"] = max(
            keeper.get("last_seen") or 0, loser.get("last_seen") or 0
        )
        for k, v in (loser.get("meta") or {}).items():
            keeper.setdefault("meta", {}).setdefault(k, v)
        del self._users[drop]
        if userdata is not None:
            try:
                userdata.migrate(drop, keep)
            except Exception:
                log.exception("用户数据迁移失败：%s → %s", drop, keep)
        self._dirty = True
        log.info("身份合并：%s → %s（迁移账号 %d 个）", drop, keep, len(moved))
        return keep, moved

    def unbind(
        self, platform: str, account_id: str, *, userdata: Any = None
    ) -> Optional[str]:
        """解绑一个账号；返回它原来所属的 uid（不存在返回 ``None``）。

        解绑后若该 uid 再无任何账号，身份将被删除（挂载数据保留在原 uid 下，
        直到被再次合并或由管理端清理）。
        """
        key = self.key(platform, str(account_id))
        uid = self._index.get(key)
        if uid is None:
            return None
        user = self._users.get(uid)
        if user is not None:
            user["bindings"] = [
                b
                for b in user.get("bindings") or []
                if self.key(b["platform"], b["id"]) != key
            ]
            if not user["bindings"]:
                del self._users[uid]
        self._index.pop(key, None)
        self._dirty = True
        return uid

    def set_name(self, uid: str, name: str) -> bool:
        user = self._users.get(uid)
        if user is None:
            return False
        user["name"] = name
        self._dirty = True
        return True


def resolve_subject(
    event: Any,
    services: Any,
    identity: IdentityRegistry,
    *,
    log_missing_translator: logging.Logger | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """平台事件 → ``(统一 uid, 权限上下文)``；无法判定主体时返回 ``None``。

    这是事件、身份、权限三者的汇合点：

    1. 按事件来源查找适配器注册的翻译器（服务名 ``translator.<event.source>``）；
    2. 翻译器给出平台账号 ``(platform, account_id)`` 与上下文；
    3. 账号归到统一 uid（首次见到即建档）。

    返回的上下文里一定带有 ``platform`` 与 ``account_id``，需要按平台区分时可用。
    """
    translator = services.resolve(f"translator.{event.source}")
    if translator is None:
        if log_missing_translator is not None:
            log_missing_translator.warning(
                "事件来源 %r 未注册权限翻译器（期望服务 %r）；本次检查拒绝",
                event.source,
                f"translator.{event.source}",
            )
        return None
    account_id = translator.permission_subject(event)
    if not account_id:
        return None
    context = dict(translator.permission_context(event))
    platform = str(context.get("platform") or event.source)
    uid = identity.ensure(platform, str(account_id))
    context.setdefault("platform", platform)
    context.setdefault("account_id", str(account_id))
    return uid, context


# ======================================================================
# 插件侧视图
# ======================================================================


class IdentityView:
    """插件侧身份视图：可以查询与登记，但不能合并 / 解绑。

    通过 ``FcatbotPlugin.identity`` 拿到。``ensure`` 是幂等的"见到即建档"，
    任何看到新账号的插件都可以调用；``bind_account`` / ``merge`` / ``unbind`` /
    ``set_name`` 不在这里——它们只通过 ``user.identity`` 服务暴露给 AccountLink
    这类显式声明依赖的管理插件。
    """

    __slots__ = ("_registry",)

    def __init__(self, registry: "IdentityRegistry") -> None:
        self._registry = registry

    def resolve(self, platform: str, account_id: str) -> Optional[str]:
        """``(platform, id)`` → uid；未登记返回 ``None``（不建档）。"""
        return self._registry.resolve(platform, account_id)

    def ensure(self, platform: str, account_id: Any, *, nickname: str = "") -> str:
        """``(platform, id)`` → uid；未登记时建档并刷新最近活跃信息。"""
        return self._registry.ensure(platform, str(account_id), nickname=nickname)

    def find(self, query: str) -> Optional[str]:
        """按 uid 或 ``platform:id`` 找用户。"""
        return self._registry.find(query)

    def account_of(self, uid: str) -> tuple[str, str] | None:
        """uid 最近活跃的 ``(platform, account_id)``。"""
        return self._registry.account_of(uid)

    def profile(self, uid: str) -> Optional[dict[str, Any]]:
        return self._registry.profile(uid)

    def accounts_of(self, uid: str) -> list[tuple[str, str]]:
        return self._registry.accounts_of(uid)

    def all_profiles(self) -> list[dict[str, Any]]:
        return self._registry.all_profiles()

    def __len__(self) -> int:
        return len(self._registry)
