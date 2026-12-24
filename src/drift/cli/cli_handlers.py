"""Unified CLI command handlers, global context container, and dispatch table.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

This module sits between the dual parser backends (`typer_backend.py` and
`argparse_backend.py`) and the shared action layer (`actions.py`). Every public
`handle_*` function accepts a backend context (`DriftCLIContext` or a Typer
`Context` wrapping one), wraps execution in `cli_error_boundary`, performs
CLI-boundary validation and string-to-enum normalization, discovers the Drift
workspace root when required, and delegates to `actions.execute_*`.

Pipeline Architecture:
    typer_backend.py / argparse_backend.py
      -> CLI_HANDLERS[command](ctx, **kwargs)
      -> _extract_cli_context(ctx) -> DriftCLIContext
      -> cli_error_boundary(json_mode, use_rich, raw_errors)
           - Boundary validation & enum normalization:
               * InstallMethod.from_str (handle_new)
               * RollbackPolicy.from_val (handle_deploy, handle_apply)
               * PackageTier.from_str (handle_health, handle_hook)
               * WorkspaceDiffType selection (handle_diff)
               * Mutual-exclusion guards (--no-render/--with-render in handle_adopt;
                 --no-hooks/--with-hooks in handle_plan and handle_render)
               * Timeout validation (parse_hook_timeout in handle_health)
           - Dry-run rerouting:
               * handle_deploy(..., dry_run=True) -> handle_plan(..., command_name="deploy")
           - Workspace root discovery:
               * DriftCLIContext.get_drift_root() -> resolve_drift_workspace_root()
               * DriftCLIContext.get_start_dir()  [handle_init only]
               * None                             [handle_clone, handle_help, handle_complete, handle_install]
           - Action delegation -> actions.py execute_*()

Layers (ordered bottom-up by dependency):
    Layer 1: Unified CLI Context & Extraction
        - DriftCLIContext(directory, json_mode, use_rich, raw_errors, verbose)
            * validate(): Enforces strict str/None directory and bool flag invariants
            * with_subcommand_flags(json_mode, raw_errors, verbose, trace):
              Identity-preserving immutable rebinding for movable subcommand flags
            * get_start_dir(): Absolute -C/--directory or cwd
            * get_drift_root(): Marker-based upward workspace root discovery
            * print_message(rich_text, plain_text): Rich/plain output honoring json_mode
        - _extract_cli_context(ctx) -> DriftCLIContext:
          Unwraps DriftCLIContext directly or from a Typer Context `.obj`

    Layer 2: Shared Handler Helpers
        - _handle_packages_enable(ctx, packages, enabled, local, dry_run):
          Shared error-bounded delegator backing handle_enable and handle_disable
        - _format_render_summary(res) -> Tuple[str, str]:
          Builds Rich/plain render completion summary listing rendered and skipped packages
        - _format_reverse_sync_summary(res) -> Tuple[str, str]:
          Builds Rich/plain reverse-sync completion summary listing synced, skipped, and failed packages

    Layer 3: Command Boundary Handlers (26 handle_* entry points)
        - Workspace & Package Lifecycle:
            * handle_clone(ctx, git_url, destination, branch, depth, no_repair)
            * handle_init(ctx, force) -- uses get_start_dir() literally
            * handle_new(ctx, package_name, force, target, method) -- InstallMethod.from_str
            * handle_enable(ctx, packages, local, dry_run)
            * handle_disable(ctx, packages, local, dry_run)
            * handle_add(ctx, package_name, paths, dry_run, no_hooks)
            * handle_adopt(ctx, packages, interactive, accept_conflicts, force,
              dry_run, no_hooks, no_render, with_render, no_reverse_sync)
              -- validates --no-render/--with-render mutex
            * handle_deploy(ctx, packages, force, adhoc, gc, no_hooks, reinstall,
              no_deps, no_cache, dry_run, rollback)
              -- reroutes dry_run=True -> handle_plan; RollbackPolicy.from_val
            * handle_plan(ctx, packages, force, adhoc, gc, reinstall, no_hooks,
              with_hooks, no_deps, no_cache, show_all, command_name)
              -- validates --no-hooks/--with-hooks mutex; builds DeployOptions(dry_run=True)
            * handle_health(ctx, packages, timeout, from_tier)
              -- validates timeout via parse_hook_timeout; PackageTier.from_str
            * handle_uninstall(ctx, packages, force, adhoc, dry_run, detach,
              no_hooks, no_deps, keep_modified, remove_modified)
            * handle_rollback(ctx, packages, force, no_hooks)
            * handle_status(ctx, packages, list_only)
            * handle_diff(ctx, packages, template, system, side_by_side, stat)
              -- maps flags to WorkspaceDiffType
            * handle_gc(ctx, dry_run, force, keep_modified, remove_modified, no_deps, no_hooks)
            * handle_repair(ctx, dry_run)
        - Static Docs, Completion & Guidance Stub (no workspace discovery):
            * handle_help(ctx, topic, raw, list_topics) -- forces json_mode=False in error boundary
            * handle_complete(ctx, shell, install)
            * handle_install(ctx, packages, force, dry_run) -- didactic stub
        - Low-Level Primitive Handlers:
            * handle_reverse_sync(ctx, packages)
            * handle_render(ctx, packages, no_hooks, no_cache, dry_run, with_hooks)
              -- validates --no-hooks/--with-hooks mutex
            * handle_render_commit(ctx, message, packages)
            * handle_stage(ctx, packages, force, no_deps, dry_run, no_hooks)
            * handle_apply(ctx, packages, force, reinstall, no_hooks, no_deps,
              dry_run, rollback) -- RollbackPolicy.from_val
            * handle_install_commit(ctx, message, packages)
            * handle_hook(ctx, package, hook_name, from_tier) -- PackageTier.from_str

    Layer 4: Backend Dispatch Map
        - CLI_HANDLERS: Mapping of all 26 CLI subcommand names to their handle_* functions
===============================================================================
"""

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional, List, Any, Dict, Callable, Sequence, Tuple

