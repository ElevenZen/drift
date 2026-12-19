"""Data models, options, contexts, plans, and result containers for package uninstallation (Primitive 7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from ..core.constants import InstallMethod
from ..core.file_action import (
    BACKUP_ACTION_TYPES,
    DELETE_ACTION_TYPES,
    FileAction,
    FileActionExecutionContext,
    FileActionType,
    filter_display_actions,
    format_action_line,
    is_mutating_action,
)
from ..core.mixins import AlwaysTruthy
from ..core.serialization import SerializableModel, assert_valid_drift_root
from ..utils.func_utils import choose, pluralize

_REMOVE_ACTION_TYPES = DELETE_ACTION_TYPES | {FileActionType.BACKUP_PRUNE}

if TYPE_CHECKING:
    from ..config.package_config import PackageConfig
    from ..config.package_hooks import PackageHooks
    from ..config.workspace_config import SettingsConfig, WorkspaceConfig
    from ..core.state_registry import PackageState, StateRegistry
    from ..hooks.lifecycle_hooks import HookExecFlags


@dataclass
class UninstallOptions(AlwaysTruthy):
    """Configuration options controlling package uninstallation behavior."""
    force: bool = False
    adhoc: bool = False
    dry_run: bool = False
    detach: bool = False
    no_deps: bool = False
    keep_modified: bool = False
    remove_modified: bool = False
    flags: Optional[HookExecFlags] = None

    def get_hook_flags(self, settings: Optional[SettingsConfig] = None) -> HookExecFlags:
        """Derives HookExecFlags, propagating dry_run=True without clobbering explicit flags when False."""
        from ..hooks.lifecycle_hooks import resolve_options_hook_flags
        return resolve_options_hook_flags(
            self.flags,
            settings=settings,
            dry_run=self.dry_run,
        )


@dataclass(frozen=True)
class PackageUninstallContext:
    """Encapsulates resolved package metadata and filesystem paths for uninstallation operations."""
    pkg_name: str
    target_dir: Path
    install_method: InstallMethod
    deployed_files: List[Path]
    sudo: bool
    install_pkg_dir: Path
    backup_pkg_dir: Path
    drift_root: Path
    hooks: PackageHooks
    detach: bool = False
    keep_modified: bool = False
    is_missing_install_dir: bool = False

    @property
    def file_action_context(self) -> FileActionExecutionContext:
        # Preserve symlinks during BACKUP_PRUNE / restore so foreign symlinks are never dereferenced.
        return FileActionExecutionContext(
            sudo=self.sudo,
            resolve_symlinks=False,
        )

    @classmethod
    def from_package_state(
        cls,
        workspace_config: WorkspaceConfig,
        pkg: str,
        pkg_state: PackageState,
        pkg_config: PackageConfig,
        detach: bool = False,
        keep_modified: bool = False,
    ) -> PackageUninstallContext:
        from ..config.package_context import PackageContext
        from ..config.package_hooks import PackageHooks
        from ..core.constants import PackageTier
        from ..utils.func_utils import branch, when_none

        install_pkg_dir = workspace_config.install_path / pkg
        is_missing = not install_pkg_dir.is_dir()
        has_live_config = not is_missing
        target_dir: Path = when_none(
            pkg_state.target_directory,
            lambda: branch(
                has_live_config,
                lambda: pkg_config.get_target_directory(),
                lambda: Path("/"),
            ),
        )
        sudo = branch(
            pkg_state.sudo, lambda: True,
            has_live_config, lambda: pkg_config.package.sudo,
            lambda: False,
        )
        install_method: InstallMethod = when_none(
            pkg_state.install_method,
            lambda: branch(
                has_live_config,
                lambda: pkg_config.get_install_method(check_symlink=False),
                lambda: workspace_config.get_default_install_method(check_symlink=False),
            ),
        )
        hooks = branch(
            not has_live_config,
            lambda: PackageHooks(
                tier=PackageTier.INSTALL,
                ctx=PackageContext.create(package_name=pkg, workspace_config=workspace_config),
            ),
            pkg_config.hooks.tier == PackageTier.INSTALL,
            lambda: pkg_config.hooks,
            lambda: pkg_config.hooks.with_context(pkg_config.ctx, tier=PackageTier.INSTALL),
        )

        return cls(
            pkg_name=pkg,
            target_dir=target_dir,
            install_method=install_method,
            deployed_files=list(pkg_state.deployed_files),
            sudo=sudo,
            install_pkg_dir=install_pkg_dir,
            backup_pkg_dir=workspace_config.backup_path / pkg,
            drift_root=workspace_config.drift_root,
            hooks=hooks,
            detach=detach,
            keep_modified=keep_modified,
            is_missing_install_dir=is_missing,
        )


@dataclass
class PackageUninstallPlan(SerializableModel):
    """Structured uninstallation plan detailing all planned filesystem operations and lifecycle hooks."""
    package: str
    drift_root: Path = field(repr=False, metadata={"serialize": False})
    target_directory: str = ""
    install_method: InstallMethod = InstallMethod.DEFAULT
    detach_mode: bool = False
    actions: List[FileAction] = field(default_factory=list)
    hooks_to_trigger: List[str] = field(default_factory=list)
    kept_files: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates PackageUninstallPlan invariants: `drift_root` must be a strictly absolute `Path`."""
        assert_valid_drift_root(self.drift_root, "PackageUninstallPlan")

    @property
    def deleted(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type in DELETE_ACTION_TYPES]

    @property
    def backed_up(self) -> List[FileAction]:
        return list(filter(lambda a: a.action_type in BACKUP_ACTION_TYPES, self.actions))

    @property
    def removed(self) -> List[FileAction]:
        return list(filter(lambda a: a.action_type in _REMOVE_ACTION_TYPES, self.actions))

    @property
    def restored(self) -> List[FileAction]:
        return [
            a for a in self.actions
            if a.action_type in (FileActionType.CREATE_COPY, FileActionType.UPDATE_COPY) and not self.detach_mode
        ]

    @property
    def converted(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type == FileActionType.CREATE_COPY and self.detach_mode]

    @property
    def ensured_dirs(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type == FileActionType.ENSURE_DIR]

    @property
    def has_mutations(self) -> bool:
        return any(is_mutating_action(a) for a in self.actions)

    @property
    def has_changes(self) -> bool:
        return self.has_mutations

    def format_text(self, verbose: bool = False) -> str:
        """Formats the uninstallation plan for human-readable terminal output."""
        lines = [f"📦 Package '{self.package}':"]
        lines.append(f"  Target: {self.target_directory}")
        mode_label = choose(self.detach_mode, "detach (convert to host copies)", "uninstall")
        lines.append(f"  Mode: {mode_label}")

        display_actions = filter_display_actions(self.actions, verbose=verbose)
        if not display_actions and not self.kept_files:
            lines.append("  Planned Actions: (None - directory missing or no deployed files)")
        elif display_actions:
            lines.append("  Planned Actions:")
            lines.extend(format_action_line(action, drift_root=self.drift_root) for action in display_actions)

        if self.kept_files:
            lines.append("  Kept (locally modified / foreign):")
            lines.extend(f"    ⏭️ [KEEP]            {p}" for p in self.kept_files)

        if self.hooks_to_trigger:
            hooks_str = ", ".join(self.hooks_to_trigger)
            lines.append(f"  Lifecycle Hooks: {hooks_str}")

        summary_parts = tuple(
            filter(
                None,
                (
                    choose(bool(self.ensured_dirs), f"{len(self.ensured_dirs)} {pluralize(len(self.ensured_dirs), 'directory', 'directories')}", None),
                    choose(bool(self.deleted), f"{len(self.deleted)} to remove", None),
                    choose(bool(self.backed_up), f"{len(self.backed_up)} to backup", None),
                    choose(bool(self.kept_files), f"{len(self.kept_files)} kept (modified)", None),
                    choose(bool(self.restored), f"{len(self.restored)} to restore", None),
                    choose(bool(self.converted), f"{len(self.converted)} to convert to host copies", None),
                ),
            )
        )
        lines.append(f"  Summary: {', '.join(summary_parts) if summary_parts else '0 actions'}")
        return "\n".join(lines)


