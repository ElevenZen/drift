# 🌀 Drift

**Two-way, transactional configuration management for the machines you actually use.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org)
[![Build Status](https://img.shields.io/badge/tests-1795%20passed-brightgreen)](tests/)

---

## Binaries don't drift. Configuration does.

Tools like [Nix](https://nixos.org), [mise](https://mise.jdx.dev), [pkgit](https://git.symlinx.net/pkgit/about/), or the system package manager install software reproducibly: a given version is almost the same bytes on every machine, and nothing rewrites it at runtime.

Configuration is different. It varies per machine, embeds secrets, and is edited in place all the time by GUI apps, IDEs, installers, and you. **That mutable layer is what Drift manages.**

Drift treats configuration as **packages** compiled from templates. It previews every change before it happens, deploys transactionally with rollback, and when something edits a deployed file, it detects the drift and lets you **adopt the change back into source** instead of silently overwriting it.

**Dotfile management is Drift's primary use case**—especially for modern CLI agents, editors, and GUI tools that constantly rewrite their own config files at runtime. Beyond `$HOME` dotfiles, the same package model also handles:

* Application settings (`~/.config/...`, `~/Library/Application Support/...`)
* System configuration under `/etc` (per-package `sudo = true`)
* Service configs that must be stopped, reloaded, or health-checked around updates (lifecycle hooks)

---

## ⚡ The Three Pillars

### 1. Compile safely (Custom Render Engines & 6-Tier Variables)
* **Isolated `render/` Git sandbox**: Templates, layered user variables, and secrets compile into a sandboxed repo first—a broken template never touches your live system.
* **Pluggable custom render engines & DAG piping**: Built-in variable engine plus arbitrary CLI engines (`envsubst`, `jinja2`, `mustache`, `gomplate`, or custom scripts) declared at the workspace or package level, with automatic DAG piping when an engine's `input_file` is itself a template.
* **Editor/LSP-friendly infix naming**: Write `auth.envst.json` or `config.j2.yaml`—because `.envst` / `.j2` sits *before* the file extension, your IDE keeps full JSON/YAML syntax highlighting and schema validation.
* **6-tier user variable & secret model**: Topological `${VAR}` stitching across `[env.override]`, `[env.default]`, `[env.fallback]`, in-memory `[secrets]` decryption (`age`, `gpg`, `sops`, `op`, `bw`, `pass`), and dynamic Python preprocessor hooks (`drift_workspace.py`, `drift_package.py`).
* **Incremental Merkle-DAG caching**: Cryptographic SHA-256 lockfile proofs (`render_lock.json`) skip unchanged templates in $\mathcal{O}(1)$ time.

### 2. Deploy transactionally
* **Full-cycle deployment preview**: `drift plan` compiles into the isolated `render/` buffer (without committing) and previews the entire `render → stage → deliver` pipeline before touching `install/` or a single host file.
* **Safe delivery, uninstall protection & lifecycle hooks**: `drift deploy` delivers symlinks or physical copies with collision guards, automatic backups (`backup/<pkg>/`), `[package.requirements]` platform filtering, topological dependency ordering, and pre/post lifecycle hooks; `drift uninstall` guards locally modified host files (`--keep-modified` / `--remove-modified`).
* **Write-ahead log & rollback**: Every file mutation is journaled so a mid-deploy failure rolls back automatically (or manually via `drift rollback`).

### 3. Reconcile drift, both ways (3-Way Template De-Rendering)
* **Reverse-sync & Sentinel guard**: Live host edits are pulled into the local `install/` tracking repo; the Sentinel guard halts `drift deploy` before it can overwrite uncommitted host changes.
* **3-Way Template De-Rendering (`T <-> R <-> H`)**: Unlike one-way template managers that overwrite `${VAR}` / `{{ expr }}` placeholders with literal values when syncing back, `drift adopt` uses word-level token calculus and 2D dynamic programming to backport live host edits directly into source templates (`src/`) while preserving untouched variable slots—even on the **same line**.
* **Two-step `diff3` conflict resolution & FCD auditing**: Clean edits apply in Step 1 while genuine variable-slot collisions or interior loop edits are isolated into 3-way `diff3` conflict blocks (`<<<<<<< T` / `||||||| R` / `======= H` / `>>>>>>>`) in Step 2, alongside interactive adoption (`drift adopt -i`) for newly created files in `fully_controlled_dirs`.

👉 Full details: **[Feature Guide](docs/features.md)**

---

## 🧭 How It Works

Drift keeps four tiers, each with a single responsibility:

1. **Source** (`src/<pkg>/`, `config/`): templates and package metadata, tracked in your own Git repo.
2. **Render** (`render/`): compiled output, in an isolated local Git repo.
3. **Install** (`install/`): last known-good deployed state, plus live drift pulled back from the host.
4. **Host** (`~`, `~/.config`, `/etc`, …): where applications read their configuration.

`drift deploy` moves changes forward (1 → 4). Reverse-sync and `drift adopt` carry live edits backward (4 → 3 → 1). See [Architecture](docs/architecture.md) for the full model.

---

## 🚀 Five-Minute Tour

### 1. Forward Flow: Package & Deploy

```bash
# 1. Create a workspace (an empty directory, or a subfolder of an existing repo)
mkdir my-config && cd my-config
drift init

# 2. Package an existing config file
drift new git -t '~'
drift add git ~/.gitconfig              # -> src/git/dot-gitconfig

# 3. Enable the package on this machine (writes config/drift_workspace.local.toml)
drift enable --local git

# 4. Commit your source, preview, then deploy
git add -A && git commit -m "Add git package"
drift plan
drift deploy                            # original file is backed up to backup/git/overwritten/
```

### 2. Reverse Flow: Simulate Drift & Adopt

```bash
# 1. Something edits the live file on the host...
printf '[alias]\n\tst = status\n' >> ~/.gitconfig

# 2. ...Drift notices, blocks accidental overwrite, and lets you adopt the edit back
drift status                            # [B] System: DRIFTED
drift diff -s git                       # exactly what changed on the host
drift deploy                            # halts: system drift detected
drift adopt git                         # keep it: patched into src/git/dot-gitconfig
drift deploy                            # clean again
```

More end-to-end flows (bootstrapping a new machine, migrating a legacy dotfiles repo, rollback) are in [Feature Guide → Workflows](docs/features.md#part-v--workflows).

---

## 💡 Dotfiles in Practice: Managing Pi Agent (`~/.pi/agent`)

Modern CLI coding agents and GUI tools are tough for traditional dotfile managers because a single config directory mixes **secrets**, **static preferences**, **files the app rewrites at runtime**, and **plugin-generated configs**:

* **Embedded secrets**: `auth.json` and custom provider files contain API keys and private endpoints that cannot be committed in plaintext.
* **Runtime self-modification (system drift)**: Running interactive commands inside the Pi agent (such as `/model`, `/thinking`, or `/theme`) writes directly back into `~/.pi/agent/settings.json`. A one-way template tool will silently overwrite those changes on the next deploy.
* **Dynamic extension files**: Extensions create new files inside `~/.pi/agent/extension-settings/`, while other folders under `~/.pi/agent/` (session history, caches, logs) are runtime noise that should stay untracked.

Here is how a single `pi` package in Drift handles all three cleanly.

### 1. Package Layout & `drift_package.toml`

```text
src/pi/
├── agent
│   ├── auth.envst.json
│   ├── extension-settings
│   │   └── provider-newapi.envst.json
│   ├── models.json
│   └── settings.json
└── drift_package.toml
```

```toml
# src/pi/drift_package.toml
[package]
# "symlink" (symlink) or "copy" (physical)
install_method = "symlink"
# Destination for this package
target_directory = "~/.pi/agent"
# Subdirectory within this package containing files to render and deploy
source_directory = "agent"
# Audit & reverse-sync host-created files for adoption (FCD)
fully_controlled_dirs = [
    "extension-settings",
]
```

Here is the explanation of this `drift_package.toml` :  

* **`target_directory` + `source_directory`**: Pointing `target_directory` at `~/.pi/agent` and `source_directory` at `"agent"` eliminates `dot-pi/agent/` nesting in your repo while keeping `drift_package.toml` cleanly separated at the package root (`src/pi/`).
* **`fully_controlled_dirs`**: By default, Drift only tracks files it deployed, so runtime session logs or caches created inside `~/.pi/agent/` are ignored. Listing `"extension-settings"` tells Drift to also watch `~/.pi/agent/extension-settings/` for newly created host files so you can adopt or ignore them.

You don't need to copy files or recreate subdirectories into `src/pi/` by hand. Once `drift_package.toml` is created (`drift new pi -t ~/.pi/agent`) with `source_directory = "agent"`, `drift add pi <paths...>` imports existing host files or folders directly into `src/pi/agent/` while preserving their paths relative to `~/.pi/agent`:

```bash
drift add pi ~/.pi/agent/auth.json ~/.pi/agent/models.json \
             ~/.pi/agent/settings.json ~/.pi/agent/extension-settings
```


### 2. Secret Injection & `.envst.json` Rendering

The simple way to store your API keys is in a git-ignored `config/secrets.env` text file.

```ini
# config/secrets.env (this file is git-ignored)
GOOGLE_API_KEY=AI...
NEWAPI_BASE_URL=https://api.example.com
NEWAPI_API_KEY=sk-...
```

Other options include setting up an encrypted file to be decrypted in memory via `[secrets]` in `config/drift_workspace.toml` using the tool you like, such as `age`, `gpg`, etc.

Next, turn any imported JSON file that contains secrets or private URLs into a template by renaming its suffix from `.json` to `.envst.json` (`src/pi/agent/auth.envst.json` and `extension-settings/provider-newapi.envst.json`) and replacing the sensitive values with `${VAR}` placeholders:

```json
// extension-settings/provider-newapi.envst.json
{
  "version": 1,
  "providers": {
    "new_api_gateway": {
      "baseUrl": "${NEWAPI_BASE_URL}",
      "modelApiOverrides": {}
    }
  },
  "settings": {
    "onboardingWarnCountdown": 2
  }
}
```

```json
// auth.envst.json
{
  "new_api_gateway": {
    "type": "api_key",
    "key": "${NEWAPI_API_KEY}"
  },
  "google": {
    "type": "api_key",
    "key": "${GOOGLE_API_KEY}"
  }
}
```

* **Editor/LSP friendly**: Because the `.envst` engine suffix sits *before* `.json` (`[name].[engine].[ext]`), your editor still treats `auth.envst.json` and `provider-newapi.envst.json` as standard JSON files.
* **Safe compilation**: During `drift deploy pi`, Drift strips `.envst` and compiles the rendered JSON into the local `render/pi/` sandbox (`auth.json`, `extension-settings/provider-newapi.json`), stages them into `install/pi/`, and symlinks them into `~/.pi/agent/`. Plain files without an engine suffix (`models.json`, `settings.json`) are deployed as-is.

### 3. Reconciling Live Drift from Pi Commands & Extensions

Once deployed (`drift enable --local pi && drift deploy pi`), you use `pi` normally:

1. **Inspect what `pi` changed in your deployed config (`drift diff pi -s`)**:
   When you switch models or tweak preferences inside `pi` (or an extension updates its state), `pi` writes directly to `~/.pi/agent/settings.json` or `extension-settings/`. Run `drift diff pi -s` (or add `-y` to open a side-by-side diff in your `$EDITOR`) to see the exact runtime changes across deployed files:
   ```diff
   $ drift diff pi -s
   diff --git a/pi/settings.json b/pi/settings.json
   --- a/pi/settings.json
   +++ b/pi/settings.json
   @@ -1,4 +1,4 @@
    {
   -  "defaultModel": "claude-sonnet-4-20250514",
   +  "defaultModel": "claude-opus-4-20250514",
      "thinkingLevel": "high"
    }
   ```
2. **Adopt or discard modifications (`drift adopt pi`)**:
   If you run `drift deploy` while live edits exist, the Sentinel guard halts immediately so your changes are never silently overwritten:
   ```bash
   drift status pi                      # [B] System: DRIFTED (M settings.json)
   drift deploy                         # Halts! Sentinel prevents overwriting your live settings
   drift adopt pi                       # Patches the live changes back into src/pi/agent/settings.json
   ```
   *(Note: Both static files like `settings.json` and rendered template files like `auth.json` or `extension-settings/provider-newapi.json` are adopted cleanly via Drift's **3-Way Template Hunk-Map De-Rendering** engine, which preserves untouched `${VAR}` placeholders and sub-line edits automatically. If a host edit slices across a multi-line template block, `drift adopt -i pi` provides interactive conflict resolution.)*
3. **An extension creates a new config in `extension-settings/`**:
   When a newly installed extension writes `~/.pi/agent/extension-settings/mcp.json`, Drift's `fully_controlled_dirs` audit picks it up automatically:
   ```bash
   drift adopt -i pi                    # Interactive prompt for untracked files in extension-settings/:
                                        #   [1] Adopt into src/pi/agent/extension-settings/
                                        #   [2] Ignore (adds pattern to src/pi/.drift_ignore)
                                        #   [3] Discard (prunes from host on next deploy)
   ```
   If an adopted extension file contains a secret token, simply rename it to `*.envst.json` in `src/pi/agent/extension-settings/` and replace the raw token with `${VAR}`.

---

## ✨ Deep Dive: What Makes Drift Different

### 1. Enhanced 3-Way Template De-Rendering (`drift adopt`)

Traditional template managers are one-way streets: once `auth.envst.json` is rendered into `auth.json`, adopting a runtime host edit via a naive 2-way diff (`H - R`) either fails on context lines or overwrites `${NEWAPI_API_KEY}` with the plaintext secret.

Drift's pure-Python **3-Way Template De-Rendering Engine (`T <-> R <-> H`)** reconciles host edits (`H`) against both the rendered baseline (`R`) and the source template (`T`):

* **Hunk Fission & Anti-Loop Uniqueness Guard**: Splits coarse edit blocks into atomic 1-to-1 and multi-line units using Neovim-style Unicode tokenization (`\w+`, `\s+`, `[^\w\s]`), slot-normalized skeleton similarity, bidirectional uniqueness filtering (keeping `{% for %}` loops intact), and 2D dynamic programming.
* **Sub-Line Token Calculus (`1 <-> 1 <-> 1`)**: When an app edits a line that also contains a template variable (for example, adding a trailing comma or comment to `"key": "sk-live-12345"` $\to$ `"key": "sk-live-12345",`), Drift verifies that the edit's closed token interval does not touch the variable slot and synthesizes `"key": "${NEWAPI_API_KEY}",` automatically.
* **Two-Step Patching (`T -> T_clean -> T_merged`)**:
  1. **Step 1 (`T -> T_clean`)**: Applies all clean static edits, sub-line skeleton edits, outer-boundary insertions, and full block deletions directly to `T`.
  2. **Step 2 (`T_clean -> T_merged`)**: Anchors any genuine conflicts (such as modifying a rendered variable's value or inserting inside an unrolled `{% for %}` loop) to their shifted coordinates in `T_clean` and injects exact 3-way `diff3` markers (`<<<<<<<` Template `T` / `|||||||` Rendered `R` / `=======` Host `H` / `>>>>>>>`).

### 2. Custom Render Engines, DAG Piping & 6-Tier User Variables

Drift does not lock you into a single template syntax. You can combine built-in variable substitution with any external CLI engine and feed them from a 6-tier variable hierarchy:

```toml
# config/drift_workspace.toml
[secrets]
secrets_file = "secrets.env.age"
key_file = "~/.ssh/id_ed25519"
decrypt_command = "age -d -i %i %s"                      # Decrypted strictly in memory

[env.default]
API_HOST = "127.0.0.1"
API_PORT = "8080"
API_ENDPOINT = "http://${API_HOST}:${API_PORT}/v1"       # Topological ${VAR} stitching

[render.envsubst]
suffix = "envst"
render_command = "internal"                              # Built-in, zero-dependency ${VAR} engine

[render.mustache]
suffix = "mustache"
input_file = "mustache.envst.json"                       # DAG piping: compiled by envsubst first!
render_command = "mustache %i %s"                        # %i = input_file, %s = template
use_env = false                                          # Data-file only: skip unrelated env churn
```

* **DAG Engine Piping**: When `mustache.envst.json` is itself a template, Drift resolves the dependency graph, compiles `mustache.envst.json` $\to$ `mustache.json` via `envsubst` first, and passes the compiled file as `%i` to `mustache`.
* **Package-Scoped Engines & Portable Packages**: Packages can also define or override `[render.<name>]` and `[env.*]` locally in `src/<pkg>/drift_package.toml`, making individual packages self-contained and shareable across repos.
* **Dynamic Python Preprocessor Hooks**: Need logic beyond static TOML? Author `config/drift_workspace.py` or `src/<pkg>/drift_package.py` to inspect host facts (`drift_os`, `drift_distro`, `drift_arch`, `drift_hostname`), toggle packages, or inject computed variables before `${VAR}` stitching runs.

---

## 📦 Installation

Drift requires **Python 3.9+** and has **zero mandatory third-party dependencies** (optional `[rich]` terminal UI).

The recommended install is the shell wrapper, which runs Drift directly from your clone so `git pull` updates take effect immediately:

```bash
git clone https://github.com/ElevenZen/drift.git
cd drift
./script/shell_wrapper_installer.bash   # also installs tab-completions
```

Standalone `zipapp` binaries, wheels, `pipx` / `uv tool`, and manual completion setup for Bash, Zsh, Fish, and Nushell are covered in **[Installation & Packaging](docs/installation.md)**.

---

## 🛠️ Everyday Commands

| Command | Purpose |
| :--- | :--- |
| `drift init` / `drift clone <url>` | Create or bootstrap a workspace |
| `drift new <pkg>` / `drift add <pkg> <paths>` | Scaffold a package / import host files |
| `drift enable <pkgs>` / `drift disable <pkgs>` | Toggle packages in `[packages.enable]` (`--local`) |
| `drift plan [pkgs]` | Preview the full deployment |
| `drift deploy [pkgs]` | Compile, stage, and deliver |
| `drift status [pkgs]` / `drift diff [pkgs]` | Inspect template, pending, and host drift |
| `drift adopt [pkgs]` | Backport host drift into source |
| `drift rollback [pkgs]` | Recover from a failed transaction |
| `drift uninstall <pkgs>` | Remove deployed files (guards modified files), restore backups |
| `drift gc` / `drift repair` | Purge orphans / self-heal the workspace |
| `drift help [topic]` | Built-in manual |

* Drift finds the workspace by walking up from the current directory (or `-C <dir>`) to the nearest folder containing `config/drift_workspace.toml`.
* Every command supports `--json`. Low-level primitives (`render`, `stage`, `apply`, `reverse-sync`, …) and all flags are documented in the **[CLI Reference](docs/cli.md)**.

---

## 🎯 Where Drift Fits

| Layer | Nature | Best tool |
| :--- | :--- | :--- |
| Tools, runtimes, binaries | Immutable, versioned | mise / Nix / pkgit |
| Configuration on your machines | Per-host, mutable | **Drift** |
| Remote fleet orchestration | Push-based, multi-host | Ansible and friends |

* Drift is **local-first**: it runs on the machine it configures and does not orchestrate remote hosts.
* Drift is **not hermetic**: it manages files on a live system rather than building isolated environments.

---

## 📚 Documentation

### Guides & Project Reference
* **[Feature Guide](docs/features.md)**: everything Drift can do, organized by pillar, plus end-to-end workflows.
* **[Installation & Packaging](docs/installation.md)**: all install methods and shell completions.
* **[CLI Reference](docs/cli.md)**: every command and flag.
* **[Troubleshooting & FAQ](docs/troubleshooting.md)**: recovering from common situations.
* **[Architecture & Internals](docs/architecture.md)**: the 4-tier model, 17 primitives, invariants, and [`docs/internals/`](docs/internals/) subsystem specifications.
* **[Roadmap](docs/roadmap.md)**: project review and what's next.
* **[Engineering Changelog](docs/changes.md)**: completed engineering milestones and feature history.
* **[Bug & Postmortem Ledger](docs/bugs.md)**: tracked defects, regression tests, and postmortem takeaways.

### User Manual (`drift help <topic>` / `docs/manual/`)
Every manual page below is available offline in the terminal via `drift help <topic>` (list all topics with `drift help --list`) or directly in Markdown:

| CLI Command | Manual Page | What It Covers |
| :--- | :--- | :--- |
| `drift help` | **[Overall Overview](src/drift/cli/help_docs/overall.md)** | 4-zone architecture, data-flow loop, and core concepts |
| `drift help quickstart` | **[Quickstart](src/drift/cli/help_docs/quickstart.md)** | First-time setup, importing configs, and first deploy |
| `drift help package` | **[Packages](src/drift/cli/help_docs/package.md)** | Package anatomy, capabilities, dependencies, and requirements |
| `drift help workspace` | **[Workspaces](src/drift/cli/help_docs/workspace.md)** | Directory layout, `.local.toml` overrides, and secret vaults |
| `drift help env` | **[Environment & Secrets](src/drift/cli/help_docs/env.md)** | 6-tier variable precedence, `${VAR}` stitching, and `[secrets]` |
| `drift help hooks` | **[Lifecycle & Python Hooks](src/drift/cli/help_docs/hooks.md)** | Co-located `[hooks]`, custom hooks, and Python config hooks |
| `drift help drift_package.toml` | **[`drift_package.toml`](src/drift/cli/help_docs/drift_package_toml.md)** | Complete package configuration reference & hooks matrix |
| `drift help drift_workspace.toml` | **[`drift_workspace.toml`](src/drift/cli/help_docs/drift_workspace_toml.md)** | Complete workspace configuration reference & 6-tier env model |
| `drift help deploy` | **[Deploy Pipeline](src/drift/cli/help_docs/deploy.md)** | 5-step composite `drift deploy` workflow, flags, and safeguards |
| `drift help src` | **[Source Zone (`src/`)](src/drift/cli/help_docs/src.md)** | Authoring templates, `dot-` prefixes, and `drift_hooks/` |
| `drift help render` | **[Render Zone (`render/`)](src/drift/cli/help_docs/render.md)** | Sandbox template compilation, custom engines, and DAG piping |
| `drift help install` | **[Install Zone (`install/`)](src/drift/cli/help_docs/install.md)** | State database (`state.toml`), `drift apply`, and `symlink` vs `copy` |
| `drift help fcd` | **[Fully-Controlled Dirs](src/drift/cli/help_docs/fcd.md)** | Tracking and adopting newly created runtime files (`drift adopt`) |
| `drift help ignore` | **[Ignore Rules](src/drift/cli/help_docs/ignore.md)** | `.drift_ignore` PCRE regex syntax and FCD filtering |
| `drift help rollback` | **[Rollback & WAL](src/drift/cli/help_docs/rollback.md)** | `drift rollback`, Write-Ahead Log recovery, and `auto_rollback` policy |
| `drift help health` | **[Health Probes](src/drift/cli/help_docs/health.md)** | Runtime service/tool health checks (`drift health`) |
| `drift help clone` | **[Clone & Bootstrap](src/drift/cli/help_docs/clone.md)** | Cloning a workspace (`drift clone`) and new-machine setup |
| `drift help faq` | **[FAQ & Recipes](src/drift/cli/help_docs/faq.md)** | Battle-tested troubleshooting recipes |

---

## 📜 License

Drift is released under the **MIT License**. See [LICENSE](LICENSE) for details.
