"""Tests for rendering and compiling engines using pathlib."""

import os
import sys
import shutil
import tests  # noqa: F401
import tempfile
import unittest
import subprocess
from io import StringIO
from unittest.mock import patch, MagicMock
from pathlib import Path
from typing import cast, Any, List, Tuple, Union

from drift.core.constants import (
    CONFIG_DIR_NAME,
    WORKSPACE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    SECRETS_ENV_FILE_NAME,
    INTERNAL_RENDER_COMMAND,
    DRIFT_HOOKS_DIR_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_HOOKS_DIR_NAME,
    set_test_mode,
)
from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig
from drift.config.package_config import PackageConfig
from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry
from drift.render.render_core import render_template, render_template_to_file, RenderError
from drift.utils.toml_utils import parse_toml
from drift.utils.host_facts import get_cached_system_facts


class TestRenderEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_env_settings_passed_to_envsubst_render_engine(self) -> None:
        import shutil
        # Check if envsubst is available on the system
        if not shutil.which("envsubst"):
            self.skipTest("envsubst command is not available on this system")

        from drift.render.render_core import render_template

        # Create config directory and files
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)

        drift_toml_path = config_dir / "drift_workspace.toml"
        drift_toml_path.write_text("""
            [workspace]
            render_directory = "my_render"

            [packages.enable]
            DEFAULT = false

            [env.default]
            MY_CUSTOM_ENV_VAR = "hello_from_drift_toml"
            """, encoding="utf-8")

        # Load workspace configuration
        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)

        # Confirm the environment variable is loaded in workspace_config.env_resolve
        self.assertEqual(workspace_config.env_resolve.effective.default.get("MY_CUSTOM_ENV_VAR"), "hello_from_drift_toml")

        # Create a template file that uses envsubst
        template_path = self.drift_root / "test_envsubst_template.envst"
        template_path.write_text("Greeting: $MY_CUSTOM_ENV_VAR", encoding="utf-8")

        # Create an empty dummy input file to satisfy %i validation
        dummy_input = self.drift_root / "dummy.sh"
        dummy_input.write_text("", encoding="utf-8")

        # Set up an envsubst engine config with both %i and %s
        engine_config = RenderEngineConfig(
            name="envsubst",
            input_file=Path("dummy.sh"),
            suffix="envst",
            render_command=("bash", "-c", "source %i && envsubst < %s")
        )

        # Call render_template with explicit resolved env dict (zero os.environ mutation)
        output = render_template(
            engine_config=engine_config,
            drift_root=self.drift_root,
            template_file_path=template_path,
            input_file_path=dummy_input,
            env=workspace_config.env_resolve.impact.full_env(),
        )

        # Verify that envsubst successfully substituted the variable defined under [env.default] in drift_workspace.toml
        self.assertEqual(output.strip(), "Greeting: hello_from_drift_toml")

    def test_render_template_success_with_input_file(self) -> None:
        # Create an input file (shell script defining a variable)
        input_path = self.drift_root / "env.sh"
        input_path.write_text("export MY_TEST_VAR='drift_rendered_value'\n", encoding="utf-8")

        # Create a template file
        template_path = self.drift_root / "template.sh"
        template_path.write_text("echo -n $MY_TEST_VAR", encoding="utf-8")

        # Set up engine config
        engine_config = RenderEngineConfig(
            name="bash_env_engine",
            input_file=Path("env.sh"),
            suffix="sh",
            render_command=("bash", "-c", "source %i && source %s")
        )

        # Call render_template with explicit input file path and drift_root
        output = render_template(
            engine_config=engine_config,
            drift_root=self.drift_root,
            template_file_path=template_path,
            input_file_path=input_path
        )
        self.assertEqual(output, "drift_rendered_value")

    def test_render_template_missing_template_raises_file_not_found(self) -> None:
        engine_config = RenderEngineConfig(
            name="cat_engine",
            input_file=None,
            suffix="txt",
            render_command=("cat", "%s")
        )
        non_existent_path = self.drift_root / "non_existent.txt"
        with self.assertRaises(FileNotFoundError):
            render_template(
                engine_config=engine_config,
                drift_root=self.drift_root,
                template_file_path=non_existent_path,
            )

    def test_render_template_resolved_input_file_missing_raises_file_not_found(self) -> None:
        template_path = self.drift_root / "template.txt"
        template_path.write_text("Some template content", encoding="utf-8")

        engine_config = RenderEngineConfig(
            name="env_engine",
            input_file=Path("non_existent_env.sh"),
            suffix="sh",
            render_command=("bash", "-c", "source %i && cat %s")
        )
        # Calling without passing explicit input_file_path will try to resolve relative to 'config' under drift_root
        with self.assertRaises(FileNotFoundError):
            render_template(
                engine_config=engine_config,
                drift_root=self.drift_root,
                template_file_path=template_path
            )

    def test_render_template_missing_input_raises_render_error_if_unresolved(self) -> None:
        from drift.core.exceptions import ConfigError

        template_path = self.drift_root / "template.txt"
        template_path.write_text("Some template content", encoding="utf-8")

        # Direct construction rejects %i with input_file=None via ConfigError
        with self.assertRaises(ConfigError):
            RenderEngineConfig(
                name="env_engine",
                input_file=None,
                suffix="sh",
                render_command=("bash", "-c", "source %i && cat %s"),
            )

        # FrozenInstanceError blocks direct mutation; corrupting via object.__setattr__ still hits the runtime RenderError guard
        from dataclasses import FrozenInstanceError
        engine_config = RenderEngineConfig(
            name="env_engine",
            input_file=Path("dummy.sh"),
            suffix="sh",
            render_command=("bash", "-c", "source %i && cat %s"),
        )
        with self.assertRaises(FrozenInstanceError):
            engine_config.input_file = None  # type: ignore[misc]
        object.__setattr__(engine_config, "input_file", None)
        with self.assertRaises(RenderError):
            render_template(
                engine_config=engine_config,
                drift_root=self.drift_root,
                template_file_path=template_path
            )

    def test_render_template_without_input_placeholder_or_empty_command(self) -> None:
        from drift.core.exceptions import ConfigError

        template_path = self.drift_root / "template.txt"
        template_path.write_text("Some content", encoding="utf-8")

        # Command without %i placeholder and with input_file=None succeeds cleanly
        engine_config_no_input = RenderEngineConfig(
            name="no_input_i",
            input_file=None,
            suffix="txt",
            render_command=("cat", "%s")
        )
        output = render_template(
            engine_config=engine_config_no_input,
            drift_root=self.drift_root,
            template_file_path=template_path,
        )
        self.assertEqual(output, "Some content")

        # Direct construction with empty render_command raises ConfigError
        with self.assertRaises(ConfigError):
            RenderEngineConfig(
                name="empty_cmd",
                input_file=None,
                suffix="txt",
                render_command=(),
            )

        # FrozenInstanceError blocks direct mutation; corrupting via object.__setattr__ still hits RenderError in render_template
        from dataclasses import FrozenInstanceError
        engine_config_empty = RenderEngineConfig(
            name="empty_cmd",
            input_file=None,
            suffix="txt",
            render_command=("cat", "%s"),
        )
        with self.assertRaises(FrozenInstanceError):
            engine_config_empty.render_command = ()  # type: ignore[misc]
        object.__setattr__(engine_config_empty, "render_command", ())
        with self.assertRaises(RenderError) as ctx:
            render_template(
                engine_config=engine_config_empty,
                drift_root=self.drift_root,
                template_file_path=template_path,
            )
        self.assertIn("empty render_command", str(ctx.exception))

    def test_render_template_failure_raises_render_error(self) -> None:
        template_path = self.drift_root / "template.txt"
        template_path.write_text("Some content", encoding="utf-8")
        input_path = self.drift_root / "unused.sh"
        input_path.write_text("echo 'This won't be used'", encoding="utf-8")

        engine_config = RenderEngineConfig(
            name="failing_engine",
            input_file=Path("unused.sh"),
            suffix="sh",
            render_command=("false", "%i", "%s")
        )
        with self.assertRaises(RenderError) as ctx:
            render_template(
                engine_config=engine_config,
                drift_root=self.drift_root,
                template_file_path=template_path,
                input_file_path=input_path
            )
        self.assertIn("Render command failed with exit code", str(ctx.exception))

    def test_render_template_input_file_resolution(self) -> None:
        # Create template file
        template_path = self.drift_root / "template.sh"
        template_path.write_text("echo -n $MY_TEST_VAR", encoding="utf-8")

        # 1. Test resolving directly if input_file exists as absolute path
        input_path = self.drift_root / "my_env_file.sh"
        input_path.write_text("export MY_TEST_VAR='resolved_value'", encoding="utf-8")

        engine_config = RenderEngineConfig(
            name="env_engine",
            input_file=input_path, # Using absolute path
            suffix="sh",
            render_command=("bash", "-c", "source %i && source %s")
        )
        # Should auto-resolve because input_file is absolute/exists
        output = render_template(
            engine_config=engine_config,
            drift_root=self.drift_root,
            template_file_path=template_path
        )
        self.assertEqual(output, "resolved_value")

    def test_render_template_relative_input_file_resolution(self) -> None:
        # Create template file
        template_path = self.drift_root / "template.sh"
        template_path.write_text("echo -n $MY_TEST_VAR", encoding="utf-8")

        # Create temporary config folder and input file inside self.drift_root (representing drift_root)
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_input_file = "test_env_for_resolution.sh"
        config_input_path = config_dir / config_input_file
        config_input_path.write_text("export MY_TEST_VAR='config_resolved_value'", encoding="utf-8")

        engine_config = RenderEngineConfig(
            name="env_engine",
            input_file=Path(config_input_file), # Relative path
            suffix="sh",
            render_command=("bash", "-c", "source %i && source %s")
        )
        output = render_template(
            engine_config=engine_config,
            drift_root=self.drift_root,
            template_file_path=template_path
        )
        self.assertEqual(output, "config_resolved_value")

    def test_render_template_to_file_creates_output(self) -> None:
        template_path = self.drift_root / "template.txt"
        template_path.write_text("Hello World!", encoding="utf-8")

        # Create a dummy input file
        input_path = self.drift_root / "input.txt"
        input_path.write_text("unused", encoding="utf-8")

        engine_config = RenderEngineConfig(
            name="cat_engine",
            input_file=Path("unused.txt"),
            suffix="txt",
            render_command=("cat", "%s")
        )

        output_path = self.drift_root / "nested" / "output.txt"
        render_template_to_file(
            engine_config=engine_config,
            drift_root=self.drift_root,
            template_file_path=template_path,
            output_file_path=output_path,
            input_file_path=input_path
        )

        # Verify output exists and contains exact content
        self.assertTrue(output_path.is_file())
        self.assertEqual(output_path.read_text(encoding="utf-8").strip(), "Hello World!")