@dataclass(frozen=True)
class UninstallPlan:
    """Pre-flight validated uninstallation plan containing package configurations and state registry."""
    pkg_config_map: Dict[str, PackageConfig]
    packages_to_uninstall: Dict[str, PackageState]
    state_registry: StateRegistry
    ordered_packages: List[str]
    options: UninstallOptions
    contexts: Dict[str, PackageUninstallContext] = field(default_factory=dict)
    package_plans: Dict[str, PackageUninstallPlan] = field(default_factory=dict)


@dataclass
class RestoredBackup(SerializableModel):
    source_backup: str
    restored_to: str


@dataclass
class PackageUninstallResult(SerializableModel):
    plan: PackageUninstallPlan
    removed_files: List[str] = field(default_factory=list)
    converted_symlinks: List[str] = field(default_factory=list)
    restored_backups: List[RestoredBackup] = field(default_factory=list)
    status: str = "SUCCESS"
    error_message: Optional[str] = None

    @property
    def package(self) -> str:
        return self.plan.package

    @property
    def install_method(self) -> InstallMethod:
        return self.plan.install_method

    @property
    def target_directory(self) -> str:
        return self.plan.target_directory

    @property
    def detach_mode(self) -> bool:
        return self.plan.detach_mode

    def to_dict(self) -> Dict[str, Any]:
        data = super().to_dict()
        data["package"] = self.package
        data["install_method"] = self.install_method.value if isinstance(self.install_method, Enum) else self.install_method
        data["target_directory"] = self.target_directory
        data["detach_mode"] = self.detach_mode
        return data


