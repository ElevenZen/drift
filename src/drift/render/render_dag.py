"""Universal Dependency Graph (DAG) node definitions and polymorphic digestion.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Executable Mode & Subtree Hash Invariants
       - check_missing_executable_mode detects POSIX hook files lacking 0o111.
       - ensure_executable_mode / _apply_executable_mode_if_configured enforce
         0o755 inside the DAG before Merkle hashing on both configured source
         hooks (IndependentFileNode) and rendered hooks (StaticFileNode,
         EngineOutputFileNode).
       - collect_node_subtree_hashes gathers active Merkle hashes (and nested
         subtree_hashes) from rendered EngineOutputFileNode.input_node trees so
         CachedNode preserves child lockfile hashes across warm cache hits.

    2. Polymorphic Leaf Artifact Digestion
       - IndependentFileNode: enforces 0o755 on expected_executable_src_paths
         (non-dry-run) and computes its Merkle hash.
       - StaticFileNode / EngineOutputFileNode: checks lockfile cache via
         check_and_apply_cache, copies static files or compiles templates via
         render_template_to_file with read-only context.env_impact.full_env()
         (or None when engine_config.use_env is False, without mutating os.environ),
         applies 0o755 for configured hooks before Merkle hashing, attaches
         subtree_hashes (EngineOutputFileNode), and populates context.cache.
       - DirectoryNode: checks cache, creates directory and touches .drift_keep
         stub, tracks both directory and .drift_keep in rendered/skipped paths.
       - CachedNode: reuses cached NodeHashes, preserves existing .drift_keep,
         propagates merkle_hash and subtree_hashes to active_hashes, and emits
         SKIP_IDENTICAL.

    3. Phase 1 / 2 / 3 Root Container Digestion
       - PackageConfigNode (Phase 1): parses/merges dependency TOMLs, applies
         dynamic drift_package.py via apply_package_hook, interpolates variables
         via resolve_and_interpolate_package_config, writes .drift/drift_package.toml
         (or SKIP_IDENTICAL), prunes obsolete configs via prune_obsolete_config_files,
         updates RenderBucket.CONFIG + saves lockfile, and constructs PackageConfig.
       - PackageHooksNode (Phase 2): hashes container, prunes obsolete hooks via
         prune_obsolete_hooks, updates RenderBucket.HOOKS, and saves lockfile.
       - PackagePayloadNode (Phase 3): hashes container, prunes obsolete payload
         files via prune_obsolete_payload_files, updates RenderBucket.PAYLOAD,
         and saves lockfile.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Logging, Executable Permission & Subtree Hash Helpers
        _log_digested_action(action, context) -> None
        check_missing_executable_mode(path, expected_executable_paths) -> bool
        ensure_executable_mode(path, label) -> None
        _apply_executable_mode_if_configured(dst_path, context) -> None
        collect_node_subtree_hashes(node) -> Tuple[str, ...]

    Layer 2: Base & Primitive DAG Nodes
        Node, TextNode, JsonNode, PathNode, FileNode, UnknownPathNode,
        IndependentFileNode

    Layer 3: Digestible Leaf Artifact Nodes
        StaticFileNode, DirectoryNode, CachedNode, EngineOutputFileNode

    Layer 4: Phase Container Root Nodes
        PackageConfigNode, PackageHooksNode, PackagePayloadNode
===============================================================================
"""

from __future__ import annotations

import json
import logging
import hashlib
import shutil
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import FrozenSet, List, Optional, Any, Generic, Tuple, TypeVar, TYPE_CHECKING

_DstT = TypeVar("_DstT", bound=Optional[Path])
_SrcT = TypeVar("_SrcT", bound=Optional[Path])

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..config.render_engine_config import RenderEngineConfig
    from ..config.workspace_config import WorkspaceConfig
    from ..config.package_config import PackageConfig
    from .render_digester import DigestionContext

from ..core.constants import PACKAGE_CONFIG_FILE_NAME
from ..core.file_action import FileAction, NormalFileAction, FileActionType, format_action_line
from .render_cache import NodeHashes
from ..utils.func_utils import branch, choose


