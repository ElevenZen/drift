# 🌐 Environment Variables, Facts & Execution Scoping (`drift help env`)

Drift manages configuration, secrets, and runtime variables through an encapsulated, **6-tier in-memory environment model**. Across config loading, Python preprocessor hooks, template compilation, and subprocess lifecycle hooks, Drift **never mutates process-global `os.environ`**—every consumer receives an explicit, read-only environment dictionary scoped to its exact needs.

---

## 1. The 6-Tier Variable Precedence Model

Highest tier wins; within each tier, **Package** beats **Workspace**:

| Tier | Name | Primary Source | Beats Host? |
| :---: | :--- | :--- | :---: |
| **1** | Override | `[env.override]` | Yes |
| **2** | Facts | `drift_*` / `drift_package_*` | Yes |
| **3** | Ambient | Host `os.environ` / CLI | Base |
| **4** | Secrets | `[env.secrets]`, `secrets.env` | No |
| **5** | Default | `[env.default]` | No |
| **6** | Fallback | `[env.fallback]` | No |

* **Tier 2 Details**: Package facts override system facts; subprocess hooks also receive runtime hook facts (`drift_hook*`).
* **Tier 3 Details**: Reflects the host process environment and inline CLI vars (e.g. `FOO=1 drift ...`).
* **Tier 4 Details**: Precedence is Package `[env.secrets]` → Workspace `[env.secrets]` → `[secrets]` provider / `config/secrets.env`.

### Variable Self-Referencing & Cross-Section Interpolation
* **Evaluation Order**: Sub-tables resolve in dependency order: **`secrets` (Tier 4) → `fallback` (Tier 6) → `default` (Tier 5) → `override` (Tier 1)**, so higher tiers can reference lower tiers, host variables, and built-in facts using `$VAR` or `${VAR}` syntax (escape literal dollar signs with `\$VAR` / `\${VAR}`).
* **Dependency Sorting & Cycle Checks**: Variables within a table can reference each other in any order; Drift resolves dependencies automatically and fails fast with a `ConfigError` on self-references or cycles (`A → B → A`).
* **Unidirectional Interpolation**: `[env.*]` resolves first; its resulting environment then interpolates `${VAR}` references across `[workspace]`, `[package]`, `[hooks]`, and other config sections.

---

## 2. Built-in Facts Reference (Tier 2)

Built-in facts are probed in memory (never written into `os.environ`) and cannot be spoofed by ambient host variables:

### System Facts (Available Everywhere)
* `drift_os`: Normalized OS identifier (`linux`, `darwin`, `windows`, `freebsd`).
* `drift_arch`: Normalized CPU architecture (`x86_64`, `arm64`, `x86`, etc.).
* `drift_distro`: Normalized distribution (`ubuntu`, `arch`, `debian`, `fedora`, `macos`, `windows`, etc.).
* `drift_hostname`: Short local hostname (without domain suffix).
* `drift_user`: Current login user name.
* `drift_ip_addresses`: Semicolon-delimited non-loopback, non-link-local IPv4/IPv6 addresses.

### Package Facts (Available in Package Configs, Templates & Hooks)
* `drift_package_name`: Package name.
* `drift_package_target_dir`: Resolved absolute host target directory (POSIX path string).
* `drift_package_source_dir` / `drift_package_src_dir`: Absolute path to `src/<pkg>`.
* `drift_package_render_dir`: Absolute path to `render/<pkg>`.
* `drift_package_install_dir`: Absolute path to `install/<pkg>`.
* `drift_package_install_method`: Effective deployment method (`symlink` or `copy`).

### Runtime Hook Facts (Injected During Subprocess Hook Execution)
* `drift_hook`: Always `"1"`.
* `drift_non_interactive`: Always `"1"`.
* `drift_hook_name`: Active hook name (e.g. `post_install`, `health`, or custom hook name).
* `drift_hook_tier`: Active execution tier (`source`, `render`, or `install`).

