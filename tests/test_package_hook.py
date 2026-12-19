"""Tests for the dynamic Python package hook (src/<pkg>/drift_package.py)."""

import os
import sys
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from drift.core.constants import (
    set_test_mode,
    CONFIG_DIR_NAME,
    WORKSPACE_CONFIG_FILE_NAME,
    DEFAULT_PACKAGE_HOOK_FILE_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
)
from drift.core.exceptions import ConfigError
from drift.config.workspace_config import WorkspaceConfig
from drift.config.package_config import PackageConfig
from drift.hooks.package_config_hook import (
    PackageHookContext,
    resolve_package_hook_path,
    execute_package_hook,
    apply_package_hook,
)
from drift.render.render_package import render_package


class TestPackageHook(unittest.TestCase):
    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

        # Create standard layout
        (self.drift_root / "src").mkdir(parents=True)
        (self.drift_root / "src" / "pkg1").mkdir()
        (self.drift_root / "src" / "pkg2").mkdir()
        (self.drift_root / CONFIG_DIR_NAME).mkdir(parents=True)

        self.workspace_config_file = self.drift_root / CONFIG_DIR_NAME / WORKSPACE_CONFIG_FILE_NAME
        self.workspace_config_file.write_text("""
[workspace]
default_target_directory = "~"
default_install_method = "symlink"

[packages.enable]
pkg1 = true
pkg2 = true

[settings]
enable_symlink_on_windows = true

[env.default]
WORKSPACE_BASE = "https://example.com"
""", encoding="utf-8")

        # Standard pkg1 config
        (self.drift_root / "src" / "pkg1" / PACKAGE_CONFIG_FILE_NAME).write_text("""
[package]
install_method = "symlink"
target_directory = "~/.config/pkg1"

[env.fallback]
PKG_PORT = "3000"
""", encoding="utf-8")

        self.workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_no_hook_file_loads_normally(self) -> None:
        """Packages without drift_package.py load static TOML normally."""
        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertEqual(cfg.name, "pkg1")
        self.assertEqual(cfg.package.install_method, "symlink")
        self.assertEqual(cfg.package.target_directory, Path("~/.config/pkg1").expanduser())
        self.assertIsNone(cfg.package.hook_file)

    def test_default_hook_file_transforms_package_config(self) -> None:
        """Default src/<pkg>/drift_package.py can dynamically modify package settings."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    cfg = context.config
    pkg = cfg.setdefault("package", {})
    # Dynamically change install_method and target_directory
    pkg["install_method"] = "copy"
    pkg["target_directory"] = "~/custom/pkg1"
    
    # Inject requirements
    reqs = pkg.setdefault("requirements", {})
    reqs["os"] = ["linux", "darwin"]
    reqs["binary"] = ["git"]
    
    # Inject env override
    env_override = cfg.setdefault("env", {}).setdefault("override", {})
    env_override["DYNAMIC_PKG_VAR"] = "hello_hook"
    
    return cfg
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertEqual(cfg.package.install_method, "copy")
        self.assertEqual(cfg.package.target_directory, Path("~/custom/pkg1").expanduser())
        self.assertIsNotNone(cfg.requirements)
        self.assertEqual(cfg.requirements.os, ("linux", "darwin"))
        self.assertEqual(cfg.requirements.binary, ("git",))
        self.assertEqual(cfg.env_resolve.current.override.get("DYNAMIC_PKG_VAR"), "hello_hook")
        self.assertEqual(cfg.env_resolve.effective.override.get("DYNAMIC_PKG_VAR"), "hello_hook")

    def test_hook_controls_enable_install_flag(self) -> None:
        """Hook can set enable_install = False to disable package deployment on incompatible machines."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    cfg = context.config
    pkg = cfg.setdefault("package", {})
    # Disable install via hook
    pkg["enable_install"] = False
    return cfg
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertFalse(cfg.package.enable_install)

    def test_hook_accesses_context_properties_and_facts(self) -> None:
        """Hook can inspect package_name, package_dir, drift_root, workspace_config, and system/package facts."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    cfg = context.config
    assert context.package_name == "pkg1"
    assert context.package_dir.name == "pkg1"
    assert context.drift_root is not None
    assert context.workspace_config is not None
    assert isinstance(context.facts, dict)
    assert isinstance(context.package_facts, dict)
    assert context.package_facts["drift_package_name"] == "pkg1"
    
    # Check helper properties
    assert isinstance(context.os, str)
    assert isinstance(context.arch, str)
    assert isinstance(context.distro, str)
    assert isinstance(context.hostname, str)
    assert isinstance(context.user, str)
    
    env_override = cfg.setdefault("env", {}).setdefault("override", {})
    env_override["HOOK_ACCESSED_OS"] = context.os
    env_override["HOOK_ACCESSED_PKG"] = context.package_facts["drift_package_name"]
    return cfg
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertIn("HOOK_ACCESSED_OS", cfg.env_resolve.current.override)
        self.assertEqual(cfg.env_resolve.current.override.get("HOOK_ACCESSED_PKG"), "pkg1")

    def test_custom_hook_file_relative_path(self) -> None:
        """Custom hook_file defined in [package] is resolved relative to package directory."""
        custom_hook_dir = self.drift_root / "src" / "pkg1" / "hooks"
        custom_hook_dir.mkdir(parents=True)
        custom_hook = custom_hook_dir / "custom_setup.py"
        custom_hook.write_text("""
