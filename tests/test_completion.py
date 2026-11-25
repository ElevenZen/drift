"""Unit tests for Drift shell tab-completion generators (Bash, Zsh, Fish)."""

import unittest
from drift.cli.schema import build_completion_schema, SHELLS
from drift.cli.completion import (
    BashGenerator,
    ZshGenerator,
    FishGenerator,
    NushellGenerator,
    generate_completion_script,
)


class TestCompletionGenerators(unittest.TestCase):
    """Test suite verifying compilation of shell tab-completion scripts."""

    def setUp(self):
        self.schema = build_completion_schema()

    def test_enable_disable_in_all_shells(self):
        """Verifies enable/disable commands and their --local/--dry-run flags appear in every shell script."""
        for cmd in ("enable", "disable"):
            spec = self.schema.commands[cmd]
            self.assertEqual(spec.positionals[0].nargs, "+")
            flags = {f for opt in spec.options for f in opt.flags}
            self.assertTrue({"--local", "-n", "--dry-run"} <= flags)
        for shell in ("bash", "zsh", "fish", "nu"):
            with self.subTest(shell=shell):
                script = generate_completion_script(shell, self.schema)
                self.assertIn("enable", script)
                self.assertIn("disable", script)
                self.assertTrue("--local" in script or "-l local" in script)
                self.assertNotIn("\\'DEFAULT\\'", script)

    def test_bash_generator_output(self):
        """Verifies Bash script generation and structural components."""
        script = generate_completion_script("bash", self.schema)
        self.assertIsInstance(script, str)
        self.assertIn("# Bash completion script for drift", script)
        self.assertIn("_drift_packages()", script)
        self.assertIn("_drift_completion()", script)
        self.assertIn("complete -F _drift_completion drift", script)

        # Check that all visible subcommands are present and hidden stubs are excluded
        for cmd_name, cmd in self.schema.commands.items():
            if cmd.hidden:
                self.assertNotIn(f'"{cmd_name}"', script)
            else:
                self.assertIn(f'"{cmd_name}"', script)

        # Check options
        self.assertNotIn("--no-git-root", script)
        self.assertIn("--json", script)
        self.assertIn("--verbose", script)

    def test_zsh_generator_output(self):
        """Verifies Zsh script generation with interactive descriptions."""
        script = generate_completion_script("zsh", self.schema)
        self.assertIsInstance(script, str)
        self.assertIn("#compdef drift", script)
        self.assertIn("_drift_packages()", script)
        self.assertIn("_drift()", script)
        self.assertIn("_arguments", script)
        self.assertIn("_describe", script)

        # Check that visible subcommands with descriptions are present and hidden stubs are excluded
        for cmd_name, cmd in self.schema.commands.items():
            if cmd.hidden:
                self.assertNotIn(f"                '{cmd_name}:", script)
            else:
                self.assertIn(f"                '{cmd_name}:", script)

        # Check that choice helper functions were generated
        self.assertIn("_drift_hook_name_choices()", script)
        self.assertIn("_drift_topic_choices()", script)
        self.assertIn("prepare_source", script)
        self.assertIn("post_render", script)

        # Check that option specs are formatted individually without unexpanded braces
        self.assertIn("'(-C --directory)-C[", script)
        self.assertIn("'(-C --directory)--directory[", script)
        self.assertNotIn("{-C,--directory}", script)

    def test_fish_generator_output(self):
        """Verifies Fish script generation with declarative complete rules."""
        script = generate_completion_script("fish", self.schema)
        self.assertIsInstance(script, str)
        self.assertIn("# Fish completion script for drift", script)
        self.assertIn("complete -c drift -f", script)
        self.assertIn("function __drift_packages", script)
        self.assertIn("__fish_use_subcommand", script)

        # Check that visible subcommands are present and hidden stubs are excluded
        for cmd_name, cmd in self.schema.commands.items():
            if cmd.hidden:
                self.assertNotIn(f'-n "__fish_use_subcommand" -a "{cmd_name}"', script)
            else:
                self.assertIn(f'-n "__fish_use_subcommand" -a "{cmd_name}"', script)

        # Secondary long-option aliases are emitted in Fish
        self.assertIn("-l from-tier -l from", script)
        self.assertIn("-l no-hooks -l no-hook", script)
        self.assertIn("-l clean -l no-cache", script)

        # Check that fixed choices with descriptions are present
        self.assertIn("prepare_source", script)
        self.assertIn("post_render", script)
        self.assertIn("symlink", script)
        self.assertIn("copy", script)

    def test_nushell_generator_output(self):
        """Verifies Nushell script generation with typed extern declarations and custom completers."""
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        script = generate_completion_script("nu", self.schema)
        self.assertIsInstance(script, str)
        self.assertIn("# Nushell completion script for drift", script)
        self.assertIn('def "nu-complete drift-packages" []', script)
        self.assertIn('def "nu-complete drift-shells" []', script)
        self.assertIn('def "nu-complete drift-help-topics" []', script)
        self.assertIn('export extern "main"', script)
        self.assertIn('export extern "drift deploy"', script)
        self.assertIn('export extern "drift status"', script)
        self.assertIn('export extern "drift complete"', script)
        self.assertNotIn('export extern "drift install"', script)
        self.assertIn('def "nu-complete drift-tiers" []', script)
        self.assertIn('--from: string@"nu-complete drift-tiers"', script)
        self.assertIn('--no-hook', script)
        self.assertIn('--force(-f)', script)
        self.assertIn('string@"nu-complete drift-packages"', script)
        self.assertIn('string@"nu-complete drift-shells"', script)

        # If nu executable is present in PATH, verify it compiles cleanly without errors
        if shutil.which("nu"):
            with tempfile.TemporaryDirectory() as td:
                drift_nu = Path(td) / "drift.nu"
                drift_nu.write_text(script)
                res = subprocess.run(["nu", "-c", f"use {drift_nu} *; help drift; help drift deploy"], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"Nushell parse error: {res.stderr}")

    def test_supported_shells(self):
        """Verifies that all registered shells generate non-empty scripts."""
        for shell_choice in SHELLS:
            script = generate_completion_script(shell_choice.value)
            self.assertTrue(len(script) > 100)

    def test_invalid_shell_raises_error(self):
        """Verifies that requesting an unsupported shell raises ValueError."""
        with self.assertRaises(ValueError) as ctx:
            generate_completion_script("powershell")
        self.assertIn("Unsupported shell 'powershell'", str(ctx.exception))

    def test_cli_complete_command_argparse(self):
        """Verifies 'drift complete bash' and 'drift complete --json' via Argparse."""
        import json
        from unittest.mock import patch
        from drift.cli.argparse_backend import run_argparse_cli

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

    def test_cli_complete_command_typer(self):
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

    def test_cli_complete_install_argparse(self):
        """Verifies 'drift complete zsh --install' writes file and reports path."""
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from drift.cli.argparse_backend import run_argparse_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            with patch("pathlib.Path.home", return_value=fake_home):
                with patch("sys.stdout.write") as mock_stdout:
                    run_argparse_cli(["complete", "zsh", "--install"])
                    output = "".join(call.args[0] for call in mock_stdout.call_args_list)
                    self.assertIn("Installed zsh completion script to:", output)
                    target_file = fake_home / ".local" / "share" / "zsh" / "site-functions" / "_drift"
                    self.assertTrue(target_file.is_file())
                    content = target_file.read_text(encoding="utf-8")
                    self.assertIn("#compdef drift", content)

    def test_cli_complete_install_json(self):
        """Verifies 'drift complete fish --install --json' outputs JSON with installed list."""
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from drift.cli.argparse_backend import run_argparse_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            with patch("pathlib.Path.home", return_value=fake_home):
                with patch("sys.stdout.write") as mock_stdout:
                    run_argparse_cli(["complete", "fish", "--install", "--json"])
                    output = "".join(call.args[0] for call in mock_stdout.call_args_list)
                    data = json.loads(output)
                    self.assertEqual(data["status"], "SUCCESS")
                    self.assertEqual(len(data["installed"]), 1)
                    self.assertEqual(data["installed"][0]["shell"], "fish")
                    fish_path = Path(data["installed"][0]["path"])
                    self.assertTrue(fish_path.is_file())

    def test_cli_complete_install_all_shells(self):
        """Verifies 'drift complete --install' writes completion files for all supported shells."""
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from drift.cli.argparse_backend import run_argparse_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            with patch("pathlib.Path.home", return_value=fake_home):
                with patch("sys.stdout.write") as mock_stdout:
                    run_argparse_cli(["complete", "--install"])
                    output = "".join(call.args[0] for call in mock_stdout.call_args_list)
                    self.assertIn("Installed bash completion script to:", output)
                    self.assertIn("Installed zsh completion script to:", output)
                    self.assertIn("Installed fish completion script to:", output)
                    self.assertIn("Installed nu completion script to:", output)

                    bash_file = fake_home / ".local" / "share" / "bash-completion" / "completions" / "drift"
                    zsh_file = fake_home / ".local" / "share" / "zsh" / "site-functions" / "_drift"
                    fish_file = fake_home / ".config" / "fish" / "completions" / "drift.fish"
                    nu_file = fake_home / ".config" / "nushell" / "completions" / "drift.nu"

                    self.assertTrue(bash_file.is_file())
                    self.assertTrue(zsh_file.is_file())
                    self.assertTrue(fish_file.is_file())
                    self.assertTrue(nu_file.is_file())
                    self.assertNotIn("Installed nushell completion script to:", output)
                    self.assertIn("use ~/.config/nushell/completions/drift.nu *", output)

    def test_cli_complete_install_nushell(self):
        """Verifies 'drift complete nu --install' and 'drift complete nushell --install' write to standard nushell path and emit config.nu hint."""
        import json
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from drift.cli.argparse_backend import run_argparse_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            with patch("pathlib.Path.home", return_value=fake_home):
                for shell_alias in ("nu", "nushell"):
                    with patch("sys.stdout.write") as mock_stdout:
                        run_argparse_cli(["complete", shell_alias, "--install"])
                        output = "".join(call.args[0] for call in mock_stdout.call_args_list)
                        self.assertIn(f"Installed {shell_alias} completion script to:", output)
                        self.assertIn("use ~/.config/nushell/completions/drift.nu *", output)
                        target_file = fake_home / ".config" / "nushell" / "completions" / "drift.nu"
                        self.assertTrue(target_file.is_file())
                        content = target_file.read_text(encoding="utf-8")
                        self.assertIn('export extern "main"', content)
                        self.assertIn('export extern "drift deploy"', content)

                # Verify active shell auto-detection via .stem.lower() (e.g. nu.exe) and NU_VERSION fallback
                with patch.dict(os.environ, {"SHELL": "/usr/local/bin/nu.exe"}, clear=False):
                    with patch("sys.stdout.write") as mock_stdout:
                        run_argparse_cli(["complete", "--json"])
                        data = json.loads("".join(call.args[0] for call in mock_stdout.call_args_list))
                        self.assertEqual(data["shell"], "nu")

                with patch.dict(os.environ, {"SHELL": "", "NU_VERSION": "0.101.0"}, clear=False):
                    with patch("sys.stdout.write") as mock_stdout:
                        run_argparse_cli(["complete", "--json"])
                        data = json.loads("".join(call.args[0] for call in mock_stdout.call_args_list))
                        self.assertEqual(data["shell"], "nu")

    def test_completion_and_help_with_charmap_streams(self):
        """Verifies that tab-completion generation and help documentation execution handle non-UTF8 charmap streams safely without UnicodeEncodeError."""
        import io
        import sys
        from unittest.mock import patch
        from drift.cli.argparse_backend import run_argparse_cli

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
        with patch.object(sys, "stdout", wrapper):
            with patch("sys.stdout.isatty", return_value=False):
                run_argparse_cli(["help", "overall"])
                wrapper.flush()
                output = raw_buf.getvalue().decode("utf-8")
                self.assertIn("Drift", output)

    def test_completion_domain_helpers_and_result_models(self):
        """Verifies get_default_completion_path, detect_active_shell, render/install helpers, and result model validation."""
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from drift.core.exceptions import ConfigError
        from drift.cli.completion import (
            CompletionInstallResult,
            CompletionScriptResult,
            InstalledCompletionEntry,
            detect_active_shell,
            get_default_completion_path,
            install_completion_scripts,
            render_completion_script,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir).resolve()
            with patch("pathlib.Path.home", return_value=fake_home):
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
                    fake_home / ".config" / "nushell" / "completions" / "drift.nu",
                )
                self.assertEqual(get_default_completion_path("nushell"), get_default_completion_path("nu"))
                with self.assertRaises(ValueError):
                    get_default_completion_path("cmd.exe")

                install_res = install_completion_scripts("zsh", schema=self.schema)
                self.assertEqual(len(install_res.installed), 1)
                self.assertEqual(install_res.installed[0].shell, "zsh")
                self.assertIn("fpath=(~/.local/share/zsh/site-functions $fpath)", install_res.format_text())
                self.assertEqual(install_res.to_dict()["installed"][0]["path"], install_res.installed[0].path.as_posix())

        with patch.dict(os.environ, {"SHELL": "/bin/fish", "NU_VERSION": ""}, clear=False):
            self.assertEqual(detect_active_shell(), "fish")
            script_res = render_completion_script(None, schema=self.schema)
            self.assertEqual(script_res.shell, "fish")
            self.assertEqual(script_res.format_text(), script_res.script)

        with patch.dict(os.environ, {"SHELL": "/usr/bin/unknown_sh", "NU_VERSION": ""}, clear=False):
            self.assertEqual(detect_active_shell(), "bash")

        # Multi-error validation on frozen completion models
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

