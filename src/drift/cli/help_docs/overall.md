# 🌀 Drift: Next-Gen Transactional Dotfile Manager

Drift is a declarative, transactional dotfile manager. It keeps your source templates cleanly separated from your live system, compiles them in a local sandbox, checks for live edits before overwriting anything, and backs up or rolls back deployments automatically.

> **New to Drift?** Run **`drift help quickstart`** for a 5-minute walkthrough (`init` → `new` → `add` → `plan` → `deploy` → `adopt`), or **`drift help --list`** to browse every topic.

---

## ⚡ Daily 5 Commands

```bash
drift plan             # Preview rendering, staging, and host changes safely
drift deploy           # Compile, audit host drift, stage, and deploy
drift status           # Check template, staging, and live host drift status
drift diff             # Inspect pending deployment or host changes (-s / -t / -y)
drift adopt [pkgs]     # Backport live host edits into src/ templates
```

---

## 🔄 The Drift Data-Flow Loop

```text
[Zone 1: Source]           src/ & config/       (version-controlled; you edit here)
  │
  ▼  drift render
[Zone 2: Sandbox]          render/              (compiled templates; zero host impact)
  │
  ▼  drift stage
[Zone 3: State Database]   install/             (tracked deployed state + checksums)
  │ ▲
  │ │  drift adopt         (backport live host edits into src/)
  ▼ │  drift apply         (deploy via symlinks or physical copies)
[Zone 4: Active Host]      ~, ~/.config, /etc   (your live system)
```

> **Note — Composite Deployment:** `drift deploy` runs **Render → Drift Check → Stage → Apply → Commit** in one command. You rarely need to run low-level stages manually.

---

## 🧭 Key Capabilities

* **Modular Packages (`src/<pkg>/`)**: Group dotfiles per tool (`nvim`, `zsh`, `tmux`), each with its own target path, deploy method (`symlink` or `copy`), dependencies, and hooks.
* **Host Filtering (`[package.requirements]`)**: Skip packages automatically when OS, arch, distro, binary, env var, or LAN IP does not match.
* **6-Tier Environment & Templates**: Built-in `.envst` substitution plus external engines (`mustache`, `jinja2`, etc.), self-referencing TOML variables, and gitignored secrets (`config/secrets.env` / `[secrets]`).
* **Isolated Hooks (`drift_hooks/`)**: Lifecycle and custom hooks compile into `.drift/hooks/` and never deploy onto your host target.
* **Live Drift Protection & Rollback**: Detects uncommitted host edits before overwriting, backs up replaced files to `backup/`, and supports transactional `drift rollback`.
* **Fully-Controlled Directories (FCDs) & `.drift_ignore`**: Track newly created app files inside designated subdirectories while filtering caches and swap files.

---

## 🚀 Command Overview

### Daily Workflow
* `drift plan [pkgs]` — Preview compilation, staging, and host changes without modifying host files.
* `drift deploy [pkgs]` — Compile, audit host drift, stage, deploy, and commit state (`--force`, `--gc`, `--reinstall`).
* `drift status` — Audit template, staging, and live host drift across packages.
* `drift diff [pkgs]` — Compare template (`-t`), pending deploy, or live host (`-s`) diffs (`-y` side-by-side).
* `drift adopt [pkgs]` — Backport live host edits into `src/` (`-i` interactive).

### Setup & Authoring
* `drift init` — Initialize a new Drift workspace in the current directory.
* `drift clone <url> [dir]` — Clone a dotfiles repo and auto-bootstrap/repair workspace state.
* `drift new <pkg>` — Scaffold a new package under `src/<pkg>/`.
* `drift add <pkg> <paths>` — Import existing host dotfiles into `src/<pkg>/`.
* `drift enable|disable <pkgs>` — Toggle packages in `[packages.enable]` (`--local`).
* `drift complete [shell]` — Generate or install tab completion (`bash`, `zsh`, `fish`, `nu`).

### Inspection, Hooks & Recovery
* `drift health [pkgs]` — Run runtime health probes on installed packages.
* `drift hook <pkg> <hook>` — Trigger a lifecycle or custom hook directly (`--from`).
* `drift uninstall <pkgs>` — Remove deployed files from the host and restore backups.
* `drift rollback [pkgs]` — Recover interrupted deployments or reset to the last committed state.
* `drift gc` — Clean up disabled, removed, or ghost packages from `install/` and host.
* `drift repair` — Audit and self-heal missing local workspace files and Git databases.

### Low-Level Pipeline Commands
* `drift render [pkgs]` / `drift render-commit [pkgs]` — Compile templates into `render/` and commit sandbox state.
* `drift stage [pkgs]` — Compute deltas and sync `render/` into `install/`.
* `drift apply [pkgs]` / `drift install-commit [pkgs]` — Deliver staged files to host and commit `install/`.
* `drift reverse-sync [pkgs]` — Pull live host changes into `install/` for inspection.

---

## 📚 Documentation Map (`drift help <topic>`)

### Getting Started
* `drift help quickstart` — 5-minute hands-on walkthrough from `init` to `deploy` and `adopt`.
* `drift help clone` — Cloning a Drift repo onto a new machine or migrating legacy dotfiles.
* `drift help package` — Package layout, `symlink` vs `copy`, and core capabilities.
* `drift help workspace` — Workspace layout, `.local.toml` overrides, and secrets.

### Core Workflow
* `drift help src` — Source directory conventions, `dot-` prefixes, and templates.
* `drift help render` — Sandbox template compilation, engines, and caching.
* `drift help install` — State database (`install/`), staging, and `drift apply`.
* `drift help deploy` — End-to-end `drift deploy` workflow, flags, and safeguards.

### Configuration & Scripting
* `drift help env` — 6-tier environment model, built-in facts, secrets, and OS rules.
* `drift help hooks` — Lifecycle hooks, custom hooks, Python hooks, `cwd`, and timeouts.
* `drift help drift_package.toml` — Complete package configuration reference.
* `drift help drift_workspace.toml` — Complete workspace configuration reference.
* `drift help fcd` — Fully-Controlled Directories and untracked file tracking.
* `drift help ignore` — `.drift_ignore` pattern syntax and filtering rules.

### Safety & Troubleshooting
* `drift help health` — Runtime health probes (`drift health`).
* `drift help rollback` — Transactional rollback (`drift rollback`) and `auto_rollback` policy.
* `drift help faq` — Common troubleshooting recipes and terminal rendering tips.

> **Tip — Terminal Rendering:** On interactive terminals, `drift help` automatically renders Markdown using `glow` (if installed), falling back to Rich or `pydoc.pager`. Pass `--list` to list topics or `--raw` (or pipe stdout) for raw Markdown; see `drift help faq` (Q16) to customize `glow` theme and wrap width.