def _log_digested_action(action: FileAction, context: "DigestionContext") -> None:
    """Logs action line using logger.debug when context.silent=True, or logger.info otherwise."""
    line = format_action_line(action, drift_root=context.drift_root)
    if context.silent:
        logger.debug(line)
    else:
        logger.info(line)


def check_missing_executable_mode(path: Path, expected_executable_paths: FrozenSet[Path]) -> bool:
    """Returns True on POSIX when path is in expected_executable_paths and exists without executable bits."""
    if sys.platform == "win32" or path not in expected_executable_paths or not path.is_file():
        return False
    try:
        return not bool(path.stat().st_mode & 0o111)
    except OSError:
        return False


def ensure_executable_mode(path: Path, label: str) -> None:
    """Ensures a regular file has 0o755 executable bits on POSIX if missing."""
    if sys.platform == "win32" or not path.is_file():
        return
    try:
        mode = path.stat().st_mode
        if not (mode & 0o111):
            path.chmod(mode | 0o755)
    except OSError as e:
        logger.debug(f"Could not chmod {label} hook file '{path.as_posix()}': {e}")


def _apply_executable_mode_if_configured(dst_path: Path, context: "DigestionContext") -> None:
    """Ensures 0o755 executable bits on POSIX before hashing when dst_path is a configured hook."""
    if dst_path in context.expected_executable_dst_paths:
        ensure_executable_mode(dst_path, label="rendered")


def collect_node_subtree_hashes(node: "Node") -> Tuple[str, ...]:
    """Collects active Merkle hashes from rendered child PathNodes (such as engine input_nodes)."""
    if not isinstance(node, EngineOutputFileNode) or node.input_node is None:
        return ()
    inp = node.input_node
    if isinstance(inp, IndependentFileNode) or not isinstance(inp, PathNode):
        return ()
    own_active = (inp.merkle_hash,) if inp.merkle_hash is not None else ()
    nested = inp.hashes.subtree_hashes if inp.hashes is not None else ()
    return tuple(dict.fromkeys((*own_active, *nested)))


# =====================================================================
# Layer 1: Node Definitions & Invariants
# =====================================================================

@dataclass
class Node:
    """Universal dependency graph node with Merkle hash storage."""

    value: str
    depends_on: List["Node"] = field(default_factory=list)
    hashes: Optional[NodeHashes] = None

    @property
    def own_hash(self) -> Optional[str]:
        return self.hashes.own_hash if self.hashes else None

    @property
    def merkle_hash(self) -> Optional[str]:
        return self.hashes.merkle_hash if self.hashes else None

    def digest(self, context: "DigestionContext") -> None:
        """Default digestion for leaf/dependency nodes."""
        from .render_hasher import compute_merkle_node_hash

        compute_merkle_node_hash(self, package_render_dir=context.absolute_package_render_dir)


@dataclass(init=False)
class TextNode(Node):
    """Raw text content node. Computes SHA-256 hash at construction."""

    def __init__(self, content: str):
        h = hashlib.sha256(content.encode("utf-8")).hexdigest()
        super().__init__(value=content, depends_on=[], hashes=NodeHashes(own_hash=h, merkle_hash=h))


@dataclass(init=False)
class JsonNode(TextNode):
    """Deterministic JSON text node with sorted keys, retaining original data for rendering."""

    data: Any

    def __init__(self, data: Any):
        normalized_json = json.dumps(data, sort_keys=True, separators=(",", ":"))
        super().__init__(normalized_json)
        self.data = data


@dataclass(init=False)
class PathNode(Node, Generic[_DstT, _SrcT]):
    """Base class for any node representing a filesystem path (file or directory)."""

    dst_path: _DstT
    src_path: _SrcT

    def __init__(
        self,
        dst_path: _DstT = None,  # type: ignore[assignment]
        src_path: _SrcT = None,  # type: ignore[assignment]
        depends_on: Optional[List[Node]] = None,
        hashes: Optional[NodeHashes] = None,
    ):
        primary_path = dst_path if dst_path is not None else src_path
        super().__init__(
            value=primary_path.as_posix() if primary_path is not None else "",
            depends_on=depends_on or [],
            hashes=hashes,
        )
        self.dst_path = dst_path
        self.src_path = src_path


