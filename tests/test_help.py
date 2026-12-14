import unittest
from io import StringIO
import sys
from unittest.mock import patch

from drift.cli import main
from drift.cli.argparse_backend import run_argparse_cli
from drift.cli.help_docs import get_help_page, print_help_document
from drift.core.constants import CONFIG_DIR_NAME, SECRETS_ENV_FILE_NAME


class TestHelpDocs(unittest.TestCase):
    def test_get_help_page_valid_topics(self) -> None:
        """Verifies that all valid help topics return appropriate documentation content."""
        # Default/None overall page
        overall = get_help_page(None)
        self.assertIn("Next-Gen Transactional Dotfile Manager", overall)
        self.assertIn("The Drift Data-Flow Loop", overall)

        # Explicit overall / overview topic
        self.assertEqual(get_help_page("overall"), overall)
        self.assertEqual(get_help_page("overview"), overall)

        # quickstart
        quickstart = get_help_page("quickstart")
        self.assertIn("Drift 5-Minute Quickstart (`drift help quickstart`)", quickstart)
        self.assertIn("drift init", quickstart)
        self.assertIn("drift add zsh ~/.zshrc", quickstart)
        self.assertIn("drift adopt zsh", quickstart)

        # hooks
        hooks_doc = get_help_page("hooks")
        self.assertIn("Package Lifecycle, Custom & Python Hooks (`drift help hooks`)", hooks_doc)
        self.assertIn("[hooks.custom.reload]", hooks_doc)
        self.assertIn("[hooks.windows]", hooks_doc)
        self.assertIn("configure_workspace(context)", hooks_doc)
        self.assertIn("configure_package(context)", hooks_doc)

        # package
        pkg = get_help_page("package")
        self.assertIn("The 'Package' Concept in Drift", pkg)
        self.assertIn("Lifecycle Hooks Matrix", pkg)

        # src
        src = get_help_page("src")
        self.assertIn("Declarative Source Directory: `src/`", src)
        self.assertIn("dot-` Prefix Translation", src)
        self.assertIn(".drift_keep", src)
        self.assertIn(".drift_ignore", src)

        # render
        render = get_help_page("render")
        self.assertIn("Sandbox Compilation & Render Directory: `render/`", render)

        # env
        env_doc = get_help_page("env")
        self.assertIn("Environment Variables, Facts & Execution Scoping (`drift help env`)", env_doc)
        self.assertIn("The 6-Tier Variable Precedence Model", env_doc)
        self.assertIn("use_env = false", env_doc)
        self.assertIn("Sticky Secret-Key Masking", env_doc)
        self.assertIn("Windows vs. Unix Case Semantics", env_doc)

        # install
        install = get_help_page("install")
        self.assertIn("Local State Database & Installation: `install/`", install)

        # deploy
        deploy = get_help_page("deploy")
        self.assertIn("Composite Deployment Pipeline (`drift deploy`)", deploy)
        self.assertIn("The 5-Step Composite Execution Pipeline", deploy)

        # drift_package.toml
        pkg_toml = get_help_page("drift_package.toml")
        self.assertIn("drift_package.toml Complete Configuration Reference", pkg_toml)
        self.assertIn("Lifecycle Hooks Execution Matrix", pkg_toml)

        # drift_package.toml fallback
        drift_pkg_toml = get_help_page("drift_package.toml")
        self.assertIn("drift_package.toml Complete Configuration Reference", drift_pkg_toml)

        # drift_workspace.toml
        drift_ws_toml = get_help_page("drift_workspace.toml")
        self.assertIn("drift_workspace.toml Complete Global Configuration Reference", drift_ws_toml)

        # ignore
        ignore_doc = get_help_page("ignore")
        self.assertIn("Drift Ignore Engine: Syntax and Integration", ignore_doc)

        # fcd
        fcd_doc = get_help_page("fcd")
        self.assertIn("Fully-Controlled Directories (FCDs): Tracking Active File Creation", fcd_doc)

        # workspace
        workspace_doc = get_help_page("workspace")
        self.assertIn("drift Workspace & Configuration Overrides", workspace_doc)
        self.assertIn("Configuration Merging & Python Hooks", workspace_doc)
        self.assertIn("Dynamic Python Workspace Hook", workspace_doc)
        self.assertIn(f"Environment Secret Vault (`{CONFIG_DIR_NAME}/{SECRETS_ENV_FILE_NAME}`)", workspace_doc)

        # health
        health_doc = get_help_page("health")
        self.assertIn("Drift Package Runtime Health Checks", health_doc)

        # rollback
        rollback_doc = get_help_page("rollback")
        self.assertIn("Transactional Rollback & Auto-Rollback Configuration (`drift rollback`)", rollback_doc)
        self.assertIn("auto_rollback", rollback_doc)
        self.assertIn("Write-Ahead Log", rollback_doc)

        # clone
        clone_doc = get_help_page("clone")
        self.assertIn("Drift Repository Cloning & Bootstrapping", clone_doc)

        # faq
        faq_doc = get_help_page("faq")
        self.assertIn("Drift Frequently Asked Questions & Troubleshooting (FAQ)", faq_doc)
        self.assertIn("drift deploy --force", faq_doc)
        self.assertIn("--no-hooks", faq_doc)

    def test_get_help_page_aliases(self) -> None:
        """Verifies that topic aliases map correctly to their canonical documentation pages."""
        pkg_toml = get_help_page("drift_package.toml")
        ws_toml = get_help_page("drift_workspace.toml")
        overall = get_help_page("overall")
        install = get_help_page("install")
        deploy = get_help_page("deploy")
        workspace = get_help_page("workspace")
        health = get_help_page("health")
        rollback = get_help_page("rollback")
        clone = get_help_page("clone")
        faq = get_help_page("faq")
        fcd = get_help_page("fcd")
        ignore = get_help_page("ignore")
        env_doc = get_help_page("env")
        quickstart = get_help_page("quickstart")
        hooks_doc = get_help_page("hooks")

        # package config aliases
        for alias in ("package_config", "pkg_config", "package-config", "pkg-config", "drift_package", "drift_package_toml", "package.toml", "pkg.toml"):
            self.assertEqual(get_help_page(alias), pkg_toml, f"Alias '{alias}' failed to resolve to drift_package.toml")

        # workspace config aliases
        for alias in ("workspace_config", "ws_config", "workspace-config", "ws-config", "drift_workspace", "drift_workspace_toml", "workspace.toml", "ws.toml", "drift.toml", "drift_toml"):
            self.assertEqual(get_help_page(alias), ws_toml, f"Alias '{alias}' failed to resolve to drift_workspace.toml")

        # other topic aliases
        self.assertEqual(get_help_page("arch"), overall)
        self.assertEqual(get_help_page("intro"), overall)
        for alias in ("start", "getting-started", "getting_started", "tutorial", "guide", "newbie"):
            self.assertEqual(get_help_page(alias), quickstart, f"Alias '{alias}' failed to resolve to quickstart")
        self.assertEqual(get_help_page("apply"), install)
        self.assertEqual(get_help_page("staging"), install)
        self.assertEqual(get_help_page("deployment"), deploy)
        self.assertEqual(get_help_page("ws"), workspace)
        self.assertEqual(get_help_page("secrets"), workspace)
        self.assertEqual(get_help_page("check"), health)
        self.assertEqual(get_help_page("probe"), health)
        for alias in (
            "hook",
            "hooks",
            "lifecycle",
            "lifecycle_hooks",
            "lifecycle-hooks",
            "custom_hooks",
            "custom-hooks",
            "python",
            "python_hooks",
            "python-hooks",
            "drift_workspace.py",
            "drift_package.py",
        ):
            self.assertEqual(get_help_page(alias), hooks_doc, f"Alias '{alias}' failed to resolve to hooks")
        for alias in ("auto_rollback", "auto-rollback", "wal", "recovery"):
            self.assertEqual(get_help_page(alias), rollback, f"Alias '{alias}' failed to resolve to rollback")
        self.assertEqual(get_help_page("migrate"), clone)
        self.assertEqual(get_help_page("troubleshooting"), faq)
        self.assertEqual(get_help_page("controlled_dirs"), fcd)
        self.assertEqual(get_help_page(".drift_ignore"), ignore)
        for alias in ("envs", "environment", "variables", "vars", "facts"):
            self.assertEqual(get_help_page(alias), env_doc, f"Alias '{alias}' failed to resolve to env")

    def test_get_help_page_invalid_topic_raises_error(self) -> None:
        """Verifies that querying an unknown/invalid help topic raises ValueError."""
        with self.assertRaises(ValueError) as context:
            get_help_page("invalid_topic")
        self.assertIn("Unknown help topic: 'invalid_topic'", str(context.exception))
        self.assertIn("'quickstart'", str(context.exception))
        self.assertIn("'hooks'", str(context.exception))
        self.assertIn("'fcd'", str(context.exception))
        self.assertIn("'ignore'", str(context.exception))
        self.assertIn("'workspace'", str(context.exception))
        self.assertIn("'deploy'", str(context.exception))
        self.assertIn("'rollback'", str(context.exception))
        self.assertIn("'env'", str(context.exception))
        self.assertIn("drift help --list", str(context.exception))

    @patch("sys.stdout.isatty")
    def test_print_help_document_falls_back_to_print_when_not_tty(self, mock_isatty) -> None:
        """Verifies that when output is not a TTY (tty=False), print_help_document writes directly to stdout."""
        mock_isatty.return_value = False

        stdout_capture = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout_capture

        try:
            print_help_document("package")
        finally:
            sys.stdout = original_stdout

        output = stdout_capture.getvalue()
        self.assertIn("The 'Package' Concept in Drift", output)

    @patch("sys.stdout.isatty", return_value=False)
    def test_cli_help_rollback_dual_backends(self, _mock_isatty) -> None:
        """Verifies `drift help rollback` across both Typer (`main`) and Argparse (`run_argparse_cli`) backends."""
        with patch("sys.stdout", StringIO()) as out_typer:
            main(["help", "rollback"])
            self.assertIn("Transactional Rollback & Auto-Rollback Configuration", out_typer.getvalue())

        with patch("sys.stdout", StringIO()) as out_argparse:
            run_argparse_cli(["help", "rollback"])
            self.assertIn("Transactional Rollback & Auto-Rollback Configuration", out_argparse.getvalue())

    @patch("sys.stdout.isatty", return_value=False)
    def test_cli_help_env_dual_backends(self, _mock_isatty) -> None:
        """Verifies `drift help env` across both Typer (`main`) and Argparse (`run_argparse_cli`) backends."""
        with patch("sys.stdout", StringIO()) as out_typer:
            main(["help", "env"])
            self.assertIn("Environment Variables, Facts & Execution Scoping", out_typer.getvalue())

        with patch("sys.stdout", StringIO()) as out_argparse:
            run_argparse_cli(["help", "env"])
            self.assertIn("Environment Variables, Facts & Execution Scoping", out_argparse.getvalue())

    def test_cli_help_raw_flag_dual_backends_bypasses_tty_renderers(self) -> None:
        """Verifies `drift help env --raw` prints raw Markdown directly even on a TTY across both CLI backends."""
        class _TtyStringIO(StringIO):
            def isatty(self) -> bool:
                return True

        with patch("drift.cli.help_docs._render_with_glow") as mock_glow, \
             patch("drift.cli.help_docs._render_with_rich") as mock_rich, \
             patch("pydoc.pager") as mock_pager:
            with patch("sys.stdout", _TtyStringIO()) as out_typer:
                main(["help", "env", "--raw"])
                self.assertIn("# 🌐 Environment Variables, Facts & Execution Scoping", out_typer.getvalue())
            with patch("sys.stdout", _TtyStringIO()) as out_argparse:
                run_argparse_cli(["help", "env", "--raw"])
                self.assertIn("# 🌐 Environment Variables, Facts & Execution Scoping", out_argparse.getvalue())
            mock_glow.assert_not_called()
            mock_rich.assert_not_called()
            mock_pager.assert_not_called()

    def test_tty_renderer_priority_glow_rich_pydoc_and_zipapp_fallback(self) -> None:
        """Verifies interactive TTY fallback chain: glow -p -> Rich Markdown pager -> pydoc.pager."""
        import os
        import types
        from pathlib import Path
        from unittest.mock import MagicMock
        from drift.cli.help_docs import _render_with_glow, _render_with_rich

        # 1. When glow is available and succeeds, print_help_document invokes glow -p <md_file> and stops
        with patch("sys.stdout.isatty", return_value=True), \
             patch("shutil.which", return_value="/usr/bin/glow"), \
             patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run, \
             patch("drift.cli.help_docs._render_with_rich") as mock_rich, \
             patch("pydoc.pager") as mock_pager:
            print_help_document("env")
            mock_run.assert_called_once()
            args = mock_run.call_args.args[0]
            self.assertEqual(args[0], "/usr/bin/glow")
            self.assertEqual(args[1], "-p")
            self.assertTrue(args[2].endswith("env.md"))
            mock_rich.assert_not_called()
            mock_pager.assert_not_called()

        # 2. _render_with_glow falls back to a temporary .md file when no on-disk file exists (zipapp mode)
        captured_tmp: list[str] = []

        def _fake_glow(cmd: list[str], **_kwargs: object) -> MagicMock:
            captured_tmp.append(Path(cmd[2]).read_text(encoding="utf-8"))
            return MagicMock(returncode=0)

        with patch("shutil.which", return_value="/usr/bin/glow"), \
             patch("subprocess.run", side_effect=_fake_glow):
            self.assertTrue(_render_with_glow("# Zipapp Doc\n", file_path=Path("/nonexistent/help.md")))
            self.assertEqual(captured_tmp, ["# Zipapp Doc\n"])

        # 3. When glow is absent (or fails), print_help_document falls back to Rich Markdown pager
        with patch("sys.stdout.isatty", return_value=True), \
             patch("drift.cli.help_docs._render_with_glow", return_value=False), \
             patch("drift.cli.help_docs._render_with_rich", return_value=True) as mock_rich, \
             patch("pydoc.pager") as mock_pager:
            print_help_document("env")
            mock_rich.assert_called_once()
            mock_pager.assert_not_called()

        # 4. _render_with_rich uses styles=True on POSIX and styles=False on Windows without PAGER/less
        pager_styles: list[bool] = []
        rendered_objs: list[object] = []

        class _FakeConsole:
            def pager(self, *, styles: bool = False):
                pager_styles.append(styles)
                from contextlib import nullcontext
                return nullcontext()

            def print(self, obj: object) -> None:
                rendered_objs.append(obj)

        class _FakeMarkdown:
            def __init__(self, text: str) -> None:
                self.text = text

        fake_rich = types.ModuleType("rich")
        fake_rich_console = types.ModuleType("rich.console")
        fake_rich_markdown = types.ModuleType("rich.markdown")
        setattr(fake_rich_console, "Console", _FakeConsole)
        setattr(fake_rich_markdown, "Markdown", _FakeMarkdown)

        with patch.dict(
            sys.modules,
            {"rich": fake_rich, "rich.console": fake_rich_console, "rich.markdown": fake_rich_markdown},
        ):
            with patch.object(sys, "platform", "linux"):
                self.assertTrue(_render_with_rich("# Linux Doc"))
            with patch.object(sys, "platform", "win32"), \
                 patch.dict(os.environ, {}, clear=True), \
                 patch("shutil.which", return_value=None):
                self.assertTrue(_render_with_rich("# Win Doc"))
        self.assertEqual(pager_styles, [True, False])
        self.assertEqual(len(rendered_objs), 2)

        # 5. When both glow and Rich are unavailable, print_help_document falls back to pydoc.pager
        with patch("sys.stdout.isatty", return_value=True), \
             patch("drift.cli.help_docs._render_with_glow", return_value=False), \
             patch("drift.cli.help_docs._render_with_rich", return_value=False), \
             patch("pydoc.pager") as mock_pager:
            print_help_document("env")
            mock_pager.assert_called_once()
            self.assertIn("Environment Variables, Facts & Execution Scoping", mock_pager.call_args.args[0])

    def test_cli_help_list_and_new_topics_dual_backends(self) -> None:
        """Verifies `drift help --list` / `-l`, `quickstart`, and `hooks` across both Typer and Argparse backends."""
        from drift.cli.help_docs import HELP_TOPIC_GROUPS
        from drift.cli.schema import HELP_TOPICS

        # Schema HELP_TOPICS and categorized HELP_TOPIC_GROUPS stay strictly synchronized
        schema_names = {c.value for c in HELP_TOPICS}
        grouped_names = {name for _cat, entries in HELP_TOPIC_GROUPS for name, _desc in entries}
        self.assertEqual(schema_names, grouped_names)

        with patch("sys.stdout", StringIO()) as out_typer:
            main(["help", "--list"])
            typer_text = out_typer.getvalue()
            self.assertIn("Getting Started:", typer_text)
            self.assertIn("quickstart", typer_text)
            self.assertIn("hooks", typer_text)

        with patch("sys.stdout", StringIO()) as out_argparse:
            run_argparse_cli(["help", "-l"])
            self.assertEqual(out_argparse.getvalue(), typer_text)

        with patch("sys.stdout.isatty", return_value=False):
            for topic, expected in (
                ("quickstart", "Drift 5-Minute Quickstart"),
                ("hooks", "Package Lifecycle, Custom & Python Hooks"),
            ):
                with patch("sys.stdout", StringIO()) as out_t:
                    main(["help", topic])
                    self.assertIn(expected, out_t.getvalue())
                with patch("sys.stdout", StringIO()) as out_a:
                    run_argparse_cli(["help", topic])
                    self.assertIn(expected, out_a.getvalue())

    def test_all_help_docs_are_terminal_friendly_markdown(self) -> None:
        """Guards against raw LaTeX arrows, GitHub alerts, leaked internal symbols, and overly wide tables across help_docs/*.md."""
        import re
        from pathlib import Path
        from drift.cli.help_docs import HELP_TOPIC_ALIASES

        bad_pattern = re.compile(
            r"\\rightarrow|\\leftarrow|\[!(?:NOTE|TIP|WARNING|IMPORTANT|CAUTION)\]"
            r"|\(F\d+\)|repair_drift_workspace|assert_required_package_dependencies_exist"
            r"|assert_no_broken_dependencies_on_uninstall"
        )
        help_dir = Path(__file__).resolve().parent.parent / "src" / "drift" / "cli" / "help_docs"
        md_files = sorted(help_dir.glob("*.md"))
        self.assertTrue(md_files)
        for md_file in md_files:
            text = md_file.read_text(encoding="utf-8")
            self.assertIsNone(
                bad_pattern.search(text),
                f"{md_file.name} contains terminal-unfriendly syntax or leaked internal identifiers",
            )
            for idx, line in enumerate(text.splitlines(), start=1):
                if line.strip().startswith("|"):
                    self.assertLessEqual(
                        len(line),
                        100,
                        f"{md_file.name}:{idx} Markdown table row is too wide ({len(line)} chars) for 80-col terminals",
                    )
        # Every canonical topic in HELP_TOPIC_ALIASES loads cleanly
        for stem in sorted(set(HELP_TOPIC_ALIASES.values())):
            self.assertTrue(get_help_page(stem).strip())


if __name__ == "__main__":
    unittest.main()
