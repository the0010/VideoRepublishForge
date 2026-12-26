"""Adopt hand-placed ``tools/`` components into the managed component store.

``tools/`` 是组件管理器出现之前的落盘位置：用户按 README 把 ``yt-dlp.exe``、
``ffmpeg.exe`` 等摆进去，程序按固定路径找。现在 ``local_data/components/`` 接管了
这件事——版本化的包目录 + ``active/<组件>.json`` 指针，安装是原子的，坏了能回滚，
装完就是权威副本。两套并存的结果是同一个组件在磁盘上有两份、更新只落在其中一份，
用户看到的就是"下载了新版但旧路径没变"。

因此把旧根下已有的组件一次性收编进托管库：校验齐全 → 作为一个包发布 →
指针指向它 → 删掉旧根里的那份。删除只发生在托管副本已经可用之后，且只删
组件清单里声明的那些文件，``tools/hunspell``（随应用发布的只读内置词典）和
``tools/archive``（维护脚本）不在任何组件的候选路径里，不会被碰到。

收编范围是 ``LEGACY_ROOT_NAMES`` 列出的三个旧根：``tools/``（组件管理器之前的通用
落盘位置）、``Cpp/`` 与 ``CppCuBlas/``（whisper.cpp 套件和模型，用户按 SubtitleEdit
的布局自己摆的）。后两个目录里通常还混着组件清单不认识的文件——whisper.cpp 发行包
带的 ``SDL2.dll``、``libopenblas.dll``、说明文档之类。收编**不是整目录搬迁**：只有
清单声明的文件会被导入和删除，不认识的一律原样留在原地，需要时由用户自己处置。
"""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath

from subforge_app.local_data_paths import (
    COMPONENT_ACTIVE_DIR,
    COMPONENT_PACKAGES_DIR,
    PROJECT_ROOT,
)

from .catalog import COMPONENT_CATALOG
from .installer import InstallError, install_component_files, read_active_package
from .models import ComponentSpec, RequiredFile
from .resolver import ComponentResolver
from .whisper_models import SUPPORTED_WHISPER_MODELS


_LOGGER = logging.getLogger(__name__)

#: 收编范围：旧布局把它们放在 ``LEGACY_ROOT_NAMES`` 之一下面。顺序即执行顺序。
#:
#: whisper 模型排在 ``whisper-vad:silero`` 之后只是让日志按「运行时 → VAD → 模型」
#: 读起来顺，组件之间没有依赖，重排不会改变结果。
MIGRATABLE_COMPONENTS: tuple[str, ...] = (
    "yt-dlp",
    "ffmpeg",
    "deno",
    "pot-provider",
    "whisper-cpu",
    "whisper-cuda",
    "whisper-vad:silero",
) + tuple(entry.component_id for entry in SUPPORTED_WHISPER_MODELS)

#: 旧布局根；越界的删除一律拒绝执行。一个 spec 的候选路径可能落在其中任意一个下面
#: （``whisper-vad:silero`` 同时声明了 ``Cpp`` 和 ``CppCuBlas``），因此边界检查必须
#: 逐条按「命中的那个根」判断，不能拿单一常量去比。
LEGACY_ROOT_NAMES: tuple[str, ...] = ("tools", "Cpp", "CppCuBlas")


