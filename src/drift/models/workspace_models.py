"""Data models, plans, and result containers for workspace-level primitives (gc, new, add, status, diff, repair, health, clone, hook, check)."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from enum import Enum
from itertools import chain, starmap
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Dict, Iterable, List, Optional, Sequence, Tuple

from ..core.constants import InstallMethod, PackageTier
from ..core.exceptions import ConfigError
from ..core.file_action import (
    FileAction,
    FileActionType,
    filter_display_actions,
    format_action_line,
    format_action_summary,
)
from ..core.folder_diff import FolderDiff
from ..core.mixins import AlwaysTruthy
from ..core.serialization import SerializableModel, assert_valid_drift_root
from ..utils.config_utils import check_bool_fields
from ..utils.func_utils import choose, branch, pluralize, when_none, when_not_none
from ..utils.git_utils import GitStatusChanges
from ..utils.path_utils import check_is_partially_anchored_path
from .uninstall_models import UninstallResult

if TYPE_CHECKING:
    from ..config.package_hooks import HookSpec
    from ..hooks.lifecycle_hooks import HookExecFlags


# =============================================================================
# Primitive 9: Workspace Garbage Collection
# =============================================================================

@dataclass(frozen=True)
class GcOptions(AlwaysTruthy):
    """Configuration options controlling workspace garbage collection (Primitive 9)."""
    dry_run: bool = False
    force: bool = False
    no_deps: bool = False
    keep_modified: bool = False
    remove_modified: bool = False
    flags: Optional[HookExecFlags] = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates GcOptions invariants:
        - `dry_run`, `force`, `no_deps`, `keep_modified`, and `remove_modified` must be strict `bool` instances.
        - `keep_modified` and `remove_modified` are mutually exclusive.
        Collects all independent errors and raises ConfigError.
        """
        bool_errs = check_bool_fields(
            self,
            ("dry_run", "force", "no_deps", "keep_modified", "remove_modified"),
            prefix="GcOptions.",
        )
        mutex_err = choose(
            self.keep_modified is True and self.remove_modified is True,
            "Cannot specify both '--keep-modified' and '--remove-modified'.",
            None,
        )
        errors = tuple(filter(None, (*bool_errs, mutex_err)))
        if errors:
            raise ConfigError("\n".join(errors))


@dataclass
class GcResult(SerializableModel):
    command: str = "gc"
    status: str = "SUCCESS"  # "SUCCESS", "FAILED"
    dry_run: bool = False
    uninstalled_orphans: List[str] = field(default_factory=list)
    purged_ghost_packages: List[str] = field(default_factory=list)
    purged_render_zombies: List[str] = field(default_factory=list)
    purged_install_zombies: List[str] = field(default_factory=list)
    purged_wal_packages: List[str] = field(default_factory=list)
    uninstall_result: Optional[UninstallResult] = None
    render_commit_message: Optional[str] = None
    install_commit_message: Optional[str] = None
    error_message: Optional[str] = None

    @property
    def has_changes(self) -> bool:
        """Returns True if garbage collection performed or planned any uninstall or purge operations."""
        return bool(
            self.uninstalled_orphans
            or self.purged_ghost_packages
            or self.purged_render_zombies
            or self.purged_install_zombies
            or self.purged_wal_packages
        )

    def format_text(self, verbose: bool = False) -> str:
        """Formats garbage collection results or dry-run preview for human-readable terminal output."""
        if not self.has_changes:
            return "✨ Workspace is clean. No garbage detected."

        def _format_section(
            prefix: str,
            items: Sequence[str],
            dry_tmpl: str,
            live_tmpl: str,
            singular: str,
            plural: Optional[str] = None,
        ) -> Tuple[str, ...]:
            if not items:
                return ()
            n = len(items)
            noun = pluralize(n, singular, plural)
            label = choose(self.dry_run, dry_tmpl, live_tmpl).format(noun=noun)
            return (f"{prefix}{label} ({n}): {', '.join(items)}",)

        orphan_header = _format_section(
            "  🗑️  ",
            self.uninstalled_orphans,
            "Orphan {noun} to uninstall",
            "Uninstalled orphan {noun}",
            "package",
        )
        orphan_plans: Tuple[str, ...] = branch(
            bool(self.uninstalled_orphans)
            and self.uninstall_result is not None
            and bool(self.uninstall_result.packages)
            and (self.dry_run or verbose),
            lambda: tuple(
                map(
                    lambda pkg_res: "\n".join(
                        f"     {ln}" for ln in pkg_res.plan.format_text(verbose=verbose).splitlines()
                    ),
                    self.uninstall_result.packages,  # type: ignore[union-attr]
                )
            ),
            lambda: (),
        )
        purge_specs = (
            ("  👻 ", self.purged_ghost_packages, "Ghost state.toml {noun} to purge", "Purged ghost state.toml {noun}", "entry", "entries"),
            ("  📁 ", self.purged_render_zombies, "Render {noun} to purge", "Purged render {noun}", "folder", None),
            ("  📁 ", self.purged_install_zombies, "Install {noun} to purge", "Purged install {noun}", "folder", None),
            ("  🧹 ", self.purged_wal_packages, "Redundant WAL {noun} to purge", "Purged redundant WAL {noun}", "folder", None),
        )
        lines: Tuple[str, ...] = tuple(
            chain(
                orphan_header,
                orphan_plans,
                chain.from_iterable(starmap(_format_section, purge_specs)),
            )
        )
        return "\n".join(lines)