@dataclass(init=False)
class FileNode(PathNode[Path, _SrcT], Generic[_SrcT]):
    """Base class for any node representing a file path."""

    def __init__(
        self,
        dst_path: Path,
        src_path: _SrcT = None,  # type: ignore[assignment]
        depends_on: Optional[List[Node]] = None,
        hashes: Optional[NodeHashes] = None,
    ):
        super().__init__(dst_path=dst_path, src_path=src_path, depends_on=depends_on, hashes=hashes)


@dataclass(init=False)
class UnknownPathNode(PathNode[Optional[Path], Path]):
    """Placeholder AST node whose concrete type is resolved during expansion."""

    def __init__(self, src_path: Path):
        super().__init__(dst_path=None, src_path=src_path)


@dataclass(init=False)
class IndependentFileNode(FileNode[Path]):
    """Unmanaged source asset or template (leaf file node)."""

    def __init__(self, src_path: Path):
        super().__init__(dst_path=src_path, src_path=src_path)

    def digest(self, context: "DigestionContext") -> None:
        if not context.dry_run and self.src_path in context.expected_executable_src_paths:
            ensure_executable_mode(self.src_path, label="source")
        super().digest(context)


@dataclass(init=False)
class StaticFileNode(FileNode[Path]):
    """1:1 copied static file."""

    def __init__(self, dst_path: Path, src_path: Path):
        super().__init__(dst_path=dst_path, src_path=src_path, depends_on=[IndependentFileNode(src_path)])

    def digest(self, context: "DigestionContext") -> None:
        from .render_digester import check_and_apply_cache
        from .render_hasher import compute_merkle_node_hash, format_hash_log

        if check_and_apply_cache(self, self.dst_path, context):
            return

        if not self.src_path.is_file():
            raise FileNotFoundError(f"Static source file not found: {self.src_path}")

        action_type = (
            FileActionType.UPDATE_COPY
            if self.dst_path.is_file()
            else FileActionType.CREATE_COPY
        )
        action = NormalFileAction(
            action_type=action_type,
            src_path=self.src_path,
            dst_path=self.dst_path,
        )
        context.result.actions.append(action)
        _log_digested_action(action, context)

        if not context.dry_run:
            self.dst_path.parent.mkdir(parents=True, exist_ok=True)
            if self.src_path != self.dst_path:
                try:
                    shutil.copy2(self.src_path, self.dst_path)
                except shutil.SameFileError:
                    pass
            _apply_executable_mode_if_configured(self.dst_path, context)

        self.hashes = None
        m_h = compute_merkle_node_hash(self, package_render_dir=context.absolute_package_render_dir)
        context.result.rendered_paths.append(self.dst_path)
        context.add_active_hash(m_h)
        logger.debug(
            f"[Digest] StaticFileNode '{self.dst_path}': own_hash={format_hash_log(self.own_hash)}, merkle_hash={format_hash_log(m_h)}."
        )
        if context.cache is not None:
            context.cache.set(self.dst_path, self.hashes, src_path=self.src_path)


@dataclass(init=False)
class DirectoryNode(PathNode[Path, Optional[Path]]):
    """Empty directory synchronization target (.drift_keep)."""

    def __init__(self, dst_path: Path, src_path: Optional[Path] = None):
        super().__init__(dst_path=dst_path, src_path=src_path)

    def digest(self, context: "DigestionContext") -> None:
        from ..core.constants import DRIFT_KEEP_FILE_NAME
        from .render_digester import check_and_apply_cache
        from .render_hasher import compute_merkle_node_hash, format_hash_log

        keep_file = self.dst_path / DRIFT_KEEP_FILE_NAME
        if check_and_apply_cache(self, self.dst_path, context):
            context.result.skipped_paths.append(keep_file)
            return

        if not context.dry_run:
            self.dst_path.mkdir(parents=True, exist_ok=True)
            keep_file.touch()

        action = NormalFileAction(
            action_type=FileActionType.ENSURE_DIR,
            src_path=self.src_path,
            dst_path=self.dst_path,
        )
        context.result.actions.append(action)
        _log_digested_action(action, context)

        self.hashes = None
        m_h = compute_merkle_node_hash(self, package_render_dir=context.absolute_package_render_dir)
        context.result.rendered_paths.append(self.dst_path)
        context.result.rendered_paths.append(keep_file)
        context.add_active_hash(m_h)
        logger.debug(
            f"[Digest] DirectoryNode '{self.dst_path}': own_hash={format_hash_log(self.own_hash)}, merkle_hash={format_hash_log(m_h)}."
        )
        if context.cache is not None:
            context.cache.set(self.dst_path, self.hashes, src_path=self.src_path or self.dst_path)


