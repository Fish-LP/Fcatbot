"""文件夹 + 单文件 + ZIP 三模式插件加载器。

加载器只负责"把源码变成插件类"：发现、导入、超时保护、类提取与模块缓存清理。
依赖排序、实例化与生命周期由 :mod:`fcatbot.kernel.manager` 负责。

支持的源形态（按优先级）:
- <dir>/<name>/__init__.py   文件夹模式（包）
- <dir>/<name>.py            单文件模式
- <dir>/<name>.zip           ZIP 模式（内部须有 <name>/__init__.py，可选）

插件类提取规则（按优先级）:
- 若模块定义了 __plugins__ = [Cls1, Cls2]，只取列出的类
- 否则若模块定义了 __all__ = ["Cls1", "Cls2"]，只取其中是 FcatbotPlugin 子类的类
- 否则自动扫描模块内所有非抽象 FcatbotPlugin 子类（跳过 re-export 的类）

用法:
    loader = PluginLoader([Path("plugins")])
    classes = loader.discover()          # 返回 list[type[FcatbotPlugin]]
    result = pm.register_plugins(classes)

    # 需要感知加载失败时：
    classes = loader.discover(strict=True)   # 有任一失败则抛 PluginLoadErrorGroup
    # 或：
    classes = loader.discover()
    for err in loader.last_result.errors:    # type: ignore[union-attr]
        print(err)
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import logging
import re
import sys
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Callable, TypeIs, TypeVar

from fcatbot.kernel.plugins import FcatbotPlugin

log = logging.getLogger("fcatbot.loader")

_ATTR_ERR_RE = re.compile(r"^module '([^']+)' has no attribute ")
_DEFAULT_LOAD_TIMEOUT = 10.0
T = TypeVar("T")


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

    classes: list[type[FcatbotPlugin]] = field(default_factory=list)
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
        #: 由本加载器执行过的模块名（区别于被外部 import 机制抢先加载的模块）
        self._executed: set[str] = set()
        self.last_result: DiscoverResult | None = None

    @property
    def plugin_dirs(self) -> list[Path]:
        return list(self._plugin_dirs)

    # ---------- 公共 API ----------

    def discover(self, *, strict: bool = False) -> list[type[FcatbotPlugin]]:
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

    def load_class(self, name: str) -> type[FcatbotPlugin]:
        """按名称加载单个插件类（用于热重载）。

        若 entry 声明了多个插件类，优先返回 name 属性等于 entry 名的那个，
        否则返回第一个。
        """
        classes = self._load_classes_by_name(name)
        for cls in classes:
            if getattr(cls, "name", None) == name:
                return cls
        return classes[0]

    def load_classes(self, name: str) -> list[type[FcatbotPlugin]]:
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
        loaded_names: set[str] = set()
        failed_names: set[str] = set()

        # 收齐所有 entry，同时收集 sibling_names
        entries: list[tuple[str, Path]] = []
        sibling_names: set[str] = set()
        for directory in self._plugin_dirs:
            if directory.is_dir():
                for entry in sorted(directory.iterdir()):
                    n = self._entry_to_name(entry)
                    if n is not None:
                        entries.append((n, entry))
                        sibling_names.add(n)

        deferred: list[tuple[str, Path, PluginLoadError]] = []

        # 排序
        entry_names = {n for n, _ in entries}
        deps_map = {
            n: self._scan_sibling_deps(p, entry_names) - {n} for n, p in entries
        }

        ordered: list[str] = []
        state: dict[str, int] = {}

        def _visit(n: str) -> None:
            if state.get(n) == 2:
                return
            if state.get(n) == 1:  # 环，按当前顺序直接加入
                return
            state[n] = 1
            for d in deps_map.get(n, ()):
                if d in entry_names:
                    _visit(d)
            state[n] = 2
            ordered.append(n)

        for n, _ in entries:
            _visit(n)
        entries = [(n, dict(entries)[n]) for n in ordered]

        # 第一轮加载
        for name, entry in entries:
            if name in seen:
                continue
            seen.add(name)

            try:
                loaded = self._load_classes_by_name(name)
            except KeyboardInterrupt:
                raise
            except PluginLoadError as exc:
                missing = self._missing_siblings(exc, sibling_names)
                if missing and not (missing & failed_names):
                    deferred.append((name, entry, exc))
                    log.debug(
                        "Deferring plugin %s: waiting for sibling(s) %s",
                        name,
                        ", ".join(sorted(missing)),
                    )
                    continue
                failed_names.add(name)
                out.errors.append(exc)
                log.error("Failed to load plugin from %s", entry, exc_info=exc)
                continue
            except BaseException as exc:
                failed_names.add(name)
                err = PluginLoadError(name, f"{type(exc).__name__}: {exc}")
                out.errors.append(err)
                log.error("Failed to load plugin from %s", entry, exc_info=True)
                continue

            self._collect_loaded(name, entry, loaded, out, failed_names)
            if name not in failed_names:
                loaded_names.add(name)

        # ---- 延后重试 ----
        # 每轮只重试「所缺兄弟插件已经加载成功」的条目；只要有一轮取得进展就
        # 继续，直到队列为空或再无进展（此时剩余的都是真正的错误）。
        while deferred:
            progress = False
            still: list[tuple[str, Path, PluginLoadError]] = []
            for name, entry, last_err in deferred:
                missing = self._missing_siblings(last_err, sibling_names)

                if missing & failed_names:
                    # 有依赖已确定失败，本插件也不可能成功
                    failed_names.add(name)
                    out.errors.append(last_err)
                    log.error("Failed to load plugin from %s", entry, exc_info=last_err)
                    continue

                if missing - loaded_names:
                    # 还有依赖未就绪，继续等
                    still.append((name, entry, last_err))
                    continue

                try:
                    loaded = self._load_classes_by_name(name)
                except KeyboardInterrupt:
                    raise
                except PluginLoadError as exc:
                    still.append((name, entry, exc))
                    continue
                except BaseException as exc:
                    failed_names.add(name)
                    out.errors.append(
                        PluginLoadError(name, f"{type(exc).__name__}: {exc}")
                    )
                    log.error("Failed to load plugin from %s", entry, exc_info=True)
                    continue

                self._collect_loaded(name, entry, loaded, out, failed_names)
                if name not in failed_names:
                    loaded_names.add(name)
                progress = True

            deferred = still
            if not progress:
                break

        for name, entry, err in deferred:
            failed_names.add(name)
            out.errors.append(err)
            log.error("Failed to load plugin from %s", entry, exc_info=err)

        return out

    @staticmethod
    def _collect_loaded(
        name: str,
        entry: Path,
        loaded: list[type[FcatbotPlugin]],
        out: DiscoverResult,
        failed_names: set[str],
    ) -> None:
        if not loaded:
            failed_names.add(name)
            out.errors.append(PluginLoadError(name, "no FcatbotPlugin subclass found"))
            log.warning("No FcatbotPlugin subclass found in %s", entry)
            return
        for cls in loaded:
            out.classes.append(cls)
            log.info(
                "Discovered plugin: %s -> %s (from %s)",
                name,
                cls.__name__,
                entry,
            )

    @staticmethod
    def _missing_siblings(err: BaseException, sibling_names: set[str]) -> set[str]:
        """沿异常链找出「导入失败的模块」中属于同目录兄弟插件的那些。

        只认 :class:`ModuleNotFoundError`，且 ``name`` 的首段必须是同目录下的
        插件 entry。其它异常（插件自身语法错误、第三方依赖缺失等）一律不算——
        那些重试也没有意义。
        """
        missing: set[str] = set()
        visited: set[int] = set()
        cur: BaseException | None = err
        while cur is not None and id(cur) not in visited:
            visited.add(id(cur))

            if isinstance(cur, ModuleNotFoundError) and cur.name:
                top = cur.name.split(".", 1)[0]
                if top in sibling_names:
                    missing.add(top)
            elif isinstance(cur, AttributeError):
                # 形如: module 'lib' has no attribute 'Tool'
                # 说明该兄弟插件被部分加载了（模块对象在 sys.modules 里但 exec 未完整）
                m = _ATTR_ERR_RE.match(str(cur))
                if m:
                    top = m.group(1).split(".", 1)[0]
                    if top in sibling_names:
                        missing.add(top)

            cur = cur.__cause__ or cur.__context__
        return missing

    # ---------- 内部: 源发现 ----------

    def _entry_exists(self, name: str) -> bool:
        """插件目录下是否存在名为 ``name`` 的插件源（供别名查找器判断）。"""
        for directory in self._plugin_dirs:
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if self._entry_to_name(entry) == name:
                    return True
        return False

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

    @staticmethod
    def _is_valid_zip(zip_path: Path) -> bool:
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                return any(n.endswith("__init__.py") for n in zf.namelist())
        except (zipfile.BadZipFile, OSError):
            return False

    # ---------- 内部: 加载 ----------

    def _load_classes_by_name(self, name: str) -> list[type[FcatbotPlugin]]:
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
                last_err = PluginLoadError(name, f"no FcatbotPlugin in {path}")
                log.warning("No FcatbotPlugin subclass found in %s", path)
            except KeyboardInterrupt:
                raise
            except BaseException as exc:
                last_err = exc
                self._clean_module_cache(name)
                # 单候选失败可能只是"兄弟插件还没轮到加载"，是否真正失败由
                # _discover 的延迟重试判定；这里降为 DEBUG，避免刷屏误导。
                log.debug("Candidate %s failed: %s", path, exc)
                continue

        if last_err is None:
            raise PluginLoadError(name, "all candidates failed (unknown reason)")
        if isinstance(last_err, PluginLoadError):
            raise last_err
        # 显式挂上 __cause__：让调用方能沿异常链识别「兄弟插件尚未加载」这类
        # 可延后重试的失败（见 _missing_siblings），而不是只拿到一句字符串。
        err = PluginLoadError(
            name,
            f"all candidates failed; last error: "
            f"{type(last_err).__name__}: {last_err}",
        )
        err.__cause__ = last_err
        raise err

    def _load_module(self, name: str, path: Path, kind: str) -> ModuleType:
        if kind == "zip":
            return self._load_from_zip(path, name)

        # 如果该模块已经被**常规 import 机制**加载过（plugins 目录在 sys.path 上，
        # 先扫描的插件 import 兄弟包时会触发），必须直接复用：重新执行同一份
        # 源码会产生第二套类对象，造成跨插件的 isinstance / 类身份分裂。
        # 由本加载器自己加载过的模块不复用——热重载要求重新执行。
        expected = (
            (path / "__init__.py").resolve() if kind == "package" else path.resolve()
        )
        existing = sys.modules.get(name)
        existing_file = getattr(existing, "__file__", None)
        if (
            existing is not None
            and name not in self._executed
            and existing_file
            and Path(existing_file).resolve() == expected
        ):
            log.debug("Reuse externally imported module '%s' (%s)", name, existing_file)
            return existing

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
            self._executed.add(name)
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

    def _exec_with_timeout(self, name: str, fn: Callable[[], T]) -> T:
        """在 daemon 线程中执行 fn，超时抛 PluginLoadError。

        注意：超时后后台线程仍可能继续运行（Python 无法强杀线程），
        因此超时后调用方应清理 sys.modules / sys.path 中的残留。
        这样至少保证主流程不会被卡死。
        """
        result_box: list[T] = []
        error_box: list[BaseException] = []

        def _runner() -> None:
            try:
                result_box.append(fn())
            except BaseException as exc:  # 包括 SystemExit
                error_box.append(exc)

        t = threading.Thread(target=_runner, daemon=True, name=f"plugin-load-{name}")
        t.start()
        t.join(max(0.0, self._load_timeout))

        if t.is_alive():
            self._clean_module_cache(name)
            raise PluginLoadError(name, f"load timed out after {self._load_timeout}s")

        if error_box:
            err = error_box[0]
            if isinstance(err, (SystemExit, KeyboardInterrupt)):
                raise PluginLoadError(
                    name, f"plugin raised {type(err).__name__}: {err!r}"
                ) from err
            raise err

        return result_box[0]

    # ---------- 内部: 类提取 ----------

    @staticmethod
    def _is_plugin_class(
        obj: object, *, allow_base: bool = False
    ) -> TypeIs[type[FcatbotPlugin]]:
        return (
            isinstance(obj, type)
            and issubclass(obj, FcatbotPlugin)
            and (allow_base or obj is not FcatbotPlugin)
            and not inspect.isabstract(obj)
        )

    @classmethod
    def _extract_plugin_classes(
        cls, name: str, module: ModuleType
    ) -> list[type[FcatbotPlugin]]:
        """按优先级提取插件类。

        1) 模块显式声明 __plugins__ = [Cls, ...]（或 tuple）→ 只取列出的类
        2) 否则模块声明 __all__ = ["Cls", ...] → 取其中为 FcatbotPlugin 子类的类
        3) 否则自动扫描模块内所有非抽象 FcatbotPlugin 子类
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
            result: list[type[FcatbotPlugin]] = []
            for c in explicit:
                if cls._is_plugin_class(c):
                    result.append(c)
                else:
                    log.warning(
                        "Plugin '%s': __plugins__ entry %r is not a valid "
                        "FcatbotPlugin subclass, ignored",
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
        candidates: list[type[FcatbotPlugin]] = []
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

    # ---------- 内部: 静态扫描 ----------

    @staticmethod
    def _scan_sibling_deps(path: Path, sibling_names: set[str]) -> set[str]:
        """静态扫描插件源码里对兄弟插件的 import，得到依赖集合。"""
        deps: set[str] = set()
        if path.is_dir():
            files = list(path.rglob("*.py"))
        elif path.suffix == ".py":
            files = [path]
        else:
            return deps
        for py in files:
            try:
                tree = ast.parse(py.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError, OSError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        top = a.name.split(".", 1)[0]
                        if top in sibling_names:
                            deps.add(top)
                elif (
                    isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
                ):
                    top = node.module.split(".", 1)[0]
                    if top in sibling_names:
                        deps.add(top)
        return deps