class TestDependencyResolver(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_find_engine_for_file(self) -> None:
        registry = RenderEngineRegistry([
            RenderEngineConfig(name="envsubst", input_file=Path("env.bash"), suffix="envst", render_command=("cmd",)),
            RenderEngineConfig(name="mustache", input_file=Path("mustache.json"), suffix="mustache", render_command=("cmd",)),
        ])
        # Match by intermediate segment
        engine1 = registry.find_engine_for_file("mustache.envst.json")
        self.assertIsNotNone(engine1)
        assert engine1 is not None
        self.assertEqual(engine1.name, "envsubst")
        # Match by terminal suffix
        engine2 = registry.find_engine_for_file("mustache.mustache")
        self.assertIsNotNone(engine2)
        assert engine2 is not None
        self.assertEqual(engine2.name, "mustache")
        # No match
        self.assertIsNone(registry.find_engine_for_file("static.json"))

    def test_strip_engine_suffix(self) -> None:
        envst_engine = RenderEngineConfig(name="envsubst", input_file=None, suffix="envst", render_command=("internal",))
        mustache_engine = RenderEngineConfig(name="mustache", input_file=None, suffix="mustache", render_command=("internal",))
        
        self.assertEqual(envst_engine.strip_suffix("mustache.envst.json"), "mustache.json")
        self.assertEqual(mustache_engine.strip_suffix("settings.mustache.json"), "settings.json")
        self.assertEqual(envst_engine.strip_suffix("mustache.envst"), "mustache")
        self.assertEqual(envst_engine.strip_suffix("no_suffix.json"), "no_suffix.json")
        self.assertEqual(
            envst_engine.strip_suffix("file.envst.extra.envst.json"),
            "file.envst.extra.json"
        )


class TestRenderPackage(unittest.TestCase):
    def setUp(self) -> None:
        set_test_mode(True)
        self.original_environ = dict(os.environ)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()
        os.environ.clear()
        os.environ.update(self.original_environ)

    def test_render_package_success_static_config(self) -> None:
        from drift.render.render_package import render_package
        from drift.config.workspace_config import WorkspaceConfig
        from drift.config.render_engine_config import RenderEngineConfig

        drift_root = self.drift_root

        # 1. Create config and env file
        config_dir = drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        with open(config_dir / "env.sh", "w", encoding="utf-8") as f:
            f.write("export MY_ENV_VAR='drift_render_test'\n")

        # 2. Setup WorkspaceConfig
        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
        )
        envsubst_engine = RenderEngineConfig(
            name="envsubst",
            input_file=config_dir / "env.sh",
            suffix="envst",
            render_command=("bash", "-c", "source %i && envsubst < %s")
        )
        workspace_config.render_engine_configs = RenderEngineRegistry([envsubst_engine])

        # 3. Create a package src directory
        pkg_dir = drift_root / "src" / "my_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # 4. Write static package config
        with open(pkg_dir / "drift_package.toml", "w", encoding="utf-8") as f:
            f.write("""
            [package]
            enable_render = true
            """)

        # 5. Write static file and template file
        with open(pkg_dir / "static.txt", "w", encoding="utf-8") as f:
            f.write("Static content")

        with open(pkg_dir / "templated.envst.txt", "w", encoding="utf-8") as f:
            f.write("Rendered: $MY_ENV_VAR")

        # 6. Run render_package
        render_package(workspace_config, pkg_dir)

        # 7. Verify outputs in render/my_pkg/
        render_pkg_dir = drift_root / "render" / "my_pkg"

        # Verify static file was copied
        self.assertTrue((render_pkg_dir / "static.txt").is_file())
        self.assertEqual((render_pkg_dir / "static.txt").read_text(encoding="utf-8"), "Static content")

        # Verify template was rendered
        self.assertTrue((render_pkg_dir / "templated.txt").is_file())
        self.assertEqual((render_pkg_dir / "templated.txt").read_text(encoding="utf-8"), "Rendered: drift_render_test")

        # Verify drift_package.toml was dumped to .drift/drift_package.toml since it is static
        self.assertTrue((render_pkg_dir / ".drift" / PACKAGE_CONFIG_FILE_NAME).is_file())
        rendered_config = parse_toml((render_pkg_dir / ".drift" / PACKAGE_CONFIG_FILE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(rendered_config.get("package", {}).get("enable_render"), True)

    def test_render_package_disabled(self) -> None:
        """Verifies that enable_render=False copies all files as static assets without template engine compilation."""
        from drift.render.render_package import render_package
        from drift.config.workspace_config import WorkspaceConfig
        from drift.config.render_engine_config import RenderEngineConfig

        drift_root = self.drift_root
        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(name="envst", suffix="envst", render_command=("internal",))
            ])
        )

        pkg_dir = drift_root / "src" / "my_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # package config with enable_render = false
        with open(pkg_dir / "drift_package.toml", "w", encoding="utf-8") as f:
            f.write("""
            [package]
            enable_render = false
            """)

        with open(pkg_dir / "static.txt", "w", encoding="utf-8") as f:
            f.write("Static content")

        with open(pkg_dir / "config.txt.envst", "w", encoding="utf-8") as f:
            f.write("Unrendered $VARIABLE")

        hooks_dir = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "hook.sh.envst").write_text("#!/bin/sh\necho $VARIABLE\n", encoding="utf-8")

        # Run render_package
        res = render_package(workspace_config, pkg_dir)
        self.assertEqual(res.status, "SUCCESS")

        # Verify render dir contains config file in .drift/, static.txt, and unrendered config.txt.envst
        render_pkg_dir = drift_root / "render" / "my_pkg"
        self.assertTrue((render_pkg_dir / ".drift" / PACKAGE_CONFIG_FILE_NAME).exists())
        rendered_config = parse_toml((render_pkg_dir / ".drift" / PACKAGE_CONFIG_FILE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(rendered_config.get("package", {}).get("enable_render"), False)

        # Static file copied
        self.assertTrue((render_pkg_dir / "static.txt").exists())
        self.assertEqual((render_pkg_dir / "static.txt").read_text(encoding="utf-8"), "Static content")

        # Template was NOT compiled (remains config.txt.envst as static copy)
        self.assertTrue((render_pkg_dir / "config.txt.envst").exists())
        self.assertFalse((render_pkg_dir / "config.txt").exists())
        self.assertEqual((render_pkg_dir / "config.txt.envst").read_text(encoding="utf-8"), "Unrendered $VARIABLE")

        # Phase 2 hook template was also NOT compiled when enable_render=False
        render_hooks_dir = render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        self.assertTrue((render_hooks_dir / "hook.sh.envst").is_file())
        self.assertFalse((render_hooks_dir / "hook.sh").exists())

    def test_render_package_with_empty_directories(self) -> None:
        """Verifies that empty directories in source packages are created in render/ without raising IsADirectoryError."""
        from drift.render.render_package import render_package
        from drift.config.workspace_config import WorkspaceConfig

        drift_root = self.drift_root
        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
        )

        pkg_dir = drift_root / "src" / "pkg_with_empty_dirs"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # Create empty directory and nested empty directory
        empty_dir = pkg_dir / "empty_folder"
        empty_dir.mkdir(parents=True, exist_ok=True)

        nested_empty_dir = pkg_dir / "nested" / "sub_empty"
        nested_empty_dir.mkdir(parents=True, exist_ok=True)

        # Create symlink to an empty directory outside the package
        external_empty_dir = drift_root / "external_empty"
        external_empty_dir.mkdir(parents=True, exist_ok=True)
        symlink_to_empty = pkg_dir / "link_to_empty"
        try:
            symlink_to_empty.symlink_to(external_empty_dir, target_is_directory=True)
        except OSError:
            pass

        with open(pkg_dir / "drift_package.toml", "w", encoding="utf-8") as f:
            f.write("""
            [package]
            install_method = "symlink"
            """)

        with open(pkg_dir / "regular_file.txt", "w", encoding="utf-8") as f:
            f.write("Regular file content")

        # Run render_package - must succeed without IsADirectoryError
        res = render_package(workspace_config, pkg_dir)
        self.assertEqual(res.status, "SUCCESS")

        # Verify directories are created in render/
        render_pkg_dir = drift_root / "render" / "pkg_with_empty_dirs"
        self.assertTrue((render_pkg_dir / "empty_folder").is_dir())
        self.assertTrue((render_pkg_dir / "nested" / "sub_empty").is_dir())
        if symlink_to_empty.exists() or symlink_to_empty.is_symlink():
            self.assertTrue((render_pkg_dir / "link_to_empty").is_dir())
        self.assertTrue((render_pkg_dir / "regular_file.txt").is_file())

    def test_render_package_templated_config_package_toml(self) -> None:
        from drift.render.render_package import render_package
        from drift.config.workspace_config import WorkspaceConfig
        from drift.config.render_engine_config import RenderEngineConfig

        drift_root = self.drift_root

        config_dir = drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        with open(config_dir / "env.sh", "w", encoding="utf-8") as f:
            f.write("export PKG_NAME='rendered_pkg_name'\n")

        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
        )
        envsubst_engine = RenderEngineConfig(
            name="envsubst",
            input_file=Path("env.sh"),
            suffix="envst",
            render_command=("bash", "-c", "source %i && envsubst < %s")
        )
        workspace_config.render_engine_configs = RenderEngineRegistry([envsubst_engine])

        pkg_dir = drift_root / "src" / "my_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # Write templated package config
        with open(pkg_dir / "package.envst.toml", "w", encoding="utf-8") as f:
            f.write("""
            [package]
            name = "$PKG_NAME"
            enable_render = true
            """)

        with self.assertRaises(FileNotFoundError) as ctx:
            # Run render_package
            render_package(workspace_config, pkg_dir)
        self.assertIn("not found", str(ctx.exception))

    def test_render_package_templated_config_drift_package_toml(self) -> None:
        from drift.render.render_package import render_package
        from drift.config.workspace_config import WorkspaceConfig
        from drift.config.render_engine_config import RenderEngineConfig

        drift_root = self.drift_root

        config_dir = drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        with open(config_dir / "env.sh", "w", encoding="utf-8") as f:
            f.write("export PKG_NAME='rendered_pkg_name'\n")

        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
        )
        envsubst_engine = RenderEngineConfig(
            name="envsubst",
            input_file=config_dir / Path("env.sh"),
            suffix="envst",
            render_command=("bash", "-c", "source %i && envsubst < %s")
        )
        workspace_config.render_engine_configs = RenderEngineRegistry([envsubst_engine])

        pkg_dir = drift_root / "src" / "my_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # Write templated package config
        tmp_base = Path("/tmp").resolve().as_posix()
        with open(pkg_dir / "drift_package.envst.toml", "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "my_pkg"
            target_directory = "{tmp_base}/$PKG_NAME"
            enable_render = true
            """)

        # Run render_package
        render_package(workspace_config, pkg_dir)

        # Verify output in render/my_pkg/
        render_pkg_dir = drift_root / "render" / "my_pkg"

        # drift_package.toml was rendered (loaded from package.envst.toml) and placed into .drift/drift_package.toml
        rendered_config_path = render_pkg_dir / ".drift" / PACKAGE_CONFIG_FILE_NAME
        self.assertTrue(rendered_config_path.is_file())
        content = rendered_config_path.read_text(encoding="utf-8")
        self.assertIn("rendered_pkg_name", content)

        # There shouldn't be any package.envst.toml in render dir
        self.assertFalse((render_pkg_dir / "package.envst.toml").exists())
        self.assertFalse((render_pkg_dir / "drift_package.envst.toml").exists())

    def test_render_package_with_chained_engine_inputs(self) -> None:
        """Verifies that the incremental Merkle DAG natively renders chained engine input dependencies."""
        from drift.render.render_package import render_package
        from drift.config.workspace_config import WorkspaceConfig
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry

        drift_root = self.drift_root

        # 1. Setup config files for chained engines: env.sh -> mustache.envst.json -> mustache.json
        config_dir = drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        env_sh = config_dir / "env.sh"
        env_sh.write_text("export APP_GREETING='hello_from_chain'\n", encoding="utf-8")

        mustache_input_template = config_dir / "mustache.envst.json"
        mustache_input_template.write_text('{"greeting": "$APP_GREETING"}', encoding="utf-8")

        envsubst_engine = RenderEngineConfig(
            name="envsubst",
            input_file=env_sh,
            suffix="envst",
            render_command=("bash", "-c", "source %i && envsubst < %s"),
        )
        mustache_engine = RenderEngineConfig(
            name="mustache",
            input_file=mustache_input_template,
            suffix="mustache",
            render_command=("bash", "-c", "cat %i %s"),
        )

        workspace_config = WorkspaceConfig(drift_root=drift_root)
        workspace_config.render_engine_configs = RenderEngineRegistry([
            envsubst_engine,
            mustache_engine,
        ])

        # 2. Setup package with a template using mustache
        pkg_dir = drift_root / "src" / "chain_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "drift_package.toml").write_text("[package]\nenable_render = true\n", encoding="utf-8")
        (pkg_dir / "app_config.mustache").write_text("payload_data\n", encoding="utf-8")

        # 3. Render package
        res = render_package(workspace_config, pkg_dir)
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.rendered_files, ["app_config"])
        self.assertEqual(res.copied_static_files, [])

        # 4. Check intermediate engine input was compiled into render/chain_pkg/.drift/render/workspace/
        compiled_input = drift_root / "render" / "chain_pkg" / ".drift" / "render" / "workspace" / "mustache.json"
        self.assertTrue(compiled_input.is_file())
        self.assertEqual(compiled_input.read_text(encoding="utf-8").strip(), '{"greeting": "hello_from_chain"}')

        # 5. Check output file in render/chain_pkg/app_config
        output_file = drift_root / "render" / "chain_pkg" / "app_config"
        self.assertTrue(output_file.is_file())
        output_text = output_file.read_text(encoding="utf-8")
        self.assertIn('{"greeting": "hello_from_chain"}', output_text)
        self.assertIn("payload_data", output_text)

    def test_render_all_packages(self) -> None:
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.config.workspace_config import WorkspaceConfig

        drift_root = self.drift_root

        # Setup WorkspaceConfig
        # pkg_a is explicitly enabled (True)
        # pkg_b is explicitly disabled (False)
        # pkg_c is not listed, but packages_enable_default is True
        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
            packages_enable={
                "pkg_a": True,
                "pkg_b": False,
            },
            packages_enable_default=True
        )

        # Create package source folders under src/
        for pkg_name in ("pkg_a", "pkg_b", "pkg_c"):
            pkg_dir = drift_root / "src" / pkg_name
            pkg_dir.mkdir(parents=True, exist_ok=True)
            with open(pkg_dir / "drift_package.toml", "w", encoding="utf-8") as f:
                f.write(f"""
                [package]
                name = "{pkg_name}"
                enable_render = true
                """)
            with open(pkg_dir / "file.txt", "w", encoding="utf-8") as f:
                f.write(f"Content for {pkg_name}")

        # Run run_primitive_2_render_packages
        run_primitive_2_render_packages(workspace_config)

        # Verify pkg_a is rendered
        self.assertTrue((drift_root / "render" / "pkg_a" / "file.txt").is_file())
        # Verify pkg_b is NOT rendered
        self.assertFalse((drift_root / "render" / "pkg_b" / "file.txt").exists())
        # Verify pkg_c is rendered (due to default=True)
        self.assertTrue((drift_root / "render" / "pkg_c" / "file.txt").is_file())

    def test_run_primitive_3_commit_render_repo(self) -> None:
        from drift.primitives.render_repo import run_primitive_3_commit_render_repo
        from drift.config.workspace_config import WorkspaceConfig
        import subprocess

        drift_root = self.drift_root
        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
        )

        # 1. Create render directory
        render_dir = drift_root / "render"
        render_dir.mkdir(parents=True, exist_ok=True)

        # 2. Initialize a git repository inside the render directory
        # Also, configure standard dummy git user for testing environments to avoid commit issues
        subprocess.run(["git", "init"], cwd=render_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=render_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=render_dir, capture_output=True, check=True)

        # 3. Create uncommitted files
        (render_dir / "pkg_a").mkdir()
        (render_dir / "pkg_a" / "file.txt").write_text("pkg_a rendered")
        (render_dir / "pkg_b").mkdir()
        (render_dir / "pkg_b" / "file.txt").write_text("pkg_b rendered")

        # 4. Run commit render repo primitive
        commit_msg = "feat: render packages initial commit"
        run_primitive_3_commit_render_repo(workspace_config, commit_msg)

        # Verify commit message
        log_res = subprocess.run(
            ["git", "-C", render_dir.as_posix(), "log", "-1", "--pretty=%B"],
            capture_output=True,
            text=True,
            check=True
        )
        self.assertEqual(log_res.stdout.strip(), commit_msg)

        # 5. Modify both pkg_a and pkg_b
        (render_dir / "pkg_a" / "file.txt").write_text("pkg_a modified")
        (render_dir / "pkg_b" / "file.txt").write_text("pkg_b modified")

        # 6. Commit ONLY pkg_a using target_pkgs
        scoped_msg = "feat: update only pkg_a"
        run_primitive_3_commit_render_repo(workspace_config, scoped_msg, ["pkg_a"])

        # Verify pkg_a is committed and clean, but pkg_b still has unstaged/uncommitted changes
        status_res = subprocess.run(
            ["git", "-C", render_dir.as_posix(), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True
        )
        status_output = status_res.stdout.strip()
        self.assertNotIn("pkg_a/file.txt", status_output)
        self.assertIn("pkg_b/file.txt", status_output)

        # Verify the commit message of the scoped commit
        log_scoped = subprocess.run(
            ["git", "-C", render_dir.as_posix(), "log", "-1", "--pretty=%B"],
            capture_output=True,
            text=True,
            check=True
        )
        self.assertEqual(log_scoped.stdout.strip(), scoped_msg)

    def test_render_and_commit_multiple_packages(self) -> None:
        """Verifies rendering and committing multiple packages specifically."""
        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.config.workspace_config import WorkspaceConfig
        import subprocess

        drift_root = self.drift_root
        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
        )

        # 1. Create package source directories under src/
        for pkg_name in ("pkg_one", "pkg_two", "pkg_three"):
            pkg_dir = drift_root / "src" / pkg_name
            pkg_dir.mkdir(parents=True, exist_ok=True)
            with open(pkg_dir / "drift_package.toml", "w", encoding="utf-8") as f:
                f.write(f"""
                [package]
                name = "{pkg_name}"
                enable_render = true
                """)
            with open(pkg_dir / "file.txt", "w", encoding="utf-8") as f:
                f.write(f"Content for {pkg_name}")

        # 2. Render only pkg_one and pkg_two specifically
        run_primitive_2_render_packages(workspace_config, ["pkg_one", "pkg_two"])

        # Verify pkg_one and pkg_two are rendered, but pkg_three is NOT
        self.assertTrue((drift_root / "render" / "pkg_one" / "file.txt").is_file())
        self.assertTrue((drift_root / "render" / "pkg_two" / "file.txt").is_file())
        self.assertFalse((drift_root / "render" / "pkg_three" / "file.txt").exists())

        # 3. Setup git repo in render directory
        render_dir = drift_root / "render"
        subprocess.run(["git", "init"], cwd=render_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=render_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=render_dir, capture_output=True, check=True)

        # 4. Commit only pkg_one specifically
        run_primitive_3_commit_render_repo(workspace_config, "Commit pkg_one specifically", ["pkg_one"])

        # Verify pkg_one is committed and clean, but pkg_two is still untracked
        status_res = subprocess.run(
            ["git", "-C", render_dir.as_posix(), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True
        )
        status_output = status_res.stdout.strip()
        self.assertNotIn("pkg_one/", status_output)
        self.assertTrue("?? pkg_two/" in status_output or "?? pkg_two/file.txt" in status_output)

    def test_render_engine_input_dependency(self) -> None:
        """Verifies that engine input templates are rendered before package rendering."""
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.config.workspace_config import WorkspaceConfig
        from drift.config.render_engine_config import RenderEngineConfig

        drift_root = self.drift_root

        # 1. Setup config files:
        config_dir = drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)

        env_file_path = config_dir / "env.sh"
        env_file_path.write_text("export MY_VAL='orchestrated_value'", encoding="utf-8")

        mustache_template_path = config_dir / "mustache.envst.json"
        # Mustache input template that uses envsubst
        mustache_template_path.write_text('{"the_value": "$MY_VAL"}', encoding="utf-8")

        # 2. Setup WorkspaceConfig with engines
        workspace_config = WorkspaceConfig(
            drift_root=drift_root,
            packages_enable={"my_pkg": True}
        )
        envsubst_engine = RenderEngineConfig(
            name="envsubst",
            input_file=config_dir / "env.sh",
            suffix="envst",
            render_command=("bash", "-c", "source %i && envsubst < %s")
        )
        # Mustache engine depends on rendered mustache.json (from mustache.envst.json)
        mustache_engine = RenderEngineConfig(
            name="mustache",
            input_file=mustache_template_path,
            suffix="mustache",
            # We'll use a simple python command to 'render' mustache-like if mustache is not installed
            # But here we just want to verify the orchestration.
            # Using cat and some markers to simulate mustache.
            render_command=("bash", "-c", "cat %i %s")
        )
        workspace_config.render_engine_configs = RenderEngineRegistry([
            envsubst_engine,
            mustache_engine
        ])

        # 3. Create a package that uses mustache
        pkg_dir = drift_root / "src" / "my_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "drift_package.toml").write_text('[package]\nname = "my_pkg"\nenable_render = true', encoding="utf-8")
        (pkg_dir / "file.mustache.txt").write_text("Template content", encoding="utf-8")

        # 4. Run rendering
        run_primitive_2_render_packages(workspace_config)

        # 5. Verify engine input was rendered
        rendered_mustache_json = drift_root / "render" / "my_pkg" / ".drift" / "render" / "workspace" / "mustache.json"
        self.assertTrue(rendered_mustache_json.is_file())
        self.assertIn('"the_value": "orchestrated_value"', rendered_mustache_json.read_text(encoding="utf-8"))

        # 6. Verify package file was rendered using the rendered input
        rendered_pkg_file = drift_root / "render" / "my_pkg" / "file.txt"
        self.assertTrue(rendered_pkg_file.is_file())
        content = rendered_pkg_file.read_text(encoding="utf-8")
        # Since our simulated mustache command was 'cat %i %s', it should contain both
        self.assertIn('"the_value": "orchestrated_value"', content)
        self.assertIn("Template content", content)

    def test_render_package_name_starts_with_dot_dash(self) -> None:
        """Verifies that rendering a package whose name starts with 'dot-' preserves the name exactly."""
        from drift.render.render_package import render_package
        from drift.config.workspace_config import WorkspaceConfig

        # Setup WorkspaceConfig
        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
        )

        # Create package dir starting with dot-
        pkg_dir = self.drift_root / "src" / "dot-my_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        with open(pkg_dir / "drift_package.toml", "w", encoding="utf-8") as f:
            f.write("""
            [package]
            name = "dot-my_pkg"
            enable_render = true
            """)

        with open(pkg_dir / "file.txt", "w", encoding="utf-8") as f:
            f.write("static content")

        render_package(workspace_config, pkg_dir)

        # Verify output directory is 'render/dot-my_pkg' (name starting with 'dot-' is preserved)
        render_pkg_dir = self.drift_root / "render" / "dot-my_pkg"
        self.assertTrue(render_pkg_dir.is_dir())
        self.assertTrue((render_pkg_dir / "file.txt").is_file())
        self.assertEqual((render_pkg_dir / "file.txt").read_text(encoding="utf-8"), "static content")

    def test_render_package_skips_raw_hidden_files(self) -> None:
        """Verifies that render_package skips raw hidden files (starting with '.') except for .drift_ignore."""
        from drift.render.render_package import render_package
        from drift.config.workspace_config import WorkspaceConfig

        # Setup WorkspaceConfig
        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
        )

        # Create package dir
        pkg_dir = self.drift_root / "src" / "pkg_h"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        with open(pkg_dir / "drift_package.toml", "w", encoding="utf-8") as f:
            f.write("""
            [package]
            name = "pkg_h"
            enable_render = true
            """)

        # Add a valid .drift_ignore file
        with open(pkg_dir / ".drift_ignore", "w", encoding="utf-8") as f:
            f.write("# ignore config")

        # Add a raw hidden file (should be skipped)
        with open(pkg_dir / ".hidden_file.txt", "w", encoding="utf-8") as f:
            f.write("hidden content")

        # Add a normal file (should not be skipped)
        with open(pkg_dir / "normal.txt", "w", encoding="utf-8") as f:
            f.write("normal content")

        # Setup logger spy to verify print info
        from drift.core.constants import set_test_mode
        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()):
                with self.assertLogs("drift.render.render_package", level="INFO") as log_capture:
                    render_package(workspace_config, pkg_dir)
        finally:
            set_test_mode(True, enable_logging=False)

        # Verify output directory
        render_pkg_dir = self.drift_root / "render" / "pkg_h"
        self.assertTrue(render_pkg_dir.is_dir())

        # Verify .drift_ignore was processed/copied into .drift/
        self.assertTrue((render_pkg_dir / ".drift" / ".drift_ignore").is_file())

        # Verify normal file was processed/copied
        self.assertTrue((render_pkg_dir / "normal.txt").is_file())

        # Verify .hidden_file.txt was skipped
        self.assertFalse((render_pkg_dir / ".hidden_file.txt").exists())

        # Verify SKIP warning message was logged
        self.assertTrue(any("Skipping hidden file" in log_msg for log_msg in log_capture.output))

    def test_secrets_env_parse_and_update_env_dict(self) -> None:
        from drift.utils.env_utils import parse_env_file, update_env_dict

        # Setup temporary secrets.env file
        config_dir = self.drift_root / CONFIG_DIR_NAME
        config_dir.mkdir(parents=True, exist_ok=True)
        secrets_file = config_dir / SECRETS_ENV_FILE_NAME

        secrets_file.write_text(
            "# This is a comment\n"
            "MY_SECRET_VAR=secret_value\n"
            "PRE_EXISTING_SECRET=new_secret_value\n",
            encoding="utf-8"
        )

        # 1. Parse secrets file
        secrets = parse_env_file(secrets_file)
        self.assertEqual(len(secrets), 2)
        self.assertEqual(secrets["MY_SECRET_VAR"], "secret_value")
        self.assertEqual(secrets["PRE_EXISTING_SECRET"], "new_secret_value")

        # 2. Apply parsed secrets strictly onto an in-memory dict (never os.environ)
        mem_env = {"PRE_EXISTING_SECRET": "old_value"}
        updated = update_env_dict(mem_env, secrets)
        self.assertIs(updated, mem_env)
        self.assertEqual(mem_env["MY_SECRET_VAR"], "secret_value")
        self.assertEqual(mem_env["PRE_EXISTING_SECRET"], "new_secret_value")
        self.assertNotIn("MY_SECRET_VAR", os.environ)

        # 3. Attempting to pass os.environ to update_env_dict is strictly rejected
        with self.assertRaises(ValueError):
            update_env_dict(os.environ, secrets)

    def test_run_primitive_2_renders_package_with_secrets(self) -> None:
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.config.workspace_config import WorkspaceConfig

        # Setup config
        config_dir = self.drift_root / CONFIG_DIR_NAME
        config_dir.mkdir(parents=True, exist_ok=True)
        
        # Write secrets.env
        secrets_file = config_dir / SECRETS_ENV_FILE_NAME
        secrets_file.write_text("PRIMITIVE_SECRET_VAR=ultimate_secret\n", encoding="utf-8")

        # Write a dummy envsubst.sh file so it can be resolved as non-empty
        envsubst_sh = config_dir / "envsubst.sh"
        envsubst_sh.write_text("#!/bin/bash\n", encoding="utf-8")

        # Setup drift_workspace.toml configuration
        drift_toml = config_dir / WORKSPACE_CONFIG_FILE_NAME
        drift_toml.write_text(
            "[workspace]\n"
            "source_directory = \"src\"\n"
            "render_directory = \"render\"\n\n"
            "[packages.enable]\n"
            "DEFAULT = true\n",
            encoding="utf-8"
        )

        # Write package config
        pkg_dir = self.drift_root / "src" / "pkg_sec"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        pkg_toml = pkg_dir / "drift_package.toml"
        pkg_toml.write_text("[package]\nname = \"pkg_sec\"\n", encoding="utf-8")

        # Write a file that references the secret
        tpl_file = pkg_dir / "secret_file.envst"
        tpl_file.write_text("The secret is: ${PRIMITIVE_SECRET_VAR}\n", encoding="utf-8")

        # Load workspace config
        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(
                name="envsubst",
                input_file=config_dir / "envsubst.sh",
                suffix="envst",
                render_command=("bash", "-c", "envsubst < %s # %i")
            )
        ])

        # Assert environment variable is NOT in current env
        self.assertNotIn("PRIMITIVE_SECRET_VAR", os.environ)

        # Execute render packages primitive 2
        run_primitive_2_render_packages(workspace_config, ["pkg_sec"])

        # Check that the secret was populated inside the rendered file
        rendered_file = self.drift_root / "render" / "pkg_sec" / "secret_file"
        self.assertTrue(rendered_file.is_file())
        self.assertIn("The secret is: ultimate_secret", rendered_file.read_text(encoding="utf-8"))

        # Assert environment variable is cleaned up from current environment
        self.assertNotIn("PRIMITIVE_SECRET_VAR", os.environ)

    def test_render_prepare_source_hook_generates_dynamic_files(self) -> None:
        """Verifies that prepare_source hook executes in src/pkg before rendering and can dynamically generate source templates."""
        pkg_dir = self.drift_root / "src" / "pkg_dynamic"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        scripts_dir = pkg_dir / DRIFT_HOOKS_DIR_NAME
        scripts_dir.mkdir()
        hook_script = scripts_dir / "gen_dynamic.sh"
        hook_script.write_text(
            "#!/bin/bash\n"
            "echo 'DYNAMIC_OUTPUT=123' > \"$drift_package_source_dir/dynamic_file.txt\"\n",
            encoding="utf-8"
        )
        hook_script.chmod(0o755)

        pkg_toml = pkg_dir / "drift_package.toml"
        pkg_toml.write_text(
            "[package]\n"
            "name = \"pkg_dynamic\"\n\n"
            "[hooks]\n"
            "prepare_source = \"drift_hooks/gen_dynamic.sh\"\n",
            encoding="utf-8"
        )

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
        )

        from drift.primitives.render_repo import run_primitive_2_render_packages
        run_primitive_2_render_packages(workspace_config, ["pkg_dynamic"])

        # Check that the dynamic file was created in src by the hook and then copied/rendered into render
        dynamic_src = pkg_dir / "dynamic_file.txt"
        self.assertTrue(dynamic_src.is_file())
        self.assertEqual(dynamic_src.read_text(encoding="utf-8").strip(), "DYNAMIC_OUTPUT=123")

        dynamic_render = self.drift_root / "render" / "pkg_dynamic" / "dynamic_file.txt"
        self.assertTrue(dynamic_render.is_file())
        self.assertEqual(dynamic_render.read_text(encoding="utf-8").strip(), "DYNAMIC_OUTPUT=123")

    def test_render_prepare_source_hook_failure_aborts_render(self) -> None:
        """Verifies that an error in prepare_source hook is not suppressed and aborts rendering."""
        pkg_dir = self.drift_root / "src" / "pkg_failing_hook"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        scripts_dir = pkg_dir / DRIFT_HOOKS_DIR_NAME
        scripts_dir.mkdir()

        hook_script = scripts_dir / "failing.sh"
        hook_script.write_text(
            "#!/bin/bash\n"
            "echo 'Fatal generation error' >&2\n"
            "exit 1\n",
            encoding="utf-8"
        )
        hook_script.chmod(0o755)

        pkg_toml = pkg_dir / "drift_package.toml"
        pkg_toml.write_text(
            "[package]\n"
            "name = \"pkg_failing_hook\"\n\n"
            "[hooks]\n"
            "prepare_source = \"drift_hooks/failing.sh\"\n",
            encoding="utf-8"
        )

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
        )

        from drift.primitives.render_repo import run_primitive_2_render_packages, RenderOptions
        from drift.hooks.lifecycle_hooks import HookExecFlags
        res = run_primitive_2_render_packages(
            workspace_config, ["pkg_failing_hook"], options=RenderOptions(flags=HookExecFlags(streaming=False))
        )
        self.assertEqual(res.status, "FAILED")
        self.assertIn("failed with exit code 1", cast(str, res.error_message))

    def test_default_package_envs_available_in_templates(self) -> None:
        """Verifies drift_package_name, drift_package_target_dir, and drift_package_install_method are available in templates."""
        # 1. Setup workspace config
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "envsubst.bash").write_text("# dummy env", encoding="utf-8")

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(
                    name="envsubst",
                    input_file=config_dir / "envsubst.bash",
                    suffix="envst",
                    render_command=("bash", "-c", "source %i && envsubst < %s")
                )
            ])
        )

        pkg_dir = self.drift_root / "src" / "pkg_env_test"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        custom_target = (self.drift_root / "custom" / "target" / "dir").as_posix()

        (pkg_dir / "drift_package.toml").write_text(f"""
            [package]
            name = "pkg_env_test"
            install_method = "copy"
            target_directory = "{custom_target}"
        """, encoding="utf-8")

        template_file = pkg_dir / "config.envst.json"
        template_file.write_text(
            '{"name": "$drift_package_name", "target": "$drift_package_target_dir", "method": "$drift_package_install_method"}',
            encoding="utf-8"
        )

        from drift.primitives.render_repo import run_primitive_2_render_packages
        run_primitive_2_render_packages(workspace_config, ["pkg_env_test"])

        rendered_output = self.drift_root / "render" / "pkg_env_test" / "config.json"
        self.assertTrue(rendered_output.exists())
        content = rendered_output.read_text(encoding="utf-8")
        self.assertIn('"name": "pkg_env_test"', content)
        self.assertIn(f'"target": "{custom_target}"', content)
        self.assertIn('"method": "copy"', content)

        # Ensure envs are cleaned up after rendering
        self.assertNotIn("drift_package_name", os.environ)
        self.assertNotIn("drift_package_target_dir", os.environ)
        self.assertNotIn("drift_package_install_method", os.environ)

    def test_primitive_2_partial_failure_proceeds_with_other_packages(self) -> None:
        """Tests that Primitive 2 continues rendering remaining packages when one package fails, and returns FAILED status."""
        from drift.config.workspace_config import WorkspaceConfig
        from drift.primitives.render_repo import run_primitive_2_render_packages

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"pkg_good": True, "pkg_broken": True},
            packages_enable_default=False
        )
        failing_engine = RenderEngineConfig(
            name="jinja2",
            input_file=None,
            suffix="jinja2",
            render_command=("false", "%s")
        )
        workspace_config.render_engine_configs = RenderEngineRegistry([failing_engine])

        # Setup pkg_good
        pkg_good_dir = self.drift_root / "src" / "pkg_good"
        pkg_good_dir.mkdir(parents=True, exist_ok=True)
        (pkg_good_dir / "drift_package.toml").write_text("[package]\ninstall_method = 'copy'\n", encoding="utf-8")
        (pkg_good_dir / "good_file.txt").write_text("hello world", encoding="utf-8")

        # Setup pkg_broken (contains .jinja2 template relying on disabled engine)
        pkg_broken_dir = self.drift_root / "src" / "pkg_broken"
        pkg_broken_dir.mkdir(parents=True, exist_ok=True)
        (pkg_broken_dir / "drift_package.toml").write_text("[package]\ninstall_method = 'copy'\n", encoding="utf-8")
        (pkg_broken_dir / "broken.jinja2").write_text("template data", encoding="utf-8")

        # Primitive 2 should return RenderResult with status="FAILED"
        res = run_primitive_2_render_packages(workspace_config)
        self.assertEqual(res.status, "FAILED")
        self.assertEqual(res.error_package, "pkg_broken")
        self.assertIn("pkg_broken", cast(str, res.error_message))
        self.assertIn("Render failed", cast(str, res.error_message))

        # But pkg_good should have rendered successfully!
        rendered_good_file = self.drift_root / "render" / "pkg_good" / "good_file.txt"
        self.assertTrue(rendered_good_file.exists())
        self.assertEqual(rendered_good_file.read_text(encoding="utf-8"), "hello world")

    def test_prepare_source_hook_static_in_src_copied_and_executed_with_src_cwd(self) -> None:
        """Verifies that a static prepare_source hook located inside src/ is copied into render/ before executing with cwd=src/."""
        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"pkg_static_hook": True},
            packages_enable_default=False
        )

        # Setup pkg_static_hook with a static prepare_source hook
        pkg_src_dir = self.drift_root / "src" / "pkg_static_hook"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        scripts_dir = pkg_src_dir / DRIFT_HOOKS_DIR_NAME
        scripts_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "pkg_static_hook"
        install_method = "copy"

        [hooks]
        prepare_source = "drift_hooks/generate_static.sh"
        """, encoding="utf-8")

        hook_script = scripts_dir / "generate_static.sh"
        hook_script.write_text("""#!/bin/sh
echo "STATIC_PREPARE_SOURCE_RAN" > generated_static_file.txt
""", encoding="utf-8")

        # Trigger prepare_source hook via PackageHooks
        pkg_config = PackageConfig.from_source_dir(
            pkg_src_dir,
            workspace_config=workspace_config,
        )
        pkg_config.hooks.trigger_prepare_source()

        # 1. Copied script should exist in render/pkg_static_hook/.drift/hooks/generate_static.sh
        copied_hook = self.drift_root / "render" / "pkg_static_hook" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "generate_static.sh"
        self.assertTrue(copied_hook.is_file())
        self.assertIn("STATIC_PREPARE_SOURCE_RAN", copied_hook.read_text(encoding="utf-8"))

        # 2. Output file from script execution should exist in render/pkg_static_hook/.drift/hooks (proving cwd was hook_path.parent)
        created_file = copied_hook.parent / "generated_static_file.txt"
        self.assertTrue(created_file.is_file())
        self.assertEqual(created_file.read_text(encoding="utf-8").strip(), "STATIC_PREPARE_SOURCE_RAN")

    def test_prepare_source_hook_rendered_in_render_dir_and_executed_with_src_cwd(self) -> None:
        """Verifies that a prepare_source hook located inside src/ is rendered into render/ before executing with cwd=hook_path.parent."""
        # Setup workspace config with envsubst engine
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "env.sh").write_text("#!/bin/bash\n", encoding="utf-8")

        envsubst_engine = RenderEngineConfig(
            name="envsubst",
            input_file=config_dir / "env.sh",
            suffix="envst",
            render_command=("bash", "-c", "source %i && envsubst < %s")
        )

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"pkg_hook": True},
            packages_enable_default=False
        )
        workspace_config.render_engine_configs = RenderEngineRegistry([envsubst_engine])

        # Setup pkg_hook with a templated prepare_source hook
        pkg_src_dir = self.drift_root / "src" / "pkg_hook"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        scripts_dir = pkg_src_dir / DRIFT_HOOKS_DIR_NAME
        scripts_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "pkg_hook"
        install_method = "copy"

        [hooks]
        prepare_source = "drift_hooks/generate.sh"
        """, encoding="utf-8")

        hook_script = scripts_dir / "generate.envst.sh"
        hook_script.write_text("""#!/bin/sh
