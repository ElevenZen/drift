# 💡 Drift Frequently Asked Questions & Troubleshooting (FAQ)

Quick solutions and battle-tested recipes for common day-to-day scenarios and troubleshooting tasks.

---

### Q1: How do I discard all host system modifications / "pollution" and force-reset back to templates?
**Situation**: You experimented with system settings, an editor wrote bad defaults, or unwanted edits occurred on your active host files that you do **not** want to keep.  
**Solution**: Run **`drift deploy --force`** (or `drift deploy <pkg> -f` for a specific package).
*   Drift bypasses system drift sentinel checks and cleanly overwrites active host configuration files with the freshly compiled templates from `src/`.

---

### Q2: What should I do if a package's installation state is stuck, out of sync, or encountering unexpected file collisions?
**Situation**: A package was manually tampered with, uncommitted file conflicts exist on the host, or you want to restart its deployment from a clean slate.  
**Solution**: **Uninstall and redeploy**:
```bash
# 1. Cleanly remove host mappings and state tracking (use --no-hooks if hooks fail)
drift uninstall <pkg> --force [--no-hooks]

# 2. Inspect/clean host destination folder if any leftover unmanaged files remain
# e.g., rm -rf ~/.config/<pkg>

# 3. Redeploy freshly from declarative templates
drift deploy <pkg>
```

---

### Q3: What if files inside `render/` or `install/` are corrupted, broken, or accidentally edited?
**Situation**: A file inside the internal sandbox `render/` or local state database `install/` was accidentally modified, deleted, or corrupted.  
**Solution**: Remember that **`src/` is the single source of truth**:
*   Internal directories (`render/` and `install/`) are purely derived/compiled from your declarative templates in `src/`.
*   Simply run **`drift render <pkg>`** (or **`drift deploy <pkg>`** / **`drift deploy --force`**).
*   Drift will re-compile clean templates from `src/` into `render/`, re-stage into `install/`, and redeploy them to your host.

---

### Q4: How do I recover from missing or broken workspace infrastructure (e.g. after cloning or accidental deletion)?
**Situation**: State Git repositories (`render/.git`, `install/.git`), root `.gitignore`, or local configuration templates (`config/drift_workspace.local.toml`, `config/secrets.env`) are missing.  
**Solution**: Run **`drift repair`** (or `drift repair --dry-run` to preview).
*   Drift non-destructively audits and self-heals workspace structure, reconstructs missing Git databases, and scaffolds missing local config templates without touching your custom dotfiles.

---

### Q5: A deployment or hook script crashed midway. How do I restore stability?
**Situation**: A template syntax error, permission failure, or hook script crash stopped `drift deploy` halfway through, leaving files in a transitional state.  
**Solution**: Run **`drift rollback <pkg>`** (or `drift rollback`).
*   Drift resets `install/` to the last committed clean HEAD, removes half-written untracked files, and redeploys the last known stable state to your active host.
*   If hook scripts themselves are broken or crashing during rollback, append **`--no-hooks`** (or **`--no-hook`**) to perform pure file-level recovery.
*   👉 Run `drift help rollback` for complete WAL recovery mechanics and `auto_rollback` policy configuration.

---

### Q6: Host tools keep generating cache files or runtime logs that trigger system drift warnings. How do I ignore them permanently?
**Situation**: An application (e.g., Neovim shada/undo files, Python `__pycache__`, GUI app logs) writes runtime cache files inside a managed configuration directory.  
**Solution**:
1.  Add PCRE ignore patterns into `src/<pkg>/.drift_ignore` (e.g., `\.swp$`, `\.bak$`, `/cache/`, `/logs/`).
2.  For Fully-Controlled Directories (FCDs), run `drift adopt <pkg> --interactive` (`-i`) and choose **Option [2] Ignore** on the detected untracked file to automatically append the ignore rule.
*   👉 Run `drift help ignore` for complete pattern syntax and matching rules.

---

### Q7: What if `rollback` or `uninstall` doesn't run well in a broken install due to failing hook scripts?
**Situation**: In a damaged, broken, or half-configured install, lifecycle hooks (such as `pre_uninstall`, `post_uninstall`, `pre_update`, or `post_update`) may fail because of missing system dependencies, broken interpreters, or invalid script syntax, blocking you from rolling back or uninstalling the package.  
**Solution**: Pass the **`--no-hooks`** (or **`--no-hook`**) flag to bypass hook executions and perform only the essential file and database operations:
```bash
# Safely restore clean state without executing broken hooks:
drift rollback <pkg> --no-hooks

# Forcefully remove a broken package and restore backups without executing hooks:
drift uninstall <pkg> --force --no-hooks
```
*   This skips all hook scripts and directly performs physical file operations (symlink unlinking, file removals, backup restorations, and state database cleanups).

---