# =============================================================================
# Primitive 10: New Package
# =============================================================================

@dataclass
class NewPackageResult(SerializableModel):
    command: str = "new"
    status: str = "SUCCESS"  # "SUCCESS", "FAILED"
    package: str = ""
    source_directory: str = ""
    config_file: str = ""
    target_directory: str = ""
    install_method: InstallMethod = InstallMethod.DEFAULT
    error_message: Optional[str] = None


# =============================================================================
# Package Enablement (drift enable / drift disable)
# =============================================================================

@dataclass
class PackageEnableResult(SerializableModel):
    command: str = "enable"  # "enable", "disable"
    status: str = "SUCCESS"  # "SUCCESS", "UNCHANGED", "FAILED"
    enabled: bool = True
    config_file: str = ""
    created_file: bool = False
    dry_run: bool = False
    actions: Dict[str, str] = field(default_factory=dict)  # package -> "updated" / "inserted" / "unchanged"
    shadowed_packages: List[str] = field(default_factory=list)
    diff: str = ""
    error_message: Optional[str] = None

    @property
    def changed_packages(self) -> List[str]:
        return [pkg for pkg, action in self.actions.items() if action != "unchanged"]

    @property
    def unchanged_packages(self) -> List[str]:
        return [pkg for pkg, action in self.actions.items() if action == "unchanged"]

    def _format_next_step_hint(self) -> Optional[str]:
        targets = " ".join(p for p in self.changed_packages if p != "DEFAULT")
        if not targets:
            return None
        if self.enabled:
            return f"💡 Run 'drift deploy {targets}' to deploy."
        return f"💡 Disabling does not uninstall. Run 'drift uninstall {targets}' to remove deployed files."

    def format_text(self) -> str:
        """Formats the result for human-readable terminal output (plain text).

        Dry runs show the unified diff (or a no-op notice); real runs show per-package
        outcomes, local-override shadowing warnings, and a deploy/uninstall hint.
        """
        state = choose(self.enabled, "enabled", "disabled")
        cfg = self.config_file
        if self.dry_run:
            return choose(
                bool(self.diff),
                self.diff,
                f"ℹ️  No changes: all packages are already {state} in {cfg}.",
            )

        verb = state.capitalize()
        lines: List[str] = []
        if self.created_file:
            lines.append(f"📝 Created {cfg}")
        lines.extend(f"✅ {verb} '{pkg}' in {cfg}" for pkg in self.changed_packages)
        lines.extend(f"ℹ️  '{pkg}' is already {state} in {cfg}" for pkg in self.unchanged_packages)
        lines.extend(
            f"⚠️  '{pkg}' is overridden by drift_workspace.local.toml; "
            "use --local to change the effective value on this machine."
            for pkg in self.shadowed_packages
        )
        hint = self._format_next_step_hint()
        if hint:
            lines.append(hint)
        return "\n".join(lines)


# =============================================================================
# Primitive 11: Add Resources
# =============================================================================

