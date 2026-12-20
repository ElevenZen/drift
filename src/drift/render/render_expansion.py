"""AST expansion, path translation, and render collision detection.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Package DAG Construction (build_package_dag)
       - Wraps discovered items as UnknownPathNode children of root_cls,
         constructs package-scoped env_node from pkg_ctx.env_resolve.impact.restricted_env(),
         initializes ExpansionContext (with env_impact and expected_executable_*_paths),
         and calls expand_node_dependencies.

    2. Recursive Dependency & Engine Input Expansion
       - expand_node_dependencies replaces UnknownPathNode entries via
         expand_unknown_path (memoized by translation-aware path_node_key and
         guarded against cycles via visiting_paths -> CyclicDependencyError).
       - Directories route to create_node_for_dir (translate_path ->
         assert_no_render_collisions -> cache hit CachedNode -> DirectoryNode).
       - Files route to create_node_for_file: matches filename suffix against
         ctx.render_engines, translates destination via translate_path, returns
         IndependentFileNode if untranslated & non-template, and rejects N:1
         output collisions via assert_no_render_collisions (RenderCollisionError).
         Static files then consult the process cache (_lookup_cached_hashes,
         bypassed if configured hooks lack +x via check_missing_executable_mode)
         before returning StaticFileNode. Templates first run every invariant
         check and dependency expansion — assert_not_driftignore_template_target
         (ConfigError), _expand_engine_input (derive_engine_input_context +
         expand_unknown_path with visiting_engines cycle detection), engine
         node, and ctx.resolve_env_node_for_engine (exact variable projection
         for internal engines, None when use_env=False, shared env_node
         otherwise) — and only then consult the cache keyed by
         compute_dependency_fingerprint(input, env, engine), returning
         CachedNode (depending on input_node) or EngineOutputFileNode.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Path Translation, Memoization Context & Invariant Guards
        to_node_key(path) -> str
        ExpansionContext (node_refs, collision_map, engine input translation, cycle sets)
        translate_path(path, translation_map) -> Path
        assert_no_render_collisions(dst_path, src_path, collision_map, package_name) -> None
        assert_not_driftignore_template_target(dst_path, file_path, package_name, package_render_dir) -> None
        _lookup_cached_hashes(dst_path, src_path, ctx, dependency_fingerprint) -> Optional[NodeHashes]

    Layer 2: Recursive AST Node Factory & Expansion
        _expand_engine_input(engine, ctx) -> Optional[Node]
        create_node_for_file(file_path, ctx) -> Node
        create_node_for_dir(dir_path, ctx) -> Node
        expand_unknown_path(path, ctx) -> Node
        expand_node_dependencies(root, ctx) -> None

    Layer 3: Package DAG Builder Entry Point
        build_package_dag(root_cls, items, pkg_ctx, render_cache, path_translation, expected_executable_src_paths, expected_executable_dst_paths) -> _RootNodeT
===============================================================================
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Set, Optional, Callable, TypeVar, cast, TYPE_CHECKING

if TYPE_CHECKING:
    from ..config.package_context import PackageContext
    from ..config.render_engine_config import RenderEngineRegistry, RenderEngineConfig
    from ..utils.env_utils import EnvImpact

_RootNodeT = TypeVar("_RootNodeT", bound="Node")

from ..core.constants import (
    CONFIG_DIR_NAME,
    DRIFT_IGNORE_FILE_NAME,
    DRIFT_IGNORE_FILE_NAME_LIST,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_RENDER_DIR_NAME,
    DRIFT_INTERNAL_WORKSPACE_INPUT_DIR_NAME,
    DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME,
)
from ..core.exceptions import RenderCollisionError, ConfigError, CyclicDependencyError
from ..utils.env_utils import canonical_env_key, extract_var_refs, prepare_env_lookup
from ..utils.func_utils import branch, choose, when_none, when_not_none
from ..utils.path_utils import encode_dot_prefix, to_relative_posix
from .render_cache import NodeHashes, RenderCache
from .render_dag import (
    Node,
    JsonNode,
    UnknownPathNode,
    IndependentFileNode,
    StaticFileNode,
    DirectoryNode,
    CachedNode,
    EngineOutputFileNode,
    check_missing_executable_mode,
    compute_dependency_fingerprint,
)


def to_node_key(path: Path) -> str:
    """Converts a Path into a canonical string key for node_refs."""
    return path.as_posix()


@dataclass
class ExpansionContext:
    """State container for AST expansion, node deduplication, and collision detection."""

    drift_root: Path
    package_name: str
    package_render_dir: Path
    package_src_dir: Path
    enable_render: bool
    env_node: JsonNode
    render_engines: "RenderEngineRegistry"
    cache: RenderCache
    env_impact: Optional["EnvImpact"] = None
    path_translation: Dict[Path, Path] = field(default_factory=dict)
    expected_executable_src_paths: FrozenSet[Path] = field(default_factory=frozenset)
    expected_executable_dst_paths: FrozenSet[Path] = field(default_factory=frozenset)
    node_refs: Dict[str, Node] = field(default_factory=dict)
    collision_map: Dict[Path, Path] = field(default_factory=dict)
    visiting_paths: Set[str] = field(default_factory=set)
    visiting_engines: List[str] = field(default_factory=list)

    def get_or_register_node(self, key: str, factory: Callable[[], Node]) -> Node:
        """Retrieves existing node by canonical key or creates and registers it."""
        if key not in self.node_refs:
            self.node_refs[key] = factory()
        return self.node_refs[key]

    def path_node_key(self, path: Path) -> str:
        """Builds a translation-aware memoization key `(src_key::dst_key)` so engine input files inside `src/<pkg>/` never collide with payload nodes."""
        return f"{to_node_key(path)}::{to_node_key(translate_path(path, self.path_translation))}"

    def get_or_register_path_node(self, path: Path, factory: Callable[[], Node]) -> Node:
        """Retrieves or registers a node for a filesystem path using its translation-aware key."""
        return self.get_or_register_node(self.path_node_key(path), factory)

    def resolve_env_node_for_engine(
        self,
        engine: "RenderEngineConfig",
        template_path: Path,
    ) -> Optional[JsonNode]:
        """Resolves the deterministic env JsonNode for a template node based on engine env semantics.

        - Built-in `internal` (`python_envsubst`) engines: extracts exact unescaped `$VAR` / `${VAR}`
          references from `template_path` via `extract_var_refs()` and projects only those keys from
          `env_impact.full_env()` (or `env_node.data`), eliminating cache churn from unrelated
          workspace/package variables or volatile host facts (e.g. `drift_ip_addresses`).
        - External engines with `use_env=False`: returns `None` (no env dependency tracked).
        - External engines with `use_env=True`: returns the package-scoped `self.env_node`.
        """
        if engine.is_internal:
            if not template_path.is_file():
                return self.env_node
            try:
                template_text = template_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return self.env_node
            referenced_vars = extract_var_refs(template_text)
            raw_env: Mapping[str, Any] = when_none(
                when_not_none(self.env_impact, lambda imp: imp.full_env()),
                lambda: choose(isinstance(self.env_node.data, Mapping), self.env_node.data, {}),
            )
            lookup_env: Mapping[str, Any] = prepare_env_lookup(raw_env)
            sorted_vars = sorted(referenced_vars)
            projected: Dict[str, Any] = dict(
                map(lambda v: (v, lookup_env.get(canonical_env_key(v))), sorted_vars)
            )
            return JsonNode(projected)
        if not engine.use_env:
            return None
        return self.env_node

    def get_engine_node(self, engine: "RenderEngineConfig") -> JsonNode:
        """Retrieves or creates a deterministic JsonNode for an engine configuration."""
        key = f"engine:{engine.name}"
        return cast(
            JsonNode,
            self.get_or_register_node(
                key,
                lambda: JsonNode({
                    "name": engine.name,
                    "render_command": engine.render_command,
                    "suffix": engine.suffix,
                    "is_internal": engine.is_internal,
                    "use_env": engine.use_env,
                }),
            ),
        )

    def get_engine_input_translation_rules(self) -> Dict[Path, Path]:
        """Generates path translation rules for engine input files.

        Workspace engine inputs:
            config/<rel_path> -> <package_render_dir>/.drift/render/workspace/<rel_path>
        Package engine inputs:
            <package_src_dir>/<rel_path> -> <package_render_dir>/.drift/render/package/<rel_path>
        """
        render_internal = self.package_render_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_RENDER_DIR_NAME
        return {
            self.drift_root / CONFIG_DIR_NAME: render_internal / DRIFT_INTERNAL_WORKSPACE_INPUT_DIR_NAME,
            self.package_src_dir: render_internal / DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME,
        }

    def derive_engine_input_context(self) -> "ExpansionContext":
        """Creates an ExpansionContext specialized for expanding engine input files,
        using engine input translation rules while sharing node_refs, collision_map,
        and circularity detection state.
        """
        return ExpansionContext(
            drift_root=self.drift_root,
            package_name=self.package_name,
            package_render_dir=self.package_render_dir,
            package_src_dir=self.package_src_dir,
            enable_render=self.enable_render,
            env_node=self.env_node,
            render_engines=self.render_engines,
            cache=self.cache,
            env_impact=self.env_impact,
            path_translation=self.get_engine_input_translation_rules(),
            expected_executable_src_paths=self.expected_executable_src_paths,
            expected_executable_dst_paths=self.expected_executable_dst_paths,
            node_refs=self.node_refs,
            collision_map=self.collision_map,
            visiting_paths=self.visiting_paths,
            visiting_engines=self.visiting_engines,
        )


def translate_path(path: Path, translation_map: Dict[Path, Path]) -> Path:
    """Translates a source path to its destination path using longest matching prefix rule.

    If path matches or is relative to any key in translation_map, transforms it to be relative
    to the corresponding destination value. If no key matches, returns the original path unchanged.
    """
    if path in translation_map:
        return translation_map[path]

    sorted_rules = sorted(
        translation_map.items(),
        key=lambda kv: len(kv[0].parts),
        reverse=True,
    )
    for src_prefix, dst_prefix in sorted_rules:
        try:
            rel = path.relative_to(src_prefix)
            return dst_prefix / rel
        except ValueError:
            continue

    return path


def assert_no_render_collisions(
    dst_path: Path,
    src_path: Path,
    collision_map: Dict[Path, Path],
    package_name: str,
) -> None:
    """Validates that two different source files do not compile to the same output destination.

    Raises:
        RenderCollisionError: If dst_path is already mapped to a different input file.
    """
    if dst_path in collision_map and collision_map[dst_path] != src_path:
        prev_file = collision_map[dst_path]
        raise RenderCollisionError(
            f"Multiple source files in package '{package_name}' render to the same destination path '{dst_path.as_posix()}': "
            f"'{prev_file.as_posix()}' and '{src_path.as_posix()}'."
        )


def assert_not_driftignore_template_target(
    dst_path: Path,
    file_path: Path,
    package_name: str,
    package_render_dir: Path,
) -> None:
    """Validates that a template does not dynamically target .drift_ignore.

    Raises:
        ConfigError: If dst_path decodes or matches .drift_ignore.
    """
    target_name = encode_dot_prefix(Path(dst_path.name)).name
    if target_name in DRIFT_IGNORE_FILE_NAME_LIST:
        target_rel = to_relative_posix(dst_path, package_render_dir)
        raise ConfigError(
            f"Package '{package_name}' cannot render template '{file_path.name}' to '{target_rel}'. "
            f"'{DRIFT_IGNORE_FILE_NAME}' is a static configuration file and must be placed directly at the package root."
        )


def _lookup_cached_hashes(
    dst_path: Path,
    src_path: Path,
    ctx: ExpansionContext,
    dependency_fingerprint: Optional[str] = None,
) -> Optional[NodeHashes]:
    """Queries the process-level RenderCache, bypassing it when a configured hook source/output lacks +x."""
    has_missing_exec_bit = (
        check_missing_executable_mode(dst_path, ctx.expected_executable_dst_paths)
        or check_missing_executable_mode(src_path, ctx.expected_executable_src_paths)
    )
    return branch(
        has_missing_exec_bit,
        lambda: None,
        lambda: ctx.cache.get(dst_path, src_path=src_path, dependency_fingerprint=dependency_fingerprint),
    )


def _expand_engine_input(engine: "RenderEngineConfig", ctx: ExpansionContext) -> Optional[Node]:
    """Recursively expands engine.input_file (if declared), raising CyclicDependencyError on engine input cycles."""
    if engine.input_file is None:
        return None
    if engine.name in ctx.visiting_engines:
        cycle_str = " -> ".join(ctx.visiting_engines + [engine.name])
        raise CyclicDependencyError(
            f"Cyclic dependency detected: render engine inputs form a cycle: {cycle_str}."
        )
    ctx.visiting_engines.append(engine.name)
    try:
        return expand_unknown_path(engine.input_file, ctx.derive_engine_input_context())
    finally:
        ctx.visiting_engines.pop()


def create_node_for_file(file_path: Path, ctx: ExpansionContext) -> Node:
    """Creates a concrete Node for a file path based on running cache, engine matching,
    path translation, and collision detection.

    Every invariant check (collisions, `.drift_ignore` template targets, engine input cycles)
    runs before the RenderCache is consulted so warm-cache runs cannot mask newly introduced
    configuration errors.
    """
    # 1. Determine stripped path by matching engine suffix strictly against the filename (never ancestor folders)
    engine = branch(
        ctx.enable_render,
        lambda: ctx.render_engines.find_engine_for_file(file_path.name),
        lambda: None,
    )
    stripped_path: Path = when_none(
        when_not_none(engine, lambda eng: file_path.with_name(eng.strip_suffix(file_path.name))),
        file_path,
    )

    # 2. Translate stripped path to target destination path via path_translation
    dst_path = translate_path(stripped_path, ctx.path_translation)

    # 3. If the file is not handled by an engine and is not translated into a new output path,
    # it represents an untranslated external or leaf file dependency.
    if engine is None and dst_path == file_path:
        return IndependentFileNode(file_path)

    # 4. Early collision check on dst_path (runs before CachedNode so warm-cache runs still catch newly added collisions)
    assert_no_render_collisions(dst_path, file_path, ctx.collision_map, ctx.package_name)
    ctx.collision_map[dst_path] = file_path

    # 5. Static files: the source stat fingerprint fully determines the cached output
    if engine is None:
        cached_static = _lookup_cached_hashes(dst_path, file_path, ctx)
        if cached_static is not None:
            return CachedNode(dst_path, src_path=file_path, hashes=cached_static)
        return StaticFileNode(dst_path=dst_path, src_path=file_path)

    # 6. Templates: validate targets and expand every dependency before consulting the cache
    assert_not_driftignore_template_target(dst_path, file_path, ctx.package_name, ctx.package_render_dir)
    input_node = _expand_engine_input(engine, ctx)
    engine_node = ctx.get_engine_node(engine)
    resolved_env_node = ctx.resolve_env_node_for_engine(engine, file_path)

    # 7. Cache hit requires matching engine/env/input dependency hashes (None when the input still needs digestion)
    fingerprint = compute_dependency_fingerprint((input_node, resolved_env_node, engine_node))
    cached_template = branch(
        fingerprint is None,
        lambda: None,
        lambda: _lookup_cached_hashes(dst_path, file_path, ctx, dependency_fingerprint=fingerprint),
    )
    if cached_template is not None:
        return CachedNode(
            dst_path,
            src_path=file_path,
            hashes=cached_template,
            depends_on=list(filter(None, (input_node,))),
        )
    return EngineOutputFileNode(
        dst_path=dst_path,
        input_node=input_node,
        template_node=IndependentFileNode(file_path),
        env_node=resolved_env_node,
        engine_node=engine_node,
        engine_config=engine,
    )


def create_node_for_dir(dir_path: Path, ctx: ExpansionContext) -> Node:
    """Creates a DirectoryNode (or CachedNode on a valid cache hit) after collision detection."""
    dst_path = translate_path(dir_path, ctx.path_translation)
    assert_no_render_collisions(dst_path, dir_path, ctx.collision_map, ctx.package_name)
    ctx.collision_map[dst_path] = dir_path
    cached_hashes = ctx.cache.get(dst_path, src_path=dir_path)
    if cached_hashes is not None:
        return CachedNode(dst_path, src_path=dir_path, hashes=cached_hashes)
    return DirectoryNode(dst_path=dst_path, src_path=dir_path)


def expand_unknown_path(path: Path, ctx: ExpansionContext) -> Node:
    """Expands an UnknownPathNode into its concrete cached, template, or static node,
    reusing existing references from node_refs via get_or_register_path_node.
    """
    memo_key = ctx.path_node_key(path)
    if memo_key in ctx.node_refs:
        return ctx.node_refs[memo_key]
    src_key = to_node_key(path)
    if src_key in ctx.visiting_paths:
        raise CyclicDependencyError(
            f"Cyclic dependency detected: path '{path.as_posix()}' forms a cycle during expansion."
        )
    ctx.visiting_paths.add(src_key)
    try:
        return ctx.get_or_register_path_node(
            path,
            lambda: create_node_for_dir(path, ctx) if path.is_dir() else create_node_for_file(path, ctx),
        )
    finally:
        ctx.visiting_paths.discard(src_key)


def expand_node_dependencies(root: Node, ctx: ExpansionContext) -> None:
    """Expands all UnknownPathNode dependencies of a root node into concrete AST nodes."""
    expanded: list[Node] = []
    for dep in root.depends_on:
        if isinstance(dep, UnknownPathNode):
            expanded.append(expand_unknown_path(dep.src_path, ctx))
        else:
            expanded.append(dep)
    root.depends_on = expanded


def build_package_dag(
    root_cls: Callable[[str, List[Node]], _RootNodeT],
    items: Iterable[Path],
    pkg_ctx: "PackageContext",
    render_cache: RenderCache,
    path_translation: Dict[Path, Path],
    expected_executable_src_paths: FrozenSet[Path] = frozenset(),
    expected_executable_dst_paths: FrozenSet[Path] = frozenset(),
) -> _RootNodeT:
    """Constructs and expands a package-scoped AST Merkle DAG (Phase 2 Hooks or Phase 3 Payload).

    NOTE: env_node deliberately hashes pkg_ctx.env_resolve.impact.restricted_env() rather than
    the entire ambient os.environ. Hashing os.environ would capture volatile session noise
    (SHLVL, _, OLDPWD, SSH_AUTH_SOCK, TMUX_PANE, etc.), destroying Merkle cache invariance
    and resulting in a 0% cache hit rate across terminal sessions. If templates require host
    environment variables, users should declare them in [env.fallback] (e.g. USER = "${USER}")
    so they are deterministically tracked in restricted_env.
    """
    pkg_name = pkg_ctx.package_name
    initial_nodes: List[Node] = list(map(UnknownPathNode, items))
    root_node = root_cls(pkg_name, initial_nodes)

    env_impact = pkg_ctx.env_resolve.impact
    env_node = JsonNode(env_impact.restricted_env())
    exp_ctx = ExpansionContext(
        package_name=pkg_name,
        enable_render=pkg_ctx.enable_render,
        env_node=env_node,
        render_engines=pkg_ctx.render_engines,
        cache=render_cache,
        env_impact=env_impact,
        path_translation=path_translation,
        expected_executable_src_paths=expected_executable_src_paths,
        expected_executable_dst_paths=expected_executable_dst_paths,
        drift_root=pkg_ctx.drift_root,
        package_render_dir=pkg_ctx.render_dir,
        package_src_dir=pkg_ctx.source_dir,
    )
    expand_node_dependencies(root_node, exp_ctx)
    return root_node


