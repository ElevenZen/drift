---
name: domain-model-and-config-design
description: >-
  Use this skill when designing, refactoring, or auditing configuration models,
  context objects, layered overrides, hook schemas, or domain dataclasses in Drift
  (especially src/drift/config/, src/drift/models/, src/drift/hooks/, and
  src/drift/primitives/). Covers Partial Override vs Complete Config separation,
  Validate-on-Construction vs Normalization vs Ingestion separation, Acyclic Shared
  Context Objects, Discriminated Union Field Invariants, Cross-OS TOML Validation,
  Strict Numeric Validation, Identity-Preserving Immutable Rebinding, CLI-Boundary
  Enum Normalization, Sequence-Over-Mapping Public Boundaries, and Explicit Intent
  Flags with Fail-Fast Tier Loading.
---

# Domain Model, Context & Configuration Schema Design Guide

When creating, refactoring, or reviewing configuration schemas, context dataclasses, or domain models in Drift, enforce the following 10 structural patterns. These patterns eliminate circular back-pointers, partial/unvalidated domain states, redundant key-value mismatches, silent config drops, and cross-platform validation drift.

---

## Pattern 1: Separate Partial `Override` Models from Complete `Config` Models

Never weaken a complete domain model (`RenderEngineConfig`) with sentinel flags like `partial: bool = False` just to represent an incomplete override layer (`[render.<name>]` in `drift_package.toml`).

- **`<Domain>Override` (`RenderEngineOverride`)**: Represents an optional/partial overlay layer. Validates **format and type** of any field that *is* provided (e.g., valid suffix characters, valid command tokens, non-partially-anchored path) in `__post_init__`, while allowing omitted fields (`""`, `[]`, `None`) for field-level inheritance. Provides `.to_config() -> <Domain>Config` when promoting a standalone override into a brand-new complete config.
- **`<Domain>Config` (`RenderEngineConfig`)**: Represents a **100% complete, executable** configuration. Validates completeness invariants in `__post_init__` (non-empty `suffix`, non-empty `render_command`, required `input_file` when `%i` is referenced). Provides `.patch(override: <Domain>Override) -> <Domain>Config` accepting **only** `<Domain>Override`.
- **Registry Overlay (`RenderEngineRegistry.overlay`)**: Accepts `Sequence[<Domain>Override] = ()`, collects all invalid/duplicate override errors in a single pass, patches existing base entries via `.patch(override)`, and promotes new entries via `override.to_config()`.
- **Resolve `Package > Workspace` Defaults at Ingestion (Keep Tri-State Private)**: Merge workspace defaults that packages can override (`default_target_directory`, `default_install_method`, `[render.*]`, `[env.*]`, `[settings] hook_timeout`) eagerly inside `PackageConfig.from_dict(..., workspace_config=...)`. Confine tri-state semantics (`omitted` vs `explicitly disabled` vs `value`, e.g., `_PartialHookEntry.(timeout, has_timeout)`) to private parser structs so compiled public domain models (`PackageSectionConfig`, `HookSpec.timeout: Optional[float]`) stay clean, two-state, and self-contained without leaking `UNSET` sentinels or `has_*` flags. Reserve execution-time merging (`HookExecFlags`, `resolve_rollback_policy`) strictly for pure runtime switches that packages cannot override (`hook_inject_non_interactive_envs`, `hook_output_encoding`) or workspace/CLI policies with higher precedence than packages (`[settings] rollback`, CLI `health --timeout`).

---

## Pattern 2: Strict 3-Way Split — Factory Normalization (`create`) vs Pure Canonical Frozen Dataclass (`validate`) vs `from_dict()` Ingestion (Zero `object.__setattr__`)

Every configuration and context class (`SettingsConfig`, `SecretsConfig`, `WorkspaceSectionConfig`, `WorkspaceConfig`, `PackageSectionConfig`, `PackageDependencies`, `PackageRequirements`, `PackageContext`, `PackageHooks`, `PackageConfig`, `RenderEngineOverride`, `RenderEngineConfig`, `RenderEngineRegistry`) must validate itself on construction **without ever calling `object.__setattr__` or writing a manual `def __init__` on a `@dataclass(frozen=True)`**:

