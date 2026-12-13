"""Unit and integration tests for package-level render engine configuration,
multi-stage compilation pipelines, and engine overlay semantics.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from typing import cast, Dict, Any

from drift.core.constants import (
    CONFIG_DIR_NAME,
    WORKSPACE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_RENDER_DIR_NAME,
    DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME,
)
from drift.config.workspace_config import WorkspaceConfig
from drift.config.package_config import PackageConfig
from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry
from drift.primitives.render_repo import run_primitive_2_render_packages
from drift.render.render_package import render_package
from drift.primitives.reverse_sync import run_primitive_1_reverse_sync
from drift.adopt import adopt_one_package_drifts, resolve_source_file_path
from drift.models import AdoptOptions
from drift.utils.toml_utils import parse_toml
from drift.core.exceptions import ConfigError
from drift.utils.file_inspect import check_can_symlink

CAN_SYMLINK = check_can_symlink()


class TestPackageRenderEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()
        self.config_dir = self.drift_root / CONFIG_DIR_NAME
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.src_dir = self.drift_root / "src"
        self.src_dir.mkdir(parents=True, exist_ok=True)
        self.system_target_dir = self.drift_root / "system_target"
        self.system_target_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_field_level_inheritance(self) -> None:
        """Verifies that package [render.<name>] inherits unspecified fields from workspace config."""
        # 1. Setup workspace with global mustache engine
        global_json = self.config_dir / "global.json"
        global_json.write_text('{"site": "global_site"}', encoding="utf-8")

        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            pkg_override = true
            pkg_default = true

            [render.mustache]
            input_file = "global.json"
            suffix = "mustache"
            render_command = "bash -c 'cat %i %s'"
        """, encoding="utf-8")

        # 2. Package 1 overrides only input_file
        pkg1_dir = self.src_dir / "pkg_override"
        pkg1_dir.mkdir(parents=True, exist_ok=True)
        pkg1_json = pkg1_dir / "pkg.json"
        pkg1_json.write_text('{"site": "package_site"}', encoding="utf-8")

        (pkg1_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
            [package]
            name = "pkg_override"
            enable_render = true

            [render.mustache]
            input_file = "pkg.json"
        """, encoding="utf-8")
        (pkg1_dir / "app.mustache.txt").write_text("Hello from app", encoding="utf-8")

        # 3. Package 2 uses workspace default mustache engine without override
        pkg2_dir = self.src_dir / "pkg_default"
        pkg2_dir.mkdir(parents=True, exist_ok=True)
        (pkg2_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
            [package]
            name = "pkg_default"
            enable_render = true
        """, encoding="utf-8")
        (pkg2_dir / "default.mustache.txt").write_text("Hello from default", encoding="utf-8")

        # 4. Load workspace config and run Primitive 2
        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        res = run_primitive_2_render_packages(workspace_config)
        self.assertEqual(res.status, "SUCCESS")

        # 5. Verify pkg_override rendered with package_site (inherited command and suffix)
        rendered_pkg1 = self.drift_root / "render" / "pkg_override" / "app.txt"
        self.assertTrue(rendered_pkg1.is_file())
        content1 = rendered_pkg1.read_text(encoding="utf-8")
        self.assertIn("package_site", content1)
        self.assertIn("Hello from app", content1)

        # 6. Verify pkg_default rendered with global_site
        rendered_pkg2 = self.drift_root / "render" / "pkg_default" / "default.txt"
        self.assertTrue(rendered_pkg2.is_file())
        content2 = rendered_pkg2.read_text(encoding="utf-8")
        self.assertIn("global_site", content2)
        self.assertIn("Hello from default", content2)

    def test_new_package_render_engine_definition(self) -> None:
        """Verifies defining a brand new render engine in drift_package.toml."""
        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            custom_pkg = true
        """, encoding="utf-8")

        pkg_dir = self.src_dir / "custom_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        data_file = pkg_dir / "custom_data.txt"
        data_file.write_text("CUSTOM_EXTRA_HEADER", encoding="utf-8")

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
            [package]
            name = "custom_pkg"
            enable_render = true

            [render.custom]
            input_file = "custom_data.txt"
            suffix = "custom"
            render_command = "bash -c 'cat %i %s'"
        """, encoding="utf-8")

        (pkg_dir / "output.custom.txt").write_text("BODY_CONTENT", encoding="utf-8")

        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        res = run_primitive_2_render_packages(workspace_config, ["custom_pkg"])
        self.assertEqual(res.status, "SUCCESS")

        rendered_file = self.drift_root / "render" / "custom_pkg" / "output.txt"
        self.assertTrue(rendered_file.is_file())
        content = rendered_file.read_text(encoding="utf-8")
        self.assertIn("CUSTOM_EXTRA_HEADER", content)
        self.assertIn("BODY_CONTENT", content)

    def test_package_level_input_template_chaining_in_drift_sandbox(self) -> None:
        """Verifies package-level input template rendering into render/<pkg>/.drift/ sandbox."""
        if not shutil.which("envsubst"):
            self.skipTest("envsubst is not available on this system")

        # 1. Setup workspace with global envsubst engine
        global_env = self.config_dir / "global_env.sh"
        global_env.write_text("export GLOBAL_KEY='workspace_val'\n", encoding="utf-8")

        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            pkg_chain = true

            [render.envsubst]
            input_file = "global_env.sh"
            suffix = "envst"
            render_command = "bash -c 'source %i && envsubst < %s'"
        """, encoding="utf-8")

        # 2. Package defines mustache engine whose input is a template (pkg_data.envst.json)
        pkg_dir = self.src_dir / "pkg_chain"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        pkg_template_input = pkg_dir / "pkg_data.envst.json"
        pkg_template_input.write_text('{"title": "$DRIFT_PKG_TITLE", "scope": "$GLOBAL_KEY"}', encoding="utf-8")

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
            [package]
            name = "pkg_chain"
            enable_render = true

            [env.override]
            DRIFT_PKG_TITLE = "Chained Package Title"

            [render.mustache]
            input_file = "pkg_data.envst.json"
            suffix = "mustache"
            render_command = "bash -c 'cat %i %s'"
        """, encoding="utf-8")

        (pkg_dir / "page.mustache.html").write_text("<h1>Rendered Page</h1>", encoding="utf-8")

        # 3. Render package
        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        res = run_primitive_2_render_packages(workspace_config, ["pkg_chain"])
        self.assertEqual(res.status, "SUCCESS")

        # 4. Check intermediate rendered input in render/pkg_chain/.drift/render/package/pkg_data.json
        pkg_internal_drift_dir = (
            self.drift_root
            / "render"
            / "pkg_chain"
            / DRIFT_INTERNAL_DIR_NAME
            / DRIFT_INTERNAL_RENDER_DIR_NAME
            / DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME
        )
        rendered_input_json = pkg_internal_drift_dir / "pkg_data.json"
        self.assertTrue(rendered_input_json.is_file())
        input_content = rendered_input_json.read_text(encoding="utf-8")
        self.assertIn("Chained Package Title", input_content)
        self.assertIn("workspace_val", input_content)

        # 5. Check final rendered package output
        rendered_page = self.drift_root / "render" / "pkg_chain" / "page.html"
        self.assertTrue(rendered_page.is_file())
        page_content = rendered_page.read_text(encoding="utf-8")
        self.assertIn("Chained Package Title", page_content)
        self.assertIn("workspace_val", page_content)
        self.assertIn("<h1>Rendered Page</h1>", page_content)

    def test_package_level_cycle_detection(self) -> None:
        """Verifies that cyclic input file dependencies defined within package engines raise ValueError."""
        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            cycle_pkg = true
        """, encoding="utf-8")

        pkg_dir = self.src_dir / "cycle_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "a.suf_b").write_text("cycle a", encoding="utf-8")
        (pkg_dir / "b.suf_a").write_text("cycle b", encoding="utf-8")

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
            [package]
            name = "cycle_pkg"
            enable_render = true

            [render.engine_a]
            input_file = "a.suf_b"
            suffix = "suf_a"
            render_command = "cat %s # %i"

            [render.engine_b]
            input_file = "b.suf_a"
            suffix = "suf_b"
            render_command = "cat %s # %i"
        """, encoding="utf-8")

        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        with self.assertRaises(ValueError) as ctx:
            render_package(workspace_config, pkg_dir)
        self.assertIn("Cyclic dependency detected", str(ctx.exception))

    def test_multi_stage_drift_package_toml_template_compilation(self) -> None:
        """Verifies 2-stage compilation: global engines render drift_package.envst.toml, then package engines compile files."""
        if not shutil.which("envsubst"):
            self.skipTest("envsubst is not available on this system")

        # 1. Setup workspace with global env and envsubst engine
        global_env = self.config_dir / "env.sh"
        global_env.write_text("export PKG_SUB_DIR='custom_subdir'\n", encoding="utf-8")

        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            tmpl_pkg = true

            [render.envsubst]
            input_file = "env.sh"
            suffix = "envst"
            render_command = "bash -c 'source %i && envsubst < %s'"
        """, encoding="utf-8")

        # 2. Package has templated config: drift_package.envst.toml
        pkg_dir = self.src_dir / "tmpl_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        (pkg_dir / "data.txt").write_text("DYNAMIC_STAGE_2_DATA", encoding="utf-8")

        (pkg_dir / "drift_package.envst.toml").write_text("""
            [package]
            name = "tmpl_pkg"
            enable_render = true
            target_directory = "~/$PKG_SUB_DIR"

            [render.pkg_engine]
            input_file = "data.txt"
            suffix = "custom"
            render_command = "bash -c 'cat %i %s'"
        """, encoding="utf-8")

        (pkg_dir / "file.custom.txt").write_text("CONTENT_HERE", encoding="utf-8")

        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        res = run_primitive_2_render_packages(workspace_config, ["tmpl_pkg"])
        self.assertEqual(res.status, "SUCCESS")

        # 3. Check rendered drift_package.toml in render/tmpl_pkg/.drift/
        rendered_pkg_toml = self.drift_root / "render" / "tmpl_pkg" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        self.assertTrue(rendered_pkg_toml.is_file())
        parsed = parse_toml(rendered_pkg_toml.read_text(encoding="utf-8"))
        self.assertEqual(parsed.get("package", {}).get("target_directory"), "~/custom_subdir")

        # 4. Check rendered package file using package engine
        rendered_file = self.drift_root / "render" / "tmpl_pkg" / "file.txt"
        self.assertTrue(rendered_file.is_file())
        file_content = rendered_file.read_text(encoding="utf-8")
        self.assertIn("DYNAMIC_STAGE_2_DATA", file_content)
        self.assertIn("CONTENT_HERE", file_content)

    def test_reverse_sync_with_package_level_render_engine(self) -> None:
        """Verifies that reverse-sync correctly recognizes package-level template suffixes."""
        # 1. Setup workspace config
        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            pkg_rev = true
        """, encoding="utf-8")

        # 2. Setup package with custom render engine
        pkg_dir = self.src_dir / "pkg_rev"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "dummy.txt").write_text("HEADER", encoding="utf-8")

        pkg_target = self.system_target_dir / "pkg_rev"
        pkg_target.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
            [package]
            name = "pkg_rev"
            enable_render = true
            target_directory = "{pkg_target.as_posix()}"

            [render.custom]
            input_file = "dummy.txt"
            suffix = "custom"
            render_command = "bash -c 'cat %i %s'"
        """, encoding="utf-8")

        # Source template file in package
        (pkg_dir / "config.custom.ini").write_text("[section]\nkey=val\n", encoding="utf-8")

        # Setup install directory as a git repository
        install_base = self.drift_root / "install"
        install_base.mkdir(parents=True, exist_ok=True)
        import subprocess
        subprocess.run(["git", "init"], cwd=install_base, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=install_base, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=install_base, check=True, capture_output=True)

        install_pkg_dir = install_base / "pkg_rev"
        install_pkg_dir.mkdir(parents=True, exist_ok=True)
        (install_pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (install_pkg_dir / "config.ini").write_text("[section]\nkey=val\n", encoding="utf-8")
        render_pkg_dir = self.drift_root / "render" / "pkg_rev"
        render_pkg_dir.mkdir(parents=True, exist_ok=True)
        (render_pkg_dir / "config.ini").write_text("[section]\nkey=val\n", encoding="utf-8")
        (install_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            (pkg_dir / PACKAGE_CONFIG_FILE_NAME).read_text(encoding="utf-8"),
            encoding="utf-8"
        )
        subprocess.run(["git", "add", "."], cwd=install_base, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial install commit"], cwd=install_base, check=True, capture_output=True)

        # Deployed file on host is modified
        host_file = pkg_target / "config.ini"
        host_file.write_text("[section]\nkey=modified_on_host\n", encoding="utf-8")

        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        # Run reverse-sync primitive 1
        res = run_primitive_1_reverse_sync(workspace_config, ["pkg_rev"])
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(
            (install_pkg_dir / "config.ini").read_text(encoding="utf-8"),
            "[section]\nkey=modified_on_host\n"
        )

        # Verify resolve_source_file_path uses overlaid package engines
        pkg_config = PackageConfig.from_source_dir(pkg_dir, workspace_config)
        effective_engines = pkg_config.get_render_engines()
        src_match = resolve_source_file_path(effective_engines, pkg_dir, Path("config.ini"))
        self.assertIsNotNone(src_match)
        assert src_match is not None
        self.assertEqual(src_match.path, pkg_dir / "config.custom.ini")
        self.assertTrue(src_match.is_templated)

        # Verify adopt_one_package_drifts works with effective_engines
        pkg_adopt_res = adopt_one_package_drifts(
            workspace_config=workspace_config,
            pkg=pkg_config.name,
            options=AdoptOptions(dry_run=True),
        )
        self.assertEqual(pkg_adopt_res.status, "SUCCESS")
    def test_lifecycle_hook_with_package_render_engine_input_chaining(self) -> None:
        """Verifies lifecycle hooks resolve package-level engines with chained input templates."""
        from drift.hooks.lifecycle_hooks import HookExecFlags

        if not shutil.which("envsubst"):
            self.skipTest("envsubst is not available on this system")

        # 1. Setup workspace with global envsubst engine
        global_env = self.config_dir / "env.sh"
        global_env.write_text("export HOOK_VAL='HOOK_CHAINED_SUCCESS'\n", encoding="utf-8")

        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            pkg_hook_chain = true

            [render.envsubst]
            input_file = "env.sh"
            suffix = "envst"
            render_command = "bash -c 'source %i && envsubst < %s'"
        """, encoding="utf-8")

        # 2. Setup package with custom mustache engine whose input is a template
        pkg_dir = self.src_dir / "pkg_hook_chain"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        scripts_dir = pkg_dir / "drift_hooks"
        scripts_dir.mkdir(parents=True, exist_ok=True)

        # Template input for custom engine with shebang
        (pkg_dir / "hook_data.envst.txt").write_text("""#!/bin/bash
# DATA: $HOOK_VAL
""", encoding="utf-8")

        # Templated hook script
        hook_script = scripts_dir / "setup.custom.sh"
        hook_script.write_text("""
echo "EXECUTED" >> "$DRIFT_HOOK_OUT"
grep "HOOK_CHAINED_SUCCESS" "$0" >> "$DRIFT_HOOK_OUT"
""", encoding="utf-8")
        hook_script.chmod(0o755)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
            [package]
            name = "pkg_hook_chain"
            enable_render = true

            [hooks]
            prepare_source = "drift_hooks/setup.sh"

            [render.custom]
            input_file = "hook_data.envst.txt"
            suffix = "custom"
            render_command = "bash -c 'cat %i %s'"
        """, encoding="utf-8")

        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        pkg_config = PackageConfig.from_source_dir(pkg_dir, workspace_config)

        output_log = self.drift_root / "hook_output.log"
        with patch.dict(os.environ, {"DRIFT_HOOK_OUT": output_log.as_posix()}):
            res = pkg_config.hooks.trigger_prepare_source(
                render_cache=workspace_config.render_cache,
                flags=HookExecFlags(load_envs=True),
            )
            self.assertEqual(res.status, "SUCCESS")

        self.assertTrue(output_log.is_file())
        log_content = output_log.read_text(encoding="utf-8")
        self.assertIn("HOOK_CHAINED_SUCCESS", log_content)
        self.assertIn("EXECUTED", log_content)

    def test_from_dict_resolves_render_engine_base_dir_from_workspace_config(self) -> None:
        """Verifies PackageConfig.from_dict prioritizes workspace_config.source_path / pkg over base_dir for render engine relative paths."""
        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            pkg_engine_res = true
        """, encoding="utf-8")

        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        pkg_name = "pkg_engine_res"
        pkg_dir = self.src_dir / pkg_name
        pkg_dir.mkdir(parents=True, exist_ok=True)

        data = {
            "package": {"name": pkg_name},
            "render": {
                "custom": {
                    "input_file": "inputs/data.json",
                    "suffix": "custom",
                    "render_command": "cat %i %s"
                }
            }
        }

        # workspace_config=None raises ConfigError
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict(
                data,
                package_name=pkg_name,
                workspace_config=None,  # type: ignore[arg-type]
            )

        # WorkspaceConfig resolves all paths and engine inputs from workspace_config
        pkg_from_ws = PackageConfig.from_dict(
            data,
            package_name=pkg_name,
            workspace_config=workspace_config,
        )
        self.assertEqual(len(pkg_from_ws.render_engine_overrides), 1)
        self.assertEqual(pkg_from_ws.render_engine_overrides[0].name, "custom")
        self.assertEqual(
            pkg_from_ws.render_engine_overrides[0].input_file,
            (self.src_dir / pkg_name / "inputs/data.json").resolve(),
        )
        self.assertEqual(
            pkg_from_ws.get_render_engines()["custom"].input_file,
            (self.src_dir / pkg_name / "inputs/data.json").resolve(),
        )
        self.assertEqual(pkg_from_ws.ctx.source_dir, self.src_dir / pkg_name)
        self.assertEqual(pkg_from_ws.ctx.render_dir, workspace_config.render_path / pkg_name)
        self.assertEqual(pkg_from_ws.ctx.install_dir, workspace_config.install_path / pkg_name)

    def test_find_source_file_ignores_directories(self) -> None:
        """Verifies find_source_file_for_rendered_names ignores directories and matches only files/templates."""
        pkg_dir = self.src_dir / "pkg_dir_test"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # Create a directory named 'folder_entry'
        folder = pkg_dir / "folder_entry"
        folder.mkdir()

        # Create a regular file named 'file_entry.txt'
        file_entry = pkg_dir / "file_entry.txt"
        file_entry.write_text("content", encoding="utf-8")

        registry = RenderEngineRegistry()
        
        # Searching for 'folder_entry' must return None (directories must be ignored)
        match_dir = registry.find_source_file_for_rendered_names(pkg_dir, ["folder_entry"])
        self.assertIsNone(match_dir)

        # Searching for 'file_entry.txt' matches
        match_file = registry.find_source_file_for_rendered_names(pkg_dir, ["file_entry.txt"])
        self.assertIsNotNone(match_file)
        assert match_file is not None
        self.assertEqual(match_file.path, file_entry)
        self.assertEqual(match_file.status, "match")

    def test_find_conflict_in_source_dir_intermediate_and_leaf(self) -> None:
        """Verifies find_conflict_in_source_dir properly handles intermediate descent, file blocking dir, and leaf folder blocking."""
        pkg_dir = self.src_dir / "pkg_conflict_test"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # 1. Setup nested directories and leaf file
        (pkg_dir / "a" / "b").mkdir(parents=True, exist_ok=True)
        leaf_file = pkg_dir / "a" / "b" / "target.txt"
        leaf_file.write_text("target", encoding="utf-8")

        # 2. Setup a file blocking a directory
        block_file = pkg_dir / "a" / "blocked_dir"
        block_file.write_text("I am a file, not a dir", encoding="utf-8")

        # 3. Setup a leaf folder with a name that would conflict with a target file
        leaf_folder = pkg_dir / "a" / "b" / "folder_as_file"
        leaf_folder.mkdir()

        registry = RenderEngineRegistry()

        # Case A: Exact match in nested directory
        match_exact = registry.find_conflict_in_source_dir(pkg_dir, Path("a/b/target.txt"))
        self.assertIsNotNone(match_exact)
        assert match_exact is not None
        self.assertEqual(match_exact.status, "match")
        self.assertEqual(match_exact.path, leaf_file)

        # Case B: Intermediate segment blocked by file
        match_blocked_dir = registry.find_conflict_in_source_dir(pkg_dir, Path("a/blocked_dir/subfile.txt"))
        self.assertIsNotNone(match_blocked_dir)
        assert match_blocked_dir is not None
        self.assertEqual(match_blocked_dir.status, "block")
        self.assertEqual(match_blocked_dir.path, block_file)

        # Case C: Intermediate path doesn't exist -> returns None
        match_missing = registry.find_conflict_in_source_dir(pkg_dir, Path("a/missing_dir/subfile.txt"))
        self.assertIsNone(match_missing)

        # Case D: Leaf target is blocked by an existing directory
        match_leaf_folder = registry.find_conflict_in_source_dir(pkg_dir, Path("a/b/folder_as_file"))
        self.assertIsNotNone(match_leaf_folder)
        assert match_leaf_folder is not None
        self.assertEqual(match_leaf_folder.status, "block")
        self.assertEqual(match_leaf_folder.path, leaf_folder)

        # Case E: Leaf folder blocks target file even if a template file also exists
        (pkg_dir / "a" / "b" / "folder_as_file.envst").write_text("template", encoding="utf-8")
        registry_with_engine = RenderEngineRegistry([
            RenderEngineConfig(name="envst", input_file=None, suffix="envst", render_command=("cat", "%s"))
        ])
        match_leaf_folder_priority = registry_with_engine.find_conflict_in_source_dir(pkg_dir, Path("a/b/folder_as_file"))
        self.assertIsNotNone(match_leaf_folder_priority)
        assert match_leaf_folder_priority is not None
        self.assertEqual(match_leaf_folder_priority.status, "block")
        self.assertEqual(match_leaf_folder_priority.path, leaf_folder)

        # Case F: Broken symlink in intermediate path blocks descent
        if CAN_SYMLINK:
            broken_symlink = pkg_dir / "a" / "broken_link"
            broken_symlink.symlink_to(pkg_dir / "nonexistent")
            match_broken = registry.find_conflict_in_source_dir(pkg_dir, Path("a/broken_link/sub.txt"))
            self.assertIsNotNone(match_broken)
            assert match_broken is not None
            self.assertEqual(match_broken.status, "block")
            self.assertEqual(match_broken.path, broken_symlink)

    def test_render_empty_directory_creates_drift_keep(self) -> None:
        """Verifies that rendering empty directories generates .drift_keep stubs in render/."""
        from drift.core.constants import DRIFT_KEEP_FILE_NAME

        pkg_src = self.src_dir / "pkg_empty"
        (pkg_src / "empty_folder").mkdir(parents=True, exist_ok=True)
        (pkg_src / "nested" / "empty_sub").mkdir(parents=True, exist_ok=True)
        (pkg_src / "regular.txt").write_text("hello", encoding="utf-8")
        (pkg_src / "drift_package.toml").write_text("[package]\nenable_install = true\n", encoding="utf-8")

        workspace_toml = self.config_dir / WORKSPACE_CONFIG_FILE_NAME
        workspace_toml.write_text("""
            [workspace]
            render_directory = "render"

            [packages.enable]
            pkg_empty = true
        """, encoding="utf-8")

        ws_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        res = render_package(ws_config, pkg_src)

        render_pkg = ws_config.render_path / "pkg_empty"
        keep_1 = render_pkg / "empty_folder" / DRIFT_KEEP_FILE_NAME
        keep_2 = render_pkg / "nested" / "empty_sub" / DRIFT_KEEP_FILE_NAME

        self.assertTrue(keep_1.is_file(), f"Expected {keep_1} to exist")
        self.assertEqual(keep_1.stat().st_size, 0)
        self.assertTrue(keep_2.is_file(), f"Expected {keep_2} to exist")
        self.assertEqual(keep_2.stat().st_size, 0)

        # Parent directory 'nested' should NOT have .drift_keep because it contains empty_sub
        self.assertFalse((render_pkg / "nested" / DRIFT_KEEP_FILE_NAME).exists())
        # Root directory should NOT have .drift_keep
        self.assertFalse((render_pkg / DRIFT_KEEP_FILE_NAME).exists())
        # Regular file rendered/copied cleanly
        self.assertTrue((render_pkg / "regular.txt").is_file())

        # Pass 2 (Warm idempotent pass) returns UP_TO_DATE
        res_warm = render_package(ws_config, pkg_src)
        self.assertEqual(res_warm.status, "UP_TO_DATE")

    def test_package_custom_render_engine_two_pass_idempotency(self) -> None:
        """Verifies package-level [render.<name>] custom engine renders on Pass 1 and hits cache (UP_TO_DATE) on Pass 2."""
        import sys

        pkg_src = self.src_dir / "pkg_custom_eng_2pass"
        pkg_src.mkdir(parents=True, exist_ok=True)
        py_exe = Path(sys.executable).as_posix()
        (pkg_src / "vars.txt").write_text("CUSTOM_ENGINE_VAL", encoding="utf-8")
        (pkg_src / "app.myeng.conf").write_text("TEMPLATE_BODY", encoding="utf-8")
        (pkg_src / "drift_package.toml").write_text(
            f'[package]\nname = "pkg_custom_eng_2pass"\n\n'
            f'[render.myeng]\ninput_file = "vars.txt"\nsuffix = "myeng"\n'
            f'render_command = [\'{py_exe}\', "-c", "import pathlib, sys; print(pathlib.Path(sys.argv[1]).read_text() + \':\' + pathlib.Path(sys.argv[2]).read_text())", "%i", "%s"]\n',
            encoding="utf-8",
        )
        (self.config_dir / WORKSPACE_CONFIG_FILE_NAME).write_text(
            "[workspace]\n[packages.enable]\npkg_custom_eng_2pass = true\n",
            encoding="utf-8",
        )
        ws_cfg = WorkspaceConfig.from_workspace_dir(self.drift_root)
        r1 = render_package(ws_cfg, pkg_src)
        self.assertEqual(r1.status, "SUCCESS")
        self.assertEqual(
            (ws_cfg.render_path / "pkg_custom_eng_2pass" / "app.conf").read_text(encoding="utf-8").strip(),
            "CUSTOM_ENGINE_VAL:TEMPLATE_BODY",
        )
        r2 = render_package(ws_cfg, pkg_src)
        self.assertEqual(r2.status, "UP_TO_DATE")

    def test_render_engine_use_env_schema_validation_and_override_inheritance(self) -> None:
        """Verifies use_env defaults, strict bool validation, override inheritance, and internal-engine conflict guard."""
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineOverride, RenderEngineRegistry

        # 1. Defaults & strict bool parsing
        cfg_default = RenderEngineConfig.from_dict(
            "ext",
            {"suffix": "ext", "render_command": "cat %s"},
            base_dir=self.config_dir,
        )
        self.assertTrue(cfg_default.use_env)

        cfg_false = RenderEngineConfig.from_dict(
            "ext_no_env",
            {"suffix": "ext2", "render_command": "cat %s", "use_env": False},
            base_dir=self.config_dir,
        )
        self.assertFalse(cfg_false.use_env)

        for bad_val in ("maybe", 2, ["true"], {"a": 1}):
            with self.assertRaises(ConfigError):
                RenderEngineConfig.from_dict(
                    "bad_bool",
                    {"suffix": "bb", "render_command": "cat %s", "use_env": bad_val},
                    base_dir=self.config_dir,
                )
            with self.assertRaises(ConfigError):
                RenderEngineOverride.from_dict(
                    "bad_bool",
                    {"use_env": bad_val},
                    base_dir=self.config_dir,
                )

        # Direct programmatic non-bool rejected by validate()
        with self.assertRaises(ConfigError):
            RenderEngineConfig(name="bad", suffix="b", render_command=("cat", "%s"), use_env=1)  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            RenderEngineOverride(name="bad", use_env="no")  # type: ignore[arg-type]

        # 2. Built-in 'internal' engine cannot set use_env = false (direct, from_dict, override, or patch)
        with self.assertRaises(ConfigError):
            RenderEngineConfig(name="envsubst", suffix="envst", render_command=("internal",), use_env=False)
        with self.assertRaises(ConfigError):
            RenderEngineConfig.from_dict(
                "envsubst",
                {"suffix": "envst", "render_command": "internal", "use_env": False},
                base_dir=self.config_dir,
            )
        with self.assertRaises(ConfigError):
            RenderEngineOverride(name="envsubst", render_command=("internal",), use_env=False)

        internal_base = RenderEngineConfig(name="envsubst", suffix="envst", render_command=("internal",), use_env=True)
        with self.assertRaises(ConfigError):
            internal_base.patch(RenderEngineOverride(name="envsubst", use_env=False))
        with self.assertRaises(ConfigError):
            cfg_false.patch(RenderEngineOverride(name="ext_no_env", render_command=("internal",)))

        # 3. Override inheritance: None inherits base, True/False explicitly overrides
        reg = RenderEngineRegistry([cfg_default, cfg_false])
        overlaid = reg.overlay([
            RenderEngineOverride(name="ext", suffix="ext_new"),            # None -> inherits True
            RenderEngineOverride(name="ext_no_env", use_env=True),         # False -> overridden to True
            RenderEngineOverride(name="brand_new", suffix="bn", render_command=("cat", "%s"), use_env=False),
        ])
        self.assertTrue(overlaid["ext"].use_env)
        self.assertTrue(overlaid["ext_no_env"].use_env)
        self.assertFalse(overlaid["brand_new"].use_env)
        overlaid_disable = reg.overlay([RenderEngineOverride(name="ext", use_env=False)])
        self.assertFalse(overlaid_disable["ext"].use_env)

    def test_external_engine_use_env_false_isolates_runtime_env_and_cache(self) -> None:
        """Verifies external engine with use_env=false blocks package/workspace env injection, ignores env/IP churn in cache,
        still invalidates on input_file/template edits, and invalidates when toggling use_env false -> true.
        """
        import sys
        import drift.utils.host_facts as hf
        from drift.core.constants import DRIFT_INTERNAL_DIR_NAME, RENDER_LOCK_FILE_NAME

        pkg_src = self.src_dir / "pkg_ext_no_env"
        pkg_src.mkdir(parents=True, exist_ok=True)
        py_exe = Path(sys.executable).as_posix()

        # External python script printing input_file, template, PKG_SECRET, and drift_os
        script_code = (
            "import os, pathlib, sys; "
            "print(pathlib.Path(sys.argv[1]).read_text().strip() + '|' + "
            "pathlib.Path(sys.argv[2]).read_text().strip() + '|' + "
            "os.environ.get('PKG_VAR', 'UNSET') + '|' + "
            "os.environ.get('drift_os', 'UNSET'))"
        )
        (pkg_src / "data.txt").write_text("DATA_V1\n", encoding="utf-8")
        (pkg_src / "app.ext.conf").write_text("TMPL_V1\n", encoding="utf-8")

        def _write_pkg_cfg(use_env: bool, pkg_var: str) -> None:
            (pkg_src / "drift_package.toml").write_text(
                f'[package]\nname = "pkg_ext_no_env"\n\n'
                f'[env.default]\nPKG_VAR = "{pkg_var}"\n\n'
                f'[render.ext]\ninput_file = "data.txt"\nsuffix = "ext"\n'
                f'use_env = {"true" if use_env else "false"}\n'
                f'render_command = [{py_exe!r}, "-c", {script_code!r}, "%i", "%s"]\n',
                encoding="utf-8",
            )

        (self.config_dir / WORKSPACE_CONFIG_FILE_NAME).write_text(
            '[workspace]\n[packages.enable]\npkg_ext_no_env = true\n[env.default]\nWS_NOISE = "v1"\n',
            encoding="utf-8",
        )
        _write_pkg_cfg(use_env=False, pkg_var="secret_v1")

        # Pass 1 (Cold): use_env=false -> subprocess sees UNSET for PKG_VAR and drift_os
        ws1 = WorkspaceConfig.from_workspace_dir(self.drift_root)
        r1 = render_package(ws1, pkg_src)
        self.assertEqual(r1.status, "SUCCESS")
        rendered_file = ws1.render_path / "pkg_ext_no_env" / "app.conf"
        self.assertEqual(rendered_file.read_text(encoding="utf-8").strip(), "DATA_V1|TMPL_V1|UNSET|UNSET")

        lock_path = ws1.render_path / "pkg_ext_no_env" / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME
        lock_before = lock_path.read_text(encoding="utf-8")

        # Pass 2: Change workspace env AND host drift_ip_addresses -> 100% UP_TO_DATE, zero lockfile churn!
        (self.config_dir / WORKSPACE_CONFIG_FILE_NAME).write_text(
            '[workspace]\n[packages.enable]\npkg_ext_no_env = true\n[env.default]\nWS_NOISE = "v2"\n',
            encoding="utf-8",
        )
        orig_facts = dict(hf.SYSTEM_FACTS)
        try:
            hf.SYSTEM_FACTS["drift_ip_addresses"] = "10.0.0.2"
            ws2 = WorkspaceConfig.from_workspace_dir(self.drift_root)
            r2 = render_package(ws2, pkg_src)
            self.assertEqual(r2.status, "UP_TO_DATE")
            self.assertEqual(lock_path.read_text(encoding="utf-8"), lock_before)
        finally:
            hf.SYSTEM_FACTS.clear()
            hf.SYSTEM_FACTS.update(orig_facts)

        # Pass 3: Change input_file -> invalidates cache and re-renders accurately
        (pkg_src / "data.txt").write_text("DATA_V2\n", encoding="utf-8")
        ws3 = WorkspaceConfig.from_workspace_dir(self.drift_root)
        r3 = render_package(ws3, pkg_src)
        self.assertEqual(r3.status, "SUCCESS")
        self.assertEqual(rendered_file.read_text(encoding="utf-8").strip(), "DATA_V2|TMPL_V1|UNSET|UNSET")

        # Pass 4: Toggle use_env=true -> engine_node hash changes -> re-renders WITH package env & facts
        _write_pkg_cfg(use_env=True, pkg_var="secret_v1")
        ws4 = WorkspaceConfig.from_workspace_dir(self.drift_root)
        r4 = render_package(ws4, pkg_src)
        self.assertEqual(r4.status, "SUCCESS")
        out4 = rendered_file.read_text(encoding="utf-8").strip()
        self.assertTrue(out4.startswith("DATA_V2|TMPL_V1|secret_v1|"))
        self.assertNotIn("UNSET", out4)
        # Warm pass converges cleanly
        self.assertEqual(render_package(ws4, pkg_src).status, "UP_TO_DATE")

    def test_internal_and_external_render_debug_env_logs_mask_secrets(self) -> None:
        """Verifies internal render logs exact referenced vars (masked) and external render logs consolidated env diff (masked)."""
        import sys
        from io import StringIO
        from unittest.mock import patch
        from drift.core.constants import set_test_mode
        from drift.core.exceptions import RenderError
        from drift.render.render_core import render_template_internal

        pkg_src = self.src_dir / "pkg_render_debug_logs"
        pkg_src.mkdir(parents=True, exist_ok=True)

        helper_py = pkg_src / "dump_ext.py"
        helper_py.write_text(
            "import os, pathlib, sys\n"
            "print(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8').strip() + '|' + os.environ.get('PUB_VAR', 'UNSET'))\n",
            encoding="utf-8",
        )
        (pkg_src / "internal.envst.conf").write_text(
            "pub=$PUB_VAR\nsec=${MY_RENDER_SECRET}\n",
            encoding="utf-8",
        )
        (pkg_src / "ext_on.exton.conf").write_text("EXT_ON", encoding="utf-8")
        (pkg_src / "ext_off.extoff.conf").write_text("EXT_OFF", encoding="utf-8")

        py_exe = Path(sys.executable).as_posix()
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_render_debug_logs"\n'
            '[env.default]\nPUB_VAR = "pub_val"\nUNUSED_NOISE = "ignore_me"\n'
            '[env.secrets]\nMY_RENDER_SECRET = "ultra_secret_render_999"\n'
            '[render.exton]\n'
            'suffix = "exton"\n'
            f'render_command = "{py_exe} {helper_py.as_posix()} %s"\n'
            'use_env = true\n'
            '[render.extoff]\n'
            'suffix = "extoff"\n'
            f'render_command = "{py_exe} {helper_py.as_posix()} %s"\n'
            'use_env = false\n',
            encoding="utf-8",
        )
        (self.config_dir / WORKSPACE_CONFIG_FILE_NAME).write_text(
            '[workspace]\n[packages.enable]\npkg_render_debug_logs = true\n'
            '[render.envsubst]\nsuffix = "envst"\nrender_command = "internal"\n',
            encoding="utf-8",
        )
        ws = WorkspaceConfig.from_workspace_dir(self.drift_root)

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertLogs("drift", level="DEBUG") as cm_logs:
                    res = render_package(ws, pkg_src)
                self.assertEqual(res.status, "SUCCESS")
                log_text = "\n".join(cm_logs.output)

                # 1. Internal engine logs exact 2 referenced variables with secret masked and unused vars excluded
                self.assertIn("[Internal] Template vars (2 used) for", log_text)
                self.assertIn("'MY_RENDER_SECRET': '****'", log_text)
                self.assertIn("'PUB_VAR': 'pub_val'", log_text)
                internal_lines = [l for l in cm_logs.output if "[Internal] Template vars" in l]
                self.assertTrue(internal_lines)
                self.assertFalse(any("UNUSED_NOISE" in l for l in internal_lines))

                # 2. External use_env=true engine logs consolidated [External] Env diff with secret masked
                ext_diff_lines = [l for l in cm_logs.output if "[External] Env diff" in l]
                self.assertEqual(len(ext_diff_lines), 1)
                self.assertIn("'MY_RENDER_SECRET': '****'", ext_diff_lines[0])
                self.assertIn("'PUB_VAR': 'pub_val'", ext_diff_lines[0])

                # 3. Raw secret value must NEVER appear anywhere in DEBUG logs
                self.assertNotIn("ultra_secret_render_999", log_text)

                # 4. Internal engine debug log shows '<UNSET>' gracefully before raising RenderError on missing var
                missing_tmpl = pkg_src / "missing_var.envst.conf"
                missing_tmpl.write_text("val=$DEFINITELY_MISSING_VAR_XYZ\n", encoding="utf-8")
                with self.assertLogs("drift.render.render_core", level="DEBUG") as cm_missing:
                    with self.assertRaises(RenderError):
                        render_template_internal(missing_tmpl, env={})
                self.assertTrue(
                    any("'DEFINITELY_MISSING_VAR_XYZ': '<UNSET>'" in l for l in cm_missing.output),
                    cm_missing.output,
                )
        finally:
            set_test_mode(True, enable_logging=False)

    def test_render_secret_override_overlap_ambient_env_and_internal_template_edge_cases(self) -> None:
        """Verifies secret+override/ambient overlap stays masked in internal & external logs, plus 0-var/dedup/escaped internal templates."""
        import os
        import sys
        from io import StringIO
        from unittest.mock import patch
        from drift.core.constants import set_test_mode

        (self.config_dir / "secrets.env").write_text("WS_SHARED_SEC=ws_secret_raw_111\n", encoding="utf-8")

        pkg_src = self.src_dir / "pkg_secret_overlap"
        pkg_src.mkdir(parents=True, exist_ok=True)

        helper_py = pkg_src / "dump_overlap.py"
        helper_py.write_text(
            "import os\n"
            "keys = ('WS_SHARED_SEC', 'PKG_BOTH_SEC', 'AMBIENT_SEC', 'AMBIENT_AND_OVERRIDE_SEC')\n"
            "print('|'.join(f'{k}={os.environ.get(k, \"UNSET\")}' for k in keys))\n",
            encoding="utf-8",
        )
        (pkg_src / "overlap.envst.conf").write_text(
            "ws=$WS_SHARED_SEC\n"
            "pkg=${PKG_BOTH_SEC}\n"
            "amb=$AMBIENT_SEC\n"
            "amb_ovr=${AMBIENT_AND_OVERRIDE_SEC}\n",
            encoding="utf-8",
        )
        (pkg_src / "ext.extovr.conf").write_text("EXT_BODY", encoding="utf-8")
        (pkg_src / "zero_vars.envst.conf").write_text("static plain text only\n", encoding="utf-8")
        (pkg_src / "dedup_escaped.envst.conf").write_text(
            "a=$DUP_VAR\nb=${DUP_VAR}\nc=\\$PKG_BOTH_SEC\nd=\\${WS_SHARED_SEC}\n",
            encoding="utf-8",
        )

        py_exe = Path(sys.executable).as_posix()
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_secret_overlap"\n'
            '[env.default]\n'
            'DUP_VAR = "dup_val"\n'
            '[env.secrets]\n'
            'PKG_BOTH_SEC = "pkg_secret_raw_222"\n'
            'AMBIENT_SEC = "file_secret_raw_333"\n'
            'AMBIENT_AND_OVERRIDE_SEC = "file_secret_raw_555"\n'
            '[env.override]\n'
            'WS_SHARED_SEC = "override_wins_111"\n'
            'PKG_BOTH_SEC = "override_wins_222"\n'
            'AMBIENT_AND_OVERRIDE_SEC = "override_wins_555"\n'
            '[render.extovr]\n'
            'suffix = "extovr"\n'
            f'render_command = "{py_exe} {helper_py.as_posix()} %s"\n'
            'use_env = true\n',
            encoding="utf-8",
        )
        (self.config_dir / WORKSPACE_CONFIG_FILE_NAME).write_text(
            '[workspace]\n[packages.enable]\npkg_secret_overlap = true\n'
            '[secrets]\nsecrets_file = "secrets.env"\n'
            '[render.envsubst]\nsuffix = "envst"\nrender_command = "internal"\n',
            encoding="utf-8",
        )

        ambient_patch = {
            "AMBIENT_SEC": "ambient_secret_raw_444",
            "AMBIENT_AND_OVERRIDE_SEC": "ambient_old_555",
        }
        set_test_mode(True, enable_logging=True)
        try:
            with patch.dict(os.environ, ambient_patch, clear=False), \
                 patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                ws = WorkspaceConfig.from_workspace_dir(self.drift_root)
                with self.assertLogs("drift", level="DEBUG") as cm_logs:
                    res = render_package(ws, pkg_src)
                self.assertEqual(res.status, "SUCCESS")

                render_pkg = ws.render_path / "pkg_secret_overlap"
                # 1. Runtime precedence across internal & external renders:
                # Tier 1 [env.override] > Tier 3 ambient os.environ > Tier 4 [env.secrets] / secrets.env
                self.assertEqual(
                    (render_pkg / "overlap.conf").read_text(encoding="utf-8"),
                    "ws=override_wins_111\npkg=override_wins_222\namb=ambient_secret_raw_444\namb_ovr=override_wins_555\n",
                )
                self.assertEqual(
                    (render_pkg / "ext.conf").read_text(encoding="utf-8").strip(),
                    "WS_SHARED_SEC=override_wins_111|PKG_BOTH_SEC=override_wins_222|"
                    "AMBIENT_SEC=ambient_secret_raw_444|AMBIENT_AND_OVERRIDE_SEC=override_wins_555",
                )
                self.assertEqual(
                    (render_pkg / "dedup_escaped.conf").read_text(encoding="utf-8"),
                    "a=dup_val\nb=dup_val\nc=$PKG_BOTH_SEC\nd=${WS_SHARED_SEC}\n",
                )

                log_text = "\n".join(cm_logs.output)
                # 2. Internal template log masks ALL 4 secret keys (including overridden & ambient-won secrets)
                overlap_internal = [
                    l for l in cm_logs.output
                    if "[Internal] Template vars" in l and "overlap.envst.conf" in l
                ]
                self.assertEqual(len(overlap_internal), 1, overlap_internal)
                self.assertIn("(4 used)", overlap_internal[0])
                for secret_key in ("WS_SHARED_SEC", "PKG_BOTH_SEC", "AMBIENT_SEC", "AMBIENT_AND_OVERRIDE_SEC"):
                    self.assertIn(f"'{secret_key}': '****'", overlap_internal[0])

                # 3. External env-diff log masks added/updated overlapping secrets and omits unchanged AMBIENT_SEC
                ext_diffs = [l for l in cm_logs.output if "[External] Env diff" in l]
                self.assertEqual(len(ext_diffs), 1, ext_diffs)
                self.assertIn("'WS_SHARED_SEC': '****'", ext_diffs[0])
                self.assertIn("'PKG_BOTH_SEC': '****'", ext_diffs[0])
                self.assertIn("'AMBIENT_AND_OVERRIDE_SEC': '****'", ext_diffs[0])
                self.assertNotIn("'AMBIENT_SEC'", ext_diffs[0])

                # 4. Zero-var and deduplicated/escaped internal template logs
                zero_internal = [
                    l for l in cm_logs.output
                    if "[Internal] Template vars" in l and "zero_vars.envst.conf" in l
                ]
                self.assertEqual(len(zero_internal), 1, zero_internal)
                self.assertIn("(0 used)", zero_internal[0])
                self.assertTrue(zero_internal[0].endswith(": {}"), zero_internal[0])

                dedup_internal = [
                    l for l in cm_logs.output
                    if "[Internal] Template vars" in l and "dedup_escaped.envst.conf" in l
                ]
                self.assertEqual(len(dedup_internal), 1, dedup_internal)
                self.assertIn("(1 used)", dedup_internal[0])
                self.assertIn("'DUP_VAR': 'dup_val'", dedup_internal[0])
                self.assertNotIn("PKG_BOTH_SEC", dedup_internal[0])
                self.assertNotIn("WS_SHARED_SEC", dedup_internal[0])

                # 5. None of the secret, ambient, or override values for secret keys may appear in DEBUG logs
                for forbidden in (
                    "ws_secret_raw_111",
                    "override_wins_111",
                    "pkg_secret_raw_222",
                    "override_wins_222",
                    "file_secret_raw_333",
                    "ambient_secret_raw_444",
                    "file_secret_raw_555",
                    "ambient_old_555",
                    "override_wins_555",
                ):
                    self.assertNotIn(forbidden, log_text)
        finally:
            set_test_mode(True, enable_logging=False)

    def test_windows_internal_render_cache_projection_and_masked_debug_log_case_insensitivity(self) -> None:
        """Verifies internal render substitution, masked debug logs, and Render DAG projection share unified Windows case-insensitivity."""
        import sys
        from io import StringIO
        from unittest.mock import patch
        from drift.core.constants import set_test_mode
        from drift.render.render_core import render_template_internal
        from drift.render.render_dag import JsonNode
        from drift.render.render_expansion import ExpansionContext
        from drift.utils.env_utils import EnvConfig, build_env_impact

        tmpl = self.src_dir / "win_case.envst.conf"
        tmpl.parent.mkdir(parents=True, exist_ok=True)
        tmpl.write_text("t=${app_theme}|s=${my_sec}|o=${DRIFT_OS}\n", encoding="utf-8")

        engine = RenderEngineConfig(name="envsubst", suffix="envst", render_command=("internal",))

        set_test_mode(True, enable_logging=True)
        try:
            with patch.object(sys, "platform", "win32"), \
                 patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                canonical_env = {
                    "APP_THEME": "light",
                    "MY_SEC": "secret_val",
                    "drift_os": "windows",
                }
                with self.assertLogs("drift.render.render_core", level="DEBUG") as cm_logs:
                    rendered = render_template_internal(
                        tmpl,
                        env=canonical_env,
                        mask_env_keys={"my_sec"},
                    )
                self.assertEqual(rendered, "t=light|s=secret_val|o=windows\n")
                log_line = "\n".join(cm_logs.output)
                self.assertIn("[Internal] Template vars (3 used) for", log_line)
                self.assertIn("'app_theme': 'light'", log_line)
                self.assertIn("'my_sec': '****'", log_line)
                self.assertIn("'DRIFT_OS': 'windows'", log_line)
                self.assertNotIn("secret_val", log_line)

                # Render DAG projection uses the same canonical lookup so host APP_THEME changes invalidate cache
                from drift.render.render_cache import RenderCache
                impact_v1 = build_env_impact(
                    EnvConfig(default={"app_theme": "dark"}, secrets={"my_sec": "secret_val"}),
                    all_facts={"drift_os": "windows"},
                )
                with patch.dict("os.environ", {"APP_THEME": "light"}, clear=False):
                    ctx1 = ExpansionContext(
                        package_name="win_pkg",
                        enable_render=True,
                        env_node=JsonNode(impact_v1.restricted_env()),
                        render_engines=RenderEngineRegistry([engine]),
                        env_impact=impact_v1,
                        drift_root=self.drift_root,
                        package_render_dir=self.drift_root / "render" / "win_pkg",
                        package_src_dir=self.src_dir,
                        cache=RenderCache(),
                    )
                    node1 = ctx1.resolve_env_node_for_engine(engine, tmpl)
                with patch.dict("os.environ", {"APP_THEME": "solarized"}, clear=False):
                    ctx2 = ExpansionContext(
                        package_name="win_pkg",
                        enable_render=True,
                        env_node=JsonNode(impact_v1.restricted_env()),
                        render_engines=RenderEngineRegistry([engine]),
                        env_impact=impact_v1,
                        drift_root=self.drift_root,
                        package_render_dir=self.drift_root / "render" / "win_pkg",
                        package_src_dir=self.src_dir,
                        cache=RenderCache(),
                    )
                    node2 = ctx2.resolve_env_node_for_engine(engine, tmpl)
                assert node1 is not None and node2 is not None
                self.assertEqual(node1.data["app_theme"], "light")
                self.assertEqual(node1.data["DRIFT_OS"], "windows")
                self.assertEqual(node2.data["app_theme"], "solarized")
                self.assertNotEqual(node1.merkle_hash, node2.merkle_hash)
        finally:
            set_test_mode(True, enable_logging=False)


if __name__ == "__main__":
    unittest.main()