@dataclass(init=False)
class CachedNode(FileNode[Path]):
    """Node representing an output already digested in the current run."""

    def __init__(
        self,
        dst_path: Path,
        src_path: Path,
        hashes: Optional[NodeHashes] = None,
    ):
        super().__init__(dst_path=dst_path, src_path=src_path, hashes=hashes)

    def digest(self, context: "DigestionContext") -> None:
        from ..core.constants import DRIFT_KEEP_FILE_NAME

        context.result.skipped_paths.append(self.dst_path)
        keep_file = self.dst_path / DRIFT_KEEP_FILE_NAME
        if keep_file.is_file():
            context.result.skipped_paths.append(keep_file)
        context.add_active_hash(self.merkle_hash)
        if self.hashes is not None:
            for sub_h in self.hashes.subtree_hashes:
                context.add_active_hash(sub_h)
        action = NormalFileAction(
            action_type=FileActionType.SKIP_IDENTICAL,
            src_path=self.src_path,
            dst_path=self.dst_path,
        )
        context.result.actions.append(action)
        logger.debug(format_action_line(action, drift_root=context.drift_root))


@dataclass(init=False)
class EngineOutputFileNode(FileNode[Path]):
    """Template compiled by a render engine."""

    input_node: Optional[Node]
    template_node: PathNode[Any, Path]
    env_node: Optional[JsonNode]
    engine_node: JsonNode
    engine_config: Optional["RenderEngineConfig"]

    def __init__(
        self,
        dst_path: Path,
        input_node: Optional[Node],
        template_node: PathNode[Any, Path],
        env_node: Optional[JsonNode],
        engine_node: JsonNode,
        engine_config: Optional["RenderEngineConfig"] = None,
    ):
        deps: List[Node] = list(filter(None, (input_node, template_node, env_node, engine_node)))
        super().__init__(dst_path=dst_path, src_path=template_node.src_path, depends_on=deps)
        self.input_node = input_node
        self.template_node = template_node
        self.env_node = env_node
        self.engine_node = engine_node
        self.engine_config = engine_config

    def digest(self, context: "DigestionContext") -> None:
        from .render_digester import check_and_apply_cache
        from .render_hasher import compute_merkle_node_hash, format_hash_log
        from .render_core import render_template_to_file

        if check_and_apply_cache(self, self.dst_path, context):
            return

        tmpl = self.src_path
        if not tmpl.is_file():
            raise FileNotFoundError(f"Template source file not found: {tmpl}")

        dst = self.dst_path
        in_file = self.input_node.dst_path if isinstance(self.input_node, PathNode) and self.input_node.dst_path is not None else None

        if self.engine_config is None:
            raise ValueError(f"EngineOutputFileNode for '{self.dst_path}' lacks engine_config")

        action = NormalFileAction(
            action_type=FileActionType.RENDER_ITEM,
            src_path=tmpl,
            dst_path=dst,
            reason=self.engine_config.name,
        )
        context.result.actions.append(action)
        _log_digested_action(action, context)

        if not context.dry_run:
            template_env = branch(
                self.engine_config.use_env,
                context.env_impact.full_env,
                lambda: None,
            )
            mask_keys = choose(
                self.engine_config.use_env,
                context.env_impact.secret_keys,
                frozenset(),
            )
            render_template_to_file(
                engine_config=self.engine_config,
                drift_root=context.drift_root,
                template_file_path=tmpl,
                output_file_path=dst,
                input_file_path=in_file,
                env=template_env,
                mask_env_keys=mask_keys,
            )
            _apply_executable_mode_if_configured(dst, context)

        self.hashes = None
        m_h = compute_merkle_node_hash(self, package_render_dir=context.absolute_package_render_dir)
        if self.hashes is not None:
            self.hashes = replace(self.hashes, subtree_hashes=collect_node_subtree_hashes(self))
        context.result.rendered_paths.append(self.dst_path)
        context.add_active_hash(m_h)
        logger.debug(
            f"[Digest] EngineOutputFileNode '{self.dst_path}': own_hash={format_hash_log(self.own_hash)}, merkle_hash={format_hash_log(m_h)} (engine={self.engine_config.name})."
        )
        if context.cache is not None:
            context.cache.set(self.dst_path, self.hashes, src_path=tmpl)