1. **Pure Canonical `@dataclass(frozen=True)` + `__post_init__ -> self.validate()`**:
   - Declare fields with their **exact canonical, deeply immutable types** (`Path`, `Tuple[..., ...]`, `MappingProxyType`, `InstallMethod`, `RollbackPolicy`, `PackageTier`).
   - Let `@dataclass(frozen=True)` generate `__init__` directly, and have `__post_init__` call **only** `self.validate()`.
   - **Never** use `field(init=False)` + `object.__setattr__` to cache derived values or perform eager filesystem `resolve()` I/O on construction — expose pure methods (`DeliveryInspectionContext.check_is_symlink_pointing_into_drift_root`) or `@functools.cached_property` (`EnvResolve.impact`) instead.
2. **Permissive Programmatic Factory (`@classmethod def create(...)`)**:
   - Coerces ergonomic caller inputs (`str -> Path`, `~` expansion, `"."` / `""` $\to$ `None`, `Sequence -> Tuple`, `Mapping -> MappingProxyType`, `"system"` codec $\to$ locale encoding, child `hooks` `(ctx, tier)` alignment) into canonical types and delegates to `cls(...)`.
3. **Pure Structural `validate(self) -> None`**:
   - **Zero side effects**: Must **never** mutate `self`, touch the filesystem (`exists()` / `is_file()`), or emit `logger.warning(...)` (otherwise every `replace(obj, ...)` or `.with_context(...)` re-logs warnings or fails in unit tests!).
   - **Check field types first**: Before calling `.anchor`, `.items()`, or `.ctx` on fields, check `isinstance(...)` (including `isinstance(self.specs, MappingProxyType)` and `isinstance(self.items, tuple)`) so malformed programmatic construction or `replace(...)` raises `ConfigError` cleanly instead of `AttributeError`.
   - **Aggregate errors functionally & document concrete invariants (`SML005`)**: Collect all structural violations in one pure functional pass (`tuple(filter(None, chain(...)))`, `map`, `starmap` — no procedural `for`-loops, `.append()`, or multi-clause comprehensions) and raise `ConfigError("\n".join(errors))` rather than failing one field at a time. Every `validate(self)` docstring must state the concrete field invariants it enforces (never leave a generic `"Pure structural validation of X."` placeholder).
4. **Ingestion-Only Rules (`from_dict` / `parse_*`)**:
   - Unknown-key rejection (`validate_known_keys`), raw TOML type checking (**never** silently drop non-dict/non-string entries in comprehensions like `{k: ... for k, v in d.items() if isinstance(v, dict)}`, and **never** mask non-string scalars with `str(d.get("suffix", ""))`), relative-path-only TOML rules (where runtime sandboxes later rebind to absolute paths), and one-time deprecation/git-identity warnings belong strictly in `from_dict()`, which then delegates to `cls.create(...)` / `cls(...)`.

---

## Pattern 3: Acyclic Shared Context Objects (`PackageContext`) & Required Absolute Tier Paths

Never pass a parent aggregate (`pkg_config: PackageConfig`) into a child component (`PackageHooks`) creating a reference cycle (`PackageConfig <-> PackageHooks`), never duplicate sibling fields (`target_dir`, `render_engines`, `env_resolve`) across parallel mini-contexts, and **never give resolved path fields dummy `default_factory=Path` (`Path(".")`) defaults**.

- Extract a single frozen, validated shared leaf context (`PackageContext`) in a lower module layer holding **required** `package_name`, `source_dir`, `render_dir`, `install_dir`, `target_dir`, and `drift_root`, plus `render_engines`, `env_resolve`, `source_payload_subdir`, and `enable_render`.
- **Workspace Tier Paths vs Host `target_dir`**: `WorkspaceConfig.validate()` and `PackageContext.validate()` enforce `check_is_absolute_path(p)` on all workspace-owned paths (`source_dir`, `render_dir`, `install_dir`, `drift_root`), while validating `target_dir` as a non-partially-anchored `Path` (matching `PackageSectionConfig.target_directory` so `assert_packages_target_dirs_valid` can aggregate `check_is_absolute_path(target_dir)` + outside-`drift_root` errors strictly across `enable_install = true` packages).
- Both `PackageConfig` and `PackageHooks` hold required `ctx: PackageContext` and `tier: PackageTier` (`PackageConfig` delegates `.env_resolve` and `.pkg_tier_dir` via `@property`, and `PackageConfig.default(package_name, workspace_config, tier=...)` requires `workspace_config`).
- **Parent-Child Alignment Invariant**: `PackageConfig.validate()` enforces `self.hooks.ctx == self.ctx` and `self.hooks.tier == self.tier`, `PackageConfig.create(...)` aligns `hooks` on programmatic construction, and `PackageConfig.with_context(new_ctx, tier=None)` rebinds both atomically.