from .actions import (
    execute_render,
    execute_init,
    execute_stage,
    execute_render_commit,
    execute_apply,
    execute_install_commit,
    execute_reverse_sync,
    execute_new_package,
    execute_packages_enable,
    execute_uninstall,
    execute_status,
    execute_gc,
    execute_diff,
    execute_add,
    execute_adopt,
    execute_rollback,
    execute_deploy,
    execute_plan,
    execute_repair,
    execute_health,
    execute_clone,
    execute_help,
    execute_hook,
    execute_complete,
    execute_install_stub,
)
from ..core.constants import InstallMethod, PackageTier, RollbackPolicy
from ..core.exceptions import ConfigError
from ..core.mixins import AlwaysTruthy
from ..hooks.lifecycle_hooks import HookExecFlags
from ..models import RenderResult, ReverseSyncResult, WorkspaceDiffType
from ..primitives.deploy_repo import DeployOptions
from ..utils.config_utils import check_bool_fields, check_field_types
from ..utils.func_utils import branch, partition, when_none, when_not_none
from ..utils.workspace_root import resolve_drift_workspace_root
from .error_boundary import cli_error_boundary


@dataclass(frozen=True)
class DriftCLIContext(AlwaysTruthy):
    """Immutable unified CLI context holding global flags and resolving workspace directory root."""
    directory: Optional[str] = None
    json_mode: bool = False
    use_rich: bool = True
    raw_errors: bool = False
    verbose: bool = False

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates canonical DriftCLIContext invariants:
        - `directory` must be `None` or a `str`.
        - `json_mode`, `use_rich`, `raw_errors`, and `verbose` must all be strict `bool` instances.
        Aggregates all violations and raises ConfigError.
        """
        dir_errs = check_field_types(
            self,
            (("directory", str),),
            allow_none=True,
            prefix="DriftCLIContext.",
        )
        bool_errs = check_bool_fields(
            self,
            ("json_mode", "use_rich", "raw_errors", "verbose"),
            prefix="DriftCLIContext.",
        )
        errors = (*dir_errs, *bool_errs)
        if errors:
            raise ConfigError("\n".join(errors))

    def with_subcommand_flags(
        self,
        json_mode: bool = False,
        raw_errors: bool = False,
        verbose: bool = False,
        trace: bool = False,
    ) -> "DriftCLIContext":
        """Returns a rebound DriftCLIContext merging movable subcommand flags (or self when unchanged)."""
        new_json = self.json_mode or json_mode
        new_raw = self.raw_errors or raw_errors or trace
        new_verbose = self.verbose or verbose or trace
        if (
            new_json == self.json_mode
            and new_raw == self.raw_errors
            and new_verbose == self.verbose
        ):
            return self
        return replace(
            self,
            json_mode=new_json,
            raw_errors=new_raw,
            verbose=new_verbose,
        )

    def get_start_dir(self) -> Path:
        """Returns the absolute start directory (``-C/--directory`` or the current working directory)."""
        return branch(
            bool(self.directory),
            lambda: Path(self.directory).resolve(),  # type: ignore[arg-type]
            lambda: Path.cwd().resolve(),
        )

    def get_drift_root(self) -> Path:
        """Resolves the drift workspace root: the nearest directory at or above the start directory
        that contains a workspace config marker under ``config/``."""
        return resolve_drift_workspace_root(self.get_start_dir())

    def print_message(self, rich_text: str, plain_text: Optional[str] = None) -> None:
        """Prints user-facing feedback honoring json_mode and rich formatting capabilities."""
        if self.json_mode:
            return
        if self.use_rich:
            try:
                from rich.console import Console
            except ImportError:
                pass
            else:
                Console(soft_wrap=True).print(rich_text)
                return
        text = when_none(plain_text, lambda: re.sub(r"\[/?[\w\s=,#]+\]", "", rich_text))
        print(text)


def _extract_cli_context(ctx: Any) -> DriftCLIContext:
    """Safely extracts a DriftCLIContext instance from either DriftCLIContext or a Typer context."""
    if isinstance(ctx, DriftCLIContext):
        return ctx
    if hasattr(ctx, "obj") and isinstance(ctx.obj, DriftCLIContext):
        return ctx.obj
    return DriftCLIContext()


# =============================================================================
# Unified Action Handlers (All Read json_mode from Context)
# =============================================================================

def handle_clone(
    ctx: Any,
    git_url: str,
    destination: Optional[str] = None,
    branch: Optional[str] = None,
    depth: Optional[int] = None,
    no_repair: bool = False
) -> None:
    """Clone a Git repository and automatically bootstrap/repair the Drift workspace."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        target_dir = Path(destination).resolve() if destination else None
        execute_clone(
            git_url=git_url,
            target_dir=target_dir,
            branch=branch,
            depth=depth,
            no_repair=no_repair,
            json_mode=cli_ctx.json_mode
        )


