"""Data models, options, contexts, plans, and result containers for package installation (Primitive 5)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from itertools import starmap
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from ..core.constants import BackupSubfolder, InstallMethod, RollbackPolicy
from ..core.exceptions import ConfigError
from ..core.file_action import (
    FileAction,
    FileActionExecutionContext,
    FileActionType,
    filter_display_actions,
    format_action_line,
    format_action_summary,
    is_mutating_action,
)
from ..core.folder_delivery import DeliveryInspectionContext
from ..core.mixins import AlwaysTruthy
from ..core.serialization import SerializableModel, assert_valid_drift_root
from ..utils.config_utils import check_bool_fields, check_field_types
from ..utils.func_utils import branch, choose, when_none, when_not_none
from ..utils.path_utils import check_is_absolute_path, check_is_partially_anchored_path

if TYPE_CHECKING:
    from ..config.package_config import PackageConfig
    from ..config.package_hooks import PackageHooks
    from ..config.workspace_config import SettingsConfig, WorkspaceConfig
    from ..core.ignore import DriftIgnore
    from ..core.state_registry import StateRegistry
    from ..hooks.lifecycle_hooks import HookExecFlags


@dataclass(frozen=True)
class InstallOptions(AlwaysTruthy):
    """Options controlling package installation behavior."""
    resolve_symlinks: bool = True
    force: bool = False
    reinstall: bool = False
    # Defaults to False so standalone `drift apply` preserves warm Pass-2 idempotency on already-"installed"
    # packages; `deploy_repo` and `rollback_repo` pass True strictly on pre-filtered staged/rolled-back targets.
    run_hooks_when_unchanged: bool = False
    dry_run: bool = False
    no_deps: bool = False
    rollback: Optional[RollbackPolicy] = None
    flags: Optional[HookExecFlags] = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates InstallOptions invariants: `rollback` must be `None` or a `RollbackPolicy` enum instance."""
        errors = check_field_types(
            self,
            (("rollback", RollbackPolicy),),
            allow_none=True,
            prefix="InstallOptions.",
        )
        if errors:
            raise ConfigError("\n".join(errors))

    def get_hook_flags(self, settings: Optional[SettingsConfig] = None) -> HookExecFlags:
        """Derives HookExecFlags, propagating dry_run=True without clobbering explicit flags when False."""
        from ..hooks.lifecycle_hooks import resolve_options_hook_flags
        return resolve_options_hook_flags(
            self.flags,
            settings=settings,
            dry_run=self.dry_run,
        )

    def resolve_rollback_policy(self, settings: Optional[SettingsConfig] = None) -> RollbackPolicy:
        """Resolves effective RollbackPolicy from CLI option or workspace [settings] rollback."""
        return when_none(
            self.rollback,
            lambda: when_none(
                when_not_none(settings, lambda s: s.rollback),
                RollbackPolicy.AUTO,
            ),
        )