@dataclass
class AddResourcePlan(SerializableModel):
    """Declarative plan for importing host resources into a package source directory."""
    package: str
    drift_root: Path = field(repr=False, metadata={"serialize": False})
    source_directory: Optional[Path] = None
    target_directory: Optional[Path] = None
    actions: List[FileAction] = field(default_factory=list)
    dry_run: bool = False

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates AddResourcePlan invariants: `drift_root` must be a strictly absolute `Path`."""
        assert_valid_drift_root(self.drift_root, "AddResourcePlan")

    @property
    def has_changes(self) -> bool:
        """Returns True if there are any actions planned to import."""
        return bool(self.actions)

    @property
    def created(self) -> List[FileAction]:
        """Returns all CREATE_COPY planned actions."""
        return [a for a in self.actions if a.action_type == FileActionType.CREATE_COPY]

    def __len__(self) -> int:
        return len(self.actions)

    def __iter__(self):
        return iter(self.actions)

    def format_text(self, verbose: bool = False) -> str:
        """Formats human-readable summary of planned resource imports."""
        display_actions = filter_display_actions(self.actions, verbose=verbose)
        if not display_actions:
            return f"No resources to import into '{self.package}'."
        lines = [f"📦 Package '{self.package}':"]
        lines.extend(format_action_line(action, drift_root=self.drift_root) for action in display_actions)
        lines.append(f"  Summary: {format_action_summary(self.actions)}")
        return "\n".join(lines)


@dataclass
class AddResourceResult(SerializableModel):
    plan: AddResourcePlan
    command: str = "add"
    status: str = "SUCCESS"  # "SUCCESS", "FAILED"
    package: str = ""
    imported_files: List[str] = field(default_factory=list)
    dry_run: bool = False
    error_message: Optional[str] = None

    def format_text(self, verbose: bool = False) -> str:
        """Formats the import result for human-readable terminal output."""
        if self.status != "SUCCESS":
            return f"❌ Failed to import resources into package '{self.package}': {self.error_message}"
        if not self.plan.has_changes:
            if self.dry_run:
                return f"🔍 [DRY-RUN] No resources to import into '{self.package}'."
            return f"No resources to import into '{self.package}'."
        if self.dry_run:
            lines = [
                f"🔍 [DRY-RUN] Planned Resource Imports for package '{self.package}':",
                "=" * 60,
                self.plan.format_text(verbose=verbose),
                "=" * 60,
                f"✨ [DRY-RUN] Import simulation completed. {len(self.plan.actions)} file(s) would be imported into '{self.package}'.",
            ]
            return "\n".join(lines)
        lines = [f"✨ Successfully imported {len(self.imported_files)} file(s) into package '{self.package}'."]
        for f in self.imported_files:
            lines.append(f"  📥 {f}")
        return "\n".join(lines)


# =============================================================================
# High-Level Commands: Status, Diff, Repair, Health, Clone, Check
# =============================================================================

@dataclass
class PackageStatus(SerializableModel):
    """Unified status and deployment metadata model for a single package."""
    package: str
    enabled: bool = True
    state: str = "unknown"
    target_directory: Optional[str] = None
    install_method: Optional[str] = None
    last_deployed: Optional[str] = None
    deployed_files_count: Optional[int] = None
    template_status: str = "UNKNOWN"
    system_status: str = "UNKNOWN"
    pending_status: str = "UNKNOWN"
    template_changes: Optional[GitStatusChanges] = None
    system_changes: Optional[GitStatusChanges] = None
    pending_changes: Optional[FolderDiff] = None

    def format_list_text(self) -> str:
        """Formats slim deployment metadata block for this package."""
        lines = [f"Package: {self.package}"]
        lines.append(f"  State:    {self.state}")
        if self.target_directory:
            lines.append(f"  Target:   {self.target_directory}")
        if self.install_method:
            lines.append(f"  Method:   {self.install_method}")
        if self.last_deployed:
            lines.append(f"  Deployed: {self.last_deployed}")
        if self.deployed_files_count is not None:
            lines.append(f"  Files:    {self.deployed_files_count} deployed")
        return "\n".join(lines)

    def format_text(self) -> str:
        """Formats the full status block for this package."""
        lines = [f"Package: {self.package}"]
        if self.state != "unknown":
            lines.append(f"  State:    {self.state}")
        if self.target_directory:
            lines.append(f"  Target:   {self.target_directory}")
        if self.install_method:
            lines.append(f"  Method:   {self.install_method}")
        if self.last_deployed:
            lines.append(f"  Deployed: {self.last_deployed}")
        if self.deployed_files_count is not None:
            lines.append(f"  Files:    {self.deployed_files_count} deployed")
        lines.append(f"  [A] Template: {self.template_status}")
        if self.template_changes is not None:
            plus = len(self.template_changes.added)
            tilde = len(self.template_changes.modified)
            minus = len(self.template_changes.deleted)
            rn = len(self.template_changes.renamed)
            parts = [f"+{plus}", f"~{tilde}", f"-{minus}"]
            if rn > 0:
                parts.append(f"->{rn}")
            lines.append(f"      ({', '.join(parts)} files)")
        lines.append(f"  [B] System:   {self.system_status}")
        if self.system_changes is not None:
            plus = len(self.system_changes.added)
            tilde = len(self.system_changes.modified)
            minus = len(self.system_changes.deleted)
            rn = len(self.system_changes.renamed)
            parts = [f"+{plus}", f"~{tilde}", f"-{minus}"]
            if rn > 0:
                parts.append(f"->{rn}")
            lines.append(f"      ({', '.join(parts)} files)")
        lines.append(f"  [Δ] Pending:  {self.pending_status}")
        if self.pending_changes is not None and self.pending_status == "STAGED":
            plus = len(self.pending_changes.added)
            tilde = len(self.pending_changes.modified)
            minus = len(self.pending_changes.deleted)
            lines.append(f"      (+{plus}, ~{tilde}, -{minus} files)")
        return "\n".join(lines)


@dataclass
class StatusResult(SerializableModel):
    """Container representing the aggregated status of the drift workspace across packages."""
    command: str = "status"
    status: str = "SUCCESS"  # "SUCCESS", "FAILED"
    overall_status: str = "CLEAN"  # "CLEAN", "DRIFTED", "PENDING", "UNKNOWN", "BROKEN"
    list_only: bool = False
    packages: List[PackageStatus] = field(default_factory=list)

    def __iter__(self):
        return iter(self.packages)

    def __len__(self):
        return len(self.packages)

    def __getitem__(self, index):
        return self.packages[index]

    def format_text(self) -> str:
        """Formats the human-readable workspace status output."""
        if not self.packages:
            return ""
        pkg_names = [pkg.package for pkg in self.packages]
        header = f"Enabled Packages: {', '.join(pkg_names)}\n"
        if self.list_only:
            body = "\n\n".join(pkg.format_list_text() for pkg in self.packages)
        else:
            body = "\n\n".join(pkg.format_text() for pkg in self.packages)
        return header + "\n" + body


# =============================================================================
# Primitive 15: Workspace Diff
# =============================================================================

class WorkspaceDiffType(str, Enum):
    """Enumeration of workspace diff comparison modes between configuration layers."""
    TEMPLATE = "template"  # Diff A: src/ -> render/ (Template Evolution)
    SYSTEM = "system"      # Diff B: System -> install/ (Active System Drift)
    PENDING = "pending"    # Diff Δ: render/ -> install/ (Pending Delta)

    def __str__(self) -> str:
        return self.value


@dataclass
class FileDiffDetail(SerializableModel):
    path: str
    change_type: str  # "added", "modified", "deleted", "renamed"
    renamed_from: Optional[str] = None
    patch: Optional[str] = None


@dataclass
class PackageDiffDetail(SerializableModel):
    package: str
    has_changes: bool = False
    files: List[FileDiffDetail] = field(default_factory=list)


@dataclass
class DiffResult(SerializableModel):
    command: str = "diff"
    status: str = "SUCCESS"  # "SUCCESS", "FAILED"
    diff_type: WorkspaceDiffType = WorkspaceDiffType.PENDING
    packages: List[PackageDiffDetail] = field(default_factory=list)


class ComponentStatus(str, Enum):
    GOOD = "GOOD"
    BROKEN = "BROKEN"
    NOT_FOUND = "NOT_FOUND"

    def __str__(self) -> str:
        return self.value


@dataclass
class RepairCheckDetail(SerializableModel):
    name: str
    status: ComponentStatus
    details: str
    fix_hint: Optional[str] = None


@dataclass
class RepairResult(SerializableModel):
    command: str = "repair"
    status: str = "SUCCESS"
    overall_health: ComponentStatus = ComponentStatus.GOOD
    dry_run: bool = False
    actions_performed: List[str] = field(default_factory=list)
    checks: List[RepairCheckDetail] = field(default_factory=list)
    drift_root: Optional[Path] = field(default=None, repr=False, metadata={"serialize": False})

    def format_text(self) -> str:
        """Formats workspace repair outcomes for human-readable terminal output."""
        loc = when_none(
            when_not_none(self.drift_root, lambda root: f" at '{root.as_posix()}'"),
            "",
        )
        if self.overall_health == ComponentStatus.GOOD and not self.actions_performed:
            return f"✨ Workspace{loc} is already complete and healthy. No repairs needed."

        header = (f"🔧 Repairing workspace{loc}...",)
        body = branch(
            bool(self.actions_performed),
            lambda: (
                *map(lambda action: f"  ✨ {action}", self.actions_performed),
                choose(
                    self.dry_run,
                    "✨ [Dry-Run] Workspace repair simulation complete.",
                    "✨ Workspace repair complete!",
                ),
            ),
            lambda: ("No repair actions were required.",),
        )
        return "\n".join(chain(header, body))


@dataclass
class CheckResult:
    name: str
    status: ComponentStatus
    details: str
    fix_hint: Optional[str] = None


@dataclass
class WorkspaceHealthReport:
    overall_status: ComponentStatus
    checks: List[CheckResult] = field(default_factory=list)

    def is_healthy(self) -> bool:
        return self.overall_status == ComponentStatus.GOOD

    def is_uninitialized(self) -> bool:
        return self.overall_status == ComponentStatus.NOT_FOUND

    def is_broken(self) -> bool:
        return self.overall_status == ComponentStatus.BROKEN

    def __bool__(self) -> bool:
        """Returns True only if overall_status is GOOD."""
        return self.is_healthy()

    def format_diagnostic_summary(self) -> str:
        lines = []
        for c in self.checks:
            if c.status == ComponentStatus.GOOD:
                icon = "✅"
            elif c.status == ComponentStatus.BROKEN:
                icon = "❌"
            else:
                icon = "⚪"
            hint_str = f" (Hint: {c.fix_hint})" if c.fix_hint and c.status != ComponentStatus.GOOD else ""
            lines.append(f"   {icon} {c.name}: [{c.status.value}] {c.details}{hint_str}")
        return "\n".join(lines)

    def to_repair_result(
        self,
        actions: Iterable[str] = (),
        dry_run: bool = False,
        drift_root: Optional[Path] = None,
    ) -> RepairResult:
        """Converts this health report and any performed repair actions into a RepairResult object."""
        checks_list = [
            RepairCheckDetail(
                name=c.name,
                status=c.status,
                details=c.details,
                fix_hint=c.fix_hint,
            )
            for c in self.checks
        ]
        return RepairResult(
            overall_health=self.overall_status,
            dry_run=dry_run,
            actions_performed=list(actions),
            checks=checks_list,
            drift_root=drift_root,
        )


class PackageHealthStatus(str, Enum):
    HEALTHY = "HEALTHY"            # Exit code 0
    UNHEALTHY = "UNHEALTHY"        # Non-zero exit code
    TIMEOUT = "TIMEOUT"            # Process timed out
    MISSING_HOOK = "MISSING_HOOK"  # Specified hook file does not exist
    NO_HOOK = "NO_HOOK"            # Package does not define a health hook (skipped)
    SKIPPED = "SKIPPED"            # Package skipped due to unmet host OS requirements
    NOT_INSTALLED = "NOT_INSTALLED"# Package is not present in install/ registry
    ERROR = "ERROR"                # Unexpected exception

    def __str__(self) -> str:
        return self.value


@dataclass
class PackageHealthResult(SerializableModel):
    """Health check outcome for an individual package."""
    package: str
    status: PackageHealthStatus = PackageHealthStatus.HEALTHY
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = 0.0
    hook_path: Optional[str] = None
    error_message: Optional[str] = None


@dataclass
class HealthResult(SerializableModel):
    """Aggregated health check result across all evaluated packages."""
    command: str = "health"
    status: str = "SUCCESS"        # "SUCCESS" if all evaluated are healthy/skipped, "FAILED" if any unhealthy/timeout
    packages: List[PackageHealthResult] = field(default_factory=list)
    healthy_count: int = 0
    unhealthy_count: int = 0
    skipped_count: int = 0
    total_duration_ms: float = 0.0

    def format_text(self, verbose: bool = False) -> str:
        """Formats a human-readable summary of package health check probes."""
        if not self.packages:
            return "No packages found to check health."

        lines = ["🩺 Running package health probes...\n"]
        for p in self.packages:
            status_val = p.status.value if isinstance(p.status, PackageHealthStatus) else str(p.status)
            status_tag = f"[{status_val}]"
            if status_val == "HEALTHY":
                lines.append(f"  \033[32m{status_tag:<14}\033[0m {p.package:<20} (exit {p.exit_code}, {p.duration_ms:.1f}ms)")
            elif status_val == "UNHEALTHY":
                lines.append(f"  \033[31m{status_tag:<14}\033[0m {p.package:<20} (exit {p.exit_code}, {p.duration_ms:.1f}ms)")
                if p.stderr:
                    err_preview = p.stderr.strip()
                    if not verbose and len(err_preview.splitlines()) > 3:
                        err_preview = "\n".join(err_preview.splitlines()[:3]) + "\n         ..."
                    for line in err_preview.splitlines():
                        lines.append(f"         └─ {line}")
                elif p.stdout:
                    out_preview = p.stdout.strip()
                    if not verbose and len(out_preview.splitlines()) > 3:
                        out_preview = "\n".join(out_preview.splitlines()[:3]) + "\n         ..."
                    for line in out_preview.splitlines():
                        lines.append(f"         └─ {line}")
            elif status_val == "TIMEOUT":
                lines.append(f"  \033[31m{status_tag:<14}\033[0m {p.package:<20} (timed out after {p.duration_ms:.1f}ms)")
            elif status_val == "MISSING_HOOK":
                lines.append(f"  \033[33m{status_tag:<14}\033[0m {p.package:<20} (hook file missing: {p.hook_path})")
            elif status_val == "NO_HOOK":
                lines.append(f"  \033[90m{status_tag:<14}\033[0m {p.package:<20} (no health hook defined)")
            elif status_val == "SKIPPED":
                reason_suffix = f" ({p.error_message})" if p.error_message else " (skipped)"
                lines.append(f"  \033[90m{status_tag:<14}\033[0m {p.package:<20}{reason_suffix}")
            elif status_val == "NOT_INSTALLED":
                lines.append(f"  \033[33m{status_tag:<14}\033[0m {p.package:<20} (not installed)")
            else:
                lines.append(f"  \033[31m{status_tag:<14}\033[0m {p.package:<20} (error: {p.error_message})")

            if verbose:
                if p.stdout and status_val != "UNHEALTHY":
                    for line in p.stdout.strip().splitlines():
                        lines.append(f"         [stdout] {line}")
                if p.stderr and status_val != "UNHEALTHY":
                    for line in p.stderr.strip().splitlines():
                        lines.append(f"         [stderr] {line}")

        lines.append("")
        lines.append("=" * 70)
        lines.append(
            f"📊 Health Summary: {self.healthy_count} Healthy, {self.unhealthy_count} Unhealthy, "
            f"{self.skipped_count} Skipped ({self.total_duration_ms:.1f}ms total)"
        )
        lines.append("=" * 70)
        return "\n".join(lines)


@dataclass
class CloneResult(SerializableModel):
    """Structured result for drift clone execution."""
    command: str = "clone"
    status: str = "SUCCESS"
    git_url: str = ""
    target_directory: str = ""
    is_drift_workspace: bool = True
    converted_legacy_package: Optional[str] = None
    repaired_actions: List[str] = field(default_factory=list)
    recommended_next_steps: List[str] = field(default_factory=list)
    recommended_next_command: str = ""
    error_message: Optional[str] = None

    def format_text(self) -> str:
        """Formats clone execution results for human-readable terminal output."""
        lines = []
        if self.status != "SUCCESS":
            lines.append(f"❌ [ERROR] Failed to clone workspace: {self.error_message}")
            return "\n".join(lines)

        if self.is_drift_workspace:
            lines.append(f"🔍 Detected Drift workspace at '{self.target_directory}'.")
            if self.repaired_actions:
                lines.append("🔧 Reconstructing workspace databases and sandbox repositories...")
                for action in self.repaired_actions:
                    lines.append(f"  ✨ {action}")
            lines.append("✨ Workspace successfully cloned and prepared!")
        else:
            pkg = self.converted_legacy_package or "dotfiles"
            lines.append(f"🔍 Detected plain dotfiles repository. Converting to Drift package '{pkg}'...")
            if self.repaired_actions:
                for action in self.repaired_actions:
                    lines.append(f"  ✨ {action}")
            lines.append("✨ Converted repository into a Drift workspace!")

        if self.recommended_next_steps:
            lines.append("")
            lines.append("👉 Next steps:")
            for i, step in enumerate(self.recommended_next_steps, 1):
                lines.append(f"   {i}. {step}")

        return "\n".join(lines)


# =============================================================================
# Primitive: Direct Lifecycle Hook Execution
# =============================================================================

@dataclass(frozen=True)
class CommandStepResult:
    """Self-contained execution outcome of a single HookCommand.

    Attributes:
        executable_path: Resolved hook script or binary Path (may differ from command[0]
            when wrapped by a script interpreter such as powershell.exe or /bin/bash).
        command: Full execution command token sequence passed to the OS process.
        cwd: Working directory in which the command executed.
    """
    executable_path: Path
    command: Tuple[str, ...]
    cwd: Path
    exit_code: int = 0
    duration_ms: float = 0.0
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: Optional[Exception] = field(default=None, repr=False, compare=False, metadata={"serialize": False})

    @property
    def is_success(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and self.error is None

    @property
    def error_message(self) -> Optional[str]:
        return when_not_none(self.error, lambda e: str(e) or type(e).__name__)

    @property
    def error_type(self) -> Optional[str]:
        return when_not_none(self.error, lambda e: type(e).__name__)

    @property
    def display_command(self) -> str:
        return shlex.join(self.command)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "executable_path": self.executable_path.as_posix(),
            "command": list(self.command),
            "cwd": self.cwd.as_posix(),
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "error_message": self.error_message,
            "error_type": self.error_type,
        }


@dataclass
class HookResult(SerializableModel):
    """Structured result for lifecycle or custom hook execution across a sequence of CommandStepResults."""
    COMMAND_NAME: ClassVar[str] = "hook"

    package: str
    hook_name: str
    tier: PackageTier
    package_tier_dir: Path
    status: str = "SUCCESS"  # "SUCCESS", "SKIPPED", "FAILED"
    steps: List[CommandStepResult] = field(default_factory=list)
    error_message: Optional[str] = None

    def __bool__(self) -> bool:
        """Returns True if the hook executed successfully, False if skipped or failed."""
        return self.status == "SUCCESS"

    @property
    def duration_ms(self) -> float:
        """Total execution duration in milliseconds across all executed steps."""
        return sum(map(lambda s: s.duration_ms, self.steps))

    @property
    def exit_code(self) -> int:
        """Exit code of the last executed command step (or 0 if no steps ran)."""
        return branch(bool(self.steps), lambda: self.steps[-1].exit_code, lambda: 0)

    @property
    def stdout(self) -> str:
        """Aggregated standard output across all executed command steps."""
        return "".join(map(lambda s: s.stdout, self.steps))

    @property
    def stderr(self) -> str:
        """Aggregated standard error across all executed command steps."""
        return "".join(map(lambda s: s.stderr, self.steps))

    @property
    def timed_out(self) -> bool:
        """Returns True if any command step timed out."""
        return any(map(lambda s: s.timed_out, self.steps))

    @property
    def hook_path(self) -> Optional[str]:
        """POSIX path(s) of the resolved hook executable(s) derived from executed steps."""
        return branch(
            not self.steps,
            lambda: None,
            lambda: "; ".join(map(lambda s: s.executable_path.as_posix(), self.steps)),
        )

    @classmethod
    def skipped(
        cls,
        package: str,
        hook_name: str,
        tier: PackageTier,
        package_tier_dir: Path,
    ) -> HookResult:
        """Constructs a HookResult with status SKIPPED."""
        return cls(
            package=package,
            hook_name=hook_name,
            tier=tier,
            package_tier_dir=package_tier_dir,
            status="SKIPPED",
        )

    @classmethod
    def skipped_spec(cls, spec: HookSpec) -> HookResult:
        """Constructs a SKIPPED HookResult directly from a HookSpec."""
        return cls.skipped(
            package=spec.ctx.package_name,
            hook_name=spec.hook_name,
            tier=spec.tier,
            package_tier_dir=spec.pkg_tier_dir,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "command": self.COMMAND_NAME,
            "package": self.package,
            "hook_name": self.hook_name,
            "status": self.status,
            "tier": self.tier.value,
            "package_tier_dir": self.package_tier_dir.as_posix(),
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "error_message": self.error_message,
            "steps": list(map(lambda s: s.to_dict(), self.steps)),
        }

    def format_text(self) -> str:
        """Formats a human-readable summary of hook execution."""
        return choose(
            self.status == "SUCCESS",
            f"✨ Successfully executed hook '{self.hook_name}' for package '{self.package}' ({self.duration_ms:.1f}ms)!",
            self.status == "SKIPPED",
            f"⏭️ Skipped hook '{self.hook_name}' for package '{self.package}'.",
            f"❌ Failed to execute hook '{self.hook_name}' for package '{self.package}': {self.error_message}",
        )


# =============================================================================
# Shell Tab-Completion Result Models (`drift complete`)
# =============================================================================


@dataclass
class InstalledCompletionEntry(SerializableModel):
    """Single installed shell completion script destination record."""

    shell: str
    path: Path

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates InstalledCompletionEntry invariants:
        - `shell` must be a non-empty `str`.
        - `path` must be a non-partially-anchored `Path`.
        """
        errors = tuple(
            filter(
                None,
                (
                    choose(
                        not isinstance(self.shell, str) or not self.shell.strip(),
                        "InstalledCompletionEntry.shell must be a non-empty string.",
                        None,
                    ),
                    choose(
                        not isinstance(self.path, Path) or check_is_partially_anchored_path(self.path),
                        "InstalledCompletionEntry.path must be a relative or valid absolute Path.",
                        None,
                    ),
                ),
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))