def handle_init(
    ctx: Any,
    force: bool = False
) -> None:
    """Initialize a new drift workspace."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_start_dir()
        execute_init(drift_root, force=force, json_mode=cli_ctx.json_mode)
        if not cli_ctx.json_mode:
            cli_ctx.print_message("[bold yellow]✨[/bold yellow] [bold green]Initialized drift workspace![/bold green]", "✨ Initialized drift workspace!")
            cli_ctx.print_message("[bold yellow]📁[/bold yellow] [bold green]Created render/ sandbox Git database.[/bold green]", "📁 Created render/ sandbox Git database.")
            cli_ctx.print_message("[bold yellow]📁[/bold yellow] [bold green]Created install/ local state Git database.[/bold green]", "📁 Created install/ local state Git database.")
            cli_ctx.print_message("[bold yellow]📝[/bold yellow] [bold green]Generated drift_workspace.toml template.[/bold green]", "📝 Generated drift_workspace.toml template.")
            cli_ctx.print_message("[bold yellow]📝[/bold yellow] [bold green]Generated config/mustache.envst.json and config/jinja2.mustache.json.[/bold green]", "📝 Generated config/mustache.envst.json and config/jinja2.mustache.json.")


def handle_new(
    ctx: Any,
    package_name: str,
    force: bool = False,
    target: Optional[str] = None,
    method: Optional[str] = None
) -> None:
    """Scaffold a new package directory and drift_package.toml."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        target_path = Path(target) if target is not None else None
        resolved_method = InstallMethod.from_str(method) if method is not None else None
        drift_root = cli_ctx.get_drift_root()
        execute_new_package(
            drift_root,
            package_name,
            force=force,
            target_directory=target_path,
            install_method=resolved_method,
            json_mode=cli_ctx.json_mode
        )


def _handle_packages_enable(ctx: Any, packages: Sequence[str], enabled: bool, local: bool, dry_run: bool) -> None:
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_packages_enable(
            drift_root,
            list(packages or ()),
            enabled=enabled,
            local=local,
            dry_run=dry_run,
            json_mode=cli_ctx.json_mode,
            use_rich=cli_ctx.use_rich,
        )


