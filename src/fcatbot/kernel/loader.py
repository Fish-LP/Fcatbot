"""文件夹 + 单文件 + ZIP 三模式插件加载器。

保留原 fcatbot3 loader.py 的源发现与加载风格，适配 PluginForge 的 BasePlugin。

支持的源形态（按优先级）:
- <dir>/<name>/__init__.py   文件夹模式（包）
- <dir>/<name>.py            单文件模式
- <dir>/<name>.zip           ZIP 模式（内部须有 <name>/__init__.py，可选）

插件类提取规则（按优先级）:
- 若模块定义了 __plugins__ = [Cls1, Cls2]，只取列出的类
- 否则若模块定义了 __all__ = ["Cls1", "Cls2"]，只取其中是 BasePlugin 子类的类
- 否则自动扫描模块内所有非抽象 BasePlugin 子类（跳过 re-export 的类）

用法:
    loader = PluginLoader([Path("plugins")])
    classes = loader.discover()          # 返回 list[type[BasePlugin]]
    result = pm.register_plugins(classes)

    # 需要感知加载失败时：
    classes = loader.discover(strict=True)   # 有任一失败则抛 PluginLoadErrorGroup
    # 或：
    classes = loader.discover()
    for err in loader.last_result.errors:    # type: ignore[union-attr]
        print(err)
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import sys
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

from pluginforge import BasePlugin

log = logging.getLogger("fcatbot.loader")

_DEFAULT_LOAD_TIMEOUT = 10.0


class PluginLoadError(Exception):
    """插件加载失败。"""

    def __init__(self, name: str, message: str):
        self.name = name
        super().__init__(f"Plugin '{name}': {message}")


class PluginLoadErrorGroup(Exception):
    """批量加载时多个插件失败。"""

    def __init__(self, errors: list[PluginLoadError]):
        self.errors = list(errors)
        summary = "; ".join(str(e) for e in self.errors)
        super().__init__(f"{len(self.errors)} plugin(s) failed: {summary}")


@dataclass
class DiscoverResult:
    """一次 discover 的完整结果。"""

    classes: list[type[BasePlugin]] = field(default_factory=list)
    errors: list[PluginLoadError] = field(default_factory=list)


class PluginLoader:
    """扫描 plugin_dirs，发现并加载插件类。"""

    def __init__(
        self,
        plugin_dirs: list[Path],
        *,
        enable_zip: bool = True,
        load_timeout: float = _DEFAULT_LOAD_TIMEOUT,
    ):
        self._plugin_dirs = [Path(d) for d in plugin_dirs]
        self._enable_zip = enable_zip
        self._load_timeout = float(load_timeout)
        self._zip_lock = threading.RLock()
        self.last_result: DiscoverResult | None = None

    @property
    def plugin_dirs(self) -> list[Path]:
        return list(self._plugin_dirs)

    # ---------- 公共 API ----------

    def discover(self, *, strict: bool = False) -> list[type[BasePlugin]]:
        """扫描所有插件目录，返回所有插件类。

        每个目录下的每个 entry 独立加载。加载失败的 entry 记录到
        ``self.last_result.errors`` 并跳过，不影响其他插件。
        同名 entry（跨目录）只保留第一个成功加载的源。

        一个 entry 内可声明多个插件类（__plugins__ / __all__ / 自动扫描），
        全部都会被返回。

        Args:
            strict: 为 True 时，只要有任一 entry 加载失败就抛
                :class:`PluginLoadErrorGroup`。
        """
        result = self._discover()
        self.last_result = result
        if strict and result.errors:
            raise PluginLoadErrorGroup(result.errors)
        return result.classes

    def load_class(self, name: str) -> type[BasePlugin]:
        """按名称加载单个插件类（用于热重载）。

        若 entry 声明了多个插件类，优先返回 name 属性等于 entry 名的那个，
        否则返回第一个。
        """
        classes = self._load_classes_by_name(name)
        for cls in classes:
            if getattr(cls, "name", None) == name:
                return cls
        return classes[0]

    def load_classes(self, name: str) -> list[type[BasePlugin]]:
        """按名称加载该 entry 下的全部插件类（热重载多插件场景用）。"""
        return self._load_classes_by_name(name)

    def clear_cache(self, name: str) -> None:
        """清理 sys.modules 中的旧模块及子模块（供 reload 使用）。"""
        self._clean_module_cache(name)

    def get_source_path(self, name: str) -> Path | None:
        """返回插件的源路径（包目录 / .py 文件 / .zip 文件）。

        跨目录同名时返回第一个候选（与 :meth:`_find_sources` 顺序一致）。
        """
        sources = self._find_sources(name)
        return sources[0][0] if sources else None

    # ---------- 内部: discover ----------

    def _discover(self) -> DiscoverResult:
        out = DiscoverResult()
        seen: set[str] = set()

        for directory in self._plugin_dirs:
            if not directory.exists():
                log.debug("Plugin dir does not exist: %s", directory)
                continue
            if not directory.is_dir():
                log.warning("Plugin dir is not a directory: %s", directory)
                continue

            for entry in sorted(directory.iterdir()):
                name = self._entry_to_name(entry)
                if name is None or name in seen:
                    continue
                # 先占位：若该 name 的全部候选源都失败，则后续目录的同名
                # entry 重试也一样会失败（_find_sources 已覆盖全部候选），
                # 因此没有必要再次触发。
                seen.add(name)

                try:
                    loaded = self._load_classes_by_name(name)
                except KeyboardInterrupt:
                    raise
                except BaseException as exc:
                    # 包括 SystemExit：单个插件不能终止整轮扫描
                    err = (
                        exc
                        if isinstance(exc, PluginLoadError)
                        else PluginLoadError(name, f"{type(exc).__name__}: {exc}")
                    )
                    out.errors.append(err)
                    log.exception("Failed to load plugin from %s", entry)
                    continue

                if not loaded:
                    out.errors.append(
                        PluginLoadError(name, "no BasePlugin subclass found")
                    )
                    log.warning("No BasePlugin subclass found in %s", entry)
                    continue

                for cls in loaded:
                    out.classes.append(cls)
                    log.info(
                        "Discovered plugin: %s -> %s (from %s)",
                        name,
                        cls.__name__,
                        entry,
                    )

        return out

    # ---------- 内部: 源发现 ----------

    def _entry_to_name(self, entry: Path) -> str | None:
        """把一个目录项映射为插件名；不是插件源则返回 None。"""
        if entry.is_dir():
            if (entry / "__init__.py").exists():
                return entry.name
            log.debug("Skip dir without __init__.py: %s", entry)
            return None

        if entry.is_file():
            if entry.suffix == ".py" and entry.stem != "__init__":
                return entry.stem
            if entry.suffix == ".zip" and self._enable_zip:
                if self._is_valid_zip(entry):
                    return entry.stem
                log.warning(
                    "Skip invalid zip (missing __init__.py or bad archive): %s",
                    entry,
                )
            return None

        return None

    def _find_sources(self, name: str) -> list[tuple[Path, str]]:
        """在 plugin_dirs 中查找插件的全部候选源（跨目录）。

        Returns:
            [(path, kind), ...]，kind ∈ {'package', 'file', 'zip'}
            每个目录最多贡献一个候选。未找到返回空列表。
        """
        found: list[tuple[Path, str]] = []
        for directory in self._plugin_dirs:
            pkg = directory / name
            if (pkg / "__init__.py").exists():
                found.append((pkg, "package"))
                continue

            single = directory / f"{name}.py"
            if single.exists():
                found.append((single, "file"))
                continue

            if self._enable_zip:
                zp = directory / f"{name}.zip"
                if zp.exists() and self._is_valid_zip(zp):
                    found.append((zp, "zip"))
        return found

    def _find_source(self, name: str) -> tuple[Path, str] | None:
        """兼容旧内部接口：返回第一个候选。"""
        sources = self._find_sources(name)
        return sources[0] if sources else None

    @staticmethod
    def _is_valid_zip(zip_path: Path) -> bool:
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                return any(n.endswith("__init__.py") for n in zf.namelist())
        except (zipfile.BadZipFile, OSError):
            return False

    # ---------- 内部: 加载 ----------

    def _load_classes_by_name(self, name: str) -> list[type[BasePlugin]]:
        """按 name 加载插件类，跨目录多个候选源依次回退。"""
        sources = self._find_sources(name)
        if not sources:
            raise PluginLoadError(name, "source not found")

        last_err: BaseException | None = None
        for path, kind in sources:
            try:
                module = self._load_module(name, path, kind)
                classes = self._extract_plugin_classes(name, module)
                if classes:
                    return classes
                last_err = PluginLoadError(name, f"no BasePlugin in {path}")
                log.warning("No BasePlugin subclass found in %s", path)
            except KeyboardInterrupt:
                raise
            except BaseException as exc:
                last_err = exc
                self._clean_module_cache(name)
                log.warning("Candidate %s failed: %s", path, exc)
                continue

        if last_err is None:
            raise PluginLoadError(name, "all candidates failed (unknown reason)")
        if isinstance(last_err, PluginLoadError):
            raise last_err
        raise PluginLoadError(
            name,
            f"all candidates failed; last error: "
            f"{type(last_err).__name__}: {last_err}",
        )

    def _load_module(self, name: str, path: Path, kind: str) -> ModuleType:
        if kind == "zip":
            return self._load_from_zip(path, name)

        self._clean_module_cache(name)
        self._clear_pycache(path)

        def _do_load() -> ModuleType:
            if kind == "file":
                spec = importlib.util.spec_from_file_location(name, path)
            else:  # package
                spec = importlib.util.spec_from_file_location(
                    name,
                    path / "__init__.py",
                    submodule_search_locations=[str(path)],
                )

            if spec is None or spec.loader is None:
                raise PluginLoadError(name, f"cannot create module spec from {path}")

            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(name, None)
                raise
            return module

        return self._exec_with_timeout(name, _do_load)

    def _load_from_zip(self, zip_path: Path, module_name: str) -> ModuleType:
        """ZIP 模式: 把 ZIP 加入 sys.path 后用包名导入。

        要求 ZIP 内部有 <module_name>/__init__.py，且包名与文件名一致。
        """
        zip_str = str(zip_path)

        # 加锁，避免并发 reload 时 sys.path 互相踩踏。
        # 用 acquire(timeout=...) 而不是 `with`，确保超时不会永久卡住。
        acquired = self._zip_lock.acquire(timeout=max(0.0, self._load_timeout))
        if not acquired:
            raise PluginLoadError(
                module_name,
                f"could not acquire zip import lock within " f"{self._load_timeout}s",
            )
        try:
            self._clean_module_cache(module_name)

            def _do_import() -> ModuleType:
                inserted = zip_str not in sys.path
                if inserted:
                    sys.path.insert(0, zip_str)
                try:
                    return importlib.import_module(module_name)
                finally:
                    if inserted and zip_str in sys.path:
                        try:
                            sys.path.remove(zip_str)
                        except ValueError:
                            pass
                    importlib.invalidate_caches()

            try:
                return self._exec_with_timeout(module_name, _do_import)
            except BaseException:
                self._clean_module_cache(module_name)
                # 后台线程可能已经/正在插入 sys.path，尽力清理
                if zip_str in sys.path:
                    try:
                        sys.path.remove(zip_str)
                    except ValueError:
                        pass
                raise
        finally:
            self._zip_lock.release()

    def _exec_with_timeout(self, name: str, fn):
        """在 daemon 线程中执行 fn，超时抛 PluginLoadError。

        注意：超时后后台线程仍可能继续运行（Python 无法强杀线程），
        因此超时后调用方应清理 sys.modules / sys.path 中的残留。
        这样至少保证主流程不会被卡死。
        """
        box: dict[str, object] = {}

        def _runner() -> None:
            try:
                box["result"] = fn()
            except BaseException as exc:  # 包括 SystemExit
                box["error"] = exc

        t = threading.Thread(target=_runner, daemon=True, name=f"plugin-load-{name}")
        t.start()
        t.join(max(0.0, self._load_timeout))

        if t.is_alive():
            self._clean_module_cache(name)
            raise PluginLoadError(name, f"load timed out after {self._load_timeout}s")

        if "error" in box:
            err = box["error"]
            if isinstance(err, BaseException):
                raise err
            raise PluginLoadError(name, f"load failed: {err!r}")
        return box.get("result")

    # ---------- 内部: 类提取 ----------

    @staticmethod
    def _is_plugin_class(obj: object, *, allow_base: bool = False) -> bool:
        return (
            isinstance(obj, type)
            and issubclass(obj, BasePlugin)
            and (allow_base or obj is not BasePlugin)
            and not inspect.isabstract(obj)
        )

    @classmethod
    def _extract_plugin_classes(
        cls, name: str, module: ModuleType
    ) -> list[type[BasePlugin]]:
        """按优先级提取插件类。

        1) 模块显式声明 __plugins__ = [Cls, ...]（或 tuple）→ 只取列出的类
        2) 否则模块声明 __all__ = ["Cls", ...] → 取其中为 BasePlugin 子类的类
        3) 否则自动扫描模块内所有非抽象 BasePlugin 子类
           （跳过 __module__ 指向其他模块的 re-export 类）
        """
        # 1) __plugins__ 显式导出
        explicit = getattr(module, "__plugins__", None)
        if explicit is not None:
            if not isinstance(explicit, (list, tuple)):
                raise PluginLoadError(
                    name,
                    f"__plugins__ must be list or tuple, "
                    f"got {type(explicit).__name__}",
                )
            result: list[type[BasePlugin]] = []
            for c in explicit:
                if cls._is_plugin_class(c):
                    result.append(c)
                else:
                    log.warning(
                        "Plugin '%s': __plugins__ entry %r is not a valid "
                        "BasePlugin subclass, ignored",
                        name,
                        c,
                    )
            return result

        # 2) __all__ 过滤
        all_names = getattr(module, "__all__", None)
        if all_names is not None:
            if not isinstance(all_names, (list, tuple)):
                raise PluginLoadError(
                    name,
                    f"__all__ must be list or tuple, "
                    f"got {type(all_names).__name__}",
                )
            result = []
            for attr_name in all_names:
                if not isinstance(attr_name, str):
                    continue
                obj = getattr(module, attr_name, None)
                if cls._is_plugin_class(obj):
                    result.append(obj)
            return result

        # 3) 自动扫描。用 vars() 而不是 dir()，避免触发模块级 __getattr__
        #    导致懒加载型插件的导入副作用或阻塞。
        candidates: list[type[BasePlugin]] = []
        for attr_name, obj in list(vars(module).items()):
            if not cls._is_plugin_class(obj):
                continue
            # 跳过 re-export 自其他模块的类，避免与子模块自身声明重复
            if getattr(obj, "__module__", None) != module.__name__:
                continue
            candidates.append(obj)
        return candidates

    # ---------- 内部: 缓存清理 ----------

    @staticmethod
    def _clean_module_cache(module_name: str) -> None:
        sys.modules.pop(module_name, None)
        prefix = f"{module_name}."
        for key in [k for k in sys.modules if k.startswith(prefix)]:
            del sys.modules[key]
        importlib.invalidate_caches()

    @staticmethod
    def _clear_pycache(path: Path) -> None:
        if path.is_file():
            pycache = path.parent / "__pycache__"
            stem = path.stem
        else:
            pycache = path / "__pycache__"
            stem = "__init__"
        if not pycache.exists():
            return
        for pyc in pycache.glob(f"{stem}.*.pyc"):
            try:
                pyc.unlink()
            except OSError:
                pass