@dataclass(frozen=True, slots=True)
class ComponentMigration:
    """一个组件的收编结果。``action`` 取值见 :func:`migrate_legacy_tools`。"""

    component_id: str
    action: str
    package: Path | None = None
    removed: tuple[Path, ...] = ()
    #: ``removed`` 里**没有**被导入托管库的那些：用户在第二、第三个候选根下另放的
    #: 副本。收编只取第一个完整的候选根（见 :func:`_migrate_one`），其余同名副本
    #: 未经校验直接删除——这是有意行为（模块 docstring 写明「删掉每一份旧副本」），
    #: 但删的是用户手工摆放的文件，所以必须能被单独看见、单独列出。
    redundant_removed: tuple[Path, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class MigrationReport:
    components: tuple[ComponentMigration, ...] = ()

    @property
    def changed(self) -> bool:
        return any(item.action != "skipped" for item in self.components)

    @property
    def removed_paths(self) -> tuple[Path, ...]:
        return tuple(path for item in self.components for path in item.removed)

    @property
    def redundant_removed(self) -> tuple[Path, ...]:
        """被当作冗余副本删掉的路径（不是被导入的那一份）。"""

        return tuple(
            path for item in self.components for path in item.redundant_removed
        )

    @property
    def failures(self) -> tuple[ComponentMigration, ...]:
        return tuple(item for item in self.components if item.action == "failed")


def _is_glob(value: str) -> bool:
    return any(character in PurePosixPath(value).name for character in "*?[")


def _destination_for(required: RequiredFile, found: Path) -> str:
    """通配符声明（``ggml-cpu*.dll``）按实际文件名落位，其余用规范相对路径。"""

    if not _is_glob(required.relative_path):
        return required.relative_path
    parent = PurePosixPath(required.relative_path).parent
    return (parent / found.name).as_posix() if parent.parts else found.name


def _legacy_roots(
    spec: ComponentSpec, app_root: Path
) -> Iterator[tuple[Path, str, Path]]:
    """spec 的旧候选里落在某个 ``LEGACY_ROOT_NAMES`` 之下的那些，按声明顺序。

    产出 ``(候选路径, 旧根名, 旧根的解析结果)``。旧根要一路带到删除那一步：
    ``whisper-vad:silero`` 的候选同时横跨 ``Cpp/`` 和 ``CppCuBlas/``，只有按命中的
    那个根做边界检查和空目录回收，才不会拿 A 根去判定 B 根下的路径。
    """

    legacy_roots = [
        (name, (app_root / name).resolve(strict=False)) for name in LEGACY_ROOT_NAMES
    ]
    for value in spec.legacy_candidates:
        candidate = app_root.joinpath(*PurePath(value).parts)
        resolved = candidate.resolve(strict=False)
        for name, legacy_root in legacy_roots:
            if resolved == legacy_root or legacy_root in resolved.parents:
                yield candidate, name, legacy_root
                break


def _lexical_candidate_root(spec: ComponentSpec, candidate: Path) -> Path | None:
    """候选根，哪怕作为定位锚点的主文件已经被删掉了。

    ``ComponentResolver._candidate_root`` 要求候选本身存在：它要么是目录，要么是
    一个匹配首个必需文件的实际文件。清理残留时恰恰相反——主文件已经删掉了，剩下
    的才是要收拾的那些，所以这里只按路径形状推根，不看它存不存在。
    """

    try:
        if candidate.is_dir():
            return candidate
    except OSError:
        return None
    primary = spec.required_files[0]
    pattern = PurePosixPath(primary.relative_path).name.casefold()
    if not fnmatch.fnmatchcase(candidate.name.casefold(), pattern):
        return None
    root = candidate.parent
    for _ in range(len(PurePath(primary.relative_path).parts) - 1):
        root = root.parent
    return root if root.is_dir() else None


def _collect_declared(
    spec: ComponentSpec, root: Path, *, require_complete: bool
) -> list[tuple[Path, str]] | None:
    """这个候选根下清单声明的文件；``(源文件, 包内相对路径)``。

    ``require_complete`` 是收编与清理的唯一区别。收编必须要求完整：少一个文件的
    旧副本不是一份可用的包，既不能发布也不能删。清理则不能要求完整——上一次收编
    可能只删掉了一半（另一半当时被占用），残下的那几个文件永远凑不齐一个完整
    bundle，再要求完整就等于永远不再重试（调查报告 N-16）。
    """

    matched = ComponentResolver._candidate_root(root, spec.required_files[0])
    if matched is None:
        if require_complete:
            return None
        matched = _lexical_candidate_root(spec, root)
        if matched is None:
            return None
    collected: list[tuple[Path, str]] = []
    for required in spec.required_files:
        found = ComponentResolver._find_required_files(matched, required)
        if not found:
            if require_complete:
                return None
            continue
        collected.extend((path, _destination_for(required, path)) for path in found)
    return collected or None


def _collect(spec: ComponentSpec, root: Path) -> list[tuple[Path, str]] | None:
    """某个候选根下这个组件是否齐全；齐全则返回 ``(源文件, 包内相对路径)``。"""

    return _collect_declared(spec, root, require_complete=True)


def _has_declared_legacy_files(spec: ComponentSpec, app_root: Path) -> bool:
    """旧根下还剩着清单声明的文件吗（不要求 bundle 完整）。

    这是清理路径的准入判断，也是它的成本闸门：没有残留就不去读托管指针，启动时
    不会为每个组件白白校验一遍 receipt。
    """

    for root, _name, legacy_root in _legacy_roots(spec, app_root):
        for path, _destination in (
            _collect_declared(spec, root, require_complete=False) or ()
        ):
            if legacy_root in path.resolve(strict=False).parents:
                return True
    return False


def _package_version(files: Sequence[tuple[Path, str]]) -> str:
    """按内容派生一个稳定版本名：同一批文件重复收编得到同一个包。"""

    digest = hashlib.sha256()
    for path, destination in sorted(files, key=lambda item: item[1].casefold()):
        digest.update(destination.encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
    return f"legacy-{digest.hexdigest()[:16]}"


def _remove_legacy_copies(
    spec: ComponentSpec,
    app_root: Path,
    imported: Sequence[Path] = (),
    *,
    require_complete: bool = True,
) -> tuple[list[Path], list[Path], list[str]]:
    """删掉旧根下这个组件的每一份旧副本，再回收因此空掉的目录。

    只删清单声明的文件，且每条路径都复核在命中的那个旧根之内——越界的直接跳过，
    绝不因为某个 spec 写得宽就删到目录外面去。

    ``imported`` 是本次真正被收编进托管库的源文件；不在其中的每一条都是「冗余
    副本」，会被单独返回，好让调用方把两类删除分开记录（B-14）。
    """

    imported_resolved = {path.resolve(strict=False) for path in imported}
    removed: list[Path] = []
    redundant: list[Path] = []
    errors: list[str] = []
    #: 待回收的空目录 -> 它所属的旧根，回收时不能越过这个根。
    parents: dict[Path, Path] = {}
    for root, _name, legacy_root in _legacy_roots(spec, app_root):
        collected = _collect_declared(spec, root, require_complete=require_complete)
        if not collected:
            continue
        for path, _destination in collected:
            resolved = path.resolve(strict=False)
            if legacy_root not in resolved.parents:
                continue
            try:
                resolved.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                errors.append(f"{resolved}: {error}")
                continue
            removed.append(resolved)
            if resolved not in imported_resolved:
                redundant.append(resolved)
            parents[resolved.parent] = legacy_root
    for directory in sorted(parents, key=lambda item: len(item.parts), reverse=True):
        legacy_root = parents[directory]
        current = directory
        while current != legacy_root and legacy_root in current.parents:
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent
    return removed, redundant, errors


def migrate_legacy_tools(
    *,
    app_root: str | os.PathLike[str] | None = None,
    packages_dir: str | os.PathLike[str] | None = None,
    active_dir: str | os.PathLike[str] | None = None,
    catalog: Mapping[str, ComponentSpec] = COMPONENT_CATALOG,
    components: Sequence[str] = MIGRATABLE_COMPONENTS,
    dry_run: bool = False,
) -> MigrationReport:
    """把旧根（``LEGACY_ROOT_NAMES``）下的组件收编进托管库，成功后删除旧副本。

    每个组件的 ``action``：

    ``imported``
        旧副本被发布成托管包并置为生效版本，随后删除。
    ``cleaned``
        托管库里本来就有可用版本，旧副本是冗余的，直接删除。
    ``skipped``
        旧根下没有这个组件的完整副本，什么也没做。
    ``failed``
        发布或校验没过；**旧副本原样保留**，下次启动会再试。
    ``would_import`` / ``would_clean``
        ``dry_run=True`` 的预览结果；不创建包、不切 active 指针，也不删除源文件。
    """

    root = Path(app_root) if app_root is not None else PROJECT_ROOT
    packages = Path(packages_dir) if packages_dir is not None else COMPONENT_PACKAGES_DIR
    active = Path(active_dir) if active_dir is not None else COMPONENT_ACTIVE_DIR
    results: list[ComponentMigration] = []

    for component_id in components:
        spec = catalog.get(component_id)
        if spec is None:
            continue
        try:
            results.append(
                _plan_one(spec, root, packages, active)
                if dry_run
                else _migrate_one(spec, root, packages, active)
            )
        except Exception as error:  # noqa: BLE001 - 一个组件失败不该拖垮其余
            _LOGGER.exception("Legacy migration failed for component %s", spec.id)
            results.append(
                ComponentMigration(
                    spec.id,
                    "failed",
                    error=str(error) or error.__class__.__name__,
                )
            )
    return MigrationReport(components=tuple(results))


def _plan_one(
    spec: ComponentSpec, app_root: Path, packages: Path, active: Path
) -> ComponentMigration:
    """Return the exact supported legacy-root action without mutating storage.

    This deliberately shares collection and package-version rules with the
    real migrator, but uses ``repair=False`` so even a malformed active pointer
    cannot be rewritten as a side effect of previewing it.
    """

    collected: list[tuple[Path, str]] | None = None
    legacy_root_name = LEGACY_ROOT_NAMES[0]
    for root, name, _legacy_root in _legacy_roots(spec, app_root):
        collected = _collect(spec, root)
        if collected:
            legacy_root_name = name
            break
    if not collected and not _has_declared_legacy_files(spec, app_root):
        return ComponentMigration(spec.id, "skipped")

    existing = read_active_package(
        spec.id, packages_dir=packages, active_dir=active, repair=False
    )
    if existing is not None and _package_is_complete(spec, existing):
        removable: list[Path] = []
        for root, _name, legacy_root in _legacy_roots(spec, app_root):
            for path, _destination in (
                _collect_declared(spec, root, require_complete=False) or ()
            ):
                resolved = path.resolve(strict=False)
                if legacy_root in resolved.parents:
                    removable.append(resolved)
        if not removable:
            return ComponentMigration(spec.id, "skipped", package=existing)
        return ComponentMigration(
            spec.id,
            "would_clean",
            package=existing,
            removed=tuple(removable),
            redundant_removed=tuple(removable),
        )
    if existing is not None:
        return ComponentMigration(
            spec.id,
            "failed",
            package=existing,
            error="当前托管副本缺少必需文件，预览未修改旧文件",
        )
    if not collected:
        return ComponentMigration(spec.id, "skipped")

    version = _package_version(collected)
    package = packages / ComponentResolver._path_id(spec.id) / version
    return ComponentMigration(
        spec.id,
        "would_import",
        package=package,
        removed=tuple(path.resolve(strict=False) for path, _destination in collected),
        error=f"source={legacy_root_name}; preview only",
    )


def _package_is_complete(spec: ComponentSpec, package: Path) -> bool:
    return all(
        ComponentResolver._find_required_files(package, required)
        for required in spec.required_files
    )


def _migrate_one(
    spec: ComponentSpec, app_root: Path, packages: Path, active: Path
) -> ComponentMigration:
    collected: list[tuple[Path, str]] | None = None
    legacy_root_name = LEGACY_ROOT_NAMES[0]
    for root, name, _legacy_root in _legacy_roots(spec, app_root):
        collected = _collect(spec, root)
        if collected:
            legacy_root_name = name
            break
    if not collected and not _has_declared_legacy_files(spec, app_root):
        return ComponentMigration(spec.id, "skipped")

    existing = read_active_package(
        spec.id, packages_dir=packages, active_dir=active, repair=True
    )
    if existing is not None:
        if not _package_is_complete(spec, existing):
            return ComponentMigration(
                spec.id,
                "failed",
                package=existing,
                error="当前托管副本缺少必需文件，旧文件已保留",
            )
        # 托管库已经有可用版本：旧副本只是冗余，安装成功后不需要它做回退。
        # 本次没有导入任何文件，所以删掉的每一条都算冗余副本。
        #
        # 这条路径逐个枚举清单声明的文件，不要求旧 bundle 完整：上一次收编可能
        # 只删掉了一半（比如 ffprobe.exe 当时被占用），残下的文件再也凑不成一个
        # 完整 bundle，要求完整就等于永远不再重试（N-16）。
        removed, redundant, errors = _remove_legacy_copies(
            spec, app_root, require_complete=False
        )
        if not removed and not errors:
            return ComponentMigration(spec.id, "skipped", package=existing)
        _log_removals(spec.id, imported=(), redundant=redundant)
        return ComponentMigration(
            spec.id,
            "cleaned",
            package=existing,
            removed=tuple(removed),
            redundant_removed=tuple(redundant),
            error="; ".join(errors) or None,
        )
    if not collected:
        # 托管库里没有这个组件，旧根下的副本又不完整：既不能发布，更不能删。
        return ComponentMigration(spec.id, "skipped")

    version = _package_version(collected)
    try:
        package = install_component_files(
            spec.id,
            version,
            [(path, destination) for path, destination in collected],
            allowlist=[destination for _path, destination in collected],
            # 通配符声明在收集阶段已经落成具体文件名，这里按实际文件逐个要求。
            required_files=[destination for _path, destination in collected],
            packages_dir=packages,
            active_dir=active,
            receipt_metadata={"source_kind": "legacy-tools"},
            package_identity={
                "legacy_root": legacy_root_name,
                "files": sorted(destination for _path, destination in collected),
            },
        )
    except (InstallError, ValueError, OSError) as error:
        return ComponentMigration(
            spec.id, "failed", error=str(error) or error.__class__.__name__
        )

    # 删除之前复核一次：托管副本必须真的能被解析出全部必需文件，否则宁可留着旧的。
    if not _package_is_complete(spec, package):
        return ComponentMigration(
            spec.id,
            "failed",
            package=package,
            error="迁移后的托管副本缺少必需文件，旧文件已保留",
        )

    removed, redundant, errors = _remove_legacy_copies(
        spec, app_root, imported=[path for path, _destination in collected]
    )
    _LOGGER.info("Imported legacy %s as managed package %s", spec.id, package)
    redundant_set = set(redundant)
    _log_removals(
        spec.id,
        imported=[path for path in removed if path not in redundant_set],
        redundant=redundant,
    )
    return ComponentMigration(
        spec.id,
        "imported",
        package=package,
        removed=tuple(removed),
        redundant_removed=tuple(redundant),
        error="; ".join(errors) or None,
    )


def _log_removals(
    component_id: str, *, imported: Sequence[Path], redundant: Sequence[Path]
) -> None:
    """逐条记下删了什么，并把两类删除分开（B-14）。

    「已导入并删除」是收编的正常结果；「作为冗余副本删除」删的是用户在另一个旧
    路径下手工放的、**未经校验**的那一份，两者混在一条计数里就看不出区别了。
    """

    for path in imported:
        _LOGGER.info("Legacy %s: imported and removed %s", component_id, path)
    for path in redundant:
        _LOGGER.info(
            "Legacy %s: removed redundant copy (not imported) %s", component_id, path
        )