def handle_enable(
    ctx: Any,
    packages: Sequence[str],
    local: bool = False,
    dry_run: bool = False,
) -> None:
    """Enable package(s) in [packages.enable] of drift_workspace.toml."""
    _handle_packages_enable(ctx, packages, enabled=True, local=local, dry_run=dry_run)


def handle_disable(
    ctx: Any,
    packages: Sequence[str],
    local: bool = False,
    dry_run: bool = False,
) -> None:
    """Disable package(s) in [packages.enable] of drift_workspace.toml (does not uninstall)."""
    _handle_packages_enable(ctx, packages, enabled=False, local=local, dry_run=dry_run)


def handle_add(
    ctx: Any,
    package_name: str,
    paths: List[str],
    dry_run: bool = False,
    no_hooks: bool = False
) -> None:
    """Import files or folders from the system into a package (with dot-prefix translation)."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        import_paths = [Path(p) for p in paths]
        execute_add(drift_root, package_name, import_paths, dry_run=dry_run, json_mode=cli_ctx.json_mode, no_hooks=no_hooks, verbose=cli_ctx.verbose)


def handle_adopt(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    interactive: bool = False,
    accept_conflicts: bool = False,
    force: bool = False,
    dry_run: bool = False,
    no_hooks: bool = False,
    no_render: bool = False,
    with_render: bool = False,
    no_reverse_sync: bool = False,
) -> None:
    """Adopt active system drifts and incorporate them back into source templates."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        if no_render and with_render:
            raise ConfigError("Cannot specify both --no-render and --with-render.")
        drift_root = cli_ctx.get_drift_root()
        execute_adopt(
            drift_root=drift_root,
            package_names=pkgs,
            interactive=interactive,
            accept_conflicts=accept_conflicts,
            force=force,
            dry_run=dry_run,
            json_mode=cli_ctx.json_mode,
            no_hooks=no_hooks,
            no_render=no_render,
            with_render=with_render,
            no_reverse_sync=no_reverse_sync,
            verbose=cli_ctx.verbose,
        )


def handle_deploy(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    force: bool = False,
    adhoc: bool = False,
    gc: bool = False,
    no_hooks: bool = False,
    reinstall: bool = False,
    no_deps: bool = False,
    no_cache: bool = False,
    dry_run: bool = False,
    rollback: Optional[str] = None,
) -> None:
    """Sandbox-compiles, stages, and deploys declarative configuration templates to target hosts."""
    if dry_run:
        handle_plan(
            ctx=ctx,
            packages=packages,
            force=force,
            adhoc=adhoc,
            gc=gc,
            reinstall=reinstall,
            no_hooks=no_hooks,
            with_hooks=False,
            no_deps=no_deps,
            no_cache=no_cache,
            show_all=False,
            command_name="deploy",
        )
        return

    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        resolved_rollback = when_not_none(rollback, RollbackPolicy.from_val)
        drift_root = cli_ctx.get_drift_root()
        execute_deploy(
            drift_root,
            pkgs,
            force=force,
            adhoc=adhoc,
            gc=gc,
            json_mode=cli_ctx.json_mode,
            no_hooks=no_hooks,
            reinstall=reinstall,
            no_deps=no_deps,
            no_cache=no_cache,
            rollback=resolved_rollback,
        )


def handle_plan(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    force: bool = False,
    adhoc: bool = False,
    gc: bool = False,
    reinstall: bool = False,
    no_hooks: bool = False,
    with_hooks: bool = False,
    no_deps: bool = False,
    no_cache: bool = False,
    show_all: bool = False,
    command_name: str = "plan",
) -> None:
    """Simulates deployment planning and previews actions without modifying system state."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        if no_hooks and with_hooks:
            raise ValueError("Cannot specify both --no-hooks and --with-hooks.")
        flags = HookExecFlags(streaming=not cli_ctx.json_mode, no_cache=no_cache)
        options = DeployOptions(
            force=force,
            adhoc=adhoc,
            gc=gc,
            reinstall=reinstall,
            no_deps=no_deps,
            no_hooks=no_hooks,
            with_hooks=with_hooks,
            no_cache=no_cache,
            dry_run=True,
            show_all=show_all,
            verbose=cli_ctx.verbose,
            flags=flags,
        )
        drift_root = cli_ctx.get_drift_root()
        execute_plan(
            drift_root=drift_root,
            packages=pkgs,
            options=options,
            json_mode=cli_ctx.json_mode,
            verbose=cli_ctx.verbose,
            command_name=command_name,
        )


def handle_health(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    timeout: Optional[float] = None,
    from_tier: str = "install",
) -> None:
    """Run runtime health check probes on packages."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        if timeout is not None:
            from ..utils.config_utils import parse_hook_timeout
            parse_hook_timeout(timeout, "CLI --timeout")
        resolved_tier = PackageTier.from_str(from_tier)
        drift_root = cli_ctx.get_drift_root()
        execute_health(drift_root, pkgs, json_mode=cli_ctx.json_mode, verbose=cli_ctx.verbose, timeout=timeout, from_tier=resolved_tier)


