import os
import sys
import shutil
import tempfile
import unittest
from unittest.mock import patch, MagicMock
from pathlib import Path
from types import MappingProxyType
from typing import cast, Any, Dict, List, Optional
from drift.core.constants import (
    CONFIG_DIR_NAME,
    WORKSPACE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    InstallMethod,
    PackageTier,
    set_test_mode,
)
from drift.utils.toml_utils import parse_toml
from drift.utils.host_facts import get_cached_system_facts
from drift.utils.func_utils import (
    SpliceSpan,
    partition,
    splice_spans,
    star_filter,
    star_partition,
    when_not_none,
    when_none,
)
from drift.utils.config_utils import (
    get_nested_from,
    load_known_table_fields,
    parse_string_or_list_field,
    suggest_closest_key,
    validate_known_keys,
    parse_bool_value,
)
from drift.core.exceptions import ConfigError, HookMissingError
from drift.config.workspace_config import (
    WorkspaceConfig,
    WorkspaceSectionConfig,
    SettingsConfig,
)
from drift.config.workspace_loader import (
    load_workspace_config,
)
from drift.config.render_engine_config import (
    RenderEngineConfig,
    RenderEngineOverride,
    RenderEngineRegistry,
    RenderSourceMatch,
    parse_render_engine_overrides,
)
from drift.utils.env_utils import EnvConfig, EnvResolve
from drift.config.package_config import (
    PackageConfig,
    PackageSectionConfig,
    PackageDependency,
    PackageDependencies,
)
from drift.config.package_requirements import (
    PackageRequirements,
)
from drift.config.package_hooks import (
    HookCommand,
    HookCommandKind,
    PackageContext,
    HookSpec,
    PackageHooks,
)
from drift.config.package_loader import (
    load_package_config_rendered,
    load_package_config_from_source_dir,
    load_package_config_from_render_dir,
    load_package_config_for_install,
)
from tests.test_utils import add_envst, make_package_hooks, make_test_package_context

package_config_template_name = add_envst(PACKAGE_CONFIG_FILE_NAME)

# Enable test mode for the duration of these tests
set_test_mode(True)

class TestConfigParser(unittest.TestCase):
    def test_partition(self) -> None:
        numbers = [1, 2, 3, 4, 5, 6]
        evens, odds = partition(lambda n: n % 2 == 0, numbers)
        self.assertEqual(evens, [2, 4, 6])
        self.assertEqual(odds, [1, 3, 5])

        # All true
        trues, falses = partition(lambda x: True, [1, 2])
        self.assertEqual(trues, [1, 2])
        self.assertEqual(falses, [])

        # All false
        trues, falses = partition(lambda x: False, [1, 2])
        self.assertEqual(trues, [])
        self.assertEqual(falses, [1, 2])

        # Empty iterable
        trues, falses = partition(lambda x: True, [])
        self.assertEqual(trues, [])
        self.assertEqual(falses, [])

    def test_suggest_closest_key_and_load_known_table_fields(self) -> None:
        self.assertEqual(suggest_closest_key("ips", ("os", "ip")), "ip")
        self.assertEqual(suggest_closest_key("ip_addresses", ("os", "ip")), "ip")
        self.assertEqual(suggest_closest_key("binaries", ("os", "binary")), "binary")
        self.assertEqual(suggest_closest_key("commands", ("command", "timeout")), "command")
        self.assertEqual(suggest_closest_key("preflight_checks", ("preflight_check", "timeout")), "preflight_check")
        self.assertEqual(suggest_closest_key("win", ("windows", "custom")), "windows")
        self.assertEqual(suggest_closest_key("overwrite", ("override", "default")), "override")
        self.assertIsNone(suggest_closest_key("completely_unrelated_xyz", ("os", "arch")))
        self.assertIsNone(suggest_closest_key(123, ("os", "arch")))

        self.assertEqual(parse_string_or_list_field("linux", "os"), ("linux",))
        self.assertEqual(parse_string_or_list_field([" linux ", "darwin"], "os"), ("linux", "darwin"))
        self.assertEqual(parse_string_or_list_field([], "os"), ())
        for bad_empty in ("", "   ", [""], ["git", "  "]):
            with self.assertRaises(ConfigError):
                parse_string_or_list_field(bad_empty, "os", context="requirements")

        with self.assertRaises(ConfigError) as cm_agg:
            load_known_table_fields(
                {"ips": "10.0.0.1", "os": "", "arch": 123},
                {
                    "os": lambda v: parse_string_or_list_field(v, "os", context="requirements"),
                    "arch": lambda v: parse_string_or_list_field(v, "arch", context="requirements"),
                    "ip": lambda v: parse_string_or_list_field(v, "ip", context="requirements"),
                },
                context="requirements",
            )
        agg_msg = str(cm_agg.exception)
        self.assertIn("Did you mean 'ip'?", agg_msg)
        self.assertIn("'os' under requirements cannot be an empty string", agg_msg)
        self.assertIn("'arch' under requirements must be a string or list of strings", agg_msg)

    def test_get_nested_from(self) -> None:
        data = {
            "packages": {
                "enable": {
                    "pkg_a": True,
                    "pkg_b": False,
                },
                "flat_str": "value",
            }
        }

        # Basic retrieval with string dot-path and sequence path
        self.assertEqual(get_nested_from(data, "packages.enable.pkg_a"), True)
        self.assertEqual(get_nested_from(data, ["packages", "enable", "pkg_b"]), False)
        self.assertEqual(get_nested_from(data, "packages.enable"), {"pkg_a": True, "pkg_b": False})

        # Missing path with fallback default
        self.assertIsNone(get_nested_from(data, "packages.missing"))
        self.assertEqual(get_nested_from(data, "packages.missing", default="custom"), "custom")
        self.assertEqual(get_nested_from(None, "packages.enable", default="fallback"), "fallback")
        self.assertEqual(get_nested_from(cast(Any, "not_a_dict"), "packages.enable", default="fallback"), "fallback")

        # Missing required path raises ConfigError with default or custom context
        with self.assertRaises(ConfigError) as ctx:
            get_nested_from(data, "packages.nonexistent", required=True)
        self.assertIn("Missing '[packages.nonexistent]' section in configuration.", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            get_nested_from(data, "packages.nonexistent", required=True, context="custom target config")
        self.assertIn("Missing '[packages.nonexistent]' section in custom target config.", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            get_nested_from(None, "packages.enable", required=True, context="workspace configuration")
        self.assertIn("Missing '[packages.enable]' section in workspace configuration.", str(ctx.exception))

        # is_table validation
        self.assertEqual(get_nested_from(data, "packages.enable", is_table=True), {"pkg_a": True, "pkg_b": False})
        with self.assertRaises(ConfigError) as ctx:
            get_nested_from(data, "packages.flat_str", is_table=True)
        self.assertIn("'[packages.flat_str]' must be a TOML table", str(ctx.exception))

    def test_validate_known_keys(self) -> None:
        # None or non-mapping data does not raise
        validate_known_keys(None, ["a", "b"])
        validate_known_keys({}, ["a", "b"])
        validate_known_keys("not_a_dict", ["a", "b"])  # type: ignore[arg-type]

        # Valid keys do not raise
        validate_known_keys({"a": 1, "b": 2}, ["a", "b", "c"])

        # Single unknown key raises with default prefix
        with self.assertRaises(ConfigError) as ctx:
            validate_known_keys({"a": 1, "bad_key": 2}, ["a", "b"])
        self.assertIn("Unknown option: 'bad_key'", str(ctx.exception))

        # Single unknown key with context
        with self.assertRaises(ConfigError) as ctx:
            validate_known_keys({"bad_key": 1}, ["a"], context="[settings]")
        self.assertIn("Unknown option under [settings]: 'bad_key'", str(ctx.exception))

        # Multiple unknown keys reports all unknown keys
        with self.assertRaises(ConfigError) as ctx:
            validate_known_keys({"k1": 1, "k2": 2, "valid": 3}, ["valid"], context="[settings]")
        self.assertIn("'k1'", str(ctx.exception))
        self.assertIn("'k2'", str(ctx.exception))
        self.assertIn("Unknown option under [settings]:", str(ctx.exception))

        # Custom message_prefix and suffix
        with self.assertRaises(ConfigError) as ctx:
            validate_known_keys(
                {"bad1": 1, "bad2": 2},
                ["valid"],
                message_prefix="Unknown hook option in package [hooks]",
                suffix=" for package 'my_pkg'",
            )
        self.assertIn("Unknown hook option in package [hooks]:", str(ctx.exception))
        self.assertIn("'bad1'", str(ctx.exception))
        self.assertIn("'bad2'", str(ctx.exception))
        self.assertTrue(str(ctx.exception).endswith(" for package 'my_pkg'"))

    def test_parse_bool_value(self) -> None:
        """Verifies parse_bool_value coercion for bools, strings, numbers, and fallbacks."""
        # 1. Native booleans
        self.assertIs(parse_bool_value(True), True)
        self.assertIs(parse_bool_value(False), False)

        # 2. Truthy strings (case-insensitive, whitespace-trimmed)
        for s in ("true", "True", "TRUE", " 1 ", "yes", "YES", "on", "enable", "enabled"):
            self.assertIs(parse_bool_value(s), True)

        # 3. Falsy strings (case-insensitive, whitespace-trimmed)
        for s in ("false", "False", "FALSE", " 0 ", "no", "NO", "off", "disable", "disabled"):
            self.assertIs(parse_bool_value(s), False)

        # 4. Numbers
        self.assertIs(parse_bool_value(1), True)
        self.assertIs(parse_bool_value(0), False)
        self.assertIs(parse_bool_value(123), True)

        # 5. None and fallback
        self.assertIs(parse_bool_value(None, default=True), True)
        self.assertIs(parse_bool_value(None, default=False), False)
        self.assertIs(parse_bool_value(None), False)

        # 6. Strict mode validations
        self.assertIs(parse_bool_value("true", strict=True), True)
        self.assertIs(parse_bool_value("false", strict=True), False)
        with self.assertRaises(ConfigError) as ctx:
            parse_bool_value("invalid_str", strict=True, context="[test]")
        self.assertIn("Invalid boolean value 'invalid_str' under [test]", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            parse_bool_value(["a", "b"], strict=True, context="[test]")
        self.assertIn("Expected boolean value, got list under [test]", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            parse_bool_value(99, strict=True, context="[test]")
        self.assertIn("Invalid boolean value '99' under [test] (expected 0 or 1)", str(ctx.exception))


class TestConfigClasses(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.drift_root = Path(cls.temp_dir.name)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temp_dir.cleanup()

    def test_workspace_config_defaults(self) -> None:
        config = WorkspaceConfig(drift_root=self.drift_root)
        self.assertEqual(config.workspace.render_directory, Path("render"))
        self.assertEqual(config.workspace.install_directory, Path("install"))
        self.assertEqual(config.workspace.backup_directory, Path("backup"))
        self.assertEqual(config.workspace.default_target_directory, Path("~").expanduser())
        self.assertEqual(config.packages_enable, {})
        from drift.render.render_cache import RenderCache
        self.assertIsInstance(config.render_cache, RenderCache)

    def test_workspace_config_render_cache(self) -> None:
        from drift.render.render_cache import RenderCache
        cfg1 = WorkspaceConfig(drift_root=self.drift_root)
        cfg2 = WorkspaceConfig(drift_root=self.drift_root)
        self.assertIsInstance(cfg1.render_cache, RenderCache)
        self.assertIsInstance(cfg2.render_cache, RenderCache)
        self.assertIsNot(cfg1.render_cache, cfg2.render_cache)

        custom_cache = RenderCache()
        cfg_custom = WorkspaceConfig(drift_root=self.drift_root, render_cache=custom_cache)
        self.assertIs(cfg_custom.render_cache, custom_cache)

        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=self.drift_root, render_cache="invalid_type")  # type: ignore[arg-type]

    def test_workspace_config_from_dict(self) -> None:
        abs_target = (self.drift_root / "etc").resolve()
        data = {
            "workspace": {
                "render_directory": "custom_render",
                "install_directory": "custom_install",
                "backup_directory": "custom_backup",
                "default_target_directory": abs_target.as_posix()
            },
            "packages": {
                "enable": {
                    "shell": "true",
                    "nvim": True,
                    "emacs": "false"
                }
             }
        }
        config = WorkspaceConfig.from_dict(data, drift_root=self.drift_root)
        self.assertEqual(config.workspace.render_directory, Path("custom_render"))
        self.assertEqual(config.workspace.install_directory, Path("custom_install"))
        self.assertEqual(config.workspace.backup_directory, Path("custom_backup"))
        self.assertEqual(config.workspace.default_target_directory, abs_target)
        self.assertEqual(config.packages_enable, {"shell": True, "nvim": True, "emacs": False})

    def test_workspace_config_validation(self) -> None:
        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=self.drift_root, workspace=WorkspaceSectionConfig(render_directory=Path(""))).validate()
        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=self.drift_root, workspace="not_a_workspace_config").validate() # type: ignore
        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=self.drift_root, packages_enable="not_a_dict").validate() # type: ignore

    def test_workspace_config_missing_packages_enable_raises(self) -> None:
        # 1. Missing [packages] entirely
        with self.assertRaises(ValueError) as cm:
            WorkspaceConfig.from_dict({"workspace": {}}, drift_root=self.drift_root)
        self.assertIn("Missing '[packages.enable]'", str(cm.exception))

        # 2. Obsolete flat [packages] without nested enable
        with self.assertRaises(ValueError) as cm:
            WorkspaceConfig.from_dict({"workspace": {}, "packages": {"pkg_a": True}}, drift_root=self.drift_root)
        self.assertIn("Missing '[packages.enable]'", str(cm.exception))

        # 3. [packages.enable] is not a dict
        with self.assertRaises(ConfigError) as cm:
            WorkspaceConfig.from_dict({"workspace": {}, "packages": {"enable": "not_a_table"}}, drift_root=self.drift_root)
        self.assertIn("'[packages.enable]' must be a TOML table", str(cm.exception))

    def test_find_source_file_for_rendered_names(self) -> None:
        """Verifies find_source_file_for_rendered_names correctly identifies static and template source files."""
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir).resolve()
            
            # Setup engines
            engine = RenderEngineConfig(name="envsubst", input_file=Path("env.sh"), suffix="envst", render_command=("cmd",))
            config = WorkspaceConfig(drift_root=directory, render_engine_configs=RenderEngineRegistry([engine]))
            
            targets = ["config.toml", "settings.json"]
            
            # 1. Neither exists
            self.assertIsNone(config.render_engine_configs.find_source_file_for_rendered_names(directory, targets))
            
            # 2. Template form 1 exists (config.toml.envst)
            p1 = directory / "config.toml.envst"
            p1.touch()
            match = config.render_engine_configs.find_source_file_for_rendered_names(directory, targets)
            self.assertEqual(match, RenderSourceMatch(path=p1, engine=engine, target_name="config.toml"))
            p1.unlink()

            # 3. Template form 2 exists (config.envst.toml)
            p2 = directory / "config.envst.toml"
            p2.touch()
            match = config.render_engine_configs.find_source_file_for_rendered_names(directory, targets)
            self.assertEqual(match, RenderSourceMatch(path=p2, engine=engine, target_name="config.toml"))

            # 4. Static exists (takes precedence over template for single-match, while multi-match returns both in order)
            p_static = directory / "config.toml"
            p_static.touch()
            match = config.render_engine_configs.find_source_file_for_rendered_names(directory, targets)
            self.assertEqual(match, RenderSourceMatch(path=p_static, engine=None, target_name="config.toml"))
            all_matches = config.render_engine_configs.find_source_files_for_rendered_names(directory, targets)
            self.assertEqual(
                all_matches,
                (
                    RenderSourceMatch(path=p_static, engine=None, target_name="config.toml"),
                    RenderSourceMatch(path=p2, engine=engine, target_name="config.toml"),
                ),
            )
            self.assertEqual(
                config.render_engine_configs.find_source_paths_for_rendered_names(directory, targets),
                (p_static, p2),
            )
            self.assertEqual(
                config.render_engine_configs.find_source_files_for_rendered_names(directory / "missing_dir", targets),
                (),
            )
            self.assertEqual(engine.candidate_template_names("Makefile"), ("Makefile.envst",))
            self.assertEqual(engine.candidate_template_names("config.toml"), ("config.toml.envst", "config.envst.toml"))

    def test_find_source_file_for_targets_with_directories(self) -> None:
        """Verifies find_source_file_for_rendered_names ignores directories and matches only files."""
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir).resolve()
            config = WorkspaceConfig(drift_root=directory, render_engine_configs=RenderEngineRegistry())
            
            targets = ["my_folder", "other_folder"]
            
            # 1. Directory exists: must return None (directories never match rendered targets)
            d1 = directory / "my_folder"
            d1.mkdir()
            match = config.render_engine_configs.find_source_file_for_rendered_names(directory, targets)
            self.assertIsNone(match)
            
            # 2. File with same name matches
            shutil.rmtree(d1)
            f1 = directory / "my_folder"
            f1.touch()
            match = config.render_engine_configs.find_source_file_for_rendered_names(directory, targets)
            self.assertEqual(match, RenderSourceMatch(path=f1, engine=None, target_name="my_folder"))

    def test_find_conflict_in_source_dir(self) -> None:
        """Verifies find_conflict_in_source_dir correctly identifies matches and blocks."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            src_pkg_dir = root / "src" / "pkg"
            src_pkg_dir.mkdir(parents=True)
            
            engine = RenderEngineConfig(name="envst", input_file=Path("env.sh"), suffix="envst", render_command=("cmd",))
            config = WorkspaceConfig(drift_root=root, render_engine_configs=RenderEngineRegistry([engine]))
            
            # 1. Exact match (static file)
            f1 = src_pkg_dir / "dot-bashrc"
            f1.touch()
            match: Any = config.render_engine_configs.find_conflict_in_source_dir(src_pkg_dir, Path(".bashrc"))
            self.assertIsNotNone(match)
            self.assertEqual(match.path, f1)
            self.assertEqual(match.status, "match")
            f1.unlink()
            
            # 2. Exact match (template)
            t1 = src_pkg_dir / "dot-bashrc.envst"
            t1.touch()
            match: Any = config.render_engine_configs.find_conflict_in_source_dir(src_pkg_dir, Path(".bashrc"))
            self.assertIsNotNone(match)
            self.assertEqual(match.path, t1)
            self.assertEqual(match.status, "match")
            t1.unlink()
            
            # 3. Block (intermediate file)
            # We want to render to .config/nvim/init.vim
            # But src/pkg/dot-config is a file
            b1 = src_pkg_dir / "dot-config"
            b1.touch()
            match = config.render_engine_configs.find_conflict_in_source_dir(src_pkg_dir, Path(".config/nvim/init.vim"))
            self.assertIsNotNone(match)
            self.assertEqual(match.path, b1)
            self.assertEqual(match.status, "block")
            b1.unlink()
            
            # 4. No conflict
            match = config.render_engine_configs.find_conflict_in_source_dir(src_pkg_dir, Path(".config/nvim/init.vim"))
            self.assertIsNone(match)


    def test_package_config_from_dict(self) -> None:
        ws = WorkspaceConfig(Path("/mock").resolve())
        base_dir = ws.source_path / "my_pkg"
        render_dir = ws.render_path / "my_pkg"
        data = {
            "package": {
                "install_method": "symlink"
            },
            "hooks": {
                "prepare_source": "drift_hooks/gen.sh",
                "timeout": 60
            }
        }
        config = PackageConfig.from_dict(data, package_name="my_pkg", workspace_config=ws)
        self.assertEqual(config.name, "my_pkg")
        self.assertEqual(config.tier, PackageTier.SOURCE)
        self.assertEqual(config.pkg_tier_dir, base_dir)
        assert config.hooks.prepare_source is not None
        self.assertEqual(config.hooks.prepare_source.commands[0].source_path, base_dir / "drift_hooks/gen.sh")
        self.assertEqual(config.hooks.prepare_source.commands[0].render_path, render_dir / ".drift/hooks/gen.sh")
        self.assertEqual(config.hooks.prepare_source.timeout, 60)

        # Test string casting and per-hook float timeout sub-table
        data_str_timeout = {
            "package": {
                "install_method": "symlink"
            },
            "hooks": {
                "prepare_source": "drift_hooks/gen.sh",
                "post_install": {"command": "drift_hooks/post.sh", "timeout": 12.5},
                "timeout": "45",
            }
        }
        config_str = PackageConfig.from_dict(data_str_timeout, package_name="my_pkg", workspace_config=ws)
        assert config_str.hooks.prepare_source is not None
        assert config_str.hooks.post_install is not None
        self.assertEqual(config_str.hooks.prepare_source.timeout, 45)
        self.assertEqual(config_str.hooks.post_install.timeout, 12.5)

        data_no_name = {
            "package": {
                "install_method": "symlink"
            }
        }
        config = PackageConfig.from_dict(data_no_name, package_name="fallback_name", workspace_config=ws)
        self.assertEqual(config.name, "fallback_name")
        self.assertEqual(config.hooks.specs, {})

        # workspace_config is required in PackageConfig.from_dict
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict(data_no_name, package_name="fallback_name", workspace_config=None)  # type: ignore

    def test_package_config_validation(self) -> None:
        ctx_foo = make_test_package_context("foo")
        with self.assertRaises(ConfigError):
            PackageConfig.create("not_a_pkg_section", ctx=ctx_foo)  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            PackageConfig.create(PackageSectionConfig(name="foo"), ctx="not_a_ctx")  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="").validate()
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="foo", install_method="invalid").validate()  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="foo", enable_render="yes").validate()  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            PackageHooks.create(specs={"prepare_source": HookSpec.create(hook_name="prepare_source", commands=(), tier=PackageTier.SOURCE, timeout="not_an_int", is_fatal=False, preflight_check=True, ctx=ctx_foo)}, ctx=ctx_foo)  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            PackageHooks.create(specs={"prepare_source": HookSpec.create(hook_name="prepare_source", commands=(), tier=PackageTier.SOURCE, timeout=0, is_fatal=False, preflight_check=True, ctx=ctx_foo)}, ctx=ctx_foo)
        with self.assertRaises(ConfigError):
            PackageHooks.create(specs={"prepare_source": HookSpec.create(hook_name="prepare_source", commands=(), tier=PackageTier.SOURCE, timeout=-10, is_fatal=False, preflight_check=True, ctx=ctx_foo)}, ctx=ctx_foo)
        with self.assertRaises(ConfigError):
            PackageHooks.create(specs={"prepare_source": 123}, ctx=ctx_foo)  # type: ignore[dict-item]
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="foo", hook_file=123).validate()  # type: ignore[arg-type]

    def test_package_hooks_dataclass(self) -> None:
        ws = WorkspaceConfig(Path("/workspace").resolve())
        base = ws.install_path / "test_pkg"
        hooks = make_package_hooks(
            {
                "prepare_source": "drift_hooks/gen.sh",
                "pre_install": "drift_hooks/pre.sh",
                "post_install": "drift_hooks/post.sh",
                "timeout": 30,
            },
            package_name="test_pkg",
            workspace_config=ws,
            tier=PackageTier.INSTALL,
        )
        config = PackageConfig(PackageSectionConfig(name="test_pkg"), hooks=hooks, ctx=hooks.ctx, tier=PackageTier.INSTALL)
        assert config.hooks.prepare_source is not None
        assert config.hooks.pre_install is not None
        assert config.hooks.post_install is not None
        self.assertEqual(config.hooks.prepare_source.commands[0].script_path, base / ".drift/hooks/gen.sh")
        self.assertEqual(config.hooks.pre_install.commands[0].script_path, base / ".drift/hooks/pre.sh")
        self.assertEqual(config.hooks.post_install.commands[0].script_path, base / ".drift/hooks/post.sh")
        self.assertEqual(config.hooks.prepare_source.timeout, 30)
        self.assertEqual(config.hooks.pre_install.timeout, 30)
        self.assertEqual(config.hooks.post_install.timeout, 30)
        self.assertEqual(config.hooks.ctx, config.ctx)
        self.assertFalse(hasattr(config.hooks, "package_config"))
        self.assertFalse(hasattr(config.hooks, "_package_config"))
        self.assertIs(config.env_resolve, config.ctx.env_resolve)
        self.assertIs(config.hooks.ctx.env_resolve, config.ctx.env_resolve)
        self.assertIs(config.hooks.get("prepare_source"), config.hooks.prepare_source)
        self.assertIsNone(config.hooks.get("nonexistent"))

        # Verify with_context immutably updates both config.ctx and config.hooks.ctx
        from dataclasses import FrozenInstanceError, replace as dc_replace
        updated_env = EnvResolve(effective=EnvConfig(override={"CUSTOM_KEY": "custom_val"}))
        with self.assertRaises((FrozenInstanceError, AttributeError)):
            config.env_resolve = updated_env  # type: ignore[misc]
        updated_ctx = dc_replace(config.ctx, env_resolve=updated_env)
        config = config.with_context(updated_ctx)
        self.assertIs(config.ctx.env_resolve, updated_env)
        self.assertIs(config.hooks.ctx.env_resolve, updated_env)
        self.assertEqual(config.ctx.override_env_keys, frozenset({"CUSTOM_KEY"}))
        self.assertIs(config.with_context(updated_ctx), config)

    def test_package_hooks_from_dict_and_validation(self) -> None:
        """Verifies PackageHooks.from_dict method, validation, and error handling."""
        # 1. Valid dict parsing
        raw = {
            "prepare_source": "drift_hooks/gen.sh",
            "post_install": "drift_hooks/post.sh",
            "timeout": "60"
        }
        ws = WorkspaceConfig(Path("/workspace").resolve())
        base = ws.install_path / "my_pkg"
        hooks = make_package_hooks(raw, package_name="my_pkg", workspace_config=ws, tier=PackageTier.INSTALL)
        assert hooks.prepare_source is not None
        assert hooks.post_install is not None
        self.assertEqual(hooks.prepare_source.commands[0].script_path, base / ".drift/hooks/gen.sh")
        self.assertEqual(hooks.post_install.commands[0].script_path, base / ".drift/hooks/post.sh")
        self.assertEqual(hooks.prepare_source.timeout, 60)
        self.assertEqual(hooks.post_install.timeout, 60)

        # 2. Non-string hook value raises ConfigError
        with self.assertRaises(ConfigError):
            make_package_hooks({"prepare_source": 12345}, package_name="bad_pkg", workspace_config=ws)

        # 3. Non-dict Windows subtable raises ConfigError on every OS
        for platform in ("linux", "win32"):
            with patch("sys.platform", platform):
                with self.assertRaises(ConfigError):
                    make_package_hooks({"windows": "not_a_dict"}, package_name="bad_pkg", workspace_config=ws)

        # 4. Invalid timeout raises ConfigError
        with self.assertRaises(ConfigError):
            make_package_hooks({"timeout": "abc"}, package_name="bad_pkg", workspace_config=ws)
        with self.assertRaises(ConfigError):
            make_package_hooks({"timeout": -10}, package_name="bad_pkg", workspace_config=ws)

    def test_load_package_config_with_hooks_table(self) -> None:
        """Verifies parsing package configuration with dedicated [hooks] table."""
        toml_dict = {
            "package": {
                "install_method": "copy",
                "target_directory": "~/.config/test"
            },
            "hooks": {
                "prepare_source": "drift_hooks/gen.sh",
                "pre_install": "drift_hooks/pre_install.sh",
                "post_install": "drift_hooks/post_install.sh",
                "pre_update": "drift_hooks/pre_update.sh",
                "post_update": "drift_hooks/post_update.sh",
                "pre_uninstall": "drift_hooks/pre_uninstall.sh",
                "post_uninstall": "drift_hooks/post_uninstall.sh",
                "post_render": "drift_hooks/post_render.sh",
                "health": "drift_hooks/health_check.sh",
                "timeout": 45
            }
        }
        ws = WorkspaceConfig(Path("/workspace").resolve())
        base = ws.install_path / "pkg_with_hooks"
        config = PackageConfig.from_dict(
            toml_dict,
            package_name="pkg_with_hooks",
            workspace_config=ws,
            tier=PackageTier.INSTALL,
        )
        self.assertEqual(config.name, "pkg_with_hooks")
        self.assertEqual(config.package.install_method, "copy")
        for h_name, script in (
            ("prepare_source", "gen.sh"),
            ("pre_install", "pre_install.sh"),
            ("post_install", "post_install.sh"),
            ("pre_update", "pre_update.sh"),
            ("post_update", "post_update.sh"),
            ("pre_uninstall", "pre_uninstall.sh"),
            ("post_uninstall", "post_uninstall.sh"),
            ("post_render", "post_render.sh"),
            ("health", "health_check.sh"),
        ):
            spec = config.hooks.get(h_name)
            assert spec is not None
            self.assertEqual(spec.commands[0].script_path, base / f".drift/hooks/{script}")
            self.assertEqual(spec.timeout, 45)

    def test_load_package_config_with_hooks_windows_and_aliases(self) -> None:
        """Verifies canonical [hooks.windows] overrides default hooks on Windows while legacy aliases suggest 'windows'."""
        ws = WorkspaceConfig(Path("/workspace").resolve())
        base = ws.install_path / "my_pkg"
        toml_dict = {
            "package": {
                "install_method": "copy",
            },
            "hooks": {
                "pre_install": "drift_hooks/bootstrap.sh",
                "post_install": "drift_hooks/setup.sh",
                "windows": {
                    "pre_install": "drift_hooks/bootstrap.ps1",
                    "post_install": "drift_hooks/setup.ps1",
                    "post_update": "drift_hooks/update.bat",
                }
            }
        }
        # On POSIX (Linux/macOS), windows subtable is validated but ignored at runtime
        with patch("sys.platform", "linux"):
            config_linux = PackageConfig.from_dict(toml_dict, package_name="my_pkg", workspace_config=ws, tier=PackageTier.INSTALL)
            assert config_linux.hooks.pre_install is not None
            assert config_linux.hooks.post_install is not None
            self.assertEqual(config_linux.hooks.pre_install.commands[0].script_path, base / ".drift/hooks/bootstrap.sh")
            self.assertEqual(config_linux.hooks.post_install.commands[0].script_path, base / ".drift/hooks/setup.sh")
            self.assertIsNone(config_linux.hooks.post_update)

        # On Windows, windows subtable overrides default hooks
        with patch("sys.platform", "win32"):
            config_win = PackageConfig.from_dict(toml_dict, package_name="my_pkg", workspace_config=ws, tier=PackageTier.INSTALL)
            assert config_win.hooks.pre_install is not None
            assert config_win.hooks.post_install is not None
            assert config_win.hooks.post_update is not None
            self.assertEqual(config_win.hooks.pre_install.commands[0].script_path, base / ".drift/hooks/bootstrap.ps1")
            self.assertEqual(config_win.hooks.post_install.commands[0].script_path, base / ".drift/hooks/setup.ps1")
            self.assertEqual(config_win.hooks.post_update.commands[0].script_path, base / ".drift/hooks/update.bat")

        # Removed aliases ('win', 'win32', 'winos') are rejected with 'Did you mean' guidance
        for removed_alias in ("win", "win32", "winos"):
            with self.assertRaises(ConfigError) as cm_alias:
                PackageConfig.from_dict(
                    {"package": {}, "hooks": {removed_alias: {"post_install": "drift_hooks/setup.ps1"}}},
                    package_name="my_pkg",
                    workspace_config=ws,
                )
            self.assertIn("Did you mean 'windows'?", str(cm_alias.exception))

    def test_package_hooks_disabled_values_in_base_and_subtables(self) -> None:
        """Verifies that 'disable' and 'disabled' (case-insensitive) in base [hooks] or platform tables turn off hooks."""
        # 1. Base [hooks] with "disable", "disabled", and empty list
        toml_dict = {
            "package": {
                "install_method": "copy",
            },
            "hooks": {
                "prepare_source": "disable",
                "pre_install": "disabled",
                "post_install": "Disabled",
                "pre_update": "DISABLE",
                "post_update": "",
                "pre_uninstall": "   ",
                "probe": [],
                "post_uninstall": "drift_hooks/uninstall.sh",
            }
        }
        ws = WorkspaceConfig(Path("/workspace").resolve())
        base = ws.install_path / "pkg_disabled"
        config = PackageConfig.from_dict(toml_dict, package_name="pkg_disabled", workspace_config=ws, tier=PackageTier.INSTALL)
        self.assertIsNone(config.hooks.prepare_source)
        self.assertIsNone(config.hooks.pre_install)
        self.assertIsNone(config.hooks.post_install)
        self.assertIsNone(config.hooks.pre_update)
        self.assertIsNone(config.hooks.post_update)
        self.assertIsNone(config.hooks.pre_uninstall)
        self.assertIsNone(config.hooks.probe)
        assert config.hooks.post_uninstall is not None
        self.assertEqual(config.hooks.post_uninstall.commands[0].script_path, base / ".drift/hooks/uninstall.sh")

        # 2. [hooks.windows] disabling a base hook on Windows
        override_dict = {
            "package": {
                "install_method": "copy",
            },
            "hooks": {
                "post_install": "drift_hooks/posix_post.sh",
                "windows": {
                    "post_install": "disable",
                }
            }
        }
        base_override = ws.install_path / "pkg_override"
        with patch("sys.platform", "linux"):
            config_linux = PackageConfig.from_dict(override_dict, package_name="pkg_override", workspace_config=ws, tier=PackageTier.INSTALL)
            assert config_linux.hooks.post_install is not None
            self.assertEqual(config_linux.hooks.post_install.commands[0].script_path, base_override / ".drift/hooks/posix_post.sh")

        with patch("sys.platform", "win32"):
            config_win = PackageConfig.from_dict(override_dict, package_name="pkg_override", workspace_config=ws, tier=PackageTier.INSTALL)
            self.assertIsNone(config_win.hooks.post_install)

    def test_package_hooks_disabled_keywords_rejected_in_list(self) -> None:
        """Verifies that 'disable', 'disabled', or empty strings inside a command list raise ConfigError."""
        ws = WorkspaceConfig(Path("/workspace").resolve())
        for bad_item in ("disable", "disabled", "DISABLED", "", "   "):
            with self.subTest(bad_item=bad_item):
                with self.assertRaises(ConfigError):
                    make_package_hooks(
                        {"post_install": ["drift_hooks/post.sh", bad_item]},
                        package_name="my_pkg",
                        workspace_config=ws,
                    )

    def test_package_source_directory_parsing_and_validation(self) -> None:
        """Verifies parsing, normalization, and validation of package source_directory."""
        ws = WorkspaceConfig(Path("/workspace").resolve())
        base = ws.source_path / "my_pkg"

        # 1. Default (omitted) defaults to Path(".")
        cfg_default = PackageConfig.from_dict({"package": {"install_method": "symlink"}}, workspace_config=ws, package_name="my_pkg")
        self.assertEqual(cfg_default.package.source_directory, Path("."))
        self.assertEqual(cfg_default.get_source_directory_to_render(), base)

        # 2. Valid relative subfolder
        cfg_sub = PackageConfig.from_dict({"package": {"source_directory": "dotfiles"}}, workspace_config=ws, package_name="my_pkg")
        self.assertEqual(cfg_sub.package.source_directory, Path("dotfiles"))
        self.assertEqual(cfg_sub.get_source_directory_to_render(), base / "dotfiles")

        # 3. Nested subfolder with trailing slash normalization
        cfg_nested = PackageConfig.from_dict({"package": {"source_directory": "src/nested/"}}, workspace_config=ws, package_name="my_pkg")
        self.assertEqual(cfg_nested.package.source_directory, Path("src/nested"))
        self.assertEqual(cfg_nested.get_source_directory_to_render(), base / "src/nested")

        # 4. Dot or empty string resolves to Path(".")
        cfg_dot = PackageConfig.from_dict({"package": {"source_directory": "."}}, workspace_config=ws, package_name="my_pkg")
        self.assertEqual(cfg_dot.package.source_directory, Path("."))

        # 5. Escaping package root raises ConfigError
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict({"package": {"source_directory": "../outside"}}, workspace_config=ws, package_name="my_pkg")

        # 6. Absolute path raises ConfigError
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict({"package": {"source_directory": "/etc/shadow"}}, workspace_config=ws, package_name="my_pkg")

    def test_package_hooks_drift_hooks_isolation_and_symlink_guidance(self) -> None:
        """Verifies hook path resolution enforcing drift_hooks/ and error advice."""
        ws = WorkspaceConfig(Path("/workspace").resolve())
        base = ws.source_path / "my_pkg"

        # 1. Hook outside drift_hooks/ raises ConfigError with symlink guidance
        with self.assertRaises(ConfigError) as ctx:
            make_package_hooks({"pre_install": "scripts/install.sh"}, package_name="my_pkg", workspace_config=ws)
        self.assertIn("must be located within 'drift_hooks/' directory", str(ctx.exception))
        self.assertIn("hooks inside package directory are restricted", str(ctx.exception))
        self.assertIn("create a symlink inside 'drift_hooks/'", str(ctx.exception))

        # 2. Absolute hook path pointing inside package directory outside drift_hooks/ also raises ConfigError
        with self.assertRaises(ConfigError) as ctx_abs:
            make_package_hooks({"pre_install": (base / "scripts/install.sh").as_posix()}, package_name="my_pkg", workspace_config=ws)
        self.assertIn("must be located within 'drift_hooks/' directory", str(ctx_abs.exception))
        self.assertIn("hooks inside package directory are restricted", str(ctx_abs.exception))

        # 3. External absolute hook executable is allowed without drift_hooks/ restriction
        ext_path = Path("/usr/local/bin/my_hook").resolve()
        hooks_ext = make_package_hooks({"post_install": ext_path.as_posix()}, package_name="my_pkg", workspace_config=ws)
        assert hooks_ext.post_install is not None
        self.assertEqual(hooks_ext.post_install.commands[0].script_path, ext_path)
        self.assertEqual(hooks_ext.post_install.commands[0].kind, HookCommandKind.EXTERNAL_SCRIPT)
        self.assertIsNone(hooks_ext.post_install.commands[0].internal_script_relpath)
        self.assertIsNone(hooks_ext.post_install.commands[0].binary_name)

    def test_build_hook_execution_command(self) -> None:
        """Verifies cross-platform command building for lifecycle hook dispatch."""
        from drift.hooks.lifecycle_hooks import (
            build_hook_execution_command,
            build_hook_execution_command_win32,
            build_hook_execution_command_posix,
        )
        # 1. Windows direct builder
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.ps1")),
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", r"C:\scripts\install.ps1"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.bat")),
            ["cmd.exe", "/c", r"C:\scripts\install.bat"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.cmd")),
            ["cmd.exe", "/c", r"C:\scripts\install.cmd"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.py")),
            [sys.executable, r"C:\scripts\install.py"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.sh")),
            ["bash.exe", "C:/scripts/install.sh"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.zsh")),
            ["zsh.exe", "C:/scripts/install.zsh"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.fish")),
            ["fish.exe", "C:/scripts/install.fish"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.nu")),
            ["nu.exe", r"C:\scripts\install.nu"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\install.exe")),
            [r"C:\scripts\install.exe"]
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\scripts\custom.bin")),
            [r"C:\scripts\custom.bin"]
        )

        # 2. POSIX direct builder with temp files
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir)

            # Executable file
            exec_file = tmppath / "exec.sh"
            exec_file.write_text("#!/bin/bash\necho ok\n", encoding="utf-8")
            if sys.platform != "win32":
                exec_file.chmod(0o755)
                self.assertEqual(build_hook_execution_command_posix(exec_file), [exec_file.as_posix()])

            # Non-executable .sh and .bash without shebang -> extension map
            non_exec_sh = tmppath / "hook.sh"
            non_exec_sh.write_text("echo ok\n", encoding="utf-8")
            non_exec_sh.chmod(0o644)
            self.assertEqual(build_hook_execution_command_posix(non_exec_sh), ["/bin/bash", non_exec_sh.as_posix()])

            non_exec_bash = tmppath / "hook.bash"
            non_exec_bash.write_text("echo ok\n", encoding="utf-8")
            non_exec_bash.chmod(0o644)
            self.assertEqual(build_hook_execution_command_posix(non_exec_bash), ["/bin/bash", non_exec_bash.as_posix()])

            # Non-executable .zsh, .fish, .nu without shebang -> portable /usr/bin/env <shell>
            non_exec_zsh = tmppath / "hook.zsh"
            non_exec_zsh.write_text("echo ok\n", encoding="utf-8")
            non_exec_zsh.chmod(0o644)
            self.assertEqual(build_hook_execution_command_posix(non_exec_zsh), ["/usr/bin/env", "zsh", non_exec_zsh.as_posix()])

            non_exec_fish = tmppath / "hook.fish"
            non_exec_fish.write_text("echo fish\n", encoding="utf-8")
            non_exec_fish.chmod(0o644)
            self.assertEqual(build_hook_execution_command_posix(non_exec_fish), ["/usr/bin/env", "fish", non_exec_fish.as_posix()])

            non_exec_nu = tmppath / "hook.nu"
            non_exec_nu.write_text("print nu\n", encoding="utf-8")
            non_exec_nu.chmod(0o644)
            self.assertEqual(build_hook_execution_command_posix(non_exec_nu), ["/usr/bin/env", "nu", non_exec_nu.as_posix()])

            # Non-executable .py without shebang -> sys.executable
            non_exec_py = tmppath / "hook.py"
            non_exec_py.write_text("print('ok')\n", encoding="utf-8")
            non_exec_py.chmod(0o644)
            self.assertEqual(build_hook_execution_command_posix(non_exec_py), [sys.executable, non_exec_py.as_posix()])

            # Executable (+x) .py WITHOUT shebang -> falls back to sys.executable instead of ENOEXEC
            if sys.platform != "win32":
                exec_py_no_shebang = tmppath / "exec_no_shebang.py"
                exec_py_no_shebang.write_text("print('ok')\n", encoding="utf-8")
                exec_py_no_shebang.chmod(0o755)
                self.assertEqual(
                    build_hook_execution_command_posix(exec_py_no_shebang),
                    [sys.executable, exec_py_no_shebang.as_posix()],
                )

            # Non-executable with explicit shebang -> shebang takes precedence even over .sh/.py extension
            shebang_sh = tmppath / "shebang_override.sh"
            shebang_sh.write_text("#!/usr/bin/env zsh\necho ok\n", encoding="utf-8")
            shebang_sh.chmod(0o644)
            self.assertEqual(build_hook_execution_command_posix(shebang_sh), ["/usr/bin/env", "zsh", shebang_sh.as_posix()])

            # Non-executable custom extension with shebang
            shebang_file = tmppath / "hook.custom"
            shebang_file.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
            shebang_file.chmod(0o644)
            self.assertEqual(build_hook_execution_command_posix(shebang_file), ["/usr/bin/env", "python3", shebang_file.as_posix()])

            # Non-executable without recognized extension or shebang -> raises HookExecutionError
            from drift.core.exceptions import HookExecutionError
            plain_file = tmppath / "plain"
            plain_file.write_text("echo plain\n", encoding="utf-8")
            plain_file.chmod(0o644)
            with self.assertRaises(HookExecutionError) as cm_plain:
                build_hook_execution_command_posix(plain_file, package_name="pkg_a", hook_name="post_install")
            self.assertEqual(cm_plain.exception.package, "pkg_a")
            self.assertEqual(cm_plain.exception.hook_name, "post_install")
            self.assertIn("missing executable permissions (+x)", str(cm_plain.exception))
            self.assertIn("shebang", str(cm_plain.exception))

            unknown_ext_file = tmppath / "hook.rb"
            unknown_ext_file.write_text("puts 'rb'\n", encoding="utf-8")
            unknown_ext_file.chmod(0o644)
            with self.assertRaises(HookExecutionError):
                build_hook_execution_command_posix(unknown_ext_file)

        # 3. Cross-platform dispatcher
        with patch("sys.platform", "win32"):
            self.assertEqual(
                build_hook_execution_command(Path(r"C:\scripts\install.ps1")),
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", r"C:\scripts\install.ps1"]
            )
        with patch("sys.platform", "linux"):
            with patch("drift.hooks.lifecycle_hooks.build_hook_execution_command_posix") as mock_posix:
                mock_posix.return_value = ["/bin/bash", "/path/hook.sh"]
                self.assertEqual(build_hook_execution_command(Path("/path/hook.sh")), ["/bin/bash", "/path/hook.sh"])

    def test_execute_hook_command(self) -> None:
        """Verifies execute_hook_command runs in user space across platforms."""
        from drift.hooks.lifecycle_hooks import execute_hook_command

        with patch("drift.hooks.lifecycle_hooks.run_command") as mock_run:
            mock_run.return_value = MagicMock()

            # POSIX execution in user space
            with patch("sys.platform", "linux"):
                execute_hook_command(
                    cmd=["/scripts/setup.sh"],
                    cwd=Path("/opt/app"),
                    timeout_seconds=60,
                    env={"FOO": "bar"},
                    mask_env_keys=frozenset({"SECRET"}),
                )
                mock_run.assert_called_with(
                    ["/scripts/setup.sh"],
                    cwd=Path("/opt/app"),
                    text=True,
                    encoding="utf-8",
                    timeout=60,
                    streaming=True,
                    env={"FOO": "bar"},
                    mask_env_keys=frozenset({"SECRET"}),
                )

            mock_run.reset_mock()

            # Windows execution in user space
            with patch("sys.platform", "win32"):
                execute_hook_command(
                    cmd=["powershell.exe", "-File", r"C:\scripts\setup.ps1"],
                    cwd=Path(r"C:\app"),
                    timeout_seconds=60,
                    streaming=False,
                    encoding="gbk",
                )
                mock_run.assert_called_with(
                    ["powershell.exe", "-File", r"C:\scripts\setup.ps1"],
                    cwd=Path(r"C:\app"),
                    text=True,
                    encoding="gbk",
                    timeout=60,
                    streaming=False,
                    env=None,
                    mask_env_keys=(),
                )

    def test_check_sudo_and_root_windows(self) -> None:
        """Verifies check_sudo_and_root passes unconditionally on Windows."""
        from drift.cli import check_sudo_and_root

        with patch("sys.platform", "win32"):
            # Should not raise or exit
            check_sudo_and_root(Path.cwd())

    def test_package_hooks_check_missing_hooks(self) -> None:
        """Verifies check_missing_hooks validates existence and regular file status of configured hook files."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            ws = WorkspaceConfig(base)
            scripts_dir = base / "ext_scripts"
            scripts_dir.mkdir()
            (scripts_dir / "pre_install.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            (scripts_dir / "post_install.sh").write_text("#!/bin/bash\n", encoding="utf-8")

            hooks = make_package_hooks(
                {
                    "pre_install": (scripts_dir / "pre_install.sh").as_posix(),
                    "post_install": (scripts_dir / "post_install.sh").as_posix(),
                },
                package_name="test_pkg",
                workspace_config=ws,
                tier=PackageTier.INSTALL,
            )
            # 1. Valid hook files pass
            self.assertEqual(hooks.check_missing_hooks(), [])

            # 2. Missing hook file is reported by check_missing_hooks
            hooks_missing = make_package_hooks(
                {"post_update": (scripts_dir / "missing.sh").as_posix()},
                package_name="test_pkg",
                workspace_config=ws,
                tier=PackageTier.INSTALL,
            )
            missing_failures = hooks_missing.check_missing_hooks()
            self.assertEqual(len(missing_failures), 1)
            self.assertIn("missing.sh", missing_failures[0][2])

            # 3. Hook path pointing to directory is reported as not a regular file
            (scripts_dir / "dir_hook").mkdir()
            hooks_dir = make_package_hooks(
                {"post_update": (scripts_dir / "dir_hook").as_posix()},
                package_name="test_pkg",
                workspace_config=ws,
                tier=PackageTier.INSTALL,
            )
            dir_failures = hooks_dir.check_missing_hooks()
            self.assertEqual(len(dir_failures), 1)
            self.assertIn("not a regular file", dir_failures[0][2])

            # 4. Filtered hook_names ignores unrequested broken hooks
            (scripts_dir / "pre_uninstall.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            hooks_filtered = make_package_hooks(
                {
                    "post_update": (scripts_dir / "dir_hook").as_posix(),
                    "pre_uninstall": (scripts_dir / "pre_uninstall.sh").as_posix(),
                },
                package_name="test_pkg",
                workspace_config=ws,
                tier=PackageTier.INSTALL,
            )
            self.assertEqual(hooks_filtered.check_missing_hooks(hook_names=["pre_uninstall"]), [])

            # 5. Check drift_hooks/ routing for SOURCE vs INSTALL tiers
            drift_hooks_src = ws.source_path / "test_pkg" / "drift_hooks"
            drift_hooks_src.mkdir(parents=True)
            (drift_hooks_src / "post_install.sh").write_text("#!/bin/bash\n", encoding="utf-8")

            drift_hooks_rendered = ws.install_path / "test_pkg" / ".drift" / "hooks"
            drift_hooks_rendered.mkdir(parents=True)
            (drift_hooks_rendered / "post_install.sh").write_text("#!/bin/bash\n", encoding="utf-8")

            hooks_src = make_package_hooks(
                {"post_install": "drift_hooks/post_install.sh"},
                package_name="test_pkg",
                workspace_config=ws,
                tier=PackageTier.SOURCE,
            )
            self.assertEqual(hooks_src.check_missing_hooks(), [])

            hooks_inst = make_package_hooks(
                {"post_install": "drift_hooks/post_install.sh"},
                package_name="test_pkg",
                workspace_config=ws,
                tier=PackageTier.INSTALL,
            )
            self.assertEqual(hooks_inst.check_missing_hooks(), [])

    def test_is_package_config_file(self) -> None:
        """Verifies PackageConfig.is_package_config_file checks template or rendered path correctly."""
        config = PackageConfig.create(
            PackageSectionConfig(name="my_pkg"),
            ctx=make_test_package_context("my_pkg"),
            source_files=[
                Path("/src/my_pkg/drift_package.toml"),
                Path("/src/my_pkg/drift_package.local.toml"),
            ],
        )
        self.assertTrue(config.is_package_config_file(Path("/src/my_pkg/drift_package.toml")))
        self.assertFalse(config.is_package_config_file(Path("/render/my_pkg/package.toml")))
        self.assertTrue(config.is_package_config_file(Path("/src/my_pkg/drift_package.local.toml")))
        self.assertFalse(config.is_package_config_file(Path("/other/file.toml")))

    def test_get_discovered_packages(self) -> None:
        """Verifies WorkspaceConfig.get_discovered_packages discovers, validates, and filters packages correctly."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root_path = Path(temp_dir).resolve()
            
            # Create directories            # pkg_a has drift_package.toml
            pkg_a_dir = root_path / "pkg_a"
            (pkg_a_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (pkg_a_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()

            # pkg_b has drift_package.toml
            pkg_b_dir = root_path / "pkg_b"
            (pkg_b_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (pkg_b_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()

            # pkg_c has no config file, should not be discovered
            pkg_c_dir = root_path / "pkg_c"
            pkg_c_dir.mkdir()

            config = WorkspaceConfig(
                drift_root=root_path,
                packages_enable={"pkg_a": True, "pkg_b": False},
                packages_enable_default=False
            )

            # 1. No target_pkgs - should return only enabled discovered packages (pkg_a)
            avail = config.get_package_names_with_config_file_from_dir(root_path)
            discovered = config.filter_given_packages_by_target(avail, error_context_dir=root_path)
            self.assertEqual(discovered, ["pkg_a"])

            # 2. Target packages explicitly specified (even disabled pkg_b is returned)
            discovered_targets = config.filter_given_packages_by_target(
                avail, target_packages=["pkg_a", "pkg_b"], error_context_dir=root_path
            )
            self.assertEqual(discovered_targets, ["pkg_a", "pkg_b"])

            # 3. Missing target package (raises ValueError)
            with self.assertRaises(ValueError):
                config.filter_given_packages_by_target(
                    avail, target_packages=["pkg_a", "pkg_c"], error_context_dir=root_path
                )

    def test_get_source_packages_and_rendered_installed(self) -> None:
        """Verifies filter_source_packages_by_target finds all packages in src/, and filter_render/install find packages with config."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            src_dir = root / "src"
            render_dir = root / "render"
            install_dir = root / "install"
            src_dir.mkdir()
            render_dir.mkdir()
            install_dir.mkdir()

            # In src: pkg_a has drift_package.toml, pkg_b has drift_package.envst.toml, pkg_c has no config
            (src_dir / "pkg_a").mkdir()
            (src_dir / "pkg_a" / PACKAGE_CONFIG_FILE_NAME).touch()

            (src_dir / "pkg_b").mkdir()
            (src_dir / "pkg_b" / "drift_package.envst.toml").touch()

            (src_dir / "pkg_c").mkdir()

            # In render: pkg_a and pkg_b compiled with drift_package.toml in .drift/
            (render_dir / "pkg_a" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (render_dir / "pkg_a" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()
            (render_dir / "pkg_b" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (render_dir / "pkg_b" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()

            # In install: pkg_a staged with drift_package.toml in .drift/
            (install_dir / "pkg_a" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (install_dir / "pkg_a" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()

            config = WorkspaceConfig(
                drift_root=root,
                workspace=WorkspaceSectionConfig(
                    source_directory=Path("src"),
                    render_directory=Path("render"),
                    install_directory=Path("install"),
                ),
                packages_enable={"pkg_a": True, "pkg_b": True, "pkg_c": False},
                packages_enable_default=False
            )

            # filter_source_packages_by_target discovers all subdirs in src/ (pkg_a, pkg_b, pkg_c)
            # When target_packages is None, returns enabled: pkg_a, pkg_b
            self.assertEqual(config.filter_source_packages_by_target(), ["pkg_a", "pkg_b"])

            # Explicit target_packages includes disabled pkg_c
            self.assertEqual(config.filter_source_packages_by_target(target_packages=["pkg_c"]), ["pkg_c"])

            # filter_render_packages_by_target discovers pkg_a and pkg_b from render/
            self.assertEqual(config.filter_render_packages_by_target(), ["pkg_a", "pkg_b"])

            # filter_install_packages_by_target discovers pkg_a from install/
            self.assertEqual(config.filter_install_packages_by_target(), ["pkg_a"])

    def test_workspace_config_absolute_target_dir(self) -> None:
        """Verifies that WorkspaceConfig.validate raises ValueError if default_target_directory is relative."""
        # Using an absolute directory is valid
        WorkspaceConfig(drift_root=self.drift_root, workspace=WorkspaceSectionConfig(default_target_directory=(self.drift_root / "absolute" / "path").resolve())).validate()
        
        # Using a relative directory raises ValueError
        with self.assertRaises(ValueError) as ctx:
            WorkspaceConfig(drift_root=self.drift_root, workspace=WorkspaceSectionConfig(default_target_directory=Path("relative/path"))).validate()
        self.assertIn("default_target_directory must be an absolute path", str(ctx.exception))

    def test_unknown_option_raises_config_error(self) -> None:
        """Verifies that unknown configuration options and sections raise ConfigError."""
        # 1. Workspace unknown top-level section
        data_unknown_top = {
            "workspace": {},
            "packages": {"enable": {}},
            "unknown_top_section": {"foo": "bar"}
        }
        with self.assertRaises(ConfigError) as ctx:
            WorkspaceConfig.from_dict(data_unknown_top, drift_root=self.drift_root)
        self.assertIn("Unknown top-level config section: 'unknown_top_section'", str(ctx.exception))

        # 2. Workspace unknown option in [workspace]
        data_unknown_workspace = {
            "workspace": {
                "unknown_workspace_opt": "random_val"
            },
            "packages": {"enable": {}}
        }
        with self.assertRaises(ConfigError) as ctx:
            WorkspaceConfig.from_dict(data_unknown_workspace, drift_root=self.drift_root)
        self.assertIn("Unknown workspace option: 'unknown_workspace_opt'", str(ctx.exception))

        # 3. Workspace unknown option in [render.<engine>]
        data_unknown_render = {
            "workspace": {},
            "packages": {"enable": {}},
            "render": {
                "mustache": {
                    "input_file": "input.json",
                    "suffix": "mustache",
                    "render_command": "mustache %i %s",
                    "unknown_render_opt": "blah"
                }
            }
        }
        with self.assertRaises(ConfigError) as ctx:
            WorkspaceConfig.from_dict(data_unknown_render, drift_root=self.drift_root)
        self.assertIn("Unknown option under render.mustache: 'unknown_render_opt'", str(ctx.exception))

        # 4. PackageConfig unknown top-level section
        ws_dummy = WorkspaceConfig(Path("/test").resolve())
        pkg_data_unknown_top = {
            "package": {"name": "my_pkg"},
            "another_unknown_top_section": {"baz": "qux"}
        }
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_dict(pkg_data_unknown_top, package_name="my_pkg", workspace_config=ws_dummy)
        self.assertIn("Unknown top-level package config section: 'another_unknown_top_section'", str(ctx.exception))

        # 5. PackageConfig unknown package option
        pkg_data_unknown_opt = {
            "package": {
                "name": "my_pkg",
                "unknown_pkg_opt": "something"
            }
        }
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_dict(pkg_data_unknown_opt, package_name="my_pkg", workspace_config=ws_dummy)
        self.assertIn("Unknown package option: 'unknown_pkg_opt'", str(ctx.exception))

        # 6. PackageHooks unknown hook option
        pkg_data_unknown_hook = {
            "package": {"name": "my_pkg"},
            "hooks": {
                "unknown_hook_opt": "script.sh"
            }
        }
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_dict(pkg_data_unknown_hook, package_name="my_pkg", workspace_config=ws_dummy)
        self.assertIn("Unknown hook option in package [hooks]: 'unknown_hook_opt'", str(ctx.exception))

        # 7. PackageHooks unknown platform sub-table hook option
        pkg_data_unknown_subtable_hook = {
            "package": {"name": "my_pkg"},
            "hooks": {
                "windows": {
                    "unknown_win_hook": "script.ps1"
                }
            }
        }
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_dict(pkg_data_unknown_subtable_hook, package_name="my_pkg", workspace_config=ws_dummy)
        self.assertIn("Unknown hook option in [hooks.windows]: 'unknown_win_hook'", str(ctx.exception))

    def test_package_config_get_install_method(self) -> None:
        ws_config = WorkspaceConfig(
            drift_root=Path("/test").resolve(),
            workspace=WorkspaceSectionConfig(default_install_method=InstallMethod.SYMLINK),
            settings=SettingsConfig(enable_symlink_on_windows=False),
        )
        ws_config_win_symlink = WorkspaceConfig(
            drift_root=Path("/test").resolve(),
            workspace=WorkspaceSectionConfig(default_install_method=InstallMethod.SYMLINK),
            settings=SettingsConfig(enable_symlink_on_windows=True),
        )

        # 1. On non-Windows platforms (e.g. Linux), symlink is always preserved
        with patch("sys.platform", "linux"):
            pkg_config = PackageConfig.from_dict(
                {"package": {"name": "test_pkg", "install_method": "symlink"}},
                package_name="test_pkg",
                workspace_config=ws_config,
            )
            pkg_config_copy = PackageConfig.from_dict(
                {"package": {"name": "test_pkg", "install_method": "copy"}},
                package_name="test_pkg",
                workspace_config=ws_config,
            )
            pkg_config_none = PackageConfig.from_dict(
                {"package": {"name": "test_pkg"}},
                package_name="test_pkg",
                workspace_config=ws_config,
            )
            self.assertEqual(pkg_config.get_install_method(), InstallMethod.SYMLINK)
            self.assertEqual(pkg_config_copy.get_install_method(), InstallMethod.COPY)
            self.assertEqual(pkg_config_none.get_install_method(), InstallMethod.SYMLINK)

        # 2. On Windows with enable_symlink_on_windows = False (default): demotes symlink to copy on loading
        with patch("sys.platform", "win32"):
            pkg_config_win_no_sym = PackageConfig.from_dict(
                {"package": {"name": "test_pkg", "install_method": "symlink"}},
                package_name="test_pkg",
                workspace_config=ws_config,
            )
            pkg_config_copy_win = PackageConfig.from_dict(
                {"package": {"name": "test_pkg", "install_method": "copy"}},
                package_name="test_pkg",
                workspace_config=ws_config,
            )
            pkg_config_none_win_no_sym = PackageConfig.from_dict(
                {"package": {"name": "test_pkg"}},
                package_name="test_pkg",
                workspace_config=ws_config,
            )
            self.assertEqual(pkg_config_win_no_sym.get_install_method(), InstallMethod.COPY)
            self.assertEqual(pkg_config_copy_win.get_install_method(), InstallMethod.COPY)
            self.assertEqual(pkg_config_none_win_no_sym.get_install_method(), InstallMethod.COPY)

        # 3. On Windows with enable_symlink_on_windows = True and check_can_symlink() = True: honors symlink
        with patch("sys.platform", "win32"), patch("drift.config.package_config.check_can_symlink", return_value=True), patch("drift.config.workspace_config.check_can_symlink", return_value=True):
            pkg_config_win_sym = PackageConfig.from_dict(
                {"package": {"name": "test_pkg", "install_method": "symlink"}},
                package_name="test_pkg",
                workspace_config=ws_config_win_symlink,
            )
            pkg_config_copy_win_sym = PackageConfig.from_dict(
                {"package": {"name": "test_pkg", "install_method": "copy"}},
                package_name="test_pkg",
                workspace_config=ws_config_win_symlink,
            )
            pkg_config_none_win_sym = PackageConfig.from_dict(
                {"package": {"name": "test_pkg"}},
                package_name="test_pkg",
                workspace_config=ws_config_win_symlink,
            )
            self.assertEqual(pkg_config_win_sym.get_install_method(), InstallMethod.SYMLINK)
            self.assertEqual(pkg_config_copy_win_sym.get_install_method(), InstallMethod.COPY)
            self.assertEqual(pkg_config_none_win_sym.get_install_method(), InstallMethod.SYMLINK)
            self.assertEqual(ws_config_win_symlink.get_default_install_method(), InstallMethod.SYMLINK)

        # 4. On Windows with enable_symlink_on_windows = True and check_can_symlink() = False: raises ConfigError
        with patch("sys.platform", "win32"), patch("drift.config.package_config.check_can_symlink", return_value=False), patch("drift.config.workspace_config.check_can_symlink", return_value=False):
            pkg_config_win_sym = PackageConfig.from_dict(
                {"package": {"name": "test_pkg", "install_method": "symlink"}},
                package_name="test_pkg",
                workspace_config=ws_config_win_symlink,
            )
            pkg_config_copy_win_sym = PackageConfig.from_dict(
                {"package": {"name": "test_pkg", "install_method": "copy"}},
                package_name="test_pkg",
                workspace_config=ws_config_win_symlink,
            )
            pkg_config_none_win_sym = PackageConfig.from_dict(
                {"package": {"name": "test_pkg"}},
                package_name="test_pkg",
                workspace_config=ws_config_win_symlink,
            )
            with self.assertRaises(ConfigError) as ctx:
                pkg_config_win_sym.get_install_method()
            self.assertIn("enable_symlink_on_windows = true", str(ctx.exception))
            self.assertEqual(ctx.exception.packages, ["test_pkg"])

            # copy install_method and its package facts still succeed even if check_can_symlink() is False
            self.assertEqual(pkg_config_copy_win_sym.get_install_method(), InstallMethod.COPY)
            copy_facts = pkg_config_copy_win_sym.get_drift_package_facts(ws_config_win_symlink)
            self.assertEqual(copy_facts["drift_package_install_method"], "copy")

            # check_symlink=False bypasses privilege check when querying nominal install_method or facts
            self.assertEqual(ws_config_win_symlink.get_default_install_method(check_symlink=False), InstallMethod.SYMLINK)
            self.assertEqual(pkg_config_win_sym.get_install_method(check_symlink=False), InstallMethod.SYMLINK)
            self.assertEqual(
                ws_config_win_symlink.get_drift_package_facts("test_pkg")["drift_package_install_method"],
                "symlink",
            )
            self.assertEqual(
                pkg_config_win_sym.get_drift_package_facts(ws_config_win_symlink, check_symlink=False)["drift_package_install_method"],
                "symlink",
            )

            with self.assertRaises(ConfigError):
                pkg_config_win_sym.get_drift_package_facts(ws_config_win_symlink)

            with self.assertRaises(ConfigError):
                pkg_config_none_win_sym.get_install_method()

            with self.assertRaises(ConfigError) as ws_ctx:
                ws_config_win_symlink.get_default_install_method()
            self.assertIn("enable_symlink_on_windows = true", str(ws_ctx.exception))

    def test_install_method_default_and_parsing(self) -> None:
        """Verifies InstallMethod.DEFAULT and from_str defaults."""
        self.assertEqual(InstallMethod.DEFAULT, InstallMethod.SYMLINK)

        # from_str without argument or None returns DEFAULT
        self.assertEqual(InstallMethod.from_str(), InstallMethod.DEFAULT)
        self.assertEqual(InstallMethod.from_str(None), InstallMethod.DEFAULT)
        self.assertEqual(InstallMethod.from_str("default"), InstallMethod.DEFAULT)
        self.assertEqual(InstallMethod.from_str("symlink"), InstallMethod.SYMLINK)
        self.assertEqual(InstallMethod.from_str("stow"), InstallMethod.SYMLINK)
        self.assertEqual(InstallMethod.from_str("copy"), InstallMethod.COPY)

        # enum constructor fallback
        self.assertEqual(InstallMethod(None), InstallMethod.DEFAULT)
        self.assertEqual(InstallMethod("default"), InstallMethod.DEFAULT)

    def test_package_config_target_directory_windows_and_aliases(self) -> None:
        ws_config = WorkspaceConfig(
            drift_root=Path("/test").resolve(),
            workspace=WorkspaceSectionConfig(default_target_directory=Path("/default/target").resolve()),
        )

        data = {
            "package": {
                "name": "nvim",
                "target_directory": "~/.config/nvim",
                "target_directory_windows": "%LOCALAPPDATA%/nvim",
            }
        }
        # On Linux/POSIX, returns standard target_directory while still validating target_directory_windows
        with patch("sys.platform", "linux"):
            pkg_config = PackageConfig.from_dict(
                data, package_name="nvim", workspace_config=ws_config
            )
            self.assertEqual(pkg_config.get_target_directory(), Path.home() / ".config" / "nvim")

        # On Windows, returns target_directory_windows expanded
        with patch("sys.platform", "win32"):
            with patch.dict(os.environ, {"LOCALAPPDATA": "C:/Users/testuser/AppData/Local"}):
                pkg_config = PackageConfig.from_dict(
                    data, package_name="nvim", workspace_config=ws_config
                )
                self.assertEqual(pkg_config.get_target_directory(), Path("C:/Users/testuser/AppData/Local/nvim"))

        # Removed aliases suggest canonical 'target_directory_windows'; invalid Windows paths fail on every OS
        for removed_alias in ("win", "win32", "winos"):
            with self.assertRaises(ConfigError) as cm_win_alias:
                PackageConfig.from_dict(
                    {"package": {"name": "nvim", f"target_directory_{removed_alias}": "%LOCALAPPDATA%/nvim"}},
                    package_name="nvim",
                    workspace_config=ws_config,
                )
            self.assertIn("Did you mean 'target_directory_windows'?", str(cm_win_alias.exception))

        for bad_win_dir in (123, "", "   ", "C:relative", "\\partially_anchored"):
            with patch("sys.platform", "linux"), self.assertRaises(ConfigError):
                PackageConfig.from_dict(
                    {"package": {"name": "nvim", "target_directory_windows": bad_win_dir}},
                    package_name="nvim",
                    workspace_config=ws_config,
                )

    def test_target_directory_windows_forward_and_mixed_slashes(self) -> None:
        """Verifies that forward slashes '/' and mixed slashes in target_directory_windows are supported and parsed correctly."""
        ws_config = WorkspaceConfig(
            drift_root=Path("/test").resolve(),
            workspace=WorkspaceSectionConfig(default_target_directory=Path("/default/target").resolve()),
        )

        with patch("sys.platform", "win32"):
            with patch.dict(os.environ, {
                "LOCALAPPDATA": "C:/Users/testuser/AppData/Local",
                "USERPROFILE": "C:/Users/testuser",
                "APPDATA": "C:/Users/testuser/AppData/Roaming",
            }):
                # 1. Pure forward slashes with %VAR%
                data1 = {
                    "package": {
                        "name": "pkg1",
                        "target_directory_windows": "%LOCALAPPDATA%/my_app/config"
                    }
                }
                cfg1 = PackageConfig.from_dict(
                    data1, package_name="pkg1", workspace_config=ws_config
                )
                self.assertEqual(cfg1.get_target_directory(), Path("C:/Users/testuser/AppData/Local/my_app/config"))

                # 2. Pure forward slashes with drive letter
                data2 = {
                    "package": {
                        "name": "pkg2",
                        "target_directory_windows": "C:/Custom/Path/To/App"
                    }
                }
                cfg2 = PackageConfig.from_dict(
                    data2, package_name="pkg2", workspace_config=ws_config
                )
                self.assertEqual(cfg2.get_target_directory(), Path("C:/Custom/Path/To/App"))

                # 3. Pure forward slashes with ~ (tilde)
                data3 = {
                    "package": {
                        "name": "pkg3",
                        "target_directory_windows": "~/AppData/Local/nvim"
                    }
                }
                cfg3 = PackageConfig.from_dict(
                    data3, package_name="pkg3", workspace_config=ws_config
                )
                self.assertEqual(cfg3.get_target_directory(), Path.home() / "AppData" / "Local" / "nvim")

                # 4. Mixed slashes
                data4 = {
                    "package": {
                        "name": "pkg4",
                        "target_directory_windows": "%USERPROFILE%\\AppData/Roaming\\alacritty/nested"
                    }
                }
                cfg4 = PackageConfig.from_dict(
                    data4, package_name="pkg4", workspace_config=ws_config
                )
                self.assertEqual(cfg4.get_target_directory(), Path("C:/Users/testuser/AppData/Roaming/alacritty/nested"))


class TestConfigLoaders(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_load_workspace_config(self) -> None:
        # Test nonexistent file (raises ConfigError)
        with self.assertRaises(ConfigError):
            load_workspace_config(self.drift_root)

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_path = config_dir / WORKSPACE_CONFIG_FILE_NAME

        # Test valid file
        config_path.write_text("""
            [workspace]
            render_directory = "sandbox"

            [packages.enable]
            DEFAULT = false
            """, encoding="utf-8")
        config = load_workspace_config(self.drift_root)
        self.assertEqual(config.workspace.render_directory, Path("sandbox"))
        # Verify absolute drift_root computation
        self.assertEqual(config.drift_root, self.drift_root)

        # Invalid default_install_method raises ConfigError
        config_path.write_text("""
            [workspace]
            default_install_method = "invalid_method"
            [packages.enable]
            DEFAULT = true
            """, encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_workspace_config(self.drift_root)

    def test_load_package_config(self) -> None:
        from drift.config.package_loader import load_package_config_rendered
        ws = WorkspaceConfig(self.drift_root)
        pkg_config_path = self.drift_root / PACKAGE_CONFIG_FILE_NAME

        # Nonexistent file raises FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            load_package_config_rendered(pkg_config_path, package_name="my_default", workspace_config=ws)

        # Valid file without name field (derived from package_name parameter)
        pkg_config_path.write_text("""
            [package]
            install_method = "copy"
            """, encoding="utf-8")
        config = load_package_config_rendered(pkg_config_path, package_name="my_actual_package", workspace_config=ws)
        self.assertEqual(config.name, "my_actual_package")
        self.assertEqual(config.package.install_method, "copy")

        # Invalid hook type raises ConfigError
        pkg_config_path.write_text("""
            [package]
            install_method = "copy"
            [hooks]
            prepare_source = 12345
            """, encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_package_config_rendered(pkg_config_path, package_name="my_actual_package", workspace_config=ws)

    def test_locate_package_config_file_and_load_from_dir(self) -> None:
        ws = WorkspaceConfig(self.drift_root)
        pkg_dir = ws.source_path / "my_pkg_folder"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # No config file exists yet (raises FileNotFoundError)
        with self.assertRaises(FileNotFoundError):
            PackageConfig.from_source_dir(pkg_dir, ws)

        # Creating drift_package.toml
        alt_config_path = pkg_dir / PACKAGE_CONFIG_FILE_NAME
        alt_config_path.write_text("""
            [package]
            install_method = "copy"
            """, encoding="utf-8")
        
        config = PackageConfig.from_source_dir(pkg_dir, ws)
        self.assertEqual(config.name, "my_pkg_folder")
        self.assertEqual(config.package.install_method, "copy")

        # Invalid config raises ConfigError
        alt_config_path.write_text("""
            [package]
            install_method = "copy"
            [hooks]
            timeout = "not_an_int"
            """, encoding="utf-8")
        with self.assertRaises(ConfigError):
            PackageConfig.from_source_dir(pkg_dir, ws)

    def test_package_toml_template_rendering(self) -> None:
        # 1. Create config/drift_workspace.toml
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        drift_toml_path = config_dir / WORKSPACE_CONFIG_FILE_NAME
        drift_toml_path.write_text("""
            [workspace]
            render_directory = "my_render"

            [packages.enable]
            DEFAULT = true

            [render.envsubst]
            input_file = "env.sh"
            suffix = "envst"
            render_command = "bash -c 'source %i && envsubst < %s'"
            """, encoding="utf-8")

        # 2. Create env.sh input file
        env_sh_path = config_dir / "env.sh"
        env_sh_path.write_text("export MY_PKG_METHOD='copy'\nexport MY_PKG_SUDO='true'", encoding="utf-8")

        # Load WorkspaceConfig
        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        self.assertEqual(workspace_config.drift_root, self.drift_root)

        # 3. Create package template: src/my_pkg/package.envst.toml
        pkg_dir = self.drift_root / "src" / "my_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        pkg_template_path = pkg_dir / package_config_template_name
        pkg_template_path.write_text("""
            [package]
            name = "my_pkg"
            install_method = "$MY_PKG_METHOD"
            sudo = $MY_PKG_SUDO
            """, encoding="utf-8")

        # 4. Load package config from directory (which should render package.envst.toml -> render/my_pkg/drift_package.toml)
        pkg_config = PackageConfig.from_source_dir(pkg_dir, workspace_config)

        # Verify fields and values
        self.assertEqual(pkg_config.name, "my_pkg")
        self.assertEqual(pkg_config.package.install_method, "copy")
        self.assertEqual(pkg_config.package.sudo, True)

        # Verify that the expected rendered config file exists inside the render/ sandbox
        expected_rendered_path = self.drift_root / "my_render" / "my_pkg" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        self.assertTrue(expected_rendered_path.is_file())

    def test_workspace_local_config_merge(self) -> None:
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_path = config_dir / WORKSPACE_CONFIG_FILE_NAME
        local_path = config_dir / "drift_workspace.local.toml"

        config_path.write_text("""
            [workspace]
            render_directory = "my_render"
            install_directory = "my_install"

            [packages.enable]
            DEFAULT = false
            """, encoding="utf-8")

        local_path.write_text("""
            [workspace]
            install_directory = "overridden_install"
            """, encoding="utf-8")

        config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        self.assertEqual(config.workspace.render_directory, Path("my_render"))
        self.assertEqual(config.workspace.install_directory, Path("overridden_install"))

    def test_package_local_config_merge_default_workspace(self) -> None:
        ws = WorkspaceConfig(
            self.drift_root,
            settings=SettingsConfig(enable_symlink_on_windows=True),
        )
        pkg_dir = ws.source_path / "my_pkg_merge"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        base_config_path = pkg_dir / "drift_package.toml"
        base_config_path.write_text("""
            [package]
            name = "my_pkg_merge"
            install_method = "copy"
            sudo = false
            """, encoding="utf-8")

        local_config_path = pkg_dir / "drift_package.local.toml"
        local_config_path.write_text("""
            [package]
            install_method = "symlink"
            sudo = true
            """, encoding="utf-8")

        pkg_config = PackageConfig.from_source_dir(pkg_dir, ws)
        self.assertEqual(pkg_config.name, "my_pkg_merge")
        self.assertEqual(pkg_config.package.install_method, "symlink")
        self.assertEqual(pkg_config.package.sudo, True)

    def test_package_local_config_merge_with_workspace(self) -> None:
        # Create workspace config structure
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_path = config_dir / WORKSPACE_CONFIG_FILE_NAME
        config_path.write_text("""
            [workspace]
            render_directory = "my_render"

            [packages.enable]
            DEFAULT = true

            [settings]
            enable_symlink_on_windows = true
            """, encoding="utf-8")
        workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)

        pkg_dir = self.drift_root / "src" / "my_pkg_merge_ws"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        base_config_path = pkg_dir / "drift_package.toml"
        base_config_path.write_text("""
            [package]
            name = "my_pkg_merge_ws"
            install_method = "copy"
            sudo = false
            """, encoding="utf-8")

        local_config_path = pkg_dir / "drift_package.local.toml"
        local_config_path.write_text("""
            [package]
            install_method = "symlink"
            sudo = true
            """, encoding="utf-8")

        pkg_config = PackageConfig.from_source_dir(pkg_dir, workspace_config)
        self.assertEqual(pkg_config.name, "my_pkg_merge_ws")
        self.assertEqual(pkg_config.package.install_method, "symlink")
        self.assertEqual(pkg_config.package.sudo, True)

        # Ensure the combined file gets rendered correctly in render/ sandbox
        expected_rendered_path = self.drift_root / "my_render" / "my_pkg_merge_ws" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        self.assertTrue(expected_rendered_path.is_file())

    def test_workspace_config_env_loading(self) -> None:
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_path = config_dir / WORKSPACE_CONFIG_FILE_NAME
        local_path = config_dir / "drift_workspace.local.toml"

        config_path.write_text("""
            [workspace]
            render_directory = "my_render"

            [packages.enable]
            DEFAULT = false

            [env.default]
            TEST_DRIFT_VAR = "hello"
            TEST_DRIFT_OVERRIDE = "from_base"
            """, encoding="utf-8")

        local_path.write_text("""
            [env.default]
            TEST_DRIFT_OVERRIDE = "from_local"
            TEST_DRIFT_LOCAL_ONLY = "local_only"
            """, encoding="utf-8")

        # Ensure they are not in os.environ initially (or clean them up first)
        for var in ["TEST_DRIFT_VAR", "TEST_DRIFT_OVERRIDE", "TEST_DRIFT_LOCAL_ONLY"]:
            os.environ.pop(var, None)

        config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        
        # Verify stored in WorkspaceConfig object
        self.assertEqual(config.env_resolve.current.default.get("TEST_DRIFT_VAR"), "hello")
        self.assertEqual(config.env_resolve.current.default.get("TEST_DRIFT_OVERRIDE"), "from_local")
        self.assertEqual(config.env_resolve.current.default.get("TEST_DRIFT_LOCAL_ONLY"), "local_only")
        self.assertEqual(config.env_resolve.effective.default.get("TEST_DRIFT_VAR"), "hello")
        self.assertEqual(config.env_resolve.effective.default.get("TEST_DRIFT_OVERRIDE"), "from_local")
        self.assertEqual(config.env_resolve.effective.default.get("TEST_DRIFT_LOCAL_ONLY"), "local_only")

        # Verify not propagated to os.environ immediately (pure in-memory loading)
        self.assertNotIn("TEST_DRIFT_VAR", os.environ)
        self.assertNotIn("TEST_DRIFT_OVERRIDE", os.environ)
        self.assertNotIn("TEST_DRIFT_LOCAL_ONLY", os.environ)


class TestRenderEngineAndWorkspaceTemplate(unittest.TestCase):
    def setUp(self) -> None:
        set_test_mode(True)
        self.original_environ = dict(os.environ)
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()
        os.environ.clear()
        os.environ.update(self.original_environ)

    def test_render_engine_config_validation(self) -> None:
        from drift.config.render_engine_config import RenderEngineConfig, parse_render_command
        from drift.utils.func_utils import branch
        config = RenderEngineConfig(
            name="envsubst",
            input_file=Path("envsubst.bash"),
            suffix="envst",
            render_command=("bash", "-c", "source %i && envsubst < %s")
        )
        config.validate()
        self.assertTrue(config.requires_input_file)

        # Engine without %i does not require input_file
        no_input_engine = RenderEngineConfig(
            name="envsubst_direct",
            input_file=None,
            suffix="envst",
            render_command=("bash", "-c", "envsubst < %s"),
        )
        no_input_engine.validate()
        self.assertFalse(no_input_engine.requires_input_file)

        # Engine with %i requires input_file at construction
        with self.assertRaises(ConfigError):
            RenderEngineConfig(
                name="mustache",
                input_file=None,
                suffix="mustache",
                render_command=("mustache", "%i", "%s"),
            )

        # branch() utility tests (boolean and callable predicates, lazy evaluation)
        calls: List[str] = []
        self.assertEqual(
            branch(True, lambda: (calls.append("t"), "yes")[1], lambda: (calls.append("f"), "no")[1]),
            "yes",
        )
        self.assertEqual(calls, ["t"])
        self.assertEqual(
            branch(False, lambda: (calls.append("t2"), "yes")[1], lambda: (calls.append("f2"), "no")[1]),
            "no",
        )
        self.assertEqual(calls, ["t", "f2"])
        self.assertEqual(branch(lambda: 1 == 1, lambda: 10, lambda: 20), 10)
        self.assertEqual(branch(lambda: 1 == 2, lambda: 10, lambda: 20), 20)

        # choose() utility tests (eager values returned verbatim, never invoked)
        from drift.utils import choose
        self.assertEqual(choose(True, "yes", "no"), "yes")
        self.assertEqual(choose(False, "yes", "no"), "no")
        self.assertEqual(choose(lambda: 1 == 1, 10, 20), 10)
        self.assertEqual(choose(lambda: 1 == 2, 10, 20), 20)
        # Truthiness of non-bool predicates
        self.assertEqual(choose("", "t", "f"), "f")
        self.assertEqual(choose([0], "t", "f"), "t")
        self.assertEqual(choose(0, "t", "f"), "f")
        # Callable values (classes, functions, lambdas) are returned, not called
        self.assertIs(choose(True, str, bytes), str)
        self.assertIs(choose(False, str, bytes), bytes)
        fn = lambda: "called"  # noqa: E731
        self.assertIs(choose(True, fn, None), fn)
        # Falsy / None values are returned as-is
        self.assertIsNone(choose(True, None, "x"))
        self.assertEqual(choose(False, "x", 0), 0)
        # Predicate callable is invoked exactly once
        pred_calls: List[int] = []
        self.assertEqual(choose(lambda: (pred_calls.append(1), True)[1], "a", "b"), "a")
        self.assertEqual(pred_calls, [1])

        # Odd-arity variadic choose() and branch() (5-arg, 7-arg, short-circuiting, and even-arity ValueError)
        self.assertEqual(choose(False, "a", True, "b", "c"), "b")
        self.assertEqual(choose(False, "a", False, "b", True, "c", "d"), "c")
        self.assertEqual(choose(False, "a", False, "b", False, "c", "d"), "d")
        lazy_pred_trace: List[str] = []
        self.assertEqual(
            choose(
                lambda: (lazy_pred_trace.append("p1"), False)[1],
                "v1",
                lambda: (lazy_pred_trace.append("p2"), True)[1],
                "v2",
                lambda: (lazy_pred_trace.append("p3"), True)[1],
                "v3",
                "default",
            ),
            "v2",
        )
        self.assertEqual(lazy_pred_trace, ["p1", "p2"])
        with self.assertRaises(ValueError):
            choose(True, "a", False, "b")  # type: ignore[call-overload]

        branch_trace: List[str] = []
        self.assertEqual(
            branch(
                False,
                lambda: (branch_trace.append("fn1"), 1)[1],
                True,
                lambda: (branch_trace.append("fn2"), 2)[1],
                True,
                lambda: (branch_trace.append("fn3"), 3)[1],
                lambda: (branch_trace.append("default"), 4)[1],
            ),
            2,
        )
        self.assertEqual(branch_trace, ["fn2"])
        self.assertEqual(
            branch(
                False,
                lambda: 1,
                False,
                lambda: 2,
                lambda: 99,
            ),
            99,
        )
        with self.assertRaises(ValueError):
            branch(True, lambda: 1, False, lambda: 2)  # type: ignore[call-overload]

        # star_filter(), star_partition(), SpliceSpan, and splice_spans() tests
        self.assertEqual(
            tuple(star_filter(lambda a, b: a + b > 5, [(1, 2), (3, 4), (0, 6)])),
            ((3, 4), (0, 6)),
        )
        self.assertEqual(
            star_partition(lambda k, v: v is not None, [(0, "ok"), (1, None), (2, "done")]),
            ([(0, "ok"), (2, "done")], [(1, None)]),
        )
        span_a = SpliceSpan(start=1, end=2, replacement=("X", "Y"))
        span_b = SpliceSpan(start=2, end=3, replacement=("Z",))
        self.assertTrue(span_a.overlaps_closed(span_b))
        self.assertFalse(span_a.overlaps_closed(SpliceSpan(start=3, end=4, replacement=("W",))))
        self.assertEqual(
            splice_spans(
                ("a", "b", "c", "d"),
                (
                    SpliceSpan(start=0, end=0, replacement=("HEAD",)),
                    SpliceSpan(start=1, end=3, replacement=("BC",)),
                    SpliceSpan(start=4, end=4, replacement=("TAIL",)),
                ),
            ),
            ("HEAD", "a", "BC", "d", "TAIL"),
        )

        # when_not_none() and when_none() utility tests (values, 0-arg and 1-arg callables, lazy evaluation, falsy non-None)
        side_effects: List[str] = []
        opt_none: Optional[str] = None
        opt_some: Optional[str] = "hello"
        self.assertIsNone(when_not_none(opt_none, "chosen"))
        self.assertIsNone(when_not_none(opt_none, lambda: (side_effects.append("0arg"), "chosen")[1]))
        self.assertIsNone(when_not_none(opt_none, lambda s: (side_effects.append(s), s.upper())[1]))
        self.assertEqual(side_effects, [])

        self.assertEqual(when_not_none(opt_some, "chosen"), "chosen")
        self.assertEqual(when_not_none(opt_some, lambda: (side_effects.append("0arg_hit"), 42)[1]), 42)
        self.assertEqual(when_not_none(opt_some, lambda s: (side_effects.append(f"1arg:{s}"), s.upper())[1]), "HELLO")
        self.assertEqual(when_not_none(opt_some, len), 5)
        self.assertEqual(side_effects, ["0arg_hit", "1arg:hello"])

        # Falsy non-None values ("", 0, False, []) are still not None
        self.assertEqual(when_not_none("", "kept"), "kept")
        self.assertEqual(when_not_none(0, lambda x: x + 10), 10)
        self.assertEqual(when_not_none(False, lambda: "from_false"), "from_false")
        self.assertEqual(when_not_none([], lambda lst: len(lst)), 0)

        # when_none() tests
        fallback_calls: List[str] = []
        self.assertEqual(when_none(opt_some, "fallback"), "hello")
        self.assertEqual(when_none(opt_some, lambda: (fallback_calls.append("called"), "fallback")[1]), "hello")
        self.assertEqual(fallback_calls, [])

        self.assertEqual(when_none(opt_none, "fallback"), "fallback")
        self.assertEqual(when_none(opt_none, lambda: (fallback_calls.append("called_on_none"), "lazy_fallback")[1]), "lazy_fallback")
        self.assertEqual(fallback_calls, ["called_on_none"])

        # Falsy non-None values are preserved by when_none (only None triggers fallback)
        self.assertEqual(when_none("", "fallback"), "")
        self.assertEqual(when_none(0, 99), 0)
        self.assertIs(when_none(False, True), False)
        self.assertEqual(when_none([], ["fallback"]), [])

        # parse_render_command boundary validation
        self.assertEqual(
            parse_render_command("bash -c 'source %i && envsubst < %s'", engine_name="envsubst"),
            ["bash", "-c", "source %i && envsubst < %s"],
        )
        self.assertEqual(
            parse_render_command(["mustache", "%i", "%s"], engine_name="mustache"),
            ["mustache", "%i", "%s"],
        )
        with self.assertRaises(ConfigError) as quote_ctx:
            parse_render_command("bash -c 'unclosed quote", engine_name="bad_quote")
        self.assertIn("Invalid render_command syntax", str(quote_ctx.exception))

        with self.assertRaises(ConfigError):
            parse_render_command(123, engine_name="bad_type")

        with self.assertRaises(ConfigError):
            RenderEngineConfig(name="", input_file=Path("a"), suffix="b", render_command=("c",))

        with self.assertRaises(ConfigError):
            RenderEngineConfig(name="bad_cmd", input_file=Path("a"), suffix="b", render_command="not_a_list")  # type: ignore[arg-type]

        # Suffix cannot contain dots ('.')
        with self.assertRaises(ConfigError) as ctx:
            RenderEngineConfig(
                name="invalid_suffix",
                input_file=Path("envsubst.bash"),
                suffix="envst.sh",
                render_command=("bash", "-c", "source %i && envsubst < %s")
            )
        self.assertIn("cannot contain dots", str(ctx.exception))

    def test_workspace_config_with_render_engines(self) -> None:
        from drift.config.workspace_config import WorkspaceConfig
        data = {
            "workspace": {
                "render_directory": "custom_render",
            },
            "packages": {
                "enable": {}
            },
            "render": {
                "envsubst": {
                    "input_file": "envsubst.bash",
                    "suffix": "envst",
                    "render_command": "bash -c 'source %i && envsubst < %s'"
                },
                "mustache": {
                    "input_file": "mustache.envst.json",
                    "suffix": "mustache",
                    "render_command": "mustache %i %s"
                },
                "var": {
                    "suffix": "var",
                    "render_command": "internal"
                }
            }
        }
        dummy_root = Path("/workspace_test").resolve()
        config = WorkspaceConfig.from_dict(data, drift_root=dummy_root)
        self.assertIn("envsubst", config.render_engine_configs)
        self.assertEqual(config.render_engine_configs["envsubst"].suffix, "envst")
        self.assertEqual(
            config.render_engine_configs["envsubst"].render_command,
            ("bash", "-c", "source %i && envsubst < %s"),
        )
        self.assertIn("mustache", config.render_engine_configs)
        self.assertEqual(config.render_engine_configs["mustache"].input_file, (dummy_root / "config" / "mustache.envst.json").resolve())
        self.assertEqual(config.render_engine_configs["mustache"].render_command, ("mustache", "%i", "%s"))
        self.assertIn("var", config.render_engine_configs)
        self.assertTrue(config.render_engine_configs["var"].is_internal)
        self.assertIsNone(config.render_engine_configs["var"].input_file)

    def test_render_engine_registry_class(self) -> None:
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry, RenderSourceMatch
        from drift.core.exceptions import ConfigError

        dummy_base = Path("/workspace_test/config").resolve()
        # Test from_dict empty / non-dict
        self.assertEqual(len(RenderEngineRegistry.from_dict({}, base_dir=dummy_base)), 0)
        with self.assertRaises(ConfigError):
            RenderEngineRegistry.from_dict("invalid", base_dir=dummy_base)
        with self.assertRaises(ConfigError):
            RenderEngineRegistry.from_dict({"test": {"invalid_key": 123}}, base_dir=dummy_base)

        # Boundary checks on input_file
        with self.assertRaises(ConfigError) as ctx:
            RenderEngineRegistry.from_dict(
                {"test": {"suffix": "t", "render_command": "cmd", "input_file": "../outside.txt"}},
                base_dir=dummy_base,
            )
        self.assertIn("cannot resolve outside base directory", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            RenderEngineRegistry.from_dict(
                {"test": {"suffix": "t", "render_command": "cmd", "input_file": Path("/etc/passwd").resolve().as_posix()}},
                base_dir=dummy_base,
            )
        self.assertIn("cannot resolve outside base directory", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            RenderEngineRegistry.from_dict(
                {"test": {"suffix": "t", "render_command": "cmd", "input_file": "."}},
                base_dir=dummy_base,
            )
        self.assertIn("cannot be '.' or empty", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx_self:
            RenderEngineRegistry.from_dict(
                {"test": {"suffix": "t", "render_command": "cmd", "input_file": dummy_base.as_posix()}},
                base_dir=dummy_base,
            )
        self.assertIn("cannot be the base directory itself", str(ctx_self.exception))

        # Valid relative input_file inside base_dir
        valid_reg = RenderEngineRegistry.from_dict(
            {"test": {"suffix": "t", "render_command": "cmd", "input_file": "sub/input.json"}},
            base_dir=dummy_base,
        )
        self.assertEqual(valid_reg["test"].input_file, (dummy_base / "sub/input.json").resolve())

        # Direct RenderEngineConfig.from_dict and parse_render_input_file
        from drift.config.render_engine_config import parse_render_input_file
        self.assertIsNone(parse_render_input_file(None, base_dir=dummy_base, engine_name="test"))
        self.assertEqual(
            parse_render_input_file("sub/input.json", base_dir=dummy_base, engine_name="test"),
            (dummy_base / "sub/input.json").resolve(),
        )
        direct_eng = RenderEngineConfig.from_dict(
            "direct",
            {"suffix": "d", "render_command": "cmd %i %s", "input_file": "sub/in.json"},
            base_dir=dummy_base,
        )
        self.assertEqual(direct_eng.name, "direct")
        self.assertEqual(direct_eng.input_file, (dummy_base / "sub/in.json").resolve())
        with self.assertRaises(ConfigError):
            RenderEngineConfig.from_dict("bad", "not_a_dict", base_dir=dummy_base)

        # RenderEngineConfig preserves Path identity; rejects empty/dot input_file in both direct and create()
        explicit_path = Path("input.env")
        eng_with_path = RenderEngineConfig(name="p", input_file=explicit_path, suffix="p", render_command=("cmd",))
        self.assertIs(eng_with_path.input_file, explicit_path)
        for bad_input in (Path("."), "", "   ", ".", "  .  "):
            with self.subTest(bad_input=bad_input):
                with self.assertRaises(ConfigError):
                    RenderEngineConfig.create(name="p", input_file=bad_input, suffix="p", render_command=["cmd"])
                with self.assertRaises(ConfigError):
                    RenderEngineOverride.create(name="p", input_file=bad_input)
        with self.assertRaises(ConfigError):
            RenderEngineConfig(name="p", input_file=Path("."), suffix="p", render_command=("cmd",))
        with self.assertRaises(ConfigError):
            RenderEngineConfig(name="p", input_file="", suffix="p", render_command=("cmd",))  # type: ignore[arg-type]


        # Test valid instantiation and mapping operations
        engine = RenderEngineConfig(
            name="envst",
            input_file=Path("input.env"),
            suffix="envst",
            render_command=("render", "%i", "%s")
        )
        registry = RenderEngineRegistry([engine])
        registry.validate()

        # Test mapping protocol: getitem, setitem, delitem, len, contains, iter, keys, values, items, get, repr, eq
        self.assertEqual(len(registry), 1)
        self.assertTrue("envst" in registry)
        self.assertFalse("nonexistent" in registry)
        self.assertEqual(registry["envst"], engine)
        self.assertEqual(registry.get("envst"), engine)
        self.assertIsNone(registry.get("missing"))
        self.assertEqual(list(registry.keys()), ["envst"])
        self.assertEqual(list(registry.values()), [engine])
        self.assertEqual(list(registry.items()), [("envst", engine)])
        self.assertEqual(list(iter(registry)), ["envst"])
        self.assertIn("RenderEngineRegistry", repr(registry))
        self.assertEqual(registry, {"envst": engine})
        self.assertEqual(registry, RenderEngineRegistry([engine]))
        self.assertNotEqual(registry, "not_a_registry")

        # Test overlay (field-level inheritance via RenderEngineOverride)
        pkg_engine_override = RenderEngineOverride(
            name="envst",
            input_file=Path("/pkg/input.env").resolve(),
        )
        merged = registry.overlay([pkg_engine_override])
        self.assertEqual(merged["envst"].input_file, Path("/pkg/input.env").resolve())
        self.assertEqual(merged["envst"].suffix, "envst")  # Inherited
        self.assertEqual(merged["envst"].render_command, ("render", "%i", "%s"))  # Inherited

        # Test immutable Mapping enforcement: item assignment and deletion raise TypeError
        with self.assertRaises(TypeError):
            registry["envst"] = engine  # type: ignore[index]
        with self.assertRaises(TypeError):
            del registry["envst"]  # type: ignore[attr-defined]

        # Test make_new_template_name (including leading-dot dotfiles)
        self.assertEqual(registry.make_new_template_name("file.envst", "new_file"), "new_file.envst")
        self.assertEqual(registry.make_new_template_name("dot-old.envst.sh", "dot-new.sh"), "dot-new.envst.sh")
        self.assertEqual(registry.make_new_template_name(".oldrc.envst", ".bashrc"), ".bashrc.envst")
        self.assertEqual(registry.make_new_template_name(".old.envst.toml", ".new.toml"), ".new.envst.toml")
        self.assertEqual(registry.make_new_template_name("plain.txt", "target.txt"), "target.txt")

        # Test find_source_file_for_rendered_names & find_conflict_in_source_dir
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "hello.envst.txt").write_text("content", encoding="utf-8")
            (p / "plain.txt").write_text("plain", encoding="utf-8")
            (p / "subdir").mkdir()

            # Static match
            match = cast(RenderSourceMatch, registry.find_source_file_for_rendered_names(p, ["plain.txt"]))
            self.assertIsNotNone(match)
            self.assertEqual(match.path, p / "plain.txt")
            self.assertIsNone(match.engine)

            # Template match form 2
            match_tmpl = cast(RenderSourceMatch, registry.find_source_file_for_rendered_names(p, ["hello.txt"]))
            self.assertIsNotNone(match_tmpl)
            self.assertEqual(match_tmpl.path, p / "hello.envst.txt")
            self.assertEqual(match_tmpl.engine, engine)

            # Conflict in source dir
            conflict = cast(RenderSourceMatch, registry.find_conflict_in_source_dir(p, Path("hello.txt")))
            self.assertIsNotNone(conflict)
            self.assertEqual(conflict.status, "match")

            # Blocking conflict (file blocking directory path)
            block_conflict = cast(RenderSourceMatch,
                                  registry.find_conflict_in_source_dir(p, Path("plain.txt/nested/file.txt")))
            self.assertIsNotNone(block_conflict)
            self.assertEqual(block_conflict.status, "block")



    def test_meta_rendering_drift_envst_toml(self) -> None:
        from drift.config.workspace_config import WorkspaceConfig
        # We set an env variable
        with patch.dict(os.environ, {"MY_TEST_RENDER_DIR": "templated_render", "MY_TEST_INSTALL_DIR": "templated_install"}):
            os.makedirs(os.path.join(self.temp_dir.name, "config"), exist_ok=True)

            base, ext = os.path.splitext(WORKSPACE_CONFIG_FILE_NAME)
            config_envst_name = base + ".envst" + ext
            envst_toml_path = os.path.join(self.temp_dir.name, os.path.join(CONFIG_DIR_NAME, config_envst_name))
            with open(envst_toml_path, "w", encoding="utf-8") as f:
                f.write("""
                [workspace]
                render_directory = "$MY_TEST_RENDER_DIR"
                install_directory = "${MY_TEST_INSTALL_DIR}"

                [packages.enable]
                DEFAULT = false
                """)

            # Call WorkspaceConfig.from_workspace_dir on the non-existent .toml, which should trigger rendering of .envst.toml
            config = WorkspaceConfig.from_workspace_dir(Path(self.temp_dir.name))

            self.assertEqual(config.drift_root, Path(self.temp_dir.name).resolve())
            self.assertEqual(config.workspace.render_directory, Path("templated_render"))
            self.assertEqual(config.workspace.install_directory, Path("templated_install"))

    def test_meta_rendering_drift_envst_toml_missing_var_raises_config_error(self) -> None:
        from drift.config.workspace_config import WorkspaceConfig
        from drift.core.exceptions import ConfigError

        os.makedirs(os.path.join(self.temp_dir.name, "config"), exist_ok=True)
        base, ext = os.path.splitext(WORKSPACE_CONFIG_FILE_NAME)
        config_envst_name = base + ".envst" + ext
        envst_toml_path = os.path.join(self.temp_dir.name, os.path.join(CONFIG_DIR_NAME, config_envst_name))
        with open(envst_toml_path, "w", encoding="utf-8") as f:
            f.write("""
            [workspace]
            render_directory = "$UNSET_TEST_RENDER_DIR_XYZ"
            """)

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError) as ctx:
                WorkspaceConfig.from_workspace_dir(Path(self.temp_dir.name))
            self.assertIn("Environment variable '$UNSET_TEST_RENDER_DIR_XYZ' referenced in template was not found", str(ctx.exception))

    def test_package_discovery_methods(self) -> None:
        """Verifies package discovery methods on WorkspaceConfig correctly find folders from source, render, and install dirs."""
        from drift.config.workspace_config import WorkspaceConfig
        with tempfile.TemporaryDirectory() as root_path:
            # Setup directories
            os.makedirs(os.path.join(root_path, "src", "pkg_src_a"), exist_ok=True)
            os.makedirs(os.path.join(root_path, "src", "pkg_src_b"), exist_ok=True)
            
            config = WorkspaceConfig(
                drift_root=Path(root_path),
                workspace=WorkspaceSectionConfig(
                    source_directory=Path("src"),
                    render_directory=Path("render"),
                    install_directory=Path("install"),
                ),
            )

            # Test source dir discovery
            self.assertEqual(config.get_package_names_from_source_dir(), ["pkg_src_a", "pkg_src_b"])

            # Test is_package_enabled
            config.packages_enable = {"pkg_src_a": True, "pkg_src_b": False}
            config.packages_enable_default = False
            self.assertTrue(config.is_package_enabled("pkg_src_a"))
            self.assertFalse(config.is_package_enabled("pkg_src_b"))
            self.assertFalse(config.is_package_enabled("pkg_unlisted"))

            config.packages_enable_default = True
            self.assertTrue(config.is_package_enabled("pkg_unlisted"))

    def test_package_filtering_methods(self) -> None:
        """Verifies filter_*_by_target methods correctly handle target_packages=None vs () vs explicit lists."""
        with tempfile.TemporaryDirectory() as root_path:
            root = Path(root_path)
            # Setup source, render, install dirs
            (root / "src" / "pkg_a").mkdir(parents=True)
            (root / "src" / "pkg_b").mkdir(parents=True)
            (root / "src" / "pkg_c").mkdir(parents=True)

            (root / "render" / "pkg_a" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True)
            (root / "render" / "pkg_a" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()
            (root / "render" / "pkg_b" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True)
            (root / "render" / "pkg_b" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()
            # pkg_c has no config file in render/
            (root / "render" / "pkg_c").mkdir(parents=True)

            (root / "install" / "pkg_a" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True)
            (root / "install" / "pkg_a" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()

            config = WorkspaceConfig(
                drift_root=root,
                packages_enable={"pkg_a": True, "pkg_b": False, "pkg_c": True},
                packages_enable_default=False,
            )

            # 1. filter_source_packages_by_target
            # None -> returns enabled packages
            self.assertEqual(config.filter_source_packages_by_target(target_packages=None), ["pkg_a", "pkg_c"])
            # () -> returns empty list
            self.assertEqual(config.filter_source_packages_by_target(target_packages=()), [])
            # Explicit list -> returns matching target packages in order
            self.assertEqual(config.filter_source_packages_by_target(target_packages=["pkg_b"]), ["pkg_b"])
            self.assertEqual(config.filter_source_packages_by_target(target_packages=["pkg_c", "pkg_a"]), ["pkg_c", "pkg_a"])
            # Missing package in target -> raises ValueError
            with self.assertRaises(ValueError) as ctx:
                config.filter_source_packages_by_target(target_packages=["pkg_missing"])
            self.assertIn("Given target packages not found in directory", str(ctx.exception))
            self.assertIn("pkg_missing", str(ctx.exception))

            # 2. filter_render_packages_by_target
            # render/ only recognizes packages with config file (pkg_a, pkg_b)
            self.assertEqual(config.filter_render_packages_by_target(target_packages=None), ["pkg_a"])
            self.assertEqual(config.filter_render_packages_by_target(target_packages=()), [])
            self.assertEqual(config.filter_render_packages_by_target(target_packages=["pkg_b"]), ["pkg_b"])
            with self.assertRaises(ValueError):
                config.filter_render_packages_by_target(target_packages=["pkg_c"])
            self.assertEqual(config.filter_render_packages_by_target(target_packages=["pkg_b", "pkg_c"], missing_ok=True), ["pkg_b"])

            # 3. filter_install_packages_by_target
            # install/ only has pkg_a
            self.assertEqual(config.filter_install_packages_by_target(target_packages=None), ["pkg_a"])
            self.assertEqual(config.filter_install_packages_by_target(target_packages=()), [])
            with self.assertRaises(ValueError):
                config.filter_install_packages_by_target(target_packages=["pkg_b"])
            self.assertEqual(config.filter_install_packages_by_target(target_packages=["pkg_a", "pkg_b"], missing_ok=True), ["pkg_a"])
            self.assertEqual(config.filter_install_packages_by_target(target_packages=["pkg_b"], missing_ok=True), [])

            # 4. get_package_names_with_config_file_from_dir + filter_given_packages_by_target
            custom_dir = root / "custom"
            (custom_dir / "pkg_x" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True)
            (custom_dir / "pkg_x" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).touch()
            custom_avail = config.get_package_names_with_config_file_from_dir(custom_dir)
            self.assertEqual(config.filter_given_packages_by_target(custom_avail, target_packages=None, error_context_dir=custom_dir), [])
            config.packages_enable_default = True
            self.assertEqual(config.filter_given_packages_by_target(custom_avail, target_packages=None, error_context_dir=custom_dir), ["pkg_x"])
            self.assertEqual(config.filter_given_packages_by_target(custom_avail, target_packages=(), error_context_dir=custom_dir), [])
            self.assertEqual(
                config.filter_given_packages_by_target(
                    custom_avail, target_packages=["pkg_x", "pkg_non_existent"], error_context_dir=custom_dir, missing_ok=True
                ),
                ["pkg_x"],
            )

            # 5. filter_given_packages_by_target without error_context_dir
            with self.assertRaises(ValueError) as ctx:
                config.filter_given_packages_by_target(["pkg_1"], ["pkg_2"])
            self.assertEqual(str(ctx.exception), "Given target packages not found: ['pkg_2']")
            self.assertEqual(config.filter_given_packages_by_target(["pkg_1"], ["pkg_1", "pkg_2"], missing_ok=True), ["pkg_1"])
            self.assertEqual(config.filter_given_packages_by_target(["pkg_1"], ["pkg_2"], missing_ok=True), [])

    def test_load_workspace_config_layered_functions(self) -> None:
        """Verifies load_workspace_config_file_with_render and load_workspace_config_files_layered functions."""
        from drift.config.workspace_loader import (
            render_workspace_config_content,
            load_workspace_config_file_with_render,
            load_workspace_config_files_layered,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True)

            base_file = cfg_dir / "drift_workspace.toml"
            override_file = cfg_dir / "drift_workspace.local.toml"
            tmpl_file = cfg_dir / "drift_workspace.envst.toml"

            # 1. Test load_workspace_config_file_with_render on non-existent file returns None
            self.assertIsNone(load_workspace_config_file_with_render(base_file))

            # 2. Test render_workspace_config_content and template loading
            tmpl_file.write_text("""
            [workspace]
            source_directory = "$TEST_SRC_DIR"
            """, encoding="utf-8")
            with patch.dict(os.environ, {"TEST_SRC_DIR": "my_src"}):
                rendered_str = render_workspace_config_content(
                    tmpl_file.read_text(encoding="utf-8"),
                    source_desc=tmpl_file.as_posix(),
                )
                self.assertIn('source_directory = "my_src"', rendered_str)
                loaded_dict = load_workspace_config_file_with_render(base_file)
                assert loaded_dict is not None
                self.assertIsNotNone(loaded_dict)
                self.assertEqual(loaded_dict["workspace"]["source_directory"], "my_src")

            # 3. Static base file takes precedence over template
            base_file.write_text("""
            [workspace]
            source_directory = "static_src"
            render_directory = "render"
            """, encoding="utf-8")
            loaded_static = load_workspace_config_file_with_render(base_file)
            assert loaded_static is not None
            self.assertEqual(loaded_static["workspace"]["source_directory"], "static_src")

            # 4. Layered loading merges base and override
            override_file.write_text("""
            [workspace]
            render_directory = "custom_render"
            """, encoding="utf-8")
            merged = load_workspace_config_files_layered([base_file, override_file])
            self.assertEqual(merged["workspace"]["source_directory"], "static_src")
            self.assertEqual(merged["workspace"]["render_directory"], "custom_render")

            # 5. Layered loading raises ConfigError when none exist
            non_existent = root / "non_existent.toml"
            with self.assertRaises(ConfigError) as ctx:
                load_workspace_config_files_layered([non_existent])
            self.assertIn("Workspace configuration file not found", str(ctx.exception))

    def test_render_engine_strip_suffix(self) -> None:
        """Verifies RenderEngineConfig.strip_suffix strips engine suffix segment correctly from the filename."""
        from drift.config.render_engine_config import RenderEngineConfig
        engine = RenderEngineConfig(
            name="envsubst",
            input_file=Path("env.sh"),
            suffix="envst",
            render_command=("cmd",)
        )
        # Ends with .envst
        self.assertEqual(engine.strip_suffix("dot-bashrc.envst"), "dot-bashrc")
        # In the middle (replaces only the last occurrence)
        self.assertEqual(engine.strip_suffix("all_proxy.envst.conf"), "all_proxy.conf")
        self.assertEqual(engine.strip_suffix("file.envst.envst.txt"), "file.envst.txt")
        # Non-matching remains unchanged
        self.assertEqual(engine.strip_suffix("normal_file.conf"), "normal_file.conf")

    def test_package_config_env_impact_full_env(self) -> None:
        """Verifies PackageConfig.env_resolve.impact.full_env computes package facts without mutating os.environ."""
        from drift.config.package_config import PackageConfig
        from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig

        custom_target = Path("/custom/target").resolve()
        config = WorkspaceConfig(
            drift_root=Path("/dummy/root").resolve(),
            workspace=WorkspaceSectionConfig(default_target_directory=Path("/global/target").resolve()),
        )
        pkg = PackageConfig.from_dict(
            {
                "package": {
                    "name": "my_pkg",
                    "target_directory": custom_target.as_posix(),
                    "install_method": "copy",
                }
            },
            package_name="my_pkg",
            workspace_config=config,
        )

        full_env = pkg.env_resolve.impact.full_env()
        self.assertEqual(full_env.get("drift_package_name"), "my_pkg")
        self.assertEqual(full_env.get("drift_package_target_dir"), custom_target.as_posix())
        self.assertEqual(full_env.get("drift_package_source_dir"), (config.source_path / "my_pkg").as_posix())
        self.assertEqual(full_env.get("drift_package_render_dir"), (config.render_path / "my_pkg").as_posix())
        self.assertEqual(full_env.get("drift_package_install_dir"), (config.install_path / "my_pkg").as_posix())
        self.assertEqual(full_env.get("drift_package_install_method"), "copy")

        self.assertFalse(hasattr(pkg, "package_envs"))
        self.assertFalse(hasattr(pkg.ctx, "package_envs"))
        self.assertNotIn("drift_package_name", os.environ)
        self.assertNotIn("drift_package_target_dir", os.environ)
        self.assertNotIn("drift_package_source_dir", os.environ)
        self.assertNotIn("drift_package_render_dir", os.environ)
        self.assertNotIn("drift_package_install_dir", os.environ)
        self.assertNotIn("drift_package_install_method", os.environ)

    def test_package_envs_resolution_with_custom_workspace_target_and_install_method(self) -> None:
        """Verifies environment variable resolution when workspace target != '~' and package has/has not explicit target."""
        from drift.config.package_config import PackageConfig
        from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig

        # Workspace with non-default target directory != '~' and non-default install method
        custom_global_target = Path("/opt/custom_drift_target").resolve()
        workspace_config = WorkspaceConfig(
            drift_root=Path("/dummy/root").resolve(),
            workspace=WorkspaceSectionConfig(
                default_target_directory=custom_global_target,
                default_install_method=InstallMethod.COPY,
            ),
        )

        # 1. Package WITHOUT explicit target_directory and WITHOUT explicit install_method
        pkg_inherited = PackageConfig.from_dict(
            {"package": {"name": "pkg_inherited"}},
            package_name="pkg_inherited",
            workspace_config=workspace_config,
        )
        env_inherited = pkg_inherited.env_resolve.impact.full_env()
        self.assertEqual(env_inherited.get("drift_package_name"), "pkg_inherited")
        self.assertEqual(env_inherited.get("drift_package_target_dir"), custom_global_target.expanduser().as_posix())
        self.assertEqual(env_inherited.get("drift_package_source_dir"), (workspace_config.source_path / "pkg_inherited").as_posix())
        self.assertEqual(env_inherited.get("drift_package_render_dir"), (workspace_config.render_path / "pkg_inherited").as_posix())
        self.assertEqual(env_inherited.get("drift_package_install_dir"), (workspace_config.install_path / "pkg_inherited").as_posix())
        self.assertEqual(env_inherited.get("drift_package_install_method"), "copy")
        self.assertNotIn("drift_package_name", os.environ)

        # 2. Package WITH explicit target_directory and explicit install_method
        custom_pkg_target = Path("/etc/custom_pkg_target").resolve()
        pkg_overridden = PackageConfig.from_dict(
            {
                "package": {
                    "name": "pkg_overridden",
                    "target_directory": custom_pkg_target.as_posix(),
                    "install_method": "symlink",
                }
            },
            package_name="pkg_overridden",
            workspace_config=workspace_config,
        )
        env_overridden = pkg_overridden.env_resolve.impact.full_env()
        self.assertEqual(env_overridden.get("drift_package_name"), "pkg_overridden")
        self.assertEqual(env_overridden.get("drift_package_target_dir"), custom_pkg_target.as_posix())
        self.assertEqual(env_overridden.get("drift_package_source_dir"), (workspace_config.source_path / "pkg_overridden").as_posix())
        self.assertEqual(env_overridden.get("drift_package_render_dir"), (workspace_config.render_path / "pkg_overridden").as_posix())
        self.assertEqual(env_overridden.get("drift_package_install_dir"), (workspace_config.install_path / "pkg_overridden").as_posix())
        self.assertEqual(env_overridden.get("drift_package_install_method"), "copy" if sys.platform == "win32" else "symlink")
        self.assertNotIn("drift_package_name", os.environ)

        # 3. Package WITH explicit target_directory using home expansion (~)
        pkg_home = PackageConfig.from_dict(
            {
                "package": {
                    "name": "pkg_home",
                    "target_directory": "~/.config/my_app",
                }
            },
            package_name="pkg_home",
            workspace_config=workspace_config,
        )
        env_home = pkg_home.env_resolve.impact.full_env()
        self.assertEqual(env_home.get("drift_package_name"), "pkg_home")
        self.assertEqual(env_home.get("drift_package_target_dir"), Path("~/.config/my_app").expanduser().as_posix())
        self.assertEqual(env_home.get("drift_package_source_dir"), (workspace_config.source_path / "pkg_home").as_posix())
        self.assertEqual(env_home.get("drift_package_render_dir"), (workspace_config.render_path / "pkg_home").as_posix())
        self.assertEqual(env_home.get("drift_package_install_dir"), (workspace_config.install_path / "pkg_home").as_posix())
        self.assertEqual(env_home.get("drift_package_install_method"), "copy")  # Inherited copy
        self.assertNotIn("drift_package_name", os.environ)

    def test_package_source_directory_config(self) -> None:
        """Verifies parsing, defaults, validation, and resolution of source_directory."""
        import dataclasses as _dc

        ws = WorkspaceConfig(Path("/home/user/workspace").resolve())
        base_dir = ws.source_path / "default_pkg"
        # 1. Default source_directory is Path(".")
        pkg_default = PackageConfig.default("default_pkg", ws)
        self.assertEqual(pkg_default.package.source_directory, Path("."))
        self.assertEqual(pkg_default.get_source_directory_to_render(), base_dir)

        # 2. Custom relative source_directory
        pkg_custom = PackageConfig.create(
            PackageSectionConfig(name="custom_pkg", source_directory=Path("dotfiles/config")),
            ctx=make_test_package_context(
                "custom_pkg",
                drift_root=ws.drift_root,
                source_dir=base_dir,
                source_payload_subdir=Path("dotfiles/config"),
            ),
        )
        self.assertEqual(pkg_custom.package.source_directory, Path("dotfiles/config"))
        self.assertEqual(pkg_custom.get_source_directory_to_render(), base_dir / "dotfiles/config")

        # 3. from_dict parsing
        data = {
            "package": {
                "source_directory": "src_subfolder"
            }
        }
        pkg_from_dict = PackageConfig.from_dict(data, package_name="parsed_pkg", workspace_config=ws)
        self.assertEqual(pkg_from_dict.package.source_directory, Path("src_subfolder"))
        self.assertEqual(pkg_from_dict.get_source_directory_to_render(), (ws.source_path / "parsed_pkg") / "src_subfolder")
        pkg_rebound_src = pkg_from_dict.with_context(_dc.replace(pkg_from_dict.ctx, source_dir=base_dir))
        self.assertEqual(pkg_rebound_src.get_source_directory_to_render(), base_dir / "src_subfolder")

        # 4. Type validation error on from_dict
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict({"package": {"source_directory": 123}}, package_name="bad_pkg", workspace_config=ws)

        # 5. Absolute path rejected
        with self.assertRaises(ConfigError):
            pkg_abs = PackageConfig.create(
                PackageSectionConfig(name="abs_pkg", source_directory=Path("/absolute/path")),
                ctx=make_test_package_context("abs_pkg", drift_root=ws.drift_root),
            )
            pkg_abs.validate()

        # 6. Path traversal escaping package dir rejected
        with self.assertRaises(ConfigError):
            pkg_escape = PackageConfig.create(
                PackageSectionConfig(name="escape_pkg", source_directory=Path("../other_pkg")),
                ctx=make_test_package_context("escape_pkg", drift_root=ws.drift_root),
            )
            pkg_escape.validate()

    def test_package_env_override_and_fallback_parsing(self) -> None:
        """Verifies parsing of [env.override], [env.overwrite], [env.fallback] and flat [env] tables."""
        # 1. Parsing [env.override] and [env.fallback]
        data = {
            "package": {"name": "test_pkg"},
            "env": {
                "override": {"THEME": "catppuccin", "DEBUG": "1"},
                "fallback": {"FALLBACK_KEY": "default_val"}
            }
        }
        ws = WorkspaceConfig(Path("/test").resolve())
        pkg = PackageConfig.from_dict(data, package_name="test_pkg", workspace_config=ws)
        self.assertEqual(pkg.env_resolve.current.override, {"THEME": "catppuccin", "DEBUG": "1"})
        self.assertEqual(pkg.env_resolve.current.fallback, {"FALLBACK_KEY": "default_val"})
        self.assertEqual(pkg.env_resolve.effective.override, {"THEME": "catppuccin", "DEBUG": "1"})
        self.assertEqual(pkg.env_resolve.effective.fallback, {"FALLBACK_KEY": "default_val"})

        # 2. Removed alias [env.overwrite] raises ConfigError with 'Did you mean' suggestion
        data_alias = {
            "package": {"name": "test_pkg"},
            "env": {
                "overwrite": {"THEME": "nord"}
            }
        }
        with self.assertRaises(ConfigError) as cm_env_alias:
            PackageConfig.from_dict(data_alias, package_name="test_pkg", workspace_config=ws)
        self.assertIn("Did you mean '[env.override]'?", str(cm_env_alias.exception))

        # 3. Flat [env] keys raise ConfigError
        data_flat = {
            "package": {"name": "test_pkg"},
            "env": {
                "CUSTOM_KEY": "custom_val"
            }
        }
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict(data_flat, package_name="test_pkg", workspace_config=ws)

        # 4. Error on non-dict sub-tables
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict({"package": {}, "env": {"override": "not_a_dict"}}, package_name="err_pkg", workspace_config=ws)
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict({"package": {}, "env": {"fallback": "not_a_dict"}}, package_name="err_pkg", workspace_config=ws)
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict({"package": {}, "env": {"unknown_subtable": {"k": "v"}}}, package_name="err_pkg", workspace_config=ws)

    def test_six_tier_variable_preemption_order(self) -> None:
        """Verifies the complete 6-tier environment variable preemption hierarchy."""
        from drift.config.workspace_config import WorkspaceConfig

        # Setup workspace config with workspace-level default variables
        workspace_config = WorkspaceConfig(
            drift_root=Path("/test/workspace").resolve(),
            env_resolve=EnvResolve(
                effective=EnvConfig(
                    default={
                        "GLOBAL_VAR": "from_workspace",
                        "OVERRIDDEN_BY_PACKAGE": "from_workspace",
                        "FALLBACK_TEST": "from_workspace",
                    }
                )
            ),
        )

        with patch.dict(
            os.environ,
            {
                "drift_os": "ambient_preempted_os",
                "CLI_VAR": "from_cli",
                "CLI_DEFAULT_TARGET": "from_cli",
                "OVERRIDDEN_BY_PACKAGE": "from_workspace_outer",
            },
            clear=False,
        ):
            pkg = PackageConfig.from_dict(
                {
                    "package": {"name": "demo_pkg"},
                    "env": {
                        "override": {
                            "OVERRIDDEN_BY_PACKAGE": "package_override_value",
                            "CLI_VAR": "pkg_override_wins",
                        },
                        "default": {
                            "CLI_DEFAULT_TARGET": "default_should_not_overwrite",
                        },
                        "fallback": {
                            "FALLBACK_TEST": "fallback_should_not_overwrite",
                            "NEW_FALLBACK_VAR": "fallback_activated",
                        },
                    },
                },
                package_name="demo_pkg",
                workspace_config=workspace_config,
            )

            full_env = pkg.env_resolve.impact.full_env()
            # Tier 1: Package [env.override] wins over Tier 3 CLI / ambient variable
            self.assertEqual(full_env.get("CLI_VAR"), "pkg_override_wins")

            # Tier 1: Package [env.override] wins over workspace
            self.assertEqual(full_env.get("OVERRIDDEN_BY_PACKAGE"), "package_override_value")

            # Tier 2: Package facts are loaded
            self.assertEqual(full_env.get("drift_package_name"), "demo_pkg")
            self.assertEqual(
                full_env.get("drift_package_install_method"),
                "copy" if sys.platform == "win32" else "symlink",
            )

            # Tier 2: System facts take precedence over Tier 3 ambient context across all platforms
            cached_sys_facts = get_cached_system_facts()
            self.assertEqual(full_env.get("drift_os"), cached_sys_facts["drift_os"])
            self.assertEqual(full_env.get("drift_arch"), cached_sys_facts["drift_arch"])

            # Tier 3: CLI / ambient variable wins over Tier 5 default
            self.assertEqual(full_env.get("CLI_DEFAULT_TARGET"), "from_cli")

            # Tier 5: Workspace env remains if not overridden
            self.assertEqual(full_env.get("GLOBAL_VAR"), "from_workspace")

            # Tier 6: Package fallback does NOT overwrite existing workspace env, but fills new var
            self.assertEqual(full_env.get("FALLBACK_TEST"), "from_workspace")
            self.assertEqual(full_env.get("NEW_FALLBACK_VAR"), "fallback_activated")

            # Host os.environ stayed 100% untouched throughout
            self.assertEqual(os.environ.get("CLI_VAR"), "from_cli")
            self.assertEqual(os.environ.get("CLI_DEFAULT_TARGET"), "from_cli")
            self.assertEqual(os.environ.get("OVERRIDDEN_BY_PACKAGE"), "from_workspace_outer")
            self.assertEqual(os.environ.get("drift_os"), "ambient_preempted_os")
            self.assertNotIn("NEW_FALLBACK_VAR", os.environ)
            self.assertNotIn("drift_package_name", os.environ)

    def test_tier2_system_facts_cross_platform_isolation_and_restoration(self) -> None:
        """Verifies all Tier 2 system facts override ambient pollution in full_env without mutating os.environ."""
        cached_facts = dict(get_cached_system_facts())
        workspace_config = WorkspaceConfig(
            drift_root=Path(self.temp_dir.name).resolve(),
        )

        # Pollute ambient environment with fake values for all system fact keys
        polluted_ambient = {k: f"polluted_ambient_{k}" for k in cached_facts}
        with patch.dict(os.environ, polluted_ambient, clear=False):
            pkg = PackageConfig.default("facts_pkg", workspace_config=workspace_config)
            full_env = pkg.env_resolve.impact.full_env()

            # Genuine system facts must override ambient pollution in computed subprocess env
            for key, expected_fact in cached_facts.items():
                self.assertEqual(
                    full_env.get(key),
                    expected_fact,
                    f"Expected system fact {key} to be '{expected_fact}', got '{full_env.get(key)}'",
                )

            # Host os.environ stays completely untouched with zero mutation
            for key in cached_facts:
                self.assertEqual(os.environ.get(key), f"polluted_ambient_{key}")


class TestSettingsConfig(unittest.TestCase):
    """Tests for SettingsConfig and [settings] in drift_workspace.toml."""

    def test_settings_config_defaults(self) -> None:
        import locale
        from drift.config.workspace_config import SettingsConfig
        settings = SettingsConfig()
        self.assertTrue(settings.hook_inject_non_interactive_envs)
        self.assertTrue(settings.ensure_hooks_executable_in_src)
        self.assertFalse(settings.enable_symlink_on_windows)
        expected_sys_enc = locale.getpreferredencoding(False) or "utf-8"
        self.assertEqual(settings.hook_output_encoding, expected_sys_enc)
        self.assertIsNone(settings.hook_timeout)

    def test_settings_config_from_dict(self) -> None:
        from drift.config.workspace_config import SettingsConfig
        s1 = SettingsConfig.from_dict({
            "hook_inject_non_interactive_envs": False,
            "ensure_hooks_executable_in_src": False,
            "enable_symlink_on_windows": True,
            "hook_output_encoding": "gbk",
            "hook_timeout": 90,
        })
        self.assertFalse(s1.hook_inject_non_interactive_envs)
        self.assertFalse(s1.ensure_hooks_executable_in_src)
        self.assertTrue(s1.enable_symlink_on_windows)
        self.assertEqual(s1.hook_output_encoding, "gbk")
        self.assertIsInstance(s1.hook_timeout, float)
        self.assertEqual(s1.hook_timeout, 90.0)

        for disable_val in (None, False, -1, -1.0, "false", "FALSE", "none", "None", "disable", "DISABLE", "-1", "-1.0"):
            with self.subTest(disable_val=disable_val):
                self.assertIsNone(SettingsConfig.from_dict({"hook_timeout": disable_val}).hook_timeout)

        for raw_val, expected in ((15, 15.0), (2.5, 2.5), ("45", 45.0), (" 12.5 ", 12.5)):
            with self.subTest(raw_val=raw_val):
                parsed_to = SettingsConfig.from_dict({"hook_timeout": raw_val}).hook_timeout
                self.assertIsInstance(parsed_to, float)
                self.assertEqual(parsed_to, expected)

    def test_settings_config_from_dict_aliases(self) -> None:
        import locale
        from drift.config.workspace_config import SettingsConfig

        # Canonical keys support boolean & string-boolean parsing
        self.assertFalse(SettingsConfig.from_dict({"ensure_hooks_executable_in_src": False}).ensure_hooks_executable_in_src)
        self.assertFalse(SettingsConfig.from_dict({"ensure_hooks_executable_in_src": "false"}).ensure_hooks_executable_in_src)
        self.assertTrue(SettingsConfig.from_dict({"ensure_hooks_executable_in_src": "true"}).ensure_hooks_executable_in_src)
        self.assertTrue(SettingsConfig.from_dict({"enable_symlink_on_windows": True}).enable_symlink_on_windows)
        self.assertTrue(SettingsConfig.from_dict({"enable_symlink_on_windows": "true"}).enable_symlink_on_windows)
        self.assertFalse(SettingsConfig.from_dict({"enable_symlink_on_windows": "false"}).enable_symlink_on_windows)
        self.assertEqual(SettingsConfig.from_dict({"hook_output_encoding": "cp1252"}).hook_output_encoding, "cp1252")

        # Removed aliases raise ConfigError and suggest the canonical key
        for removed_key, canonical_key in (
            ("ensure_hook_executable_in_src", "ensure_hooks_executable_in_src"),
            ("ensure_hooks_executable_in_source", "ensure_hooks_executable_in_src"),
            ("enable_symlinks_on_windows", "enable_symlink_on_windows"),
            ("allow_symlink_on_windows", "enable_symlink_on_windows"),
            ("allow_symlinks_on_windows", "enable_symlink_on_windows"),
            ("hooks_output_encoding", "hook_output_encoding"),
            ("hook_encoding", "hook_output_encoding"),
            ("hooks_encoding", "hook_output_encoding"),
            ("default_hook_timeout", "hook_timeout"),
            ("hooks_timeout", "hook_timeout"),
            ("timeout", "hook_timeout"),
            ("inject_hook_non_interactive_envs", "hook_inject_non_interactive_envs"),
        ):
            with self.assertRaises(ConfigError) as cm_removed:
                SettingsConfig.from_dict({removed_key: True})
            self.assertIn(f"Did you mean '{canonical_key}'?", str(cm_removed.exception))

        # Multi-error aggregation in SettingsConfig.from_dict
        with self.assertRaises(ConfigError) as cm_multi:
            SettingsConfig.from_dict(
                {
                    "hook_encoding": "utf-8",
                    "enable_symlink_on_windows": "not_a_bool",
                    "rollback": "invalid_policy",
                }
            )
        multi_err = str(cm_multi.exception)
        self.assertIn("Did you mean 'hook_output_encoding'?", multi_err)
        self.assertIn("enable_symlink_on_windows", multi_err)
        self.assertIn("Invalid rollback policy", multi_err)

        expected_sys_enc = locale.getpreferredencoding(False) or "utf-8"
        for sys_kw in ("system", "SYSTEM", "  system  "):
            s_sys = SettingsConfig.from_dict({"hook_output_encoding": sys_kw})
            self.assertEqual(s_sys.hook_output_encoding, expected_sys_enc)

        s_empty = SettingsConfig.from_dict({})
        self.assertTrue(s_empty.hook_inject_non_interactive_envs)
        self.assertTrue(s_empty.ensure_hooks_executable_in_src)
        self.assertFalse(s_empty.enable_symlink_on_windows)
        self.assertEqual(s_empty.hook_output_encoding, expected_sys_enc)

    def test_settings_config_validation(self) -> None:
        from drift.config.workspace_config import SettingsConfig
        from drift.core.exceptions import ConfigError

        with self.assertRaises(ConfigError) as ctx:
            SettingsConfig.from_dict({"unknown_setting": True})
        self.assertIn("Unknown option under [settings]: 'unknown_setting'", str(ctx.exception))

        # Former/obsolete keys should be rejected as unknown
        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"ensure_source_hooks_executable": True})
        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"chmod_source_hooks": True})

        with self.assertRaises(ConfigError) as ctx:
            SettingsConfig.from_dict({"unknown_1": 1, "unknown_2": 2})
        self.assertIn("Unknown option under [settings]:", str(ctx.exception))
        self.assertIn("'unknown_1'", str(ctx.exception))
        self.assertIn("'unknown_2'", str(ctx.exception))

        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"hook_inject_non_interactive_envs": "not_a_bool"})
        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"ensure_hooks_executable_in_src": "not_a_bool"})
        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"enable_symlink_on_windows": "not_a_bool"})
        with self.assertRaises(ConfigError) as enc_ctx:
            SettingsConfig.from_dict({"hook_output_encoding": "not_a_real_codec_xyz"})
        self.assertIn("Unknown encoding 'not_a_real_codec_xyz'", str(enc_ctx.exception))
        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"hook_output_encoding": "locale"})
        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"hook_output_encoding": "default"})
        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"hook_output_encoding": ""})
        with self.assertRaises(ConfigError):
            SettingsConfig.from_dict({"hook_output_encoding": 123})
        for bad_to in (True, 0, "0", -0.5, -2, "nan", "inf", "-inf", "abc", "", "off", "disabled", [1]):
            with self.subTest(bad_to=bad_to):
                with self.assertRaises(ConfigError) as to_ctx:
                    SettingsConfig.from_dict({"hook_timeout": bad_to})
                self.assertIn("'hook_timeout' in [settings]", str(to_ctx.exception))

    def test_workspace_config_with_settings(self) -> None:
        toml_content = """
        [workspace]
        source_directory = "src"
        render_directory = "render"
        install_directory = "install"
        backup_directory = "backup"
        default_target_directory = "~"
        default_install_method = "symlink"

        [packages.enable]
        DEFAULT = true

        [settings]
        hook_inject_non_interactive_envs = false
        """
        data = parse_toml(toml_content)
        ws_cfg = WorkspaceConfig.from_dict(data, drift_root=Path("/tmp/workspace").resolve())
        self.assertFalse(ws_cfg.settings.hook_inject_non_interactive_envs)

    def test_workspace_config_packages_enable_boolean_coercion(self) -> None:
        """Verifies that [packages.enable] values and DEFAULT handle string booleans properly (e.g. 'false' is False)."""
        toml_content = """
        [workspace]
        [packages.enable]
        DEFAULT = "false"
        pkg_true_str = "true"
        pkg_yes_str = "yes"
        pkg_1_str = "1"
        pkg_false_str = "false"
        pkg_no_str = "no"
        pkg_0_str = "0"
        pkg_bool_true = true
        pkg_bool_false = false
        """
        data = parse_toml(toml_content)
        ws_cfg = WorkspaceConfig.from_dict(data, drift_root=Path("/tmp/workspace").resolve())
        self.assertFalse(ws_cfg.packages_enable_default)
        self.assertTrue(ws_cfg.is_package_enabled("pkg_true_str"))
        self.assertTrue(ws_cfg.is_package_enabled("pkg_yes_str"))
        self.assertTrue(ws_cfg.is_package_enabled("pkg_1_str"))
        self.assertTrue(ws_cfg.is_package_enabled("pkg_bool_true"))
        self.assertFalse(ws_cfg.is_package_enabled("pkg_false_str"))
        self.assertFalse(ws_cfg.is_package_enabled("pkg_no_str"))
        self.assertFalse(ws_cfg.is_package_enabled("pkg_0_str"))
        self.assertFalse(ws_cfg.is_package_enabled("pkg_bool_false"))
        # Non-explicit package falls back to DEFAULT (which is "false" -> False)
        self.assertFalse(ws_cfg.is_package_enabled("unmentioned_pkg"))

        # Test with DEFAULT = "true"
        toml_content_default_true = """
        [workspace]
        [packages.enable]
        DEFAULT = "true"
        """
        data_default_true = parse_toml(toml_content_default_true)
        ws_cfg_default_true = WorkspaceConfig.from_dict(data_default_true, drift_root=Path("/tmp/workspace").resolve())
        self.assertTrue(ws_cfg_default_true.packages_enable_default)
        self.assertTrue(ws_cfg_default_true.is_package_enabled("any_package"))

    def test_settings_git_user_defaults(self) -> None:
        from drift.config.workspace_config import SettingsConfig
        settings = SettingsConfig()
        self.assertIsNone(settings.git_user_name)
        self.assertIsNone(settings.git_user_email)

    def test_settings_git_user_from_dict(self) -> None:
        from drift.config.workspace_config import SettingsConfig
        settings = SettingsConfig.from_dict({
            "git_user_name": "Drift Bot",
            "git_user_email": "bot@example.com",
        })
        self.assertEqual(settings.git_user_name, "Drift Bot")
        self.assertEqual(settings.git_user_email, "bot@example.com")

        # Test workspace config integration and convenience properties
        toml_content = """
        [workspace]
        [packages.enable]
        DEFAULT = true
        [settings]
        git_user_name = "Drift Bot"
        git_user_email = "bot@example.com"
        """
        data = parse_toml(toml_content)
        ws_cfg = WorkspaceConfig.from_dict(data, drift_root=Path("/tmp/workspace").resolve())
        self.assertEqual(ws_cfg.git_user_name, "Drift Bot")
        self.assertEqual(ws_cfg.git_user_email, "bot@example.com")

    def test_settings_git_user_warning_when_only_one_set(self) -> None:
        from drift.config.workspace_config import SettingsConfig
        from drift.core.constants import set_test_mode

        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.config.workspace_config", level="WARNING") as cm:
                SettingsConfig.from_dict({"git_user_name": "Only Name"})
            self.assertTrue(any("git_user_email" in msg for msg in cm.output))

            with self.assertLogs("drift.config.workspace_config", level="WARNING") as cm:
                SettingsConfig.from_dict({"git_user_email": "only@email.com"})
            self.assertTrue(any("git_user_name" in msg for msg in cm.output))
        finally:
            set_test_mode(True, enable_logging=False)

    def test_settings_git_user_invalid_types(self) -> None:
        from drift.config.workspace_config import SettingsConfig
        from drift.core.exceptions import ConfigError

        with self.assertRaises(ConfigError) as ctx:
            SettingsConfig.from_dict({"git_user_name": 123})
        self.assertIn("git_user_name under [settings] must be a string", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            SettingsConfig.from_dict({"git_user_email": ["not_a_str"]})
        self.assertIn("git_user_email under [settings] must be a string", str(ctx.exception))

    def test_class_constants(self) -> None:
        """Verifies schema and key ClassVars on configuration classes."""
        self.assertEqual(WorkspaceConfig.PACKAGES_ENABLE_DEFAULT_KEY, "DEFAULT")
        self.assertEqual(WorkspaceConfig.WORKSPACE_PACKAGES_DEFAULT_KEY, "DEFAULT")
        self.assertIn("settings", WorkspaceConfig.KNOWN_TOP_SECTIONS)
        self.assertIn("workspace", WorkspaceConfig.KNOWN_TOP_SECTIONS)

        self.assertIn("source_directory", WorkspaceSectionConfig.KNOWN_KEYS)
        self.assertIn("hook_inject_non_interactive_envs", SettingsConfig.KNOWN_KEYS)
        self.assertIn("enable_symlink_on_windows", SettingsConfig.KNOWN_KEYS)
        self.assertIn("git_user_name", SettingsConfig.KNOWN_KEYS)
        self.assertIn("git_user_email", SettingsConfig.KNOWN_KEYS)

        self.assertIn("input_file", RenderEngineConfig.KNOWN_KEYS)
        self.assertIn("os", PackageRequirements.KNOWN_KEYS)
        self.assertIn("binary", PackageRequirements.KNOWN_KEYS)
        self.assertIn("ip", PackageRequirements.KNOWN_KEYS)
        self.assertIn("package", PackageConfig.KNOWN_TOP_SECTIONS)
        self.assertIn("source_directory", PackageConfig.KNOWN_PACKAGE_KEYS)
        self.assertIn("source_directory", PackageSectionConfig.KNOWN_KEYS)
        self.assertIn("install_method", PackageSectionConfig.KNOWN_KEYS)


class TestWorkspaceSectionConfig(unittest.TestCase):
    """Tests for WorkspaceSectionConfig and [workspace] in drift_workspace.toml."""

    def test_workspace_section_defaults(self) -> None:
        ws_sec = WorkspaceSectionConfig()
        self.assertEqual(ws_sec.source_directory, Path("src"))
        self.assertEqual(ws_sec.render_directory, Path("render"))
        self.assertEqual(ws_sec.install_directory, Path("install"))
        self.assertEqual(ws_sec.backup_directory, Path("backup"))
        self.assertEqual(ws_sec.default_target_directory, Path("~").expanduser())
        self.assertEqual(ws_sec.default_install_method, InstallMethod.SYMLINK)
        self.assertIsNone(ws_sec.hook_file)

    def test_workspace_section_from_dict(self) -> None:
        custom_target = Path("/tmp/custom_target").resolve()
        data = {
            "source_directory": "custom_src",
            "render_directory": "custom_render",
            "install_directory": "custom_install",
            "backup_directory": "custom_backup",
            "default_target_directory": custom_target.as_posix(),
            "default_install_method": "copy",
            "hook_file": "custom_hook.py",
        }
        ws_sec = WorkspaceSectionConfig.from_dict(data)
        self.assertEqual(ws_sec.source_directory, Path("custom_src"))
        self.assertEqual(ws_sec.render_directory, Path("custom_render"))
        self.assertEqual(ws_sec.install_directory, Path("custom_install"))
        self.assertEqual(ws_sec.backup_directory, Path("custom_backup"))
        self.assertEqual(ws_sec.default_target_directory, custom_target)
        self.assertEqual(ws_sec.default_install_method, "copy")
        self.assertEqual(ws_sec.hook_file, Path("custom_hook.py"))

    def test_workspace_section_validation(self) -> None:
        with self.assertRaises(ConfigError):
            WorkspaceSectionConfig(source_directory=123).validate()  # type: ignore
        with self.assertRaises(ConfigError):
            WorkspaceSectionConfig(source_directory=Path("")).validate()
        with self.assertRaises(ConfigError):
            WorkspaceSectionConfig(default_target_directory=Path("relative/path")).validate()
        with self.assertRaises(ConfigError):
            WorkspaceSectionConfig(default_install_method=cast(Any, "invalid_method")).validate()

    def test_get_package_names_from_dir_filtering_and_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            # Create valid packages
            (base_dir / "zsh").mkdir()
            (base_dir / "nvim").mkdir()

            # Create hidden directory and files
            (base_dir / ".git").mkdir()
            (base_dir / ".hidden_pkg").mkdir()
            (base_dir / ".gitignore").write_text("# ignore")
            (base_dir / "state.toml").write_text("# state")

            # Create reserved/forbidden directories
            (base_dir / "config").mkdir()
            (base_dir / "install").mkdir()

            with patch("drift.config.workspace_config.logger.warning") as mock_warn:
                packages = WorkspaceConfig.get_package_names_from_dir(base_dir)
                self.assertEqual(packages, ["nvim", "zsh"])

                # Check that warnings were emitted for forbidden folders
                warn_calls = [call[0][0] for call in mock_warn.call_args_list]
                self.assertTrue(any("config" in msg for msg in warn_calls))
                self.assertTrue(any("install" in msg for msg in warn_calls))

    def test_get_package_names_from_source_dir_skips_dot_folders(self) -> None:
        """Verifies that all dot-named folders in src/ and render/.config are skipped cleanly without warnings."""
        with tempfile.TemporaryDirectory() as td:
            drift_root = Path(td)
            src_dir = drift_root / "src"
            src_dir.mkdir(parents=True)
            (src_dir / "pkg_one").mkdir()
            (src_dir / "pkg_two").mkdir()
            (src_dir / ".git").mkdir()
            (src_dir / ".cache").mkdir()
            (src_dir / ".hidden_folder").mkdir()
            (src_dir / ".config").mkdir()

            render_dir = drift_root / "render"
            render_dir.mkdir(parents=True)
            (render_dir / ".config").mkdir()
            (render_dir / ".git").mkdir()
            (render_dir / "pkg_one").mkdir()
            (render_dir / "pkg_one" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (render_dir / "pkg_one" / DRIFT_INTERNAL_DIR_NAME / "drift_package.toml").write_text("[package]\nname = 'pkg_one'\n")

            ws_cfg = WorkspaceConfig(drift_root=drift_root, packages_enable_default=True)
            with patch("drift.config.workspace_config.logger.warning") as mock_warn:
                src_pkgs = ws_cfg.get_package_names_from_source_dir()
                self.assertEqual(src_pkgs, ["pkg_one", "pkg_two"])

                rendered_pkgs = ws_cfg.filter_render_packages_by_target()
                self.assertEqual(rendered_pkgs, ["pkg_one"])

                # No warnings should be emitted for any dot-named folders
                self.assertEqual(mock_warn.call_count, 0)


class TestPackageSectionConfig(unittest.TestCase):
    """Tests for PackageSectionConfig and [package] section parsing, defaults, and validation."""

    def test_package_section_defaults(self) -> None:
        sec = PackageSectionConfig(name="pkg_a")
        self.assertEqual(sec.name, "pkg_a")
        self.assertEqual(sec.source_directory, Path("."))
        self.assertTrue(sec.enable_render)
        self.assertTrue(sec.enable_install)
        self.assertEqual(sec.install_method, InstallMethod.DEFAULT)
        self.assertEqual(sec.target_directory, Path.home())
        self.assertFalse(sec.sudo)
        self.assertEqual(sec.fully_controlled_dirs, ())
        self.assertIsNone(sec.hook_file)

    def test_package_section_from_dict(self) -> None:
        ws = WorkspaceConfig(Path("/tmp").resolve())
        base_dir = ws.source_path / "pkg_custom"
        custom_target = Path("/tmp/custom_target").resolve()
        data = {
            "name": "pkg_custom",
            "source_directory": "custom_src",
            "enable_render": False,
            "enable_install": True,
            "install_method": "copy",
            "target_directory": custom_target.as_posix(),
            "sudo": True,
            "fully_controlled_dirs": ["dir1", "dir2"],
            "hook_file": "custom_hook.py",
        }
        sec = PackageSectionConfig.from_dict(data, package_name="pkg_custom", workspace_config=ws)
        self.assertEqual(sec.name, "pkg_custom")
        self.assertEqual(sec.source_directory, Path("custom_src"))
        self.assertFalse(sec.enable_render)
        self.assertTrue(sec.enable_install)
        self.assertEqual(sec.install_method, InstallMethod.COPY)
        self.assertEqual(sec.target_directory, custom_target)
        self.assertTrue(sec.sudo)
        self.assertEqual(sec.fully_controlled_dirs, (Path("dir1"), Path("dir2")))
        self.assertEqual(sec.hook_file, (base_dir / "custom_hook.py").resolve())

    def test_package_section_from_dict_boolean_coercion(self) -> None:
        """Verifies that PackageSectionConfig.from_dict properly coerces string and numeric boolean fields."""
        ws = WorkspaceConfig(Path("/tmp").resolve())
        data = {
            "name": "pkg_coerced",
            "enable_render": "false",
            "enable_install": "0",
            "sudo": "yes",
        }
        sec = PackageSectionConfig.from_dict(data, package_name="pkg_coerced", workspace_config=ws)
        self.assertFalse(sec.enable_render)
        self.assertFalse(sec.enable_install)
        self.assertTrue(sec.sudo)

        data_truthy = {
            "name": "pkg_truthy",
            "enable_render": "true",
            "enable_install": "1",
            "sudo": "no",
        }
        sec_truthy = PackageSectionConfig.from_dict(data_truthy, package_name="pkg_truthy", workspace_config=ws)
        self.assertTrue(sec_truthy.enable_render)
        self.assertTrue(sec_truthy.enable_install)
        self.assertFalse(sec_truthy.sudo)

    def test_package_section_validation(self) -> None:
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="").validate()
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name=123).validate()  # type: ignore
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="pkg", source_directory=Path("/abs/path")).validate()
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="pkg", source_directory=Path("../escape")).validate()
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="pkg", install_method="invalid").validate()  # type: ignore
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="pkg", enable_render="yes").validate()  # type: ignore
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="pkg", enable_install="yes").validate()  # type: ignore
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="pkg", sudo="yes").validate()  # type: ignore
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="pkg", hook_file=Path("rel/hook.py")).validate()

    def test_package_section_known_keys(self) -> None:
        ws = WorkspaceConfig(Path("/tmp").resolve())
        data = {
            "name": "pkg_a",
            "unknown_field": "some_value",
        }
        with self.assertRaises(ConfigError) as ctx:
            PackageSectionConfig.from_dict(data, package_name="pkg_a", workspace_config=ws)
        self.assertIn("Unknown package option", str(ctx.exception))


class TestPathSuffixHelpers(unittest.TestCase):
    def test_path_and_filename_suffix_helpers(self) -> None:
        from drift.core.constants import (
            add_suffix_path,
            add_local_path,
            add_envst_path,
            add_suffix_filename,
            add_local_filename,
            add_envst_filename,
        )

        p = Path("config/drift_workspace.toml")
        self.assertEqual(add_suffix_path(p, "local"), Path("config/drift_workspace.local.toml"))
        self.assertEqual(add_local_path(p), Path("config/drift_workspace.local.toml"))
        self.assertEqual(add_envst_path(p), Path("config/drift_workspace.envst.toml"))
        self.assertEqual(add_envst_path(Path("config/drift.local.toml")), Path("config/drift.local.envst.toml"))

        self.assertEqual(add_suffix_filename("drift_workspace.toml", "local"), "drift_workspace.local.toml")
        self.assertEqual(add_local_filename("drift_workspace.toml"), "drift_workspace.local.toml")
        self.assertEqual(add_envst_filename("drift_workspace.toml"), "drift_workspace.envst.toml")
        self.assertEqual(add_envst_filename("drift.local.toml"), "drift.local.envst.toml")
        with self.assertRaises(ValueError):
            add_envst_filename("drift_root/config/drift.local.toml")
        with self.assertRaises(ValueError):
            add_suffix_filename(r"drift_root\config\drift.toml", "local")


class TestLegacyPackageConfigFallback(unittest.TestCase):
    """Tests backward-compatibility fallback for legacy root drift_package.toml in render/ and install/."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name).resolve()
        self.ws = WorkspaceConfig(self.base_path)
        self.pkg_dir = self.base_path / "my_pkg"
        self.pkg_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_load_from_render_dir_canonical_dot_drift(self) -> None:
        """Loads canonical .drift/drift_package.toml without warnings."""
        dot_drift = self.pkg_dir / DRIFT_INTERNAL_DIR_NAME
        dot_drift.mkdir(parents=True, exist_ok=True)
        (dot_drift / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname = 'my_pkg'\n", encoding="utf-8")

        cfg = load_package_config_from_render_dir(self.pkg_dir, self.ws)
        self.assertEqual(cfg.name, "my_pkg")

    def test_load_from_render_dir_rejects_legacy_root_config(self) -> None:
        """Rejects legacy root drift_package.toml in render/ when .drift/drift_package.toml is absent."""
        (self.pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname = 'my_pkg'\n", encoding="utf-8")

        with self.assertRaises(RuntimeError) as ctx:
            load_package_config_from_render_dir(self.pkg_dir, self.ws)
        self.assertIn("Failed to find", str(ctx.exception))

    def test_load_from_render_dir_missing_raises(self) -> None:
        """Raises RuntimeError when drift_package.toml is missing in both locations."""
        with self.assertRaises(RuntimeError) as ctx:
            load_package_config_from_render_dir(self.pkg_dir, self.ws)
        self.assertIn("Failed to find", str(ctx.exception))

    def test_load_for_install_canonical_dot_drift(self) -> None:
        """Loads canonical .drift/drift_package.toml without warnings."""
        dot_drift = self.pkg_dir / DRIFT_INTERNAL_DIR_NAME
        dot_drift.mkdir(parents=True, exist_ok=True)
        (dot_drift / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname = 'my_pkg'\n", encoding="utf-8")

        cfg = load_package_config_for_install(self.pkg_dir, self.ws)
        self.assertEqual(cfg.name, "my_pkg")

    def test_load_for_install_rejects_legacy_root_config(self) -> None:
        """Rejects legacy root drift_package.toml in install/ when .drift/drift_package.toml is absent."""
        (self.pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname = 'my_pkg'\n", encoding="utf-8")

        with self.assertRaises(FileNotFoundError) as ctx:
            load_package_config_for_install(self.pkg_dir, self.ws)
        self.assertIn("Missing required", str(ctx.exception))

    def test_load_for_install_missing_raises(self) -> None:
        """Raises FileNotFoundError or RuntimeError when drift_package.toml is missing in both locations."""
        with self.assertRaises((FileNotFoundError, RuntimeError)) as ctx:
            load_package_config_for_install(self.pkg_dir, self.ws)
        self.assertIn("Missing required", str(ctx.exception))

    def test_load_from_render_dir_with_workspace_config(self) -> None:
        """Verifies load_package_config_from_render_dir and PackageConfig.from_render_dir populate effective envs with workspace_config."""
        dot_drift = self.pkg_dir / DRIFT_INTERNAL_DIR_NAME
        dot_drift.mkdir(parents=True, exist_ok=True)
        (dot_drift / PACKAGE_CONFIG_FILE_NAME).write_text(
            "[package]\nname = 'my_pkg'\n\n[env.override]\nPKG_OVR = 'pkg_val'\n",
            encoding="utf-8"
        )
        from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig
        from drift.utils.env_utils import resolve_env_configs, EnvConfig
        ws = WorkspaceConfig(
            drift_root=self.base_path,
            workspace=WorkspaceSectionConfig(default_target_directory=Path("/target").resolve()),
            env_resolve=resolve_env_configs(EnvConfig(default={"WS_VAR": "ws_val"})),
        )

        cfg1 = load_package_config_from_render_dir(self.pkg_dir, workspace_config=ws)
        self.assertEqual(cfg1.env_resolve.effective.override["PKG_OVR"], "pkg_val")
        self.assertEqual(cfg1.env_resolve.effective.default["WS_VAR"], "ws_val")
        self.assertEqual(cfg1.env_resolve.impact.restricted_env()["drift_package_name"], "my_pkg")

        cfg2 = PackageConfig.from_render_dir(self.pkg_dir, workspace_config=ws)
        self.assertEqual(cfg2.env_resolve.effective.override["PKG_OVR"], "pkg_val")
        self.assertEqual(cfg2.env_resolve.effective.default["WS_VAR"], "ws_val")

    def test_load_for_install_with_workspace_config(self) -> None:
        """Verifies load_package_config_for_install and PackageConfig.from_install_dir populate effective envs with workspace_config."""
        dot_drift = self.pkg_dir / DRIFT_INTERNAL_DIR_NAME
        dot_drift.mkdir(parents=True, exist_ok=True)
        (dot_drift / PACKAGE_CONFIG_FILE_NAME).write_text(
            "[package]\nname = 'my_pkg'\n\n[env.fallback]\nPKG_FB = 'pkg_fallback'\n",
            encoding="utf-8"
        )
        from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig
        from drift.utils.env_utils import resolve_env_configs, EnvConfig
        ws = WorkspaceConfig(
            drift_root=self.base_path,
            workspace=WorkspaceSectionConfig(default_target_directory=Path("/target").resolve()),
            env_resolve=resolve_env_configs(EnvConfig(default={"WS_VAR": "ws_val"})),
        )

        cfg1 = load_package_config_for_install(self.pkg_dir, workspace_config=ws)
        self.assertEqual(cfg1.env_resolve.effective.fallback["PKG_FB"], "pkg_fallback")
        self.assertEqual(cfg1.env_resolve.effective.default["WS_VAR"], "ws_val")
        self.assertEqual(cfg1.env_resolve.impact.restricted_env()["drift_package_name"], "my_pkg")

        cfg2 = PackageConfig.from_install_dir(self.pkg_dir, workspace_config=ws)
        self.assertEqual(cfg2.env_resolve.effective.fallback["PKG_FB"], "pkg_fallback")
        self.assertEqual(cfg2.env_resolve.effective.default["WS_VAR"], "ws_val")


class TestPackageDependencies(unittest.TestCase):
    """Targeted tests for PackageDependency and PackageDependencies parsing, validation, and container properties."""

    def test_package_dependencies_properties(self) -> None:
        deps = PackageDependencies.create(
            items=[
                PackageDependency(name="pkg_a", optional=False),
                PackageDependency(name="pkg_b", optional=True),
                PackageDependency(name="pkg_c", optional=False),
            ]
        )
        self.assertEqual(deps.required_names, ["pkg_a", "pkg_c"])
        self.assertEqual(deps.optional_names, ["pkg_b"])
        self.assertEqual(deps.all_names, ["pkg_a", "pkg_b", "pkg_c"])
        self.assertEqual(len(deps), 3)
        self.assertTrue(bool(deps))
        self.assertFalse(bool(PackageDependencies()))
        self.assertEqual([d.name for d in deps], ["pkg_a", "pkg_b", "pkg_c"])

    def test_from_list_inline_strings(self) -> None:
        raw = ["base", "git"]
        deps = PackageDependencies.from_list(raw, package_name="neovim")
        self.assertEqual(len(deps), 2)
        self.assertEqual(deps.required_names, ["base", "git"])
        self.assertEqual(deps.optional_names, [])

    def test_from_list_inline_tables(self) -> None:
        raw = [
            {"name": "base"},
            {"name": "git", "optional": True},
        ]
        deps = PackageDependencies.from_list(raw, package_name="neovim")
        self.assertEqual(deps.required_names, ["base"])
        self.assertEqual(deps.optional_names, ["git"])

    def test_from_list_mixed_strings_and_tables(self) -> None:
        raw = [
            "base",
            {"name": "zsh", "optional": False},
            {"name": "tmux", "optional": True},
        ]
        deps = PackageDependencies.from_list(raw, package_name="neovim")
        self.assertEqual(deps.required_names, ["base", "zsh"])
        self.assertEqual(deps.optional_names, ["tmux"])

    def test_from_list_error_cases(self) -> None:
        # Not a list
        with self.assertRaises(ConfigError) as ctx:
            PackageDependencies.from_list("not_a_list", package_name="pkg_a")
        self.assertIn("must be a list", str(ctx.exception))

        # Empty string
        with self.assertRaises(ConfigError) as ctx:
            PackageDependencies.from_list(["   "], package_name="pkg_a")
        self.assertIn("cannot be empty", str(ctx.exception))

        # Empty name in dict
        with self.assertRaises(ConfigError) as ctx:
            PackageDependencies.from_list([{"name": ""}], package_name="pkg_a")
        self.assertIn("must have a non-empty string 'name'", str(ctx.exception))

        # Missing name in dict
        with self.assertRaises(ConfigError) as ctx:
            PackageDependencies.from_list([{"optional": True}], package_name="pkg_a")
        self.assertIn("must have a non-empty string 'name'", str(ctx.exception))

        # Unknown key in table
        with self.assertRaises(ConfigError) as ctx:
            PackageDependencies.from_list([{"name": "b", "extra": 1}], package_name="pkg_a")
        self.assertIn("Unknown key(s)", str(ctx.exception))

        # Self dependency
        with self.assertRaises(ConfigError) as ctx:
            PackageDependencies.from_list(["pkg_a"], package_name="pkg_a")
        self.assertIn("cannot depend on itself", str(ctx.exception))

        # Duplicate dependency
        with self.assertRaises(ConfigError) as ctx:
            PackageDependencies.from_list(["base", {"name": "base"}], package_name="pkg_a")
        self.assertIn("Duplicate dependency 'base'", str(ctx.exception))

        # Invalid item type
        with self.assertRaises(ConfigError) as ctx:
            PackageDependencies.from_list([123], package_name="pkg_a")
        self.assertIn("must be a string or table", str(ctx.exception))

        # PackageDependency.from_dict rejects non-string name (no str() masking) and non-bool optional, aggregating errors
        with self.assertRaises(ConfigError) as ctx_dep_dict:
            PackageDependency.from_dict(
                {"name": 123, "optional": 1, "bad_key": True},
                package_name="pkg_a",
                index=2,
            )
        err_dep_dict = str(ctx_dep_dict.exception)
        self.assertIn("dependencies[2] must have a non-empty string 'name' key", err_dep_dict)
        self.assertIn("'optional' in dependencies[2] must be a boolean or boolean string", err_dep_dict)
        self.assertIn("Unknown key(s) in dependencies[2]: 'bad_key'", err_dep_dict)

        # PackageDependencies.from_list aggregates multiple invalid items + self-dep + duplicate dep in one pass
        with self.assertRaises(ConfigError) as ctx_multi:
            PackageDependencies.from_list(
                ["", {"name": 99}, "pkg_a", "dup_pkg", {"name": "dup_pkg", "optional": True}],
                package_name="pkg_a",
            )
        err_multi = str(ctx_multi.exception)
        self.assertIn("dependencies[0] cannot be empty", err_multi)
        self.assertIn("dependencies[1] must have a non-empty string 'name' key", err_multi)
        self.assertIn("Package 'pkg_a' cannot depend on itself.", err_multi)
        self.assertIn("Duplicate dependency 'dup_pkg' in package 'pkg_a'.", err_multi)

    def test_package_section_config_dependencies_from_dict(self) -> None:
        ws = WorkspaceConfig(Path("/tmp").resolve())
        # Shorthand strings
        sec = PackageSectionConfig.from_dict({"name": "pkg_a", "dependencies": ["base"]}, package_name="pkg_a", workspace_config=ws)
        self.assertEqual(sec.dependencies.required_names, ["base"])

        # Tables
        sec2 = PackageSectionConfig.from_dict({
            "name": "pkg_a",
            "dependencies": [{"name": "base"}, {"name": "optional_tool", "optional": True}],
        }, package_name="pkg_a", workspace_config=ws)
        self.assertEqual(sec2.dependencies.required_names, ["base"])
        self.assertEqual(sec2.dependencies.optional_names, ["optional_tool"])

        # Invalid dependencies instance on construction / replace()
        from dataclasses import FrozenInstanceError, replace
        sec_valid = PackageSectionConfig(name="pkg_a")
        with self.assertRaises(FrozenInstanceError):
            sec_valid.dependencies = "invalid"  # type: ignore[misc]
        with self.assertRaises(ConfigError):
            replace(sec_valid, dependencies="invalid")  # type: ignore[arg-type]

    def test_toml_syntaxes_for_dependencies(self) -> None:
        ws = WorkspaceConfig(Path("/tmp").resolve())
        # Syntax 1: inline strings
        toml_1 = """
        [package]
        name = "pkg_a"
        dependencies = ["base", "git"]
        """
        data_1 = parse_toml(toml_1)
        sec_1 = PackageSectionConfig.from_dict(data_1["package"], package_name="pkg_a", workspace_config=ws)
        self.assertEqual(sec_1.dependencies.required_names, ["base", "git"])

        # Syntax 2: array of tables [[package.dependencies]]
        toml_2 = """
        [package]
        name = "pkg_a"

        [[package.dependencies]]
        name = "base"

        [[package.dependencies]]
        name = "git"
        optional = true
        """
        data_2 = parse_toml(toml_2)
        sec_2 = PackageSectionConfig.from_dict(data_2["package"], package_name="pkg_a", workspace_config=ws)
        self.assertEqual(sec_2.dependencies.required_names, ["base"])
        self.assertEqual(sec_2.dependencies.optional_names, ["git"])

        # Syntax 3: inline list with inline tables
        toml_3 = """
        [package]
        name = "pkg_a"
        dependencies = [
            "base",
            { name = "git", optional = true }
        ]
        """
        data_3 = parse_toml(toml_3)
        sec_3 = PackageSectionConfig.from_dict(data_3["package"], package_name="pkg_a", workspace_config=ws)
        self.assertEqual(sec_3.dependencies.required_names, ["base"])
        self.assertEqual(sec_3.dependencies.optional_names, ["git"])


    def test_workspace_config_from_dict_quiet_flag(self) -> None:
        """Verifies that from_dict emits warning when quiet=False, and suppresses it when quiet=True."""
        import tempfile
        from drift.config.workspace_config import WorkspaceConfig
        from drift.core.constants import set_test_mode
        data = {
            "workspace": {},
            "packages": {"enable": {}},
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            set_test_mode(True, enable_logging=True)
            try:
                # 1. Default quiet=False emits warning
                with self.assertLogs("drift.config.workspace_config", level="WARNING") as cm:
                    WorkspaceConfig.from_dict(data, drift_root=root, quiet=False)
                self.assertTrue(any("No packages are enabled" in msg for msg in cm.output))

                # 2. quiet=True suppresses warning
                with self.assertRaises(AssertionError):
                    # assertLogs raises AssertionError when NO logs are emitted at or above WARNING
                    with self.assertLogs("drift.config.workspace_config", level="WARNING"):
                        WorkspaceConfig.from_dict(data, drift_root=root, quiet=True)
            finally:
                set_test_mode(True, enable_logging=False)

    def test_workspace_config_from_workspace_dir_quiet_flag(self) -> None:
        """Verifies that from_workspace_dir forwards quiet flag to suppress warnings."""
        import tempfile
        from drift.config.workspace_config import WorkspaceConfig
        from drift.core.constants import set_test_mode
        with tempfile.TemporaryDirectory() as tmp_dir:
            config_dir = Path(tmp_dir) / "config"
            config_dir.mkdir(parents=True, exist_ok=True)
            config_file = config_dir / WORKSPACE_CONFIG_FILE_NAME
            config_file.write_text("[workspace]\n[packages.enable]\nDEFAULT = false\n", encoding="utf-8")

            set_test_mode(True, enable_logging=True)
            try:
                # 1. Default quiet=False emits warning
                with self.assertLogs("drift.config.workspace_config", level="WARNING") as cm:
                    WorkspaceConfig.from_workspace_dir(Path(tmp_dir), quiet=False)
                self.assertTrue(any("No packages are enabled" in msg for msg in cm.output))

                # 2. quiet=True suppresses warning
                with self.assertRaises(AssertionError):
                    with self.assertLogs("drift.config.workspace_config", level="WARNING"):
                        WorkspaceConfig.from_workspace_dir(Path(tmp_dir), quiet=True)
            finally:
                set_test_mode(True, enable_logging=False)

    def test_get_package_names_with_config_file_from_dir_warns_on_missing_config(self) -> None:
        """Verifies that get_package_names_with_config_file_from_dir logs a warning when a package dir lacks config."""
        from io import StringIO
        from drift.config.workspace_config import WorkspaceConfig
        from drift.core.constants import set_test_mode, PACKAGE_CONFIG_FILE_NAME, DRIFT_INTERNAL_DIR_NAME

        with tempfile.TemporaryDirectory() as tmp_dir:
            install_dir = Path(tmp_dir) / "install"
            # Valid package a with .drift/ config
            pkg_a = install_dir / "pkg_a" / DRIFT_INTERNAL_DIR_NAME
            pkg_a.mkdir(parents=True, exist_ok=True)
            (pkg_a / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname='pkg_a'\n", encoding="utf-8")

            # Valid package b with .drift/ config
            pkg_b = install_dir / "pkg_b" / DRIFT_INTERNAL_DIR_NAME
            pkg_b.mkdir(parents=True, exist_ok=True)
            (pkg_b / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname='pkg_b'\n", encoding="utf-8")

            # Corrupted package without config
            pkg_c = install_dir / "pkg_c"
            pkg_c.mkdir(parents=True, exist_ok=True)
            (pkg_c / "random.txt").write_text("content", encoding="utf-8")

            set_test_mode(True, enable_logging=True)
            try:
                with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), \
                     self.assertLogs("drift.config.workspace_config", level="WARNING") as cm:
                    pkgs = WorkspaceConfig.get_package_names_with_config_file_from_dir(install_dir)
                self.assertEqual(pkgs, ["pkg_a", "pkg_b"])
                self.assertTrue(any("Package 'pkg_c' in 'install/' is missing its package configuration file" in msg for msg in cm.output))
            finally:
                set_test_mode(True, enable_logging=False)


class TestAlwaysTruthyConstraints(unittest.TestCase):
    """Approach C test suite verifying AlwaysTruthy constraints and safe fallback idioms."""

    def test_domain_models_inherit_always_truthy(self) -> None:
        """Verifies that all domain configurations and registries explicitly inherit AlwaysTruthy."""
        from drift.core.mixins import AlwaysTruthy
        from drift.render.render_cache import RenderCache
        from drift.render.render_package import RenderOptions
        from drift.primitives.install_repo import InstallOptions
        from drift.primitives.uninstall_repo import UninstallOptions
        from drift.primitives.deploy_repo import DeployOptions
        from drift.utils.env_utils import EnvConfig, EnvImpact, EnvResolve

        models = [
            RenderEngineRegistry,
            RenderEngineConfig,
            RenderCache,
            WorkspaceSectionConfig,
            SettingsConfig,
            WorkspaceConfig,
            PackageSectionConfig,
            PackageDependency,
            PackageConfig,
            PackageHooks,
            PackageRequirements,
            EnvConfig,
            EnvImpact,
            EnvResolve,
            InstallOptions,
            UninstallOptions,
            DeployOptions,
            RenderOptions,
        ]
        for model in models:
            with self.subTest(model=model.__name__):
                self.assertTrue(
                    issubclass(model, AlwaysTruthy),
                    f"{model.__name__} must inherit from AlwaysTruthy to ensure safe fallback semantics.",
                )

    def test_package_dependencies_container_evaluates_on_items(self) -> None:
        """Verifies that PackageDependencies intentionally evaluates bool() based on its items."""
        from drift.core.mixins import AlwaysTruthy
        self.assertFalse(issubclass(PackageDependencies, AlwaysTruthy))
        self.assertFalse(bool(PackageDependencies()))
        self.assertTrue(bool(PackageDependencies(items=(PackageDependency(name="pkg_a"),))))

    def test_instances_evaluate_to_true_when_empty_or_default(self) -> None:
        """Verifies that empty and default-constructed domain objects evaluate to True."""
        from drift.render.render_cache import RenderCache
        from drift.render.render_package import RenderOptions
        from drift.primitives.install_repo import InstallOptions
        from drift.primitives.uninstall_repo import UninstallOptions
        from drift.primitives.deploy_repo import DeployOptions
        from drift.utils.env_utils import EnvConfig, EnvImpact, EnvResolve

        ws_dummy = WorkspaceConfig(drift_root=Path("/dummy").resolve())
        ctx_dummy = PackageContext.create("pkg", ws_dummy)
        instances = [
            RenderEngineRegistry(),  # Collection with len == 0
            RenderEngineOverride(name="test"),
            RenderEngineConfig(name="test", suffix="t", render_command=("internal",)),
            RenderCache(),
            WorkspaceSectionConfig(),
            SettingsConfig(),
            ws_dummy,
            PackageSectionConfig(name="pkg"),
            PackageDependency(name="dep"),
            PackageConfig.default("pkg", ws_dummy),
            PackageHooks.create(ctx=ctx_dummy),
            PackageRequirements(),
            EnvConfig(),
            EnvImpact(),
            EnvResolve(),
            InstallOptions(),
            UninstallOptions(),
            DeployOptions(),
            RenderOptions(),
        ]
        for inst in instances:
            with self.subTest(cls=type(inst).__name__):
                self.assertTrue(
                    bool(inst),
                    f"{type(inst).__name__} instance must evaluate to True even when empty/default.",
                )

    def test_safe_or_fallback_behavior(self) -> None:
        """Verifies that 'a or default' retains 'a' when 'a' is an empty instance, and returns default when 'a' is None."""
        from drift.render.render_cache import RenderCache

        empty_reg = RenderEngineRegistry()
        fallback_reg = RenderEngineRegistry()
        self.assertIs(empty_reg or fallback_reg, empty_reg)
        self.assertIs(None or fallback_reg, fallback_reg)

        empty_cache = RenderCache()
        fallback_cache = RenderCache()
        self.assertIs(empty_cache or fallback_cache, empty_cache)
        self.assertIs(None or fallback_cache, fallback_cache)

        ctx_dummy = make_test_package_context("pkg")
        empty_hooks = PackageHooks.create(ctx=ctx_dummy)
        fallback_hooks = PackageHooks.create(ctx=ctx_dummy)
        self.assertIs(empty_hooks or fallback_hooks, empty_hooks)
        self.assertIs(None or fallback_hooks, fallback_hooks)

        empty_reqs = PackageRequirements()
        fallback_reqs = PackageRequirements()
        self.assertIs(empty_reqs or fallback_reqs, empty_reqs)
        self.assertIs(None or fallback_reqs, fallback_reqs)

        empty_env = EnvResolve()
        fallback_env = EnvResolve()
        self.assertIs(empty_env or fallback_env, empty_env)
        self.assertIs(None or fallback_env, fallback_env)

    def test_workspace_and_package_config_init_preserves_empty_registry(self) -> None:
        """Verifies that WorkspaceConfig and PackageConfig preserve an empty RenderEngineRegistry object."""
        empty_reg = RenderEngineRegistry()
        ws = WorkspaceConfig(drift_root=Path("/dummy").resolve(), render_engine_configs=empty_reg)
        self.assertIs(ws.render_engine_configs, empty_reg)

        ws_none = WorkspaceConfig(drift_root=Path("/dummy").resolve(), render_engine_configs=None)
        self.assertIsInstance(ws_none.render_engine_configs, RenderEngineRegistry)
        self.assertIsNot(ws_none.render_engine_configs, empty_reg)

        pkg_sec = PackageSectionConfig(name="test")
        pkg_ctx = make_test_package_context("test", render_engines=empty_reg)
        pkg = PackageConfig.create(package=pkg_sec, ctx=pkg_ctx, render_engine_overrides=())
        self.assertIs(pkg.get_render_engines(), empty_reg)
        self.assertEqual(pkg.render_engine_overrides, ())

        pkg_default = PackageConfig.create(package=pkg_sec, ctx=make_test_package_context("test"))
        self.assertIsInstance(pkg_default.get_render_engines(), RenderEngineRegistry)
        self.assertIsNot(pkg_default.get_render_engines(), empty_reg)
        self.assertEqual(pkg_default.render_engine_overrides, ())

        ctx_err = make_test_package_context("test")
        with self.assertRaises(ConfigError):
            PackageConfig(
                package=pkg_sec,
                hooks=PackageHooks.create(ctx=ctx_err),
                ctx=ctx_err,
                render_engine_overrides=None,  # type: ignore[arg-type]
            )

    def test_unsupported_package_tier_raises_config_error(self) -> None:
        """Verifies PackageTier dispatchers reject unknown tier members explicitly with ConfigError."""
        from drift.config.package_hooks import HookCommand
        from drift.config.package_loader import assert_package_tier_has_config
        from drift.primitives.package_health import run_primitive_health_checks

        ws = WorkspaceConfig(Path("/tmp/ws_tier_guard").resolve())
        ctx = PackageContext.create(package_name="pkg_tier_guard", workspace_config=ws)
        cmd = HookCommand.from_tokens(
            "drift_hooks/run.sh",
            ("drift_hooks/run.sh",),
            hook_name="post_install",
            tier=PackageTier.SOURCE,
            ctx=ctx,
        )
        bad_tier = str.__new__(PackageTier, "bogus_tier")
        bad_tier._name_ = "BOGUS"
        bad_tier._value_ = "bogus_tier"

        for fn in (
            lambda: ctx.tier_dir(bad_tier),
            lambda: cmd.tier_path(bad_tier),
            lambda: PackageConfig.from_tier(ws, "pkg_tier_guard", bad_tier),
            lambda: assert_package_tier_has_config(ws, "pkg_tier_guard", bad_tier),
            lambda: run_primitive_health_checks(ws, from_tier=bad_tier),
        ):
            with self.assertRaises(ConfigError) as cm:
                fn()
            self.assertIn("Unsupported PackageTier", str(cm.exception))


class TestAnchoredPathValidationEdgeCases(unittest.TestCase):
    """Tests strict Path.anchor validation for relative and hybrid (relative-or-absolute) config paths."""

    def test_package_section_config_rejects_anchored_source_directory_and_fully_controlled_dirs(self) -> None:
        ws = WorkspaceConfig(Path("/tmp").resolve())
        anchored_raw_paths = ["/abs/path", "/single_root"]
        if sys.platform == "win32":
            anchored_raw_paths.extend(["\\backslash_rooted", "C:drive_relative", "C:\\full_abs"])

        for raw_path in anchored_raw_paths:
            bad_path = Path(raw_path)
            with self.subTest(field="source_directory", path=bad_path):
                with self.assertRaises(ConfigError) as cm:
                    PackageSectionConfig(name="pkg", source_directory=bad_path).validate()
                self.assertIn("must be a relative path", str(cm.exception))

                with self.assertRaises(ConfigError) as cm:
                    PackageSectionConfig.from_dict({"source_directory": raw_path}, package_name="pkg", workspace_config=ws)
                self.assertIn("must be a relative path", str(cm.exception))

            with self.subTest(field="fully_controlled_dirs", path=bad_path):
                with self.assertRaises(ConfigError) as cm:
                    PackageSectionConfig(name="pkg", fully_controlled_dirs=(bad_path,)).validate()
                self.assertIn("must be a relative path", str(cm.exception))

                with self.assertRaises(ConfigError) as cm:
                    PackageSectionConfig.from_dict({"fully_controlled_dirs": [raw_path]}, package_name="pkg", workspace_config=ws)
                self.assertIn("must be a relative path", str(cm.exception))

    def test_package_section_config_hook_file_anchor_resolution_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = WorkspaceConfig(Path(td).resolve())
            base_dir = ws.source_path / "pkg"

            # 1. Strictly relative hook_file resolves against base_dir
            rel_sec = PackageSectionConfig.from_dict(
                {"hook_file": "hooks/pkg_hook.py"},
                package_name="pkg",
                workspace_config=ws,
            )
            self.assertEqual(rel_sec.hook_file, (base_dir / "hooks/pkg_hook.py").resolve())

            # 2. Valid absolute hook_file is preserved directly
            abs_hook = (base_dir / "external_hook.py").resolve()
            abs_sec = PackageSectionConfig.from_dict(
                {"hook_file": abs_hook.as_posix()},
                package_name="pkg",
                workspace_config=ws,
            )
            self.assertEqual(abs_sec.hook_file, abs_hook)

            # 3. Rooted/drive-relative non-absolute paths on Windows are not joined with base_dir and fail validation
            if sys.platform == "win32":
                rel_from_anchor = base_dir.relative_to(base_dir.anchor).as_posix()
                rooted_variants = [
                    "/rooted_hook.py",
                    "\\backslash_hook.py",
                    "C:drive_rel_hook.py",
                    f"/{rel_from_anchor}/sneaky_hook.py",
                ]
                for bad_hook in rooted_variants:
                    with self.subTest(bad_hook=bad_hook):
                        with self.assertRaises(ConfigError) as cm:
                            PackageSectionConfig.from_dict(
                                {"hook_file": bad_hook},
                                package_name="pkg",
                                workspace_config=ws,
                            )
                        self.assertIn("hook_file must be an absolute Path", str(cm.exception))

    def test_package_hooks_normalize_and_validate_anchor_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = WorkspaceConfig(Path(td).resolve())
            base_dir = ws.install_path / "test_pkg"
            ctx = PackageContext(
                package_name="test_pkg",
                source_dir=base_dir,
                render_dir=base_dir,
                install_dir=base_dir,
                target_dir=base_dir,
                drift_root=ws.drift_root,
                render_engines=RenderEngineRegistry(),
            )

            # 1. Strictly relative hook inside drift_hooks/ resolves against tier
            cmd_rel = PackageHooks.from_dict(
                {"post_install": "drift_hooks/install.sh"},
                ctx=ctx,
                tier=PackageTier.INSTALL,
            ).specs["post_install"].commands[0]
            self.assertEqual(cmd_rel.script_path, (base_dir / ".drift" / "hooks" / "install.sh").resolve())
            self.assertEqual(cmd_rel.internal_script_relpath, Path("install.sh"))

            hooks_rel = make_package_hooks(
                {"post_install": "drift_hooks/install.sh"},
                package_name="test_pkg",
                workspace_config=ws,
                tier=PackageTier.INSTALL,
            )
            assert hooks_rel.post_install is not None
            self.assertEqual(
                hooks_rel.post_install.commands[0].script_path,
                (base_dir / ".drift" / "hooks" / "install.sh").resolve(),
            )
            self.assertEqual(hooks_rel.post_install.commands[0].internal_script_relpath, Path("install.sh"))

            # 2. On Windows, rooted/drive-relative non-absolute paths are rejected immediately at parsing boundary
            if sys.platform == "win32":
                rel_from_anchor = base_dir.relative_to(base_dir.anchor).as_posix()
                for bad_hook in ["/drift_hooks/install.sh", "C:drift_hooks/install.sh", f"/{rel_from_anchor}/drift_hooks/install.sh"]:
                    with self.subTest(bad_hook=bad_hook):
                        with self.assertRaises(ConfigError) as cm:
                            PackageHooks.from_dict({"post_install": bad_hook}, ctx=ctx, tier=PackageTier.INSTALL)
                        self.assertIn("must be a relative or valid absolute Path", str(cm.exception))

                        with self.assertRaises(ConfigError) as cm:
                            make_package_hooks({"post_install": bad_hook}, package_name="test_pkg", workspace_config=ws)
                        self.assertIn("must be a relative or valid absolute Path", str(cm.exception))

                # Backslash-rooted path in [hooks.windows] (use_posix=False) is also rejected
                with self.assertRaises(ConfigError) as cm:
                    PackageHooks.from_dict(
                        {"windows": {"post_install": "\\drift_hooks\\install.sh"}},
                        ctx=ctx,
                        tier=PackageTier.INSTALL,
                    )
                self.assertIn("must be a relative or valid absolute Path", str(cm.exception))

                with self.assertRaises(ConfigError) as cm:
                    make_package_hooks({"windows": {"post_install": "\\drift_hooks\\install.sh"}}, package_name="test_pkg", workspace_config=ws)
                self.assertIn("must be a relative or valid absolute Path", str(cm.exception))

    def test_workspace_section_config_rejects_anchored_directories_and_invalid_rooted_hook_file(self) -> None:
        """TOML input (from_dict) requires strictly relative tier dirs; runtime objects also accept absolute sandbox dirs."""
        abs_dir = Path("/abs_dir").resolve()
        anchored_raw = [abs_dir.as_posix()]
        partially_anchored: List[Path] = []
        if sys.platform == "win32":
            anchored_raw.extend(["\\rooted_dir", "C:drive_rel_dir", "C:\\abs_dir"])
            partially_anchored.extend([Path("\\rooted_dir"), Path("C:drive_rel_dir")])

        for dir_field in WorkspaceSectionConfig.DIRECTORY_FIELDS:
            # 1. drift_workspace.toml: any anchored directory is rejected at the ingestion boundary
            for raw in anchored_raw:
                with self.subTest(field=dir_field, raw=raw, source="from_dict"):
                    with self.assertRaises(ConfigError) as cm:
                        WorkspaceSectionConfig.from_dict({dir_field: raw})
                    self.assertIn("must be a relative path", str(cm.exception))
                    self.assertIn(dir_field, str(cm.exception))

            # 2. Runtime construction accepts absolute (sandbox) directories and relative ones
            with self.subTest(field=dir_field, source="constructor_abs"):
                section = WorkspaceSectionConfig(**cast(Dict[str, Any], {dir_field: abs_dir}))
                self.assertEqual(getattr(section, dir_field), abs_dir)
            with self.subTest(field=dir_field, source="from_dict_rel"):
                section = WorkspaceSectionConfig.from_dict({dir_field: "nested/dir"})
                self.assertEqual(getattr(section, dir_field), Path("nested/dir"))

            # 3. Partially anchored (Windows rooted / drive-relative) and empty paths are always invalid
            for bad in partially_anchored:
                with self.subTest(field=dir_field, path=bad, source="constructor_partial"):
                    with self.assertRaises(ConfigError) as cm:
                        WorkspaceSectionConfig(**cast(Dict[str, Any], {dir_field: bad}))
                    self.assertIn("must be a relative or valid absolute path", str(cm.exception))
            with self.subTest(field=dir_field, source="constructor_empty"):
                with self.assertRaises(ConfigError):
                    WorkspaceSectionConfig(**cast(Dict[str, Any], {dir_field: Path("")}))

        # Relative and valid absolute hook_file succeed
        with tempfile.TemporaryDirectory() as td:
            abs_hook = (Path(td) / "ws_hook.py").resolve()
            WorkspaceSectionConfig(hook_file=Path("custom_ws_hook.py")).validate()
            WorkspaceSectionConfig(hook_file=abs_hook).validate()

            if sys.platform == "win32":
                for bad_hook in [Path("/rooted_ws.py"), Path("\\rooted_ws.py"), Path("C:drive_rel_ws.py")]:
                    with self.subTest(hook_file=bad_hook):
                        with self.assertRaises(ConfigError) as cm:
                            WorkspaceSectionConfig(hook_file=bad_hook).validate()
                        self.assertIn("must be a relative or valid absolute path", str(cm.exception))

    def test_render_engine_registry_input_file_anchor_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td).resolve()

            # 1. Valid absolute path inside base_dir is accepted
            abs_inside = (base_dir / "sub" / "input.json").resolve()
            reg = RenderEngineRegistry.from_dict(
                {"test": {"suffix": "t", "render_command": "cmd", "input_file": abs_inside.as_posix()}},
                base_dir=base_dir,
            )
            self.assertEqual(reg["test"].input_file, abs_inside)

            # 2. On Windows, a rooted non-absolute path that mirrors base_dir's path from drive root must still be rejected
            if sys.platform == "win32":
                rel_from_anchor = base_dir.relative_to(base_dir.anchor).as_posix()
                sneaky_rooted = f"/{rel_from_anchor}/sub/input.json"
                for bad_input in [sneaky_rooted, "\\rooted\\input.json", "C:drive_rel.json"]:
                    with self.subTest(bad_input=bad_input):
                        with self.assertRaises(ConfigError) as cm:
                            RenderEngineRegistry.from_dict(
                                {"test": {"suffix": "t", "render_command": "cmd", "input_file": bad_input}},
                                base_dir=base_dir,
                            )
                        self.assertIn("input_file must be an absolute Path or relative path", str(cm.exception))

                        with self.assertRaises(ConfigError) as cm:
                            RenderEngineConfig(
                                name="test",
                                suffix="t",
                                render_command=("cmd",),
                                input_file=Path(bad_input),
                            )
                        self.assertIn("must be a relative or valid absolute path", str(cm.exception))

    def test_three_state_path_predicates_and_render_core_resolution(self) -> None:
        from pathlib import PurePosixPath, PureWindowsPath
        from types import SimpleNamespace
        from drift.utils.path_utils import (
            check_has_path_separator,
            check_is_relative_path,
            check_is_partially_anchored_path,
            check_is_absolute_path,
            encode_dot_prefix,
            decode_dot_prefix,
        )
        from drift.config.secrets_config import SecretsConfig
        from drift.render.render_cache import RenderCache
        from drift.utils.config_utils import parse_optional_config_path, resolve_path_within_base_dir
        from drift.render.render_core import resolve_render_input_file
        from drift.render.render_digester import DigestionContext
        from drift.render.render_lock import RenderBucket, RenderLockfile
        from drift.core.exceptions import RenderError

        self.assertFalse(check_has_path_separator("git"))
        self.assertFalse(check_has_path_separator("my-tool.exe"))
        self.assertTrue(check_has_path_separator("drift_hooks/run.sh"))
        self.assertTrue(check_has_path_separator(r"drift_hooks\run.ps1"))
        self.assertTrue(check_has_path_separator("/usr/bin/env"))

        # Cross-OS 3-state truth table on PurePosixPath & PureWindowsPath (runs on every OS)
        for pure_rel in (
            PurePosixPath("src"),
            PurePosixPath("a/b/c"),
            PurePosixPath("../up"),
            PurePosixPath("."),
            PurePosixPath("C:not_a_drive_on_posix"),
            PureWindowsPath("src"),
            PureWindowsPath(r"a\b\c"),
            PureWindowsPath("a/b/c"),
            PureWindowsPath(r"..\up"),
            PureWindowsPath("."),
        ):
            self.assertTrue(check_is_relative_path(pure_rel), pure_rel)
            self.assertFalse(check_is_partially_anchored_path(pure_rel), pure_rel)
            self.assertFalse(check_is_absolute_path(pure_rel), pure_rel)

        for pure_part in (
            PureWindowsPath("/rooted"),
            PureWindowsPath(r"\rooted"),
            PureWindowsPath("C:drive_rel"),
            PureWindowsPath("c:sub/file"),
        ):
            self.assertFalse(check_is_relative_path(pure_part), pure_part)
            self.assertTrue(check_is_partially_anchored_path(pure_part), pure_part)
            self.assertFalse(check_is_absolute_path(pure_part), pure_part)

        for pure_abs in (
            PurePosixPath("/"),
            PurePosixPath("/abs/dir"),
            PureWindowsPath("C:\\"),
            PureWindowsPath(r"C:\abs\dir"),
            PureWindowsPath("C:/abs/dir"),
            PureWindowsPath(r"\\srv\share\dir"),
            PureWindowsPath("//srv/share/dir"),
        ):
            self.assertFalse(check_is_relative_path(pure_abs), pure_abs)
            self.assertFalse(check_is_partially_anchored_path(pure_abs), pure_abs)
            self.assertTrue(check_is_absolute_path(pure_abs), pure_abs)

        # State 1: Strictly relative host Path
        for rel in [Path("src"), Path("a/b/c"), Path("../up"), Path(".")]:
            self.assertTrue(check_is_relative_path(rel))
            self.assertFalse(check_is_partially_anchored_path(rel))
            self.assertFalse(check_is_absolute_path(rel))

        # State 3: Strictly absolute host Path
        with tempfile.TemporaryDirectory() as td:
            abs_p = Path(td).resolve()
            self.assertFalse(check_is_relative_path(abs_p))
            self.assertFalse(check_is_partially_anchored_path(abs_p))
            self.assertTrue(check_is_absolute_path(abs_p))

            with self.assertRaises(AssertionError):
                encode_dot_prefix(abs_p)
            with self.assertRaises(AssertionError):
                decode_dot_prefix(abs_p)

            # State 2: Partially anchored host Path (Windows-only)
            if sys.platform == "win32":
                for part_p in [Path("/rooted"), Path("\\rooted"), Path("C:drive_rel")]:
                    self.assertFalse(check_is_relative_path(part_p))
                    self.assertTrue(check_is_partially_anchored_path(part_p))
                    self.assertFalse(check_is_absolute_path(part_p))
                    with self.assertRaises(AssertionError):
                        encode_dot_prefix(part_p)
                    with self.assertRaises(AssertionError):
                        decode_dot_prefix(part_p)

                    with self.assertRaises(ConfigError) as cm_cfg:
                        RenderEngineConfig(
                            name="bad",
                            suffix="t",
                            render_command=("cmd", "%i", "%s"),
                            input_file=part_p,
                        )
                    self.assertIn("must be a relative or valid absolute path", str(cm_cfg.exception))

                    unvalidated_engine = cast(
                        RenderEngineConfig,
                        SimpleNamespace(name="bad", input_file=part_p, render_command=("cmd", "%i", "%s")),
                    )
                    with self.assertRaises(RenderError) as cm:
                        resolve_render_input_file(unvalidated_engine, abs_p)
                    self.assertIn("must be a relative or valid absolute path", str(cm.exception))

                    with self.assertRaises(ConfigError):
                        SecretsConfig(secrets_file=part_p)
                    with self.assertRaises(ConfigError):
                        SecretsConfig(key_file=part_p)
                    with self.assertRaises(ConfigError):
                        parse_optional_config_path(part_p.as_posix(), "field", base_dir=abs_p)
                    with self.assertRaises(ConfigError) as cm_base:
                        resolve_path_within_base_dir(part_p, abs_p, "field")
                    self.assertIn("field must be an absolute Path or relative path", str(cm_base.exception))
                    with self.assertRaises(ConfigError):
                        WorkspaceConfig(drift_root=part_p)

                    from drift.utils.env_utils import EnvImpact

                    bad_digest_ctx = DigestionContext(
                        drift_root=abs_p,
                        package_name="pkg",
                        package_render_dir=part_p,
                        lockfile=RenderLockfile(),
                        bucket=RenderBucket.PAYLOAD,
                        cache=RenderCache(),
                        env_impact=EnvImpact(),
                    )
                    with self.assertRaises(ValueError) as cm_dig:
                        _ = bad_digest_ctx.absolute_package_render_dir
                    self.assertIn("must be a relative or valid absolute path", str(cm_dig.exception))

    def test_package_section_auto_rollback_parsing_and_validation(self) -> None:
        ws = WorkspaceConfig(Path("/tmp").resolve())
        # 1. Default is False
        default_pkg = PackageSectionConfig.from_dict({}, package_name="pkg_default", workspace_config=ws)
        self.assertFalse(default_pkg.auto_rollback)

        # 2. Explicit True / False and string booleans
        pkg_true = PackageSectionConfig.from_dict({"auto_rollback": True}, package_name="pkg_true", workspace_config=ws)
        self.assertTrue(pkg_true.auto_rollback)
        pkg_str_true = PackageSectionConfig.from_dict({"auto_rollback": "true"}, package_name="pkg_str_true", workspace_config=ws)
        self.assertTrue(pkg_str_true.auto_rollback)
        pkg_false = PackageSectionConfig.from_dict({"auto_rollback": False}, package_name="pkg_false", workspace_config=ws)
        self.assertFalse(pkg_false.auto_rollback)

        # 3. Invalid values rejected
        for invalid_val in ("invalid", "auto", 123, ["true"]):
            with self.subTest(invalid_val=invalid_val):
                with self.assertRaises(ConfigError):
                    PackageSectionConfig.from_dict({"auto_rollback": invalid_val}, package_name="pkg_bad", workspace_config=ws)

        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="pkg_bad", auto_rollback="not_a_bool").validate()  # type: ignore[arg-type]

    def test_settings_config_rollback_policy_parsing_and_validation(self) -> None:
        from drift.core.constants import RollbackPolicy
        from drift.models.install_models import InstallOptions

        # 1. Default SettingsConfig.rollback is AUTO
        default_settings = SettingsConfig.from_dict({})
        self.assertEqual(default_settings.rollback, RollbackPolicy.AUTO)

        # 2. All canonical values, aliases, case variations, and booleans
        cases = [
            ("auto", RollbackPolicy.AUTO),
            ("AUTO", RollbackPolicy.AUTO),
            ("  Auto ", RollbackPolicy.AUTO),
            ("always", RollbackPolicy.ALWAYS),
            ("yes", RollbackPolicy.ALWAYS),
            ("YES", RollbackPolicy.ALWAYS),
            (True, RollbackPolicy.ALWAYS),
            ("never", RollbackPolicy.NEVER),
            ("no", RollbackPolicy.NEVER),
            ("NO", RollbackPolicy.NEVER),
            (False, RollbackPolicy.NEVER),
            (None, RollbackPolicy.AUTO),
            (RollbackPolicy.ALWAYS, RollbackPolicy.ALWAYS),
        ]
        for raw_val, expected in cases:
            with self.subTest(raw_val=raw_val):
                self.assertEqual(RollbackPolicy.from_val(raw_val), expected)
                if raw_val is not None:
                    cfg = SettingsConfig.from_dict({"rollback": raw_val})
                    self.assertEqual(cfg.rollback, expected)

        # 3. Invalid values raise ValueError in from_val and ConfigError in SettingsConfig
        for bad_val in ("invalid", "sometimes", 1, 0, ["auto"]):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(ValueError):
                    RollbackPolicy.from_val(bad_val)  # type: ignore[arg-type]
                with self.assertRaises(ConfigError):
                    SettingsConfig.from_dict({"rollback": bad_val})

        with self.assertRaises(ConfigError):
            SettingsConfig(rollback="not_a_valid_policy").validate()  # type: ignore[arg-type]

        # 4. InstallOptions.resolve_rollback_policy precedence ladder
        ws_always = WorkspaceConfig(
            drift_root=Path("/test").resolve(),
            settings=SettingsConfig(rollback=RollbackPolicy.ALWAYS),
        )
        # Falls back to workspace setting when CLI option is None
        self.assertEqual(InstallOptions(rollback=None).resolve_rollback_policy(ws_always.settings), RollbackPolicy.ALWAYS)
        self.assertEqual(InstallOptions(rollback=None).resolve_rollback_policy(None), RollbackPolicy.AUTO)
        # CLI option overrides workspace setting
        self.assertEqual(
            InstallOptions(rollback=RollbackPolicy.NEVER).resolve_rollback_policy(ws_always.settings),
            RollbackPolicy.NEVER,
        )
        with self.assertRaises(ConfigError):
            InstallOptions(rollback="no")  # type: ignore[arg-type]

        # Explicit HookExecFlags(dry_run=True) is preserved when *Options.dry_run is False across all Options classes
        from drift.hooks.lifecycle_hooks import HookExecFlags
        from drift.models import AdoptOptions, DeployOptions, RenderOptions, StageOptions, UninstallOptions
        for opts_obj in (
            InstallOptions(dry_run=False, flags=HookExecFlags(dry_run=True)),
            UninstallOptions(dry_run=False, flags=HookExecFlags(dry_run=True)),
            StageOptions(dry_run=False, flags=HookExecFlags(dry_run=True)),
            AdoptOptions(dry_run=False, flags=HookExecFlags(dry_run=True)),
            RenderOptions(dry_run=False, flags=HookExecFlags(dry_run=True)),
            DeployOptions(dry_run=False, flags=HookExecFlags(dry_run=True)),
        ):
            with self.subTest(opts_cls=type(opts_obj).__name__):
                self.assertTrue(opts_obj.get_hook_flags().dry_run)


class TestSecretsConfig(unittest.TestCase):
    """Unit tests for SecretsConfig, parse_decrypt_command, and [secrets] validation."""

    def test_secrets_config_defaults_and_parsing(self) -> None:
        from drift.config.secrets_config import SecretsConfig, parse_decrypt_command

        # 1. Default and empty [secrets] section (None, {}, or blank fields)
        default_cfg = SecretsConfig()
        self.assertEqual(default_cfg.decrypt_command, ())
        self.assertIsNone(default_cfg.secrets_file)
        self.assertIsNone(default_cfg.key_file)
        self.assertFalse(default_cfg.requires_secrets_file)
        self.assertFalse(default_cfg.requires_key_file)
        default_cfg.validate()
        self.assertEqual(SecretsConfig.from_dict(None), default_cfg)
        self.assertEqual(SecretsConfig.from_dict({}), default_cfg)
        self.assertEqual(
            SecretsConfig.from_dict({"decrypt_command": "  ", "secrets_file": "", "key_file": "   "}),
            default_cfg,
        )
        for bad_secrets in (
            {"secrets_file": "."},
            {"key_file": "."},
            {"key_file": Path(".")},
        ):
            with self.subTest(bad_secrets=bad_secrets):
                with self.assertRaises(ConfigError):
                    SecretsConfig.from_dict(bad_secrets)
        with self.assertRaises(ConfigError):
            SecretsConfig(secrets_file=Path("."))
        with self.assertRaises(ConfigError):
            SecretsConfig(key_file=Path("."))

        # 2. String and list decrypt_command parsing
        self.assertEqual(parse_decrypt_command(None), [])
        self.assertEqual(parse_decrypt_command("   "), [])
        self.assertEqual(
            parse_decrypt_command("age --decrypt -i %i %s"),
            ["age", "--decrypt", "-i", "%i", "%s"],
        )
        self.assertEqual(
            parse_decrypt_command(["sops", "-d", "%s"]),
            ["sops", "-d", "%s"],
        )

        # 3. SecretsConfig.from_dict with placeholders and path resolution
        cfg = SecretsConfig.from_dict({
            "decrypt_command": "age --decrypt -i %i %s",
            "secrets_file": "secrets.env.age",
            "key_file": "~/keys/age.key",
        })
        self.assertTrue(cfg.requires_secrets_file)
        self.assertTrue(cfg.requires_key_file)
        self.assertEqual(cfg.secrets_file, Path("secrets.env.age"))
        self.assertEqual(cfg.key_file, Path("~/keys/age.key").expanduser())

        drift_root = Path("/tmp/test_drift_ws").resolve()
        self.assertEqual(
            cfg.resolve_secrets_file(drift_root),
            drift_root / "config" / "secrets.env.age",
        )
        self.assertEqual(
            cfg.resolve_key_file(drift_root),
            Path("~/keys/age.key").expanduser(),
        )

    def test_secrets_config_validation_errors(self) -> None:
        from drift.config.secrets_config import SecretsConfig, fetch_workspace_secrets

        # 1. Missing secrets_file when %s is used
        with self.assertRaises(ConfigError) as ctx_s:
            SecretsConfig.from_dict({"decrypt_command": "sops -d %s"})
        self.assertIn("secrets_file must be specified", str(ctx_s.exception))

        # 2. Missing key_file when %i is used
        with self.assertRaises(ConfigError) as ctx_i:
            SecretsConfig.from_dict({
                "decrypt_command": "age -d -i %i %s",
                "secrets_file": "secrets.env.age",
            })
        self.assertIn("key_file must be specified", str(ctx_i.exception))

        # 3. Unknown key in [secrets]
        with self.assertRaises(ConfigError) as ctx_unk:
            SecretsConfig.from_dict({"unknown_option": "val"})
        self.assertIn("Unknown option under [secrets]", str(ctx_unk.exception))

        # 4. Non-dict [secrets] (including empty non-dict like [] or "")
        for non_dict in ("not_a_table", [], ""):
            with self.assertRaises(ConfigError):
                SecretsConfig.from_dict(non_dict)

        # 5. Invalid types for fields
        with self.assertRaises(ConfigError):
            SecretsConfig.from_dict({"decrypt_command": 123})
        with self.assertRaises(ConfigError):
            SecretsConfig.from_dict({"decrypt_command": ["valid", ""]})
        with self.assertRaises(ConfigError):
            SecretsConfig.from_dict({"decrypt_command": "unclosed 'quote"})
        with self.assertRaises(ConfigError):
            SecretsConfig.from_dict({"secrets_file": 123})
        with self.assertRaises(ConfigError):
            SecretsConfig.from_dict({"key_file": 123})

        # Multi-error aggregation across SecretsConfig.validate()
        with self.assertRaises(ConfigError) as cm_multi:
            SecretsConfig(decrypt_command=("%i", "%s"), secrets_file=None, key_file=None)
        self.assertIn("secrets_file must be specified", str(cm_multi.exception))
        self.assertIn("key_file must be specified", str(cm_multi.exception))

        # 6. Strict Optional[SecretsConfig] type check on fetch_workspace_secrets and WorkspaceConfig
        with self.assertRaises(ConfigError):
            fetch_workspace_secrets(Path("/tmp").resolve(), {"secrets_file": "a.env"})  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=Path("/tmp").resolve(), secrets={"secrets_file": "a.env"})  # type: ignore[arg-type]

    def test_parse_config_path_and_optional_config_path_helpers(self) -> None:
        from drift.utils.config_utils import (
            parse_command_tokens,
            parse_config_path,
            parse_optional_config_path,
        )

        # 1. parse_config_path with defaults, expansion, empty/dot guards, and errors
        self.assertEqual(parse_config_path(None, "src_dir", default=Path("src")), Path("src"))
        self.assertEqual(parse_config_path("  custom/dir  ", "src_dir"), Path("custom/dir"))
        self.assertEqual(
            parse_config_path("~/my_dir", "target_dir", expand=True),
            Path("~/my_dir").expanduser(),
        )
        self.assertEqual(parse_config_path(".", "source_directory", allow_dot=True), Path("."))
        self.assertEqual(parse_config_path(Path("."), "source_directory", allow_dot=True), Path("."))
        for bad_val in (None, 123, "", "   ", ".", " . ", Path(".")):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(ConfigError):
                    parse_config_path(bad_val, "required_path")
        # Even with allow_dot=True, empty strings are rejected
        with self.assertRaises(ConfigError):
            parse_config_path("", "source_directory", allow_dot=True)
        with patch.dict(os.environ, {"DRIFT_EMPTY_PATH_VAR": ""}):
            with self.assertRaises(ConfigError):
                parse_config_path("$DRIFT_EMPTY_PATH_VAR", "target_dir", expand=True, allow_dot=False)

        # 2. parse_optional_config_path with empty_as_none, allow_dot, expansion, and base_dir containment
        self.assertIsNone(parse_optional_config_path(None, "opt_path"))
        self.assertIsNone(parse_optional_config_path("", "opt_path", empty_as_none=True))
        self.assertIsNone(parse_optional_config_path("   ", "opt_path", empty_as_none=True))
        self.assertEqual(parse_optional_config_path(".", "opt_path", allow_dot=True), Path("."))
        for bad_opt in ("", "   ", ".", Path(".")):
            with self.subTest(bad_opt=bad_opt):
                with self.assertRaises(ConfigError):
                    parse_optional_config_path(bad_opt, "opt_path")
        # empty_as_none=True still rejects literal "." and Path(".")
        for bad_dot in (".", "  .  ", Path(".")):
            with self.subTest(bad_dot=bad_dot):
                with self.assertRaises(ConfigError):
                    parse_optional_config_path(bad_dot, "opt_path", empty_as_none=True)

        base = Path("/tmp/drift_base_test").resolve()
        self.assertEqual(
            parse_optional_config_path(
                "sub/file.txt",
                "input_file",
                base_dir=base,
                must_be_inside_base=True,
            ),
            (base / "sub/file.txt").resolve(),
        )
        with self.assertRaises(ConfigError):
            parse_optional_config_path(
                "../outside.txt",
                "input_file",
                base_dir=base,
                must_be_inside_base=True,
            )
        with self.assertRaises(ConfigError):
            parse_optional_config_path(
                ".",
                "input_file",
                base_dir=base,
                must_be_inside_base=True,
            )

        # 3. parse_command_tokens
        self.assertEqual(parse_command_tokens("cmd -a 'hello world'"), ["cmd", "-a", "hello world"])
        self.assertEqual(parse_command_tokens(("a", "b")), ["a", "b"])


class TestHooksShlexTierAndCustomArchitecture(unittest.TestCase):
    """Comprehensive unit tests for shlex hook parsing, HookCommandKind, HookSpec, unified [hooks] sub-tables, [hooks.custom], and preflight_check."""

    def test_parse_hook_command_kinds_and_shlex_args(self) -> None:
        base_dir = Path("/workspace/src/my_pkg").resolve()
        render_dir = Path("/workspace/render/my_pkg").resolve()
        install_dir = Path("/workspace/install/my_pkg").resolve()
        target_dir = Path("/home/test_user").resolve()
        ctx = PackageContext(
            package_name="my_pkg",
            source_dir=base_dir,
            render_dir=render_dir,
            install_dir=install_dir,
            target_dir=target_dir,
            drift_root=Path("/workspace").resolve(),
            render_engines=RenderEngineRegistry(),
        )

        # 1. INTERNAL_SCRIPT with flags and quoted arguments
        cmd_int = PackageHooks.from_dict(
            {"post_install": 'drift_hooks/sub/setup.sh --mode "fast build" -v'},
            ctx=ctx,
            tier=PackageTier.INSTALL,
        ).specs["post_install"].commands[0]
        self.assertEqual(cmd_int.kind, HookCommandKind.INTERNAL_SCRIPT)
        self.assertTrue(cmd_int.is_internal)
        self.assertEqual(cmd_int.args, ("--mode", "fast build", "-v"))
        self.assertEqual(cmd_int.internal_script_relpath, Path("sub/setup.sh"))
        self.assertIsNone(cmd_int.external_path)
        self.assertIsNone(cmd_int.binary_name)
        self.assertEqual(cmd_int.source_path, base_dir / "drift_hooks/sub/setup.sh")
        self.assertEqual(cmd_int.render_path, render_dir / ".drift/hooks/sub/setup.sh")
        self.assertEqual(cmd_int.install_path, install_dir / ".drift/hooks/sub/setup.sh")
        self.assertEqual(cmd_int.script_path, install_dir / ".drift/hooks/sub/setup.sh")
        self.assertEqual(cmd_int.cwd, install_dir / ".drift/hooks/sub")

        # Rebinding tier via for_tier
        cmd_int_src = cmd_int.for_tier(PackageTier.SOURCE)
        self.assertEqual(cmd_int_src.tier, PackageTier.SOURCE)
        self.assertEqual(cmd_int_src.script_path, base_dir / "drift_hooks/sub/setup.sh")
        self.assertEqual(cmd_int_src.cwd, base_dir / "drift_hooks/sub")

        # 2. EXTERNAL_SCRIPT with arguments
        ext_bin = Path("/usr/local/bin/custom-tool").resolve()
        cmd_ext = PackageHooks.from_dict(
            {"post_install": f"{ext_bin.as_posix()} --reload --port 8080"},
            ctx=ctx,
            tier=PackageTier.INSTALL,
        ).specs["post_install"].commands[0]
        self.assertEqual(cmd_ext.kind, HookCommandKind.EXTERNAL_SCRIPT)
        self.assertFalse(cmd_ext.is_internal)
        self.assertEqual(cmd_ext.args, ("--reload", "--port", "8080"))
        self.assertEqual(cmd_ext.external_path, ext_bin)
        self.assertIsNone(cmd_ext.internal_script_relpath)
        self.assertIsNone(cmd_ext.binary_name)
        self.assertEqual(cmd_ext.source_path, ext_bin)
        self.assertEqual(cmd_ext.render_path, ext_bin)
        self.assertEqual(cmd_ext.install_path, ext_bin)
        self.assertEqual(cmd_ext.script_path, ext_bin)
        self.assertEqual(cmd_ext.cwd, install_dir)

        # 3. SYSTEM_BINARY returns None for source_path / render_path / install_path / script_path
        cmd_bin = PackageHooks.from_dict(
            {"post_install": "systemctl --user daemon-reload"},
            ctx=ctx,
            tier=PackageTier.INSTALL,
        ).specs["post_install"].commands[0]
        self.assertEqual(cmd_bin.kind, HookCommandKind.SYSTEM_BINARY)
        self.assertFalse(cmd_bin.is_internal)
        self.assertEqual(cmd_bin.binary_name, "systemctl")
        self.assertIsNone(cmd_bin.internal_script_relpath)
        self.assertIsNone(cmd_bin.external_path)
        self.assertEqual(cmd_bin.args, ("--user", "daemon-reload"))
        self.assertIsNone(cmd_bin.source_path)
        self.assertIsNone(cmd_bin.render_path)
        self.assertIsNone(cmd_bin.install_path)
        self.assertIsNone(cmd_bin.script_path)
        self.assertEqual(cmd_bin.cwd, install_dir)
        self.assertEqual(cmd_bin.display_command, "systemctl --user daemon-reload")

        # 4. Unclosed quote raises ConfigError
        with self.assertRaises(ConfigError) as cm:
            PackageHooks.from_dict({"post_install": "drift_hooks/a.sh 'unclosed"}, ctx=ctx, tier=PackageTier.SOURCE)
        self.assertIn("Invalid command syntax", str(cm.exception))

        # 5. Directory tokens ('~', '.', '..') raise ConfigError
        for dir_tok in ("~", ".", ".."):
            with self.subTest(dir_tok=dir_tok):
                with self.assertRaises(ConfigError) as cm:
                    PackageHooks.from_dict({"post_install": f"{dir_tok} --arg"}, ctx=ctx, tier=PackageTier.SOURCE)
                self.assertIn("hook command cannot be a directory", str(cm.exception))

    def test_hooks_unified_subtables_custom_tiers_and_policy_inheritance(self) -> None:
        ws = WorkspaceConfig(Path("/workspace").resolve())
        data = {
            "package": {"name": "my_pkg"},
            "hooks": {
                "timeout": 45,
                "failure_is_fatal": False,
                "preflight_check": False,
                "post_install": {
                    "command": [
                        "drift_hooks/step1.sh --init",
                        "drift_hooks/step2.sh --finalize",
                    ],
                    "timeout": 180,
                    "failure_is_fatal": True,
                    "preflight_check": True,
                },
                "custom": {
                    "reload": {
                        "command": "systemctl --user reload my_pkg",
                        "timeout": 15,
                        "preflight_check": True,
                        "tier": "source",
                    },
                    "clean_cache": [
                        "drift_hooks/clean.sh --all",
                        "echo done",
                    ],
                },
                "windows": {
                    "custom": {
                        "reload": "powershell.exe -Command Restart-Service my_pkg",
                    },
                },
            },
        }
        with patch("sys.platform", "linux"):
            cfg = PackageConfig.from_dict(data, package_name="my_pkg", workspace_config=ws, tier=PackageTier.INSTALL)
            post_spec = cfg.hooks.post_install
            assert post_spec is not None
            self.assertEqual(len(post_spec.commands), 2)
            self.assertEqual(post_spec.timeout, 180)
            self.assertTrue(post_spec.is_fatal)
            self.assertTrue(post_spec.preflight_check)
            self.assertFalse(post_spec.is_custom)
            self.assertEqual(post_spec.default_tier, PackageTier.INSTALL)

            reload_spec = cfg.hooks.get("reload")
            assert reload_spec is not None
            self.assertTrue(reload_spec.is_custom)
            self.assertEqual(reload_spec.timeout, 15)
            self.assertFalse(reload_spec.is_fatal)
            self.assertTrue(reload_spec.preflight_check)
            self.assertEqual(reload_spec.default_tier, PackageTier.SOURCE)
            self.assertEqual(reload_spec.commands[0].binary_name, "systemctl")

            clean_spec = cfg.hooks.get("clean_cache")
            assert clean_spec is not None
            self.assertTrue(clean_spec.is_custom)
            self.assertEqual(clean_spec.timeout, 45)
            self.assertFalse(clean_spec.preflight_check)
            self.assertEqual(clean_spec.default_tier, PackageTier.INSTALL)
            self.assertEqual(len(clean_spec.commands), 2)

            self.assertEqual(set(cfg.hooks.lifecycle_specs.keys()), {"post_install"})
            self.assertEqual(set(cfg.hooks.custom_specs.keys()), {"reload", "clean_cache"})
            self.assertEqual(len(cfg.hooks.internal_commands), 3)

        # Windows shorthand override for [hooks.windows.custom.reload] inherits reload's timeout, preflight_check, and tier!
        with patch("sys.platform", "win32"):
            cfg_win = PackageConfig.from_dict(data, package_name="my_pkg", workspace_config=ws, tier=PackageTier.INSTALL)
            reload_win = cfg_win.hooks.get("reload")
            assert reload_win is not None
            self.assertEqual(reload_win.commands[0].binary_name, "powershell.exe")
            self.assertEqual(reload_win.timeout, 15.0)
            self.assertTrue(reload_win.preflight_check)
            self.assertEqual(reload_win.default_tier, PackageTier.SOURCE)

        # Legacy [hooks.timeout] sub-tables and list-selector policies are rejected cleanly
        for legacy_hooks in (
            {"post_install": "drift_hooks/step1.sh", "timeout": {"DEFAULT": 30}},
            {"post_install": "drift_hooks/step1.sh", "timeout": {"post_install": 30}},
            {"post_install": "drift_hooks/step1.sh", "failure_is_fatal": ["post_install"]},
            {"post_install": "drift_hooks/step1.sh", "preflight_check": ["post_install"]},
        ):
            with self.subTest(legacy_hooks=legacy_hooks):
                with self.assertRaises(ConfigError):
                    PackageConfig.from_dict({"package": {"name": "my_pkg"}, "hooks": legacy_hooks}, package_name="my_pkg", workspace_config=ws)

        # Sub-table structural rules: command vs commands mutual exclusivity, preflight_check vs preflight_checks,
        # tier forbidden on lifecycle hooks, failure_is_fatal forbidden on non-installation & custom hooks
        for bad_hook_cfg in (
            {"post_install": {"command": "a.sh", "commands": ["b.sh"]}},
            {"post_install": {"timeout": 10}},  # missing command/commands on base hook sub-table
            {"post_install": {"command": "a.sh", "preflight_check": True, "preflight_checks": False}},
            {"preflight_check": True, "preflight_checks": False, "post_install": "a.sh"},
            {"post_install": {"command": "a.sh", "tier": "install"}},
            {"prepare_source": {"command": "a.sh", "failure_is_fatal": True}},
            {"probe": {"command": "a.sh", "failure_is_fatal": False}},
            {"post_render": {"command": "a.sh", "failure_is_fatal": True}},
            {"pre_uninstall": {"command": "a.sh", "failure_is_fatal": True}},
            {"post_uninstall": {"command": "a.sh", "failure_is_fatal": True}},
            {"health": {"command": "a.sh", "failure_is_fatal": True}},
            {"custom": {"build": {"command": "a.sh", "failure_is_fatal": True}}},
            {"custom": {"build": {"command": "a.sh", "tier": "bogus_tier"}}},
            {"custom": {"build": {"command": "a.sh", "tier": 123}}},
            {"post_install": {"command": "a.sh", "preflight_check": 1}},
            {"post_install": {"command": "a.sh", "failure_is_fatal": 0}},
        ):
            with self.subTest(bad_hook_cfg=bad_hook_cfg):
                with self.assertRaises(ConfigError):
                    PackageConfig.from_dict({"package": {"name": "my_pkg"}, "hooks": bad_hook_cfg}, package_name="my_pkg", workspace_config=ws)

        # Reserved lifecycle names AND canonical option keys directly under [hooks.custom] are rejected
        for reserved_custom_key in ("post_install", "prepare_source", "tier", "timeout", "command", "preflight_check", "failure_is_fatal"):
            with self.subTest(reserved_custom_key=reserved_custom_key):
                with self.assertRaises(ConfigError) as cm_res:
                    PackageConfig.from_dict(
                        {"package": {"name": "my_pkg"}, "hooks": {"custom": {reserved_custom_key: "drift_hooks/step1.sh"}}},
                        package_name="my_pkg",
                        workspace_config=ws,
                    )
                self.assertIn("conflicts with reserved hook option", str(cm_res.exception))

        # Friendly 1-based command numbering and multi-error collection in hook command lists
        bad_list_cmd = {
            "package": {"name": "my_pkg"},
            "hooks": {
                "post_install": ["drift_hooks/step1.sh", "   ", 999],
            },
        }
        with self.assertRaises(ConfigError) as cm_cmd:
            PackageConfig.from_dict(bad_list_cmd, package_name="my_pkg", workspace_config=ws)
        self.assertIn("Command #2 in hook 'post_install'", str(cm_cmd.exception))
        self.assertIn("Command #3 in hook 'post_install'", str(cm_cmd.exception))
        self.assertIn("'   '", str(cm_cmd.exception))

    def test_preflight_check_payload_delivered_external_path_and_system_binary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            src_pkg = root / "src" / "my_pkg"
            src_pkg.mkdir(parents=True)
            target_dir = root / "target_home"
            target_dir.mkdir(parents=True)

            # Package delivers ~/.local/bin/my_delivered_tool via dot-local/bin/my_delivered_tool
            delivered_src = src_pkg / "dot-local" / "bin" / "my_delivered_tool"
            delivered_src.parent.mkdir(parents=True)
            delivered_src.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")

            delivered_target_path = target_dir / ".local" / "bin" / "my_delivered_tool"
            missing_ext_path = target_dir / ".local" / "bin" / "not_in_payload"

            ws = WorkspaceConfig(
                drift_root=root,
                workspace=WorkspaceSectionConfig(default_target_directory=target_dir),
            )

            # 1. Payload-delivered external path in post_install passes pre-flight when will_install_payload=True,
            #    and fails when will_install_payload=False (e.g. enable_install=False or standalone trigger)
            cfg_ok = PackageConfig.from_dict(
                {
                    "package": {"name": "my_pkg"},
                    "hooks": {
                        "post_install": f"{delivered_target_path.as_posix()} --init",
                    },
                },
                package_name="my_pkg",
                workspace_config=ws,
                tier=PackageTier.SOURCE,
            )
            self.assertEqual(cfg_ok.hooks.check_missing_hooks(will_install_payload=True), [])
            self.assertEqual(len(cfg_ok.hooks.check_missing_hooks(will_install_payload=False)), 1)

            # 2. Same path in pre_install (before payload delivery) fails pre-flight even with will_install_payload=True
            cfg_pre = PackageConfig.from_dict(
                {
                    "package": {"name": "my_pkg"},
                    "hooks": {
                        "pre_install": f"{delivered_target_path.as_posix()} --init",
                    },
                },
                package_name="my_pkg",
                workspace_config=ws,
                tier=PackageTier.SOURCE,
            )
            self.assertEqual(len(cfg_pre.hooks.check_missing_hooks(will_install_payload=True)), 1)

            # 3. Missing external path & missing system binary fail when preflight_check=True, pass when preflight_check=False
            cfg_missing_bin = PackageConfig.from_dict(
                {
                    "package": {"name": "my_pkg"},
                    "hooks": {
                        "post_install": [
                            missing_ext_path.as_posix(),
                            "nonexistent_binary_xyz_987 --version",
                        ],
                        "preflight_check": True,
                    },
                },
                package_name="my_pkg",
                workspace_config=ws,
                tier=PackageTier.SOURCE,
            )
            failures = cfg_missing_bin.hooks.check_missing_hooks()
            self.assertEqual(len(failures), 2)

            cfg_opt_out = PackageConfig.from_dict(
                {
                    "package": {"name": "my_pkg"},
                    "hooks": {
                        "post_install": [
                            missing_ext_path.as_posix(),
                            "nonexistent_binary_xyz_987 --version",
                        ],
                        "preflight_check": False,
                    },
                },
                package_name="my_pkg",
                workspace_config=ws,
                tier=PackageTier.SOURCE,
            )
            self.assertEqual(cfg_opt_out.hooks.check_missing_hooks(), [])

    def test_package_context_validation_and_posix_vs_windows_hook_tokenization(self) -> None:
        """Verifies PackageContext.source_payload_subdir validation, hooks_dir(), and table-driven use_posix tokenization."""
        ws = WorkspaceConfig(Path("/workspace").resolve())

        # 1. PackageContext validates source_payload_subdir is strictly relative and inside source_dir
        ctx_valid = PackageContext.create(
            package_name="my_pkg",
            workspace_config=ws,
            source_payload_subdir=Path("dotfiles/sub"),
        )
        self.assertEqual(ctx_valid.source_payload_dir, ws.source_path / "my_pkg" / "dotfiles/sub")
        self.assertEqual(ctx_valid.hooks_dir(PackageTier.SOURCE), ws.source_path / "my_pkg" / "drift_hooks")
        self.assertEqual(ctx_valid.hooks_dir(PackageTier.RENDER), ws.render_path / "my_pkg" / ".drift/hooks")
        self.assertEqual(ctx_valid.hooks_dir(PackageTier.INSTALL), ws.install_path / "my_pkg" / ".drift/hooks")

        with self.assertRaises(ConfigError) as cm_abs:
            PackageContext.create(
                package_name="my_pkg",
                workspace_config=ws,
                source_payload_subdir=Path("/etc/shadow"),
            )
        self.assertIn("must be a relative path", str(cm_abs.exception))

        with self.assertRaises(ConfigError) as cm_esc:
            PackageContext.create(
                package_name="my_pkg",
                workspace_config=ws,
                source_payload_subdir=Path("../outside"),
            )
        self.assertIn("escapes package source_dir", str(cm_esc.exception))

        # 2. [hooks] uses posix=True on both Linux and Windows (preserving inline quotes & escaped quotes)
        #    while [hooks.windows] uses posix=False (preserving Windows backslashes while stripping outer quotes)
        hook_data = {
            "pre_install": 'drift_hooks/setup.sh --option="hello world" --msg "say \\"hi\\""',
            "post_install": 'drift_hooks/posix_post.sh --flag="a b"',
            "windows": {
                "post_install": r'drift_hooks\win_post.ps1 --dir "C:\Program Files\My App"',
                "custom": {
                    "win_task": r'powershell.exe -File C:\Tools\task.ps1 "arg with space"',
                },
            },
            "custom": {
                "shared_task": 'python3 -c "print(\\"cross_platform\\")" --opt="x y"',
                "win_task": "drift_hooks/posix_task.sh",
            },
        }
        with patch("sys.platform", "win32"):
            hooks_win = make_package_hooks(
                hook_data,
                package_name="my_pkg",
                workspace_config=ws,
                tier=PackageTier.INSTALL,
            )
            # Base [hooks] entry not overridden in [hooks.windows] uses posix=True even on Windows!
            assert hooks_win.pre_install is not None
            pre_cmd = hooks_win.pre_install.commands[0]
            self.assertEqual(pre_cmd.internal_script_relpath, Path("setup.sh"))
            self.assertEqual(pre_cmd.args, ("--option=hello world", "--msg", 'say "hi"'))

            # [hooks.windows] entry uses posix=False, preserving backslashes and stripping outer quotes
            assert hooks_win.post_install is not None
            post_cmd = hooks_win.post_install.commands[0]
            self.assertEqual(post_cmd.internal_script_relpath, Path("win_post.ps1"))
            self.assertEqual(post_cmd.args, ("--dir", r"C:\Program Files\My App"))

            # Base [hooks.custom] entry not overridden in [hooks.windows.custom] uses posix=True
            shared_spec = hooks_win.get("shared_task")
            assert shared_spec is not None
            self.assertEqual(shared_spec.commands[0].binary_name, "python3")
            self.assertEqual(shared_spec.commands[0].args, ("-c", 'print("cross_platform")', "--opt=x y"))

            # [hooks.windows.custom] entry uses posix=False, preserving Windows path backslashes
            win_task_spec = hooks_win.get("win_task")
            assert win_task_spec is not None
            self.assertEqual(win_task_spec.commands[0].binary_name, "powershell.exe")
            self.assertEqual(win_task_spec.commands[0].args, ("-File", r"C:\Tools\task.ps1", "arg with space"))


    def test_package_hooks_from_dict_spec_compilation(self) -> None:
        """Verifies PackageHooks.from_dict compiles single/list commands, disabled sentinels, custom hooks, and tiers."""
        ws = WorkspaceConfig(Path("/workspace").resolve())
        ctx = PackageContext.create(package_name="my_pkg", workspace_config=ws)

        # 1. Single string -> one command, int timeout normalized to float, lifecycle (not custom)
        spec = PackageHooks.from_dict(
            {"post_install": {"command": "drift_hooks/a.sh --x", "timeout": 30, "failure_is_fatal": True}},
            ctx=ctx,
            tier=PackageTier.INSTALL,
        ).post_install
        assert spec is not None
        self.assertEqual(len(spec.commands), 1)
        self.assertIsInstance(spec.timeout, float)
        self.assertEqual(spec.timeout, 30.0)
        self.assertTrue(spec.is_fatal)
        self.assertTrue(spec.preflight_check)
        self.assertFalse(spec.is_custom)
        self.assertEqual(spec.tier, PackageTier.INSTALL)
        self.assertTrue(all(cmd.tier == PackageTier.INSTALL for cmd in spec.commands))

        # 2. List -> multiple commands; custom table -> is_custom with unlimited (None) default timeout
        spec_list = PackageHooks.from_dict(
            {"custom": {"reload": ["drift_hooks/a.sh", "echo done"]}},
            ctx=ctx,
            tier=PackageTier.SOURCE,
        ).get("reload")
        assert spec_list is not None
        self.assertEqual(len(spec_list.commands), 2)
        self.assertTrue(spec_list.is_custom)
        self.assertIsNone(spec_list.timeout)

        # 3. Unset / disabled / empty list -> omitted from compiled specs
        for raw in (None, "", "  ", "disable", "DISABLED", []):
            with self.subTest(raw=raw):
                self.assertIsNone(
                    PackageHooks.from_dict({"post_install": raw}, ctx=ctx, tier=PackageTier.SOURCE).post_install
                )

        # 4. Invalid raw values raise ConfigError with 1-based command numbering
        with self.assertRaises(ConfigError) as cm:
            PackageHooks.from_dict({"post_install": ["drift_hooks/a.sh", 123]}, ctx=ctx, tier=PackageTier.SOURCE)
        self.assertIn("Command #2 in hook 'post_install'", str(cm.exception))
        with self.assertRaises(ConfigError):
            PackageHooks.from_dict({"post_install": 123}, ctx=ctx, tier=PackageTier.SOURCE)

        # 5. post_render stays faithful to the requested tier (rebinding to RENDER happens at trigger time)
        pr_spec = PackageHooks.from_dict(
            {"post_render": "drift_hooks/pr.sh"},
            ctx=ctx,
            tier=PackageTier.SOURCE,
        ).post_render
        assert pr_spec is not None
        self.assertEqual(pr_spec.tier, PackageTier.SOURCE)
        hooks = make_package_hooks({"post_render": "drift_hooks/pr.sh"}, package_name="my_pkg", workspace_config=ws)
        assert hooks.post_render is not None
        self.assertEqual(hooks.post_render.tier, hooks.tier)

    def test_hooks_lifecycle_value_validation_is_eager(self) -> None:
        """Regression: lifecycle hook values in [hooks] and [hooks.<win>] are validated on every platform."""
        ws = WorkspaceConfig(Path("/workspace").resolve())
        bad_values = (["drift_hooks/a.sh", 123], ["drift_hooks/a.sh", "   "], ["disabled"], 42, {"x": 1})
        for platform in ("linux", "win32"):
            for bad in bad_values:
                with self.subTest(platform=platform, bad=bad, table="root"):
                    with patch("sys.platform", platform), self.assertRaises(ConfigError):
                        make_package_hooks({"post_install": bad}, package_name="p", workspace_config=ws)
                with self.subTest(platform=platform, bad=bad, table="windows"):
                    with patch("sys.platform", platform), self.assertRaises(ConfigError):
                        make_package_hooks({"windows": {"post_install": bad}}, package_name="p", workspace_config=ws)

    def test_hooks_float_timeout_parsing(self) -> None:
        """Verifies timeouts parse positive finite floats, support disabling via false/-1/'false'/'none'/'disable', and preserve 3-state inheritance."""
        ws = WorkspaceConfig(Path("/workspace").resolve())
        for raw, expected in ((45, 45.0), (1.5, 1.5), ("2.5", 2.5), (" 60 ", 60.0), ("1e1", 10.0)):
            with self.subTest(raw=raw):
                hooks = make_package_hooks(
                    {"post_install": "drift_hooks/a.sh", "timeout": raw}, package_name="p", workspace_config=ws
                )
                assert hooks.post_install is not None
                self.assertIsInstance(hooks.post_install.timeout, float)
                self.assertEqual(hooks.post_install.timeout, expected)

        # Turning off timeout via False, -1, and allowed strings ('false', 'none', 'disable')
        for disable_val in (False, -1, -1.0, "false", "FALSE", "none", "None", "disable", "DISABLE", "-1"):
            with self.subTest(disable_val=disable_val):
                hooks_top_off = make_package_hooks(
                    {"post_install": "drift_hooks/a.sh", "timeout": disable_val},
                    package_name="p",
                    workspace_config=ws,
                )
                assert hooks_top_off.post_install is not None
                self.assertIsNone(hooks_top_off.post_install.timeout)

                # Per-hook disable overrides a positive table-level [hooks] timeout = 60
                hooks_sub_off = make_package_hooks(
                    {
                        "timeout": 60,
                        "pre_install": "drift_hooks/pre.sh",
                        "post_install": {"command": "drift_hooks/a.sh", "timeout": disable_val},
                    },
                    package_name="p",
                    workspace_config=ws,
                )
                assert hooks_sub_off.pre_install is not None and hooks_sub_off.post_install is not None
                self.assertEqual(hooks_sub_off.pre_install.timeout, 60.0)
                self.assertIsNone(hooks_sub_off.post_install.timeout)

        # Per-hook positive timeout overrides a disabled table-level [hooks] timeout = false, and Windows overlay honors -1
        hooks_mixed = make_package_hooks(
            {
                "timeout": False,
                "pre_install": "drift_hooks/pre.sh",
                "post_install": {"command": "drift_hooks/post.sh", "timeout": 15},
                "windows": {"post_install": {"timeout": -1}},
            },
            package_name="p",
            workspace_config=ws,
        )
        assert hooks_mixed.pre_install is not None and hooks_mixed.post_install is not None
        self.assertIsNone(hooks_mixed.pre_install.timeout)
        if sys.platform == "win32":
            self.assertIsNone(hooks_mixed.post_install.timeout)
        else:
            self.assertEqual(hooks_mixed.post_install.timeout, 15.0)

        # Other numbers (0, -2, -0.5), other strings ('off', 'disabled', 'true'), True, nan, inf are strictly rejected
        for bad in ("abc", "", "off", "disabled", "true", "nan", "inf", "-inf", 0, "0", -0.5, -2, -10, True, [1]):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError) as cm_top:
                    make_package_hooks(
                        {"post_install": "drift_hooks/a.sh", "timeout": bad}, package_name="p", workspace_config=ws
                    )
                self.assertIn("must be a positive number, false, -1, or one of 'false'/'none'/'disable'", str(cm_top.exception))
                with self.assertRaises(ConfigError) as cm_sub:
                    make_package_hooks(
                        {"post_install": {"command": "drift_hooks/a.sh", "timeout": bad}},
                        package_name="p",
                        workspace_config=ws,
                    )
                self.assertIn("must be a positive number, false, -1, or one of 'false'/'none'/'disable'", str(cm_sub.exception))

        # Default timeout when unset across workspace and package is None (unlimited)
        hooks_default = make_package_hooks({"post_install": "drift_hooks/a.sh"}, package_name="p", workspace_config=ws)
        assert hooks_default.post_install is not None
        self.assertIsNone(hooks_default.post_install.timeout)

        # Workspace [settings] hook_timeout acts as fallback, overridden by [hooks] / [hooks.<name>] (including explicit false/-1 disable)
        ws_with_to = WorkspaceConfig(
            Path("/workspace").resolve(),
            settings=SettingsConfig(hook_timeout=75.0),
        )
        pkg_inherited = PackageConfig.from_dict(
            {
                "package": {"name": "p"},
                "hooks": {
                    "pre_install": "drift_hooks/pre.sh",
                    "post_install": {"command": "drift_hooks/post.sh", "timeout": 12},
                    "health": {"command": "drift_hooks/health.sh", "timeout": False},
                    "custom": {"reload": "drift_hooks/reload.sh"},
                },
            },
            package_name="p",
            workspace_config=ws_with_to,
        )
        assert pkg_inherited.hooks.pre_install is not None
        assert pkg_inherited.hooks.post_install is not None
        assert pkg_inherited.hooks.health is not None
        reload_spec = pkg_inherited.hooks.get("reload")
        assert reload_spec is not None
        self.assertEqual(pkg_inherited.hooks.pre_install.timeout, 75.0)
        self.assertEqual(pkg_inherited.hooks.post_install.timeout, 12.0)
        self.assertIsNone(pkg_inherited.hooks.health.timeout)
        self.assertEqual(reload_spec.timeout, 75.0)

        # Package [hooks] timeout = false explicitly disables workspace [settings] hook_timeout
        pkg_pkg_disabled = PackageConfig.from_dict(
            {
                "package": {"name": "p"},
                "hooks": {
                    "timeout": False,
                    "pre_install": "drift_hooks/pre.sh",
                    "post_install": {"command": "drift_hooks/post.sh", "timeout": 20},
                },
            },
            package_name="p",
            workspace_config=ws_with_to,
        )
        assert pkg_pkg_disabled.hooks.pre_install is not None and pkg_pkg_disabled.hooks.post_install is not None
        self.assertIsNone(pkg_pkg_disabled.hooks.pre_install.timeout)
        self.assertEqual(pkg_pkg_disabled.hooks.post_install.timeout, 20.0)

        # Windows [hooks.windows] timeout overrides workspace [settings] hook_timeout on win32 only
        with patch("sys.platform", "win32"):
            pkg_win_to = PackageConfig.from_dict(
                {
                    "package": {"name": "p"},
                    "hooks": {
                        "pre_install": "drift_hooks/pre.sh",
                        "windows": {"timeout": 180},
                    },
                },
                package_name="p",
                workspace_config=ws_with_to,
            )
            assert pkg_win_to.hooks.pre_install is not None
            self.assertEqual(pkg_win_to.hooks.pre_install.timeout, 180.0)
        with patch("sys.platform", "linux"):
            pkg_linux_to = PackageConfig.from_dict(
                {
                    "package": {"name": "p"},
                    "hooks": {
                        "pre_install": "drift_hooks/pre.sh",
                        "windows": {"timeout": 180},
                    },
                },
                package_name="p",
                workspace_config=ws_with_to,
            )
            assert pkg_linux_to.hooks.pre_install is not None
            self.assertEqual(pkg_linux_to.hooks.pre_install.timeout, 75.0)

        # Non-canonical default_timeout passed directly to PackageHooks.from_dict raises ConfigError
        ctx_p = PackageContext.create(package_name="p", workspace_config=ws)
        for bad_default in (10, True, 0.0, -1.0, float("nan"), float("inf"), "10"):
            with self.subTest(bad_default=bad_default):
                with self.assertRaises(ConfigError):
                    PackageHooks.from_dict(
                        {"pre_install": "drift_hooks/pre.sh"},
                        ctx=ctx_p,
                        tier=PackageTier.SOURCE,
                        default_timeout=bad_default,  # type: ignore[arg-type]
                    )

    def test_hooks_windows_partial_override_merging_and_cross_os_validation(self) -> None:
        """Verifies [hooks.<win>] and [hooks.<win>.<hook>] partial override merging and cross-OS validation."""
        ws = WorkspaceConfig(Path("/workspace").resolve())

        # 1. Windows-only sub-table without command/commands when base hook is unset or disabled raises on EVERY OS
        for platform in ("linux", "win32"):
            for bad_win in (
                {"windows": {"post_update": {"timeout": 10}}},
                {"post_update": "disable", "windows": {"post_update": {"timeout": 10}}},
                {"windows": {"custom": {"win_only": {"timeout": 10}}}},
                {"custom": {"win_only": "disable"}, "windows": {"custom": {"win_only": {"tier": "source"}}}},
            ):
                with self.subTest(platform=platform, bad_win=bad_win):
                    with patch("sys.platform", platform), self.assertRaises(ConfigError):
                        make_package_hooks(bad_win, package_name="p", workspace_config=ws)

        # 2. Partial override inheritance hierarchy: [hooks.<win>.<hook>] > [hooks.<hook>] > [hooks.<win>] > [hooks] > default
        data = {
            "timeout": 30,
            "preflight_check": False,
            "failure_is_fatal": True,
            "pre_install": 'drift_hooks/pre.sh --msg "hello \\"world\\""',
            "post_install": {
                "command": "drift_hooks/post.sh",
                "timeout": 90,
                "preflight_check": True,
                "failure_is_fatal": False,
            },
            "post_update": "drift_hooks/update.sh",
            "custom": {
                "shared": {
                    "command": "echo shared",
                    "timeout": 20,
                    "preflight_check": True,
                    "tier": "source",
                },
            },
            "windows": {
                "timeout": 12,
                "failure_is_fatal": False,
                # Overrides only timeout on pre_install -> inherits POSIX command & use_posix=True!
                "pre_install": {"timeout": 8},
                # Overrides only command on post_install -> inherits timeout=90, preflight_check=True, failure_is_fatal=False!
                "post_install": {"command": r'drift_hooks\post.ps1 --dir "C:\Program Files\App"'},
                # Disables base post_update via sub-table command = "disable"
                "post_update": {"command": "disable"},
                "custom": {
                    # Overrides only tier on shared custom hook -> inherits command, timeout=20, preflight_check=True
                    "shared": {"tier": "render"},
                    "win_task": {
                        "command": "powershell.exe -File a.ps1",
                        "timeout": 5,
                        "preflight_check": True,
                        "tier": "install",
                    },
                },
            },
        }
        with patch("sys.platform", "linux"):
            h_linux = make_package_hooks(data, package_name="p", workspace_config=ws)
            self.assertIsNone(h_linux.get("win_task"))
            assert h_linux.pre_install is not None and h_linux.post_install is not None and h_linux.post_update is not None
            self.assertEqual(h_linux.pre_install.timeout, 30.0)
            self.assertTrue(h_linux.pre_install.is_fatal)
            self.assertEqual(h_linux.post_install.timeout, 90.0)
            self.assertFalse(h_linux.post_install.is_fatal)
            shared_linux = h_linux.get("shared")
            assert shared_linux is not None
            self.assertEqual(shared_linux.default_tier, PackageTier.SOURCE)
            self.assertEqual(shared_linux.timeout, 20.0)

        with patch("sys.platform", "win32"):
            h_win = make_package_hooks(data, package_name="p", workspace_config=ws)
            self.assertIsNone(h_win.post_update)
            assert h_win.pre_install is not None and h_win.post_install is not None
            # pre_install inherited POSIX command & use_posix=True, overlaid timeout=8, and inherited windows failure_is_fatal=False
            self.assertEqual(h_win.pre_install.timeout, 8.0)
            self.assertFalse(h_win.pre_install.is_fatal)
            self.assertEqual(h_win.pre_install.commands[0].args, ("--msg", 'hello "world"'))
            # post_install overlaid Windows command (use_posix=False) while inheriting post_install's timeout=90, preflight_check=True, failure_is_fatal=False
            self.assertEqual(h_win.post_install.timeout, 90.0)
            self.assertTrue(h_win.post_install.preflight_check)
            self.assertFalse(h_win.post_install.is_fatal)
            self.assertEqual(h_win.post_install.commands[0].args, ("--dir", r"C:\Program Files\App"))

            shared_win = h_win.get("shared")
            win_task = h_win.get("win_task")
            assert shared_win is not None and win_task is not None
            self.assertEqual(shared_win.default_tier, PackageTier.RENDER)
            self.assertEqual(shared_win.timeout, 20.0)
            self.assertTrue(shared_win.preflight_check)
            self.assertEqual(win_task.default_tier, PackageTier.INSTALL)
            self.assertEqual(win_task.timeout, 5.0)
            self.assertTrue(win_task.preflight_check)

            # Two-pass idempotency: parsing the same table twice yields identical specs
            h_win_again = make_package_hooks(data, package_name="p", workspace_config=ws)
            self.assertEqual(h_win.specs, h_win_again.specs)

    def test_hooks_env_interpolation_and_two_pass_compilation(self) -> None:
        """Verifies ${VAR} interpolation in string timeout, preflight_check, failure_is_fatal, and custom tier across 2 passes."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            pkg_src = root / "src" / "pkg_interp"
            (pkg_src / "drift_hooks").mkdir(parents=True)
            (pkg_src / "drift_hooks" / "post.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (pkg_src / "drift_hooks" / "build.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
                """
                [package]
                name = "pkg_interp"

                [env.override]
                HOOK_TIMEOUT = "42.5"
                PREFLIGHT_FLAG = "false"
                FATAL_FLAG = "no"
                CUSTOM_TIER = "source"

                [hooks]
                timeout = "${HOOK_TIMEOUT}"
                preflight_check = "${PREFLIGHT_FLAG}"

                [hooks.post_install]
                command = "drift_hooks/post.sh"
                failure_is_fatal = "${FATAL_FLAG}"

                [hooks.custom.build]
                command = "drift_hooks/build.sh"
                tier = "${CUSTOM_TIER}"
                """,
                encoding="utf-8",
            )
            ws = WorkspaceConfig(drift_root=root)

            # Pass 1 (Cold compilation) & Pass 2 (Warm idempotent reload)
            cfg1 = PackageConfig.from_source_dir(pkg_src, ws)
            cfg2 = PackageConfig.from_source_dir(pkg_src, ws)
            for cfg in (cfg1, cfg2):
                assert cfg.hooks.post_install is not None
                self.assertEqual(cfg.hooks.post_install.timeout, 42.5)
                self.assertFalse(cfg.hooks.post_install.preflight_check)
                self.assertFalse(cfg.hooks.post_install.is_fatal)
                build_spec = cfg.hooks.get("build")
                assert build_spec is not None
                self.assertEqual(build_spec.timeout, 42.5)
                self.assertFalse(build_spec.preflight_check)
                self.assertEqual(build_spec.default_tier, PackageTier.SOURCE)
            self.assertEqual(cfg1.hooks.specs, cfg2.hooks.specs)

    def test_hooks_windows_sub_table_structure_rules(self) -> None:
        """Verifies duplicate Windows aliases and [hooks.custom.<win>] are rejected on every platform."""
        ws = WorkspaceConfig(Path("/workspace").resolve())
        for platform in ("linux", "win32"):
            # 1. Removed Windows alias sub-tables suggest canonical 'windows'
            with self.subTest(platform=platform, case="removed_alias"):
                with patch("sys.platform", platform), self.assertRaises(ConfigError) as cm:
                    make_package_hooks(
                        {"win": {"post_install": "b.ps1"}},
                        package_name="p",
                        workspace_config=ws,
                    )
                self.assertIn("Did you mean 'windows'?", str(cm.exception))

            # 2. [hooks.custom.<win>] is unsupported with migration guidance to [hooks.windows.custom]
            for alias in ("windows", "win32", "winos", "win"):
                with self.subTest(platform=platform, case="custom_win", alias=alias):
                    with patch("sys.platform", platform), self.assertRaises(ConfigError) as cm2:
                        make_package_hooks(
                            {"custom": {alias: {"task": "a.ps1"}}}, package_name="p", workspace_config=ws
                        )
                    self.assertIn("[hooks.windows.custom]", str(cm2.exception))

            # 3. Nested platform sub-table inside the Windows sub-table is rejected
            with self.subTest(platform=platform, case="nested_win"):
                with patch("sys.platform", platform), self.assertRaises(ConfigError):
                    make_package_hooks(
                        {"windows": {"win": {"post_install": "a.ps1"}}}, package_name="p", workspace_config=ws
                    )

            # 4. Non-dict Windows sub-table is rejected on every platform
            with self.subTest(platform=platform, case="non_dict"):
                with patch("sys.platform", platform), self.assertRaises(ConfigError):
                    make_package_hooks({"windows": "not_a_dict"}, package_name="p", workspace_config=ws)


    def test_package_hooks_typed_lifecycle_accessors(self) -> None:
        """Verifies explicit lifecycle properties replace __getattr__ and custom hooks stay behind get()."""
        import dataclasses as _dc
        from drift.core.constants import LIFECYCLE_HOOK_NAMES

        ws = WorkspaceConfig(Path("/workspace").resolve())
        data: Dict[str, Any] = {h: f"drift_hooks/{h}.sh" for h in LIFECYCLE_HOOK_NAMES}
        data["custom"] = {"reload": "systemctl --user reload x", "ctx_like": "echo hi"}
        hooks = make_package_hooks(data, workspace_config=ws, package_name="p")

        # 1. Exactly one typed property per lifecycle hook, each returning the matching spec
        lifecycle_props = {
            name for name, attr in vars(PackageHooks).items()
            if isinstance(attr, property) and name in LIFECYCLE_HOOK_NAMES
        }
        self.assertEqual(lifecycle_props, set(LIFECYCLE_HOOK_NAMES))
        for h in LIFECYCLE_HOOK_NAMES:
            with self.subTest(hook=h):
                self.assertIs(getattr(hooks, h), hooks.get(h))
                self.assertIsNotNone(getattr(hooks, h))

        # 2. Unconfigured lifecycle hooks return None
        empty = make_package_hooks({}, workspace_config=ws, package_name="p")
        for h in LIFECYCLE_HOOK_NAMES:
            self.assertIsNone(getattr(empty, h))

        # 3. Custom hooks and unknown names are not attributes (no __getattr__ fallback)
        self.assertIsNotNone(hooks.get("reload"))
        self.assertFalse(hasattr(hooks, "reload"))
        self.assertFalse(hasattr(hooks, "pst_install"))
        self.assertNotIn("__getattr__", vars(PackageHooks))
        with self.assertRaises(AttributeError):
            _ = hooks.pst_install  # type: ignore[attr-defined]

        # 4. copy / deepcopy keep working without __getattr__ interference
        import copy
        self.assertEqual(copy.copy(hooks).specs, hooks.specs)
        self.assertEqual(_dc.replace(hooks).specs, hooks.specs)

    def test_package_hooks_validates_on_construction_and_is_frozen(self) -> None:
        """Verifies PackageHooks validates in __post_init__, is immutable, and with_context needs no type guards."""
        import dataclasses as _dc

        ws = WorkspaceConfig(Path("/workspace").resolve())
        ctx = PackageContext.create(package_name="p", workspace_config=ws)

        # 1. Structural errors raise ConfigError at construction time
        for bad_specs in ({"prepare_source": 123}, MappingProxyType({"prepare_source": 123}), ["not", "a", "dict"]):
            with self.subTest(bad_specs=bad_specs):
                with self.assertRaises(ConfigError):
                    PackageHooks(specs=bad_specs, ctx=ctx)  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            HookSpec.create(
                hook_name="prepare_source", commands=(), tier=PackageTier.SOURCE,
                timeout=10.0, is_fatal=False, preflight_check=True, ctx=ctx,
            )

        # 2. Invalid timeouts (including raw int) are rejected on canonical HookSpec, while HookSpec.create normalizes int -> float
        good = PackageHooks.from_dict(
            {"prepare_source": "drift_hooks/a.sh"},
            ctx=ctx,
            tier=PackageTier.SOURCE,
        ).specs["prepare_source"]
        for bad_timeout in (0.0, -1.0, float("nan"), float("inf"), True, 10, "10"):
            with self.subTest(bad_timeout=bad_timeout):
                with self.assertRaises(ConfigError):
                    _dc.replace(good, timeout=bad_timeout)  # type: ignore[arg-type]
        created_from_int = HookSpec.create(
            hook_name="prepare_source",
            commands=good.commands,
            tier=PackageTier.SOURCE,
            timeout=60,
            is_fatal=False,
            preflight_check=True,
            ctx=ctx,
        )
        self.assertIsInstance(created_from_int.timeout, float)
        self.assertEqual(created_from_int.timeout, 60.0)

        # 3. Frozen: canonical MappingProxyType succeeds; raw dict on canonical __init__ fails; attribute assignment fails
        with self.assertRaises(ConfigError):
            PackageHooks(specs={"prepare_source": good}, ctx=ctx)  # type: ignore[arg-type]
        hooks = PackageHooks.create(specs={"prepare_source": good}, ctx=ctx)
        self.assertEqual(hooks, PackageHooks(specs=MappingProxyType({"prepare_source": good}), ctx=ctx))
        with self.assertRaises(_dc.FrozenInstanceError):
            hooks.tier = PackageTier.INSTALL  # type: ignore[misc]

        # 4. with_context rebinds every spec and keeps the original untouched
        new_ctx = ctx.with_render_dir(ws.render_path / "elsewhere")
        rebound = hooks.with_context(new_ctx, tier=PackageTier.RENDER)
        self.assertIs(rebound.ctx, new_ctx)
        self.assertEqual(rebound.tier, PackageTier.RENDER)
        assert rebound.prepare_source is not None and hooks.prepare_source is not None
        self.assertIs(rebound.prepare_source.ctx, new_ctx)
        self.assertEqual(rebound.prepare_source.tier, PackageTier.RENDER)
        self.assertIs(hooks.prepare_source.ctx, ctx)
        self.assertEqual(hooks.tier, PackageTier.SOURCE)

        # 5. Two-pass idempotency: rebinding to the same context twice yields equal specs
        self.assertEqual(hooks.with_context(ctx).specs, hooks.with_context(ctx).with_context(ctx).specs)

    def test_package_hooks_rejects_system_binary_with_path_separators(self) -> None:
        """Verifies validate() and the parser share the same bare-command-name rule for SYSTEM_BINARY."""
        import dataclasses as _dc

        ws = WorkspaceConfig(Path("/workspace").resolve())
        ctx = PackageContext.create(package_name="p", workspace_config=ws)
        spec = PackageHooks.from_dict(
            {"post_install": "systemctl --user daemon-reload"},
            ctx=ctx,
            tier=PackageTier.SOURCE,
        ).specs["post_install"]
        cmd = spec.commands[0]
        self.assertEqual(cmd.kind, HookCommandKind.SYSTEM_BINARY)
        PackageHooks.create(specs={"post_install": spec}, ctx=ctx)  # valid as parsed

        for bad_name in ("bin/systemctl", "bin\\systemctl", "/usr/bin/systemctl", ""):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ConfigError) as cm:
                    _dc.replace(cmd, binary_name=bad_name)
                self.assertIn("binary_name", str(cm.exception))

        # Parser never yields SYSTEM_BINARY for tokens containing a separator
        # (backslashes survive tokenization only in Windows mode, use_posix=False)
        for token, platform, hook_table in (
            ("drift_hooks/a.sh", "linux", {"post_install": "drift_hooks/a.sh"}),
            ("drift_hooks\\a.sh", "win32", {"windows": {"post_install": "drift_hooks\\a.sh"}}),
        ):
            with self.subTest(token=token), patch("sys.platform", platform):
                parsed = PackageHooks.from_dict(hook_table, ctx=ctx, tier=PackageTier.SOURCE).specs["post_install"].commands[0]
                self.assertNotEqual(parsed.kind, HookCommandKind.SYSTEM_BINARY)

    def test_preflight_payload_lookup_uses_dot_prefix_encoding_in_all_tiers(self) -> None:
        """Verifies hidden target paths (.config/x) are only matched by `dot-` encoded payload files."""
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            target_dir = root / "target_home"
            target_dir.mkdir()
            registry = RenderEngineRegistry(
                [RenderEngineConfig(name="envst", suffix="envst", render_command=("envsubst",))]
            )
            ws = WorkspaceConfig(
                drift_root=root,
                workspace=WorkspaceSectionConfig(default_target_directory=target_dir),
                render_engine_configs=registry,
            )
            ext_path = target_dir / ".config" / "tool"
            hook_data = {"post_install": f"{ext_path.as_posix()} --init"}

            def missing(tier: PackageTier) -> int:
                return len(
                    make_package_hooks(hook_data, workspace_config=ws, package_name="pkg", tier=tier).check_missing_hooks(
                        will_install_payload=True
                    )
                )

            tier_dirs = {
                PackageTier.SOURCE: ws.source_path / "pkg",
                PackageTier.RENDER: ws.render_path / "pkg",
                PackageTier.INSTALL: ws.install_path / "pkg",
            }
            for tier, tier_dir in tier_dirs.items():
                with self.subTest(tier=tier):
                    # 1. Nothing delivered -> missing
                    self.assertEqual(missing(tier), 1)

                    # 2. Raw hidden path in the payload tier does NOT count (never part of the payload)
                    raw = tier_dir / ".config" / "tool"
                    raw.parent.mkdir(parents=True, exist_ok=True)
                    raw.write_text("x", encoding="utf-8")
                    self.assertEqual(missing(tier), 1)

                    # 3. `dot-` encoded payload file satisfies the pre-flight check
                    encoded = tier_dir / "dot-config" / "tool"
                    encoded.parent.mkdir(parents=True, exist_ok=True)
                    encoded.write_text("x", encoding="utf-8")
                    self.assertEqual(missing(tier), 0)
                    encoded.unlink()

            # 4. SOURCE tier also recognizes an unrendered `dot-` template (dot-config/tool.envst)
            template = tier_dirs[PackageTier.SOURCE] / "dot-config" / "tool.envst"
            template.write_text("x", encoding="utf-8")
            self.assertEqual(missing(PackageTier.SOURCE), 0)
            # ...but rendered tiers never treat templates as delivered files
            (tier_dirs[PackageTier.RENDER] / "dot-config" / "tool.envst").write_text("x", encoding="utf-8")
            self.assertEqual(missing(PackageTier.RENDER), 1)



class TestValidateOnConstruction(unittest.TestCase):
    """Verifies config classes validate themselves at construction so every instance is well-formed."""

    def test_settings_config_normalizes_then_validates_on_construction(self) -> None:
        import dataclasses
        import locale
        from drift.core.constants import RollbackPolicy

        # 1. Normalization happens in SettingsConfig.create (encoding strip / "system" / timeout / rollback coercion)
        self.assertEqual(SettingsConfig.create(hook_output_encoding="  utf-8 ").hook_output_encoding, "utf-8")
        self.assertEqual(
            SettingsConfig.create(hook_output_encoding=" SYSTEM ").hook_output_encoding,
            locale.getpreferredencoding(False) or "utf-8",
        )
        self.assertEqual(SettingsConfig.create(hook_timeout=30).hook_timeout, 30.0)
        self.assertIsInstance(SettingsConfig.create(hook_timeout=30).hook_timeout, float)
        self.assertEqual(SettingsConfig.create(hook_timeout="15.5").hook_timeout, 15.5)
        self.assertIsNone(SettingsConfig.create(hook_timeout=False).hook_timeout)
        self.assertIsNone(SettingsConfig.create(hook_timeout=-1).hook_timeout)
        self.assertIsNone(SettingsConfig.create(hook_timeout="disable").hook_timeout)
        self.assertEqual(SettingsConfig.create(rollback="always").rollback, RollbackPolicy.ALWAYS)
        self.assertEqual(SettingsConfig.create(rollback=False).rollback, RollbackPolicy.NEVER)

        # 2. Invalid or unnormalized values raise ConfigError on canonical SettingsConfig construction
        bad_kwargs = (
            {"hook_inject_non_interactive_envs": "yes"},
            {"ensure_hooks_executable_in_src": 1},
            {"enable_symlink_on_windows": None},
            {"hook_output_encoding": 123},
            {"hook_output_encoding": ""},
            {"hook_output_encoding": "   "},
            {"hook_output_encoding": "  utf-8 "},
            {"hook_output_encoding": "no-such-codec-xyz"},
            {"hook_timeout": 30},
            {"hook_timeout": True},
            {"hook_timeout": False},
            {"hook_timeout": 0.0},
            {"hook_timeout": -1.0},
            {"hook_timeout": float("nan")},
            {"hook_timeout": float("inf")},
            {"hook_timeout": "30"},
            {"git_user_name": 5},
            {"git_user_email": ["a@b"]},
            {"rollback": "always"},
            {"rollback": "bogus"},
        )
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ConfigError):
                    SettingsConfig(**kwargs)  # type: ignore[arg-type]

        # 3. validate() is a pure check: repeated calls never modify the instance
        settings = SettingsConfig.create(hook_output_encoding=" utf-8 ", rollback="never")
        snapshot = dataclasses.asdict(settings)
        settings.validate()
        settings.validate()
        self.assertEqual(dataclasses.asdict(settings), snapshot)

        # 4. dataclasses.replace() re-runs __post_init__ (pure canonical validate)
        self.assertEqual(dataclasses.replace(settings, rollback=RollbackPolicy.ALWAYS).rollback, RollbackPolicy.ALWAYS)
        with self.assertRaises(ConfigError):
            dataclasses.replace(settings, rollback="always")  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            dataclasses.replace(settings, hook_output_encoding="no-such-codec-xyz")

        # 5. Two-pass idempotency: re-constructing from a normalized instance yields an equal instance
        self.assertEqual(SettingsConfig(**dataclasses.asdict(settings)), settings)

    def test_settings_git_identity_warning_only_at_ingestion(self) -> None:
        from drift.config import workspace_config as ws_mod

        with patch.object(ws_mod.logger, "warning") as mock_warn:
            SettingsConfig(git_user_name="only_name")
            SettingsConfig()
            self.assertEqual(mock_warn.call_count, 0)

        for data, expected_missing in (
            ({"git_user_name": "n"}, "git_user_email"),
            ({"git_user_email": "e@x"}, "git_user_name"),
        ):
            with self.subTest(data=data):
                with patch.object(ws_mod.logger, "warning") as mock_warn:
                    SettingsConfig.from_dict(data)
                    self.assertEqual(mock_warn.call_count, 1)
                    self.assertIn(expected_missing, mock_warn.call_args[0][0])

        for data in ({}, {"git_user_name": "n", "git_user_email": "e@x"}, {"rollback": "never"}):
            with self.subTest(data=data):
                with patch.object(ws_mod.logger, "warning") as mock_warn:
                    SettingsConfig.from_dict(data)
                    self.assertEqual(mock_warn.call_count, 0)

    def test_secrets_config_validates_on_construction(self) -> None:
        from drift.config.secrets_config import SecretsConfig

        # 1. Valid canonical and factory combinations construct fine
        SecretsConfig()
        SecretsConfig(secrets_file=Path("s.env"))
        SecretsConfig(decrypt_command=("sops", "-d", "%s"), secrets_file=Path("s.enc"))
        SecretsConfig.create(secrets_file="s.env")
        SecretsConfig.create(decrypt_command=["sops", "-d", "%s"], secrets_file="s.enc")
        SecretsConfig.create(decrypt_command=["age", "-d", "-i", "%i", "%s"], secrets_file="s.age", key_file="k.txt")

        # Unnormalized string/list inputs on canonical __init__ raise ConfigError
        with self.assertRaises(ConfigError):
            SecretsConfig(secrets_file="s.env")  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            SecretsConfig(decrypt_command=["sops", "-d", "%s"], secrets_file=Path("s.enc"))  # type: ignore[arg-type]

        # 2. Placeholder without matching file raises at construction
        with self.assertRaises(ConfigError):
            SecretsConfig(decrypt_command=("sops", "-d", "%s"))
        with self.assertRaises(ConfigError):
            SecretsConfig(decrypt_command=("age", "-i", "%i"), secrets_file=Path("s.age"))

        # 3. from_dict relies on construction-time validation
        with self.assertRaises(ConfigError):
            SecretsConfig.from_dict({"decrypt_command": "sops -d %s"})

        # 4. Two-pass idempotency
        data = {"decrypt_command": ["sops", "-d", "%s"], "secrets_file": "s.enc"}
        self.assertEqual(SecretsConfig.from_dict(data), SecretsConfig.from_dict(data))

    def test_package_section_config_validates_on_construction(self) -> None:
        abs_hook = Path("/opt/hooks/drift_package.py").resolve()
        PackageSectionConfig(name="ok")
        PackageSectionConfig(name="ok", source_directory=Path("dotfiles"), fully_controlled_dirs=(Path("a/b"),), hook_file=abs_hook)
        PackageSectionConfig.create(name="ok", source_directory="dotfiles", fully_controlled_dirs=[Path("a/b")], hook_file=abs_hook)

        bad_kwargs = (
            {"name": ""},
            {"name": "p", "source_directory": "dotfiles"},
            {"name": "p", "source_directory": Path("../escape")},
            {"name": "p", "source_directory": Path("..")},
            {"name": "p", "fully_controlled_dirs": [Path("a/b")]},
            {"name": "p", "fully_controlled_dirs": (Path("/abs/dir"),)},
            {"name": "p", "fully_controlled_dirs": ("not_a_path",)},
            {"name": "p", "hook_file": "relative/hook.py"},
            {"name": "p", "hook_file": Path("relative/hook.py")},
        )
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ConfigError):
                    PackageSectionConfig(**kwargs)  # type: ignore[arg-type]

    def test_package_config_validates_on_construction(self) -> None:
        import dataclasses

        ctx = make_test_package_context("p")
        section = PackageSectionConfig(name="p")
        cfg = PackageConfig.create(section, ctx=ctx, source_files=[Path("a.txt")])
        self.assertEqual(cfg.source_files, (Path("a.txt"),))
        self.assertEqual(cfg, PackageConfig(section, hooks=PackageHooks.create(ctx=ctx), ctx=ctx, source_files=(Path("a.txt"),)))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            cfg.package = section  # type: ignore[misc]
        with self.assertRaises(TypeError):
            cfg.hooks.specs["post_install"] = None  # type: ignore[index]

        with self.assertRaises(ConfigError):
            PackageConfig(section, hooks=PackageHooks.create(ctx=ctx), ctx=ctx, source_files=[Path("a.txt")])  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            PackageConfig.create(section, ctx=ctx, source_files=["a.txt"])  # type: ignore[list-item]

        # dataclasses.replace() routes through __init__ and re-validates
        with self.assertRaises(ConfigError):
            dataclasses.replace(cfg, source_files=["not_a_path"])  # type: ignore[arg-type]

        # from_dict output is valid without an extra validate() call; repeated loads are equal
        ws = WorkspaceConfig(Path("/workspace").resolve())
        first = PackageConfig.from_dict({"package": {"name": "p"}}, package_name="p", workspace_config=ws)
        second = PackageConfig.from_dict({"package": {"name": "p"}}, package_name="p", workspace_config=ws)
        self.assertEqual(first.package, second.package)
        self.assertEqual(first.hooks.specs, second.hooks.specs)

    def test_workspace_section_and_workspace_config_validate_on_construction(self) -> None:
        import dataclasses

        # 1. Default and explicit valid construction (including absolute sandbox and hybrid hook_file paths)
        sec_default = WorkspaceSectionConfig()
        self.assertEqual(sec_default.source_directory, Path("src"))
        abs_sandbox = Path("/tmp/drift_sandbox_render").resolve()
        abs_hook = Path("/opt/drift_workspace.py").resolve()
        sec_sandbox = WorkspaceSectionConfig(render_directory=abs_sandbox, hook_file=abs_hook)
        self.assertEqual(sec_sandbox.render_directory, abs_sandbox)
        self.assertEqual(sec_sandbox.hook_file, abs_hook)

        # 2. Invalid WorkspaceSectionConfig fields fail immediately on construction
        for bad_kwargs in (
            {"source_directory": ""},
            {"render_directory": "."},
            {"install_directory": "   "},
            {"default_target_directory": Path("relative/target")},
            {"default_install_method": "copy"},
            {"hook_file": 123},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(ConfigError):
                    WorkspaceSectionConfig(**bad_kwargs)  # type: ignore[arg-type]

        # 3. TOML ingestion (from_dict) strictly requires relative tier directories (collecting multiple anchored fields)
        abs_posix = Path("/abs_tier_dir").resolve().as_posix()
        for dir_field in WorkspaceSectionConfig.DIRECTORY_FIELDS:
            with self.subTest(dir_field=dir_field):
                with self.assertRaises(ConfigError):
                    WorkspaceSectionConfig.from_dict({dir_field: abs_posix})
        with self.assertRaises(ConfigError) as cm_multi_anch:
            WorkspaceSectionConfig.from_dict({"source_directory": abs_posix, "render_directory": abs_posix})
        self.assertIn("source_directory", str(cm_multi_anch.exception))
        self.assertIn("render_directory", str(cm_multi_anch.exception))

        # 4. WorkspaceConfig validates field types on construction and dataclasses.replace,
        #    while supporting with_install_sandbox
        ws_root = Path("/workspace_sandbox_test").resolve()
        ws = WorkspaceConfig(drift_root=ws_root)

        ws_install_sb = ws.with_install_sandbox(Path("/tmp/sb_install").resolve())
        self.assertEqual(ws_install_sb.install_path, Path("/tmp/sb_install").resolve())
        self.assertEqual(ws_install_sb.install_path_mask, ws.install_path)

        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=ws_root, workspace="bad")  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=ws_root, settings="bad")  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            dataclasses.replace(ws, packages_enable_default="yes")  # type: ignore[arg-type]

        # 5. Two-pass idempotency on WorkspaceConfig.from_dict
        raw_ws = {"workspace": {"render_directory": "custom_render"}, "packages": {"enable": {"pkg_a": True}}}
        ws1 = WorkspaceConfig.from_dict(raw_ws, drift_root=ws_root)
        ws2 = WorkspaceConfig.from_dict(raw_ws, drift_root=ws_root)
        self.assertEqual(ws1.workspace, ws2.workspace)
        self.assertEqual(ws1.packages_enable, ws2.packages_enable)

    def test_render_engine_override_config_and_registry_validate_on_construction(self) -> None:
        import dataclasses

        base_dir = Path("/workspace_engine_test/src/pkg_a").resolve()

        # 1. RenderEngineOverride allows partial overrides while rejecting malformed fields on construction
        partial = RenderEngineOverride(name="mustache", input_file=Path("vars.json"))
        self.assertEqual(partial.suffix, "")
        self.assertEqual(partial.render_command, ())
        with self.assertRaises(ConfigError):
            partial.to_config()  # Incomplete standalone engine cannot become RenderEngineConfig

        complete_override = RenderEngineOverride(
            name="custom",
            input_file=Path("vars.json"),
            suffix="cust",
            render_command=("cat", "%i", "%s"),
        )
        self.assertEqual(
            complete_override,
            RenderEngineOverride.create(name="custom", input_file="vars.json", suffix="cust", render_command=["cat", "%i", "%s"]),
        )
        promoted = complete_override.to_config()
        self.assertEqual(promoted.name, "custom")
        self.assertEqual(promoted.suffix, "cust")

        for bad_override in (
            {"name": ""},
            {"name": "x", "suffix": "a.b"},
            {"name": "x", "suffix": "drift"},
            {"name": "x", "render_command": "not_a_list"},
            {"name": "x", "render_command": ["cat", "%s"]},
            {"name": "x", "render_command": ("",)},
            {"name": "x", "input_file": 123},
        ):
            with self.subTest(bad_override=bad_override):
                with self.assertRaises(ConfigError):
                    RenderEngineOverride(**bad_override)  # type: ignore[arg-type]

        # 2. RenderEngineConfig validates completeness on construction and dataclasses.replace
        valid_eng = RenderEngineConfig(
            name="mustache",
            input_file=Path("global.json"),
            suffix="mustache",
            render_command=("mustache", "%i", "%s"),
        )
        with self.assertRaises(ConfigError):
            dataclasses.replace(valid_eng, input_file=None)
        with self.assertRaises(ConfigError):
            dataclasses.replace(valid_eng, suffix="")
        with self.assertRaises(ConfigError):
            dataclasses.replace(valid_eng, render_command=())

        # Patching an engine that has input_file=None with a %i command fails immediately;
        # patch() accepts RenderEngineOverride strictly (rejecting RenderEngineConfig / raw dicts)
        no_in_eng = RenderEngineConfig(name="plain", suffix="pl", render_command=("cat", "%s"))
        with self.assertRaises(ConfigError):
            no_in_eng.patch(RenderEngineOverride(name="plain", render_command=("cat", "%i", "%s")))
        with self.assertRaises(ConfigError):
            no_in_eng.patch(valid_eng)  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            no_in_eng.patch({"suffix": "pl2"})  # type: ignore[arg-type]

        # 3. RenderEngineRegistry validates on __init__ and overlay (collecting multiple errors & duplicates) and blocks mutation
        reg = RenderEngineRegistry([valid_eng])
        with self.assertRaises(TypeError):
            reg["mustache"] = partial  # type: ignore[index]
        with self.assertRaises(ConfigError):
            RenderEngineRegistry([partial])  # type: ignore[list-item]
        with self.assertRaises(ConfigError) as cm_dup_reg:
            RenderEngineRegistry([valid_eng, valid_eng, "not_an_engine"])  # type: ignore[list-item]
        self.assertIn("Duplicate render engine 'mustache'", str(cm_dup_reg.exception))
        self.assertIn("got str", str(cm_dup_reg.exception))

        # Overlaying partial override onto existing workspace engine succeeds
        overlaid = reg.overlay([partial, complete_override])
        self.assertEqual(overlaid["mustache"].input_file, Path("vars.json"))
        self.assertEqual(overlaid["mustache"].suffix, "mustache")
        self.assertEqual(overlaid["custom"].suffix, "cust")

        # Overlaying non-RenderEngineOverride values, duplicates, or non-Sequence/Mapping raises ConfigError
        with self.assertRaises(ConfigError):
            reg.overlay([valid_eng])  # type: ignore[list-item]
        with self.assertRaises(ConfigError) as cm_dup_ov:
            reg.overlay([partial, partial])
        self.assertIn("Duplicate render engine override 'mustache'", str(cm_dup_ov.exception))
        with self.assertRaises(ConfigError):
            reg.overlay({"mustache": partial})  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            reg.overlay("not_a_sequence")  # type: ignore[arg-type]

        # Overlaying an incomplete brand-new engine onto registry raises ConfigError
        with self.assertRaises(ConfigError):
            reg.overlay([RenderEngineOverride(name="brand_new_incomplete", input_file=Path("vars.json"))])

        # 4. Two-pass idempotency on parse_render_engine_overrides + PackageConfig.from_dict
        raw_overrides = {"mustache": {"input_file": "pkg_vars.json"}}
        ov1 = parse_render_engine_overrides(raw_overrides, base_dir=base_dir)
        ov2 = parse_render_engine_overrides(raw_overrides, base_dir=base_dir)
        self.assertEqual(ov1, ov2)

        ws = WorkspaceConfig(
            drift_root=Path("/workspace_engine_test").resolve(),
            render_engine_configs=reg,
        )
        pkg1 = PackageConfig.from_dict({"render": raw_overrides}, package_name="pkg_a", workspace_config=ws)
        pkg2 = PackageConfig.from_dict({"render": raw_overrides}, package_name="pkg_a", workspace_config=ws)
        self.assertEqual(pkg1.render_engine_overrides, pkg2.render_engine_overrides)
        self.assertEqual(pkg1.get_render_engines(), pkg2.get_render_engines())
        self.assertEqual(pkg2.get_render_engines()["mustache"].input_file, (base_dir / "pkg_vars.json").resolve())

        # 5. PackageConfig tier rejects raw strings across __init__, create, default, from_dict, and from_tier
        ctx_pkg_a = make_test_package_context("pkg_a", drift_root=ws.drift_root)
        with self.assertRaises(ConfigError):
            PackageConfig(
                package=PackageSectionConfig(name="pkg_a"),
                hooks=PackageHooks.create(ctx=ctx_pkg_a),
                ctx=ctx_pkg_a,
                tier="source",  # type: ignore[arg-type]
            )
        with self.assertRaises(ConfigError):
            PackageConfig.default("pkg_a", ws, tier="install")  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            PackageConfig.from_dict({}, package_name="pkg_a", workspace_config=ws, tier="render")  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            PackageConfig.from_tier(ws, "pkg_a", tier="source")  # type: ignore[arg-type]

    def test_workspace_config_validate_collects_all_invalid_field_types(self) -> None:
        """Verifies WorkspaceConfig.validate collects and reports all invalid field types together."""
        # 1. Single invalid field at construction time
        with self.assertRaises(ConfigError) as cm_single:
            WorkspaceConfig(
                drift_root=Path("/workspace_single_err").resolve(),
                packages_enable_default="yes",  # type: ignore[arg-type]
            )
        self.assertEqual(
            str(cm_single.exception),
            "packages_enable_default must be a bool instance, got str.",
        )

        # 2. Multiple invalid fields simultaneously -> all reported in deterministic order
        with self.assertRaises(ConfigError) as cm_multi:
            WorkspaceConfig(
                drift_root=Path("/workspace_multi_err").resolve(),
                workspace="bad_workspace",  # type: ignore[arg-type]
                packages_enable_default=1,  # type: ignore[arg-type]
                settings=["bad_settings"],  # type: ignore[arg-type]
                render_cache="bad_cache",  # type: ignore[arg-type]
            )
        err_lines = str(cm_multi.exception).splitlines()
        self.assertEqual(
            err_lines,
            [
                "workspace must be a WorkspaceSectionConfig instance, got str.",
                "packages_enable_default must be a bool instance, got int.",
                "settings must be a SettingsConfig instance, got list.",
                "render_cache must be a RenderCache instance, got str.",
            ],
        )

        # 3. Direct post-construction mutation caught by explicit validate()
        with self.assertRaises(ConfigError) as cm_rel_root:
            WorkspaceConfig(drift_root=Path("relative/root"))
        self.assertEqual(str(cm_rel_root.exception), "drift_root must be an absolute Path.")

        valid_ws = WorkspaceConfig(drift_root=Path("/workspace_ok").resolve())
        valid_ws.drift_root = "/not_a_path_obj"  # type: ignore[assignment]
        valid_ws.secrets = 42  # type: ignore[assignment]
        with self.assertRaises(ConfigError) as cm_mut:
            valid_ws.validate()
        self.assertEqual(
            str(cm_mut.exception).splitlines(),
            [
                "drift_root must be a Path instance, got str.",
                "secrets must be a SecretsConfig instance, got int.",
            ],
        )

        valid_ws.drift_root = Path("relative/root")
        with self.assertRaises(ConfigError) as cm_mut_rel:
            valid_ws.validate()
        self.assertEqual(
            str(cm_mut_rel.exception).splitlines(),
            [
                "drift_root must be an absolute Path.",
                "secrets must be a SecretsConfig instance, got int.",
            ],
        )

        # 4. Invalid install_path_mask types or relative paths caught by validate()
        with self.assertRaises(ConfigError) as cm_rel_mask:
            WorkspaceConfig(
                drift_root=Path("/workspace_bad_masks").resolve(),
                install_path_mask=Path("relative/install_mask"),
            )
        self.assertEqual(str(cm_rel_mask.exception), "install_path_mask must be an absolute Path when set.")

        ws_masks = WorkspaceConfig(drift_root=Path("/workspace_bad_masks_2").resolve())
        ws_masks.install_path_mask = 999  # type: ignore[assignment]
        with self.assertRaises(ConfigError) as cm_masks:
            ws_masks.validate()
        self.assertEqual(
            str(cm_masks.exception).splitlines(),
            [
                "install_path_mask must be a Path or None, got int.",
            ],
        )

    def test_render_engine_strict_suffix_and_table_entry_validation(self) -> None:
        """Verifies strict suffix typing and rejection of non-dict [render.<engine>] entries."""
        from drift.config.render_engine_config import (
            RenderEngineConfig,
            RenderEngineOverride,
            RenderEngineRegistry,
            parse_render_engine_overrides,
        )

        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp).resolve()

            # 1. None / omitted suffix defaults cleanly to "" on RenderEngineOverride, and raises on complete RenderEngineConfig
            ovr_omitted_suffix = RenderEngineOverride.from_dict("custom", {}, base_dir=base_dir)
            self.assertEqual(ovr_omitted_suffix.suffix, "")
            ovr_none_suffix = RenderEngineOverride.from_dict("custom", {"suffix": None}, base_dir=base_dir)
            self.assertEqual(ovr_none_suffix.suffix, "")
            with self.assertRaises(ConfigError):
                RenderEngineConfig.from_dict("custom", {"render_command": ["cat", "%s"]}, base_dir=base_dir)

            # 2. Non-string suffix values (int, bool, list) raise ConfigError instead of stringifying
            for bad_suffix in (123, True, ["j2"]):
                with self.assertRaises(ConfigError):
                    RenderEngineConfig.from_dict(
                        "custom",
                        {"render_command": ["cat", "%s"], "suffix": bad_suffix},
                        base_dir=base_dir,
                    )
                with self.assertRaises(ConfigError):
                    RenderEngineOverride.from_dict(
                        "custom",
                        {"suffix": bad_suffix},
                        base_dir=base_dir,
                    )

            # 3. Non-dict [render.<engine>] entries raise ConfigError instead of being silently ignored
            for bad_entry in ("not_a_table", 42, ["list"], True):
                with self.assertRaises(ConfigError) as cm_ovr:
                    parse_render_engine_overrides({"jinja2": bad_entry}, base_dir=base_dir)
                self.assertIn("Render engine 'jinja2' configuration must be a dictionary.", str(cm_ovr.exception))

                with self.assertRaises(ConfigError) as cm_reg:
                    RenderEngineRegistry.from_dict({"jinja2": bad_entry}, base_dir=base_dir)
                self.assertIn("Render engine 'jinja2' configuration must be a dictionary.", str(cm_reg.exception))

    def test_package_context_validation_and_package_config_tier_synchronization(self) -> None:
        """Verifies PackageContext boundary validation and PackageConfig <-> PackageHooks tier/ctx sync."""
        from drift.config.package_context import PackageContext
        from drift.config.package_hooks import HookSpec, PackageHooks
        from drift.core.constants import PackageTier

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()

            # 1. Empty package_name rejected immediately
            with self.assertRaises(ConfigError) as cm_empty_name:
                make_test_package_context("", drift_root=base)
            self.assertIn("PackageContext requires a non-empty string 'package_name'.", str(cm_empty_name.exception))

            # 1b. Relative workspace tier paths (source_dir, render_dir, install_dir, drift_root) rejected immediately
            for rel_field in ("source_dir", "render_dir", "install_dir", "drift_root"):
                with self.subTest(rel_field=rel_field):
                    kwargs_rel = {
                        "package_name": "ctx_rel",
                        "source_dir": base / "src" / "ctx_rel",
                        "render_dir": base / "render" / "ctx_rel",
                        "install_dir": base / "install" / "ctx_rel",
                        "target_dir": base / "target",
                        "drift_root": base,
                        rel_field: Path("relative/tier/path"),
                    }
                    with self.assertRaises(ConfigError) as cm_rel:
                        PackageContext(**kwargs_rel)  # type: ignore[arg-type]
                    self.assertIn(f"{rel_field} 'relative/tier/path' must be an absolute path for package 'ctx_rel'.", str(cm_rel.exception))

            # 2. Compound PackageContext validation collects path, type, and escaping subdir errors
            with self.assertRaises(ConfigError) as cm_ctx_multi:
                PackageContext(
                    package_name="ctx_bad",
                    source_dir="not_a_path",  # type: ignore[arg-type]
                    render_dir=Path("rel_render"),
                    install_dir=base / "install" / "ctx_bad",
                    target_dir=base / "target",
                    drift_root=base,
                    render_engines="not_a_registry",  # type: ignore[arg-type]
                    env_resolve="not_env_resolve",  # type: ignore[arg-type]
                    enable_render="yes",  # type: ignore[arg-type]
                    source_payload_subdir=Path("../escape"),
                )
            err_lines = str(cm_ctx_multi.exception).splitlines()
            self.assertIn("source_dir must be a Path for package 'ctx_bad', got str.", err_lines)
            self.assertIn("render_dir 'rel_render' must be an absolute path for package 'ctx_bad'.", err_lines)
            self.assertIn("render_engines must be a RenderEngineRegistry instance for package 'ctx_bad', got str.", err_lines)
            self.assertIn("env_resolve must be a EnvResolve instance for package 'ctx_bad', got str.", err_lines)
            self.assertIn("enable_render must be a bool instance for package 'ctx_bad', got str.", err_lines)
            self.assertTrue(any("source_payload_subdir" in line for line in err_lines))

            # 3. PackageConfig.create synchronizes hooks.ctx and hooks.tier when tier != hooks.tier,
            #    while canonical PackageConfig rejects desynchronized hooks.tier
            ctx_a = PackageContext(
                package_name="sync_pkg",
                source_dir=base / "src" / "sync_pkg",
                render_dir=base / "render" / "sync_pkg",
                install_dir=base / "install" / "sync_pkg",
                target_dir=base / "target",
                drift_root=base,
            )
            src_hooks = PackageHooks.from_dict(
                {"post_install": "drift_hooks/post.sh"},
                ctx=ctx_a,
                tier=PackageTier.SOURCE,
            )

            with self.assertRaises(ConfigError) as cm_direct_desync:
                PackageConfig(
                    PackageSectionConfig(name="sync_pkg"),
                    hooks=src_hooks,
                    ctx=ctx_a,
                    tier=PackageTier.INSTALL,
                )
            self.assertIn("hooks.tier 'source' must match PackageConfig.tier 'install'", str(cm_direct_desync.exception))

            pkg_install = PackageConfig.create(
                PackageSectionConfig(name="sync_pkg"),
                hooks=src_hooks,
                ctx=ctx_a,
                tier=PackageTier.INSTALL,
            )
            self.assertEqual(pkg_install.tier, PackageTier.INSTALL)
            self.assertEqual(pkg_install.hooks.tier, PackageTier.INSTALL)
            self.assertIs(pkg_install.hooks.ctx, pkg_install.ctx)
            self.assertEqual(
                pkg_install.hooks.get("post_install").commands[0].script_path,  # type: ignore[union-attr]
                base / "install" / "sync_pkg" / ".drift" / "hooks" / "post.sh",
            )

            # 4. with_context(..., tier=PackageTier.RENDER) rebinds both workspace paths and tier atomically
            ws_other = WorkspaceConfig(drift_root=base / "other_ws")
            pkg_rebound_render = pkg_install.with_context(
                PackageContext.create(package_name="sync_pkg", workspace_config=ws_other),
                tier=PackageTier.RENDER,
            )
            self.assertEqual(pkg_rebound_render.tier, PackageTier.RENDER)
            self.assertEqual(pkg_rebound_render.hooks.tier, PackageTier.RENDER)
            self.assertIs(pkg_rebound_render.hooks.ctx, pkg_rebound_render.ctx)
            self.assertEqual(
                pkg_rebound_render.hooks.get("post_install").commands[0].script_path,  # type: ignore[union-attr]
                ws_other.render_path / "sync_pkg" / ".drift" / "hooks" / "post.sh",
            )

            # 5. Direct post-construction desynchronization is caught by PackageConfig.validate()
            object.__setattr__(pkg_install, "tier", PackageTier.SOURCE)
            with self.assertRaises(ConfigError) as cm_desync:
                pkg_install.validate()
            self.assertIn("hooks.tier 'install' must match PackageConfig.tier 'source'", str(cm_desync.exception))

    def test_audit_regressions_cross_os_win_paths_multi_errors_and_rebind_identity(self) -> None:
        """Verifies cross-OS Windows hook path containment, sub-table multi-error aggregation, mutex, and identity short-circuiting."""
        from drift.config.package_hooks import HookCommand, HookCommandKind, HookSpec, PackageHooks
        from drift.config.render_engine_config import parse_render_engine_overrides

        ws = WorkspaceConfig(drift_root=Path("/tmp/audit_ws").resolve())

        # 1. Cross-OS [hooks.windows] path containment & partial-anchor rejection on any host OS
        for bad_win_cmd in (
            r"scripts\outside.ps1",
            r"\drift_hooks\rooted.ps1",
            r"C:drift_hooks\drive_rel.ps1",
            r"drift_hooks\..\escape.ps1",
            ".",
        ):
            with self.assertRaises(ConfigError, msg=f"Expected ConfigError for {bad_win_cmd!r}"):
                PackageConfig.from_dict(
                    {"package": {"name": "pkg_w"}, "hooks": {"windows": {"post_install": bad_win_cmd}}},
                    package_name="pkg_w",
                    workspace_config=ws,
                )

        # Valid absolute Windows path and valid drift_hooks\ path succeed cross-OS
        pkg_valid_win = PackageConfig.from_dict(
            {
                "package": {"name": "pkg_w"},
                "hooks": {
                    "windows": {
                        "post_install": r"C:\Tools\setup.ps1",
                        "pre_install": r"drift_hooks\pre.ps1",
                    }
                },
            },
            package_name="pkg_w",
            workspace_config=ws,
        )
        self.assertIsNotNone(pkg_valid_win)

        # 2. Sub-table & table multi-error aggregation in [hooks]
        with self.assertRaises(ConfigError) as cm_sub:
            PackageConfig.from_dict(
                {
                    "package": {"name": "pkg_multi"},
                    "hooks": {
                        "timeout": -5,
                        "probe": {
                            "tier": "source",
                            "failure_is_fatal": True,
                            "timeout": 0,
                            "preflight_check": 123,
                        },
                        "custom": {
                            "timeout": 10,
                            "bad_task": 999,
                        },
                    },
                },
                package_name="pkg_multi",
                workspace_config=ws,
            )
        msg_sub = str(cm_sub.exception)
        self.assertIn("'timeout' in [hooks]", msg_sub)
        self.assertIn("'tier' cannot be configured on lifecycle hook 'probe'", msg_sub)
        self.assertIn("'failure_is_fatal' is only supported on installation hooks", msg_sub)
        self.assertIn("must specify 'command'", msg_sub)
        self.assertIn("'timeout' in [hooks.probe]", msg_sub)
        self.assertIn("'preflight_check' in [hooks.probe]", msg_sub)
        self.assertIn("conflicts with reserved hook option 'timeout'", msg_sub)
        self.assertIn("custom.bad_task", msg_sub)

        # 3. [render] multi-error aggregation across multiple invalid engine overrides
        with self.assertRaises(ConfigError) as cm_render:
            parse_render_engine_overrides(
                {
                    "eng_a": {"suffix": "a.b"},
                    "eng_b": {"render_command": [123]},
                },
                base_dir=ws.drift_root,
            )
        self.assertIn("cannot contain dots", str(cm_render.exception))
        self.assertIn("eng_b", str(cm_render.exception))
        self.assertIn("render_command", str(cm_render.exception))

        # 4. HookCommand discriminated-union mutual-exclusivity check in HookCommand.validate()
        ctx = make_test_package_context("pkg_mutex", drift_root=ws.drift_root)
        with self.assertRaises(ConfigError) as cm_mutex:
            HookCommand(
                raw="echo",
                args=(),
                kind=HookCommandKind.SYSTEM_BINARY,
                tier=PackageTier.SOURCE,
                ctx=ctx,
                cwd=ctx.source_dir,
                binary_name="echo",
                external_path=Path("/bin/echo").resolve(),
            )
        self.assertIn("mutually exclusive", str(cm_mutex.exception))

        # 5. Identity short-circuiting on PackageContext and PackageConfig rebinding
        self.assertIs(ctx.with_render_dir(ctx.render_dir), ctx)
        self.assertIs(ctx.with_install_dir(ctx.install_dir), ctx)
        self.assertIs(pkg_valid_win.with_context(pkg_valid_win.ctx), pkg_valid_win)
        self.assertIs(pkg_valid_win.with_context(pkg_valid_win.ctx, tier=pkg_valid_win.tier), pkg_valid_win)

    def test_domain_validate_multi_error_chains(self) -> None:
        """Verifies pure functional validate() pipelines aggregate multiple independent field errors in one pass."""
        from drift.config.package_config import PackageDependency

        # 1. PackageDependency aggregates bad name + bad optional
        with self.assertRaises(ConfigError) as cm_dep:
            PackageDependency(name="", optional="no")  # type: ignore[arg-type]
        self.assertIn("PackageDependency.name", str(cm_dep.exception))
        self.assertIn("PackageDependency.optional", str(cm_dep.exception))

        # 2. SettingsConfig aggregates multiple invalid fields
        with self.assertRaises(ConfigError) as cm_settings:
            SettingsConfig(
                ensure_hooks_executable_in_src="yes",  # type: ignore[arg-type]
                rollback="auto",  # type: ignore[arg-type]
                hook_output_encoding="definitely_not_a_real_codec_xyz",
            )
        self.assertIn("ensure_hooks_executable_in_src", str(cm_settings.exception))
        self.assertIn("rollback under [settings] must be a RollbackPolicy", str(cm_settings.exception))
        self.assertIn("Unknown encoding 'definitely_not_a_real_codec_xyz'", str(cm_settings.exception))

        # 3. WorkspaceSectionConfig aggregates multiple invalid fields
        with self.assertRaises(ConfigError) as cm_ws_sec:
            WorkspaceSectionConfig(
                source_directory="not_a_path",  # type: ignore[arg-type]
                default_install_method="symlink",  # type: ignore[arg-type]
                hook_file=123,  # type: ignore[arg-type]
            )
        self.assertIn("source_directory must be a non-empty path", str(cm_ws_sec.exception))
        self.assertIn("default_install_method", str(cm_ws_sec.exception))
        self.assertIn("hook_file must be a Path", str(cm_ws_sec.exception))

        # 4. PackageSectionConfig aggregates multiple invalid fields
        with self.assertRaises(ConfigError) as cm_pkg_sec:
            PackageSectionConfig(
                name="",
                enable_render="yes",  # type: ignore[arg-type]
                install_method="copy",  # type: ignore[arg-type]
                target_directory=Path("/tmp").resolve(),
                fully_controlled_dirs=[Path("sub")],  # type: ignore[arg-type]
            )
        self.assertIn("Package config must have a non-empty 'name'", str(cm_pkg_sec.exception))
        self.assertIn("enable_render must be a boolean", str(cm_pkg_sec.exception))
        self.assertIn("Invalid install_method", str(cm_pkg_sec.exception))
        self.assertIn("fully_controlled_dirs must be a tuple", str(cm_pkg_sec.exception))

        # 5. PackageConfig aggregates multiple structural/alignment mismatches
        root = Path("/tmp/drift_multi_val").resolve()
        ctx_a = make_test_package_context("pkg_a", drift_root=root)
        ctx_b = make_test_package_context("pkg_b", drift_root=root)
        sec_b = PackageSectionConfig(
            name="pkg_b",
            install_method=InstallMethod.SYMLINK,
            target_directory=root / "target",
        )
        hooks_b = PackageHooks.create(ctx=ctx_b, tier=PackageTier.RENDER)
        with self.assertRaises(ConfigError) as cm_pkg:
            PackageConfig(
                package=sec_b,
                ctx=ctx_a,
                hooks=hooks_b,
                source_files=[Path("file.txt")],  # type: ignore[arg-type]
                render_engine_overrides=["bad"],  # type: ignore[arg-type]
                tier=PackageTier.SOURCE,
            )
        self.assertIn("hooks.ctx must match PackageConfig.ctx", str(cm_pkg.exception))
        self.assertIn("hooks.tier", str(cm_pkg.exception))
        self.assertIn("source_files must be a tuple", str(cm_pkg.exception))
        self.assertIn("render_engine_overrides must be a tuple", str(cm_pkg.exception))

    def test_package_name_mismatch_and_canonical_package_requirements_and_strict_booleans(self) -> None:
        """Verifies Q2B ([package.requirements] only), Q3A ([package] name match), Q8c (strict booleans), resolve_hybrid_path, and leading-dot candidate_template_names."""
        from pathlib import PureWindowsPath
        from drift.utils.path_utils import resolve_hybrid_path

        ws = WorkspaceConfig(Path("/tmp").resolve())

        # 1. Mismatched or invalid [package] name raises ConfigError
        with self.assertRaises(ConfigError) as cm_mismatch:
            PackageSectionConfig.from_dict({"name": "other_name"}, package_name="pkg_a", workspace_config=ws)
        self.assertIn("does not match package directory 'pkg_a'", str(cm_mismatch.exception))

        with self.assertRaises(ConfigError):
            PackageSectionConfig.from_dict({"name": "   "}, package_name="pkg_a", workspace_config=ws)
        with self.assertRaises(ConfigError):
            PackageSectionConfig.from_dict({"name": 123}, package_name="pkg_a", workspace_config=ws)

        # 2. Top-level [requirements] is rejected; [package.requirements] is canonical
        with self.assertRaises(ConfigError) as cm_top_req:
            PackageConfig.from_dict(
                {"package": {}, "requirements": {"os": ["linux"]}},
                package_name="pkg_a",
                workspace_config=ws,
            )
        self.assertIn("Unknown top-level package config section: 'requirements'", str(cm_top_req.exception))

        with self.assertRaises(ConfigError):
            PackageConfig.from_dict(
                {"package": {"requirements": False}},
                package_name="pkg_a",
                workspace_config=ws,
            )

        # 3. Strict boolean parsing on [package] flags and [packages.enable] (multi-error)
        for bad_field in ("enable_render", "enable_install", "sudo"):
            with self.assertRaises(ConfigError):
                PackageSectionConfig.from_dict({bad_field: "typo_bool"}, package_name="pkg_a", workspace_config=ws)
            with self.assertRaises(ConfigError):
                PackageSectionConfig.from_dict({bad_field: [1]}, package_name="pkg_a", workspace_config=ws)

        with self.assertRaises(ConfigError) as cm_ws_bool:
            WorkspaceConfig.from_dict(
                {
                    "workspace": {},
                    "packages": {"enable": {"DEFAULT": "bad_def", "nvim": "typo", "zsh": [True]}},
                },
                drift_root=ws.drift_root,
            )
        err_ws = str(cm_ws_bool.exception)
        self.assertIn("DEFAULT", err_ws)
        self.assertIn("nvim", err_ws)
        self.assertIn("zsh", err_ws)

        # 4. Leading-dot candidate_template_names round-trips with matches_filename & strip_suffix
        eng = RenderEngineConfig(name="envst", suffix="envst", render_command=("internal",))
        for dot_target in (".bashrc", ".drift_ignore", ".new.toml"):
            cands = eng.candidate_template_names(dot_target)
            self.assertIn(f"{dot_target}.envst", cands)
            for cand in cands:
                self.assertTrue(eng.matches_filename(cand))
                self.assertEqual(eng.strip_suffix(cand), dot_target)

        # 5. resolve_hybrid_path unit checks (relative, absolute, partially anchored Windows rejection)
        base = Path("/workspace/config").resolve()
        self.assertEqual(resolve_hybrid_path(Path("sub/a.toml"), base), base / "sub/a.toml")
        abs_target = Path("/etc/hosts").resolve()
        self.assertEqual(resolve_hybrid_path(abs_target, base), abs_target)
        for bad_win in (PureWindowsPath("/foo"), PureWindowsPath("\\bar"), PureWindowsPath("C:rel")):
            with self.assertRaises(ValueError) as cm_hyb:
                resolve_hybrid_path(bad_win, PureWindowsPath("C:\\ws"), field_desc="test_field", error_cls=ValueError)  # type: ignore[arg-type]
            self.assertIn("test_field", str(cm_hyb.exception))

    def test_q1a_to_q5a_config_utils_dependencies_fcd_and_hook_flags(self) -> None:
        """Regression suite for Q1A-Q5A:
        - Q1A: capture_config_error & partition_config_outcomes
        - Q2A: PackageDependencies.package_name, validate() self-dep/duplicate checks, with_package_name(),
               and PackageSectionConfig parent-child alignment
        - Q3A: check_bool_fields, check_field_types (bool rejected on int/float), check_duplicate_keys,
               and check_is_confined_relative_path
        - Q4A: resolve_options_hook_flags without force_live_run + AdoptOptions.get_hook_flags()
        - Q5A: HookExecFlags.with_overrides preserving _explicit_fields, FCD non-string / '.' / '..' rejection,
               and PackageConfig.from_dict rejecting non-Path source_files instead of silently filtering
        """
        import inspect
        from pathlib import PureWindowsPath
        from drift.hooks.lifecycle_hooks import HookExecFlags, resolve_options_hook_flags
        from drift.models.adopt_models import AdoptOptions
        from drift.utils.config_utils import (
            capture_config_error,
            check_bool_fields,
            check_duplicate_keys,
            check_field_types,
            partition_config_outcomes,
        )
        from drift.utils.path_utils import check_is_confined_relative_path

        # 1. Q1A: capture_config_error & partition_config_outcomes
        self.assertEqual(capture_config_error(lambda: 42), (42, None))

        def _raise_cfg() -> int:
            raise ConfigError("bad cfg")

        self.assertEqual(capture_config_error(_raise_cfg), (None, "bad cfg"))
        with self.assertRaises(ValueError):
            capture_config_error(lambda: (_ for _ in ()).throw(ValueError("non-config")))

        vals, errs = partition_config_outcomes([(10, None), (None, "e1"), (20, None), (None, "e2")])
        self.assertEqual(vals, (10, 20))
        self.assertEqual(errs, ("e1", "e2"))

        # 2. Q3A: check_is_confined_relative_path & validation combinators
        self.assertTrue(check_is_confined_relative_path(Path("."), allow_dot=True))
        self.assertFalse(check_is_confined_relative_path(Path("."), allow_dot=False))
        self.assertTrue(check_is_confined_relative_path(Path("sub/dir"), allow_dot=False))
        self.assertTrue(check_is_confined_relative_path(Path("a/../b"), allow_dot=False))
        self.assertFalse(check_is_confined_relative_path(Path(".."), allow_dot=True))
        self.assertFalse(check_is_confined_relative_path(Path("a/../../b"), allow_dot=True))
        self.assertFalse(check_is_confined_relative_path(PureWindowsPath("a\\..\\..\\b"), allow_dot=True))
        self.assertFalse(check_is_confined_relative_path(Path("/abs").resolve(), allow_dot=True))
        self.assertFalse(check_is_confined_relative_path(PureWindowsPath("C:rel"), allow_dot=True))

        class _DummyObj:
            flag_ok = True
            flag_bad = 1
            count = True  # bool must be rejected when expected is int or float!
            ratio = False
            opt_name = None

        dummy = _DummyObj()
        self.assertEqual(len(check_bool_fields(dummy, ("flag_ok", "flag_bad"), prefix="Dummy.")), 1)
        num_errs = check_field_types(dummy, (("count", int), ("ratio", float)), prefix="Dummy.")
        self.assertEqual(len(num_errs), 2)
        self.assertEqual(check_field_types(dummy, (("opt_name", str),), allow_none=True), ())
        self.assertEqual(
            check_duplicate_keys(("a", "b", "a", "c", "b"), lambda s: s, lambda k: f"dup:{k}"),
            ("dup:a", "dup:b"),
        )

        # 3. Q2A: PackageDependencies.validate(), with_package_name(), and PackageSectionConfig alignment
        with self.assertRaises(ConfigError) as cm_dup_anon:
            PackageDependencies(items=(PackageDependency("git"), PackageDependency("git", optional=True)))
        self.assertIn("Duplicate dependency 'git'.", str(cm_dup_anon.exception))

        with self.assertRaises(ConfigError) as cm_self_prog:
            PackageDependencies(items=(PackageDependency("nvim"),), package_name="nvim")
        self.assertIn("Package 'nvim' cannot depend on itself.", str(cm_self_prog.exception))

        with self.assertRaises(ConfigError):
            PackageDependencies.create([PackageDependency("nvim")], package_name="nvim")

        anon_deps = PackageDependencies.create([PackageDependency("git")])
        bound_deps = anon_deps.with_package_name("zsh")
        self.assertEqual(bound_deps.package_name, "zsh")
        self.assertIs(bound_deps.with_package_name("zsh"), bound_deps)
        with self.assertRaises(ConfigError):
            anon_deps.with_package_name("git")

        # Raw PackageSectionConfig catches self-dep even if dependencies.package_name == "" and rejects mismatched owner
        with self.assertRaises(ConfigError) as cm_sec_self:
            PackageSectionConfig(name="git", dependencies=anon_deps)
        self.assertIn("Package 'git' cannot depend on itself.", str(cm_sec_self.exception))

        with self.assertRaises(ConfigError) as cm_sec_owner:
            PackageSectionConfig(name="tmux", dependencies=bound_deps)
        self.assertIn("dependencies.package_name 'zsh' must match package name 'tmux'", str(cm_sec_owner.exception))

        # 4. Q4A + Q5A (#1): resolve_options_hook_flags signature & HookExecFlags.with_overrides
        self.assertNotIn("force_live_run", inspect.signature(resolve_options_hook_flags).parameters)

        explicit_dry = HookExecFlags(dry_run=True)
        self.assertTrue(AdoptOptions(dry_run=False, with_render=False, flags=explicit_dry).get_hook_flags().dry_run)
        self.assertFalse(AdoptOptions(dry_run=True, with_render=True, flags=explicit_dry).get_hook_flags().dry_run)

        custom_settings = SettingsConfig(
            hook_inject_non_interactive_envs=False,
            hook_output_encoding="ascii",
        )
        f_init = HookExecFlags(no_hooks=True)
        f_rebound = f_init.with_overrides(dry_run=True)
        self.assertIs(f_rebound.with_overrides(dry_run=True), f_rebound)
        self.assertEqual(set(f_rebound.explicit_dict().keys()), {"no_hooks", "dry_run"})
        f_resolved = HookExecFlags.resolve(f_rebound, settings=custom_settings)
        self.assertFalse(f_resolved.inject_non_interactive_envs)
        self.assertEqual(f_resolved.output_encoding, "ascii")
        with self.assertRaises(TypeError):
            f_init.with_overrides(nonexistent_flag=True)

        # 5. Q5A (#3): FCD non-string / '.' / '..' rejection & PackageConfig.from_dict strict source_files
        ws = WorkspaceConfig(Path("/tmp").resolve())
        with self.assertRaises(ConfigError) as cm_fcd_types:
            PackageSectionConfig.from_dict(
                {"fully_controlled_dirs": [123, "   "]},
                package_name="pkg_a",
                workspace_config=ws,
            )
        self.assertIn("fully_controlled_dirs[0]", str(cm_fcd_types.exception))
        self.assertIn("fully_controlled_dirs[1]", str(cm_fcd_types.exception))

        for bad_fcd in (Path("."), Path(".."), Path("themes/../../escape")):
            with self.assertRaises(ConfigError):
                PackageSectionConfig(name="pkg_a", fully_controlled_dirs=(bad_fcd,))

        # Plural 'fully_controlled_dirs' strictly requires a list (scalar strings rejected)
        with self.assertRaises(ConfigError):
            PackageSectionConfig.from_dict(
                {"fully_controlled_dirs": "themes"},
                package_name="pkg_a",
                workspace_config=ws,
            )

        # RenderEngineConfig / RenderEngineOverride.from_dict aggregate unknown-key and field errors
        for engine_cls in (RenderEngineConfig, RenderEngineOverride):
            with self.assertRaises(ConfigError) as cm_eng:
                engine_cls.from_dict(
                    "jinja",
                    {"unknown_opt": 1, "input_file": 123, "render_command": 456},
                    base_dir=ws.drift_root,
                )
            eng_err = str(cm_eng.exception)
            self.assertIn("Unknown option under render.jinja", eng_err)
            self.assertIn("input_file", eng_err)
            self.assertIn("render_command", eng_err)

        # P1-2: SecretsConfig.from_dict aggregates unknown-key and field errors in one pass
        from drift.config.secrets_config import SecretsConfig
        with self.assertRaises(ConfigError) as cm_sec:
            SecretsConfig.from_dict(
                {"unknown_sec_opt": 1, "decrypt_command": 123, "secrets_file": 456},
            )
        sec_err = str(cm_sec.exception)
        self.assertIn("Unknown option under [secrets]", sec_err)
        self.assertIn("decrypt_command", sec_err)
        self.assertIn("secrets_file", sec_err)

        with self.assertRaises(ConfigError):
            PackageConfig.from_dict(
                {"package": {}},
                package_name="pkg_a",
                workspace_config=ws,
                source_files=[None],  # type: ignore[list-item]
            )

    def test_cross_os_windows_abs_paths_in_base_hooks_and_partially_anchored_base_dir_msg(self) -> None:
        """Cross-OS regression tests for Windows CI bugs:
        1. `_check_raw_command_tokens_syntax` in `[hooks]` (`use_posix=True`) accepts Windows absolute paths
           (e.g. `C:/Users/test_user/hook.sh`, `//server/share/hook.sh`) while still rejecting `C:drive_rel.sh`,
           `scripts/outside.sh`, and POSIX/Windows partially-anchored paths in `[hooks.windows]`.
        2. `resolve_path_within_base_dir` reports `must be an absolute Path or relative path` on partially
           anchored `PureWindowsPath` inputs regardless of host OS.
        """
        from pathlib import PureWindowsPath
        from drift.config.hook_table_parser import _check_raw_command_tokens_syntax
        from drift.utils.config_utils import resolve_path_within_base_dir

        # 1. Base [hooks] (use_posix=True) accepts both POSIX and Windows absolute external paths
        for valid_abs in (
            "/usr/local/bin/hook.sh",
            "C:/Users/test_user/AppData/Local/Temp/ext_hook.sh",
            "D:/opt/scripts/post_install.py",
            "//fileserver/share/shared_hook.sh",
        ):
            with self.subTest(valid_abs=valid_abs):
                self.assertIsNone(
                    _check_raw_command_tokens_syntax(
                        (valid_abs, "--flag"),
                        hook_name="post_install",
                        package_name="pkg_x",
                        use_posix=True,
                    )
                )

        # Base [hooks] still rejects drive-relative / backslash-rooted paths and non-drift_hooks relative paths
        for bad_base_tok in ("C:drift_hooks/install.sh", r"\rooted\install.sh"):
            with self.subTest(bad_base_tok=bad_base_tok):
                base_err = _check_raw_command_tokens_syntax(
                    (bad_base_tok,),
                    hook_name="post_install",
                    package_name="pkg_x",
                    use_posix=True,
                )
                self.assertIsNotNone(base_err)
                self.assertIn("must be a relative or valid absolute Path", base_err or "")

        outside_rel_err = _check_raw_command_tokens_syntax(
            ("scripts/outside.sh",),
            hook_name="post_install",
            package_name="pkg_x",
            use_posix=True,
        )
        self.assertIsNotNone(outside_rel_err)
        self.assertIn("drift_hooks/", outside_rel_err or "")

        # [hooks.windows] (use_posix=False) strictly rejects POSIX-rooted, backslash-rooted, and drive-relative paths
        for bad_win_tok in ("/rooted/hook.ps1", r"\rooted\hook.ps1", r"C:drive_rel\hook.ps1"):
            with self.subTest(bad_win_tok=bad_win_tok):
                win_err = _check_raw_command_tokens_syntax(
                    (bad_win_tok,),
                    hook_name="post_install",
                    package_name="pkg_x",
                    use_posix=False,
                )
                self.assertIsNotNone(win_err)
                self.assertIn("must be a relative or valid absolute Path", win_err or "")

        # 2. resolve_path_within_base_dir emits canonical error message for partially anchored Windows paths
        win_base = PureWindowsPath("C:/workspace/config")
        for bad_part in (
            PureWindowsPath("/Users/test_user/sub/input.json"),
            PureWindowsPath(r"\rooted\input.json"),
            PureWindowsPath("C:drive_rel.json"),
        ):
            with self.subTest(bad_part=bad_part):
                with self.assertRaises(ConfigError) as cm_part:
                    resolve_path_within_base_dir(
                        bad_part,  # type: ignore[arg-type]
                        win_base,  # type: ignore[arg-type]
                        field_name="input_file",
                        context="for render engine 'test'",
                    )
                self.assertIn(
                    "input_file must be an absolute Path or relative path for render engine 'test'",
                    str(cm_part.exception),
                )

    def test_option_a_empty_and_dot_path_rejection_and_guard_alignment(self) -> None:
        """Verifies Option A empty/dot path rejections, portable tier dir anchors, and validate() guard alignment."""
        custom_target = Path("/custom_ws_target").resolve()
        ws = WorkspaceConfig(
            Path("/workspace").resolve(),
            workspace=WorkspaceSectionConfig(default_target_directory=custom_target),
        )

        # 1. Omitted target_directory inherits custom workspace default_target_directory
        pkg_inherited = PackageConfig.from_dict({"package": {"name": "demo"}}, package_name="demo", workspace_config=ws)
        self.assertEqual(pkg_inherited.package.target_directory, custom_target)
        self.assertEqual(pkg_inherited.ctx.target_dir, custom_target)

        # 2. Explicit target_directory / target_directory_windows / hook_file / source_directory empty or '.' rejections
        for bad_pkg_table in (
            {"target_directory": ""},
            {"target_directory": "   "},
            {"target_directory": "."},
            {"target_directory": Path(".")},
            {"target_directory_windows": ""},
            {"target_directory_windows": "."},
            {"target_directory_windows": Path(".")},
            {"source_directory": ""},
            {"source_directory": "   "},
            {"hook_file": ""},
            {"hook_file": "."},
            {"hook_file": Path(".")},
        ):
            with self.subTest(bad_pkg_table=bad_pkg_table):
                with self.assertRaises(ConfigError):
                    PackageConfig.from_dict({"package": bad_pkg_table}, package_name="demo", workspace_config=ws)

        # 3. Direct canonical model validate() guards align with docstrings
        with self.assertRaises(ConfigError):
            PackageSectionConfig(name="demo", target_directory=Path("."))
        with self.assertRaises(ConfigError):
            make_test_package_context("demo", drift_root=ws.drift_root, target_dir=Path("."))
        with self.assertRaises(ConfigError):
            WorkspaceSectionConfig(hook_file=Path("."))
        with self.assertRaises(ConfigError):
            PackageDependency(name="  zsh  ")
        with self.assertRaises(ConfigError):
            PackageDependency(name="zsh ")
        self.assertEqual(PackageDependency(name="zsh").name, "zsh")

        # 4. WorkspaceSectionConfig.from_dict rejects Windows-anchored tier directories even on POSIX
        for bad_tier in ("C:/abs_src", r"\rooted_src", "C:rel_src"):
            with self.subTest(bad_tier=bad_tier):
                with self.assertRaises(ConfigError):
                    WorkspaceSectionConfig.from_dict({"source_directory": bad_tier})

    def test_cross_os_foreign_package_paths_and_hooks(self) -> None:
        """Verifies OS-excluded packages validate foreign path syntax cleanly without crashing host Path binding."""
        custom_target = Path("/custom_ws_target").resolve()
        ws = WorkspaceConfig(
            Path("/workspace").resolve(),
            workspace=WorkspaceSectionConfig(default_target_directory=custom_target),
        )

        # 1. Linux-only package loaded on Windows (simulated via sys.platform='win32')
        linux_pkg_data = {
            "package": {
                "name": "systemd_units",
                "target_directory": "/etc/systemd/system",
                "hook_file": "/opt/hooks/systemd.py",
                "requirements": {"os": "linux"},
            },
            "hooks": {
                "post_install": "/usr/bin/systemctl daemon-reload",
                "custom": {"reload": "/usr/bin/systemctl reload demo"},
            },
        }
        with patch.object(sys, "platform", "win32"):
            pkg_win = PackageConfig.from_dict(linux_pkg_data, package_name="systemd_units", workspace_config=ws)
            self.assertEqual(pkg_win.package.target_directory, custom_target)
            self.assertIsNone(pkg_win.package.hook_file)
            self.assertEqual(len(pkg_win.hooks.specs), 0)
            self.assertIn("Host OS 'windows'", pkg_win.hooks.host_os_mismatch_reason or "")
            ok, reason = pkg_win.requirements.check_requirements(facts={"drift_os": "windows"})
            self.assertFalse(ok)
            self.assertIn("windows", reason or "")

            # Fail-fast guards prevent accidental use of unbound placeholders or hooks on excluded OS
            with self.assertRaises(ConfigError) as cm_target:
                pkg_win.get_target_directory()
            self.assertIn("Host OS 'windows' not in required list", str(cm_target.exception))
            with self.assertRaises(ConfigError) as cm_trigger:
                pkg_win.hooks.trigger("post_install")
            self.assertIn("Host OS 'windows' not in required list", str(cm_trigger.exception))
            with self.assertRaises(ConfigError) as cm_missing:
                pkg_win.hooks.check_missing_hooks()
            self.assertIn("Host OS 'windows' not in required list", str(cm_missing.exception))

            # PackageHooks.validate() rejects empty/non-str host_os_mismatch_reason or bound specs alongside mismatch reason
            with self.assertRaises(ConfigError):
                PackageHooks(ctx=pkg_win.ctx, host_os_mismatch_reason="   ")
            with self.assertRaises(ConfigError):
                PackageHooks(ctx=pkg_win.ctx, host_os_mismatch_reason=123)  # type: ignore[arg-type]
            valid_spec = HookSpec.create(
                hook_name="post_install",
                commands=(
                    HookCommand(
                        raw="echo hi",
                        args=("hi",),
                        kind=HookCommandKind.SYSTEM_BINARY,
                        tier=PackageTier.SOURCE,
                        ctx=pkg_win.ctx,
                        cwd=pkg_win.ctx.source_dir,
                        binary_name="echo",
                    ),
                ),
                tier=PackageTier.SOURCE,
                timeout=None,
                is_fatal=True,
                preflight_check=True,
                ctx=pkg_win.ctx,
            )
            with self.assertRaises(ConfigError):
                PackageHooks.create(
                    ctx=pkg_win.ctx,
                    specs={"post_install": valid_spec},
                    host_os_mismatch_reason="Host OS 'windows' not in required list: ('linux',)",
                )

            # Genuine syntax/config errors on the same Linux-only package still fail on Windows
            for bad_data in (
                {
                    "package": {"target_directory": "", "requirements": {"os": "linux"}},
                },
                {
                    "package": {"target_directory": ".", "requirements": {"os": "linux"}},
                },
                {
                    "package": {"target_directory_windows": "C:bad_rel", "requirements": {"os": "linux"}},
                },
                {
                    "package": {"requirements": {"os": "linux"}},
                    "hooks": {"post_install": "../escape.sh"},
                },
                {
                    "package": {"requirements": {"os": "linux"}},
                    "hooks": {"unknown_hook_key": "echo hi"},
                },
                {
                    "package": {"requirements": {"os": "linux"}},
                    "hooks": {"windows": {"post_install": "/posix_in_win_table.sh"}},
                },
            ):
                with self.subTest(bad_linux_pkg_on_win=bad_data):
                    with self.assertRaises(ConfigError):
                        PackageConfig.from_dict(bad_data, package_name="systemd_units", workspace_config=ws)

            # PackageRequirements predicate distinguishes valid POSIX absolute vs broken Windows paths on Windows
            linux_reqs = PackageRequirements(os=("linux",))
            self.assertTrue(
                linux_reqs.check_foreign_os_path_is_inactive_absolute("/etc/systemd", "target_directory", host_os="windows")
            )
            self.assertFalse(
                linux_reqs.check_foreign_os_path_is_inactive_absolute("C:bad", "target_directory", host_os="windows")
            )
            self.assertFalse(
                linux_reqs.check_foreign_os_path_is_inactive_absolute(r"\bad", "target_directory", host_os="windows")
            )

        # 2. Windows-only package loaded on POSIX (simulated via sys.platform='linux')
        win_pkg_data = {
            "package": {
                "name": "win_service",
                "target_directory": "C:/ProgramData/MyApp",
                "hook_file": "C:/tools/configure_pkg.py",
                "requirements": {"os": "windows"},
            },
            "hooks": {
                "post_install": "C:/Windows/System32/cmd.exe /c echo ok",
            },
        }
        with patch.object(sys, "platform", "linux"):
            pkg_posix = PackageConfig.from_dict(win_pkg_data, package_name="win_service", workspace_config=ws)
            self.assertEqual(pkg_posix.package.target_directory, custom_target)
            self.assertIsNone(pkg_posix.package.hook_file)
            self.assertEqual(len(pkg_posix.hooks.specs), 0)

            # Invalid Windows paths (State 2) on a Windows-only package still raise ConfigError on POSIX
            for bad_win_data in (
                {"package": {"target_directory": "/posix_rooted_bad", "requirements": {"os": "windows"}}},
                {"package": {"target_directory": "C:drive_rel_bad", "requirements": {"os": "windows"}}},
                {"package": {"hook_file": "C:drive_rel_hook.py", "requirements": {"os": "windows"}}},
                {"package": {"requirements": {"os": "windows"}}, "hooks": {"post_install": "C:bad_hook.bat"}},
            ):
                with self.subTest(bad_win_pkg_on_posix=bad_win_data):
                    with self.assertRaises(ConfigError):
                        PackageConfig.from_dict(bad_win_data, package_name="win_service", workspace_config=ws)

            # POSIX-peer package (os='darwin' on Linux) preserves valid PosixPath directly without
            # placeholder swap; only constructible when native pathlib.Path is PosixPath (os.name != 'nt').
            if os.name != "nt":
                darwin_pkg = PackageConfig.from_dict(
                    {"package": {"target_directory": "/Library/Application Support/Demo", "requirements": {"os": "darwin"}}},
                    package_name="mac_app",
                    workspace_config=ws,
                )
                self.assertEqual(darwin_pkg.package.target_directory, Path("/Library/Application Support/Demo"))
                self.assertEqual(len(darwin_pkg.hooks.specs), 0)


if __name__ == "__main__":
    unittest.main()




