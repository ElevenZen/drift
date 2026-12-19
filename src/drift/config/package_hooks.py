"""Package lifecycle and custom hooks registry, pre-flight inspection, and trigger facade.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Ingestion, Alignment & Sandboxing (PackageHooks.from_dict / create / render_sandbox)
       ├─ Delegates raw TOML [hooks] validation, platform override resolution, and
       │    single-pass tokenization to compile_hook_specs_from_dict (hook_table_parser.py).
       ├─ Aligns HookSpecs to (ctx, tier), wraps specs in MappingProxyType, and
       │    validates registry alignment in __post_init__ via PackageHooks.validate().
       └─ render_sandbox(): context manager redirecting ctx.render_dir to an ephemeral
            temp directory with a fresh RenderCache during dry-run compilation.

    2. Pre-Flight Inspection (check_missing_hooks)
       ├─ INTERNAL_SCRIPT: always verifies existence in drift_hooks/ (SOURCE) or
       │    .drift/hooks/ (RENDER/INSTALL).
       ├─ EXTERNAL_SCRIPT: when spec.preflight_check is True, rejects `post_uninstall`
       │    scripts referencing this package's own payload
       │    (_check_is_external_script_in_package_payload), and otherwise verifies
       │    host file existence or payload delivery
       │    (_check_is_external_script_satisfied_by_payload when will_install_payload=True).
       └─ SYSTEM_BINARY: when spec.preflight_check is True, verifies binary on
            effective PATH via shutil.which.

    3. Execution Dispatch (trigger / trigger_*)
       ├─ trigger(..., tier=PackageTier.SOURCE) / trigger_probe / trigger_prepare_source
       │    -> routes through execute_source_hook_spec for on-the-fly template
       │    compilation into the render sandbox.
       └─ trigger(..., tier=RENDER|INSTALL) / trigger_post_render /
            trigger_{pre,post}_{install,update,uninstall}
            -> delegates directly to execute_hook_spec (which builds explicit
            subprocess `env=` dicts from `spec.ctx.env_resolve.impact` when load_envs=True).

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Pre-Flight Payload & Command Inspection Helpers
        _check_rendered_payload_contains, _check_source_payload_contains,
        _check_hook_runs_while_payload_installed,
        _check_is_external_script_in_package_payload,
        _check_is_external_script_satisfied_by_payload,
        _check_single_command_missing, _collect_registry_entry_errors

    Layer 2: PackageHooks Registry & Trigger Facade
        PackageHooks
            - create(), from_dict(), validate(), with_context(), render_sandbox()
            - get(), lifecycle accessors, lifecycle_specs, custom_specs, internal_commands
            - trigger(), trigger_probe(), trigger_prepare_source(), trigger_post_render(),
              trigger_{pre,post}_{install,update,uninstall}()
            - check_missing_hooks()
===============================================================================
"""

from __future__ import annotations

from contextlib import contextmanager
import dataclasses
from dataclasses import dataclass, field
from itertools import chain, starmap
from pathlib import Path
import shutil
import tempfile
from types import MappingProxyType
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TYPE_CHECKING,
)

from ..core.constants import PackageTier
from ..core.exceptions import ConfigError
from ..core.mixins import AlwaysTruthy
from ..models import HookResult
from ..utils.config_utils import check_field_types
from ..utils.func_utils import branch, choose, star_filter, when_none
from ..utils.path_utils import decode_dot_prefix, is_relative_to
from .hook_models import HookCommand, HookCommandKind, HookSpec
from .hook_table_parser import compile_hook_specs_from_dict
from .package_context import PackageContext

if TYPE_CHECKING:
    from ..hooks.lifecycle_hooks import HookExecFlags
    from ..render.render_cache import RenderCache

__all__ = [
    "HookCommandKind",
    "HookCommand",
    "HookSpec",
    "PackageHooks",
]

# Hooks that run while the package payload is present at target_dir (custom hooks with default_tier == INSTALL are also included).
# `post_uninstall` is intentionally excluded: the payload has already been removed when it runs.
_PAYLOAD_PRESENT_HOOK_NAMES: FrozenSet[str] = frozenset({
    "post_install",
    "post_update",
    "pre_uninstall",
    "health",
})


# =============================================================================
# Layer 2: Pre-Flight Payload & Command Inspection Helpers
# =============================================================================