@dataclass
class UninstallResult(SerializableModel):
    command: str = "uninstall"
    status: str = "SUCCESS"  # "SUCCESS", "FAILED"
    detach_mode: bool = False
    packages: List[PackageUninstallResult] = field(default_factory=list)
    error_message: Optional[str] = None
    dry_run: bool = False

    def __iter__(self):
        """Allows iterating over uninstalled package names."""
        return iter([p.package for p in self.packages if p.status == "SUCCESS"])

    def __len__(self):
        return len([p.package for p in self.packages if p.status == "SUCCESS"])

    def format_text(self, verbose: bool = False) -> str:
        """Formats the uninstallation/detachment results or simulation plan for terminal output."""
        if not self.packages:
            return "No packages targeted."

        lines = []
        if self.dry_run:
            mode_header = choose(self.detach_mode, "Detachment", "Uninstallation")
            lines.append(f"🔍 [DRY-RUN] Package {mode_header} Simulation Plan")
            lines.append("=" * 60)
            for pkg_res in self.packages:
                lines.append(pkg_res.plan.format_text(verbose=verbose))
                lines.append("")
            total_actions = sum(
                map(lambda p: len(tuple(filter(is_mutating_action, p.plan.actions))), self.packages)
            )
            lines.append("=" * 60)
            lines.append(
                f"✨ [DRY-RUN] Simulation completed for {len(self.packages)} {pluralize(len(self.packages), 'package')}. "
                f"Total planned actions: {total_actions} (zero host mutations performed)."
            )
        else:
            action_desc = choose(self.detach_mode, "Detached", "Uninstalled")
            lines.append(f"✨ {action_desc} Summary:")
            for pkg_res in self.packages:
                status_icon = choose(pkg_res.status == "SUCCESS", "✨", "❌")
                lines.append(f"  {status_icon} Package '{pkg_res.package}': {pkg_res.status}")
                if pkg_res.error_message:
                    lines.append(f"     Error: {pkg_res.error_message}")
        return "\n".join(lines)