echo "CREATED_BY_${drift_package_name}" > generated_file.txt
""", encoding="utf-8")

        # Trigger prepare_source hook via PackageHooks
        pkg_config = PackageConfig.from_source_dir(
            pkg_src_dir,
            workspace_config=workspace_config,
        )
        pkg_config.hooks.trigger_prepare_source()

        # 1. Rendered script should exist in render/pkg_hook/.drift/hooks/generate.sh
        rendered_hook = self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "generate.sh"
        self.assertTrue(rendered_hook.is_file())
        self.assertIn("CREATED_BY_pkg_hook", rendered_hook.read_text(encoding="utf-8"))

        # 2. Output file from script execution should exist in render/pkg_hook/.drift/hooks (proving cwd was hook_path.parent)
        created_file = rendered_hook.parent / "generated_file.txt"
        self.assertTrue(created_file.is_file())
        self.assertEqual(created_file.read_text(encoding="utf-8").strip(), "CREATED_BY_pkg_hook")

    def test_python_envsubst_direct(self) -> None:
        from drift.render.render_core import python_envsubst
        from drift.core.exceptions import RenderError, ConfigError

        # Valid substitutions with custom env dict
        env = {"USER": "alice", "APP_PORT": "8080"}
        res = python_envsubst("Hello $USER on ${APP_PORT}!", error_cls=RenderError, env=env)
        self.assertEqual(res, "Hello alice on 8080!")

        # Escaped variables with backslash are preserved as literals without substitution
        res_escaped = python_envsubst("Literal \\$USER and \\${APP_PORT} and \\${UNDEFINED_VAR}!", error_cls=RenderError, env=env)
        self.assertEqual(res_escaped, "Literal $USER and ${APP_PORT} and ${UNDEFINED_VAR}!")

        # Missing variable raises RenderError when error_cls=RenderError
        with self.assertRaises(RenderError) as ctx:
            python_envsubst("Missing: $NOT_SET_VAR", error_cls=RenderError, env=env)
        self.assertIn("Environment variable '$NOT_SET_VAR' referenced in template was not found", str(ctx.exception))

        # Missing variable raises ConfigError when error_cls=ConfigError
        with self.assertRaises(ConfigError) as ctx:
            python_envsubst("Missing: ${NOT_SET_VAR}", error_cls=ConfigError, env=env)
        self.assertIn("Environment variable '$NOT_SET_VAR' referenced in template was not found", str(ctx.exception))

    def test_render_template_envsubst_external_failure_no_fallback(self) -> None:
        """Verifies that external envsubst engine raises RenderError on failure without falling back to internal renderer."""
        from drift.render.render_core import render_template

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "envsubst.bash").write_text("export FALLBACK_VAR=should_not_fallback\n", encoding="utf-8")

        template_path = self.drift_root / "template.envst.txt"
        template_path.write_text("Value: ${FALLBACK_VAR}", encoding="utf-8")

        engine_config = RenderEngineConfig(
            name="envsubst",
            input_file=Path("envsubst.bash"),
            suffix="envst",
            render_command=("bash", "-c", "source %i && nonexistent_envsubst_binary_xyz < %s")
        )

        with patch.dict(os.environ, {"FALLBACK_VAR": "internal_rendered"}):
            with self.assertRaises(RenderError):
                render_template(
                    engine_config=engine_config,
                    drift_root=self.drift_root,
                    template_file_path=template_path
                )

    def test_render_template_internal_var_engine(self) -> None:
        """Verifies an internal render engine (e.g. [render.var] with render_command='internal')."""
        from drift.render.render_core import render_template

        template_path = self.drift_root / "config.var.toml"
        template_path.write_text("""
        theme = "$APP_THEME"
        port = ${APP_PORT}
        """, encoding="utf-8")

        engine_config = RenderEngineConfig(
            name="var",
            suffix="var",
            render_command=("internal",)
        )
        self.assertTrue(engine_config.is_internal)

        with patch.dict(os.environ, {"APP_THEME": "dracula", "APP_PORT": "9000"}):
            out = render_template(
                engine_config=engine_config,
                drift_root=self.drift_root,
                template_file_path=template_path
            )
            self.assertIn('theme = "dracula"', out)
            self.assertIn('port = 9000', out)

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes / chmod not supported on Windows")
    def test_rendered_file_preserves_template_permissions(self) -> None:
        """Verifies that rendered files preserve the exact file permissions (modes) of their template files."""
        from drift.render.render_core import render_template_to_file

        template_script = self.drift_root / "test_exec.sh.envst"
        template_script.write_text("#!/bin/sh\necho '$GREETING'\n", encoding="utf-8")
        template_script.chmod(0o755)

        rendered_script = self.drift_root / "test_exec.sh"

        engine_config = RenderEngineConfig(
            name="var",
            suffix="envst",
            render_command=("internal",)
        )

        with patch.dict(os.environ, {"GREETING": "hello world"}):
            render_template_to_file(
                engine_config=engine_config,
                drift_root=self.drift_root,
                template_file_path=template_script,
                output_file_path=rendered_script
            )

        # Mode of rendered script should match mode of template script (0o755)
        self.assertEqual(rendered_script.stat().st_mode & 0o777, template_script.stat().st_mode & 0o777)
        self.assertTrue(bool(rendered_script.stat().st_mode & 0o111))

    def test_no_hooks_bypasses_prepare_source_and_post_render_hooks(self) -> None:
        """Verifies that no_hooks=True completely bypasses prepare_source and post_render hook execution."""
        from drift.render.render_package import render_package, RenderOptions
        from drift.hooks.lifecycle_hooks import HookExecFlags

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"pkg_hooks_bypass": True},
            packages_enable_default=False
        )

        pkg_src_dir = self.drift_root / "src" / "pkg_hooks_bypass"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        scripts_dir = pkg_src_dir / DRIFT_HOOKS_DIR_NAME
        scripts_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "pkg_hooks_bypass"
        install_method = "copy"

        [hooks]
        prepare_source = "drift_hooks/fail_pre.sh"
        post_render = "drift_hooks/fail_post.sh"
        """, encoding="utf-8")

        # Create failing scripts that would fail if executed
        (scripts_dir / "fail_pre.sh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (scripts_dir / "fail_post.sh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (scripts_dir / "fail_pre.sh").chmod(0o755)
        (scripts_dir / "fail_post.sh").chmod(0o755)

        # 1. Direct hook functions with no_hooks=True should return SKIPPED without error
        pkg_config = PackageConfig.from_source_dir(
            pkg_src_dir,
            workspace_config=workspace_config,
        )
        hook_res = pkg_config.hooks.trigger_prepare_source(
            flags=HookExecFlags(no_hooks=True),
        )
        self.assertEqual(hook_res.status, "SKIPPED")

        # 2. Rendering package with no_hooks=True should succeed without executing failing hooks
        result = render_package(workspace_config, pkg_src_dir, options=RenderOptions(flags=HookExecFlags(no_hooks=True)))
        self.assertEqual(result.status, "SUCCESS")

    def test_render_package_with_subfolder_source_directory(self) -> None:
        """Verifies that only files inside package source_directory subfolder are rendered."""
        from drift.render.render_package import render_package

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"pkg_subfolder": True},
            packages_enable_default=False
        )

        pkg_src_dir = self.drift_root / "src" / "pkg_subfolder"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        subfolder_dir = pkg_src_dir / "dotfiles"
        subfolder_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "pkg_subfolder"
        source_directory = "dotfiles"
        install_method = "copy"
        """, encoding="utf-8")

        # Root file outside subfolder - should NOT be rendered
        (pkg_src_dir / "README.md").write_text("# Upstream Repo Readme", encoding="utf-8")

        # Files inside subfolder - SHOULD be rendered
        (subfolder_dir / "dot-config").mkdir(parents=True, exist_ok=True)
        (subfolder_dir / "dot-config" / "app.conf").write_text("setting=true\n", encoding="utf-8")
        (subfolder_dir / "dot-bashrc").write_text("export FOO=1\n", encoding="utf-8")

        result = render_package(workspace_config, pkg_src_dir)
        self.assertEqual(result.status, "SUCCESS")

        render_pkg_dir = self.drift_root / "render" / "pkg_subfolder"
        self.assertTrue((render_pkg_dir / ".drift" / "drift_package.toml").exists())
        self.assertTrue((render_pkg_dir / "dot-config" / "app.conf").exists())
        self.assertTrue((render_pkg_dir / "dot-bashrc").exists())
        # README.md at root should not be rendered
        self.assertFalse((render_pkg_dir / "README.md").exists())
        # dotfiles subfolder itself should not be nested in render/
        self.assertFalse((render_pkg_dir / "dotfiles").exists())

    def test_render_package_with_missing_source_directory_raises_file_not_found(self) -> None:
        """Verifies that a non-existent source_directory raises FileNotFoundError."""
        from drift.render.render_package import render_package

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"pkg_missing_sub": True},
            packages_enable_default=False
        )

        pkg_src_dir = self.drift_root / "src" / "pkg_missing_sub"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "pkg_missing_sub"
        source_directory = "non_existent_folder"
        install_method = "copy"
        """, encoding="utf-8")

        with self.assertRaises(FileNotFoundError):
            render_package(workspace_config, pkg_src_dir)

    def test_render_template_to_drift_ignore_raises_config_error(self) -> None:
        """Verifies that templates attempting to render to .drift_ignore raise ConfigError."""
        from drift.render.render_package import render_package
        from drift.core.exceptions import ConfigError

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"pkg_bad_ignore": True},
            packages_enable_default=False,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(
                    name="envsubst",
                    suffix="envst",
                    render_command=(INTERNAL_RENDER_COMMAND,),
                )
            ])
        )

        pkg_src_dir = self.drift_root / "src" / "pkg_bad_ignore"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "pkg_bad_ignore"
        install_method = "copy"
        """, encoding="utf-8")

        # Create a template that would render to .drift_ignore
        (pkg_src_dir / "dot-drift_ignore.envst").write_text("*.tmp\n", encoding="utf-8")

        with self.assertRaises(ConfigError) as ctx:
            render_package(workspace_config, pkg_src_dir)
        self.assertIn("cannot render template", str(ctx.exception))
        self.assertIn(".drift_ignore", str(ctx.exception))

    def test_package_config_template_renders_with_drift_package_name_and_host_facts(self) -> None:
        """Verifies drift_package_name and host facts ($drift_os) are available when rendering drift_package.envst.toml."""
        from drift.config.package_config import PackageConfig

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "env.sh").write_text("# dummy env\n", encoding="utf-8")

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(
                    name="envsubst",
                    input_file=Path("env.sh"),
                    suffix="envst",
                    render_command=(INTERNAL_RENDER_COMMAND,)
                )
            ])
        )

        pkg_src_dir = self.drift_root / "src" / "my_templated_pkg"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)

        # Write drift_package.envst.toml using $drift_package_name, $drift_package_source_dir, etc. and $drift_os
        custom_root = Path("/custom").resolve()
        (pkg_src_dir / "drift_package.envst.toml").write_text(f"""
        [package]
        name = "$drift_package_name"
        target_directory = "{custom_root.as_posix()}/$drift_package_name"

        [env.override]
        RESOLVED_OS = "$drift_os"
        PKG_SRC_DIR = "$drift_package_source_dir"
        PKG_RENDER_DIR = "$drift_package_render_dir"
        PKG_INSTALL_DIR = "$drift_package_install_dir"
        """, encoding="utf-8")

        pkg_config = PackageConfig.from_source_dir(pkg_src_dir, workspace_config)
        self.assertEqual(pkg_config.name, "my_templated_pkg")
        assert pkg_config.package.target_directory is not None
        self.assertEqual(pkg_config.package.target_directory.as_posix(), (custom_root / "my_templated_pkg").as_posix())
        self.assertIn("RESOLVED_OS", pkg_config.env_resolve.effective.override)
        self.assertEqual(pkg_config.env_resolve.effective.override["RESOLVED_OS"], get_cached_system_facts()["drift_os"])
        self.assertEqual(pkg_config.env_resolve.effective.override["PKG_SRC_DIR"], (self.drift_root / "src" / "my_templated_pkg").as_posix())
        self.assertEqual(pkg_config.env_resolve.effective.override["PKG_RENDER_DIR"], (self.drift_root / "render" / "my_templated_pkg").as_posix())
        self.assertEqual(pkg_config.env_resolve.effective.override["PKG_INSTALL_DIR"], (self.drift_root / "install" / "my_templated_pkg").as_posix())

        # Verify drift_package_* variables are cleanly unloaded after config loading
        self.assertNotIn("drift_package_name", os.environ)
        self.assertNotIn("drift_package_source_dir", os.environ)
        self.assertNotIn("drift_package_render_dir", os.environ)
        self.assertNotIn("drift_package_install_dir", os.environ)

    def test_render_collision_template_and_template_raises_error(self) -> None:
        """Verifies that multiple templates targeting the same destination raise RenderCollisionError."""
        from drift.core.exceptions import RenderCollisionError
        from drift.render.render_package import render_package

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "env.sh").write_text("# dummy env\n", encoding="utf-8")
        (config_dir / "mustache_in.json").write_text("{}", encoding="utf-8")

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(
                    name="envsubst",
                    input_file=Path("env.sh"),
                    suffix="envst",
                    render_command=(INTERNAL_RENDER_COMMAND,),
                ),
                RenderEngineConfig(
                    name="mustache",
                    input_file=Path("mustache_in.json"),
                    suffix="mustache",
                    render_command=(INTERNAL_RENDER_COMMAND,),
                ),
            ]),
        )

        pkg_src_dir = self.drift_root / "src" / "collision_pkg"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text("[package]\nname = 'collision_pkg'\n", encoding="utf-8")

        # Two templates that both render to 'config.json'
        (pkg_src_dir / "config.json.envst").write_text('{"from": "envst"}', encoding="utf-8")
        (pkg_src_dir / "config.json.mustache").write_text('{"from": "mustache"}', encoding="utf-8")

        with self.assertRaises(RenderCollisionError) as ctx:
            render_package(workspace_config=workspace_config, package_dir=pkg_src_dir)

        self.assertIn("collision_pkg", str(ctx.exception))
        self.assertIn("config.json", str(ctx.exception))
        self.assertIn("config.json.envst", str(ctx.exception))
        self.assertIn("config.json.mustache", str(ctx.exception))

    def test_render_collision_static_and_template_raises_error(self) -> None:
        """Verifies that a static file and a template targeting the same destination raise RenderCollisionError."""
        from drift.core.exceptions import RenderCollisionError
        from drift.render.render_package import render_package

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "env.sh").write_text("# dummy env\n", encoding="utf-8")

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(
                    name="envsubst",
                    input_file=Path("env.sh"),
                    suffix="envst",
                    render_command=(INTERNAL_RENDER_COMMAND,),
                )
            ]),
        )

        pkg_src_dir = self.drift_root / "src" / "static_template_collision"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text("[package]\nname = 'static_template_collision'\n", encoding="utf-8")

        # A static file and a template that both resolve to 'init.lua'
        (pkg_src_dir / "init.lua").write_text("-- static content\n", encoding="utf-8")
        (pkg_src_dir / "init.lua.envst").write_text("-- template content\n", encoding="utf-8")

        with self.assertRaises(RenderCollisionError) as ctx:
            render_package(workspace_config=workspace_config, package_dir=pkg_src_dir)

        self.assertIn("static_template_collision", str(ctx.exception))
        self.assertIn("init.lua", str(ctx.exception))
        self.assertIn("init.lua.envst", str(ctx.exception))

    def test_render_collision_drift_hooks_raises_error(self) -> None:
        """Verifies that duplicate hook scripts in drift_hooks/ raise RenderCollisionError."""
        from drift.core.exceptions import RenderCollisionError
        from drift.render.render_package import render_package

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "env.sh").write_text("# dummy env\n", encoding="utf-8")

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(
                    name="envsubst",
                    input_file=Path("env.sh"),
                    suffix="envst",
                    render_command=(INTERNAL_RENDER_COMMAND,),
                )
            ]),
        )

        pkg_src_dir = self.drift_root / "src" / "hook_collision_pkg"
        hooks_dir = pkg_src_dir / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text("[package]\nname = 'hook_collision_pkg'\n", encoding="utf-8")

        # Static hook and template hook in drift_hooks/ both resolving to '.drift/hooks/bootstrap.sh'
        (hooks_dir / "bootstrap.sh").write_text("#!/bin/sh\necho static\n", encoding="utf-8")
        (hooks_dir / "bootstrap.sh.envst").write_text("#!/bin/sh\necho template\n", encoding="utf-8")

        with self.assertRaises(RenderCollisionError) as ctx:
            render_package(workspace_config=workspace_config, package_dir=pkg_src_dir)

        self.assertIn("hook_collision_pkg", str(ctx.exception))
        self.assertIn(".drift/hooks/bootstrap.sh", str(ctx.exception))

    def test_run_primitive_2_render_packages_handles_collision(self) -> None:
        """Verifies that run_primitive_2_render_packages catches RenderCollisionError and reports FAILED."""
        from drift.primitives.render_repo import run_primitive_2_render_packages

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "drift_workspace.toml").write_text("""
        [workspace]
        [packages.enable]
        collision_pkg = true
        """, encoding="utf-8")
        (config_dir / "env.sh").write_text("# dummy env\n", encoding="utf-8")

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"collision_pkg": True},
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(
                    name="envsubst",
                    input_file=Path("env.sh"),
                    suffix="envst",
                    render_command=(INTERNAL_RENDER_COMMAND,),
                )
            ]),
        )

        pkg_src_dir = self.drift_root / "src" / "collision_pkg"
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text("[package]\nname = 'collision_pkg'\n", encoding="utf-8")
        (pkg_src_dir / "app.yml").write_text("static: true\n", encoding="utf-8")
        (pkg_src_dir / "app.yml.envst").write_text("templated: true\n", encoding="utf-8")

        result = run_primitive_2_render_packages(workspace_config=workspace_config)
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(result.error_package, "collision_pkg")
        pkg_res = result.packages[0]
        self.assertEqual(pkg_res.status, "FAILED")
        self.assertIn("Render collision", pkg_res.error_message or "")
        self.assertIn("app.yml", pkg_res.error_message or "")
        pkg_dict = pkg_res.to_dict()
        self.assertNotIn("error", pkg_dict)
        self.assertIn("Render collision", pkg_dict["error_message"])

    def test_render_options_defaults_and_hook_flags(self) -> None:
        """Verifies RenderOptions default values and conversion to HookExecFlags."""
        from drift.render.render_package import RenderOptions
        from drift.hooks.lifecycle_hooks import HookExecFlags

        opts = RenderOptions()
        self.assertFalse(opts.no_cache)
        self.assertFalse(opts.dry_run)
        self.assertIsNone(opts.flags)

        hook_flags = opts.get_hook_flags()
        self.assertFalse(hook_flags.no_cache)
        self.assertFalse(hook_flags.dry_run)

        opts_custom = RenderOptions(no_cache=True, dry_run=True, flags=HookExecFlags(no_hooks=True))
        hook_flags_custom = opts_custom.get_hook_flags()
        self.assertTrue(hook_flags_custom.no_cache)
        self.assertTrue(hook_flags_custom.dry_run)
        self.assertTrue(hook_flags_custom.no_hooks)

        # resolve from HookExecFlags
        resolved = RenderOptions.resolve(HookExecFlags(no_cache=True, dry_run=True))
        self.assertTrue(resolved.no_cache)
        self.assertTrue(resolved.dry_run)

    def test_render_package_dry_run_leaves_filesystem_untouched(self) -> None:
        """Verifies that render_package with dry_run=True produces plan without mutating filesystem."""
        from drift.render.render_package import render_package, RenderOptions
        from drift.core.constants import RENDER_LOCK_FILE_NAME, DRIFT_INTERNAL_DIR_NAME

        pkg_src = self.drift_root / "src" / "pkg_dry"
        pkg_src.mkdir(parents=True, exist_ok=True)
        (pkg_src / "drift_package.toml").write_text("[package]\nname = 'pkg_dry'\n", encoding="utf-8")
        (pkg_src / "file.txt").write_text("dry run content\n", encoding="utf-8")

        workspace_config = WorkspaceConfig(drift_root=self.drift_root)
        res = render_package(workspace_config, pkg_src, options=RenderOptions(dry_run=True))
        self.assertTrue(res.is_success)

        render_dest = self.drift_root / "render" / "pkg_dry"
        self.assertFalse(render_dest.exists())
        self.assertFalse((render_dest / "file.txt").exists())
        self.assertFalse((render_dest / DRIFT_INTERNAL_DIR_NAME / "hooks").exists())
        self.assertFalse((render_dest / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME).exists())

    def test_render_package_dry_run_with_failing_hook_does_not_execute(self) -> None:
        """Verifies that dry_run=True skips executing hooks that would otherwise fail."""
        from drift.render.render_package import render_package, RenderOptions

        pkg_src = self.drift_root / "src" / "pkg_failing_hook_dry"
        pkg_src.mkdir(parents=True, exist_ok=True)
        hooks_dir = pkg_src / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src / "drift_package.toml").write_text("""
        [package]
        name = "pkg_failing_hook_dry"

        [hooks]
        prepare_source = "drift_hooks/failing.sh"
        """, encoding="utf-8")

        failing_script = hooks_dir / "failing.sh"
        failing_script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        failing_script.chmod(0o755)

        workspace_config = WorkspaceConfig(drift_root=self.drift_root)
        res = render_package(workspace_config, pkg_src, options=RenderOptions(dry_run=True))
        self.assertTrue(res.is_success)

    def test_render_package_dry_run_does_not_render_hooks_to_disk(self) -> None:
        """Verifies that render_package(dry_run=True) does not create render/<pkg>/.drift/hooks/."""
        from drift.render.render_package import render_package, RenderOptions

        pkg_src = self.drift_root / "src" / "pkg_dry_hooks"
        pkg_src.mkdir(parents=True, exist_ok=True)
        hooks_dir = pkg_src / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src / "drift_package.toml").write_text("""
        [package]
        name = "pkg_dry_hooks"

        [hooks]
        prepare_source = "drift_hooks/prepare_source.sh"
        post_render = "drift_hooks/post_render.sh"
        """, encoding="utf-8")

        (hooks_dir / "prepare_source.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (hooks_dir / "post_render.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (hooks_dir / "prepare_source.sh").chmod(0o755)
        (hooks_dir / "post_render.sh").chmod(0o755)

        workspace_config = WorkspaceConfig(drift_root=self.drift_root)
        res = render_package(workspace_config, pkg_src, options=RenderOptions(dry_run=True))
        self.assertTrue(res.is_success)

        render_hooks_dir = self.drift_root / "render" / "pkg_dry_hooks" / DRIFT_INTERNAL_DIR_NAME / "hooks"
        self.assertFalse(render_hooks_dir.exists())

    def test_render_package_pure_dry_run_skips_prepare_source_with_notice(self) -> None:
        """Verifies that pure dry-run skips prepare_source hook and logs notice regarding --with-hooks."""
        from drift.render.render_package import render_package, RenderOptions
        from drift.core.constants import set_test_mode

        pkg_src = self.drift_root / "src" / "pkg_dry_notice"
        pkg_src.mkdir(parents=True, exist_ok=True)
        hooks_dir = pkg_src / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src / "drift_package.toml").write_text("""
        [package]
        name = "pkg_dry_notice"

        [hooks]
        prepare_source = "drift_hooks/prepare_source.sh"
        """, encoding="utf-8")

        dynamic_src = pkg_src / "generated.txt"
        (hooks_dir / "prepare_source.sh").write_text(f"#!/bin/sh\necho 'hello' > '{dynamic_src}'\n", encoding="utf-8")
        (hooks_dir / "prepare_source.sh").chmod(0o755)

        workspace_config = WorkspaceConfig(drift_root=self.drift_root)
        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()):
                with self.assertLogs("drift.render.render_package", level="INFO") as cm:
                    res = render_package(workspace_config, pkg_src, options=RenderOptions(dry_run=True))
        finally:
            set_test_mode(True, enable_logging=False)
        self.assertTrue(res.is_success)
        self.assertFalse(dynamic_src.exists())
        self.assertTrue(any("Pass '--with-hooks' to execute pre-flight hooks" in log for log in cm.output))

    def test_render_package_dry_run_with_hooks_failing_probe_skips(self) -> None:
        """Verifies that dry-run with hooks executes probe hook and skips package when probe fails."""
        from drift.render.render_package import render_package, RenderOptions
        from drift.hooks.lifecycle_hooks import HookExecFlags

        pkg_src = self.drift_root / "src" / "pkg_dry_failing_probe"
        pkg_src.mkdir(parents=True, exist_ok=True)
        hooks_dir = pkg_src / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src / "drift_package.toml").write_text("""
        [package]
        name = "pkg_dry_failing_probe"

        [hooks]
        probe = "drift_hooks/probe.sh"
        """, encoding="utf-8")

        probe_script = hooks_dir / "probe.sh"
        probe_script.write_text("#!/bin/sh\necho 'Missing system requirement' >&2\nexit 1\n", encoding="utf-8")
        probe_script.chmod(0o755)

        workspace_config = WorkspaceConfig(drift_root=self.drift_root)
        flags = HookExecFlags(dry_run=True, no_hooks=False, streaming=False)
        res = render_package(workspace_config, pkg_src, options=RenderOptions(dry_run=True, flags=flags))
        self.assertEqual(res.status, "SKIPPED")
        self.assertIn("Probe hook failed", res.skip_reason or "")
        self.assertFalse((self.drift_root / "render" / "pkg_dry_failing_probe").exists())

    def test_render_package_dry_run_with_hooks_executes_prepare_source_and_plans_payload(self) -> None:
        """Verifies that dry-run with hooks executes prepare_source to generate dynamic files into plan."""
        from drift.render.render_package import render_package, RenderOptions
        from drift.hooks.lifecycle_hooks import HookExecFlags
        from drift.core.file_action import FileActionType
        from drift.config.render_engine_config import RenderEngineRegistry, RenderEngineConfig
        from drift.core.constants import INTERNAL_RENDER_COMMAND

        pkg_src = self.drift_root / "src" / "pkg_dry_dynamic"
        pkg_src.mkdir(parents=True, exist_ok=True)
        hooks_dir = pkg_src / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src / "drift_package.toml").write_text("""
        [package]
        name = "pkg_dry_dynamic"

        [hooks]
        prepare_source = "drift_hooks/prepare_source.sh"
        """, encoding="utf-8")

        dynamic_src = pkg_src / "dynamic_template.envst.json"
        (hooks_dir / "prepare_source.sh").write_text(
            f"#!/bin/sh\necho '{{\"dynamic\": true}}' > '{dynamic_src}'\n",
            encoding="utf-8",
        )
        (hooks_dir / "prepare_source.sh").chmod(0o755)

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(name="envst", suffix="envst", render_command=(INTERNAL_RENDER_COMMAND,))
            ])
        )
        flags = HookExecFlags(dry_run=True, no_hooks=False, streaming=False)
        res = render_package(workspace_config, pkg_src, options=RenderOptions(dry_run=True, flags=flags))
        self.assertTrue(res.is_success)
        self.assertTrue(dynamic_src.is_file())
        action_types = [a.action_type for a in res.actions]
        self.assertIn(FileActionType.RENDER_ITEM, action_types)
        # Ensure render/ directory was not created or modified
        self.assertFalse((self.drift_root / "render" / "pkg_dry_dynamic").exists())

    def test_render_hooks_two_pass_idempotency_lifecycle_and_custom(self) -> None:
        """Verifies two-pass (cold/warm) idempotency for render_hooks across static, templated, and [hooks.custom] internal hooks."""
        from drift.render.render_hooks import render_hooks
        from drift.core.file_action import FileActionType
        from drift.core.constants import INTERNAL_RENDER_COMMAND

        pkg_src = self.drift_root / "src" / "pkg_custom_render"
        pkg_src.mkdir(parents=True, exist_ok=True)
        hooks_dir = pkg_src / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)

        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "pkg_custom_render"

        [hooks]
        post_install = ["drift_hooks/static_hook.sh --flag", "echo done"]

        [hooks.custom]
        reload = "drift_hooks/custom_reload.sh --env prod"
        """, encoding="utf-8")

        (hooks_dir / "static_hook.sh").write_text("#!/bin/sh\necho static\n", encoding="utf-8")
        (hooks_dir / "custom_reload.envst.sh").write_text(
            "#!/bin/sh\necho reload_${drift_package_name}\n",
            encoding="utf-8",
        )

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(name="envst", suffix="envst", render_command=(INTERNAL_RENDER_COMMAND,))
            ]),
        )
        pkg_config = PackageConfig.from_source_dir(
            pkg_src,
            workspace_config=workspace_config,
        )

        # Pass 1 (Cold): renders both static_hook.sh and custom_reload.sh into render/pkg_custom_render/.drift/hooks/
        res_cold = render_hooks(
            hooks=pkg_config.hooks,
            render_cache=workspace_config.render_cache,
            settings=workspace_config.settings,
        )
        action_types_cold = [a.action_type for a in res_cold.actions]
        self.assertIn(FileActionType.CREATE_COPY, action_types_cold)
        self.assertIn(FileActionType.RENDER_ITEM, action_types_cold)

        rendered_hooks_dir = (
            self.drift_root / "render" / "pkg_custom_render" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        )
        self.assertTrue((rendered_hooks_dir / "static_hook.sh").is_file())
        self.assertTrue((rendered_hooks_dir / "custom_reload.sh").is_file())
        self.assertIn(
            "reload_pkg_custom_render",
            (rendered_hooks_dir / "custom_reload.sh").read_text(encoding="utf-8"),
        )

        # Pass 2 (Warm): immediate re-execution plans SKIP_IDENTICAL for all internal hooks
        res_warm = render_hooks(
            hooks=pkg_config.hooks,
            render_cache=workspace_config.render_cache,
            settings=workspace_config.settings,
        )
        self.assertTrue(all(a.action_type == FileActionType.SKIP_IDENTICAL for a in res_warm.actions))

    def test_render_batch_and_package_headers_precede_phase1_logs(self) -> None:
        """Verifies render_repo batch header and render_package per-package header log BEFORE Phase 1 actions across cold/warm/dry-run/silent/skipped modes."""
        import logging
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.render.render_package import RenderOptions
        from drift.core.constants import set_test_mode

        for pkg in ("alpha", "beta"):
            pkg_src = self.drift_root / "src" / pkg
            pkg_src.mkdir(parents=True, exist_ok=True)
            (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(f'[package]\nname = "{pkg}"\n', encoding="utf-8")
            (pkg_src / "file.txt").write_text(f"content-{pkg}\n", encoding="utf-8")

        pkg_skip = self.drift_root / "src" / "gamma_skip"
        pkg_skip.mkdir(parents=True, exist_ok=True)
        (pkg_skip / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "gamma_skip"\n[package.requirements]\nbinary = "definitely_missing_bin_xyz_999"\n',
            encoding="utf-8",
        )

        workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"alpha": True, "beta": True, "gamma_skip": True},
            packages_enable_default=False,
        )

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                # 1. Cold single-package render: batch header (singular) -> per-package header -> Phase 1 WRITE_CONFIG
                with self.assertLogs("drift", level="INFO") as cm_cold:
                    res_cold = run_primitive_2_render_packages(workspace_config, target_pkgs=["alpha"])
                self.assertEqual(res_cold.status, "SUCCESS")
                batch_idx = next(i for i, m in enumerate(cm_cold.output) if "📦 Rendering 1 package: alpha" in m)
                pkg_idx = next(i for i, m in enumerate(cm_cold.output) if "📦 Rendering package 'alpha'..." in m)
                phase1_idx = next(i for i, m in enumerate(cm_cold.output) if "drift_package.toml" in m)
                self.assertLess(batch_idx, pkg_idx)
                self.assertLess(pkg_idx, phase1_idx)

                # 2. Warm single-package render: batch header -> per-package header -> Phase 1 SKIP_IDENTICAL
                with self.assertLogs("drift", level="INFO") as cm_warm:
                    res_warm = run_primitive_2_render_packages(workspace_config, target_pkgs=["alpha"])
                self.assertEqual(res_warm.status, "SUCCESS")
                w_batch_idx = next(i for i, m in enumerate(cm_warm.output) if "📦 Rendering 1 package: alpha" in m)
                w_pkg_idx = next(i for i, m in enumerate(cm_warm.output) if "📦 Rendering package 'alpha'..." in m)
                w_skip_idx = next(i for i, m in enumerate(cm_warm.output) if "SKIP_IDENTICAL" in m)
                self.assertLess(w_batch_idx, w_pkg_idx)
                self.assertLess(w_pkg_idx, w_skip_idx)

                # 3. Multi-package dry-run: plural batch header + [DRY-RUN] per-package headers
                with self.assertLogs("drift", level="INFO") as cm_dry:
                    res_dry = run_primitive_2_render_packages(
                        workspace_config,
                        target_pkgs=["alpha", "beta"],
                        options=RenderOptions(dry_run=True),
                    )
                self.assertEqual(res_dry.status, "SUCCESS")
                self.assertTrue(any("🔍 [DRY-RUN] Simulating render for 2 packages: alpha, beta" in m for m in cm_dry.output))
                self.assertTrue(any("📦 [DRY-RUN] Rendering package 'alpha'..." in m for m in cm_dry.output))
                self.assertTrue(any("📦 [DRY-RUN] Rendering package 'beta'..." in m for m in cm_dry.output))

                # 4. Skipped-by-requirements package still shows its header BEFORE [SKIP]
                with self.assertLogs("drift", level="INFO") as cm_req:
                    res_req = run_primitive_2_render_packages(workspace_config, target_pkgs=["gamma_skip"])
                self.assertEqual(res_req.packages[0].status, "SKIPPED")
                r_pkg_idx = next(i for i, m in enumerate(cm_req.output) if "📦 Rendering package 'gamma_skip'..." in m)
                r_skip_idx = next(i for i, m in enumerate(cm_req.output) if "[SKIP] Skipping package 'gamma_skip'" in m)
                self.assertLess(r_pkg_idx, r_skip_idx)

                # 5. silent=True suppresses INFO headers (demoted to DEBUG)
                with self.assertLogs("drift", level="DEBUG") as cm_silent:
                    run_primitive_2_render_packages(
                        workspace_config,
                        target_pkgs=["alpha"],
                        options=RenderOptions(silent=True),
                    )
                info_or_higher = [rec for rec in cm_silent.records if rec.levelno >= logging.INFO]
                self.assertFalse(any("Rendering 1 package" in r.getMessage() for r in info_or_higher))
                self.assertFalse(any("Rendering package 'alpha'" in r.getMessage() for r in info_or_higher))

                # 6. Empty active package list logs clear skip notice
                ws_empty = WorkspaceConfig(
                    drift_root=self.drift_root,
                    packages_enable={},
                    packages_enable_default=False,
                )
                with self.assertLogs("drift", level="INFO") as cm_empty:
                    res_empty = run_primitive_2_render_packages(ws_empty)
                self.assertEqual(res_empty.packages, [])
                self.assertTrue(any("No active packages selected for rendering. Skipping." in m for m in cm_empty.output))
        finally:
            set_test_mode(True, enable_logging=False)


if __name__ == "__main__":
    unittest.main()