---

## 3. Environment & `render` (Templates, `use_env` & Incremental Cache)

Drift separates **runtime variable visibility** from **incremental cache keys** so unrelated terminal variables (like `SHLVL`, `SSH_AUTH_SOCK`, or `XDG_SESSION_ID`) never trigger pointless re-renders.

| Engine Mode | Runtime Env | Cache Env Scope |
| :--- | :--- | :--- |
| **`internal`** | Full 6-tier (in-memory) | Referenced vars only |
| **External (`use_env = true`)** | Explicit 6-tier `env=` | Declared keys only |
| **External (`use_env = false`)** | Clean host env | None (not hashed) |

* **Cache Noise Immunity**: `internal` templates hash only variables referenced in that file; external `use_env = true` engines hash only declared keys (ignoring undeclared host vars); external `use_env = false` engines omit env hashing completely.
* **DEBUG Output (`-v`)**: `internal` logs `[Internal] Template vars (N used)`, external `use_env = true` logs `[External] Env diff (...)`, and external `use_env = false` emits no env diff.

### Choosing `use_env = false` vs. `use_env = true`
* Set **`use_env = false`** on pure input-file external engines that never read environment variables—such as `mustache %i %s`, `jinja2 %s %i`, `tera --template %s %i` / `minijinja-cli` without `--env`, `jq -r -f %s %i`, `cue export %i %s`, or `jsonnet`. Changing an unrelated `[env.*]` entry or host fact will never invalidate their rendered outputs. (The default `drift_workspace.toml` template sets `use_env = false` on `[render.mustache]` and `[render.jinja2]`.)
* Keep **`use_env = true`** (the default) on external commands that read environment variables—such as GNU `envsubst`, shell pipelines, `gomplate` using `.Env`, or `tera --env`.
* Built-in `internal` (`render_command = "internal"`) engines require `use_env = true` (setting `use_env = false` raises a `ConfigError`) because they already project their Merkle cache key down to the exact variables referenced in each template file.

### Isolated `[package.requirements]` Evaluation
Declarative `[package.requirements]` checks are intentionally **isolated** from `[env.*]` overrides and defaults:
* `os`, `arch`, `distro`, and `ip` check genuine probed host `SystemFacts`.
* `binary` checks host startup `PATH`, and `env` checks unmutated host startup `os.environ`.
* This guarantees a package cannot accidentally self-satisfy or spoof host prerequisites via `[env.default]` or `[env.override]`.

---

## 4. Environment & Hooks (Python Preprocessors vs. Lifecycle Subprocesses)

### Dynamic Python Preprocessor Hooks (`drift_workspace.py`, `drift_package.py`)
* Execute **before** `[env.*]` topological stitching in clean-room memory (zero `os.environ` mutation).
* Receive `context.env` (full in-memory snapshot), `context.get_env(key, default=None)` (platform-aware lookup), `context.facts`, `context.package_facts` (package hook only), and properties `context.os`, `context.arch`, `context.distro`, `context.hostname`, `context.user`.
* Any entries written into `context.config["env"]` participate seamlessly in downstream Kahn's DAG resolution, cross-section interpolation, templates, and subprocess hooks.

### Subprocess Lifecycle & Custom Hooks (`[hooks]`, `[hooks.custom]`)
* Always run in **user space** (never wrapped in `sudo`) with explicit `env=` passed to the subprocess when `load_envs = true` (the default).
* **PATH Lookup**: `SYSTEM_BINARY` hooks resolve executables against the effective hook `PATH` (honoring `[env.*]` `PATH` overrides without modifying process-global `os.environ`).
* **Tier 2.5 Non-Interactive Defaults**: When `[settings] hook_inject_non_interactive_envs = true` (default), Drift injects safe non-interactive defaults unless overridden by `[env.override]`:
  * `PAGER=cat`, `GIT_PAGER=cat`, `SYSTEMD_PAGER=cat`, `BAT_PAGER=cat`
  * `DEBIAN_FRONTEND=noninteractive`, `CI=true`
