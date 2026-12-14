"""Unit tests for strict state_registry.py parsing and top-level `syntax_version` across TOML schemas."""

import tempfile
import unittest
from pathlib import Path

from drift.config.package_config import PackageConfig, PackageSectionConfig
from drift.config.package_context import PackageContext
from drift.config.workspace_config import WorkspaceConfig
from drift.config.workspace_enable_edit import plan_workspace_enable_edit
from drift.core.constants import (
    CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
    CURRENT_STATE_REGISTRY_SYNTAX_VERSION,
    CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION,
    DRIFT_INTERNAL_DIR_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    SYNTAX_VERSION_KEY,
    InstallMethod,
    PackageTier,
    get_default_drift_workspace_toml_content,
    get_default_package_config_content,
    get_default_state_registry_content,
    set_test_mode,
)
from drift.core.exceptions import ConfigError
from drift.core.state_registry import (
    PackageState,
    StateRegistry,
    load_state_registry,
    parse_state_registry_content,
    save_state_registry,
)
from drift.primitives.workspace_check import ComponentStatus, check_state_registry
from drift.render.render_package import render_package
from drift.utils.config_utils import parse_syntax_version
from drift.utils.toml_utils import parse_toml


class TestStateRegistryAndSyntaxVersion(unittest.TestCase):
    """Probes strict state_registry validation and top-level `syntax_version` across all TOML configs."""

    def setUp(self) -> None:
        set_test_mode(True, enable_logging=False)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name).resolve()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_parse_syntax_version_boundaries(self) -> None:
        """Verifies strict integer parsing, bool rejection, default fallback, and newer/older diagnostics."""
        self.assertEqual(
            parse_syntax_version({}, supported_version=1, context="test", default_when_missing=1),
            1,
        )
        self.assertEqual(
            parse_syntax_version({SYNTAX_VERSION_KEY: 1}, supported_version=1, context="test"),
            1,
        )
        with self.assertRaises(ConfigError) as cm_missing:
            parse_syntax_version({}, supported_version=1, context="test")
        self.assertIn("Missing 'syntax_version'", str(cm_missing.exception))

        for bad_val in (None, True, False, 1.0, "1", [], {}):
            with self.assertRaises(ConfigError, msg=f"Should reject explicit {bad_val!r}"):
                parse_syntax_version(
                    {SYNTAX_VERSION_KEY: bad_val},
                    supported_version=1,
                    context="test",
                    default_when_missing=1,
                )

        for bad_container in ("not_a_mapping", 123, []):
            with self.assertRaises(ConfigError, msg=f"Should reject container {bad_container!r}"):
                parse_syntax_version(
                    bad_container,  # type: ignore[arg-type]
                    supported_version=1,
                    context="test",
                    default_when_missing=1,
                )

        for non_pos in (0, -1):
            with self.assertRaises(ConfigError) as cm_np:
                parse_syntax_version({SYNTAX_VERSION_KEY: non_pos}, supported_version=1, context="test")
            self.assertIn("positive integer", str(cm_np.exception))

        with self.assertRaises(ConfigError) as cm_newer:
            parse_syntax_version({SYNTAX_VERSION_KEY: 2}, supported_version=1, context="test")
        self.assertIn("Please upgrade Drift", str(cm_newer.exception))

        with self.assertRaises(ConfigError) as cm_older:
            parse_syntax_version({SYNTAX_VERSION_KEY: 1}, supported_version=2, context="test")
        self.assertIn("legacy", str(cm_older.exception))

    def test_state_registry_save_load_roundtrip_and_missing_version_default(self) -> None:
        """Verifies versioned state.toml round-trip, escaping, empty template, and omitted syntax_version default."""
        state_file = self.root / "install" / "state.toml"

        # 1. Missing file returns empty registry with syntax_version = 1
        empty_reg = load_state_registry(state_file)
        self.assertEqual(empty_reg.packages, {})
        self.assertEqual(empty_reg.syntax_version, CURRENT_STATE_REGISTRY_SYNTAX_VERSION)

        # 2. Saving empty registry emits canonical template with syntax_version = 1
        save_state_registry(empty_reg)
        self.assertEqual(state_file.read_text(encoding="utf-8"), get_default_state_registry_content())

        # 3. Saving populated registry (including dotted package key & paths) round-trips cleanly
        reg = StateRegistry(
            packages={
                "pkg.special": PackageState(
                    state="installed",
                    target_directory=self.root / "target dir",
                    last_deployed="2026-12-14T00:00:00",
                    install_method=InstallMethod.COPY,
                    deployed_files=[Path("dot-config/a.conf"), Path("b.txt")],
                    sudo=True,
                ),
                "pkg_staged": PackageState(state="staged"),
            },
            state_file=state_file,
        )
        reg.save()
        raw_text = state_file.read_text(encoding="utf-8")
        self.assertTrue(raw_text.startswith("syntax_version = 1\n"))

        reloaded = load_state_registry(state_file)
        self.assertEqual(reloaded.syntax_version, 1)
        self.assertEqual(reloaded.packages, reg.packages)
        self.assertTrue(reloaded.check_is_never_installed_staged("pkg_staged"))
        self.assertTrue(reloaded.check_has_been_deployed("pkg.special"))

        # 4. Existing unversioned state.toml defaults syntax_version to 1 and upgrades on save
        state_file.write_text(
            '[packages.nvim]\nstate = "installed"\ninstall_method = "symlink"\n',
            encoding="utf-8",
        )
        upgraded = load_state_registry(state_file)
        self.assertEqual(upgraded.syntax_version, 1)
        self.assertEqual(upgraded.get_package_state("nvim"), "installed")
        upgraded.save()
        self.assertIn("syntax_version = 1", state_file.read_text(encoding="utf-8"))

    def test_state_registry_rejects_legacy_flat_corrupt_and_invalid_entries(self) -> None:
        """Verifies state.toml fails fast with ConfigError on legacy flat entries, corrupt TOML, bad version, and multi-field errors."""
        # 1. Legacy flat string entry is rejected
        with self.assertRaises(ConfigError) as cm_legacy:
            parse_state_registry_content('[packages]\nnvim = "installed"\n')
        self.assertIn("legacy flat string entries are no longer supported", str(cm_legacy.exception))

        # 2. Corrupt TOML syntax and invalid UTF-8 bytes raise ConfigError (no silent empty fallback)
        state_file = self.root / "state_corrupt.toml"
        state_file.write_text("[packages.nvim\nstate = broken\n", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_state_registry(state_file)

        bad_utf8_file = self.root / "state_bad_utf8.toml"
        bad_utf8_file.write_bytes(b"\xff\xfe[packages]\n")
        with self.assertRaises(ConfigError):
            load_state_registry(bad_utf8_file)

        # 2b. Empty package key is rejected
        with self.assertRaises(ConfigError):
            parse_state_registry_content('syntax_version = 1\n[packages.""]\nstate = "installed"\n')

        # 3. Unsupported future syntax_version fails BEFORE unknown top-level section check
        with self.assertRaises(ConfigError) as cm_future:
            parse_state_registry_content("syntax_version = 2\n[future_table]\nfoo = 1\n")
        self.assertIn("syntax_version = 2", str(cm_future.exception))
        self.assertNotIn("Unknown", str(cm_future.exception))

        # 4. Top-level 'version' typo gets Did-You-Mean 'syntax_version' guidance
        with self.assertRaises(ConfigError) as cm_typo:
            parse_state_registry_content("version = 1\n[packages]\n")
        self.assertIn("Did you mean 'syntax_version'", str(cm_typo.exception))

        # 5. Multi-error aggregation across malformed package fields and multiple packages
        bad_toml = (
            "syntax_version = 1\n"
            "[packages.pkg_a]\n"
            'state = "bogus"\n'
            'install_method = "ftp"\n'
            'sudo = "yes"\n'
            "unknown_key = 1\n"
            "[packages.pkg_b]\n"
            'state = "installed"\n'
            "deployed_files = [123]\n"
        )
        with self.assertRaises(ConfigError) as cm_multi:
            parse_state_registry_content(bad_toml)
        err_text = str(cm_multi.exception)
        self.assertIn("pkg_a", err_text)
        self.assertIn("unknown_key", err_text)
        self.assertIn("Invalid 'state'", err_text)
        self.assertIn("Invalid 'install_method'", err_text)
        self.assertIn("Invalid 'sudo'", err_text)
        self.assertIn("pkg_b", err_text)
        self.assertIn("Invalid 'deployed_files'", err_text)

        # 6. check_state_registry reports legacy flat / bad version as BROKEN
        ws = WorkspaceConfig(drift_root=self.root)
        ws.install_path.mkdir(parents=True, exist_ok=True)
        (ws.install_path / "state.toml").write_text('[packages]\nlegacy_pkg = "installed"\n', encoding="utf-8")
        res_legacy = check_state_registry(self.root, ws)
        self.assertEqual(res_legacy.status, ComponentStatus.BROKEN)

        (ws.install_path / "state.toml").write_text("syntax_version = 99\n[packages]\n", encoding="utf-8")
        res_future = check_state_registry(self.root, ws)
        self.assertEqual(res_future.status, ComponentStatus.BROKEN)

    def test_workspace_config_syntax_version_templates_layers_and_enable_edit(self) -> None:
        """Verifies workspace syntax_version defaults, templates, layered .local.toml checks, and format-preserving edits."""
        # 1. Default template includes syntax_version = 1 and parses cleanly
        default_ws_text = get_default_drift_workspace_toml_content()
        self.assertIn("syntax_version = 1", default_ws_text)
        ws_from_default = WorkspaceConfig.from_dict(parse_toml(default_ws_text), drift_root=self.root, quiet=True)
        self.assertEqual(ws_from_default.syntax_version, CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION)

        # 2. Omitted syntax_version defaults to 1; future version checked BEFORE unknown sections
        ws_omitted = WorkspaceConfig.from_dict(
            {"workspace": {}, "packages": {"enable": {}}},
            drift_root=self.root,
            quiet=True,
        )
        self.assertEqual(ws_omitted.syntax_version, 1)

        with self.assertRaises(ConfigError) as cm_ws_future:
            WorkspaceConfig.from_dict(
                {"syntax_version": 2, "future_section": {}, "workspace": {}, "packages": {"enable": {}}},
                drift_root=self.root,
                quiet=True,
            )
        self.assertIn("syntax_version = 2", str(cm_ws_future.exception))

        with self.assertRaises(ConfigError) as cm_ws_typo:
            WorkspaceConfig.from_dict(
                {"version": 1, "workspace": {}, "packages": {"enable": {}}},
                drift_root=self.root,
                quiet=True,
            )
        self.assertIn("Did you mean 'syntax_version'", str(cm_ws_typo.exception))

        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=self.root, syntax_version=True)  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            WorkspaceConfig(drift_root=self.root, syntax_version=2)

        # 3. Layered files: local.toml cannot mask an unsupported base syntax_version, and bad local fails clearly
        cfg_dir = self.root / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        base_file = cfg_dir / "drift_workspace.toml"
        local_file = cfg_dir / "drift_workspace.local.toml"

        base_file.write_text("syntax_version = 2\n[workspace]\n[packages.enable]\n", encoding="utf-8")
        local_file.write_text("syntax_version = 1\n[packages.enable]\nfoo = true\n", encoding="utf-8")
        with self.assertRaises(ConfigError) as cm_base_bad:
            WorkspaceConfig.from_workspace_dir(self.root, quiet=True)
        self.assertIn("drift_workspace.toml", str(cm_base_bad.exception))

        base_file.write_text("syntax_version = 1\n[workspace]\n[packages.enable]\nDEFAULT = false\n", encoding="utf-8")
        local_file.write_text("syntax_version = 9\n[packages.enable]\nfoo = true\n", encoding="utf-8")
        with self.assertRaises(ConfigError) as cm_local_bad:
            WorkspaceConfig.from_workspace_dir(self.root, quiet=True)
        self.assertIn("drift_workspace.local.toml", str(cm_local_bad.exception))

        # 4. Format-preserving `drift enable` preserves top-level syntax_version = 1
        local_file.unlink()
        edit = plan_workspace_enable_edit(self.root, {"nvim": True}, local=False)
        self.assertIn("syntax_version = 1", edit.after_text)
        self.assertIn("nvim = true", edit.after_text)

    def test_package_config_syntax_version_templates_compile_and_layers(self) -> None:
        """Verifies package syntax_version defaults, templates, compiled .drift/drift_package.toml output, and local-layer guards."""
        # 1. Default template includes syntax_version = 1
        default_pkg_text = get_default_package_config_content("demo")
        self.assertIn("syntax_version = 1", default_pkg_text)

        ws = WorkspaceConfig(drift_root=self.root)
        parsed_default = PackageConfig.from_dict(
            parse_toml(default_pkg_text),
            package_name="demo",
            workspace_config=ws,
        )
        self.assertEqual(parsed_default.syntax_version, CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION)

        # 2. Omitted syntax_version defaults to 1; future version checked BEFORE unknown top sections
        pkg_omitted = PackageConfig.from_dict({"package": {}}, package_name="demo", workspace_config=ws)
        self.assertEqual(pkg_omitted.syntax_version, 1)

        with self.assertRaises(ConfigError) as cm_pkg_future:
            PackageConfig.from_dict(
                {"syntax_version": 3, "future_section": {}, "package": {}},
                package_name="demo",
                workspace_config=ws,
            )
        self.assertIn("syntax_version = 3", str(cm_pkg_future.exception))

        with self.assertRaises(ConfigError) as cm_pkg_typo:
            PackageConfig.from_dict(
                {"version": 1, "package": {}},
                package_name="demo",
                workspace_config=ws,
            )
        self.assertIn("Did you mean 'syntax_version'", str(cm_pkg_typo.exception))

        ctx = PackageContext.create("demo", workspace_config=ws)
        with self.assertRaises(ConfigError):
            PackageConfig.create(
                package=PackageSectionConfig(name="demo"),
                ctx=ctx,
                tier=PackageTier.SOURCE,
                syntax_version=False,  # type: ignore[arg-type]
            )

        # 3. Phase 1 compilation writes syntax_version = 1 into render/<pkg>/.drift/drift_package.toml
        pkg_src = self.root / "src" / "demo"
        pkg_src.mkdir(parents=True, exist_ok=True)
        target_dir = self.root.parent / "demo_target"
        target_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\ninstall_method = "copy"\ntarget_directory = "{target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        (pkg_src / "app.conf").write_text("k=1\n", encoding="utf-8")

        res = render_package(ws, pkg_src)
        self.assertTrue(res.is_success)
        compiled_toml = ws.render_path / "demo" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        compiled_text = compiled_toml.read_text(encoding="utf-8")
        self.assertTrue(compiled_text.startswith("syntax_version = 1\n"))
        self.assertEqual(PackageConfig.from_render_dir(ws.render_path / "demo", ws).syntax_version, 1)

        # 4. drift_package.local.toml cannot mask unsupported base syntax_version
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'syntax_version = 2\n[package]\ntarget_directory = "{target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        (pkg_src / "drift_package.local.toml").write_text(
            "syntax_version = 1\n[package]\nsudo = false\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError) as cm_pkg_layer:
            PackageConfig.from_source_dir(pkg_src, workspace_config=ws, silent=True)
        self.assertIn("drift_package.toml", str(cm_pkg_layer.exception))

    def test_load_head_state_registry_and_legacy_clone_syntax_version(self) -> None:
        """Verifies HEAD:state.toml provenance/errors, .envst.toml provenance, and legacy clone syntax_version."""
        import subprocess
        from drift.core.state_registry import load_head_state_registry
        from drift.primitives.workspace_clone import convert_legacy_dotfiles_repo

        # 1. HEAD:state.toml missing / empty -> empty StateRegistry; legacy/corrupt HEAD attributes HEAD:state.toml
        install_repo = self.root / "install_git"
        install_repo.mkdir()
        subprocess.run(["git", "init"], cwd=install_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=install_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=install_repo, check=True, capture_output=True)

        self.assertEqual(load_head_state_registry(install_repo).packages, {})

        head_state = install_repo / "state.toml"
        head_state.write_text('[packages]\nlegacy_pkg = "installed"\n', encoding="utf-8")
        subprocess.run(["git", "add", "state.toml"], cwd=install_repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "legacy state"], cwd=install_repo, check=True, capture_output=True)

        # Even if working-tree state.toml is valid, load_head_state_registry attributes error to HEAD:state.toml
        head_state.write_text(get_default_state_registry_content(), encoding="utf-8")
        with self.assertRaises(ConfigError) as cm_head:
            load_head_state_registry(install_repo)
        self.assertIn("HEAD:state.toml", str(cm_head.exception))

        # Valid committed HEAD:state.toml loads cleanly and preserves state_file path
        subprocess.run(["git", "add", "state.toml"], cwd=install_repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "valid state"], cwd=install_repo, check=True, capture_output=True)
        loaded_head = load_head_state_registry(install_repo)
        self.assertEqual(loaded_head.packages, {})
        self.assertEqual(loaded_head.state_file, head_state)

        # 2. .envst.toml workspace template with invalid syntax_version cites the template filename
        envst_ws = self.root / "envst_ws"
        (envst_ws / "config").mkdir(parents=True)
        (envst_ws / "config" / "drift_workspace.envst.toml").write_text(
            "syntax_version = 5\n[workspace]\n[packages.enable]\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError) as cm_envst:
            WorkspaceConfig.from_workspace_dir(envst_ws, quiet=True)
        self.assertIn("drift_workspace.envst.toml", str(cm_envst.exception))

        # 3. convert_legacy_dotfiles_repo emits syntax_version = 1 in generated drift_package.toml
        legacy_repo = self.root / "legacy_dotfiles"
        legacy_repo.mkdir()
        subprocess.run(["git", "init"], cwd=legacy_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=legacy_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=legacy_repo, check=True, capture_output=True)
        (legacy_repo / "dot-bashrc").write_text("export FOO=1\n", encoding="utf-8")
        convert_legacy_dotfiles_repo(legacy_repo, "legacy_dotfiles")
        generated_pkg = (legacy_repo / "src" / "legacy_dotfiles" / PACKAGE_CONFIG_FILE_NAME).read_text(encoding="utf-8")
        self.assertTrue(generated_pkg.startswith("syntax_version = 1\n"))


if __name__ == "__main__":
    unittest.main()