---

## Pattern 4: Discriminated Union Field Mutual-Exclusivity & Derived Properties

When a frozen dataclass models multiple variants via `kind: Enum` (such as `HookCommand` with `INTERNAL_SCRIPT`, `EXTERNAL_SCRIPT`, `SYSTEM_BINARY`):

1. **Mutually Exclusive Variant Fields**: Give each variant its own explicit optional field (`internal_script_relpath: Optional[Path]`, `external_path: Optional[Path]`, `binary_name: Optional[str]`) and enforce in `validate()` that **only** the active variant's field is populated while the other two are `None`.
2. **Path Containment & Traversal Guards on Internal Relative Paths**: Any internal relative subpath (`internal_script_relpath`, `source_payload_subdir`) must require `check_is_relative_path(p)`, reject empty/`.` paths where a file is required, and reject `..` traversal escaping the base directory.
3. **Derive Tier-Dependent Paths via `@property`**: Never store cached `script_path: Optional[Path]` as a dataclass field that can go stale when `tier` or `ctx` changes; compute `@property def script_path(self) -> Optional[Path]: return self.tier_path(self.tier)`.

---

## Pattern 5: Cross-OS Configuration Validation vs Platform-Selective Overlay

Platform-specific TOML sub-tables (such as `[hooks.windows]` and `[hooks.windows.custom]`) must **never** skip schema validation when edited on Linux or macOS!

1. **Validate on Every OS**: Run canonical key allowlists (with `suggest_closest_key` hints for typos like `[hooks.win]` -> `windows` and rejecting `[hooks.custom.windows]`), per-hook sub-table option constraints (`failure_is_fatal` only on installation hooks; `tier` only on custom hooks), command token parsing, and 3-state path / `drift_hooks/` containment checks (`PurePosixPath` vs `PureWindowsPath`, plus `target_directory_windows` on `[package]`) unconditionally on all platforms.
2. **Use Platform-Appropriate Token Rules**: Parse `[hooks]` / `[hooks.custom]` commands with `shlex.split(..., posix=True)` and `[hooks.windows]` / `[hooks.windows.custom]` commands with `shlex.split(..., posix=False)` (stripping surrounding quotes per token) so Windows backslashes (`C:\tools\hook.ps1`) are preserved even when validated on POSIX.
3. **Overlay Selectively by Target OS**: Apply the platform overlay only when `sys.platform == "win32"`, merging `[hooks.windows]` top-level defaults over `[hooks]` defaults and merging `[hooks.windows.<name>]` / `[hooks.windows.custom.<name>]` entries field-by-field (`_PartialHookEntry.merge`) over base entries rather than wiping omitted policy fields.

---

## Pattern 6: Strict Numeric Validation (`bool` Exclusion + `math.isfinite`)

In Python, `isinstance(True, int)` is **`True`**, and `float("nan")` / `float("inf")` pass `isinstance(x, float)` while breaking comparisons (`nan <= 0` is **`False`**!).

Whenever parsing or overriding numeric config fields (timeouts, counts, depths):
```python
if isinstance(val, bool) or not isinstance(val, (int, float)):
    raise ConfigError(...)
fval = float(val)
if not math.isfinite(fval) or fval <= 0:
    raise ConfigError(...)
```
Enforce this identically in **both** `from_dict()` ingestion **and** programmatic `.with_timeout(...)` / `.validate()` methods.

---

## Pattern 7: Identity-Preserving Immutable Rebinding (`with_context` / `with_overrides` / `with_timeout`) & Equality Fidelity

Never mutate domain configs in place (no `compute_effective_envs()` mutators). Expose pure rebinding methods (`with_context`, `with_overrides`, `with_timeout`, `with_commands`) that:
1. Validate any overridden field values (e.g., timeout, `PackageTier`).
2. **Short-circuit with `if ...: return self`** when resolved fields equal current fields to avoid redundant tree-wide allocations and re-validations.
3. **Never Mark Semantic Fields `compare=False`**: If a field feeds a `@property` or `@cached_property` (such as `EnvResolve.all_facts` feeding `EnvResolve.impact`), it **must** remain `compare=True` (the default). Marking it `compare=False` causes `new_ctx == self.ctx` in `with_context()` to return `True` and silently discard updated state!
4. Propagate both `ctx` and `tier` down to child specs/commands without double-rebinding (`compile_hook_specs_from_dict` / `parse_hook_commands_from_tokens` should build `HookCommand`s directly at the target `tier`, not default to `SOURCE` and immediately allocate a second copy via `.for_tier(tier)`).