### Q8: When should I choose `install_method = "copy"` instead of `"symlink"`? (Event Ordering & Daemons)
**Situation**: You have a daemon or system service (e.g., `systemd` user service, application with active `inotify` file watchers) that monitors a config file. You need your `pre_update` hook script to shut down the service *before* the configuration file content changes.  
**Solution**: Use **`install_method = "copy"`** in `drift_package.toml`:
*   **Why**: With `install_method = "symlink"`, the host file is a symlink directly pointing into `install/<pkg>/`. When Drift stages compiled templates to `install/` during `drift stage`, the host system immediately sees the updated file contents **before** `pre_update` runs in `drift apply`.
*   **With `copy`**: The host target file remains completely untouched at the old version while `pre_update` runs. Physical files are updated only during host delivery (`drift apply`), providing **strict and predictable event ordering** (`staging` → `pre_update` → `file copy` → `post_update`).
*   **Rule of Thumb**:
    *   Use **`symlink`** for interactive user configs (shell, tmux, vim, git) for instant reflection and lightweight symlinks.
    *   Use **`copy`** for services, daemons, or when exact lifecycle hook timing is essential.

---

### Q9: What if a broken hook script hurdles me from writing or deploying a package correctly?
**Situation**: You are writing a new package or updating existing lifecycle hooks, but hook script errors (syntax errors, missing runtime variables, or broken exit codes) prevent successful `drift deploy` or `drift apply`.  
**Solution**: Deploy with **`--no-hooks`** first, then test and debug your hook directly from source via **`drift hook <pkg> <hook> --from source -v`**:
```bash
# 1. Deploy files safely while bypassing failing hook executions:
drift deploy <pkg> --no-hooks

# 2. Iteratively edit hook scripts in src/<pkg>/ and execute directly in isolation:
drift hook <pkg> <hook> --from source -v
```
*   Running `drift hook <pkg> <hook> --from source -v` executes the debug version of the script in your `src/` directory with full 6-tier environment variables and host facts injected, showing real-time stdout, stderr, and return codes.

---

### Q10: Why did `drift deploy` skip deploying a package, and how do I force reinstallation?
**Situation**: You ran `drift deploy`, but the deployment output says `⏭️  Skipping deploy for unchanged package` and skips executing lifecycle hooks or file copies.  
**Solution**: Pass **`--reinstall`** to bypass stage change skipping:
```bash
drift deploy --reinstall
# Or for a specific package:
drift deploy <pkg> --reinstall
```
*   **Why**: Drift optimizes deploy cycles by analyzing whether staging produced any modifications in `installed_files`, hook scripts, or `drift_package.toml`. If stage outputs are unchanged, deployment is safely skipped.
*   **When to use `--reinstall`**: Use `--reinstall` when you need to re-execute deployment lifecycle hooks (`pre/post_install` or `pre/post_update`) or re-apply physical host files even when template outputs haven't changed.

---

### Q11: How do I view full Python tracebacks and error details when diagnosing exceptions?
**Situation**: An exception or unexpected error occurred, but Drift's CLI error boundary printed a concise single-line error message instead of the full Python stack trace.  
**Solution**: Use **`--trace`** for full diagnostic mode (debug logging + stack traces) or **`--raw-errors`** to only unmask raw exceptions without verbose log output:
```bash
# Full diagnostic mode (enables debug logging and dumps full stack trace on failure):
drift --trace deploy
# Or as a movable global flag:
drift deploy --trace

# Raw exception traceback only (standard logging level):
drift deploy --raw-errors
```
*   `--trace`: Sets the logging level to `DEBUG` and bypasses the CLI error boundary, making it the ideal single flag for comprehensive troubleshooting.
*   `--raw-errors`: Bypasses the CLI error boundary without altering the log level, ideal for automated test assertions or clean stack trace inspection.

---

### Q12: Why does `drift deploy` report system drift, but `drift diff` outputs nothing?
**Situation**: Running `drift deploy` halts with a "System drift detected" warning, but running `drift diff` (or `drift diff -s`) shows no diff output.  
**Why this happens**: The `install/` state database repository has uncommitted Git changes that match the compiled `render/` output (most commonly caused by an interrupted deployment or a failed commit step during Primitive 6). Because the working tree files in `install/` already match `render/` and the active host, `drift diff` detects no delta, yet the underlying `install/.git` repository is dirty.  
**Solution**: Commit the uncommitted changes in the `install/` state database repository using **`drift install-commit`**:
```bash
# Commit uncommitted install database changes for specific package(s):
drift install-commit -m "chore: sync uncommitted install state" <pkg>

# Or commit all uncommitted packages across the workspace:
drift install-commit -m "chore: sync uncommitted install state"
```
Once the `install/` state database is cleanly committed, run `drift deploy` as normal.

---

