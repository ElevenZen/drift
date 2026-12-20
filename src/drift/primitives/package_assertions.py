"""Package Pre-flight Validation Guards & Assertion Helpers.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pre-flight Assertion Guards:
    - assert_packages_hooks_exist(pkg_metadata, hook_names=(), will_install_payload=False)
        * Inspects lifecycle & custom hook files across all target packages via check_missing_hooks.
        * Aggregates all missing or non-file hooks across the batch.
        * Raises HookMissingError(packages=[...]) if any failures are detected.

    - assert_install_pkg_dirs_clean(install_base, packages)
        * Inspects install/ package directories for uncommitted git modifications via has_uncommitted_modifications.
        * Aggregates all dirty package directories across the batch.
        * Raises DriftDetectedError(packages=[...]) if any unclean directories are detected.

    - assert_packages_not_in_midway_state(packages, state_registry)
        * Inspects package states in state.toml to ensure none are in midway transaction state ('staging' or 'installing').
        * Aggregates all midway packages across the batch.
        * Raises MidwayTransactionError(packages=[...]) if any are detected.

    - assert_packages_install_dirs_exist(install_base, packages)
        * Inspects install/ repository base directory to ensure each package directory exists.
        * Aggregates all missing directories across the batch.
        * Raises PackageInstallDirMissingError(packages=[...]) if any packages are unstaged.

    - assert_packages_target_dirs_valid(pkg_metadata, workspace_config)
        * Validates that destination target directories are absolute paths and not within or equal to drift_root.
        * Aggregates all non-absolute or collision violations across the batch.
        * Raises ConfigError(packages=[...]) if non-absolute, or InstallCollisionError(packages=[...]) if inside drift_root.

    - assert_packages_target_dirs_writable(pkg_metadata)
        * Validates that host destination target directories are writable before applying changes.
        * Aggregates all permission failures across the batch via try-except.
        * Raises TargetPermissionError(packages=[...]) if any target directory is not writable.

    - assert_no_cross_package_conflicts(workspace_config, discovered_packages, pkg_metadata_map, state_registry)
        * Audits destination paths for cross-package collisions before executing deployments.
        * Aggregates all intra-batch and inter-package conflicts across the workspace.
        * Raises CrossPackageCollisionError(packages=[...], conflicts=...) if any collisions are detected.

    - assert_required_package_dependencies_exist(pkg_dependencies_map, universe_names)
        * Validates that all required dependencies exist within the available package universe.
        * Aggregates all missing dependencies across packages and raises MissingDependencyError.

    - assert_no_cyclic_package_dependencies(pkg_dependencies_map)
        * Validates that package dependencies form a valid DAG with no cyclic dependencies.
        * Prunes absent dependencies prior to cycle detection and raises CyclicDependencyError.

    - assert_no_broken_dependencies_on_uninstall(packages_to_uninstall, remaining_metadata)
        * Validates that removing packages will not leave remaining installed packages with unsatisfied dependencies.
        * Aggregates all broken dependencies across remaining packages and raises MissingDependencyError.

    - assert_target_packages_enabled(workspace_config, target_packages, adhoc, force, command_name)
        * Inspects explicitly targeted packages via check_disabled_target_packages.
        * Blocks deployment or planning of disabled packages unless adhoc=True or force=True.
        * Raises PackageDisabledError(packages=[...]) if any disabled packages are detected.

    - resolve_package_install_order(pkg_dependencies_map)
        * Resolves topological install order from package dependency declarations.
        * Prunes absent dependencies from DAG edges and detects cycles using Kahn's algorithm (CyclicDependencyError).

    - resolve_package_uninstall_order(pkg_dependencies_map)
        * Resolves reverse topological uninstallation order (dependents before prerequisites).

    - resolve_target_package_order(target_metadata, state_registry, workspace_config, no_deps)
        * Assembles the full dependency universe combining targeted packages with installed packages in StateRegistry.
        * Optionally validates required dependencies exist, resolves topological order, and filters targeted packages.

-------------------------------------------------------------------------------
Layers:
    Layer 1: Package-level Pre-flight Assertion Primitives
        assert_packages_hooks_exist
        check_dirty_staged_pkgs
        assert_install_pkg_dirs_clean
        assert_packages_not_in_midway_state
        assert_packages_install_dirs_exist
        assert_packages_target_dirs_valid
        assert_packages_target_dirs_writable
        assert_no_cross_package_conflicts
        assert_required_package_dependencies_exist
        assert_no_cyclic_package_dependencies
        assert_no_broken_dependencies_on_uninstall
        check_disabled_target_packages
        assert_target_packages_enabled
        resolve_package_install_order
        resolve_package_uninstall_order
        resolve_target_package_order
==============================================================================="""