@dataclass
class CompletionScriptResult(SerializableModel):
    """Result container for read-only shell completion script generation (`drift complete [shell]`)."""

    command: str = "complete"
    status: str = "SUCCESS"
    shell: str = ""
    script: str = ""

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates CompletionScriptResult invariants:
        - `command`, `status`, `shell`, and `script` must all be `str` instances, with non-empty `shell` and `script`.
        """
        errors = tuple(
            filter(
                None,
                (
                    choose(not isinstance(self.command, str) or not self.command, "CompletionScriptResult.command must be a non-empty string.", None),
                    choose(not isinstance(self.status, str) or not self.status, "CompletionScriptResult.status must be a non-empty string.", None),
                    choose(not isinstance(self.shell, str) or not self.shell.strip(), "CompletionScriptResult.shell must be a non-empty string.", None),
                    choose(not isinstance(self.script, str) or not self.script, "CompletionScriptResult.script must be a non-empty string.", None),
                ),
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))

    def format_text(self) -> str:
        """Returns the raw generated completion script text for stdout emission."""
        return self.script


@dataclass
class CompletionInstallResult(SerializableModel):
    """Result container for installing shell completion scripts (`drift complete [shell] --install`)."""

    command: str = "complete"
    status: str = "SUCCESS"
    installed: Tuple[InstalledCompletionEntry, ...] = ()

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates CompletionInstallResult invariants:
        - `command` and `status` must be non-empty `str` instances.
        - `installed` must be a `tuple` of `InstalledCompletionEntry` instances.
        """
        valid_entries = isinstance(self.installed, tuple) and all(
            isinstance(item, InstalledCompletionEntry) for item in self.installed
        )
        errors = tuple(
            filter(
                None,
                (
                    choose(not isinstance(self.command, str) or not self.command, "CompletionInstallResult.command must be a non-empty string.", None),
                    choose(not isinstance(self.status, str) or not self.status, "CompletionInstallResult.status must be a non-empty string.", None),
                    choose(
                        not valid_entries,
                        "CompletionInstallResult.installed must be a tuple of InstalledCompletionEntry objects.",
                        None,
                    ),
                ),
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))

    def format_text(self) -> str:
        """Formats installed completion file paths and shell-specific setup hints."""
        installed_lines = tuple(
            map(
                lambda item: f"✨ Installed {item.shell} completion script to:\n   {item.path.as_posix()}",
                self.installed,
            )
        )
        zsh_entry = next(filter(lambda item: item.shell == "zsh", self.installed), None)
        zsh_note = branch(
            zsh_entry is not None,
            lambda: (
                "\n💡 [NOTE for Zsh]: Ensure your ~/.zshrc contains the following before compinit:\n"
                f'   fpath=("{zsh_entry.path.parent.as_posix()}" $fpath)\n'  # type: ignore[union-attr]
                "   autoload -Uz compinit && compinit",
            ),
            lambda: (),
        )
        nu_entry = next(filter(lambda item: item.shell in ("nu", "nushell"), self.installed), None)
        nu_note = branch(
            nu_entry is not None,
            lambda: (
                "\n💡 [NOTE for Nushell]: Nushell 0.99+ automatically loads scripts from "
                f"'{nu_entry.path.parent.as_posix()}' on startup.\n"  # type: ignore[union-attr]
                f"   For older Nushell versions, add to your config.nu:\n"
                f"   source \"{nu_entry.path.as_posix()}\"",  # type: ignore[union-attr]
            ),
            lambda: (),
        )
        return "\n".join(chain(installed_lines, zsh_note, nu_note))


