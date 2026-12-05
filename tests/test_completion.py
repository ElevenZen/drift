"""Unit and live-shell integration tests for Drift tab-completion generators and ops."""

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from drift.cli.argparse_backend import run_argparse_cli
from drift.cli.completion import (
    CompletionInstallResult,
    CompletionScriptResult,
    InstalledCompletionEntry,
    detect_active_shell,
    generate_completion_script,
    get_default_completion_path,
    install_completion_scripts,
    render_completion_script,
)
from drift.cli.schema import SHELLS, build_completion_schema
from drift.core.exceptions import ConfigError
from drift.utils.file_inspect import check_can_symlink


def _resolve_live_shell(shell: str) -> Optional[str]:
    """Resolves a live shell binary on PATH and verifies it runs (ignoring broken Windows WSL stubs).

    On Windows, passing bare shell names like ``["bash", ...]`` to ``subprocess.run`` lets
    ``CreateProcessW`` search the parent Win32 PATH before Python's updated ``os.environ["PATH"]``,
    hitting the unconfigured ``C:\\Windows\\System32\\bash.exe`` WSL launcher stub (which exits 1
    with empty stderr). Returning the full resolved executable path ensures ``CreateProcessW``
    launches the exact runnable shell (e.g. Git Bash) or skips cleanly when only a stub exists.
    """
    exe = shutil.which(shell)
    if not exe:
        return None
    try:
        probe = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if probe.returncode != 0:
        return None
    return exe


def _create_completion_test_workspace(base_dir: Path, name: str = "my workspace") -> Path:
    """Scaffolds a workspace with spaces, custom source_directory, state.toml, and hooks."""
    ws = base_dir / name
    (ws / "config").mkdir(parents=True)
    (ws / "config" / "drift_workspace.toml").write_text(
        '[workspace]\nsource_directory = "custom_src"\n',
        encoding="utf-8",
    )
    (ws / "custom_src" / "pkg_src").mkdir(parents=True)
    (ws / "custom_src" / "backup").mkdir()  # FORBIDDEN_PACKAGE_NAMES entry
    (ws / "custom_src" / ".hidden_pkg").mkdir()  # Dot-prefixed dir must always be ignored
    (ws / "custom_src" / "README.md").write_text("not a package", encoding="utf-8")
    (ws / "custom_src" / "tmpl_pkg").mkdir()
    (ws / "custom_src" / "tmpl_pkg" / "drift_package.envst.toml").write_text(
        '[hooks.custom.reload]\ncommand = "${RELOAD_CMD}"\n'
        '[hooks.custom.${DYN}]\ncommand = "echo dyn"\n'
        '[hooks.custom]\nlint = "echo lint"\ncheck.command = "echo check"\n'
        '[hooks]\ncustom.fmt = "echo fmt"\n',
        encoding="utf-8",
    )
    (ws / "render" / "pkg_ren").mkdir(parents=True)
    (ws / "install" / "pkg_inst" / ".drift").mkdir(parents=True)
    (ws / "install" / "pkg_inst" / ".drift" / "drift_package.toml").write_text(
        '[hooks.custom.deploy_check]\ncommand = "echo ok"\n'
        '[hooks.windows.custom.win_task]\ncommand = "echo win"\n',
        encoding="utf-8",
    )
    (ws / "install" / "state.toml").write_text(
        '[packages.pkg_orphan]\nstatus = "installed"\n'
        '[packages."dotted.pkg"]\nstatus = "installed"\n',
        encoding="utf-8",
    )
    return ws