import shlex
import collections
import itertools
from pathlib import Path
from typing import (
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from ..config.package_config import (
    PackageConfig,
    PackageDependencies,
)
from ..config.workspace_config import WorkspaceConfig
from ..core.ignore import DriftIgnore
from ..core.state_registry import StateRegistry
from ..core.exceptions import (
    ConfigError,
    CrossPackageCollisionError,
    CyclicDependencyError,
    DriftDetectedError,
    HookMissingError,
    InstallCollisionError,
    MidwayTransactionError,
    MissingDependencyError,
    PackageDisabledError,
    PackageInstallDirMissingError,
    TargetPermissionError,
)
from ..utils.func_utils import branch, star_filter, when_none
from ..utils.git_utils import has_uncommitted_modifications
from ..utils.path_utils import is_relative_to, encode_dot_prefix
from ..utils.file_ops import assert_writable
from ..utils.env_utils import topological_sort


def assert_packages_hooks_exist(
    pkg_metadata: Mapping[str, PackageConfig],
    hook_names: Sequence[str] = (),
    will_install_payload: bool = False,
) -> None:
    """Validates that configured lifecycle hook files exist and are regular files for all packages.

    Collects all hook assertion failures across all packages before raising.

    Args:
        pkg_metadata: Mapping from package name to PackageConfig (tier and pkg_tier_dir bound on PackageHooks).
        hook_names: Specific hook names to check, or empty sequence for all configured hooks.
        will_install_payload: When True, allows external script paths inside a package's target_directory
            to be satisfied by the package's own payload when metadata.package.enable_install is True.

    Raises:
        HookMissingError: If one or more hook files are missing or invalid across the packages.
    """
    hook_failures: Dict[str, List[Tuple[str, Path, str]]] = dict(star_filter(
            lambda _pkg, missing: bool(missing),
            itertools.starmap(
                lambda pkg, metadata: (
                    pkg,
                    metadata.hooks.check_missing_hooks(
                        hook_names=hook_names,
                        will_install_payload=will_install_payload and metadata.package.enable_install,
                    ),
                ),
                pkg_metadata.items(),
            ),
        ))
    if hook_failures:
        reason_lines: Iterator[str] = itertools.chain.from_iterable(itertools.starmap(
                lambda _pkg, failures: map(lambda item: f"  • {item[2]}", failures),
                sorted(hook_failures.items()),
            ))
        lines = [
            f"❌ Lifecycle hook file validation failed for {len(hook_failures)} package(s):",
            *reason_lines,
        ]
        raise HookMissingError(
            "\n".join(lines),
            packages=sorted(hook_failures.keys()),
        )


def check_dirty_staged_pkgs(workspace_config: WorkspaceConfig, target_pkgs: Iterable[str], state_registry: StateRegistry) -> Tuple[str, ...]:
    """Returns previously-deployed 'staged' packages that have uncommitted changes in install/<pkg>/."""
    return tuple(
        filter(
            lambda pkg: (
                (pkg_state := state_registry.packages.get(pkg)) is not None
                and pkg_state.state == "staged"
                and pkg_state.has_been_deployed
                and has_uncommitted_modifications(workspace_config.install_path, f"{pkg}/")
            ),
            target_pkgs,
        )
    )

def assert_install_pkg_dirs_clean(
    install_base: Path,
    packages: Union[str, Iterable[str]],
) -> None:
    """Verifies that none of the target package directories in install/ have uncommitted local git changes.

    Collects all unclean package directories across the batch before raising.

    Args:
        install_base: Path to the install/ repository base directory.
        packages: Single package name or iterable of package names to check.

    Raises:
        DriftDetectedError: If one or more package directories in install/ have uncommitted modifications.
    """
    pkg_list = [packages] if isinstance(packages, str) else list(packages)
    dirty_pkgs = [
        pkg
        for pkg in sorted(pkg_list)
        if (install_base / pkg).is_dir() and has_uncommitted_modifications(install_base, install_base / pkg)
    ]
    if dirty_pkgs:
        details = ", ".join(f"'{pkg}'" for pkg in dirty_pkgs)
        raise DriftDetectedError(
            f"Safety Abort: Package(s) {details} in install directory has uncommitted local modifications.\n"
            f"Please commit or stash your changes before staging, or use --force flag to bypass this check.",
            packages=dirty_pkgs,
        )


def assert_packages_not_in_midway_state(
    packages: Iterable[str],
    state_registry: StateRegistry,
) -> None:
    """Verifies that none of the packages are in a midway transaction state ('staging' or 'installing').

    Collects all midway packages across the batch before raising.

    Args:
        packages: Iterable of package names to check.
        state_registry: StateRegistry instance.

    Raises:
        MidwayTransactionError: If one or more packages are in a midway transaction state.
    """
    midway_pkgs = state_registry.get_midway_packages(target_packages=packages)
    if midway_pkgs:
        pkg_names = [pkg for pkg, _ in midway_pkgs]
        pkg_cmd_str = shlex.join(pkg_names)
        details = ", ".join(f"'{pkg}' ({state})" for pkg, state in midway_pkgs)
        raise MidwayTransactionError(
            f"Safety Abort: Package(s) in midway transaction state: {details}, "
            f"indicating a previous operation failed midway. "
            f"Please run 'drift rollback {pkg_cmd_str}' to restore a clean state before retrying.",
            packages=pkg_names,
        )


def assert_packages_install_dirs_exist(
    install_base: Path,
    packages: Iterable[str],
) -> None:
    """Verifies that the staged install directory exists for each package.

    Collects all missing package install directories before raising.

    Args:
        install_base: Path to the install/ repository base directory.
        packages: Iterable of package names to verify.

    Raises:
        PackageInstallDirMissingError: If one or more packages lack an install/ directory.
    """
    missing_pkgs = [
        pkg for pkg in sorted(packages)
        if not (install_base / pkg).is_dir()
    ]
    if missing_pkgs:
        missing_dirs = [f"'{install_base / pkg}'" for pkg in missing_pkgs]
        raise PackageInstallDirMissingError(
            f"Package installation directory does not exist for {len(missing_pkgs)} package(s): {', '.join(missing_dirs)}. "
            f"Please run 'drift stage' to stage the package(s) before deploying.",
            packages=missing_pkgs,
        )


def _inspect_package_target_dir_validity(
    package_name: str,
    metadata: PackageConfig,
    workspace_config: WorkspaceConfig,
) -> Optional[Tuple[str, str, str]]:
    """Validates target directory path for a single package, returning (package, error_kind, message) on violation."""
    if not metadata.package.enable_install:
        return None
    target_dir = metadata.get_target_directory()
    from ..utils.path_utils import check_is_absolute_path

    if not check_is_absolute_path(target_dir):
        return (
            package_name,
            "non_absolute",
            f"Package '{package_name}': Target directory '{target_dir.as_posix()}' must be absolute.",
        )
    abs_drift_root = workspace_config.drift_root
    resolved_target = target_dir.resolve()
    if is_relative_to(resolved_target, abs_drift_root):
        detail = (
            f"'{target_dir}'"
            if resolved_target == target_dir
            else f"'{target_dir}' (resolved to '{resolved_target}')"
        )
        return (
            package_name,
            "collision",
            f"The target directory written in config {detail} "
            f"cannot be inside or equal to the drift workspace root '{abs_drift_root}'.",
        )
    return None


def assert_packages_target_dirs_valid(
    pkg_metadata: Mapping[str, PackageConfig],
    workspace_config: WorkspaceConfig,
) -> None:
    """Validates that destination target directories for all enabled packages are absolute and outside drift_root.

    Collects all target directory assertion failures across the batch before raising.

    Args:
        pkg_metadata: Mapping from package name to PackageConfig.
        workspace_config: The workspace configuration instance.

    Raises:
        ConfigError: If a target directory is not an absolute path.
        InstallCollisionError: If a target directory resolves inside or equal to drift_root.
    """
    validations = [
        res
        for pkg, metadata in sorted(pkg_metadata.items())
        if (res := _inspect_package_target_dir_validity(pkg, metadata, workspace_config)) is not None
    ]
    non_absolute = [(pkg, msg) for pkg, kind, msg in validations if kind == "non_absolute"]
    collisions = [(pkg, msg) for pkg, kind, msg in validations if kind == "collision"]

    if non_absolute:
        raise ConfigError(
            "Invalid target directory configuration:\n  • " + "\n  • ".join(msg for _, msg in non_absolute),
            packages=[pkg for pkg, _ in non_absolute],
        )
    if collisions:
        raise InstallCollisionError(
            "Safety Abort: " + "; ".join(msg for _, msg in collisions),
            packages=[pkg for pkg, _ in collisions],
        )


def _check_package_target_writable(
    package_name: str,
    metadata: PackageConfig,
) -> Optional[Tuple[str, Path, str]]:
    """Inspects writability for a single package target directory, returning failure details if any."""
    if not metadata.package.enable_install:
        return None
    target_dir = metadata.get_target_directory()
    try:
        assert_writable(target_dir, metadata.package.sudo)
        return None
    except (PermissionError, OSError) as e:
        return (package_name, target_dir, str(e))


def assert_packages_target_dirs_writable(
    pkg_metadata: Mapping[str, PackageConfig],
) -> None:
    """Validates that destination target directories for all enabled packages are writable on the host system.

    Collects all permission assertion failures across the batch before raising.

    Args:
        pkg_metadata: Mapping from package name to PackageConfig.

    Raises:
        TargetPermissionError: If any target directory cannot be written to.
    """
    failures = [
        failure
        for pkg, metadata in sorted(pkg_metadata.items())
        if (failure := _check_package_target_writable(pkg, metadata)) is not None
    ]
    if failures:
        lines = [
            f"❌ Target directory permission check failed for {len(failures)} package(s):"
        ]
        for pkg, t_dir, err_msg in failures:
            lines.append(f"  • Package '{pkg}' (target: '{t_dir}'): {err_msg}")
        raise TargetPermissionError(
            "\n".join(lines),
            packages=[pkg for pkg, _, _ in failures],
        )


def _gather_package_destination_targets(
    workspace_config: WorkspaceConfig,
    pkg: str,
    metadata: PackageConfig,
) -> List[Tuple[Path, Path]]:
    """Gathers (relative_source_file, absolute_host_target) for all deployable files in a package."""
    if not metadata.package.enable_install:
        return []
    install_pkg_dir = workspace_config.install_path / pkg
    ignore_handler = DriftIgnore.load_from_dir(install_pkg_dir, is_source=False)
    deployable_files = ignore_handler.filter_deployable_files(install_pkg_dir, include_empty_dirs=False)
    target_dir = metadata.get_target_directory()

    return [
        (rel_file, _to_host_path(rel_file, target_dir))
        for rel_file in deployable_files
    ]


def _to_host_path(rel_file: Path, target_dir: Path) -> Path:
    return target_dir / encode_dot_prefix(rel_file)

def assert_no_cross_package_conflicts(
    workspace_config: WorkspaceConfig,
    discovered_packages: Iterable[str],
    pkg_metadata_map: Mapping[str, PackageConfig],
    state_registry: StateRegistry,
) -> None:
    """Audits destination paths for cross-package collisions before executing deployments.

    Validates:
    1. Intra-batch conflicts: Two or more packages in current deployment batch claiming identical host paths.
    2. Inter-package conflicts: A package in current batch claiming a host path already owned
       by a different installed package recorded in state.toml (outside the current batch).

    Collects all conflicting destination targets across the workspace and reports them together.

    Raises:
        CrossPackageCollisionError: When one or more cross-package collisions are detected.
    """
    discovered_set = set(discovered_packages)

    # 1. Gather destination claims from current batch packages
    def _batch_pkg_claims(pkg: str) -> Iterable[Tuple[Path, Tuple[str, str]]]:
        metadata = pkg_metadata_map.get(pkg)
        if metadata is None or not metadata.package.enable_install:
            return ()
        return map(
            lambda pair: (pair[1], (pkg, "batch")),
            _gather_package_destination_targets(workspace_config, pkg, metadata),
        )

    batch_claims: Tuple[Tuple[Path, Tuple[str, str]], ...] = tuple(
        itertools.chain.from_iterable(map(_batch_pkg_claims, discovered_set))
    )

    # 2. Gather destination claims from installed packages outside the current batch
    external_installed_ownership = state_registry.build_destination_ownership_map(
        exclude_packages=discovered_set
    )
    installed_claims: Tuple[Tuple[Path, Tuple[str, str]], ...] = tuple(
        itertools.starmap(
            lambda dst_path, owner: (dst_path, (owner, "installed")),
            external_installed_ownership.items(),
        )
    )

    # 3. Group and aggregate claims by destination path
    claims_by_path: Dict[Path, List[Tuple[str, str]]] = collections.defaultdict(list)
    for dst_path, claim in itertools.chain(batch_claims, installed_claims):
        claims_by_path[dst_path].append(claim)

    # 4. Filter for paths with multiple competing claims involving the current batch
    conflicts = {
        dst: claims
        for dst, claims in claims_by_path.items()
        if len(claims) > 1 and any(src == "batch" for _, src in claims)
    }

    if not conflicts:
        return

    # 5. Format comprehensive diagnostic report for all collisions
    conflict_lines = [
        f"❌ Cross-package destination conflicts detected ({len(conflicts)} collision(s)):",
    ]
    for dst in sorted(conflicts.keys(), key=lambda p: p.as_posix()):
        claims = conflicts[dst]
        batch_claimants = sorted(set(pkg for pkg, src in claims if src == "batch"))
        installed_owners = sorted(set(pkg for pkg, src in claims if src == "installed"))

        if len(batch_claimants) > 1:
            conflict_lines.append(
                f"  • '{dst.as_posix()}': Intra-batch collision between packages {batch_claimants}"
            )
        elif installed_owners:
            conflict_lines.append(
                f"  • '{dst.as_posix()}': Package '{batch_claimants[0]}' (current batch) collides with '{installed_owners[0]}' (already installed)"
            )

    conflicting_packages: List[str] = sorted(set(map(
                lambda claim: claim[0],
                itertools.chain.from_iterable(conflicts.values()),
            )))

    raise CrossPackageCollisionError(
        "\n".join(conflict_lines),
        packages=conflicting_packages,
        conflicts=conflicts,
    )


def assert_required_package_dependencies_exist(
    pkg_dependencies_map: Mapping[str, PackageDependencies],
    universe_names: Optional[Iterable[str]] = None,
) -> None:
    """Validates that all required dependencies exist within the available package universe.

    Collects all missing required dependencies across all packages before raising.

    Args:
        pkg_dependencies_map: Mapping of package name to PackageDependencies.
        universe_names: Optional universe of valid package names. If None, defaults
            to all package names in pkg_dependencies_map.

    Raises:
        MissingDependencyError: If any required dependency is missing from the universe.
    """
    available = set(universe_names) if universe_names is not None else set(pkg_dependencies_map.keys())
    missing_map: Dict[str, List[str]] = {
        pkg_name: sorted(missing)
        for pkg_name, deps in sorted(pkg_dependencies_map.items())
        if (missing := set(deps.required_names) - available)
    }
    if missing_map:
        missing_errors: List[str] = [
            f"  • Package '{pkg_name}' requires: {missing_deps}"
            for pkg_name, missing_deps in missing_map.items()
        ]
        raise MissingDependencyError(
            f"Missing required package dependencies among installable packages {sorted(available)}:\n"
            + "\n".join(missing_errors),
            packages=list(missing_map.keys()),
            missing_dependencies=missing_map,
        )


def assert_no_cyclic_package_dependencies(
    pkg_dependencies_map: Mapping[str, PackageDependencies],
) -> None:
    """Validates that package dependencies form a valid DAG with no cyclic dependencies.

    Does NOT fail on missing dependencies (absent dependencies are pruned prior to cycle check).

    Raises:
        CyclicDependencyError: If a cyclic package dependency is detected.
    """
    available = set(pkg_dependencies_map.keys())
    graph: Dict[str, Set[str]] = {
        pkg_name: {dep.name for dep in deps if dep.name in available}
        for pkg_name, deps in pkg_dependencies_map.items()
    }
    topological_sort(
        graph,
        error_cls=CyclicDependencyError,
        cycle_msg_prefix="Cyclic package dependency detected",
    )


def assert_no_broken_dependencies_on_uninstall(
    packages_to_uninstall: Iterable[str],
    remaining_metadata: Mapping[str, PackageConfig],
) -> None:
    """Validates that uninstalling a set of packages will not break dependencies of remaining installed packages.

    Args:
        packages_to_uninstall: Iterable of package names scheduled for uninstallation.
        remaining_metadata: Mapping of package name to PackageConfig for packages that will remain installed.

    Raises:
        MissingDependencyError: If any remaining package has a required dependency on an uninstalled package.
    """
    uninstalling_set = set(packages_to_uninstall)
    broken_map: Dict[str, List[str]] = {
        pkg: sorted(broken)
        for pkg, meta in sorted(remaining_metadata.items())
        if (broken := set(meta.package.dependencies.required_names) & uninstalling_set)
    }
    if broken_map:
        broken_deps: List[str] = [
            f"  • Remaining package '{pkg}' requires uninstalled package(s): {broken}"
            for pkg, broken in broken_map.items()
        ]
        raise MissingDependencyError(
            f"Cannot uninstall package(s) {sorted(uninstalling_set)} because remaining installed package(s) depend on them:\n"
            + "\n".join(broken_deps),
            packages=list(broken_map.keys()),
            missing_dependencies=broken_map,
        )


def resolve_package_install_order(
    pkg_dependencies_map: Mapping[str, PackageDependencies],
) -> List[str]:
    """Resolves topological install order from package dependency declarations.

    Given a mapping of {package_name: PackageDependencies} representing
    the universe of available installable packages (already installed + targeted with enable_install=True),
    builds a dependency DAG and returns a topologically sorted installation order.

    Absent dependencies (optional or uninstalled) are pruned from the DAG edges.
    Cycles are detected and raise ConfigError.

    Args:
        pkg_dependencies_map: Mapping of package name to PackageDependencies
            for the installable package universe.

    Returns:
        List of package names in valid topological order (prerequisites before dependents).

    Raises:
        CyclicDependencyError: If a cyclic package dependency is detected.
    """
    available = set(pkg_dependencies_map.keys())

    # Build dependency graph: graph[pkg] = set of prerequisite package names
    graph: Dict[str, Set[str]] = {
        pkg_name: {
            dep.name
            for dep in deps
            if dep.name in available  # prune absent deps
        }
        for pkg_name, deps in pkg_dependencies_map.items()
    }

    # Kahn's algorithm via generic topological_sort
    return topological_sort(
        graph,
        error_cls=CyclicDependencyError,
        cycle_msg_prefix="Cyclic package dependency detected",
    )


def resolve_package_uninstall_order(
    pkg_dependencies_map: Mapping[str, PackageDependencies],
) -> List[str]:
    """Resolves topological uninstallation order (reverse of installation order).

    Packages that depend on other packages are uninstalled first; prerequisite packages
    are uninstalled last. Missing external dependencies are pruned automatically.

    Args:
        pkg_dependencies_map: Mapping of package name to PackageDependencies.

    Returns:
        List of package names in reverse topological order (dependents before prerequisites).

    Raises:
        ConfigError: If a cyclic package dependency is detected.
    """
    forward_order = resolve_package_install_order(pkg_dependencies_map)
    return list(reversed(forward_order))


def resolve_target_package_order(
    target_metadata: Mapping[str, PackageConfig],
    state_registry: StateRegistry,
    workspace_config: WorkspaceConfig,
    no_deps: bool = False,
) -> List[str]:
    """Resolves topologically sorted package order for a targeted batch against its reachable dependency universe.

    Expands the dependency graph starting from the targeted packages via a FIFO queue, loading metadata
    from the install/ base lazily only for already-installed packages recorded in the StateRegistry that
    are transitively referenced as dependencies. Runs topological dependency sort over the reachable
    universe and filters the resulting sequence to return ordered targeted packages.

    Args:
        target_metadata: Mapping of package name to PackageConfig for targeted packages being staged or deployed.
        state_registry: Active StateRegistry for discovering already-installed packages.
        workspace_config: The workspace configuration instance.
        no_deps: If True, bypasses validation that all required dependencies exist in universe.

    Returns:
        List of package names in valid topological order (prerequisites before dependents),
        restricted to the targeted packages.

    Raises:
        ConfigError: If a required dependency is missing from the universe (when no_deps is False)
            or cyclic dependency detected.
    """
    if not target_metadata:
        return []

    canonical_install_base = when_none(workspace_config.install_path_mask, workspace_config.install_path)
    will_install_names = set(target_metadata.keys())
    already_installed_names = {pkg for pkg, _ in state_registry.filter_by_states(["installed"])}
    available_universe_names = will_install_names | already_installed_names

    full_universe: Dict[str, PackageConfig] = dict(target_metadata)
    queue = collections.deque(target_metadata.keys())

    while queue:
        current_pkg = queue.popleft()
        for dep in full_universe[current_pkg].package.dependencies:
            dep_name = dep.name
            if dep_name in full_universe or dep_name not in already_installed_names:
                continue
            install_pkg_dir = canonical_install_base / dep_name
            full_universe[dep_name] = branch(
                install_pkg_dir.is_dir(),
                lambda d=install_pkg_dir: PackageConfig.from_install_dir(d, workspace_config),
                lambda n=dep_name: PackageConfig.default(n, workspace_config=workspace_config),
            )
            queue.append(dep_name)

    full_deps = {pkg: meta.package.dependencies for pkg, meta in full_universe.items()}

    # Check missing required dependencies at the beginning before resolving DAG order
    if not no_deps:
        assert_required_package_dependencies_exist(full_deps, universe_names=available_universe_names)

    sorted_universe = resolve_package_install_order(full_deps)
    return list(filter(will_install_names.__contains__, sorted_universe))


def check_disabled_target_packages(
    workspace_config: WorkspaceConfig,
    target_packages: Sequence[str],
) -> List[str]:
    """Read-only inspection returning any explicitly requested packages that are disabled in workspace config."""
    return list(filter(lambda pkg: not workspace_config.is_package_enabled(pkg), target_packages))


def assert_target_packages_enabled(
    workspace_config: WorkspaceConfig,
    target_packages: Sequence[str],
    adhoc: bool = False,
    force: bool = False,
    command_name: str = "deploy",
) -> None:
    """Safeguard: Blocks deploying or planning explicitly targeted packages that are disabled in workspace config,
    unless `adhoc=True` or `force=True` is specified.
    """
    if adhoc or force or not target_packages:
        return

    disabled_pkgs = check_disabled_target_packages(workspace_config, target_packages)
    if not disabled_pkgs:
        return

    pkgs_str = ", ".join(disabled_pkgs)
    pkg_cmd_str = shlex.join(disabled_pkgs)
    err_msg = (
        f"🛑 [SAFEGUARD] Cannot {command_name} disabled package(s): {pkgs_str}!\n"
        "Package(s) are currently disabled in workspace configuration ('[packages.enable]').\n\n"
        f"👉 Run 'drift enable {pkg_cmd_str}' (or 'drift enable --local {pkg_cmd_str}') to enable in workspace config.\n"
        f"👉 Run 'drift {command_name} --adhoc {pkg_cmd_str}' to {command_name} temporarily without enabling in config.\n"
        f"👉 Run 'drift {command_name} --force {pkg_cmd_str}' to bypass all safeguards."
    )
    raise PackageDisabledError(err_msg, packages=disabled_pkgs)


