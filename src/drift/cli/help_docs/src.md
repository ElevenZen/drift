# 💻 Declarative Source Directory: `src/`

The `src/` directory is **Zone 1** of your Drift workspace—the version-controlled source of truth where you author packages, static dotfiles, templates, ignore rules, and hook scripts.

---

## 1. Anatomy of a Package Under `src/<pkg>/`

Each subdirectory under `src/` is an independent package:

```text
src/zsh/
├── drift_package.toml          # Required package metadata & settings
├── drift_package.local.toml    # Optional per-machine overrides (gitignored)
├── drift_package.py            # Optional Python preprocessor hook
├── .drift_ignore               # Optional PCRE deployment/import ignore rules
├── drift_hooks/                # Lifecycle scripts (isolated in .drift/hooks/)
│   ├── post_install.sh.envst   # Templated hook script
│   └── lib/common.sh           # Helper sourced via `. ./lib/common.sh`
├── dot-zshrc.envst             # Template -> ~/.zshrc (dot- translated + rendered)
├── dot-config/
│   └── zsh/
│       └── aliases.zsh         # Static file -> ~/.config/zsh/aliases.zsh
└── dot-local/
    └── share/zsh/              # Empty directory -> preserved via .drift_keep
```

* Only files inside `src/<pkg>/` are authored by hand; `render/` and `install/` are managed automatically by Drift.
* Real leading-dot files/folders inside `src/<pkg>/` (such as `.git`, `.DS_Store`, `.env`) are **not deployed** (except `.drift_ignore`, which Drift reads as package ignore rules). Use the `dot-` prefix for hidden dotfiles.

---

## 2. Creating Packages & Importing Existing Dotfiles

```bash
# Scaffold a new package under src/<pkg>/
drift new nvim --target ~/.config/nvim --method symlink

# Import existing host files into src/zsh/ (automatically encodes leading '.' to 'dot-')
drift add zsh ~/.zshrc ~/.config/zsh/aliases.zsh

# Import as an .envst template directly
drift add zsh ~/.zshrc --as-template

# Enable the package in config/drift_workspace.toml (or --local for this host only)
drift enable zsh nvim
```

---

## 3. `dot-` Prefix Translation & `target_directory`

To keep dotfiles visible in editors and avoid accidental dotfile collisions in Git, Drift translates leading `dot-` path segments to `.` at deploy time:

| Path in `src/<pkg>/` | `target_directory` | Deployed Host Path |
| :--- | :--- | :--- |
| `dot-bashrc` | `~` | `~/.bashrc` |
| `dot-config/nvim/init.lua` | `~` | `~/.config/nvim/init.lua` |
| `dot-ssh/config` | `~` | `~/.ssh/config` |
| `init.lua` | `~/.config/nvim` | `~/.config/nvim/init.lua` |

* **Tip — Prefer focused `target_directory` paths**: Setting `target_directory = "~/.config/nvim"` lets you keep `src/nvim/init.lua` directly at the package root instead of nesting `src/nvim/dot-config/nvim/init.lua`.
* `dot-` translation applies to every path segment starting with `dot-` (both files and directories).

---

## 4. Template Naming & Variable Syntax

Append a registered render engine suffix (default: `envst`) to compile a file before deployment:

| Source Filename | Rendered Output | Benefit |
| :--- | :--- | :--- |
| `dot-zshrc.envst` | `dot-zshrc` (`~/.zshrc`) | Suffix at end of filename |
| `config.envst.toml` | `config.toml` | Preserves `.toml` syntax highlighting |
| `settings.mustache.json` | `settings.json` | External engine + `.json` highlighting |

Inside `.envst` templates (built-in `internal` engine):
* Reference variables with `$VAR` or `${VAR}` (resolved from Drift's 6-tier environment and built-in facts like `${drift_os}` or `${drift_hostname}`).
* Escape literal dollar signs with a backslash: `\$PATH` or `\${HOME}` renders as `$PATH` / `${HOME}` (so shell variables stay untouched).
* Unset variables fail fast during `drift render`—catching typos before anything touches your host.

> **Tip — Templated Package Configs**: Even `drift_package.toml` itself can be authored as `drift_package.envst.toml` (compiled by workspace render engines in Phase 1). Most packages do not need this because standard `.toml` files already support native `${VAR}` stitching inside string values.

---

## 5. Subfolder Isolation (`source_directory`) & Empty Folders

* **Subfolder Isolation**: If a package repo contains READMEs, tests, or build scripts alongside dotfiles, place deployable files inside a subfolder (e.g. `src/my_app/dotfiles/`) and set `source_directory = "dotfiles"` in `[package]`. Only files inside that subfolder are compiled and deployed.
* **Empty Directories**: Git does not track empty folders, and Drift preserves empty payload directories across `render/` and `install/` using internal `.drift_keep` placeholders. On the host, Drift creates real empty directories—`.drift_keep` itself is never deployed.

---

## 6. Ignoring Files (`.drift_ignore`)

Place a single `.drift_ignore` file at `src/<pkg>/.drift_ignore` to exclude paths from deployment (`apply`/`deploy`), FCD `reverse-sync`, and `drift add` using Perl-Compatible Regular Expressions (PCRE):

```text
# src/nvim/.drift_ignore (matched against relative paths BEFORE dot- translation)
^README\.md$
\.bak$
^cache/
```

* Machine-generated noise (`__pycache__`, `.DS_Store`, `*.swp`) is filtered automatically at render time.
* `.drift_ignore` must be a static file (not a template) so ignore rules stay deterministic.

---

## 📚 Related Documentation

* `drift help package` — Package mental model, `symlink` vs `copy`, and capabilities.
* `drift help render` — 3-phase compilation, custom engines, and Merkle caching.
* `drift help env` — 6-tier variables, built-in facts, secrets, and OS case rules.
* `drift help hooks` — `drift_hooks/` scripts, custom hooks, and Python hooks.
* `drift help ignore` — Complete `.drift_ignore` PCRE syntax and filtering guide.
* `drift help fcd` — Tracking app-generated files in Fully-Controlled Directories.
* `drift help drift_package.toml` — Complete package TOML field reference.