@dataclass
class InitResult(SerializableModel):
    """Structured result for `drift init`."""

    drift_root: Path
    command: str = "init"
    status: str = "SUCCESS"

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates InitResult invariants:
        - `drift_root` must be a strictly absolute `Path`.
        - `command` and `status` must be non-empty `str` instances.
        """
        assert_valid_drift_root(self.drift_root, "InitResult")
        errors = tuple(
            filter(
                None,
                (
                    choose(not isinstance(self.command, str) or not self.command, "InitResult.command must be a non-empty string.", None),
                    choose(not isinstance(self.status, str) or not self.status, "InitResult.status must be a non-empty string.", None),
                ),
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))


@dataclass
class CommitResult(SerializableModel):
    """Structured result for `drift render-commit` and `drift install-commit`."""

    command: str
    committed: bool = False
    message: str = ""
    packages: Tuple[str, ...] = ()
    status: str = "SUCCESS"

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates CommitResult invariants:
        - `command` and `status` must be non-empty `str` instances.
        - `committed` must be a `bool` instance.
        - `message` must be a `str` instance.
        - `packages` must be a `tuple` of non-empty `str` instances.
        """
        valid_pkgs = isinstance(self.packages, tuple) and all(
            isinstance(p, str) and bool(p) for p in self.packages
        )
        errors = tuple(
            filter(
                None,
                (
                    choose(not isinstance(self.command, str) or not self.command, "CommitResult.command must be a non-empty string.", None),
                    choose(not isinstance(self.status, str) or not self.status, "CommitResult.status must be a non-empty string.", None),
                    *check_bool_fields(self, ("committed",), prefix="CommitResult."),
                    choose(not isinstance(self.message, str), "CommitResult.message must be a string.", None),
                    choose(not valid_pkgs, "CommitResult.packages must be a tuple of non-empty strings.", None),
                ),
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))