@dataclass(init=False)
class PackageConfigNode(FileNode[Optional[Path]]):
    """Root container for Phase 1: Package configuration compilation and variable stitching."""

    package_dir: Path
    workspace_config: "WorkspaceConfig"
    package_config: Optional["PackageConfig"]
    source_files: List[Path]

    def __init__(
        self,
        dst_path: Path,
        sources: List[Node],
        package_dir: Path,
        workspace_config: "WorkspaceConfig",
    ):
        source_file = package_dir / PACKAGE_CONFIG_FILE_NAME
        # Determine primary source for hashing:
        # if static config file exists, use it;
        # otherwise, use first available source node with a src_path.
        primary_src: Path = branch(
                source_file.exists(),
                lambda: source_file,
                lambda: next(filter(None,
                                    map(lambda s: getattr(s, "src_path", None),
                                        sources)),  # type: ignore
                             None))
        super().__init__(dst_path=dst_path, src_path=primary_src, depends_on=list(sources))
        self.package_dir = package_dir
        self.workspace_config = workspace_config
        self.package_config = None
        self.source_files = []

    def digest(self, context: "DigestionContext") -> None:
        from ..config.package_config import PackageConfig
        from ..config.package_loader import resolve_and_interpolate_package_config
        from ..core.constants import CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION, SYNTAX_VERSION_KEY
        from ..core.exceptions import ConfigError
        from ..hooks.package_config_hook import apply_package_hook
        from ..utils.config_utils import parse_config_toml, parse_syntax_version
        from ..utils.func_utils import when_none
        from ..utils.toml_utils import merge_toml, dump_toml
        from .render_digester import prune_obsolete_config_files
        from .render_hasher import compute_merkle_node_hash, format_hash_log
        from .render_lock import RenderBucket
        
        # 1. Parse and merge TOMLs from resolved dependencies
        combined_dict: dict = {}
        source_files: list[Path] = []

        for dep in self.depends_on:
            if isinstance(dep, PathNode):
                if dep.src_path is not None:
                    source_files.append(dep.src_path)
                if dep.dst_path is not None and dep.dst_path.is_file():
                    is_rendered_template = isinstance(dep, EngineOutputFileNode) or (
                        dep.src_path is not None and dep.src_path.name != dep.dst_path.name
                    )
                    effective_src = when_none(dep.src_path, dep.dst_path)
                    parsed_dep = parse_config_toml(
                        dep.dst_path.read_text(encoding="utf-8"),
                        source_path=effective_src,
                        is_rendered_template=is_rendered_template,
                    )
                    if SYNTAX_VERSION_KEY in parsed_dep:
                        parse_syntax_version(
                            parsed_dep,
                            supported_version=CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
                            context=f"package '{context.package_name}' configuration file '{effective_src.name}'",
                        )
                    combined_dict = merge_toml(combined_dict, parsed_dep)
                else:
                    raise FileNotFoundError(f"Dependency output file not found: {dep.dst_path}")

        # 2. Dynamic Python package hook
        combined_dict, hook_path = apply_package_hook(
            self.package_dir,
            combined_dict,
            self.workspace_config,
        )
        if hook_path:
            source_files.append(hook_path)

        if not combined_dict:
            raise ConfigError(
                f"Package configuration for '{self.package_dir.name}' is empty. "
                f"At least one configuration file or package hook in '{self.package_dir}' must provide valid configuration."
            )

        # 3. Variable stitching & interpolation
        stitched_dict, env_res = resolve_and_interpolate_package_config(
            combined_dict,
            package_name=context.package_name,
            workspace_config=self.workspace_config,
        )

        # 4. Write final stitched TOML to render/<pkg>/.drift/drift_package.toml
        target_path = self.dst_path
        new_content = dump_toml(stitched_dict)
        already_matched = False
        if not context.force and target_path.is_file():
            try:
                already_matched = (target_path.read_text(encoding="utf-8") == new_content)
            except Exception:
                already_matched = False

        action_type = (
            FileActionType.SKIP_IDENTICAL if already_matched else FileActionType.WRITE_CONFIG
        )
        action = NormalFileAction(
            action_type=action_type,
            src_path=self.src_path or target_path,
            dst_path=target_path,
        )
        context.result.actions.append(action)
        _log_digested_action(action, context)

        if not context.dry_run and not already_matched:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(new_content, encoding="utf-8")

        # 5. Merkle hash calculation
        self.hashes = None
        m_h = compute_merkle_node_hash(self, package_render_dir=context.absolute_package_render_dir)
        if already_matched:
            context.result.skipped_paths.append(self.dst_path)
        else:
            context.result.rendered_paths.append(self.dst_path)
        context.add_active_hash(m_h)
        logger.debug(
            f"[Digest] PackageConfigNode '{self.dst_path}': own_hash={format_hash_log(self.own_hash)}, merkle_hash={format_hash_log(m_h)}."
        )
        if context.cache is not None:
            context.cache.set(self.dst_path, self.hashes, src_path=self.src_path)

        # 6. Prune obsolete configs
        pruned = prune_obsolete_config_files(context)
        context.result.pruned_paths.extend(pruned)
        for p in pruned:
            context.result.actions.append(
                NormalFileAction(action_type=FileActionType.DELETE_ITEM, dst_path=p)
            )

        # 7. Update lockfile bucket
        context.lockfile.update_bucket_hashes(RenderBucket.CONFIG, context.active_hashes)
        context.save_lockfile()

        # 8. Model construction
        self.source_files = source_files
        self.package_config = PackageConfig.from_dict(
            stitched_dict,
            package_name=context.package_name,
            workspace_config=self.workspace_config,
            source_files=source_files,
        )


