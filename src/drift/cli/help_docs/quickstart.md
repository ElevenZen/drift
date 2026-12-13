# 🚀 Drift 5-Minute Quickstart (`drift help quickstart`)

Get your first dotfile managed, templated, previewed, deployed, and synced back in 6 concrete steps—without risking your existing files.

---

## Step 1: Initialize a Workspace

Create a directory for your dotfiles Git repository and initialize Drift:

```bash
mkdir -p ~/dotfiles && cd ~/dotfiles
drift init
```

This creates:
* `config/drift_workspace.toml` — shared workspace settings and enabled packages.
* `src/` — your version-controlled packages (the only directory you edit).
* `render/`, `install/`, `backup/` — local gitignored sandbox, state, and backup directories.

---

## Step 2: Create a Package & Import an Existing File

Create a `zsh` package targeting your home directory (`~`), then import your current `~/.zshrc`:

```bash
drift new zsh --target ~
drift add zsh ~/.zshrc
```

* Drift copies `~/.zshrc` into `src/zsh/dot-zshrc` (translating leading `.` to `dot-` so dotfiles stay visible in your repo) and enables `zsh` in `config/drift_workspace.toml`.
* Want a package for `~/.config/nvim`? Run `drift new nvim --target ~/.config/nvim` and put `init.lua` directly inside `src/nvim/init.lua` (no `dot-` needed when targeting a subdirectory).

---

## Step 3: Turn a File into a Template (Optional)

Rename the imported file to add the built-in `.envst` suffix and reference variables with `${VAR}`:

```bash
mv src/zsh/dot-zshrc src/zsh/dot-zshrc.envst
```

Add a variable inside `src/zsh/dot-zshrc.envst`:

```sh
export EDITOR="${MY_EDITOR}"
# Current OS auto-detected by Drift: ${drift_os}
```

Declare its default value in `src/zsh/drift_package.toml`:

```toml
[package]
install_method = "symlink"
target_directory = "~"

[env.default]
MY_EDITOR = "vim"
```

Override it per machine anytime via CLI (`MY_EDITOR=nvim drift deploy zsh`) or in gitignored `config/drift_workspace.local.toml`.

---

## Step 4: Preview Safely (`drift plan`)

Preview template rendering, staging, and host changes without modifying your live system:

```bash
drift plan zsh
drift diff zsh
```

---

## Step 5: Deploy (`drift deploy`)

Compile templates, back up any pre-existing host file into `backup/`, and deploy:

```bash
drift deploy zsh
```

What just happened:
1. `src/zsh/dot-zshrc.envst` compiled into `render/zsh/dot-zshrc` (suffix stripped, `${MY_EDITOR}` expanded).
2. `render/zsh/` staged into `install/zsh/`.
3. `~/.zshrc` was backed up to `backup/zsh/` and linked to `install/zsh/dot-zshrc`.

---

## Step 6: Edit on the Host & Sync Back (`drift adopt`)

Because Drift tracks live state, you can edit `~/.zshrc` directly and bring changes back cleanly:

```bash
# Inspect live changes between your host and installed state
drift status
drift diff -s zsh

# Backport host edits into src/zsh/ (use -i for interactive choices)
drift adopt zsh
```

If you made temporary edits on the host that you want to discard instead, overwrite them cleanly with `drift deploy zsh --force`.

---

## 📚 Next Steps

* `drift help --list` — Browse all manual topics grouped by category.
* `drift help overall` — Big-picture 4-zone model and command map.
* `drift help package` — Package layout, `symlink` vs `copy`, and dependencies.
* `drift help env` — 6-tier variables, built-in facts, secrets, and OS rules.
* `drift help hooks` — Lifecycle hooks, custom hooks, and `drift hook`.
* `drift help faq` — Common troubleshooting recipes and terminal rendering tips.