### Q13: How do I launch an interactive visual side-by-side diff in my terminal or GUI editor?
**Situation**: You want to review complex diffs side-by-side in your favorite editor (such as Neovim, Vim, VS Code, or GNU Emacs) instead of reading standard terminal patch streams.  
**Solution**: Pass **`-y`** or **`--side-by-side`** to `drift diff`:
```bash
# Visual diff of pending deployments across all packages:
drift diff -y

# Visual diff of active system drift for a specific package:
drift diff -s -y nvim

# Visual diff of template evolution:
drift diff -t -y shell
```
* **Editor Detection & Integration**: Drift automatically inspects `$VISUAL` and `$EDITOR`, or probes available editors (`nvim`, `vim`, `code`, `emacs`), opening changed file pairs in side-by-side split viewports across tabs.

---

### Q14: What does `❌ [ERROR] Given target packages not found in directory '<path>/install'` mean for an installed package?
**Situation**: You run a command targeting an installed package (e.g. `drift reverse-sync <pkg>`, `drift diff -s <pkg>`, or `drift rollback <pkg>`), but Drift fails with `❌ [ERROR] Given target packages not found in directory '.../install': ['<pkg>']`.  
**Why this happens**: Drift requires a compiled package configuration file (`.drift/drift_package.toml`) inside `install/<pkg>/` to determine the target directory and ignore rules. If this configuration file inside `install/` is missing, corrupted, or left at a legacy root `install/<pkg>/drift_package.toml` path, Drift cannot load the package inside `install/`.  
**Solution**:
*   **Migrate Legacy Layout**: Run **`drift repair`** if an older workspace still has root `drift_package.toml` files in `render/` or `install/`.
*   **Re-deploy**: Running **`drift deploy <pkg>`** will re-compile clean templates from `src/` and automatically re-stage/restore `.drift/drift_package.toml` in `install/<pkg>/`.
*   **Uninstall & Reinstall**: Alternatively, use **`drift uninstall <pkg> --force`** to remove the corrupted package from the state database and host system, and then run **`drift deploy <pkg>`** to install it cleanly from source templates.

---

### Q15: How do I configure a Git identity for Drift's internal auto-commits on machines without a global Git user?
**Situation**: You are running Drift in CI, in an ephemeral container, or on a freshly installed system without global `git config user.name/email` configured. Commands like `drift deploy` fail pre-flight checks with: `Git configuration error: 'user.name' is not configured in the repository or globally`.  
**Solution**: Define `git_user_name` and `git_user_email` under `[settings]` in your workspace configuration:
```toml
# config/drift_workspace.toml (or config/drift_workspace.local.toml)
[settings]
git_user_name = "Drift Bot"
git_user_email = "drift@localhost"
```
Then run **`drift repair`** to apply the configuration locally to the `render/` and `install/` Git repositories:
```bash
drift repair
```
All subsequent Drift auto-commits (compiling templates, staging, adopting, and deployments) will use this identity without requiring a system-wide or global Git configuration.

---

### Q16: How does `drift help` render Markdown in the terminal, and how can I customize its theme, width, or pager?
**Situation**: You want prettier terminal rendering for `drift help [topic]`, want to adjust light/dark colors or wrap width when using `glow`, or want raw Markdown for piping to another tool.  
**How `drift help` chooses a renderer**:
*   **Interactive TTY**: Drift automatically falls back in order:
    1. **`glow -p <file>`** (when `glow` is installed on `PATH`), keeping TTY stdin open so your `glow` config and auto theme detection work cleanly.
    2. **Rich `Markdown` + `Console.pager`** (when `rich` is installed; respects `$PAGER` / `less -r`, and automatically disables ANSI codes on Windows when neither `PAGER` nor `less` is available).
    3. **`pydoc.pager`** (zero-dependency standard-library fallback).
*   **Pipes & `--raw`**: Whenever output is piped or `--raw` is passed (`drift help env --raw`), Drift prints pure raw Markdown so you can pipe into any external viewer or filter:
    ```bash
    drift help env --raw
    drift help env | bat -l md
    drift help env | glow -s light -w 120 -p
    ```
*   **Customizing `glow` theme and width**: Run `glow config` (typically `~/.config/glow/glow.yml` on Linux/macOS, `%APPDATA%\glow\glow.yml` on Windows) to configure persistent defaults respected automatically by `drift help`:
    ```yaml
    # Light/dark theme: "auto" | "light" | "dark" | "dracula" | "pink" | custom JSON path
    # (Also overridable via environment variable: export GLAMOUR_STYLE=light)
    style: "light"

    # Line wrap width: 0 = auto-fit terminal width; or an explicit column count like 120 (default: 80)
    width: 0

    pager: true
    ```

---

👉 Run `drift help workspace` to learn more about workspace architecture and dual-layer configuration overrides.  
👉 Run `drift help [topic]` for topic-specific manuals.