@dataclass(init=False)
class PackageHooksNode(Node):
    """Root container for Phase 2 (Hooks)."""

    def __init__(self, pkg_name: str, hook_nodes: List[Node]):
        super().__init__(value=pkg_name, depends_on=hook_nodes)

    def digest(self, context: "DigestionContext") -> None:
        from .render_digester import prune_obsolete_hooks
        from .render_lock import RenderBucket

        super().digest(context)
        context.add_active_hash(self.merkle_hash)

        pruned = prune_obsolete_hooks(context)
        context.result.pruned_paths.extend(pruned)
        context.result.actions.extend(
            NormalFileAction(action_type=FileActionType.DELETE_ITEM, dst_path=p)
            for p in pruned
        )
        context.lockfile.update_bucket_hashes(RenderBucket.HOOKS, context.active_hashes)
        context.save_lockfile()


@dataclass(init=False)
class PackagePayloadNode(Node):
    """Root Merkle container for Phase 3 (Payload)."""

    def __init__(self, pkg_name: str, payload_nodes: List[Node]):
        super().__init__(value=pkg_name, depends_on=payload_nodes)

    def digest(self, context: "DigestionContext") -> None:
        from .render_digester import prune_obsolete_payload_files
        from .render_lock import RenderBucket

        super().digest(context)
        context.add_active_hash(self.merkle_hash)

        pruned = prune_obsolete_payload_files(context)
        context.result.pruned_paths.extend(pruned)
        context.result.actions.extend(
            NormalFileAction(action_type=FileActionType.DELETE_ITEM, dst_path=p)
            for p in pruned
        )
        context.lockfile.update_bucket_hashes(RenderBucket.PAYLOAD, context.active_hashes)
        context.save_lockfile()