def _check_rendered_payload_contains(payload_dir: Path, payload_rel: Path) -> bool:
    """Checks a rendered payload tier (`render/<pkg>` or `install/<pkg>`) for a `dot-`-encoded payload file."""
    return (payload_dir / payload_rel).is_file()


def _check_source_payload_contains(ctx: PackageContext, payload_rel: Path) -> bool:
    """Checks the source payload, where a delivered file may still be an unrendered template (e.g. `foo.tmpl`)."""
    return ctx.render_engines.find_source_file_for_rendered_names(
        ctx.source_payload_dir / payload_rel.parent,
        [payload_rel.name],
    ) is not None


def _check_hook_runs_while_payload_installed(spec: HookSpec) -> bool:
    """Returns True when `spec` executes at a lifecycle stage where the package payload is live on `target_dir`.

    Lifecycle timeline relative to payload delivery on `target_dir`:
    - Before payload delivery (`probe`, `prepare_source`, `post_render`, `pre_install`, and newly added files in `pre_update`):
      payload files have not been linked/copied to `target_dir` yet -> `False`.
    - While payload is live (`post_install`, `post_update`, `pre_uninstall`, `health`, and `INSTALL`-tier custom hooks):
      payload files are present on `target_dir` -> `True`.
    - After payload removal (`post_uninstall`): payload files have already been deleted from `target_dir` -> `False`.
    """
    return (
        spec.hook_name in _PAYLOAD_PRESENT_HOOK_NAMES
        or (spec.is_custom and spec.default_tier == PackageTier.INSTALL)
    )


def _check_is_external_script_in_package_payload(
    ext_path: Path,
    spec: HookSpec,
) -> bool:
    """Checks whether `ext_path` maps to a payload file inside `spec.ctx.target_dir` owned by this package."""
    if not is_relative_to(ext_path, spec.ctx.target_dir):
        return False
    rel_to_target = ext_path.relative_to(spec.ctx.target_dir)
    if rel_to_target == Path("."):
        return False

    # All tiers (src/, render/, install/) store hidden files with the `dot-` prefix; only delivery
    # (install/ -> target_dir) translates `dot-x` back to `.x`. So `.config/x` lives at `dot-config/x`.
    payload_rel = decode_dot_prefix(rel_to_target)
    return branch(
        spec.tier == PackageTier.SOURCE,
        lambda: _check_source_payload_contains(spec.ctx, payload_rel),
        lambda: _check_rendered_payload_contains(spec.pkg_tier_dir, payload_rel),
    )


def _check_is_external_script_satisfied_by_payload(
    ext_path: Path,
    spec: HookSpec,
    will_install_payload: bool,
) -> bool:
    """Checks whether an EXTERNAL_SCRIPT under target_dir will be delivered by this package's payload.

    Requires two orthogonal conditions:
    1. Workflow intent (`will_install_payload`): the caller is staging/installing payload onto `target_dir` (`enable_install=True`).
    2. Hook timeline (`_check_hook_runs_while_payload_installed`): `spec` runs *after* payload delivery and *before* payload removal.
    """
    return (
        will_install_payload
        and _check_hook_runs_while_payload_installed(spec)
        and _check_is_external_script_in_package_payload(ext_path, spec)
    )