---

## Pattern 8: Enum Normalization Strictly at CLI / TOML / `create()` Boundaries

Internal Python APIs (`PackageConfig.from_tier`, `run_primitive_trigger_hook`, `run_one_package_health_probe`, `run_primitive_health_checks`) and canonical `@dataclass(frozen=True)` fields must accept typed enums (`PackageTier`, `InstallMethod`, `RollbackPolicy`) — **never** `Union[str, PackageTier]`.

- Convert raw CLI strings once in `src/drift/cli/cli_handlers.py` via `when_not_none(from_tier, PackageTier.from_str)` and raw TOML/factory strings once in `from_dict()` / `create()`.
- Inside core/primitive functions and `validate()`, check `isinstance(tier, PackageTier)` so invalid callers fail fast with `ConfigError`.

---

## Pattern 9: `Sequence[Item]` Public Boundaries, Immutable `MappingProxyType` Registries & Self-Contained Plan Models

1. **`Sequence[Item] = ()` + Immutable `MappingProxyType` Internals**: When domain records already carry their own identifier (`RenderEngineConfig.name`, `RenderEngineOverride.name`), accept `Sequence[Item] = ()` at public constructors and overlay methods (`RenderEngineRegistry(engines: Sequence[RenderEngineConfig] = ())`, `registry.overlay(overrides: Sequence[RenderEngineOverride] = ())`, `PackageConfig(..., render_engine_overrides: Sequence[RenderEngineOverride] = ())`) instead of `Mapping[str, Item]`. Store internal lookup dictionaries as read-only `MappingProxyType` (`RenderEngineRegistry._engines`, `PackageHooks.specs`), eliminating key-vs-`item.name` mismatch and post-construction mutation bugs by construction.
2. **Eliminate Dead `Optional[T] = None` Fallbacks & Required Self-Contained `drift_root` on Leaf Plans**: Never mark a parameter or context field `Optional[T] = None` with fallback synthesis (`pkg_config or PackageConfig()`, `_default_package_hooks()`) when callers always have concrete state (`PackageInstallContext.hooks`, `PackageUninstallContext.pkg_config`). Leaf action-formatting plan/result models (`PackageRenderResult`, `PackageStagePlan`, `PackageInstallPlan`, `PackageUninstallPlan`, `PackageReverseSyncPlan`, `AddResourcePlan`, `PackageDeployPreview`) must carry a required `drift_root: Path = field(repr=False, metadata={"serialize": False})` validated via `assert_valid_drift_root` so `.format_text(verbose=...)` is self-contained without threading `drift_root` through formatters or leaking host paths into `--json`.
3. **Document Empty-Sequence Semantics**: Whenever `Sequence[str] = ()` means *"target all active/installed packages when empty"*, state that invariant explicitly in the function docstring.

---

## Pattern 10: Explicit Intent Flags (`will_install_payload`), Zero Cross-Tier Fallback & Probe Isolation

1. **Explicit Intent Booleans Over Tier Guessing**: Never infer operational intent indirectly from `hooks.tier == PackageTier.INSTALL` (e.g., `drift health` and `drift hooks` also inspect `INSTALL` without deploying new payload files!). Pass an explicit flag (`will_install_payload: bool = False`) and gate payload-satisfied external script exemptions on `will_install_payload and metadata.package.enable_install`.
2. **Fail-Fast Compiled Tier Loading & Zero Cross-Tier / Legacy Root Fallbacks**: Compiled tiers (`render/<pkg>/`, `install/<pkg>/`) store config strictly at `.drift/drift_package.toml` (`check_has_compiled_package_config` — never fall back to root `drift_package.toml` or coerce across workspaces). Load staged/rendered tiers unconditionally via `PackageConfig.from_tier()` / `PackageConfig.from_install_dir()` (using `assert_package_tier_has_config` for tier readiness). In `drift hook`, when `--from` is omitted for a custom hook, inspect `PackageTier.INSTALL` to read `spec.default_tier` and dispatch strictly to that tier without silently falling back to `src/`.
3. **Dry-Run Probe Isolation & Post-Hook Config Reloading**: Never reuse a `PackageConfig` loaded with `dry_run=True` (which isolates template compilation from `render/<pkg>/.drift/`) to execute a `dry_run=False` action (reload with `dry_run=False` once `trigger_hook` resolves `PackageTier.SOURCE`), and re-run dynamic config compilation (`render_hooks`) after `prepare_source` mutates `src/<pkg>/` (`source_may_change`).

