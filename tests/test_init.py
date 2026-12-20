import os
import sys
import tempfile
import unittest
import subprocess
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from drift.utils.git_utils import (
    is_git_tracked,
    is_bare_repository,
    is_detached_head,
    is_merge_or_rebase_in_progress,
    git_init_repo,
    append_to_gitignore,
)
from drift.core.constants import (
    STATE_REGISTRY_FILE_NAME,
)
from drift.primitives.workspace_init import (
    init_drift_workspace,
)
from drift.cli import main
from drift.cli.argparse_backend import run_argparse_cli
from tests.test_utils import TestCaseUtilityMixin


class TestInitWorkspace(TestCaseUtilityMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_init_in_empty_non_git_directory(self) -> None:
        """Verifies that init works in an empty directory that is not tracked by Git.

        It should initialize a main Git repo, then set up the workspace.
        """
        init_drift_workspace(self.drift_root)

        # Check main git repo was initialized
        self.assertTrue(os.path.isdir(os.path.join(self.drift_root, ".git")))

        # Check `.gitignore` was created and contains folders to ignore
        gitignore_path = os.path.join(self.drift_root, ".gitignore")
        self.assertTrue(os.path.isfile(gitignore_path))
        with open(gitignore_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("render/", content)
        self.assertIn("install/", content)
        self.assertIn("__pycache__/", content)
        self.assertIn("*.py[cod]", content)
        self.assertIn(".venv/", content)
        self.assertIn("*.swp", content)
        self.assertIn(".DS_Store", content)

        # Check render and install sub-repos exist with .git and .gitignore
        self.assertTrue(os.path.isdir(os.path.join(self.drift_root, "render", ".git")))
        self.assertTrue(os.path.isdir(os.path.join(self.drift_root, "install", ".git")))

        render_gitignore = os.path.join(self.drift_root, "render", ".gitignore")
        install_gitignore = os.path.join(self.drift_root, "install", ".gitignore")
        self.assertTrue(os.path.isfile(render_gitignore))
        self.assertTrue(os.path.isfile(install_gitignore))

        with open(render_gitignore, "r", encoding="utf-8") as f:
            render_gi_content = f.read()
        self.assertIn("*.swp", render_gi_content)
        self.assertIn(".DS_Store", render_gi_content)
        self.assertIn("__pycache__/", render_gi_content)
        self.assertIn("*.py[cod]", render_gi_content)

        # Verify git check-ignore respects the internal .gitignore
        res_render = subprocess.run(["git", "check-ignore", "test.swp"], cwd=self.drift_root / "render", capture_output=True, text=True)
        self.assertEqual(res_render.returncode, 0)
        res_render_pyc = subprocess.run(["git", "check-ignore", "module.pyc"], cwd=self.drift_root / "render", capture_output=True, text=True)
        self.assertEqual(res_render_pyc.returncode, 0)
        res_install = subprocess.run(["git", "check-ignore", "#autosave#"], cwd=self.drift_root / "install", capture_output=True, text=True)
        self.assertEqual(res_install.returncode, 0)
        res_install_pyc = subprocess.run(["git", "check-ignore", "__pycache__/foo.pyc"], cwd=self.drift_root / "install", capture_output=True, text=True)
        self.assertEqual(res_install_pyc.returncode, 0)

        # Check config/drift_workspace.toml template was created
        config_file = os.path.join(self.drift_root, "config", "drift_workspace.toml")
        self.assertTrue(os.path.isfile(config_file))
        with open(config_file, "r", encoding="utf-8") as f:
            drift_toml = f.read()
        self.assertIn("[workspace]", drift_toml)
        self.assertIn("source_directory = \"src\"", drift_toml)
        self.assertIn("default_install_method = \"symlink\"", drift_toml)

        # Check config/drift_workspace.local.toml template was created
        local_config_file = os.path.join(self.drift_root, "config", "drift_workspace.local.toml")
        self.assertTrue(os.path.isfile(local_config_file))

        # Check config/drift_workspace.py hook template was created
        workspace_hook_file = os.path.join(self.drift_root, "config", "drift_workspace.py")
        self.assertTrue(os.path.isfile(workspace_hook_file))
        with open(workspace_hook_file, "r", encoding="utf-8") as f:
            hook_content = f.read()
        self.assertIn("def configure_workspace(context: WorkspaceHookContext)", hook_content)
        self.assertIn("WorkspaceHookContext", hook_content)

        # Check config/secrets.env template was created and is gitignored
        secrets_file = os.path.join(self.drift_root, "config", "secrets.env")
        self.assertTrue(os.path.isfile(secrets_file))
        res = subprocess.run(["git", "check-ignore", "config/secrets.env"], cwd=self.drift_root, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("config/secrets.env", res.stdout.strip())

        # Check mustache.envst.json and jinja2.mustache.json were created
        mustache_json = os.path.join(self.drift_root, "config", "mustache.envst.json")
        self.assertTrue(os.path.isfile(mustache_json))
        jinja2_json = os.path.join(self.drift_root, "config", "jinja2.mustache.json")
        self.assertTrue(os.path.isfile(jinja2_json))

        # Check install/state.toml was created with current syntax_version
        from drift.core.constants import (
            CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION,
            get_default_state_registry_content,
        )
        state_file = os.path.join(self.drift_root, "install", "state.toml")
        self.assertTrue(os.path.isfile(state_file))
        with open(state_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), get_default_state_registry_content())

        # Check src directory was created
        self.assertTrue(os.path.isdir(os.path.join(self.drift_root, "src")))

        # Check initialized workspace config parses cleanly with expected syntax_version and default engine use_env settings
        from drift.config.workspace_config import WorkspaceConfig
        ws_cfg = WorkspaceConfig.from_workspace_dir(self.drift_root)
        self.assertEqual(ws_cfg.syntax_version, CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION)
        self.assertTrue(ws_cfg.render_engine_configs["envsubst"].use_env)
        self.assertFalse(ws_cfg.render_engine_configs["mustache"].use_env)
        self.assertFalse(ws_cfg.render_engine_configs["jinja2"].use_env)

    def test_init_in_non_empty_non_git_directory_raises_error(self) -> None:
        """Verifies that init in a non-empty, non-git directory raises an error."""
        # Create a dummy file to make directory non-empty
        with open(os.path.join(self.drift_root, "dummy.txt"), "w", encoding="utf-8") as f:
            f.write("dummy")

        with self.assertRaises(RuntimeError) as cm:
            init_drift_workspace(self.drift_root)
        self.assertIn("Directory is not empty and not tracked by git", str(cm.exception))

    def test_init_in_existing_git_repository(self) -> None:
        """Verifies that init in a subdir of an existing Git repo sets up the workspace literally in that subdir."""
        # Create a subfolder and initialize git at self.drift_root
        subprocess.run(["git", "init"], cwd=self.drift_root, check=True, capture_output=True)

        # Create a sub-directory and try initializing inside it
        sub_dir = self.drift_root / "some" / "subdir"
        os.makedirs(sub_dir, exist_ok=True)

        init_drift_workspace(sub_dir)

        # The workspace is created literally in sub_dir; the enclosing Git toplevel is left untouched
        self.assertTrue(os.path.isdir(os.path.join(self.drift_root, ".git")))
        self.assertFalse(os.path.exists(os.path.join(sub_dir, ".git")))
        self.assertTrue(os.path.isdir(os.path.join(sub_dir, "render", ".git")))
        self.assertTrue(os.path.isdir(os.path.join(sub_dir, "install", ".git")))
        self.assertTrue(os.path.isfile(os.path.join(sub_dir, "config", "drift_workspace.toml")))
        self.assertFalse(os.path.exists(os.path.join(self.drift_root, "render")))
        self.assertFalse(os.path.exists(os.path.join(self.drift_root, "config")))

    def test_init_twice_raises_error(self) -> None:
        """Verifies that running init twice raises an error."""
        init_drift_workspace(self.drift_root)

        with self.assertRaises(RuntimeError) as cm:
            init_drift_workspace(self.drift_root)
        self.assertIn("already initialized", str(cm.exception))

    def test_init_twice_with_force_succeeds(self) -> None:
        """Verifies that running init twice with force=True succeeds and overwrites config files."""
        init_drift_workspace(self.drift_root)

        # Modify drift_workspace.toml to see if it gets overwritten
        config_file = os.path.join(self.drift_root, "config", "drift_workspace.toml")
        with open(config_file, "w", encoding="utf-8") as f:
            f.write("corrupted_or_modified_toml_content")

        # Running again with force=True should not raise an error
        init_drift_workspace(self.drift_root, force=True)

        # Check that drift_workspace.toml was overwritten back to default content
        with open(config_file, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("[workspace]", content)

    def test_init_corrupt_config_raises_custom_error(self) -> None:
        """Verifies that an existing corrupt/invalid drift_workspace.toml raises a helpful validation error."""
        init_drift_workspace(self.drift_root)

        config_file = os.path.join(self.drift_root, "config", "drift_workspace.toml")
        with open(config_file, "w", encoding="utf-8") as f:
            f.write("this is invalid toml = [ { ")

        with self.assertRaises(RuntimeError) as cm:
            init_drift_workspace(self.drift_root)
        self.assertTrue(
            "broken components" in str(cm.exception) or "corrupt configuration" in str(cm.exception)
        )
        self.assertIn("drift repair", str(cm.exception))
        self.assertIn("--force", str(cm.exception))

    def test_init_non_empty_non_git_with_force_succeeds(self) -> None:
        """Verifies that init with force works on a non-empty, non-git directory."""
        with open(os.path.join(self.drift_root, "somefile.txt"), "w", encoding="utf-8") as f:
            f.write("hello")

        init_drift_workspace(self.drift_root, force=True)
        self.assertTrue(os.path.isdir(os.path.join(self.drift_root, ".git")))
        self.assertTrue(os.path.isfile(os.path.join(self.drift_root, "config", "drift_workspace.toml")))

    def test_init_bare_repository_raises_error(self) -> None:
        """Verifies that initializing inside a bare git repository raises an error."""
        subprocess.run(["git", "init", "--bare"], cwd=self.drift_root, check=True, capture_output=True)

        with self.assertRaises(RuntimeError) as cm:
            init_drift_workspace(self.drift_root)
        self.assertIn("Bare Git repositories are not supported", str(cm.exception))

    def test_init_detached_head_raises_error(self) -> None:
        """Verifies that initializing inside a repository with detached HEAD raises an error."""
        subprocess.run(["git", "init"], cwd=self.drift_root, check=True, capture_output=True)
        # We need an initial commit to detached checkout
        # Set config locally first
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.drift_root, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.drift_root, check=True, capture_output=True)
        # Create commit
        with open(os.path.join(self.drift_root, "file.txt"), "w", encoding="utf-8") as f:
            f.write("content")
        subprocess.run(["git", "add", "file.txt"], cwd=self.drift_root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=self.drift_root, check=True, capture_output=True)
        # Detach HEAD
        subprocess.run(["git", "checkout", "HEAD~0"], cwd=self.drift_root, check=True, capture_output=True)

        with self.assertRaises(RuntimeError) as cm:
            init_drift_workspace(self.drift_root)
        self.assertIn("Git repository is in a detached HEAD state", str(cm.exception))

        # But with force, it should skip health checks and succeed
        init_drift_workspace(self.drift_root, force=True)
        self.assertTrue(os.path.isfile(os.path.join(self.drift_root, "config", "drift_workspace.toml")))

    def test_init_merge_in_progress_raises_error(self) -> None:
        """Verifies that initializing inside a repository with a merge/rebase in progress raises an error."""
        subprocess.run(["git", "init"], cwd=self.drift_root, check=True, capture_output=True)
        # Manually create MERGE_HEAD under .git to simulate a merge in progress
        git_dir_res = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=self.drift_root, capture_output=True, text=True, check=True)
        git_dir = os.path.join(self.drift_root, git_dir_res.stdout.strip())
        merge_head_file = os.path.join(git_dir, "MERGE_HEAD")
        with open(merge_head_file, "w", encoding="utf-8") as f:
            f.write("dummy_commit_hash")

        self.assertTrue(is_merge_or_rebase_in_progress(self.drift_root))

        with self.assertRaises(RuntimeError) as cm:
            init_drift_workspace(self.drift_root)
        self.assertIn("middle of a merge or rebase operation", str(cm.exception))

    def test_init_non_writable_raises_error(self) -> None:
        """Verifies that a non-writable path raises a PermissionError."""
        with patch("os.access", return_value=False):
            with self.assertRaises(PermissionError):
                init_drift_workspace(self.drift_root)

    def test_cli_init_typer(self) -> None:
        """Verifies that typer_backend CLI successfully initializes the workspace."""
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root.as_posix(), "init"])
        finally:
            sys.stdout = original_stdout

        self.assertIn_stripped("Initialized drift workspace!", stdout.getvalue())
        self.assertIn_stripped("Created render/ sandbox Git database.", stdout.getvalue())
        self.assertIn_stripped("Created install/ local state Git database.", stdout.getvalue())
        self.assertIn_stripped("Generated drift_workspace.toml template.", stdout.getvalue())
        self.assertIn_stripped("Generated config/mustache.envst.json and config/jinja2.mustache.json.", stdout.getvalue())

        # Check drift_workspace.toml exists
        self.assertTrue(os.path.isfile(os.path.join(self.drift_root, "config", "drift_workspace.toml")))

    def test_cli_init_argparse(self) -> None:
        """Verifies that argparse_backend CLI successfully initializes the workspace."""
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            run_argparse_cli(["-C", self.drift_root.as_posix(), "init"])
        finally:
            sys.stdout = original_stdout

        self.assertIn_stripped("Initialized drift workspace!", stdout.getvalue())
        self.assertIn_stripped("Created render/ sandbox Git database.", stdout.getvalue())
        self.assertIn_stripped("Created install/ local state Git database.", stdout.getvalue())
        self.assertIn_stripped("Generated drift_workspace.toml template.", stdout.getvalue())
        self.assertIn_stripped("Generated config/mustache.envst.json and config/jinja2.mustache.json.", stdout.getvalue())

        # Check drift_workspace.toml exists
        self.assertTrue(os.path.isfile(os.path.join(self.drift_root, "config", "drift_workspace.toml")))

    def test_cli_init_typer_with_force(self) -> None:
        """Verifies that typer_backend CLI successfully initializes with --force."""
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root.as_posix(), "init"])
        
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root.as_posix(), "init", "--force"])
        finally:
            sys.stdout = original_stdout

        self.assertIn("Initialized drift workspace!", stdout.getvalue())

    def test_init_in_git_subdir_is_literal(self) -> None:
        """Verifies that init never climbs to the enclosing Git toplevel and initializes the subdir literally."""
        # Initialize Git at self.drift_root
        subprocess.run(["git", "init"], cwd=self.drift_root, check=True, capture_output=True)

        # Create a sub-directory
        sub_dir = self.drift_root / "nested_dir"
        os.makedirs(sub_dir, exist_ok=True)

        init_drift_workspace(sub_dir)

        # Workspace should be initialized inside nested_dir literally, not self.drift_root
        self.assertTrue(os.path.isdir(os.path.join(sub_dir, "render", ".git")))
        self.assertTrue(os.path.isdir(os.path.join(sub_dir, "install", ".git")))
        self.assertTrue(os.path.isfile(os.path.join(sub_dir, "config", "drift_workspace.toml")))
        # The parent self.drift_root should NOT have these folders/files created
        self.assertFalse(os.path.isfile(os.path.join(self.drift_root, "config", "drift_workspace.toml")))
        # The enclosing Git repo is reused: no nested root .git is created in the subdir
        self.assertFalse(os.path.exists(os.path.join(sub_dir, ".git")))
        # render/ and install/ are isolated from the enclosing repo via the subdir .gitignore
        gitignore = (sub_dir / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("render", gitignore)
        self.assertIn("install", gitignore)

    def test_cli_init_typer_in_git_subdir_is_literal(self) -> None:
        """Verifies that Typer CLI init initializes the -C subdir literally inside a Git repo."""
        # Initialize Git at self.drift_root
        subprocess.run(["git", "init"], cwd=self.drift_root, check=True, capture_output=True)

        # Create a sub-directory
        sub_dir = os.path.join(self.drift_root, "nested_typer_dir")
        os.makedirs(sub_dir, exist_ok=True)

        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", sub_dir, "init"])

        # Workspace should be inside nested_typer_dir
        self.assertTrue(os.path.isfile(os.path.join(sub_dir, "config", "drift_workspace.toml")))
        self.assertFalse(os.path.isfile(os.path.join(self.drift_root, "config", "drift_workspace.toml")))

    def test_cli_init_argparse_in_git_subdir_is_literal(self) -> None:
        """Verifies that Argparse CLI init initializes the -C subdir literally inside a Git repo."""
        # Initialize Git at self.drift_root
        subprocess.run(["git", "init"], cwd=self.drift_root, check=True, capture_output=True)

        # Create a sub-directory
        sub_dir = os.path.join(self.drift_root, "nested_argparse_dir")
        os.makedirs(sub_dir, exist_ok=True)

        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            run_argparse_cli(["-C", sub_dir, "init"])

        # Workspace should be inside nested_argparse_dir
        self.assertTrue(os.path.isfile(os.path.join(sub_dir, "config", "drift_workspace.toml")))
        self.assertFalse(os.path.isfile(os.path.join(self.drift_root, "config", "drift_workspace.toml")))


    def test_init_applies_workspace_git_user_if_present(self) -> None:
        """Verifies that init_drift_workspace applies configured git identity if settings exist in template."""
        from drift.core.constants import get_default_drift_workspace_toml_content
        from drift.utils.toml_utils import dump_toml, merge_toml, parse_toml

        custom_template = dump_toml(
            merge_toml(
                parse_toml(get_default_drift_workspace_toml_content()),
                {"settings": {"git_user_name": "Init Bot", "git_user_email": "init@example.com"}},
            )
        )
        with patch("drift.primitives.workspace_init.get_default_drift_workspace_toml_content", return_value=custom_template):
            init_drift_workspace(self.drift_root)

        res_name = subprocess.run(
            ["git", "-C", (self.drift_root / "render").as_posix(), "config", "--local", "user.name"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res_name.stdout.strip(), "Init Bot")

        res_email = subprocess.run(
            ["git", "-C", (self.drift_root / "install").as_posix(), "config", "--local", "user.email"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res_email.stdout.strip(), "init@example.com")

    def test_init_returns_workspace_config(self) -> None:
        """Verifies that init_drift_workspace returns a strongly-typed WorkspaceConfig instance."""
        from drift.config.workspace_config import WorkspaceConfig
        ws_cfg = init_drift_workspace(self.drift_root)
        self.assertIsInstance(ws_cfg, WorkspaceConfig)
        self.assertEqual(ws_cfg.drift_root, self.drift_root)
        self.assertEqual(ws_cfg.workspace.source_directory, Path("src"))
        self.assertEqual(ws_cfg.source_path, self.drift_root / "src")
        self.assertEqual(ws_cfg.render_path, self.drift_root / "render")
        self.assertEqual(ws_cfg.install_path, self.drift_root / "install")

    def test_init_raises_error_on_corrupt_workspace_config(self) -> None:
        """Verifies that init_drift_workspace raises ConfigError when generated workspace config is invalid."""
        from drift.core.exceptions import ConfigError
        with patch("drift.primitives.workspace_init.get_default_drift_workspace_toml_content", return_value="[workspace\ninvalid_toml = "):
            with self.assertRaises(ConfigError):
                init_drift_workspace(self.drift_root)

    def test_execute_init_returns_workspace_config(self) -> None:
        """Verifies that execute_init returns the validated WorkspaceConfig instance."""
        from drift.cli.actions import execute_init
        from drift.config.workspace_config import WorkspaceConfig
        ws_cfg = execute_init(self.drift_root)
        self.assertIsInstance(ws_cfg, WorkspaceConfig)
        self.assertEqual(ws_cfg.drift_root, self.drift_root)

    def test_init_raises_error_on_invalid_schema_value(self) -> None:
        """Verifies that init_drift_workspace raises ConfigError when schema validation fails."""
        from drift.core.constants import get_default_drift_workspace_toml_content
        from drift.core.exceptions import ConfigError
        from drift.utils.toml_utils import dump_toml, merge_toml, parse_toml

        bad_config = dump_toml(
            merge_toml(
                parse_toml(get_default_drift_workspace_toml_content()),
                {"workspace": {"default_install_method": "invalid_strategy"}},
            )
        )
        with patch("drift.primitives.workspace_init.get_default_drift_workspace_toml_content", return_value=bad_config):
            with self.assertRaises(ConfigError):
                init_drift_workspace(self.drift_root)

    def test_init_force_returns_workspace_config(self) -> None:
        """Verifies that re-running init with force=True returns the validated WorkspaceConfig."""
        from drift.config.workspace_config import WorkspaceConfig
        ws_cfg1 = init_drift_workspace(self.drift_root)
        self.assertIsInstance(ws_cfg1, WorkspaceConfig)
        ws_cfg2 = init_drift_workspace(self.drift_root, force=True)
        self.assertIsInstance(ws_cfg2, WorkspaceConfig)
        self.assertEqual(ws_cfg2.drift_root, self.drift_root)

    def test_init_returns_workspace_config_for_subpath(self) -> None:
        """Verifies that init_drift_workspace on a subpath returns a WorkspaceConfig rooted at that subpath."""
        sub_dir = self.drift_root / "nested" / "project"
        sub_dir.mkdir(parents=True, exist_ok=True)
        ws_cfg = init_drift_workspace(sub_dir)
        self.assertEqual(ws_cfg.drift_root, sub_dir.resolve())
        self.assertEqual(ws_cfg.source_path, sub_dir.resolve() / "src")

    def test_init_raises_error_on_syntax_error_in_workspace_hook(self) -> None:
        """Verifies that init_drift_workspace raises an exception if drift_workspace.py has a syntax error."""
        with patch("drift.primitives.workspace_init.get_default_workspace_hook_content", return_value="def configure_workspace(:: broken syntax"):
            with self.assertRaises(Exception):
                init_drift_workspace(self.drift_root)


if __name__ == "__main__":
    unittest.main()