* **Tier 2 Runtime Facts**: `drift_hook`, `drift_non_interactive`, `drift_hook_name`, and `drift_hook_tier` are always injected into every subprocess hook.

---

## 5. Secrets, Isolation & Debug Masking (`-v` / `--verbose`)

* **Secret Sources**: Decrypted `[secrets]` provider (`decrypt_command` / `secrets_file`), plaintext `config/secrets.env` (gitignored), workspace `[env.secrets]`, and package `[env.secrets]`.
* **Sticky Secret-Key Masking**: Every key declared in `secrets` is tracked in `secret_keys` and automatically redacted to `****` in both `[Internal] Template vars` and `[External] Env diff` DEBUG logs—even if its runtime value is overridden by `[env.override]` (Tier 1) or host `os.environ` (Tier 3), and even after compiled configs reload from `render/` or `install/`.
* **Derived Values Caution**: A non-secret key that interpolates a secret (e.g. `[env.override] AUTH = "Bearer ${API_TOKEN}"`) is **not** automatically added to `secret_keys`. Declare derived sensitive keys under `[env.secrets]` if they must remain masked in debug logs.

---

## 6. Windows vs. Unix Case Semantics

Unix environments are strictly case-sensitive, whereas Windows environments (`CreateProcessW` and Python's Win32 `os.environ`) are case-insensitive and forbid duplicate keys differing only in case inside a child process environment block.

* **Unix (Linux / macOS / BSD)**: Exact key casing is used for both matching and storage (`APP_THEME` and `app_theme` are distinct variables).
* **Windows (Case-Preserving, Case-Insensitive Deduplication)**:
  * **Matching & Lookup**: All precedence checks, deduplication, built-in template substitution, variable dependency sorting, `[package.requirements] env`, Tier 2.5 `PAGER` filtering, `context.get_env()`, and debug diff/masking match keys case-insensitively (`key.upper()`) with **zero prefix special cases**.
  * **Preserved Key Casing**: Merging preserves the highest-precedence layer's original key casing and drops stale case-colliding keys—so Tier 2 built-in facts (`drift_os`, `drift_package_name`, `drift_hook`) naturally stay lowercase for POSIX subshells (Git Bash / MSYS2) on Windows, while user-defined keys retain their declared casing unless overridden by a higher-precedence layer.
  * **Stable Cache Keys**: Incremental cache hashing keeps the package/workspace's declared key names, so render caches remain invariant to host environment casing variations.
  * **Windows Shell `PATH` Resolution**: Before spawning bare shell commands (`bash`, `zsh`, `fish`, `nu`, `pwsh`, `powershell`) on Windows, Drift resolves the executable against the child `env`'s `PATH` (case-insensitively), avoiding `CreateProcessW`'s quirk of searching the parent process's `PATH`.
* **Cross-Platform Tip**: Built-in Drift facts are always lowercase (`drift_*`). For custom variables passed in from an external Windows shell (`os.environ`), prefer `UPPER_SNAKE_CASE` so POSIX subshells see consistent names on every OS, and use `context.get_env("...")` inside Python hooks for platform-aware reads.

---

## 📚 Related Documentation

* `drift help render` — 3-phase Merkle DAG compilation, custom engines, and `render/` sandbox.
* `drift help workspace` — Workspace layout, `.local.toml` overrides, and `config/secrets.env`.
* `drift help drift_workspace.toml` — Complete workspace `[env.*]`, `[secrets]`, and `[render.*]` reference.
* `drift help drift_package.toml` — Complete package `[env.*]`, `[package.requirements]`, `[hooks]`, and `drift_package.py` reference.
* `drift help health` — Runtime health probes and lifecycle hook execution invariants.
