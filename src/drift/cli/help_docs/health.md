# 🩺 Drift Package Runtime Health Checks (`drift health`)

The `drift health` command runs runtime health check probes on installed packages to verify if deployed services, background daemons, terminal environments, and host tools are functioning and healthy on the host machine.

---

## 🚀 Usage

```bash
# Check health of all installed packages (default: from install/ directory)
drift health

# Check health of specific packages
drift health nvim tmux myservice

# Check health directly from render or source directory
drift health --from render
drift health --from source

# Output in machine-readable JSON format
drift health --json

# Set a custom timeout per probe (in seconds), or -1 to disable timeout
drift health -t 30
drift health --timeout -1

# Enable verbose logging with stdout/stderr preview
drift health --verbose
```

---

## ⚙️ Configuring a Health Hook

Define the `health` hook inside your package's `drift_package.toml`:

```toml
[package]
install_method = "symlink"
target_directory = "~/.config/tmux"

[hooks]
# Path to executable probe script (relative to package root, e.g. inside drift_hooks/)
health = "drift_hooks/health_check.sh"

# Timeout in seconds for the probe execution (optional; defaults to [settings] hook_timeout, or unlimited)
timeout = 15
```

---

## ⚡ Execution Invariants

1. **Script Source Base (`--from` / `--from-tier`)**: The probe is loaded from `install/<pkg>/` (`--from install`, default), `render/<pkg>/` (`--from render`), or `src/<pkg>/` (`--from source`). Source-tier probes compile templates dynamically (`render/<pkg>/`, or an isolated temporary sandbox when `dry_run=True`). Unlike deployment commands, `drift health` does **not** abort on legacy root `drift_package.toml` files in `render/`/`install/`; instead it reports affected packages with status `ERROR` and a `'drift repair'` hint.
2. **Working Directory (CWD)**: Internal scripts (`drift_hooks/...`) execute with `cwd = script_path.parent` so sibling helper files can be sourced relatively; external host scripts and `PATH` binaries execute with `cwd = <package_tier_dir>` (`src/<pkg>`, `render/<pkg>`, or `install/<pkg>`). The package's host target directory is accessible via `$drift_package_target_dir`.
3. **Environment Injection**: Complete 6-tier package variables (`$drift_package_name`, `$drift_package_target_dir`, `$drift_package_source_dir`, `$drift_package_src_dir`, `$drift_package_render_dir`, `$drift_package_install_dir`, `$drift_package_install_method`, `$drift_*` including `$drift_ip_addresses`, `$drift_hook*`, and `[env.*]` tiers) are automatically injected.
4. **Sudo Privileges**: Health probes always execute in user space without `sudo` elevation for safety and predictability.
5. **Status & Exit Code Evaluation**:
   - `HEALTHY`: Probe exited `0`.
   - `NO_HOOK` / `SKIPPED` / `NOT_INSTALLED`: Skipped benignly (does not fail the command).
   - `UNHEALTHY` (non-zero exit), `TIMEOUT` (probe exceeded timeout), `MISSING_HOOK` (configured health script/binary missing), or `ERROR` (invalid/legacy tier config): Counted as unhealthy/failed.
   - The overall `drift health` command exits with `0` if zero packages fail, and **`6` (`ExitCode.HEALTH_CHECK_FAILED`)** if any package reports `UNHEALTHY`, `TIMEOUT`, `MISSING_HOOK`, or `ERROR`.