@dataclass(frozen=True)
class PackageInstallContext:
    """Encapsulates resolved package metadata and filesystem paths for installation operations."""
    pkg_name: str
    install_pkg_dir: Path
    backup_pkg_dir: Path
    target_dir: Path
    install_method: InstallMethod
    ignore_handler: DriftIgnore
    sudo: bool
    is_first_time: bool
    drift_root: Path
    hooks: PackageHooks
    source_dir_mask: Optional[Path] = None
    reinstall: bool = False
    run_hooks_when_unchanged: bool = False
    has_pending_state: bool = False
    auto_rollback: bool = False

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates PackageInstallContext invariants:
        - `pkg_name` must be a non-empty `str`.
        - `install_pkg_dir`, `backup_pkg_dir`, and `drift_root` must be strictly absolute `Path` instances.
        - `target_dir` must be a non-partially-anchored `Path`.
        - `install_method` must be an `InstallMethod` enum instance.
        - `source_dir_mask` must be `None` or a strictly absolute `Path`.
        - `sudo`, `is_first_time`, `reinstall`, `run_hooks_when_unchanged`, `has_pending_state`, and
          `auto_rollback` must all be strict `bool` instances.
        Collects all independent errors and raises ConfigError.
        """
        abs_errs = map(
            lambda f: (
                None
                if isinstance(getattr(self, f), Path) and check_is_absolute_path(getattr(self, f))
                else f"PackageInstallContext.{f} must be an absolute Path."
            ),
            ("install_pkg_dir", "backup_pkg_dir", "drift_root"),
        )
        bool_errs = check_bool_fields(
            self,
            (
                "sudo",
                "is_first_time",
                "reinstall",
                "run_hooks_when_unchanged",
                "has_pending_state",
                "auto_rollback",
            ),
            prefix="PackageInstallContext.",
        )
        is_valid_source_dir_mask = self.source_dir_mask is None or (
            isinstance(self.source_dir_mask, Path) and check_is_absolute_path(self.source_dir_mask)
        )
        scalar_errs = (
            choose(
                not (isinstance(self.pkg_name, str) and bool(self.pkg_name)),
                "PackageInstallContext.pkg_name must be a non-empty string.",
                None,
            ),
            *abs_errs,
            choose(
                isinstance(self.target_dir, Path) and not check_is_partially_anchored_path(self.target_dir),
                None,
                "PackageInstallContext.target_dir must be a relative or valid absolute Path.",
            ),
            *check_field_types(self, (("install_method", InstallMethod),), prefix="PackageInstallContext."),
            choose(
                is_valid_source_dir_mask,
                None,
                "PackageInstallContext.source_dir_mask must be an absolute Path when set.",
            ),
            *bool_errs,
        )
        errors = tuple(filter(None, scalar_errs))
        if errors:
            raise ConfigError("\n".join(errors))

    def rebase_install_dir(self, install_base: Path) -> PackageInstallContext:
        """Returns a copy of PackageInstallContext bound to the canonical install_base directory."""
        new_install_pkg_dir = install_base / self.pkg_name
        new_hooks = self.hooks.with_context(self.hooks.ctx.with_install_dir(new_install_pkg_dir))
        if (
            new_install_pkg_dir == self.install_pkg_dir
            and self.source_dir_mask is None
            and new_hooks == self.hooks
        ):
            return self
        return replace(
            self,
            install_pkg_dir=new_install_pkg_dir,
            source_dir_mask=None,
            hooks=new_hooks,
        )

    @property
    def file_action_context(self) -> FileActionExecutionContext:
        return FileActionExecutionContext(
            sudo=self.sudo,
            wal_dir=self.backup_pkg_dir / BackupSubfolder.WAL,
        )

    @property
    def delivery_context(self) -> DeliveryInspectionContext:
        """Derives delivery inspection context from package install context."""
        return DeliveryInspectionContext(
            target_dir=self.target_dir,
            source_dir=self.install_pkg_dir,
            drift_root=self.drift_root,
            install_method=self.install_method,
            is_first_time=self.is_first_time,
            backup_pkg_dir=self.backup_pkg_dir,
            backup_subfolder=BackupSubfolder.OVERWRITTEN,
            source_dir_mask=self.source_dir_mask,
            reinstall=self.reinstall,
        )

    @classmethod
    def from_package(
        cls,
        workspace_config: WorkspaceConfig,
        state_registry: StateRegistry,
        metadata: PackageConfig,
        reinstall: bool = False,
        run_hooks_when_unchanged: bool = False,
    ) -> PackageInstallContext:
        from ..core.ignore import DriftIgnore
        pkg = metadata.name
        target_dir = metadata.get_target_directory()
        install_pkg_dir = workspace_config.install_path / pkg
        source_dir_mask = when_not_none(
            workspace_config.install_path_mask,
            lambda mask: mask / pkg,
        )
        backup_pkg_dir = workspace_config.backup_path / pkg
        pkg_state = state_registry.packages.get(pkg)
        is_first_time = pkg_state is None or (pkg_state.last_deployed is None and pkg_state.state != "installed")
        has_pending_state = pkg_state is not None and pkg_state.state != "installed"
        ignore_handler = DriftIgnore.load_from_dir(install_pkg_dir, is_source=False)
        install_method = metadata.get_install_method()
        return cls(
            pkg_name=pkg,
            install_pkg_dir=install_pkg_dir,
            backup_pkg_dir=backup_pkg_dir,
            target_dir=target_dir,
            install_method=install_method,
            ignore_handler=ignore_handler,
            sudo=metadata.package.sudo,
            is_first_time=is_first_time,
            drift_root=workspace_config.drift_root,
            source_dir_mask=source_dir_mask,
            hooks=metadata.hooks,
            reinstall=reinstall,
            run_hooks_when_unchanged=run_hooks_when_unchanged,
            has_pending_state=has_pending_state,
            auto_rollback=metadata.package.auto_rollback,
        )


@dataclass
class PackageInstallPlan(SerializableModel):
    """Structured install plan detailing all planned filesystem operations and lifecycle hooks."""
    package: str
    drift_root: Path = field(repr=False, metadata={"serialize": False})
    target_directory: str = ""
    install_method: InstallMethod = InstallMethod.DEFAULT
    actions: List[FileAction] = field(default_factory=list)
    hooks_to_trigger: List[str] = field(default_factory=list)
    can_skip: bool = False

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates PackageInstallPlan invariants: `drift_root` must be a strictly absolute `Path`
        and `install_method` must be an `InstallMethod` enum instance.
        """
        assert_valid_drift_root(self.drift_root, "PackageInstallPlan")
        if not isinstance(self.install_method, InstallMethod):
            raise ValueError(
                f"PackageInstallPlan.install_method must be an InstallMethod, got {type(self.install_method).__name__}."
            )

    @property
    def has_mutations(self) -> bool:
        return any(is_mutating_action(a) for a in self.actions)

    @property
    def has_changes(self) -> bool:
        """Returns True if the package has mutations on the host and cannot be skipped."""
        return not self.can_skip and self.has_mutations

    @property
    def created(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type in (FileActionType.CREATE_SYMLINK, FileActionType.CREATE_COPY)]

    @property
    def updated(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type == FileActionType.UPDATE_COPY]

    @property
    def permissions_updated(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type == FileActionType.UPDATE_PERMISSION]

    @property
    def skipped(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type == FileActionType.SKIP_IDENTICAL]

    @property
    def pruned(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type == FileActionType.BACKUP_PRUNE]

    @property
    def overwritten_backups(self) -> List[FileAction]:
        return [a for a in self.actions if a.action_type == FileActionType.BACKUP_OVERWRITE]

    def format_text(self, verbose: bool = False) -> str:
        """Formats the deployment plan for human-readable terminal output."""
        lines = [f"📦 Package '{self.package}':"]
        lines.append(f"  Target: {self.target_directory}")
        lines.append(f"  Method: {self.install_method.value}")

        display_actions = filter_display_actions(self.actions, verbose=verbose)
        if not display_actions:
            lines.append("  Planned Actions: (None)")
        else:
            lines.append("  Planned Actions:")
            lines.extend(format_action_line(action, drift_root=self.drift_root) for action in display_actions)

        if self.hooks_to_trigger:
            hooks_str = ", ".join(self.hooks_to_trigger)
            lines.append(f"  Lifecycle Hooks: {hooks_str}")

        lines.append(f"  Summary: {format_action_summary(self.actions)}")
        return "\n".join(lines)