def _check_single_command_missing(
    cmd: HookCommand,
    spec: HookSpec,
    effective_path: Optional[str],
    will_install_payload: bool = False,
) -> Optional[Tuple[str, Path, str]]:
    """Inspects a single HookCommand in `spec.tier` and returns `(hook_name, path_or_exe, reason)` if missing/invalid."""
    hook_name = spec.hook_name
    pkg_name = spec.ctx.package_name
    hook_label = choose(spec.is_custom, "Custom hook", "Lifecycle hook")

    # Case 1: INTERNAL_SCRIPT (always checked regardless of spec.preflight_check)
    if cmd.kind == HookCommandKind.INTERNAL_SCRIPT:
        hook_path = cmd.script_path
        if hook_path is None:
            raise ConfigError(
                f"{hook_label} '{hook_name}' internal command in package '{pkg_name}' is missing script_path."
            )
        if not hook_path.exists():
            return (
                hook_name,
                hook_path,
                f"{hook_label} file specified for '{hook_name}' in package '{pkg_name}' does not exist: '{hook_path.as_posix()}'",
            )
        if not hook_path.is_file():
            return (
                hook_name,
                hook_path,
                f"{hook_label} path specified for '{hook_name}' in package '{pkg_name}' is not a regular file: '{hook_path.as_posix()}'",
            )
        return None

    # Case 2: EXTERNAL_SCRIPT (checked when spec.preflight_check is True)
    if cmd.kind == HookCommandKind.EXTERNAL_SCRIPT:
        if not spec.preflight_check:
            return None
        ext_path = cmd.external_path
        if ext_path is None:
            raise ConfigError(
                f"{hook_label} '{hook_name}' external command in package '{pkg_name}' is missing external_path."
            )
        if (
            not spec.is_custom
            and hook_name == "post_uninstall"
            and _check_is_external_script_in_package_payload(ext_path, spec)
        ):
            return (
                hook_name,
                ext_path,
                f"{hook_label} '{hook_name}' in package '{pkg_name}' references external file '{ext_path.as_posix()}', "
                "which is part of the package's own deployed payload and is deleted before 'post_uninstall' runs. "
                "(Hint: Move the script into 'drift_hooks/' or use 'pre_uninstall'.)",
            )
        if ext_path.exists():
            if not ext_path.is_file():
                return (
                    hook_name,
                    ext_path,
                    f"{hook_label} path specified for '{hook_name}' in package '{pkg_name}' is not a regular file: '{ext_path.as_posix()}'",
                )
            return None
        if _check_is_external_script_satisfied_by_payload(
            ext_path,
            spec,
            will_install_payload=will_install_payload,
        ):
            return None
        return (
            hook_name,
            ext_path,
            f"{hook_label} '{hook_name}' in package '{pkg_name}' references external file '{ext_path.as_posix()}' "
            "which does not exist. (Hint: If this file is generated dynamically by another hook, wrap the logic "
            "in a 'drift_hooks/' script or set 'preflight_check = false' under [hooks].)",
        )

    # Case 3: SYSTEM_BINARY (checked when spec.preflight_check is True)
    if cmd.kind != HookCommandKind.SYSTEM_BINARY:
        raise ConfigError(f"Unsupported HookCommandKind: {cmd.kind!r}")
    if not spec.preflight_check:
        return None
    bin_name = cmd.binary_name
    if bin_name is None:
        raise ConfigError(
            f"{hook_label} '{hook_name}' binary command in package '{pkg_name}' is missing binary_name."
        )
    if shutil.which(bin_name, path=effective_path) is None:
        return (
            hook_name,
            Path(bin_name),
            f"{hook_label} '{hook_name}' in package '{pkg_name}' requires command '{bin_name}' on PATH, "
            f"but it was not found. (Hint: Install '{bin_name}', declare it in [package.requirements] "
            f"binary = [\"{bin_name}\"], or set 'preflight_check = false' under [hooks] if it is installed dynamically.)",
        )
    return None


def _collect_registry_entry_errors(
    pkg_name: str,
    hook_name: Any,
    spec: Any,
    expected_ctx: PackageContext,
    expected_tier: PackageTier,
) -> Tuple[str, ...]:
    """Collects registry-level structural and `(ctx, tier)` alignment errors for one `PackageHooks.specs` entry."""
    if not isinstance(hook_name, str) or not hook_name:
        return (f"Hook key {hook_name!r} must be a non-empty string for package '{pkg_name}'.",)
    if not isinstance(spec, HookSpec):
        return (f"Hook '{hook_name}' must be a HookSpec for package '{pkg_name}'.",)

    name_mismatch_err = branch(
        spec.hook_name != hook_name,
        lambda: f"HookSpec hook_name {spec.hook_name!r} does not match registry key '{hook_name}' for package '{pkg_name}'.",
        lambda: None,
    )
    ctx_err = choose(
        spec.ctx != expected_ctx,
        f"Hook '{hook_name}' ctx must match PackageHooks.ctx for package '{pkg_name}'.",
        None,
    )
    tier_err = branch(
        spec.tier != expected_tier,
        lambda: (
            f"Hook '{hook_name}' tier '{spec.tier.value}' must match PackageHooks.tier "
            f"'{expected_tier.value}' for package '{pkg_name}'."
        ),
        lambda: None,
    )
    cmd_tier_errs = filter(None, map(
            lambda cmd: branch(
                cmd.tier != expected_tier,
                lambda: (
                    f"Hook '{hook_name}' command tier '{cmd.tier.value}' must match PackageHooks.tier "
                    f"'{expected_tier.value}' for package '{pkg_name}'."
                ),
                lambda: None,
            ),
            spec.commands,
        ))
    return tuple(filter(None, chain((name_mismatch_err, ctx_err, tier_err), cmd_tier_errs)))