---

## Pattern 11: Domain Method Ownership, Exhaustive Enum Dispatch & Template-Ordered Schemas

1. **Put Structural Operations on the Owning Model / Registry**: Never scatter ad-hoc helpers across `primitives/` or `loaders/` when they operate on a domain model's fields:
   - Path/action rebasing belongs on the result/plan/context (`DigestionResult.rebase(old_base, new_base)`, `InstallPlan.rebase_install_dir`).
   - Suffix formatting and source/template candidate lookup belong on `RenderEngineConfig` (`matches_filename`, `candidate_template_names`, `strip_suffix`) and `RenderEngineRegistry` (`find_source_files_for_rendered_names`, `find_source_paths_for_rendered_names`).
   - Tier control-plane directory paths belong on `PackageContext` (`tier_dir`, `hooks_dir`), and flag-gated explicit subprocess environment construction (`HookExecFlags.load_envs` $\to$ `_build_base_hook_env` using `spec.ctx.env_resolve.impact.full_env(os.environ)`) belongs inside `execute_hook_spec` rather than duplicated in outer caller wrappers (never mutate process-global `os.environ`).
2. **Exhaustive Enum Dispatch & `(str, Enum)` Guarding**:
   - Because `PackageTier(str, Enum)` and `InstallMethod(str, Enum)` compare equal to plain `str` (`"source" == PackageTier.SOURCE` is `True`), check `isinstance(val, EnumCls)` at public boundaries.
   - Never leave the final enum variant (`PackageTier.INSTALL`, `InstallMethod.COPY`, `HookCommandKind.SYSTEM_BINARY`, `DirMode.NO_DIR`) as an unchecked `else:` fallthrough; guard every variant explicitly and raise `ConfigError(f"Unsupported <Enum>: {val!r}")` on fallback.
3. **Template-Synchronized Ordering, Pre-Mutation Validation & Dead-Field Pruning**:
   - Keep `KNOWN_KEYS`, dataclass fields, `create()`, `validate()`, and `from_dict()` ordered identically to `drift_package_default.toml` / `drift_workspace_default.toml`.
   - Validate all user inputs and collision checks *before* creating directories or files on disk (`drift new`).
   - Prune unused fields on `*Result` / `*Plan` models (`PackageHealthResult`) and superseded shim functions as soon as their last caller is migrated.

---

## Domain & Config Design Audit Checklist

- [ ] Zero `object.__setattr__` and zero manual `def __init__` on `@dataclass(frozen=True)`: does `__post_init__` call **only** pure `self.validate()`, with normalization in `@classmethod def create(...)` / `from_dict(...)` and derived values in methods or `@cached_property`?
- [ ] Are partial override schemas (`*Override`) separated from complete configs (`*Config`), with package-overridable workspace defaults merged at ingestion (confining tri-state tracking to private parser structs), `Sequence[Item] = ()` public boundaries, and `MappingProxyType` internal registries?
- [ ] Are resolved path fields required (no `default_factory=Path` $\to$ `Path(".")` sentinels), with `check_is_absolute_path(p)` enforced on workspace tier paths (`source_dir`, `render_dir`, `install_dir`, `drift_root`) and `metadata={"serialize": False}` on leaf plan `drift_root` fields (and `.resolve()` used on synthetic `Path("/...")` fixtures in unit tests)?
- [ ] Are all semantic fields kept `compare=True` so `.with_context()` / `.with_overrides()` equality short-circuits never drop updated state?
- [ ] Are `[hooks.windows]` / `[hooks.windows.custom]` validated on **every** OS using `posix=False` token splitting and `PureWindowsPath`, and do numeric parsers reject `bool` and non-finite floats?
- [ ] Are compiled tier configs loaded strictly from `.drift/drift_package.toml` with zero cross-tier or legacy root fallbacks, and are `dry_run=True` probes isolated from live runs?
- [ ] Do domain methods live on their owning model/registry (zero duplicate suffix/rebase/`env_ctx` helpers in callers), are all enum dispatchers exhaustive with explicit `ConfigError` fallbacks, and do field/`validate()` orders match the default `.toml` templates?