def handle_uninstall(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    force: bool = False,
    adhoc: bool = False,
    dry_run: bool = False,
    detach: bool = False,
    no_hooks: bool = False,
    no_deps: bool = False,
    keep_modified: bool = False,
    remove_modified: bool = False,
) -> None:
    """Uninstall a package from the system and restore any backups."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_uninstall(
            drift_root,
            pkgs,
            force=force,
            adhoc=adhoc,
            dry_run=dry_run,
            detach=detach,
            json_mode=cli_ctx.json_mode,
            no_hooks=no_hooks,
            no_deps=no_deps,
            keep_modified=keep_modified,
            remove_modified=remove_modified,
            verbose=cli_ctx.verbose,
        )


def handle_rollback(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    force: bool = False,
    no_hooks: bool = False
) -> None:
    """Rollback failed deployments and restore systems to the last committed clean state."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_rollback(drift_root, pkgs, force=force, json_mode=cli_ctx.json_mode, no_hooks=no_hooks)


def handle_status(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    list_only: bool = False
) -> None:
    """Audit and aggregate configuration status across active packages."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_status(drift_root, pkgs, list_only=list_only, json_mode=cli_ctx.json_mode)


def handle_diff(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    template: bool = False,
    system: bool = False,
    side_by_side: bool = False,
    stat: bool = False
) -> None:
    """Visualize changes between configuration layers (Default: Pending Delta / Diff Δ)."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        diff_type = WorkspaceDiffType.PENDING
        if template:
            diff_type = WorkspaceDiffType.TEMPLATE
        elif system:
            diff_type = WorkspaceDiffType.SYSTEM
        execute_diff(drift_root, pkgs, diff_type=diff_type, side_by_side=side_by_side, stat=stat, json_mode=cli_ctx.json_mode)


def handle_gc(
    ctx: Any,
    dry_run: bool = False,
    force: bool = False,
    keep_modified: bool = False,
    remove_modified: bool = False,
    no_deps: bool = False,
    no_hooks: bool = False,
) -> None:
    """Identify and uninstall orphan packages (present in state but disabled in config)."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_gc(
            drift_root,
            dry_run=dry_run,
            force=force,
            keep_modified=keep_modified,
            remove_modified=remove_modified,
            no_deps=no_deps,
            json_mode=cli_ctx.json_mode,
            no_hooks=no_hooks,
            verbose=cli_ctx.verbose,
        )


def handle_repair(
    ctx: Any,
    dry_run: bool = False
) -> None:
    """Repair missing, damaged, or partially-initialized components in the drift workspace."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_repair(drift_root, dry_run=dry_run, json_mode=cli_ctx.json_mode)


def handle_help(
    ctx: Optional[Any] = None,
    topic: Optional[str] = None,
    raw: bool = False,
    list_topics: bool = False,
) -> None:
    """Show overall model of drift and its detailed manual pages."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=False, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        execute_help(topic, raw=raw, list_topics=list_topics)


def handle_complete(
    ctx: Optional[Any] = None,
    shell: Optional[str] = None,
    install: bool = False
) -> None:
    """Generate or install interactive shell tab-completion scripts for bash, zsh, fish, or nu."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        execute_complete(shell=shell, install=install, json_mode=cli_ctx.json_mode)