# =============================================================================
# Layer 3: PackageHooks Registry & Trigger Facade
# =============================================================================

@dataclass(frozen=True)
class PackageHooks(AlwaysTruthy):
    """Encapsulates lifecycle and custom hook specifications for a package.

    Validated on construction (`__post_init__`), so every instance holds a read-only `MappingProxyType` `specs`.
    """

    ctx: PackageContext = field(repr=False)
    specs: Mapping[str, HookSpec] = field(default_factory=lambda: MappingProxyType({}))
    tier: PackageTier = PackageTier.SOURCE
    host_os_mismatch_reason: Optional[str] = None

    def __post_init__(self) -> None:
        self.validate()

    @classmethod
    def create(
        cls,
        ctx: PackageContext,
        specs: Mapping[str, HookSpec] = MappingProxyType({}),
        tier: PackageTier = PackageTier.SOURCE,
        host_os_mismatch_reason: Optional[str] = None,
    ) -> "PackageHooks":
        """Aligns rebindable HookSpecs to `(ctx, tier)`, wraps `specs` in `MappingProxyType`, and constructs `PackageHooks`."""
        if not isinstance(specs, Mapping):
            pkg_name = getattr(ctx, "package_name", "<unknown>")
            raise ConfigError(f"specs must be a dictionary for package '{pkg_name}'.")

        can_rebind = isinstance(ctx, PackageContext) and isinstance(tier, PackageTier)
        aligned_specs: Mapping[str, HookSpec] = MappingProxyType(
            dict(
                starmap(
                    lambda k, spec: (
                        k,
                        branch(
                            can_rebind and isinstance(spec, HookSpec),
                            lambda: spec.with_context(ctx, tier=tier),
                            lambda: spec,
                        ),
                    ),
                    specs.items(),
                )
            )
        )
        return cls(
            ctx=ctx,
            specs=aligned_specs,
            tier=tier,
            host_os_mismatch_reason=host_os_mismatch_reason,
        )

    def with_context(self, new_ctx: PackageContext, tier: Optional[PackageTier] = None) -> "PackageHooks":
        """Returns a cloned PackageHooks instance rebound to new_ctx across all specs (or self when unchanged)."""
        target_tier = when_none(tier, self.tier)
        if new_ctx == self.ctx and target_tier == self.tier:
            return self
        return dataclasses.replace(
            self,
            specs=MappingProxyType(
                dict(
                    starmap(
                        lambda k, spec: (k, spec.with_context(new_ctx, tier=target_tier)),
                        self.specs.items(),
                    )
                )
            ),
            tier=target_tier,
            ctx=new_ctx,
        )

    @contextmanager
    def render_sandbox(
        self,
        enabled: bool = True,
        render_cache: Optional["RenderCache"] = None,
    ) -> Iterator[Tuple["PackageHooks", "RenderCache"]]:
        """Yields `(hooks, render_cache)`, redirecting `ctx.render_dir` to an ephemeral temp directory when `enabled=True`."""
        from ..render.render_cache import RenderCache
        if not enabled:
            yield self, when_none(render_cache, RenderCache)
            return
        with tempfile.TemporaryDirectory(prefix=f"drift_{self.package_name}_dry_") as tmp_dir:
            sandbox_dir = Path(tmp_dir).resolve() / self.package_name
            yield self.with_context(self.ctx.with_render_dir(sandbox_dir)), RenderCache()

    def get(self, hook_name: str) -> Optional[HookSpec]:
        """Returns the HookSpec for a lifecycle or custom hook, or None if not configured.

        Custom hooks are only reachable here: their names are arbitrary user strings that could
        shadow real members (`get`, `ctx`, `trigger`, ...) if exposed as attributes.
        """
        return self.specs.get(hook_name)

    # -------------------------------------------------------------------------
    # Typed lifecycle hook accessors (one per LIFECYCLE_HOOK_NAMES entry)
    # -------------------------------------------------------------------------

    @property
    def probe(self) -> Optional[HookSpec]:
        return self.specs.get("probe")

    @property
    def prepare_source(self) -> Optional[HookSpec]:
        return self.specs.get("prepare_source")

    @property
    def post_render(self) -> Optional[HookSpec]:
        return self.specs.get("post_render")

    @property
    def pre_install(self) -> Optional[HookSpec]:
        return self.specs.get("pre_install")

    @property
    def post_install(self) -> Optional[HookSpec]:
        return self.specs.get("post_install")

    @property
    def pre_update(self) -> Optional[HookSpec]:
        return self.specs.get("pre_update")

    @property
    def post_update(self) -> Optional[HookSpec]:
        return self.specs.get("post_update")

    @property
    def pre_uninstall(self) -> Optional[HookSpec]:
        return self.specs.get("pre_uninstall")

    @property
    def post_uninstall(self) -> Optional[HookSpec]:
        return self.specs.get("post_uninstall")

    @property
    def health(self) -> Optional[HookSpec]:
        return self.specs.get("health")

    @property
    def package_name(self) -> str:
        return self.ctx.package_name

    @property
    def pkg_tier_dir(self) -> Path:
        return self.ctx.tier_dir(self.tier)

    @property
    def lifecycle_specs(self) -> Dict[str, HookSpec]:
        """Returns all configured built-in lifecycle hooks."""
        return dict(star_filter(lambda _k, spec: not spec.is_custom, self.specs.items()))

    @property
    def custom_specs(self) -> Dict[str, HookSpec]:
        """Returns all configured user-defined `[hooks.custom]` presets."""
        return dict(star_filter(lambda _k, spec: spec.is_custom, self.specs.items()))

    @property
    def internal_commands(self) -> Tuple[HookCommand, ...]:
        """Returns all INTERNAL_SCRIPT HookCommands across both lifecycle and custom hooks."""
        return tuple(
            chain.from_iterable(
                map(lambda spec: spec.internal_commands, self.specs.values())
            )
        )

    def validate(self) -> None:
        """Validates canonical PackageHooks registry invariants:
        - `ctx` must be a `PackageContext`, `tier` a `PackageTier`, and `specs` an immutable `MappingProxyType`.
        - `host_os_mismatch_reason` must be `None` or a non-empty `str`; when set, `specs` must be empty
          (OS-incompatible hooks are never bound for host execution).
        - Every registry entry must be a self-validated `HookSpec` keyed by `spec.hook_name`, with `spec.ctx == self.ctx`,
          `spec.tier == self.tier`, and every `HookCommand.tier == self.tier`.
        Collects all independent violations and raises ConfigError.
        """
        ctx_ok = isinstance(self.ctx, PackageContext)
        pkg_name = branch(ctx_ok, lambda: self.ctx.package_name, lambda: "<unknown>")
        mismatch_reason_err = choose(
            self.host_os_mismatch_reason is not None
            and (not isinstance(self.host_os_mismatch_reason, str) or not self.host_os_mismatch_reason.strip()),
            f"host_os_mismatch_reason must be None or a non-empty string for package '{pkg_name}'.",
            None,
        )
        mismatch_specs_err = choose(
            self.host_os_mismatch_reason is not None
            and isinstance(self.specs, MappingProxyType)
            and bool(self.specs),
            f"OS-incompatible PackageHooks cannot hold bound specs for package '{pkg_name}'.",
            None,
        )
        base_errs = (
            *check_field_types(self, (("ctx", PackageContext),)),
            *check_field_types(self, (("tier", PackageTier),), context=f"for package '{pkg_name}'"),
            choose(
                not isinstance(self.specs, MappingProxyType),
                f"specs must be an immutable MappingProxyType for package '{pkg_name}'.",
                None,
            ),
            mismatch_reason_err,
            mismatch_specs_err,
        )
        entry_errs: Tuple[str, ...] = branch(
            isinstance(self.specs, MappingProxyType) and ctx_ok and isinstance(self.tier, PackageTier),
            lambda: tuple(
                chain.from_iterable(
                    starmap(
                        lambda hook_name, spec: _collect_registry_entry_errors(
                            pkg_name,
                            hook_name,
                            spec,
                            self.ctx,
                            self.tier,
                        ),
                        self.specs.items(),
                    )
                )
            ),
            lambda: (),
        )
        errors = tuple(filter(None, (*base_errs, *entry_errs)))
        if errors:
            raise ConfigError("\n".join(errors))

    def _assert_host_os_compatible(self, operation: str) -> None:
        """Raises ConfigError if these hooks belong to an OS-incompatible package."""
        if self.host_os_mismatch_reason is not None:
            raise ConfigError(
                f"Cannot {operation} for package '{self.package_name}': {self.host_os_mismatch_reason}.",
                packages=[self.package_name],
            )

    @classmethod
    def from_dict(
        cls,
        data: Dict[str, Any],
        ctx: PackageContext,
        tier: PackageTier = PackageTier.SOURCE,
        default_timeout: Optional[float] = None,
        host_os_mismatch_reason: Optional[str] = None,
    ) -> "PackageHooks":
        """Parses, validates, and resolves a tier-bound PackageHooks instance from a `[hooks]` dictionary."""
        if not isinstance(ctx, PackageContext):
            raise ConfigError(f"ctx must be a PackageContext instance, got {type(ctx).__name__}.")
        pkg_name = ctx.package_name
        if not isinstance(tier, PackageTier):
            raise ConfigError(f"tier must be a PackageTier instance for package '{pkg_name}', got {type(tier).__name__}.")
        if not isinstance(data, dict):
            raise ConfigError(f"[hooks] must be a TOML table for package '{pkg_name}'.")

        return cls.create(
            ctx=ctx,
            specs=compile_hook_specs_from_dict(
                data,
                ctx=ctx,
                tier=tier,
                default_timeout=default_timeout,
                bind_host_commands=(host_os_mismatch_reason is None),
            ),
            tier=tier,
            host_os_mismatch_reason=host_os_mismatch_reason,
        )

    # -------------------------------------------------------------------------
    # Execution Triggers
    # -------------------------------------------------------------------------

    def trigger(
        self,
        hook_name: str,
        cwd: Optional[Path] = None,
        flags: Optional["HookExecFlags"] = None,
        tier: Optional[PackageTier] = None,
        render_cache: Optional["RenderCache"] = None,
    ) -> HookResult:
        """Executes a configured lifecycle or custom hook in the target tier (defaulting to `self.tier`).

        When `eff_tier == PackageTier.SOURCE`, automatically compiles internal source hook templates
        into the render sandbox via `execute_source_hook_spec` before executing.
        """
        eff_tier = when_none(tier, self.tier)
        if not isinstance(eff_tier, PackageTier):
            raise ConfigError(f"tier must be a PackageTier instance, got {type(eff_tier).__name__}")
        self._assert_host_os_compatible(f"trigger hook '{hook_name}'")
        spec = self.get(hook_name)
        if spec is None:
            return HookResult.skipped(
                package=self.package_name,
                hook_name=hook_name,
                tier=eff_tier,
                package_tier_dir=self.ctx.tier_dir(eff_tier),
            )

        active_spec = spec.with_overrides(tier=eff_tier, cwd=cwd)
        if eff_tier == PackageTier.SOURCE:
            from ..hooks.lifecycle_hooks import execute_source_hook_spec
            return execute_source_hook_spec(
                hooks=self,
                spec=active_spec,
                render_cache=render_cache,
                flags=flags,
            )

        if eff_tier in (PackageTier.RENDER, PackageTier.INSTALL):
            from ..hooks.lifecycle_hooks import execute_hook_spec
            return execute_hook_spec(active_spec, flags=flags)

        raise ConfigError(f"Unsupported PackageTier: {eff_tier!r}")

    def trigger_probe(
        self,
        render_cache: Optional["RenderCache"] = None,
        flags: Optional["HookExecFlags"] = None,
    ) -> HookResult:
        """Executes the probe hook with template rendering into the render sandbox directory."""
        from ..hooks.lifecycle_hooks import HookExecFlags
        probe_flags = HookExecFlags.resolve(
            flags,
            override=HookExecFlags(raise_on_error=False),
        )
        return self.trigger(
            "probe",
            flags=probe_flags,
            tier=PackageTier.SOURCE,
            render_cache=render_cache,
        )

    def trigger_prepare_source(
        self,
        render_cache: Optional["RenderCache"] = None,
        flags: Optional["HookExecFlags"] = None,
    ) -> HookResult:
        """Triggers the prepare_source hook with workspace template rendering into the render sandbox directory."""
        return self.trigger(
            "prepare_source",
            flags=flags,
            tier=PackageTier.SOURCE,
            render_cache=render_cache,
        )

    def trigger_post_render(
        self,
        flags: Optional["HookExecFlags"] = None,
        cwd: Optional[Path] = None,
    ) -> HookResult:
        """Triggers the post_render hook inside the render directory."""
        return self.trigger("post_render", cwd=cwd, flags=flags, tier=PackageTier.RENDER)

    def trigger_pre_install(
        self,
        flags: Optional["HookExecFlags"] = None,
        cwd: Optional[Path] = None,
    ) -> HookResult:
        """Triggers the pre_install hook in the install directory."""
        return self.trigger("pre_install", cwd=cwd, flags=flags, tier=PackageTier.INSTALL)

    def trigger_post_install(
        self,
        flags: Optional["HookExecFlags"] = None,
        cwd: Optional[Path] = None,
    ) -> HookResult:
        """Triggers the post_install hook in the install directory."""
        return self.trigger("post_install", cwd=cwd, flags=flags, tier=PackageTier.INSTALL)

    def trigger_pre_update(
        self,
        flags: Optional["HookExecFlags"] = None,
        cwd: Optional[Path] = None,
    ) -> HookResult:
        """Triggers the pre_update hook in the install directory."""
        return self.trigger("pre_update", cwd=cwd, flags=flags, tier=PackageTier.INSTALL)

    def trigger_post_update(
        self,
        flags: Optional["HookExecFlags"] = None,
        cwd: Optional[Path] = None,
    ) -> HookResult:
        """Triggers the post_update hook in the install directory."""
        return self.trigger("post_update", cwd=cwd, flags=flags, tier=PackageTier.INSTALL)

    def trigger_pre_uninstall(
        self,
        flags: Optional["HookExecFlags"] = None,
        cwd: Optional[Path] = None,
    ) -> HookResult:
        """Triggers the pre_uninstall hook in the install directory."""
        return self.trigger("pre_uninstall", cwd=cwd, flags=flags, tier=PackageTier.INSTALL)

    def trigger_post_uninstall(
        self,
        flags: Optional["HookExecFlags"] = None,
        cwd: Optional[Path] = None,
    ) -> HookResult:
        """Triggers the post_uninstall hook in the install directory."""
        return self.trigger("post_uninstall", cwd=cwd, flags=flags, tier=PackageTier.INSTALL)

    # -------------------------------------------------------------------------
    # Pre-Flight Inspection
    # -------------------------------------------------------------------------

    def check_missing_hooks(
        self,
        hook_names: Sequence[str] = (),
        will_install_payload: bool = False,
    ) -> List[Tuple[str, Path, str]]:
        """Inspects configured hook commands in the active tier and returns `(hook_name, path_or_exe, reason)` tuples.

        Args:
            hook_names: Specific hook names to inspect. An empty sequence (default) inspects all configured hooks.
            will_install_payload: When True, external script paths under `target_dir` for payload-present hooks
                (`post_install`, `post_update`, `pre_uninstall`, `health`, and `INSTALL`-tier custom hooks)
                may be satisfied by files present in the package payload of the active tier.
        """
        from ..utils.env_utils import get_env_path_value
        self._assert_host_os_compatible("inspect hooks")
        effective_path = get_env_path_value(self.ctx.env_resolve.impact.full_env())

        target_specs: Sequence[HookSpec] = branch(
            bool(hook_names),
            lambda: tuple(map(self.specs.__getitem__, filter(self.specs.__contains__, hook_names))),
            lambda: tuple(self.specs.values()),
        )

        spec_cmd_pairs: Iterator[Tuple[HookSpec, HookCommand]] = chain.from_iterable(
            map(
                lambda spec: map(lambda cmd: (spec, cmd), spec.commands),
                target_specs,
            )
        )
        return list(
            filter(
                None,
                starmap(
                    lambda spec, cmd: _check_single_command_missing(
                        cmd=cmd,
                        spec=spec,
                        effective_path=effective_path,
                        will_install_payload=will_install_payload,
                    ),
                    spec_cmd_pairs,
                ),
            )
        )
