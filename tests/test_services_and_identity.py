"""服务注册表与统一身份 / 用户数据。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from fcatbot.kernel.identity import (
    IdentityRegistry,
    IdentityView,
    new_uid,
    resolve_subject,
)
from fcatbot.kernel.services import (
    ServiceConflict,
    ServiceError,
    ServiceNotFound,
    ServiceRegistry,
)
from fcatbot.kernel.userdata import (
    ScopedUserData,
    UserDataStore,
    default_merge_strategy,
)

# ---------------------------------------------------------------------------
# ServiceRegistry
# ---------------------------------------------------------------------------


def test_register_resolve_require_and_has(services: ServiceRegistry) -> None:
    services.register("cache", object(), provider="alpha", version="2.0")
    assert services.has("cache") is True
    assert services.require("cache") is not None
    assert services.resolve("missing") is None
    info = services.resolve_info("cache")
    assert info is not None and (info.provider, info.version) == ("alpha", "2.0")
    assert [s.name for s in services.list_by_provider("alpha")] == ["cache"]

    with pytest.raises(ServiceNotFound) as excinfo:
        services.require("missing")
    assert excinfo.value.name == "missing"
    assert "cache" in excinfo.value.available


def test_conflict_unless_forced(services: ServiceRegistry) -> None:
    first, second = object(), object()
    services.register("svc", first, provider="a")
    with pytest.raises(ServiceConflict) as excinfo:
        services.register("svc", second, provider="b")
    assert excinfo.value.existing_provider == "a"
    services.register("svc", second, provider="b", force=True)
    assert services.resolve("svc") is second
    assert services.list_by_provider("a") == []  # 被覆盖的提供者索引已清理


def test_unregister_by_provider_is_idempotent(services: ServiceRegistry) -> None:
    services.register("a1", object(), provider="a")
    services.register("a2", object(), provider="a")
    services.register("b1", object(), provider="b")
    assert sorted(services.unregister_by_provider("a")) == ["a1", "a2"]
    assert services.unregister_by_provider("a") == []
    assert [s.name for s in services.list_services()] == ["b1"]


async def test_wait_for_resolves_existing_and_future_services(
    services: ServiceRegistry,
) -> None:
    ready = object()
    services.register("ready", ready, provider="p")
    assert await services.wait_for("ready") is ready

    async def late() -> None:
        await asyncio.sleep(0)
        services.register("late", "L", provider="p")

    await asyncio.gather(services.wait_for("late"), late())
    assert services.resolve("late") == "L"

    with pytest.raises(asyncio.TimeoutError):
        await services.wait_for("never", timeout=0.01)
    assert services._waiters.get("never", []) == []  # 超时的等待者被清理


def test_service_error_hierarchy() -> None:
    assert issubclass(ServiceNotFound, ServiceError)
    assert issubclass(ServiceConflict, ServiceError)
    assert issubclass(ServiceError, RuntimeError)


# ---------------------------------------------------------------------------
# IdentityRegistry
# ---------------------------------------------------------------------------


def test_ensure_is_idempotent_and_creates_uid_once(tmp_path: Path) -> None:
    registry = IdentityRegistry(tmp_path / "identity.json")
    uid = registry.ensure("napcat", "123")
    assert uid.startswith("U-") and len(uid) == 34
    assert registry.ensure("napcat", 123) == uid
    assert registry.resolve("napcat", "123") == uid
    assert registry.resolve("napcat", "456") is None
    assert registry.find(uid) == uid
    assert registry.find("napcat:123") == uid
    assert registry.find("U-nope") is None
    assert len(registry) == 1
    assert registry.account_of(uid) == ("napcat", "123")

    with pytest.raises(ValueError):
        registry.ensure("", "1")
    with pytest.raises(ValueError):
        registry.ensure("p", "")


def test_two_accounts_of_one_person_start_separate_then_merge(tmp_path: Path) -> None:
    registry = IdentityRegistry(tmp_path / "identity.json")
    qq = registry.ensure("napcat", "123", nickname="Alice")
    tg = registry.ensure("telegram", "999")
    assert qq != tg
    assert registry.profile(qq)["name"] == "Alice"

    keep, moved = registry.merge(tg, qq)
    assert keep == qq and moved == ["telegram:999"]
    assert registry.resolve("telegram", "999") == qq
    assert len(registry) == 1
    assert sorted(registry.accounts_of(qq)) == [("napcat", "123"), ("telegram", "999")]

    with pytest.raises(KeyError):
        registry.merge(qq, "U-missing")


def test_bind_account_merges_into_existing_owner() -> None:
    registry = IdentityRegistry()
    a = registry.ensure("p", "1")
    b = registry.ensure("p", "2")
    # 账号 ("p", "1") 已属于 a：把它绑到 b 会触发合并，保留较早创建的 a
    assert registry.bind_account("p", "1", b) == (a, True)
    assert registry.resolve("p", "2") == a and len(registry) == 1
    # 全新账号直接绑定；已属于目标的账号是无操作
    assert registry.bind_account("q", "1", a) == (a, False)
    assert registry.bind_account("q", "1", a) == (a, False)
    with pytest.raises(KeyError):
        registry.bind_account("p", "3", "U-ghost")


def test_unbind_removes_identity_when_last_account_goes(tmp_path: Path) -> None:
    registry = IdentityRegistry()
    uid = registry.ensure("p", "1")
    registry.ensure("p", "2", nickname="")
    # 同一 uid 两个账号：解绑一个仍在，再解绑则删除
    registry.bind_account("p", "2", uid)
    assert registry.unbind("p", "1") == uid
    assert registry.resolve("p", "2") == uid
    assert registry.unbind("p", "2") == uid
    assert len(registry) == 0
    assert registry.unbind("p", "2") is None


def test_persistence_roundtrip_and_dirty_flag(tmp_path: Path) -> None:
    path = tmp_path / "id.json"
    registry = IdentityRegistry(path)
    registry.ensure("p", "1")
    registry.save()
    registry.save()  # 非脏：不重复写
    assert path.exists()

    reloaded = IdentityRegistry(path)
    uid = reloaded.resolve("p", "1")
    assert uid is not None
    assert reloaded.profile(uid)["bindings"][0]["platform"] == "p"
    assert reloaded.all_profiles()[0]["uid"] == uid
    assert reloaded.set_name(uid, "Bob") is True
    assert reloaded.set_name("U-ghost", "x") is False


def test_corrupt_file_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "id.json"
    path.write_text("{not json", encoding="utf-8")
    assert len(IdentityRegistry(path)) == 0


def test_identity_view_exposes_lookup_and_ensure_but_not_mutations() -> None:
    registry = IdentityRegistry()
    view = IdentityView(registry)
    uid = view.ensure("p", "1")
    assert view.resolve("p", "1") == uid and len(view) == 1
    for forbidden in ("merge", "unbind", "bind_account", "set_name"):
        assert not hasattr(view, forbidden)


def test_new_uid_is_unique() -> None:
    assert len({new_uid() for _ in range(100)}) == 100


# ---------------------------------------------------------------------------
# resolve_subject：事件 → uid
# ---------------------------------------------------------------------------


class _Translator:
    def __init__(self, platform: str) -> None:
        self.platform = platform

    def permission_subject(self, event) -> str | None:
        user = event.metadata.get("user_id")
        return str(user) if user is not None else None

    def permission_context(self, event) -> dict:
        return {"platform": self.platform}


def test_resolve_subject_goes_through_translator_and_identity(
    services: ServiceRegistry,
) -> None:
    services.register("translator.napcat", _Translator("napcat"), provider="adapter")
    identity = IdentityRegistry()
    from fcatbot.kernel.events import Event

    event = Event(name="napcat.message", source="napcat", metadata={"user_id": 7})
    uid, context = resolve_subject(event, services, identity)
    assert context == {"platform": "napcat", "account_id": "7"}
    assert identity.resolve("napcat", "7") == uid
    # 无主体 / 无翻译器
    assert resolve_subject(Event(name="x", source="napcat"), services, identity) is None
    assert (
        resolve_subject(
            Event(name="x", source="unknown", metadata={"user_id": 1}),
            services,
            identity,
        )
        is None
    )


# ---------------------------------------------------------------------------
# UserDataStore / ScopedUserData
# ---------------------------------------------------------------------------


def test_store_crud_and_namespaces(tmp_path: Path) -> None:
    store = UserDataStore(tmp_path / "userdata.json")
    store.set("U-1", "game.score", 5)
    assert store.incr("U-1", "game.score", 2) == 7
    assert store.incr("U-1", "game.score") == 8
    assert store.get("U-1", "game.missing", "d") == "d"
    assert store.namespace("U-1", "game")["score"] == 8
    assert store.keys("U-1", "game.") == ["game.score"]
    assert store.delete("U-1", "game.score") is True
    assert store.delete("U-1", "game.score") is False
    store.set_namespace("U-1", "game", {"level": 2})
    assert store.all("U-1") == {"game": {"level": 2}}
    assert store.uids() == ["U-1"]
    assert store.summary() == {"U-1": 1}
    assert store.drop("U-1") == 1 and store.uids() == []
    with pytest.raises(ValueError):
        store.get("U-1", "nodot")


def test_store_persists_nested_namespaces(tmp_path: Path) -> None:
    path = tmp_path / "userdata.json"
    store = UserDataStore(path)
    store.set("U-1", "WordsLetters.words", 10)
    store.save()
    reloaded = UserDataStore(path)
    assert reloaded.get("U-1", "WordsLetters.words") == 10
    assert reloaded.summary() == {"U-1": 1}


def test_migrate_applies_per_namespace_strategy(tmp_path: Path) -> None:
    store = UserDataStore()
    store.set("U-keep", "game.score", 10)
    store.set("U-drop", "game.score", 5)
    store.set("U-drop", "game.coins", 3)
    store.set_merge_strategy(
        "game", lambda target, source: {"score": target["score"] + source["score"]}
    )
    store.set_merge_strategy(
        "broken", lambda target, source: (_ for _ in ()).throw(ValueError("x"))
    )
    store.set("U-drop", "broken.a", 1)

    report = store.migrate("U-drop", "U-keep")
    assert report == {"game": 2, "broken": 1}
    assert store.namespace("U-keep", "game") == {"score": 15}
    assert store.namespace("U-keep", "broken") == {"a": 1}  # 方案抛错 → 默认规则
    assert "U-drop" not in store.uids()
    assert store.migrate("U-none", "U-keep") == {}


def test_default_merge_strategy_keeps_target_and_adds_new_keys() -> None:
    assert default_merge_strategy({"a": 1}, {"a": 9, "b": 2}) == {"a": 1, "b": 2}


def test_scoped_view_cannot_cross_namespaces() -> None:
    store = UserDataStore()
    view = ScopedUserData(store, "game")
    view.set("U-1", "score", 1)
    assert store.get("U-1", "game.score") == 1
    assert view.get("U-1", "score") == 1
    assert view.keys("U-1") == ["score"]
    assert view.namespace_name == "game"
    assert "game" in repr(view)
    with pytest.raises(ValueError):
        ScopedUserData(store, "has.dot")
    with pytest.raises(ValueError):
        view.get("U-1", "")


def test_scoped_uids_and_all_only_cover_own_namespace() -> None:
    store = UserDataStore()
    game, words = ScopedUserData(store, "game"), ScopedUserData(store, "words")
    game.set("U-1", "score", 1)
    game.set("U-2", "score", 2)
    words.set("U-2", "count", 5)
    words.set("U-3", "count", 7)
    assert game.uids() == ["U-1", "U-2"]
    assert game.all() == {"U-1": {"score": 1}, "U-2": {"score": 2}}
    assert words.uids() == ["U-2", "U-3"]
    assert store.uids_in("game") == ["U-1", "U-2"]
    assert store.uids_in("nobody") == []
    # 本命名空间字段删空后不再出现在 uids() 里（别的插件的数据不算）
    assert game.delete("U-1", "score") is True
    assert game.uids() == ["U-2"]
    assert store.uids_in("game") == ["U-2"]
    assert store.uids() == ["U-2", "U-3"]
    # all() 返回拷贝：改它不影响仓库
    snapshot = game.all()
    snapshot["U-2"]["score"] = 99
    assert game.get("U-2", "score") == 2


def test_identity_merge_moves_userdata(tmp_path: Path) -> None:
    identity = IdentityRegistry()
    store = UserDataStore()
    a = identity.ensure("p", "1")
    b = identity.ensure("q", "2")
    store.set(a, "game.score", 1)
    store.set(b, "game.score", 2)
    keep, _ = identity.merge(a, b, userdata=store)
    assert keep == a
    assert store.namespace(a, "game") == {"score": 1}  # 默认策略：同键保留目标
    assert store.uids() == [a]