class TestCompletionGenerators(unittest.TestCase):
    """Test suite verifying compilation and structural invariants of shell completion scripts."""

    def setUp(self) -> None:
        self.schema = build_completion_schema()

    def test_enable_disable_in_all_shells(self) -> None:
        """Verifies enable/disable commands, DEFAULT extra choice, and flags appear in every shell script."""
        for cmd in ("enable", "disable"):
            spec = self.schema.commands[cmd]
            self.assertEqual(spec.positionals[0].nargs, "+")
            self.assertTrue(any(c.value == "DEFAULT" for c in spec.positionals[0].extra_choices))
            flags = {f for opt in spec.options for f in opt.flags}
            self.assertTrue({"--local", "-n", "--dry-run"} <= flags)
        for shell in ("bash", "zsh", "fish", "nu"):
            with self.subTest(shell=shell):
                script = generate_completion_script(shell, self.schema)
                self.assertIn("enable", script)
                self.assertIn("disable", script)
                self.assertIn("DEFAULT", script)
                self.assertTrue("--local" in script or "-l local" in script)
                self.assertNotIn("\\'DEFAULT\\'", script)

    def test_bash_generator_output(self) -> None:
        """Verifies Bash script generation, safety (no compgen -W), and structural components."""
        script = generate_completion_script("bash", self.schema)
        self.assertIsInstance(script, str)
        self.assertIn("# Bash completion script for drift", script)
        self.assertIn("_drift_packages()", script)
        self.assertIn("_drift_hooks()", script)
        self.assertIn("_drift_unquote_token()", script)
        self.assertIn("_drift_unquote_path()", script)
        self.assertIn("_drift_completion()", script)
        self.assertIn("complete -F _drift_completion drift", script)
        # Never use compgen -W (prevents command substitution / eval injection)
        self.assertNotIn("compgen -W", script)
        self.assertIn("${_p#\\~/}", script)

        # Check visible subcommands appear in the subcommand dispatcher and hidden stubs do not
        for cmd_name, cmd in self.schema.commands.items():
            if cmd.hidden:
                self.assertNotIn(f'        "{cmd_name}")\n', script)
            else:
                self.assertIn(f'        "{cmd_name}")\n', script)

        self.assertNotIn("--no-git-root", script)
        self.assertIn("--json", script)
        self.assertIn("--verbose", script)

    def test_zsh_generator_output(self) -> None:
        """Verifies Zsh script generation with dual-mode footer, extendedglob/NO_UNSET safety, and custom hooks."""
        script = generate_completion_script("zsh", self.schema)
        self.assertIsInstance(script, str)
        self.assertIn("#compdef drift", script)
        self.assertIn("_drift_packages()", script)
        self.assertIn("_drift_packages_source()", script)
        self.assertIn("_drift_packages_enable()", script)
        self.assertIn("_drift_hooks()", script)
        self.assertIn("_drift()", script)
        self.assertIn("_arguments -C -s -S", script)
        self.assertIn("_describe", script)
        self.assertIn('if [[ "${funcstack[1]:-}" == "_drift" ]]; then', script)
        self.assertIn("compdef _drift drift", script)
        # extendedglob-safe comment stripping (`\#*`) and tilde stripping (`\~/`)
        self.assertNotIn("${line%%#*}", script)
        self.assertIn("${line%%\\#*}", script)
        self.assertIn("${search_dir#\\~/}", script)
        # Uses native Zsh glob qualifiers following symlinks instead of external `ls`
        self.assertIn('"$target_dir"/*(N-/:t)', script)
        self.assertNotIn("ls -1", script)

        for cmd_name, cmd in self.schema.commands.items():
            if cmd.hidden:
                self.assertNotIn(f"                '{cmd_name}:", script)
            else:
                self.assertIn(f"                '{cmd_name}:", script)

        self.assertIn("_drift_hook_name_choices()", script)
        self.assertIn("_drift_topic_choices()", script)
        self.assertIn("_drift_rollback_choices()", script)
        self.assertIn("prepare_source", script)
        self.assertIn("post_render", script)

        # Value-taking option specs use + / = argument markers and mutex peer exclusions
        self.assertIn("'(-C --directory)-C+[", script)
        self.assertIn("'(-C --directory)--directory=[", script)
        self.assertIn("'(-t --template -s --system)-t[", script)
        self.assertNotIn("{-C,--directory}", script)

    def test_fish_generator_output_and_syntax_invariants(self) -> None:
        """Verifies Fish script structure, quoted case wildcards, quoting safety, mutex rules, and balanced blocks."""
        script = generate_completion_script("fish", self.schema)
        self.assertIsInstance(script, str)
        self.assertIn("# Fish completion script for drift", script)
        self.assertIn("complete -c drift -f", script)
        self.assertIn("function __drift_packages", script)
        self.assertIn("function __drift_hooks", script)
        self.assertIn("function __drift_is_root", script)
        self.assertIn("function __drift_pos_count", script)
        self.assertIn("function __drift_not_seen_mutex", script)
        self.assertIn("function __drift_choices_rollback", script)
        self.assertIn("builtin realpath --", script)
        self.assertNotIn("__fish_use_subcommand", script)
        self.assertNotIn('echo "$', script)

        for cmd_name, cmd in self.schema.commands.items():
            if cmd.hidden:
                self.assertNotIn(f'-n "__drift_is_root" -a "{cmd_name}"', script)
            else:
                self.assertIn(f'-n "__drift_is_root" -a "{cmd_name}"', script)

        self.assertIn("-l from-tier -l from", script)
        self.assertIn("-l no-hooks -l no-hook", script)
        self.assertIn("-l clean -l no-cache", script)
        self.assertIn("prepare_source", script)
        self.assertIn("post_render", script)
        self.assertIn("symlink", script)
        self.assertIn("copy", script)

        # Fish syntax invariants:
        # 1. Wildcards in Fish `switch`/`case` MUST be quoted (unquoted `*` globs cwd) and must not use `?`
        self.assertIn("case '*'", script)
        self.assertIn("case '-*'", script)
        self.assertIn("case '--directory=*'", script)
        self.assertIn("case '-C*'", script)
        self.assertNotIn("case '*?*", script)
        self.assertNotIn("'-C'?*", script)
        for line in script.splitlines():
            s = line.strip()
            if s.startswith("case "):
                self.assertNotEqual(s, "case *", "Unquoted `case *` expands cwd files in Fish!")
                self.assertNotEqual(s, "case -*", "Unquoted `case -*` globs cwd files in Fish!")
        # 2. No duplicate -d flags on any single `complete` line and no `\'` inside double-quoted `-d "..."`
        for line in script.splitlines():
            stripped = line.strip()
            if stripped.startswith("complete "):
                self.assertLessEqual(stripped.count(" -d "), 1, f"Duplicate -d in Fish rule: {stripped}")
                if ' -d "' in stripped:
                    desc_part = stripped.split(' -d "', 1)[1].split('"', 1)[0]
                    self.assertNotIn("\\'", desc_part, f"Escaped single quote inside double quotes: {stripped}")
        # 3. Positional DIRECTORIES rule for `clone` must not have stray `-r`
        clone_dir_lines = [
            ln for ln in script.splitlines() if "__drift_using_command clone" in ln and "__fish_complete_directories" in ln
        ]
        self.assertEqual(len(clone_dir_lines), 1)
        self.assertNotIn(" -r ", clone_dir_lines[0])
        # 4. Mutex group condition emitted for `diff -t` and `diff -s`
        self.assertIn("__drift_not_seen_mutex -t --template -s --system", script)
        # 5. Balanced block openers vs `end`
        openers = 0
        ends = 0
        for line in script.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("if ") and s.endswith("; end"):
                continue
            first_word = s.split()[0]
            if first_word in ("function", "if", "for", "while", "switch"):
                openers += 1
            elif first_word == "end":
                ends += 1
        self.assertEqual(openers, ends, f"Unbalanced Fish blocks: openers={openers}, ends={ends}")

    def test_nushell_generator_output(self) -> None:
        """Verifies Nushell script uses export extern 'drift', Nu 0.99+ syntax, and never hijacks --help."""
        script = generate_completion_script("nu", self.schema)
        self.assertIsInstance(script, str)
        self.assertIn("# Nushell completion script for drift", script)
        self.assertIn('def "nu-complete drift-packages" [context: string]', script)
        self.assertIn('def "nu-complete drift-packages-install" [context: string]', script)
        self.assertIn('def "nu-complete drift-packages-render" [context: string]', script)
        self.assertIn('def "nu-complete drift-packages-enable" [context: string]', script)
        self.assertIn('def "nu-complete drift-hooks" [context: string]', script)
        self.assertIn('def "nu-complete drift-shells" []', script)
        self.assertIn('def "nu-complete drift-help-topics" []', script)
        self.assertIn('def "nu-complete drift-rollback-policies" []', script)
        self.assertIn('export extern "drift" [', script)
        self.assertNotIn('export extern "main"', script)
        self.assertNotIn("--help(-h)", script)
        # Must not use `get -o` (only added in Nushell 0.106; breaks Nu 0.99-0.105)
        self.assertNotIn("get -o", script)
        self.assertIn('export extern "drift deploy"', script)
        self.assertIn('export extern "drift status"', script)
        self.assertIn('export extern "drift complete"', script)
        self.assertNotIn('export extern "drift install"', script)
        self.assertIn('def "nu-complete drift-tiers" []', script)
        self.assertIn('--from: string@"nu-complete drift-tiers"', script)
        self.assertIn('--rollback: string@"nu-complete drift-rollback-policies"', script)
        self.assertIn("--directory(-C): directory", script)
        self.assertIn("--depth: int", script)
        self.assertIn("--timeout(-t): number", script)
        self.assertIn("--no-hook", script)
        self.assertIn("--force(-f)", script)
        self.assertIn('string@"nu-complete drift-packages"', script)
        self.assertIn('string@"nu-complete drift-hooks"', script)
        self.assertIn('string@"nu-complete drift-shells"', script)

    def test_supported_shells(self) -> None:
        """Verifies that all registered shells generate non-empty scripts."""
        for shell_choice in SHELLS:
            script = generate_completion_script(shell_choice.value)
            self.assertTrue(len(script) > 100)

    def test_invalid_shell_raises_error(self) -> None:
        """Verifies that requesting an unsupported or empty shell raises ValueError."""
        with self.assertRaises(ValueError) as ctx:
            generate_completion_script("powershell")
        self.assertIn("Unsupported shell 'powershell'", str(ctx.exception))

        with self.assertRaises(ValueError):
            generate_completion_script("")

    def test_resolve_live_shell_rejects_broken_stub(self) -> None:
        """Verifies _resolve_live_shell skips broken stubs (e.g. Windows System32\\bash.exe WSL stub)."""
        with patch("shutil.which", return_value=None):
            self.assertIsNone(_resolve_live_shell("bash"))

        stub_res = subprocess.CompletedProcess(
            args=["C:/Windows/System32/bash.exe", "--version"],
            returncode=1,
            stdout="Windows Subsystem for Linux has no installed distributions.",
            stderr="",
        )
        with patch("shutil.which", return_value="C:/Windows/System32/bash.exe"), patch(
            "subprocess.run", return_value=stub_res
        ):
            self.assertIsNone(_resolve_live_shell("bash"))

        ok_res = subprocess.CompletedProcess(
            args=["C:/Program Files/Git/bin/bash.exe", "--version"],
            returncode=0,
            stdout="GNU bash, version 5.2.0",
            stderr="",
        )
        with patch("shutil.which", return_value="C:/Program Files/Git/bin/bash.exe"), patch(
            "subprocess.run", return_value=ok_res
        ):
            self.assertEqual(_resolve_live_shell("bash"), "C:/Program Files/Git/bin/bash.exe")

    def test_live_bash_completion_execution(self) -> None:
        """Live-tests Bash completion under bash --norc --noprofile (Bash 3.2 + set -u + dotglob)."""
        bash_exe = _resolve_live_shell("bash")
        if not bash_exe:
            self.skipTest("working bash not installed")

        script = generate_completion_script("bash", self.schema)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            ws = _create_completion_test_workspace(td_path)
            bfile = td_path / "drift.bash"
            with open(bfile, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(script)

            syntax = subprocess.run(
                [bash_exe, "-n", bfile.as_posix()],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                syntax.returncode,
                0,
                f"bash -n ({bash_exe}) failed: stderr={syntax.stderr!r} stdout={syntax.stdout!r}",
            )

            marker_file = td_path / "pwned_marker"
            wsp = ws.as_posix()
            bash_driver = f"""
set -u
shopt -s dotglob
HOME={td_path.as_posix()!r}
cd {td_path.as_posix()!r}
source {bfile.as_posix()!r}

# 1. Source packages with custom source_directory, dotglob active (.hidden_pkg & backup excluded)
COMP_WORDS=(drift -C "{wsp}" render "")
COMP_CWORD=4
_drift_completion
printf "SRC:%s\\n" "${{COMPREPLY[*]}}"

# 2. Tilde expansion in -C ~/my workspace and root clustered -vC
COMP_WORDS=(drift -C "~/my workspace" render "")
COMP_CWORD=4
_drift_completion
printf "TILDE_SRC:%s\\n" "${{COMPREPLY[*]}}"

COMP_WORDS=(drift -vC "{wsp}" render "")
COMP_CWORD=4
_drift_completion
printf "ROOT_VC:%s\\n" "${{COMPREPLY[*]}}"

# 3. Tier-aware render, install (including dotted state.toml pkg), and enable (DEFAULT)
COMP_WORDS=(drift -C "{wsp}" stage "")
COMP_CWORD=4
_drift_completion
printf "RENDER:%s\\n" "${{COMPREPLY[*]}}"

COMP_WORDS=(drift -C "{wsp}" uninstall "")
COMP_CWORD=4
_drift_completion
printf "INSTALL:%s\\n" "${{COMPREPLY[*]}}"

COMP_WORDS=(drift -C "{wsp}" enable "")
COMP_CWORD=4
_drift_completion
printf "ENABLE:%s\\n" "${{COMPREPLY[*]}}"

# 4. Root -C <TAB> before subcommand offers directories
COMP_WORDS=(drift -C "{td_path.as_posix()}/my")
COMP_CWORD=2
_drift_completion
printf "ROOT_C:%s\\n" "${{COMPREPLY[*]}}"

# 5. --opt=val prefix completion (Bash 3.2 fallback without _init_completion)
COMP_WORDS=(drift deploy --rollback = a)
COMP_CWORD=4
_drift_completion
printf "ROLLBACK_EQ:%s\\n" "${{COMPREPLY[*]}}"

# 6. Mutex suppression on diff -t AND short-flag cluster diff -ty
COMP_WORDS=(drift diff -t -)
COMP_CWORD=3
_drift_completion
printf "DIFF_MUTEX:%s\\n" "${{COMPREPLY[*]}}"

COMP_WORDS=(drift diff -ty -)
COMP_CWORD=3
_drift_completion
printf "DIFF_CLUSTER:%s\\n" "${{COMPREPLY[*]}}"

# 7. Attached value short option (-mvim) must NOT swallow next package token
COMP_WORDS=(drift -C "{wsp}" render-commit -mvim "")
COMP_CWORD=5
_drift_completion
printf "ATTACHED_M:%s\\n" "${{COMPREPLY[*]}}"

# 8. -- delimiter switches to positional completion (and suppresses --opt=val)
COMP_WORDS=(drift -C "{wsp}" render -- "")
COMP_CWORD=5
_drift_completion
printf "AFTER_DD:%s\\n" "${{COMPREPLY[*]}}"

# 9. Compiled install hooks, quoted pkg, case-insensitive --from="Source", explicit --from install (no src leak),
#    and set -u safety on unknown_pkg (empty _files array)
COMP_WORDS=(drift -C "{wsp}" hook '"pkg_inst"' "")
COMP_CWORD=5
_drift_completion
printf "HOOK_INST:%s\\n" "${{COMPREPLY[*]}}"

COMP_WORDS=(drift -C "{wsp}" hook --from="Source" tmpl_pkg "")
COMP_CWORD=6
_drift_completion
printf "HOOK_TMPL:%s\\n" "${{COMPREPLY[*]}}"

COMP_WORDS=(drift -C "{wsp}" hook --from install tmpl_pkg "")
COMP_CWORD=7
_drift_completion
printf "HOOK_EXPLICIT_INST:%s\\n" "${{COMPREPLY[*]}}"

COMP_WORDS=(drift -C "{wsp}" hook unknown_pkg "")
COMP_CWORD=5
_drift_completion
printf "HOOK_UNKNOWN:%s\\n" "${{COMPREPLY[*]}}"

# 10. Custom IFS=$'\\n' must not break root option splitting
(
  IFS=$'\\n'
  COMP_WORDS=(drift -)
  COMP_CWORD=1
  _drift_completion
  printf "CUSTOM_IFS:%d\\n" "${{#COMPREPLY[@]}}"
)

# 11. Real command-injection payload (single directory without slashes) must NEVER execute
mkdir -p "{wsp}/custom_src/\$(touch\${{IFS}}pwned_marker)"
COMP_WORDS=(drift -C "{wsp}" render "")
COMP_CWORD=4
_drift_completion
printf "INJ_COUNT:%d\\n" "${{#COMPREPLY[@]}}"
"""
            res = subprocess.run(
                [bash_exe, "--norc", "--noprofile", "-c", bash_driver],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                res.returncode,
                0,
                f"Bash driver ({bash_exe}) failed: stderr={res.stderr!r} stdout={res.stdout!r}",
            )
            self.assertFalse(marker_file.exists(), "Command injection executed during Bash completion!")

            out = dict(line.split(":", 1) for line in res.stdout.splitlines() if ":" in line)
            self.assertEqual(set(out["SRC"].split()), {"pkg_src", "tmpl_pkg"})
            self.assertEqual(set(out["TILDE_SRC"].split()), {"pkg_src", "tmpl_pkg"})
            self.assertEqual(set(out["ROOT_VC"].split()), {"pkg_src", "tmpl_pkg"})
            self.assertEqual(set(out["RENDER"].split()), {"pkg_ren"})
            self.assertEqual(set(out["INSTALL"].split()), {"pkg_inst", "pkg_orphan", "dotted.pkg"})
            self.assertIn("DEFAULT", out["ENABLE"].split())
            self.assertIn("pkg_src", out["ENABLE"].split())
            self.assertNotIn("backup", out["ENABLE"].split())
            self.assertNotIn(".hidden_pkg", out["ENABLE"].split())
            self.assertIn("my workspace", out["ROOT_C"])
            self.assertEqual(set(out["ROLLBACK_EQ"].split()), {"auto", "always"})
            self.assertNotIn("-s", out["DIFF_MUTEX"].split())
            self.assertNotIn("--system", out["DIFF_MUTEX"].split())
            self.assertIn("--stat", out["DIFF_MUTEX"].split())
            self.assertNotIn("-s", out["DIFF_CLUSTER"].split())
            self.assertNotIn("--system", out["DIFF_CLUSTER"].split())
            self.assertEqual(set(out["ATTACHED_M"].split()), {"pkg_ren"})
            self.assertEqual(set(out["AFTER_DD"].split()), {"pkg_src", "tmpl_pkg"})
            self.assertTrue({"health", "deploy_check", "win_task"} <= set(out["HOOK_INST"].split()))
            self.assertTrue({"health", "reload", "lint", "check", "fmt"} <= set(out["HOOK_TMPL"].split()))
            self.assertNotIn("${DYN}", out["HOOK_TMPL"].split())
            self.assertNotIn("reload", out["HOOK_EXPLICIT_INST"].split())
            self.assertIn("health", out["HOOK_UNKNOWN"].split())
            self.assertGreater(int(out["CUSTOM_IFS"]), 2)

    def test_live_zsh_completion_execution(self) -> None:
        """Live-tests Zsh completion under extendedglob + NO_UNSET + GLOB_DOTS (matching real compsys)."""
        zsh_exe = _resolve_live_shell("zsh")
        if not zsh_exe:
            self.skipTest("working zsh not installed")

        script = generate_completion_script("zsh", self.schema)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            ws = _create_completion_test_workspace(td_path)
            ws_colon = _create_completion_test_workspace(td_path, name="ws:colon") if os.name != "nt" else None
            if check_can_symlink():
                sym_target = td_path / "ext_pkg_target"
                sym_target.mkdir()
                (ws / "custom_src" / "pkg_sym").symlink_to(sym_target)

            zfile = td_path / "_drift"
            with open(zfile, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(script)

            syntax = subprocess.run(
                [zsh_exe, "-n", zfile.as_posix()],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                syntax.returncode,
                0,
                f"zsh -n ({zsh_exe}) failed: stderr={syntax.stderr!r} stdout={syntax.stdout!r}",
            )

            wsp = ws.as_posix()
            if ws_colon is not None:
                wsp_colon_escaped = ws_colon.as_posix().replace(":", r"\:")
                colon_line = f'print -r -- "ROOT_COLON:$(_drift_find_workspace_root {wsp_colon_escaped!r})"\n'
            else:
                colon_line = ""
            zsh_driver = f"""
HOME={td_path.as_posix()!r}
compdef() {{ print -r -- "COMPDEF:$*"; }}
eval "$(cat {zfile.as_posix()!r})"
print -r -- "ROOT:$(_drift_find_workspace_root {wsp!r})"
print -r -- "ROOT_TILDE:$(_drift_find_workspace_root '~/my workspace')"
{colon_line}print -r -- "SRC:$(_drift_collect_dir_packages "$(_drift_ws_dir "{wsp}" source_directory src)" | tr "\\n" ",")"
print -r -- "STATE:$(_drift_collect_state_packages "{wsp}/install" | tr "\\n" ",")"
print -r -- "HOOK_INST:$(_drift_scan_custom_hooks_file "{wsp}/install/pkg_inst/.drift/drift_package.toml" | tr "\\n" ",")"
print -r -- "HOOK_TMPL:$(_drift_scan_custom_hooks_file "{wsp}/custom_src/tmpl_pkg/drift_package.envst.toml" | tr "\\n" ",")"
"""
            res = subprocess.run(
                [zsh_exe, "-f", "-u", "-o", "extendedglob", "-o", "GLOB_DOTS", "-c", zsh_driver],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                res.returncode,
                0,
                f"Zsh driver ({zsh_exe}) failed: stderr={res.stderr!r} stdout={res.stdout!r}",
            )
            out = dict(line.split(":", 1) for line in res.stdout.splitlines() if ":" in line)
            self.assertEqual(out["COMPDEF"], "_drift drift")
            self.assertEqual(out["ROOT"], wsp)
            self.assertEqual(out["ROOT_TILDE"], wsp)
            if ws_colon is not None:
                self.assertEqual(out["ROOT_COLON"], ws_colon.as_posix())
            expected_src = {"pkg_src", "tmpl_pkg"} | ({"pkg_sym"} if check_can_symlink() else set())
            self.assertEqual({x for x in out["SRC"].split(",") if x}, expected_src)
            self.assertEqual({x for x in out["STATE"].split(",") if x}, {"pkg_orphan", "dotted.pkg"})
            self.assertEqual({x for x in out["HOOK_INST"].split(",") if x}, {"deploy_check", "win_task"})
            self.assertEqual({x for x in out["HOOK_TMPL"].split(",") if x}, {"reload", "lint", "check", "fmt"})

    def test_live_fish_completion_execution(self) -> None:
        """Live-tests Fish script parsing & completion if fish is installed."""
        fish_exe = _resolve_live_shell("fish")
        if not fish_exe:
            self.skipTest("working fish not installed")

        script = generate_completion_script("fish", self.schema)
        with tempfile.TemporaryDirectory() as td:
            ffile = Path(td) / "drift.fish"
            with open(ffile, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(script)
            syntax = subprocess.run(
                [fish_exe, "-n", ffile.as_posix()],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                syntax.returncode,
                0,
                f"fish -n ({fish_exe}) failed: stderr={syntax.stderr!r} stdout={syntax.stdout!r}",
            )

    def test_live_nushell_completion_execution(self) -> None:
        """Live-tests Nushell sourcing, --help pass-through, ide-complete, embedded quotes, and dynamic completers."""
        nu_exe = _resolve_live_shell("nu")
        if not nu_exe:
            self.skipTest("working nu not installed")

        script = generate_completion_script("nu", self.schema)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            ws = _create_completion_test_workspace(td_path)
            nu_file = td_path / "drift.nu"
            with open(nu_file, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(script)

            wsp = ws.as_posix()
            nu_driver = f"""
source {nu_file.as_posix()!r}
let _h1 = (help drift)
let _h2 = (help drift deploy)
print ({{
  src: (nu-complete drift-packages 'drift -C "{wsp}" render ' | get value),
  src_eq_quote: (nu-complete drift-packages 'drift --directory="{wsp}" render ' | get value),
  src_c_attached: (nu-complete drift-packages 'drift -C"{wsp}" render ' | get value),
  tok_win: (_drift-tokenize "drift --directory='C:\\\\Users\\\\test\\\\my ws' render "),
  render: (nu-complete drift-packages-render 'drift -C "{wsp}" stage ' | get value),
  install: (nu-complete drift-packages-install 'drift -C "{wsp}" uninstall ' | get value),
  enable: (nu-complete drift-packages-enable 'drift -C "{wsp}" enable ' | get value),
  health_default: (nu-complete drift-packages-auto-from 'drift -C "{wsp}" health ' | get value),
  health_src: (nu-complete drift-packages-auto-from 'drift -C "{wsp}" health --from="Source" ' | get value),
  hook_pkgs: (nu-complete drift-packages-auto-from-all 'drift -C "{wsp}" hook ' | get value),
  hook_inst: (nu-complete drift-hooks 'drift -C "{wsp}" hook pkg_inst ' | get value),
  hook_tmpl: (nu-complete drift-hooks 'drift -C "{wsp}" hook --from="Source" tmpl_pkg ' | get value),
  hook_explicit_inst: (nu-complete drift-hooks 'drift -C "{wsp}" hook --from install tmpl_pkg ' | get value),
  hook_auto_fallback: (nu-complete drift-hooks 'drift -C "{wsp}" hook tmpl_pkg ' | get value),
}} | to json -r)
"""
            res = subprocess.run(
                [nu_exe, "--no-config-file", "-c", nu_driver],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                res.returncode,
                0,
                f"Nushell driver ({nu_exe}) failed: stderr={res.stderr!r} stdout={res.stdout!r}",
            )
            data = json.loads(res.stdout.strip())
            self.assertEqual(set(data["src"]), {"pkg_src", "tmpl_pkg"})
            self.assertEqual(set(data["src_eq_quote"]), {"pkg_src", "tmpl_pkg"})
            self.assertEqual(set(data["src_c_attached"]), {"pkg_src", "tmpl_pkg"})
            self.assertEqual(data["tok_win"], ["drift", r"--directory=C:\Users\test\my ws", "render"])
            self.assertEqual(set(data["render"]), {"pkg_ren"})
            self.assertEqual(set(data["install"]), {"pkg_inst", "pkg_orphan", "dotted.pkg"})
            self.assertEqual(set(data["enable"]), {"DEFAULT", "pkg_src", "tmpl_pkg"})
            self.assertEqual(set(data["health_default"]), {"pkg_inst", "pkg_orphan", "dotted.pkg"})
            self.assertEqual(set(data["health_src"]), {"pkg_src", "tmpl_pkg"})
            self.assertEqual(set(data["hook_pkgs"]), {"pkg_inst", "pkg_orphan", "dotted.pkg", "pkg_src", "tmpl_pkg"})
            self.assertTrue({"health", "deploy_check", "win_task"} <= set(data["hook_inst"]))
            self.assertTrue({"health", "reload", "lint", "check", "fmt"} <= set(data["hook_tmpl"]))
            self.assertNotIn("${DYN}", data["hook_tmpl"])
            self.assertNotIn("reload", data["hook_explicit_inst"])
            self.assertTrue({"health", "reload", "lint", "check", "fmt"} <= set(data["hook_auto_fallback"]))

            # Verify nu --ide-complete recognizes rollback choice completer
            probe = td_path / "probe.nu"
            probe_src = f"source {nu_file.as_posix()!r}\ndrift deploy --rollback "
            probe.write_text(probe_src, encoding="utf-8")
            ide = subprocess.run(
                [nu_exe, "--no-config-file", "--ide-complete", str(len(probe_src)), probe.as_posix()],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                ide.returncode,
                0,
                f"nu --ide-complete ({nu_exe}) failed: stderr={ide.stderr!r} stdout={ide.stdout!r}",
            )
            ide_data = json.loads(ide.stdout)
            self.assertEqual(set(ide_data["completions"]), {"auto", "always", "yes", "never", "no"})

            # Verify --help passes through to real drift executable (not hijacked by extern)
            if os.name != "nt":
                bin_dir = td_path / "bin"
                bin_dir.mkdir()
                fake_drift = bin_dir / "drift"
                fake_drift.write_text("#!/bin/sh\necho REAL_DRIFT:$*\n", encoding="utf-8")
                fake_drift.chmod(0o755)
                hp = subprocess.run(
                    [
                        nu_exe,
                        "--no-config-file",
                        "-c",
                        f"$env.PATH = ($env.PATH | prepend {bin_dir.as_posix()!r}); "
                        f"source {nu_file.as_posix()!r}; drift --help; drift deploy --help",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(hp.returncode, 0, f"Help pass-through failed: {hp.stderr}")
                self.assertIn("REAL_DRIFT:--help", hp.stdout)
                self.assertIn("REAL_DRIFT:deploy --help", hp.stdout)


class TestCompletionCLIAndOps(unittest.TestCase):
    """Test suite for CLI complete command, shell detection, XDG/OS paths, and atomic writes."""

    def setUp(self) -> None:
        self.schema = build_completion_schema()
        self._clean_xdg_env = {
            "XDG_DATA_HOME": "",
            "XDG_CONFIG_HOME": "",
            "BASH_COMPLETION_USER_DIR": "",
            "NU_VERSION": "",
            "FISH_VERSION": "",
            "ZSH_VERSION": "",
            "BASH_VERSION": "",
        }

    def test_cli_complete_command_argparse(self) -> None:
        """Verifies 'drift complete bash' and 'drift complete --json' via Argparse."""
        with patch("sys.stdout.write") as mock_stdout:
            run_argparse_cli(["complete", "bash"])
            output = "".join(call.args[0] for call in mock_stdout.call_args_list)
            self.assertIn("# Bash completion script for drift", output)

        with patch("sys.stdout.write") as mock_stdout:
            run_argparse_cli(["complete", "zsh", "--json"])
            output = "".join(call.args[0] for call in mock_stdout.call_args_list)
            data = json.loads(output)
            self.assertEqual(data["command"], "complete")
            self.assertEqual(data["status"], "SUCCESS")
            self.assertEqual(data["shell"], "zsh")
            self.assertIn("#compdef drift", data["script"])

    def test_cli_complete_command_typer(self) -> None:
        """Verifies 'drift complete fish' via Typer."""
        try:
            from typer.testing import CliRunner
            from drift.cli.typer_backend import app
        except ImportError:
            self.skipTest("typer not installed")

        runner = CliRunner()
        res = runner.invoke(app, ["complete", "fish"])
        self.assertEqual(res.exit_code, 0)
        self.assertIn("complete -c drift -f", res.output)

    def test_cli_complete_install_argparse(self) -> None:
        """Verifies 'drift complete zsh --install' writes LF-only 0o644 file and reports quoted fpath."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir).resolve()
            with patch.dict(os.environ, self._clean_xdg_env, clear=False), patch(
                "pathlib.Path.home", return_value=fake_home
            ), patch("sys.stdout.write") as mock_stdout:
                run_argparse_cli(["complete", "zsh", "--install"])
                output = "".join(call.args[0] for call in mock_stdout.call_args_list)
                self.assertIn("Installed zsh completion script to:", output)
                target_file = fake_home / ".local" / "share" / "zsh" / "site-functions" / "_drift"
                self.assertTrue(target_file.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(target_file.stat().st_mode), 0o644)
                raw_bytes = target_file.read_bytes()
                self.assertNotIn(b"\r\n", raw_bytes)
                self.assertIn("#compdef drift", raw_bytes.decode("utf-8"))

    def test_cli_complete_install_json(self) -> None:
        """Verifies 'drift complete fish --install --json' outputs JSON with installed list."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir).resolve()
            with patch.dict(os.environ, self._clean_xdg_env, clear=False), patch(
                "pathlib.Path.home", return_value=fake_home
            ), patch("sys.stdout.write") as mock_stdout:
                run_argparse_cli(["complete", "fish", "--install", "--json"])
                output = "".join(call.args[0] for call in mock_stdout.call_args_list)
                data = json.loads(output)
                self.assertEqual(data["status"], "SUCCESS")
                self.assertEqual(len(data["installed"]), 1)
                self.assertEqual(data["installed"][0]["shell"], "fish")
                fish_path = Path(data["installed"][0]["path"])
                self.assertTrue(fish_path.is_file())

    def test_cli_complete_install_all_shells(self) -> None:
        """Verifies 'drift complete --install' writes completion files for all supported shells."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir).resolve()
            with patch.dict(os.environ, self._clean_xdg_env, clear=False), patch(
                "pathlib.Path.home", return_value=fake_home
            ), patch.object(sys, "platform", "linux"), patch("sys.stdout.write") as mock_stdout:
                run_argparse_cli(["complete", "--install"])
                output = "".join(call.args[0] for call in mock_stdout.call_args_list)
                self.assertIn("Installed bash completion script to:", output)
                self.assertIn("Installed zsh completion script to:", output)
                self.assertIn("Installed fish completion script to:", output)
                self.assertIn("Installed nu completion script to:", output)

                bash_file = fake_home / ".local" / "share" / "bash-completion" / "completions" / "drift"
                zsh_file = fake_home / ".local" / "share" / "zsh" / "site-functions" / "_drift"
                fish_file = fake_home / ".config" / "fish" / "completions" / "drift.fish"
                nu_file = fake_home / ".config" / "nushell" / "autoload" / "drift.nu"

                self.assertTrue(bash_file.is_file())
                self.assertTrue(zsh_file.is_file())
                self.assertTrue(fish_file.is_file())
                self.assertTrue(nu_file.is_file())
                self.assertNotIn("Installed nushell completion script to:", output)
                self.assertIn("autoload", output)
                self.assertIn(f'source "{nu_file.as_posix()}"', output)

    def test_cli_complete_install_nushell_canonical_and_detection(self) -> None:
        """Verifies 'nu'/'nushell'/'NU' canonicalize to 'nu', install to autoload/drift.nu, and detect cleanly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir).resolve()
            with patch.dict(os.environ, self._clean_xdg_env, clear=False), patch(
                "pathlib.Path.home", return_value=fake_home
            ), patch.object(sys, "platform", "linux"):
                for shell_alias in ("nu", "nushell", "NU"):
                    with patch("sys.stdout.write") as mock_stdout:
                        run_argparse_cli(["complete", shell_alias, "--install"])
                        output = "".join(call.args[0] for call in mock_stdout.call_args_list)
                        self.assertIn("Installed nu completion script to:", output)
                        target_file = fake_home / ".config" / "nushell" / "autoload" / "drift.nu"
                        self.assertIn(f'source "{target_file.as_posix()}"', output)
                        self.assertTrue(target_file.is_file())
                        content = target_file.read_text(encoding="utf-8")
                        self.assertIn('export extern "drift" [', content)
                        self.assertIn('export extern "drift deploy"', content)

                # Active shell auto-detection via .stem.lower() (e.g. nu.exe)
                env_nu_exe = {**self._clean_xdg_env, "SHELL": "/usr/local/bin/nu.exe"}
                with patch.dict(os.environ, env_nu_exe, clear=False), patch("sys.stdout.write") as mock_stdout:
                    run_argparse_cli(["complete", "--json"])
                    data = json.loads("".join(call.args[0] for call in mock_stdout.call_args_list))
                    self.assertEqual(data["shell"], "nu")

                # Live session env vars take precedence over login $SHELL
                env_live_nu = {**self._clean_xdg_env, "SHELL": "/bin/bash", "NU_VERSION": "0.107.0"}
                with patch.dict(os.environ, env_live_nu, clear=False), patch("sys.stdout.write") as mock_stdout:
                    run_argparse_cli(["complete", "--json"])
                    data = json.loads("".join(call.args[0] for call in mock_stdout.call_args_list))
                    self.assertEqual(data["shell"], "nu")

    def test_completion_and_help_with_charmap_streams(self) -> None:
        """Verifies tab-completion and help output handle non-UTF8 charmap streams safely."""
        for sh in ["bash", "zsh", "fish", "nu"]:
            raw_buf = io.BytesIO()
            wrapper = io.TextIOWrapper(raw_buf, encoding="charmap", errors="strict")
            with patch.object(sys, "stdout", wrapper):
                run_argparse_cli(["complete", sh])
                wrapper.flush()
                output = raw_buf.getvalue().decode("utf-8")
                self.assertTrue(len(output) > 0)

        raw_buf = io.BytesIO()
        wrapper = io.TextIOWrapper(raw_buf, encoding="charmap", errors="strict")
        with patch.object(sys, "stdout", wrapper), patch("sys.stdout.isatty", return_value=False):
            run_argparse_cli(["help", "overall"])
            wrapper.flush()
            output = raw_buf.getvalue().decode("utf-8")
            self.assertIn("Drift", output)

    def test_completion_domain_helpers_xdg_os_precedence_and_atomic_writes(self) -> None:
        """Verifies XDG/OS path resolution, active shell precedence, atomic 0o644 LF writes, and model invariants."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir).resolve()
            with patch.dict(os.environ, self._clean_xdg_env, clear=False), patch(
                "pathlib.Path.home", return_value=fake_home
            ), patch.object(sys, "platform", "linux"):
                self.assertEqual(
                    get_default_completion_path("bash"),
                    fake_home / ".local" / "share" / "bash-completion" / "completions" / "drift",
                )
                self.assertEqual(
                    get_default_completion_path("zsh"),
                    fake_home / ".local" / "share" / "zsh" / "site-functions" / "_drift",
                )
                self.assertEqual(
                    get_default_completion_path("fish"),
                    fake_home / ".config" / "fish" / "completions" / "drift.fish",
                )
                self.assertEqual(
                    get_default_completion_path("nu"),
                    fake_home / ".config" / "nushell" / "autoload" / "drift.nu",
                )
                self.assertEqual(get_default_completion_path("nushell"), get_default_completion_path("nu"))
                self.assertEqual(get_default_completion_path(" ZSH "), get_default_completion_path("zsh"))
                with self.assertRaises(ValueError):
                    get_default_completion_path("cmd.exe")
                with self.assertRaises(ValueError):
                    get_default_completion_path("")

                # Relative XDG paths are ignored per XDG Base Directory Specification
                with patch.dict(
                    os.environ,
                    {**self._clean_xdg_env, "XDG_CONFIG_HOME": "relative/cfg", "XDG_DATA_HOME": "relative/data"},
                    clear=False,
                ):
                    self.assertEqual(
                        get_default_completion_path("fish"),
                        fake_home / ".config" / "fish" / "completions" / "drift.fish",
                    )
                    self.assertEqual(
                        get_default_completion_path("zsh"),
                        fake_home / ".local" / "share" / "zsh" / "site-functions" / "_drift",
                    )

                # Absolute XDG & BASH_COMPLETION_USER_DIR overrides
                custom_data = fake_home / "xdg data"
                custom_cfg = fake_home / "xdg cfg"
                custom_bash_dir = fake_home / "bash_comp"
                with patch.dict(
                    os.environ,
                    {
                        **self._clean_xdg_env,
                        "XDG_DATA_HOME": custom_data.as_posix(),
                        "XDG_CONFIG_HOME": custom_cfg.as_posix(),
                        "BASH_COMPLETION_USER_DIR": custom_bash_dir.as_posix(),
                    },
                    clear=False,
                ):
                    self.assertEqual(get_default_completion_path("bash"), custom_bash_dir / "completions" / "drift")
                    self.assertEqual(get_default_completion_path("zsh"), custom_data / "zsh" / "site-functions" / "_drift")
                    self.assertEqual(get_default_completion_path("fish"), custom_cfg / "fish" / "completions" / "drift.fish")
                    self.assertEqual(get_default_completion_path("nu"), custom_cfg / "nushell" / "autoload" / "drift.nu")

                    install_res = install_completion_scripts("ZSH", schema=self.schema)
                    self.assertEqual(len(install_res.installed), 1)
                    self.assertEqual(install_res.installed[0].shell, "zsh")
                    expected_fpath_dir = (custom_data / "zsh" / "site-functions").as_posix()
                    self.assertIn(f'fpath=("{expected_fpath_dir}" $fpath)', install_res.format_text())
                    self.assertEqual(
                        install_res.to_dict()["installed"][0]["path"],
                        install_res.installed[0].path.as_posix(),
                    )

                    # macOS & Windows honor absolute XDG_CONFIG_HOME for Nushell before OS defaults
                    with patch.object(sys, "platform", "darwin"):
                        self.assertEqual(
                            get_default_completion_path("nu"),
                            custom_cfg / "nushell" / "autoload" / "drift.nu",
                        )
                    with patch.object(sys, "platform", "win32"):
                        self.assertEqual(
                            get_default_completion_path("nu"),
                            custom_cfg / "nushell" / "autoload" / "drift.nu",
                        )

                # macOS & Windows default Nushell autoload paths when XDG_CONFIG_HOME is unset
                with patch.object(sys, "platform", "darwin"):
                    self.assertEqual(
                        get_default_completion_path("nu"),
                        fake_home / "Library" / "Application Support" / "nushell" / "autoload" / "drift.nu",
                    )
                fake_appdata = fake_home / "AppData" / "Roaming"
                with patch.object(sys, "platform", "win32"), patch.dict(
                    os.environ, {**self._clean_xdg_env, "APPDATA": fake_appdata.as_posix()}, clear=False
                ):
                    self.assertEqual(
                        get_default_completion_path("nu"),
                        fake_appdata / "nushell" / "autoload" / "drift.nu",
                    )

                # Atomic write refuses directory collisions
                fish_dest = get_default_completion_path("fish")
                fish_dest.mkdir(parents=True)
                with self.assertRaises(IsADirectoryError):
                    install_completion_scripts("fish", schema=self.schema)
                fish_dest.rmdir()

                # Atomic write cleans up orphan temp file if os.replace fails
                with patch("os.replace", side_effect=OSError("simulated replace failure")):
                    with self.assertRaises(OSError):
                        install_completion_scripts("fish", schema=self.schema)
                leftover_tmps = list(fish_dest.parent.glob("*.tmp"))
                self.assertEqual(leftover_tmps, [])

                # Atomic write replaces symlinks instead of clobbering their target and sets 0o644
                if check_can_symlink():
                    victim = fake_home / "victim.txt"
                    victim.write_text("KEEP_ME", encoding="utf-8")
                    bash_dest = get_default_completion_path("bash")
                    bash_dest.parent.mkdir(parents=True, exist_ok=True)
                    bash_dest.symlink_to(victim)
                    install_completion_scripts("bash", schema=self.schema)
                    self.assertFalse(bash_dest.is_symlink())
                    self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP_ME")
                    self.assertNotIn(b"\r\n", bash_dest.read_bytes())
                    if os.name != "nt":
                        self.assertEqual(stat.S_IMODE(bash_dest.stat().st_mode), 0o644)

        # Active shell precedence: live session vars beat login $SHELL
        for env_patch, expected in [
            ({"SHELL": "/bin/bash", "NU_VERSION": "0.107.0"}, "nu"),
            ({"SHELL": "/bin/bash", "FISH_VERSION": "3.7.0"}, "fish"),
            ({"SHELL": "/bin/bash", "ZSH_VERSION": "5.9"}, "zsh"),
            ({"SHELL": "/bin/zsh", "BASH_VERSION": "5.2.0"}, "bash"),
            ({"SHELL": " /bin/fish "}, "fish"),
            ({"SHELL": "/usr/bin/unknown_sh"}, "bash"),
        ]:
            with self.subTest(env_patch=env_patch):
                with patch.dict(os.environ, {**self._clean_xdg_env, **env_patch}, clear=False):
                    self.assertEqual(detect_active_shell(), expected)

        with patch.dict(os.environ, {**self._clean_xdg_env, "SHELL": "/bin/fish"}, clear=False):
            script_res = render_completion_script(None, schema=self.schema)
            self.assertEqual(script_res.shell, "fish")
            self.assertEqual(script_res.format_text(), script_res.script)

        # Multi-error validation on completion result models
        with self.assertRaises(ConfigError) as cm_entry:
            InstalledCompletionEntry(shell="", path="not_a_path")  # type: ignore[arg-type]
        self.assertIn("InstalledCompletionEntry.shell", str(cm_entry.exception))
        self.assertIn("InstalledCompletionEntry.path", str(cm_entry.exception))

        with self.assertRaises(ConfigError) as cm_script:
            CompletionScriptResult(shell="", script="")
        self.assertIn("CompletionScriptResult.shell", str(cm_script.exception))
        self.assertIn("CompletionScriptResult.script", str(cm_script.exception))

        with self.assertRaises(ConfigError) as cm_inst:
            CompletionInstallResult(command="", installed=["bad"])  # type: ignore[arg-type]
        self.assertIn("CompletionInstallResult.command", str(cm_inst.exception))
        self.assertIn("CompletionInstallResult.installed", str(cm_inst.exception))


if __name__ == "__main__":
    unittest.main()