@dataclass(frozen=True)
class InstallPlan:
    """Pre-flight validated installation plan containing package contexts, plans, options, and state registry."""
    state_registry: StateRegistry
    options: InstallOptions
    packages_install_order: List[str]
    skipped_packages: List[str] = field(default_factory=list)
    contexts: Dict[str, PackageInstallContext] = field(default_factory=dict)
    package_plans: Dict[str, PackageInstallPlan] = field(default_factory=dict)

    def rebase_install_dir(
        self,
        install_base: Path,
        state_registry: Optional[StateRegistry] = None,
    ) -> InstallPlan:
        """Returns a copy of InstallPlan with all package contexts bound to canonical install_base."""
        rebound_contexts: Dict[str, PackageInstallContext] = dict(
            starmap(
                lambda pkg, ctx: (pkg, ctx.rebase_install_dir(install_base)),
                self.contexts.items(),
            )
        )
        return replace(
            self,
            state_registry=when_none(state_registry, self.state_registry),
            contexts=rebound_contexts,
        )


@dataclass
class PackageInstallResult(SerializableModel):
    plan: PackageInstallPlan
    is_first_time: bool = False
    status: str = "SUCCESS"
    skip_reason: Optional[str] = None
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

    def to_dict(self) -> Dict[str, Any]:
        data = super().to_dict()
        data["package"] = self.package
        data["install_method"] = self.install_method.value
        data["target_directory"] = self.target_directory
        return data


@dataclass
class InstallResult(SerializableModel):
    command: str = "apply"
    status: str = "SUCCESS"
    packages: List[PackageInstallResult] = field(default_factory=list)
    error_message: Optional[str] = None
    dry_run: bool = False

    def format_text(self, verbose: bool = False) -> str:
        """Formats the install or simulation results for human-readable output."""
        if not self.packages:
            return branch(
                bool(self.error_message),
                lambda: f"❌ Error: {self.error_message}",
                lambda: "No packages targeted.",
            )

        lines = []
        if self.dry_run:
            lines.append("🔍 [DRY-RUN] Package Install Simulation Plan")
            lines.append("=" * 60)
            for pkg_res in self.packages:
                lines.append(pkg_res.plan.format_text(verbose=verbose))
                lines.append("")
            total_actions = sum(
                sum(1 for a in p.plan.actions if is_mutating_action(a))
                for p in self.packages
            )
            lines.append("=" * 60)
            lines.append(
                f"✨ [DRY-RUN] Simulation completed for {len(self.packages)} package(s). "
                f"Total planned actions: {total_actions} (zero host mutations performed)."
            )
        else:
            lines.append("✨ Install Summary:")
            for pkg_res in self.packages:
                status_icon = choose(
                    pkg_res.status == "SUCCESS",
                    "✨",
                    pkg_res.status == "SKIPPED",
                    "⏭️",
                    "❌",
                )
                lines.append(f"  {status_icon} Package '{pkg_res.package}': {pkg_res.status}")
                if pkg_res.skip_reason:
                    lines.append(f"     Skipped: {pkg_res.skip_reason}")
                if pkg_res.error_message:
                    lines.append(f"     Error: {pkg_res.error_message}")
        if self.error_message:
            lines.append(f"❌ Error: {self.error_message}")
        return "\n".join(lines)