def _format_render_summary(res: RenderResult) -> Tuple[str, str]:
    """Formats Rich and plain-text render summaries listing rendered and skipped package names."""
    if not res.packages:
        return (
            "[bold blue]ℹ️[/bold blue]  No enabled packages to render.",
            "ℹ️  No enabled packages to render.",
        )
    rendered_pkgs, skipped_pkgs = partition(lambda p: p.is_success, res.packages)
    rendered_names: Tuple[str, ...] = tuple(map(lambda p: p.package, rendered_pkgs))
    skipped_names: Tuple[str, ...] = tuple(map(lambda p: p.package, skipped_pkgs))

    skip_plain = branch(
        bool(skipped_names),
        lambda: f" (skipped {len(skipped_names)}: {', '.join(skipped_names)})",
        lambda: "",
    )
    skip_rich = branch(
        bool(skipped_names),
        lambda: f" [dim](skipped {len(skipped_names)}: {', '.join(skipped_names)})[/dim]",
        lambda: "",
    )
    if not rendered_names:
        return (
            f"[bold blue]ℹ️[/bold blue]  No packages rendered{skip_rich}.",
            f"ℹ️  No packages rendered{skip_plain}.",
        )
    rendered_list = ", ".join(rendered_names)
    return (
        f"[bold yellow]✨[/bold yellow] [bold green]Successfully rendered {len(rendered_names)} package(s): {rendered_list}[/bold green]{skip_rich}",
        f"✨ Successfully rendered {len(rendered_names)} package(s): {rendered_list}{skip_plain}",
    )


def _format_reverse_sync_summary(res: ReverseSyncResult) -> Tuple[str, str]:
    """Formats Rich and plain-text reverse-sync summaries listing synced, skipped, and failed package names."""
    if not res.packages:
        return (
            "[bold blue]ℹ️[/bold blue]  No enabled installed packages to reverse-sync.",
            "ℹ️  No enabled installed packages to reverse-sync.",
        )
    synced_pkgs, non_ok_pkgs = partition(lambda p: p.status == "SUCCESS", res.packages)
    skipped_pkgs, failed_pkgs = partition(lambda p: p.status == "SKIPPED", non_ok_pkgs)
    synced_names: Tuple[str, ...] = tuple(map(lambda p: p.package, synced_pkgs))
    skipped_names: Tuple[str, ...] = tuple(map(lambda p: p.package, skipped_pkgs))
    failed_names: Tuple[str, ...] = tuple(map(lambda p: p.package, failed_pkgs))

    detail_parts: Tuple[str, ...] = tuple(
        filter(
            None,
            (
                branch(
                    bool(skipped_names),
                    lambda: f"skipped {len(skipped_names)}: {', '.join(skipped_names)}",
                    lambda: None,
                ),
                branch(
                    bool(failed_names),
                    lambda: f"failed {len(failed_names)}: {', '.join(failed_names)}",
                    lambda: None,
                ),
            ),
        )
    )
    detail_plain = branch(bool(detail_parts), lambda: f" ({'; '.join(detail_parts)})", lambda: "")
    detail_rich = branch(bool(detail_parts), lambda: f" [dim]({'; '.join(detail_parts)})[/dim]", lambda: "")

    if not synced_names:
        return (
            f"[bold blue]ℹ️[/bold blue]  No packages reverse-synced{detail_rich}.",
            f"ℹ️  No packages reverse-synced{detail_plain}.",
        )
    synced_list = ", ".join(synced_names)
    return (
        f"[bold yellow]✨[/bold yellow] [bold green]Successfully reverse-synced {len(synced_names)} package(s): {synced_list}[/bold green]{detail_rich}",
        f"✨ Successfully reverse-synced {len(synced_names)} package(s): {synced_list}{detail_plain}",
    )


def handle_reverse_sync(
    ctx: Any,
    packages: Optional[Sequence[str]] = None
) -> None:
    """(Low-Level) Synchronize changes from host system back to install/ state database."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        res = execute_reverse_sync(drift_root, pkgs, json_mode=cli_ctx.json_mode)
        if not cli_ctx.json_mode and isinstance(res, ReverseSyncResult):
            cli_ctx.print_message(*_format_reverse_sync_summary(res))


def handle_render(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    no_hooks: bool = False,
    no_cache: bool = False,
    dry_run: bool = False,
    with_hooks: bool = False,
) -> None:
    """(Low-Level) Render templates of a package or all enabled packages."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        if no_hooks and with_hooks:
            raise ValueError("Cannot specify both --no-hooks and --with-hooks.")
        drift_root = cli_ctx.get_drift_root()
        res = execute_render(
            drift_root,
            pkgs,
            json_mode=cli_ctx.json_mode,
            no_hooks=no_hooks,
            no_cache=no_cache,
            dry_run=dry_run,
            with_hooks=with_hooks,
            verbose=cli_ctx.verbose,
        )
        if not cli_ctx.json_mode and not dry_run and isinstance(res, RenderResult):
            cli_ctx.print_message(*_format_render_summary(res))