def configure_package(context):
    cfg = context.config
    pkg = cfg.setdefault("package", {})
    pkg["install_method"] = "copy"
    return cfg
""", encoding="utf-8")

        (self.drift_root / "src" / "pkg1" / PACKAGE_CONFIG_FILE_NAME).write_text("""
[package]
install_method = "symlink"
target_directory = "~/.config/pkg1"
hook_file = "hooks/custom_setup.py"
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertEqual(cfg.package.install_method, "copy")
        self.assertEqual(cfg.package.hook_file, (pkg_dir / "hooks/custom_setup.py").resolve())

    def test_custom_hook_file_absolute_path(self) -> None:
        """Custom hook_file specified as an absolute path is resolved properly."""
        custom_hook_file = self.drift_root / "external_hook.py"
        custom_hook_file.write_text("""
def configure_package(context):
    cfg = context.config
    pkg = cfg.setdefault("package", {})
    pkg["install_method"] = "copy"
    return cfg
""", encoding="utf-8")

        (self.drift_root / "src" / "pkg1" / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
[package]
install_method = "symlink"
target_directory = "~/.config/pkg1"
hook_file = "{custom_hook_file.as_posix()}"
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertEqual(cfg.package.install_method, "copy")

    def test_custom_hook_file_not_found_raises_config_error(self) -> None:
        """Missing custom hook_file raises ConfigError."""
        (self.drift_root / "src" / "pkg1" / PACKAGE_CONFIG_FILE_NAME).write_text("""
[package]
install_method = "symlink"
target_directory = "~/.config/pkg1"
hook_file = "non_existent_hook.py"
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertIn("not found", str(ctx.exception))

    def test_missing_configure_package_function_raises_config_error(self) -> None:
        """Hook file without configure_package() function raises ConfigError."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def some_other_function(context):
    return context.config
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertIn("must define a callable 'configure_package(context)'", str(ctx.exception))

    def test_hook_returning_none_raises_config_error(self) -> None:
        """Hook function returning None raises ConfigError."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    pass
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertIn("returned None", str(ctx.exception))

    def test_hook_returning_non_dict_raises_config_error(self) -> None:
        """Hook function returning non-dict raises ConfigError."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    return ["invalid", "return", "type"]
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertIn("must return a dictionary", str(ctx.exception))

    def test_hook_syntax_or_runtime_exception_raises_config_error(self) -> None:
        """Hook syntax errors or runtime exceptions raise ConfigError."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    raise RuntimeError("Intentional hook runtime failure")
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertIn("Intentional hook runtime failure", str(ctx.exception))

    def test_fallback_mode_without_workspace_config(self) -> None:
        """Loading with a freshly constructed default WorkspaceConfig executes hook cleanly, while None raises ConfigError."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    cfg = context.config
    pkg = cfg.setdefault("package", {})
    pkg["install_method"] = "copy"
    return cfg
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        with self.assertRaises(ConfigError):
            PackageConfig.from_source_dir(pkg_dir, None)  # type: ignore[arg-type]

        cfg = PackageConfig.from_source_dir(pkg_dir, WorkspaceConfig(self.drift_root))
        self.assertEqual(cfg.package.install_method, "copy")
        self.assertEqual(cfg.name, "pkg1")

    def test_hook_file_registered_in_source_files_and_filtered(self) -> None:
        """Hook files in package source_files are identified by is_package_config_file."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    return context.config
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertTrue(cfg.is_package_config_file(hook_file))
        self.assertTrue(cfg.is_package_config_file(pkg_dir / PACKAGE_CONFIG_FILE_NAME))
        self.assertFalse(cfg.is_package_config_file(pkg_dir / "dotfile.txt"))

    def test_single_compilation_and_rendered_pipeline(self) -> None:
        """Render pipeline compiles hook results into render/<pkg>/drift_package.toml."""
        # Create a dotfile payload in pkg1
        (self.drift_root / "src" / "pkg1" / "app.conf").write_text("setting=1", encoding="utf-8")

        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    cfg = context.config
    pkg = cfg.setdefault("package", {})
    pkg["install_method"] = "copy"
    pkg["target_directory"] = "~/rendered_target"
    return cfg
""", encoding="utf-8")

        # Render package
        pkg_dir = self.drift_root / "src" / "pkg1"
        render_package(
            workspace_config=self.workspace_config,
            package_dir=pkg_dir,
        )

        rendered_pkg_dir = self.drift_root / "render" / "pkg1"
        self.assertTrue((rendered_pkg_dir / "app.conf").is_file())
        self.assertTrue((rendered_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).is_file())
        self.assertFalse((rendered_pkg_dir / PACKAGE_CONFIG_FILE_NAME).is_file())
        # Hook file itself should NOT be copied into render/ as a deployable payload
        self.assertFalse((rendered_pkg_dir / DEFAULT_PACKAGE_HOOK_FILE_NAME).is_file())

        # Load rendered config
        rendered_cfg = PackageConfig.from_render_dir(self.drift_root / "render" / "pkg1", self.workspace_config)
        self.assertEqual(rendered_cfg.package.install_method, "copy")
        self.assertEqual(rendered_cfg.package.target_directory, Path("~/rendered_target").expanduser())

        # PackageConfig.from_install_dir from install/ state dir should also work once staged
        (self.drift_root / "install" / "pkg1" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True)
        shutil.copy2(
            rendered_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME,
            self.drift_root / "install" / "pkg1" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        )
        install_cfg = PackageConfig.from_install_dir(self.drift_root / "install" / "pkg1", self.workspace_config)
        self.assertEqual(install_cfg.package.install_method, "copy")
        self.assertEqual(install_cfg.package.target_directory, Path("~/rendered_target").expanduser())

    def test_hook_with_variable_stitching_and_interpolation(self) -> None:
        """Hook output properly participates in 6-tier variable stitching."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    cfg = context.config
    # Add override variable referencing workspace base
    env_override = cfg.setdefault("env", {}).setdefault("override", {})
    env_override["DYNAMIC_API"] = "${WORKSPACE_BASE}/v1"
    
    # Target directory referencing dynamic override variable
    pkg = cfg.setdefault("package", {})
    pkg["target_directory"] = "~/.config/app_${drift_package_name}"
    return cfg
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertEqual(cfg.env_resolve.current.override.get("DYNAMIC_API"), "https://example.com/v1")
        self.assertEqual(cfg.env_resolve.effective.override.get("DYNAMIC_API"), "https://example.com/v1")
        self.assertEqual(cfg.package.target_directory, Path("~/.config/app_pkg1").expanduser())

    def test_env_scope_isolation_during_hook_execution(self) -> None:
        """configure_package(context) runs with untouched os.environ while receiving package_facts in context.env."""
        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
import os

def configure_package(context):
    cfg = context.config
    assert "drift_package_name" not in os.environ
    assert "drift_package_source_dir" not in os.environ
    assert "drift_package_render_dir" not in os.environ
    assert "drift_package_install_dir" not in os.environ
    assert context.env.get("drift_package_name") == "pkg1"
    assert context.package_facts.get("drift_package_name") == "pkg1"
    assert "drift_package_source_dir" in context.env
    assert "drift_package_render_dir" in context.env
    assert "drift_package_install_dir" in context.env
    return cfg
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        before_environ = dict(os.environ)
        self.assertNotIn("drift_package_name", os.environ)
        PackageConfig.from_source_dir(pkg_dir, self.workspace_config)
        self.assertEqual(dict(os.environ), before_environ)
        self.assertNotIn("drift_package_name", os.environ)

    def test_templated_package_config_with_clean_room_hook_and_two_pass_idempotency(self) -> None:
        """Phase 1 compiles drift_package.envst.toml with scoped env_impact while keeping os.environ clean in drift_package.py across Pass 1 and Pass 2."""
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry
        from drift.core.constants import INTERNAL_RENDER_COMMAND
        from drift.render.render_package import render_package

        pkg_dir = self.drift_root / "src" / "pkg_tmpl_hook"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        target_base = (self.drift_root / "targets").as_posix()
        (pkg_dir / "drift_package.envst.toml").write_text(
            f'[package]\ntarget_directory = "{target_base}/${{drift_package_name}}_out"\n',
            encoding="utf-8",
        )
        (pkg_dir / DEFAULT_PACKAGE_HOOK_FILE_NAME).write_text("""
import os

def configure_package(context):
    assert "drift_package_name" not in os.environ
    assert context.package_facts["drift_package_name"] == "pkg_tmpl_hook"
    context.config.setdefault("env", {}).setdefault("default", {})["GREETING"] = "hello_hook"
    return context.config
""", encoding="utf-8")
        (pkg_dir / "hello.envst.txt").write_text("msg=${GREETING}\n", encoding="utf-8")

        ws = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry(
                [RenderEngineConfig(name="envst", suffix="envst", render_command=(INTERNAL_RENDER_COMMAND,))]
            ),
        )
        before_env = dict(os.environ)
        res1 = render_package(ws, pkg_dir)
        self.assertEqual(res1.status, "SUCCESS")
        self.assertEqual((self.drift_root / "render" / "pkg_tmpl_hook" / "hello.txt").read_text(encoding="utf-8"), "msg=hello_hook\n")
        self.assertEqual(dict(os.environ), before_env)

        # Pass 2 (Warm idempotent cache hit)
        res2 = render_package(ws, pkg_dir)
        self.assertEqual(res2.status, "UP_TO_DATE")
        self.assertEqual(dict(os.environ), before_env)

    def test_resolve_package_hook_path_helper(self) -> None:
        """resolve_package_hook_path correctly resolves paths or returns None."""
        pkg_dir = self.drift_root / "src" / "pkg1"
        
        # 1. No hook present -> None
        self.assertIsNone(resolve_package_hook_path(pkg_dir, {}))
        
        # 2. Default hook present -> Path
        default_hook = pkg_dir / DEFAULT_PACKAGE_HOOK_FILE_NAME
        default_hook.write_text("def configure_package(context): return context.config\n", encoding="utf-8")
        self.assertEqual(resolve_package_hook_path(pkg_dir, {}), default_hook)
        
        # 3. Custom hook configured
        custom_hook = pkg_dir / "my_custom.py"
        custom_hook.write_text("def configure_package(context): return context.config\n", encoding="utf-8")
        cfg_dict = {"package": {"hook_file": "my_custom.py"}}
        self.assertEqual(resolve_package_hook_path(pkg_dir, cfg_dict), custom_hook)
        
        # 4. Custom hook missing -> ConfigError
        bad_dict = {"package": {"hook_file": "missing.py"}}
        with self.assertRaises(ConfigError):
            resolve_package_hook_path(pkg_dir, bad_dict)

        # 5. Rooted / drive-relative non-absolute hook_file on Windows -> ConfigError
        import sys
        if sys.platform == "win32":
            resolved_custom = custom_hook.resolve()
            rel_from_anchor = resolved_custom.relative_to(resolved_custom.anchor).as_posix()
            for bad_hook in [f"/{rel_from_anchor}", "\\rooted_pkg_hook.py", "C:drive_rel_pkg_hook.py"]:
                with self.subTest(bad_hook=bad_hook):
                    with self.assertRaises(ConfigError) as cm:
                        resolve_package_hook_path(pkg_dir, {"package": {"hook_file": bad_hook}})
                    self.assertIn("must be a relative or valid absolute path", str(cm.exception))

    def test_apply_package_hook_returns_tuple(self) -> None:
        """apply_package_hook returns a tuple of (config_dict, hook_path)."""
        pkg_dir = self.drift_root / "src" / "pkg1"
        default_hook = pkg_dir / DEFAULT_PACKAGE_HOOK_FILE_NAME
        default_hook.write_text("""
def configure_package(context):
    cfg = context.config
    cfg["package"]["install_method"] = "copy"
    return cfg
""", encoding="utf-8")

        cfg_dict = {"package": {"install_method": "symlink"}}
        res_dict, hook_path = apply_package_hook(pkg_dir, cfg_dict, self.workspace_config)
        self.assertEqual(hook_path, default_hook)
        self.assertEqual(res_dict["package"]["install_method"], "copy")

    def test_package_hook_accesses_context_secrets_and_env(self) -> None:
        """Package hook can inspect secrets via context.env and use them across primitives."""
        from drift.core.constants import SECRETS_ENV_FILE_NAME
        (self.drift_root / CONFIG_DIR_NAME / SECRETS_ENV_FILE_NAME).write_text(
            'API_KEY="my_secret_key"\n',
            encoding="utf-8"
        )
        ws_config = WorkspaceConfig.from_workspace_dir(self.drift_root)

        hook_file = self.drift_root / "src" / "pkg1" / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_file.write_text("""
def configure_package(context):
    cfg = context.config
    assert "API_KEY" in context.env
    assert context.env["API_KEY"] == "my_secret_key"
    cfg.setdefault("env", {}).setdefault("override", {})["INJECTED_API_KEY"] = context.env["API_KEY"]
    return cfg
""", encoding="utf-8")

        pkg_dir = self.drift_root / "src" / "pkg1"
        cfg = PackageConfig.from_source_dir(pkg_dir, ws_config)
        self.assertEqual(cfg.env_resolve.current.override.get("INJECTED_API_KEY"), "my_secret_key")
        self.assertEqual(cfg.env_resolve.effective.override.get("INJECTED_API_KEY"), "my_secret_key")

    def test_resolve_package_hook_path_rejects_empty_dot_and_skips_foreign_os_absolute(self) -> None:
        """Verifies resolve_package_hook_path rejects empty/dot/non-str values and skips inactive foreign-OS absolute paths."""
        import sys
        from unittest.mock import patch

        pkg_dir = self.drift_root / "src" / "pkg1"

        for bad_hook in ("", "   ", ".", Path("."), 123):
            with self.subTest(bad_hook=bad_hook):
                with self.assertRaises(ConfigError):
                    resolve_package_hook_path(pkg_dir, {"package": {"hook_file": bad_hook}})

        with patch.object(sys, "platform", "win32"):
            self.assertIsNone(
                resolve_package_hook_path(
                    pkg_dir,
                    {"package": {"hook_file": "/opt/linux_only/pkg.py", "requirements": {"os": "linux"}}},
                )
            )
        with patch.object(sys, "platform", "linux"):
            self.assertIsNone(
                resolve_package_hook_path(
                    pkg_dir,
                    {"package": {"hook_file": "C:/tools/win_only/pkg.py", "requirements": {"os": "windows"}}},
                )
            )


if __name__ == "__main__":
    unittest.main()