def handle_render_commit(
    ctx: Any,
    message: str = "",
    packages: Optional[Sequence[str]] = None
) -> None:
    """(Low-Level) Stage and commit compiled render sandbox changes."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_render_commit(drift_root, message, pkgs, json_mode=cli_ctx.json_mode)


def handle_stage(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    force: bool = False,
    no_deps: bool = False,
    dry_run: bool = False,
    no_hooks: bool = False,
) -> None:
    """(Low-Level) Stage compiled sandbox templates from render/ to install/ state database."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_stage(
            drift_root,
            pkgs,
            force=force,
            json_mode=cli_ctx.json_mode,
            no_deps=no_deps,
            dry_run=dry_run,
            no_hooks=no_hooks,
            verbose=cli_ctx.verbose,
        )


def handle_apply(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    force: bool = False,
    reinstall: bool = False,
    no_hooks: bool = False,
    no_deps: bool = False,
    dry_run: bool = False,
    rollback: Optional[str] = None,
) -> None:
    """(Low-Level) Apply configurations from state database to active host system."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        resolved_rollback = when_not_none(rollback, RollbackPolicy.from_val)
        drift_root = cli_ctx.get_drift_root()
        execute_apply(
            drift_root,
            pkgs,
            force=force,
            reinstall=reinstall,
            json_mode=cli_ctx.json_mode,
            no_hooks=no_hooks,
            no_deps=no_deps,
            dry_run=dry_run,
            verbose=cli_ctx.verbose,
            rollback=resolved_rollback,
        )


def handle_install_commit(
    ctx: Any,
    message: str = "",
    packages: Optional[Sequence[str]] = None
) -> None:
    """(Low-Level) Stage and commit install state directory changes."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        drift_root = cli_ctx.get_drift_root()
        execute_install_commit(drift_root, message, pkgs, json_mode=cli_ctx.json_mode)


def handle_hook(
    ctx: Any,
    package: str,
    hook_name: str,
    from_tier: Optional[str] = None
) -> None:
    """(Low-Level) Trigger a specific lifecycle or custom hook script for a single package."""
    cli_ctx = _extract_cli_context(ctx)
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        resolved_tier = when_not_none(from_tier, PackageTier.from_str)
        drift_root = cli_ctx.get_drift_root()
        execute_hook(drift_root, package, hook_name, json_mode=cli_ctx.json_mode, from_tier=resolved_tier)


def handle_install(
    ctx: Any,
    packages: Optional[Sequence[str]] = None,
    force: bool = False,
    dry_run: bool = False,
) -> None:
    """(Didactic Stub) Intercepts 'drift install' and provides guidance."""
    cli_ctx = _extract_cli_context(ctx)
    pkgs = packages or ()
    with cli_error_boundary(json_mode=cli_ctx.json_mode, use_rich=cli_ctx.use_rich, raw_errors=cli_ctx.raw_errors):
        execute_install_stub(packages=pkgs, json_mode=cli_ctx.json_mode)


CLI_HANDLERS: Dict[str, Callable[..., Any]] = {
    "clone": handle_clone,
    "init": handle_init,
    "new": handle_new,
    "add": handle_add,
    "enable": handle_enable,
    "disable": handle_disable,
    "adopt": handle_adopt,
    "plan": handle_plan,
    "deploy": handle_deploy,
    "health": handle_health,
    "uninstall": handle_uninstall,
    "rollback": handle_rollback,
    "status": handle_status,
    "diff": handle_diff,
    "gc": handle_gc,
    "repair": handle_repair,
    "help": handle_help,
    "complete": handle_complete,
    "reverse-sync": handle_reverse_sync,
    "render": handle_render,
    "render-commit": handle_render_commit,
    "stage": handle_stage,
    "apply": handle_apply,
    "install-commit": handle_install_commit,
    "hook": handle_hook,
    "install": handle_install,
}
