"""Targeted unit and integration tests for Incremental Render Phase 1 & Phase 2.

Tests the declarative AST compilation, intermediate file rendering, variable stitching,
lifecycle hooks digestion, lockfile persistence, scoped pruning, and permissions.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from drift.core.constants import (
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_HOOKS_DIR_NAME,
    DRIFT_INTERNAL_RENDER_DIR_NAME,
    DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME,
    DRIFT_HOOKS_DIR_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_LOCAL_FILE_NAME,
    DEFAULT_PACKAGE_HOOK_FILE_NAME,
    PackageTier,
)
from drift.core.exceptions import ConfigError
from drift.config.workspace_config import WorkspaceConfig
from drift.config.package_config import PackageConfig
from drift.config.package_loader import load_package_config_from_source_dir
from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry
from drift.render.render_hooks import render_hooks
from drift.render.render_lock import RenderLockfile, RenderBucket
from drift.hooks.lifecycle_hooks import HookExecFlags, compile_source_hook_spec
from drift.render.render_package import render_package, _execute_phase3_payload, RenderOptions
from drift.core.file_action import FileActionType
from drift.primitives.plan_repo import preview_deploy, DeployOptions


class TestRenderPhase1AndPhase2(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

        # Workspace configuration layout
        self.config_dir = self.drift_root / "config"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.src_dir = self.drift_root / "src"
        self.src_dir.mkdir(parents=True, exist_ok=True)
        self.render_dir = self.drift_root / "render"
        self.render_dir.mkdir(parents=True, exist_ok=True)

        # Setup envsubst engine with a static env file in config/
        self.env_sh = self.config_dir / "env.sh"
        self.env_sh.write_text("export TEST_VAR='phase1_success'\n", encoding="utf-8")

        self.workspace_config = WorkspaceConfig(drift_root=self.drift_root)
        self.workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(
                name="envsubst",
                suffix="envst",
                input_file=self.env_sh,
                render_command=("bash", "-c", "source %i && envsubst < %s"),
            )
        ])

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    # =========================================================================
    # Phase 1: Package Configuration AST Compilation Tests
    # =========================================================================

    def test_package_config_template_rendering_in_drift_internal(self) -> None:
        """Verifies template configs render to .drift/render/ without tempdir, are merged & stitched,
        and written to .drift/drift_package.toml.
        """
        pkg_dir = self.src_dir / "my_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        # 1. Template drift_package.envst.toml
        (pkg_dir / "drift_package.envst.toml").write_text("""
        [package]
        name = "my_pkg"
        enable_render = true

        [env.override]
        greeting = "hello_${TEST_VAR}"
        """, encoding="utf-8")

        # 2. Local override drift_package.local.toml
        (pkg_dir / PACKAGE_CONFIG_LOCAL_FILE_NAME).write_text("""
        [package]
        target_directory = "custom_local"
        """, encoding="utf-8")

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)

        # Check in-memory PackageConfig
        self.assertEqual(pkg_config.name, "my_pkg")
        self.assertEqual(pkg_config.package.target_directory, Path("custom_local"))
        self.assertEqual(pkg_config.env_resolve.impact.restricted_env().get("greeting"), "hello_phase1_success")

        # Check intermediate rendered candidate file
        intermediate = (
            self.render_dir
            / "my_pkg"
            / DRIFT_INTERNAL_DIR_NAME
            / DRIFT_INTERNAL_RENDER_DIR_NAME
            / DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME
            / PACKAGE_CONFIG_FILE_NAME
        )
        self.assertTrue(intermediate.is_file())
        self.assertIn("hello_phase1_success", intermediate.read_text(encoding="utf-8"))

        # Check final stitched output file
        final_out = self.render_dir / "my_pkg" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        self.assertTrue(final_out.is_file())
        final_content = final_out.read_text(encoding="utf-8")
        self.assertIn("custom_local", final_content)

    def test_package_config_source_files_registration(self) -> None:
        """Verifies PackageConfig.source_files contains candidate source files AND drift_package.py."""
        pkg_dir = self.src_dir / "hook_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "hook_pkg"
        """, encoding="utf-8")

        hook_py = pkg_dir / DEFAULT_PACKAGE_HOOK_FILE_NAME
        hook_py.write_text("""
def configure_package(context):
    context.config.setdefault("env", {}).setdefault("override", {})["hook_ran"] = "true"
    return context.config
""", encoding="utf-8")

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        self.assertEqual(pkg_config.env_resolve.impact.restricted_env().get("hook_ran"), "true")

        # Source files must include drift_package.toml and drift_package.py
        registered_names = [p.name for p in pkg_config.source_files]
        self.assertIn(PACKAGE_CONFIG_FILE_NAME, registered_names)
        self.assertIn(DEFAULT_PACKAGE_HOOK_FILE_NAME, registered_names)

    def test_package_config_node_pruning(self) -> None:
        """Verifies obsolete drift_package.local.toml is pruned when no longer present."""
        pkg_dir = self.src_dir / "prune_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname = 'prune_pkg'\n", encoding="utf-8")
        local_cfg = pkg_dir / PACKAGE_CONFIG_LOCAL_FILE_NAME
        local_cfg.write_text("[package]\ntarget_directory = 'local_dir'\n", encoding="utf-8")

        # First run creates both in intermediate sandbox
        load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        local_rendered = (
            self.render_dir
            / "prune_pkg"
            / DRIFT_INTERNAL_DIR_NAME
            / DRIFT_INTERNAL_RENDER_DIR_NAME
            / DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME
            / PACKAGE_CONFIG_LOCAL_FILE_NAME
        )
        self.assertTrue(local_rendered.is_file())

        # Delete local config in src/
        local_cfg.unlink()

        # Second run: local_rendered must be pruned
        load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        self.assertFalse(local_rendered.exists())

    def test_package_config_lockfile_updated(self) -> None:
        """Verifies lockfile.config_hashes is updated on render."""
        pkg_dir = self.src_dir / "lock_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname = 'lock_pkg'\n", encoding="utf-8")

        load_package_config_from_source_dir(pkg_dir, self.workspace_config)

        pkg_render_dir = self.render_dir / "lock_pkg"
        lockfile = RenderLockfile.load_from_dir(pkg_render_dir)
        self.assertTrue(len(lockfile.config_hashes) > 0)

    def test_package_config_static_fallback(self) -> None:
        """Verifies workspace_config is required and dry_run=True avoids writing to render/."""
        pkg_dir = self.src_dir / "fallback_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "fallback_pkg"
        [env.override]
        foo = "bar"
        """, encoding="utf-8")

        with self.assertRaises(ConfigError):
            load_package_config_from_source_dir(pkg_dir, workspace_config=None)  # type: ignore[arg-type]

        pkg_config = load_package_config_from_source_dir(
            pkg_dir,
            workspace_config=WorkspaceConfig(self.drift_root),
            dry_run=True,
        )
        self.assertEqual(pkg_config.name, "fallback_pkg")
        self.assertEqual(pkg_config.env_resolve.impact.restricted_env().get("foo"), "bar")
        # render/ must not contain fallback_pkg when dry_run=True
        self.assertFalse((self.render_dir / "fallback_pkg").exists())

    # =========================================================================
    # Phase 2: Lifecycle Hooks AST Compilation Tests
    # =========================================================================

    def test_render_hooks_static_and_template(self) -> None:
        """Renders static .sh and template .sh.envst into .drift/hooks/."""
        pkg_dir = self.src_dir / "hook_render_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "hook_render_pkg"
        [hooks]
        post_install = "drift_hooks/post_install.sh"
        prepare_source = "drift_hooks/prepare_source.sh"
        """, encoding="utf-8")

        (hooks_src / "post_install.sh").write_text("#!/bin/bash\necho static\n", encoding="utf-8")
        (hooks_src / "prepare_source.envst.sh").write_text("#!/bin/bash\necho ${TEST_VAR}\n", encoding="utf-8")

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        res = render_hooks(pkg_config.hooks, self.workspace_config.render_cache, self.workspace_config.settings)

        self.assertGreaterEqual(res.rendered_count, 2)
        hooks_dest = self.render_dir / "hook_render_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        self.assertTrue((hooks_dest / "post_install.sh").is_file())
        self.assertTrue((hooks_dest / "prepare_source.sh").is_file())
        self.assertIn("phase1_success", (hooks_dest / "prepare_source.sh").read_text(encoding="utf-8"))

    def test_render_hooks_package_envs_scope(self) -> None:
        """Verifies template rendering inside render_hooks() receives package-defined environment variables."""
        pkg_dir = self.src_dir / "env_scope_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "env_scope_pkg"
        [env.override]
        custom_greeting = "from_pkg_env"
        [hooks]
        probe = "drift_hooks/probe.sh"
        """, encoding="utf-8")

        (hooks_src / "probe.envst.sh").write_text("#!/bin/bash\necho ${custom_greeting}\n", encoding="utf-8")

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        render_hooks(pkg_config.hooks, self.workspace_config.render_cache, self.workspace_config.settings)

        rendered_probe = self.render_dir / "env_scope_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "probe.sh"
        self.assertTrue(rendered_probe.is_file())
        self.assertIn("from_pkg_env", rendered_probe.read_text(encoding="utf-8"))

    def test_render_hooks_cache_hit(self) -> None:
        """Second call does 0 writes and skips all nodes."""
        pkg_dir = self.src_dir / "cache_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname = 'cache_pkg'\n", encoding="utf-8")
        (hooks_src / "run.sh").write_text("#!/bin/bash\necho 1\n", encoding="utf-8")

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        res1 = render_hooks(pkg_config.hooks, self.workspace_config.render_cache, self.workspace_config.settings)
        self.assertEqual(res1.rendered_count, 1)
        self.assertEqual(res1.skipped_count, 0)

        # Second call
        res2 = render_hooks(pkg_config.hooks, self.workspace_config.render_cache, self.workspace_config.settings)
        self.assertEqual(res2.rendered_count, 0)
        self.assertEqual(res2.skipped_count, 1)

    def test_render_hooks_pruning(self) -> None:
        """Deleting source hook prunes obsolete rendered hook in .drift/hooks/."""
        pkg_dir = self.src_dir / "prune_hook_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\nname = 'prune_hook_pkg'\n", encoding="utf-8")
        hook_file = hooks_src / "temp_hook.sh"
        hook_file.write_text("#!/bin/bash\necho temp\n", encoding="utf-8")

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        render_hooks(pkg_config.hooks, self.workspace_config.render_cache, self.workspace_config.settings)

        dest_hook = self.render_dir / "prune_hook_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "temp_hook.sh"
        self.assertTrue(dest_hook.is_file())

        # Delete source hook
        hook_file.unlink()

        # Second run must prune dest_hook
        res = render_hooks(pkg_config.hooks, self.workspace_config.render_cache, self.workspace_config.settings)
        self.assertFalse(dest_hook.exists())
        self.assertIn(dest_hook, res.pruned_paths)

    def test_ensure_configured_hook_permissions(self) -> None:
        """Chmods 0o755 on configured hooks and ignores unconfigured scripts."""
        if sys.platform == "win32":
            self.skipTest("POSIX file permissions not applicable on Windows")

        pkg_dir = self.src_dir / "perm_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "perm_pkg"
        [hooks]
        post_install = "drift_hooks/configured_hook.sh"
        """, encoding="utf-8")

        cfg_hook = hooks_src / "configured_hook.sh"
        cfg_hook.write_text("#!/bin/bash\n", encoding="utf-8")
        cfg_hook.chmod(0o644)

        uncfg_script = hooks_src / "helper_library.sh"
        uncfg_script.write_text("#!/bin/bash\n", encoding="utf-8")
        uncfg_script.chmod(0o644)

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        render_hooks(pkg_config.hooks, self.workspace_config.render_cache, self.workspace_config.settings)

        # Configured hook gets 0o755 in src/ by default (ensure_hooks_executable_in_src = True)
        self.assertTrue(bool(cfg_hook.stat().st_mode & 0o111))
        dest_cfg = self.render_dir / "perm_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "configured_hook.sh"
        self.assertTrue(bool(dest_cfg.stat().st_mode & 0o111))

        # Unconfigured helper should remain non-executable (0o644)
        dest_uncfg = self.render_dir / "perm_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "helper_library.sh"
        self.assertFalse(bool(dest_uncfg.stat().st_mode & 0o111))

    def test_ensure_configured_hook_permissions_opt_out(self) -> None:
        """Verifies ensure_hooks_executable_in_src=False preserves 0644 on src/ hooks while rendering 0755."""
        if sys.platform == "win32":
            self.skipTest("POSIX file permissions not applicable on Windows")

        from dataclasses import replace
        self.workspace_config.settings = replace(
            self.workspace_config.settings,
            ensure_hooks_executable_in_src=False,
        )

        pkg_dir = self.src_dir / "perm_opt_out"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "perm_opt_out"
        [hooks]
        post_install = "drift_hooks/my_hook.sh"
        """, encoding="utf-8")

        cfg_hook = hooks_src / "my_hook.sh"
        cfg_hook.write_text("#!/bin/bash\n", encoding="utf-8")
        cfg_hook.chmod(0o644)

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        render_hooks(pkg_config.hooks, self.workspace_config.render_cache, self.workspace_config.settings)

        # Source hook in src/ must remain untouched (0o644)
        self.assertFalse(bool(cfg_hook.stat().st_mode & 0o111))
        # Destination hook in render/ must still receive 0o755
        dest_cfg = self.render_dir / "perm_opt_out" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "my_hook.sh"
        self.assertTrue(bool(dest_cfg.stat().st_mode & 0o111))

    def test_resolve_hook_exec_path_integration(self) -> None:
        """Verifies integration with compile_source_hook_spec()."""
        pkg_dir = self.src_dir / "resolve_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "resolve_pkg"
        [hooks]
        post_install = "drift_hooks/my_post_install.sh"
        """, encoding="utf-8")

        hook_src_file = hooks_src / "my_post_install.envst.sh"
        hook_src_file.write_text("#!/bin/bash\necho done\n", encoding="utf-8")

        pkg_config = load_package_config_from_source_dir(pkg_dir, self.workspace_config)

        # Dry-run sandbox compilation compiles hook into ephemeral dir without touching real render/
        with pkg_config.hooks.render_sandbox(enabled=True) as (sandbox_hooks, sandbox_cache):
            sandbox_spec = compile_source_hook_spec(
                hooks=sandbox_hooks,
                spec=sandbox_hooks.specs["post_install"],
                render_cache=sandbox_cache,
            )
            sandbox_exec_path = sandbox_spec.commands[0].script_path
            assert sandbox_exec_path is not None
            self.assertTrue(sandbox_exec_path.is_file())
            self.assertNotEqual(sandbox_exec_path.parent, (self.render_dir / "resolve_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME))
        self.assertFalse((self.render_dir / "resolve_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME).exists())

        compiled_spec = compile_source_hook_spec(
            hooks=pkg_config.hooks,
            spec=pkg_config.hooks.specs["post_install"],
            render_cache=self.workspace_config.render_cache,
        )
        resolved_path = compiled_spec.commands[0].script_path
        expected_path = self.render_dir / "resolve_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "my_post_install.sh"

        assert resolved_path is not None
        self.assertEqual(resolved_path.resolve(), expected_path.resolve())
        self.assertTrue(resolved_path.is_file())

    def test_package_config_skip_identical_when_unchanged(self) -> None:
        """Verifies Phase 1 skips writing drift_package.toml when content matches, preserving mtime."""
        pkg_dir = self.src_dir / "skip_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        config_path = pkg_dir / PACKAGE_CONFIG_FILE_NAME
        config_path.write_text("""
        [package]
        name = "skip_pkg"
        target_directory = "initial_target"
        """, encoding="utf-8")

        # 1. First run: writes configuration
        load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        rendered_cfg = self.render_dir / "skip_pkg" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        self.assertTrue(rendered_cfg.is_file())
        initial_mtime = rendered_cfg.stat().st_mtime_ns

        # 2. Second run without changes: content matches, write skipped, mtime invariant
        load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        second_mtime = rendered_cfg.stat().st_mtime_ns
        self.assertEqual(initial_mtime, second_mtime)

        # 3. Third run with source modification: content differs, updates file and mtime
        config_path.write_text("""
        [package]
        name = "skip_pkg"
        target_directory = "updated_target"
        """, encoding="utf-8")
        load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        third_mtime = rendered_cfg.stat().st_mtime_ns
        self.assertNotEqual(initial_mtime, third_mtime)
        self.assertIn("updated_target", rendered_cfg.read_text(encoding="utf-8"))

    def test_package_config_dry_run_cache_isolation_and_no_render_cache_pollution(self) -> None:
        """Verifies Phase 1 dry_run=True uses an isolated RenderCache and does not pollute workspace render_cache."""
        pkg_dir = self.src_dir / "pkg_dry_iso"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        (pkg_dir / "drift_package.envst.toml").write_text("""
        [package]
        name = "pkg_dry_iso"
        enable_render = true

        [env.override]
        val = "${TEST_VAR}"
        """, encoding="utf-8")

        initial_cache_entries = len(self.workspace_config.render_cache._cache)
        pkg_cfg = load_package_config_from_source_dir(pkg_dir, self.workspace_config, dry_run=True)
        self.assertEqual(pkg_cfg.name, "pkg_dry_iso")
        self.assertEqual(pkg_cfg.env_resolve.impact.restricted_env().get("val"), "phase1_success")

        # Workspace render_cache must remain uncontaminated
        self.assertEqual(len(self.workspace_config.render_cache._cache), initial_cache_entries)
        # Render destination in real workspace must not exist
        real_rendered_cfg = self.render_dir / "pkg_dry_iso" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        self.assertFalse(real_rendered_cfg.exists())

    def test_render_dry_run_and_plan_with_engine_inputs_cache_hits_two_pass(self) -> None:
        """Exhaustively tests that dry-run rendering and deployment planning achieve 100% cache hits
        on templated packages that depend on engine inputs (two-pass cold vs warm idempotency).
        """
        with tempfile.TemporaryDirectory(prefix="host_target_") as host_tmp:
            target_dir = Path(host_tmp) / "target_pkg"
            target_dir.mkdir(parents=True, exist_ok=True)

            pkg_dir = self.src_dir / "pkg_templated"
            pkg_dir.mkdir(parents=True, exist_ok=True)

            # 1. Package config templated with envsubst
            (pkg_dir / "drift_package.envst.toml").write_text(f"""
            [package]
            name = "pkg_templated"
            enable_render = true
            target_directory = "{target_dir.as_posix()}"
            """, encoding="utf-8")

            # 2. Package payload file templated with envsubst
            (pkg_dir / "app.envst.conf").write_text("setting=${TEST_VAR}\n", encoding="utf-8")

            # ---------------------------------------------------------------------
            # Pass 1: Cold Mutation Pass (drift render)
            # ---------------------------------------------------------------------
            cold_res = render_package(self.workspace_config, pkg_dir, options=RenderOptions(dry_run=False))
            self.assertTrue(cold_res.is_success)
            self.assertEqual(cold_res.status, "SUCCESS")

            # Check rendered artifacts on disk
            rendered_app = self.render_dir / "pkg_templated" / "app.conf"
            self.assertTrue(rendered_app.is_file())
            self.assertEqual(rendered_app.read_text(encoding="utf-8"), "setting=phase1_success\n")

            # ---------------------------------------------------------------------
            # Pass 2: Warm Dry-Run Pass (drift render -nv)
            # ---------------------------------------------------------------------
            warm_dry_res = render_package(self.workspace_config, pkg_dir, options=RenderOptions(dry_run=True))
            self.assertTrue(warm_dry_res.is_success)
            self.assertEqual(warm_dry_res.status, "UP_TO_DATE")

            # All actions must be SKIP_IDENTICAL, zero RENDER_ITEM or UPDATE_COPY
            for action in warm_dry_res.actions:
                self.assertEqual(
                    action.action_type,
                    FileActionType.SKIP_IDENTICAL,
                    f"Expected SKIP_IDENTICAL but got {action.action_type} for {action.dst_path}",
                )

            # ---------------------------------------------------------------------
            # Pass 3: Ephemeral Plan Sandbox Pass (drift plan -v)
            # ---------------------------------------------------------------------
            self.workspace_config.packages_enable["pkg_templated"] = True
            preview = preview_deploy(
                self.workspace_config,
                target_pkgs=["pkg_templated"],
                options=DeployOptions(dry_run=True, verbose=True),
            )
            self.assertEqual(preview.status, "SUCCESS")
            pkg_preview = preview.package_previews.get("pkg_templated")
            self.assertIsNotNone(pkg_preview)
            assert pkg_preview is not None
            self.assertIsNotNone(pkg_preview.render_plan)
            assert pkg_preview.render_plan is not None
            self.assertEqual(pkg_preview.render_plan.status, "UP_TO_DATE")

            for action in pkg_preview.render_plan.actions:
                self.assertEqual(
                    action.action_type,
                    FileActionType.SKIP_IDENTICAL,
                    f"Expected SKIP_IDENTICAL in plan render phase but got {action.action_type} for {action.dst_path}",
                )

    def test_package_context_rebinding_and_hook_render_sandbox(self) -> None:
        """Verifies PackageConfig.with_context / PackageContext.with_render_dir and
        PackageHooks.render_sandbox redirect hook and payload compilation into an isolated directory
        without polluting canonical render/ or workspace render_cache.
        """
        from drift.render.render_cache import RenderCache

        pkg_dir = self.src_dir / "override_pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_dir / "drift_package.envst.toml").write_text("""
        [package]
        name = "override_pkg"
        enable_render = true
        [env.override]
        pkg_var = "override_val_${TEST_VAR}"
        [hooks]
        post_install = "drift_hooks/post.sh"
        """, encoding="utf-8")

        (hooks_src / "post.envst.sh").write_text("#!/bin/bash\necho ${pkg_var}\n", encoding="utf-8")
        (pkg_dir / "config.envst.txt").write_text("val=${pkg_var}\n", encoding="utf-8")
        (pkg_dir / "static.txt").write_text("static_content\n", encoding="utf-8")

        with tempfile.TemporaryDirectory(prefix="override_render_") as tmp_override:
            initial_cache_len = len(self.workspace_config.render_cache._cache)
            isolated_cache = RenderCache()

            # 1. PackageContext rebinding via with_context + PackageContext.with_render_dir
            pkg_cfg = PackageConfig.from_source_dir(pkg_dir, self.workspace_config, dry_run=True)
            self.assertIs(pkg_cfg.ctx, pkg_cfg.hooks.ctx)
            self.assertEqual(pkg_cfg.get_source_directory_to_render(), pkg_dir)
            self.assertEqual(pkg_cfg.get_render_engines(), pkg_cfg.ctx.render_engines)
            self.assertFalse((self.render_dir / "override_pkg").exists())

            override_dir = Path(tmp_override).resolve() / "override_pkg"
            rebound_dir_cfg = pkg_cfg.with_context(pkg_cfg.ctx.with_render_dir(override_dir))
            self.assertEqual(rebound_dir_cfg.ctx.render_dir, override_dir)
            self.assertIs(rebound_dir_cfg.ctx, rebound_dir_cfg.hooks.ctx)
            with rebound_dir_cfg.package_envs():
                _, _, rendered_files, copied_files = _execute_phase3_payload(
                    rebound_dir_cfg,
                    isolated_cache,
                    RenderOptions(dry_run=False),
                    HookExecFlags(),
                )
            self.assertIn("config.txt", rendered_files)
            self.assertIn("static.txt", copied_files)
            self.assertEqual((override_dir / "config.txt").read_text(encoding="utf-8"), "val=override_val_phase1_success\n")
            self.assertEqual((override_dir / "static.txt").read_text(encoding="utf-8"), "static_content\n")
            self.assertFalse((self.render_dir / "override_pkg").exists())
            self.assertEqual(len(self.workspace_config.render_cache._cache), initial_cache_len)

            # 2. Scoped pkg_cfg.hooks.render_sandbox(enabled=True / False)
            with pkg_cfg.hooks.render_sandbox(enabled=False, render_cache=isolated_cache) as (noop_hooks, noop_cache):
                self.assertIs(noop_hooks, pkg_cfg.hooks)
                self.assertIs(noop_cache, isolated_cache)

            with pkg_cfg.hooks.render_sandbox(enabled=True) as (ephemeral_hooks, ephemeral_cache):
                ephemeral_render_dir = ephemeral_hooks.ctx.render_dir
                self.assertNotEqual(ephemeral_render_dir, pkg_cfg.ctx.render_dir)
                self.assertIsNot(ephemeral_cache, self.workspace_config.render_cache)
                ephemeral_cfg = pkg_cfg.with_context(ephemeral_hooks.ctx)
                with ephemeral_cfg.package_envs():
                    _execute_phase3_payload(
                        ephemeral_cfg,
                        ephemeral_cache,
                        RenderOptions(dry_run=False),
                        HookExecFlags(),
                    )
                self.assertTrue((ephemeral_render_dir / "config.txt").is_file())
            self.assertFalse(ephemeral_render_dir.exists())

            # 3. INSTALL tier rebinding via with_context + PackageContext.with_install_dir
            sandbox_install_base = Path(tmp_override).resolve() / "sandbox_install"
            install_rebound = pkg_cfg.with_context(
                pkg_cfg.ctx.with_install_dir(sandbox_install_base / "override_pkg"),
                tier=PackageTier.INSTALL,
            )
            self.assertEqual(install_rebound.ctx.install_dir, sandbox_install_base / "override_pkg")
            self.assertEqual(install_rebound.hooks.pkg_tier_dir, sandbox_install_base / "override_pkg")

            # 4. Regression: dry_run=True render_package must NOT pollute workspace_config.render_cache
            dry_res = render_package(self.workspace_config, pkg_dir, options=RenderOptions(dry_run=True))
            self.assertTrue(dry_res.is_success)
            self.assertFalse((self.render_dir / "override_pkg").exists())
            self.assertEqual(len(self.workspace_config.render_cache._cache), initial_cache_len)

            live_res = render_package(self.workspace_config, pkg_dir, options=RenderOptions(dry_run=False))
            self.assertTrue(live_res.is_success)
            self.assertEqual(live_res.status, "SUCCESS")
            self.assertTrue((self.render_dir / "override_pkg" / "config.txt").is_file())
            self.assertTrue(
                (self.render_dir / "override_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "post.sh").is_file()
            )

    def test_render_hooks_and_compile_source_hook_spec_no_cache_cold_warm_force(self) -> None:
        """Verifies two-pass cold/warm caching and no_cache=True force recompilation for hook rendering."""
        from drift.hooks.lifecycle_hooks import HookExecFlags, execute_source_hook_spec
        from drift.render.render_hooks import render_hooks

        pkg_name = "hook_cache_pkg"
        pkg_src = self.src_dir / pkg_name
        (pkg_src / "drift_hooks").mkdir(parents=True, exist_ok=True)
        (pkg_src / "drift_hooks" / "pre.py.envst").write_text(
            "import pathlib\npathlib.Path('marker.txt').write_text('${HOOK_VAL}', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_name}"\n\n[env.override]\nHOOK_VAL = "cached_ok"\n\n'
            f'[hooks]\nprepare_source = "drift_hooks/pre.py"\n',
            encoding="utf-8",
        )

        pkg_cfg = PackageConfig.from_source_dir(pkg_src, self.workspace_config)
        cache = self.workspace_config.render_cache

        # Pass 1 (Cold): renders input_file + hook script (2 nodes), skips 0
        res_cold = render_hooks(
            pkg_cfg.hooks,
            cache,
            settings=self.workspace_config.settings,
            no_cache=False,
        )
        self.assertEqual(res_cold.rendered_count, 2)
        self.assertEqual(res_cold.skipped_count, 0)

        # Pass 2 (Warm / Idempotent): input_file hits in-memory RenderCache (CachedNode) and hook hits lockfile (1 skip, 0 renders)
        res_warm = render_hooks(
            pkg_cfg.hooks,
            cache,
            settings=self.workspace_config.settings,
            no_cache=False,
        )
        self.assertEqual(res_warm.rendered_count, 0)
        self.assertEqual(res_warm.skipped_count, 1)

        # Pass 3 (Forced via no_cache=True): bypasses cache and re-renders both nodes (2)
        res_forced = render_hooks(
            pkg_cfg.hooks,
            cache,
            settings=self.workspace_config.settings,
            no_cache=True,
        )
        self.assertEqual(res_forced.rendered_count, 2)
        self.assertEqual(res_forced.skipped_count, 0)

        # Also verify execute_source_hook_spec forwards exec_flags.no_cache cleanly
        spec = pkg_cfg.hooks.prepare_source
        assert spec is not None
        with pkg_cfg.package_envs():
            hook_res = execute_source_hook_spec(
                pkg_cfg.hooks,
                spec,
                render_cache=cache,
                flags=HookExecFlags(no_cache=True, streaming=False),
            )
        self.assertEqual(hook_res.status, "SUCCESS")

    def test_render_package_unifies_phase1_phase2_driftignore_and_write_cache_two_pass(self) -> None:
        """Verifies render_package merges Phase 1, Phase 2, .drift_ignore, Phase 3, and WRITE_CACHE with two-pass idempotency."""
        from drift.core.constants import RENDER_LOCK_FILE_NAME, DRIFT_IGNORE_FILE_NAME
        from drift.hooks.lifecycle_hooks import HookExecFlags

        pkg_src = self.src_dir / "pkg_unified"
        hooks_src = pkg_src / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_unified"\nenable_render = true\n\n[env.default]\nGREET = "v1"\n\n[hooks]\npost_install = "drift_hooks/h_static.sh"\n',
            encoding="utf-8",
        )
        (hooks_src / "h_static.sh").write_text("#!/bin/sh\necho static\n", encoding="utf-8")
        (hooks_src / "h_tmpl.envst.sh").write_text("#!/bin/sh\necho ${GREET}\n", encoding="utf-8")
        (pkg_src / DRIFT_IGNORE_FILE_NAME).write_text("^.*\\.bak$\n", encoding="utf-8")
        (pkg_src / "payload.txt").write_text("hello\n", encoding="utf-8")

        render_pkg = self.render_dir / "pkg_unified"
        # Pass 1 (Cold)
        cold_res = render_package(self.workspace_config, pkg_src, options=RenderOptions(dry_run=False, silent=True))
        self.assertEqual(cold_res.status, "SUCCESS")
        by_dst = {a.dst_path: a.action_type for a in cold_res.actions if a.dst_path is not None}
        self.assertEqual(
            by_dst[render_pkg / ".drift/render/package/drift_package.toml"],
            FileActionType.CREATE_COPY,
        )
        self.assertEqual(
            by_dst[render_pkg / ".drift/drift_package.toml"],
            FileActionType.WRITE_CONFIG,
        )
        self.assertEqual(
            by_dst[render_pkg / ".drift/hooks/h_static.sh"],
            FileActionType.CREATE_COPY,
        )
        self.assertEqual(
            by_dst[render_pkg / ".drift/hooks/h_tmpl.sh"],
            FileActionType.RENDER_ITEM,
        )
        self.assertEqual(
            by_dst[render_pkg / ".drift/.drift_ignore"],
            FileActionType.CREATE_COPY,
        )
        self.assertEqual(
            by_dst[render_pkg / "payload.txt"],
            FileActionType.CREATE_COPY,
        )
        self.assertEqual(
            by_dst[render_pkg / ".drift" / RENDER_LOCK_FILE_NAME],
            FileActionType.WRITE_CACHE,
        )
        # Every physical dst_path appears once (zero duplicate entries across phases)
        dst_list = [a.dst_path for a in cold_res.actions if a.dst_path is not None]
        self.assertEqual(len(dst_list), len(set(dst_list)))

        # Pass 2 (Warm dry-run AND warm live): 100% SKIP_IDENTICAL including render_lock.json
        for is_dry in (True, False):
            warm_res = render_package(
                self.workspace_config,
                pkg_src,
                options=RenderOptions(dry_run=is_dry, silent=True),
            )
            self.assertEqual(warm_res.status, "UP_TO_DATE")
            self.assertTrue(all(a.action_type == FileActionType.SKIP_IDENTICAL for a in warm_res.actions))

        # Pass 3: .drift_ignore-only update -> UPDATE_COPY on .drift/.drift_ignore, lockfile stays SKIP_IDENTICAL
        (pkg_src / DRIFT_IGNORE_FILE_NAME).write_text("^.*\\.tmp$\n", encoding="utf-8")
        ig_dry = render_package(self.workspace_config, pkg_src, options=RenderOptions(dry_run=True, silent=True))
        mut_ig_dry = {a.dst_path: a.action_type for a in ig_dry.actions if a.action_type != FileActionType.SKIP_IDENTICAL}
        self.assertEqual(mut_ig_dry, {render_pkg / ".drift/.drift_ignore": FileActionType.UPDATE_COPY})

        ig_live = render_package(self.workspace_config, pkg_src, options=RenderOptions(dry_run=False, silent=True))
        mut_ig_live = {a.dst_path: a.action_type for a in ig_live.actions if a.action_type != FileActionType.SKIP_IDENTICAL}
        self.assertEqual(mut_ig_live, {render_pkg / ".drift/.drift_ignore": FileActionType.UPDATE_COPY})

        # Pass 4: .drift_ignore deletion -> DELETE_ITEM on .drift/.drift_ignore
        (pkg_src / DRIFT_IGNORE_FILE_NAME).unlink()
        ig_del = render_package(self.workspace_config, pkg_src, options=RenderOptions(dry_run=False, silent=True))
        mut_ig_del = {a.dst_path: a.action_type for a in ig_del.actions if a.action_type != FileActionType.SKIP_IDENTICAL}
        self.assertEqual(mut_ig_del, {render_pkg / ".drift/.drift_ignore": FileActionType.DELETE_ITEM})

        # Pass 5: prepare_source dynamically updating drift_package.local.toml and drift_hooks/gen.sh
        prep_script = hooks_src / "prep.sh"
        local_cfg = pkg_src / PACKAGE_CONFIG_LOCAL_FILE_NAME
        gen_hook = hooks_src / "gen.sh"
        prep_script.write_text(
            f'#!/bin/sh\necho \'[env.override]\nGREET = "from_prep"\' > "{local_cfg.as_posix()}"\n'
            f'printf "#!/bin/sh\\necho gen\\n" > "{gen_hook.as_posix()}"\n',
            encoding="utf-8",
        )
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_unified"\nenable_render = true\n\n[env.default]\nGREET = "v1"\n\n'
            '[hooks]\nprepare_source = "drift_hooks/prep.sh"\npost_install = "drift_hooks/h_static.sh"\n',
            encoding="utf-8",
        )
        prep_res = render_package(
            self.workspace_config,
            pkg_src,
            options=RenderOptions(dry_run=False, silent=True, flags=HookExecFlags(no_hooks=False, streaming=False)),
        )
        self.assertEqual(prep_res.status, "SUCCESS")
        prep_by_dst = {a.dst_path: a.action_type for a in prep_res.actions if a.dst_path is not None}
        self.assertEqual(prep_by_dst[render_pkg / ".drift/render/package/drift_package.local.toml"], FileActionType.CREATE_COPY)
        self.assertEqual(prep_by_dst[render_pkg / ".drift/hooks/gen.sh"], FileActionType.CREATE_COPY)
        self.assertEqual(prep_by_dst[render_pkg / ".drift/drift_package.toml"], FileActionType.WRITE_CONFIG)
        self.assertEqual(prep_by_dst[render_pkg / ".drift" / RENDER_LOCK_FILE_NAME], FileActionType.WRITE_CACHE)
        self.assertIn("from_prep", (render_pkg / ".drift/hooks/h_tmpl.sh").read_text(encoding="utf-8"))

    def test_render_hooks_newly_configured_hook_bypasses_warm_render_cache_and_updates_lockfile(self) -> None:
        """Verifies promoting an existing 0644 script in drift_hooks/ into [hooks] bypasses warm RenderCache,
        plans UPDATE_COPY in dry-run, applies 0755 inside DAG digestion, and converges to SKIP_IDENTICAL on Pass 2.
        """
        if sys.platform == "win32":
            self.skipTest("POSIX file permissions not applicable on Windows")

        from dataclasses import replace

        self.workspace_config.settings = replace(
            self.workspace_config.settings,
            ensure_hooks_executable_in_src=False,
        )

        pkg_dir = self.src_dir / "perm_cache_pkg"
        hooks_src = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_src.mkdir(parents=True, exist_ok=True)

        script_src = hooks_src / "promote_me.sh"
        script_src.write_text("#!/bin/sh\necho promoted\n", encoding="utf-8")
        script_src.chmod(0o644)

        # Step 1: Script is initially unconfigured -> copied as 0o644 and cached in workspace_config.render_cache
        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "perm_cache_pkg"\n',
            encoding="utf-8",
        )
        cfg_initial = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        res_initial = render_hooks(
            cfg_initial.hooks,
            self.workspace_config.render_cache,
            self.workspace_config.settings,
            silent=True,
        )
        dest_hook = self.render_dir / "perm_cache_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "promote_me.sh"
        self.assertEqual(res_initial.actions[0].action_type, FileActionType.CREATE_COPY)
        self.assertFalse(bool(dest_hook.stat().st_mode & 0o111))
        self.assertTrue(self.workspace_config.render_cache.contains(dest_hook, src_path=script_src))

        # Step 2: Configure promote_me.sh under [hooks] without modifying script_src (same mtime_ns & size, still 0o644)
        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "perm_cache_pkg"\n\n[hooks]\npost_install = "drift_hooks/promote_me.sh"\n',
            encoding="utf-8",
        )
        cfg_promoted = load_package_config_from_source_dir(pkg_dir, self.workspace_config)

        # Dry-run must bypass warm RenderCache and plan UPDATE_COPY without mutating dest_hook on disk
        res_dry = render_hooks(
            cfg_promoted.hooks,
            self.workspace_config.render_cache,
            self.workspace_config.settings,
            dry_run=True,
            silent=True,
        )
        self.assertEqual([a.action_type for a in res_dry.actions], [FileActionType.UPDATE_COPY])
        self.assertFalse(bool(dest_hook.stat().st_mode & 0o111))

        # Live Pass 1 (Cold permission promotion): applies 0o755 inside DAG and updates lockfile hash
        res_live = render_hooks(
            cfg_promoted.hooks,
            self.workspace_config.render_cache,
            self.workspace_config.settings,
            dry_run=False,
            silent=True,
        )
        self.assertEqual([a.action_type for a in res_live.actions], [FileActionType.UPDATE_COPY])
        self.assertTrue(bool(dest_hook.stat().st_mode & 0o111))
        self.assertFalse(bool(script_src.stat().st_mode & 0o111))

        # Live Pass 2 (Warm idempotent pass, both with warm RenderCache and fresh RenderCache against lockfile):
        res_warm_mem = render_hooks(
            cfg_promoted.hooks,
            self.workspace_config.render_cache,
            self.workspace_config.settings,
            dry_run=False,
            silent=True,
        )
        self.assertEqual([a.action_type for a in res_warm_mem.actions], [FileActionType.SKIP_IDENTICAL])

        self.workspace_config.render_cache.clear()
        res_warm_lock = render_hooks(
            cfg_promoted.hooks,
            self.workspace_config.render_cache,
            self.workspace_config.settings,
            dry_run=False,
            silent=True,
        )
        self.assertEqual([a.action_type for a in res_warm_lock.actions], [FileActionType.SKIP_IDENTICAL])

    def test_phase1_package_config_collision_cold_and_warm_cache(self) -> None:
        """Verifies Phase 1 raises RenderCollisionError when static + templated or multi-engine package configs collide."""
        from drift.core.exceptions import RenderCollisionError

        pkg_dir = self.src_dir / "pkg_cfg_collision"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        static_cfg = pkg_dir / PACKAGE_CONFIG_FILE_NAME
        envst_cfg = pkg_dir / "drift_package.envst.toml"

        # 1. Pass 1 with static config only -> populates warm RenderCache
        static_cfg.write_text('[package]\nname = "pkg_cfg_collision"\n', encoding="utf-8")
        cfg_ok = load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        self.assertEqual(cfg_ok.name, "pkg_cfg_collision")

        # 2. Adding colliding drift_package.envst.toml fails fast even while static_cfg is warm in RenderCache
        envst_cfg.write_text('[package]\nname = "pkg_cfg_collision"\n', encoding="utf-8")
        with self.assertRaises(RenderCollisionError) as cm_warm:
            load_package_config_from_source_dir(pkg_dir, self.workspace_config)
        self.assertIn("drift_package.toml", str(cm_warm.exception))
        self.assertIn("drift_package.envst.toml", str(cm_warm.exception))

        # 3. Cold RenderCache also fails fast with RenderCollisionError
        self.workspace_config.render_cache.clear()
        with self.assertRaises(RenderCollisionError):
            render_package(self.workspace_config, pkg_dir)

        # 4. Multi-engine config templates (drift_package.envst.toml + drift_package.alt.toml) also collide
        static_cfg.unlink()
        ws_multi = WorkspaceConfig(
            drift_root=self.drift_root,
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(name="envst", suffix="envst", render_command=("internal",)),
                RenderEngineConfig(name="alt", suffix="alt", render_command=("internal",)),
            ]),
        )
        (pkg_dir / "drift_package.alt.toml").write_text('[package]\nname = "pkg_cfg_collision"\n', encoding="utf-8")
        with self.assertRaises(RenderCollisionError) as cm_multi:
            load_package_config_from_source_dir(pkg_dir, ws_multi)
        self.assertIn("drift_package.envst.toml", str(cm_multi.exception))
        self.assertIn("drift_package.alt.toml", str(cm_multi.exception))

    def test_expected_executable_src_paths_warm_cache_bypass_and_ambient_env_isolation_and_dynamic_config_two_pass(self) -> None:
        """Verifies expected_executable_src_paths warm-cache bypass, ambient shell noise immunity vs [env.fallback] invalidation, and prepare_source mutating drift_package.local.toml across 2 passes."""
        import sys
        from drift.core.file_action import FileActionType
        from drift.render.render_hooks import render_hooks
        from drift.utils.env_utils import env_scope

        # 1. expected_executable_src_paths bypasses warm RenderCache when ensure_hooks_executable_in_src=True
        if sys.platform != "win32":
            pkg_exec = self.src_dir / "pkg_exec_src"
            (pkg_exec / "drift_hooks").mkdir(parents=True, exist_ok=True)
            src_sh = pkg_exec / "drift_hooks" / "helper.sh"
            src_sh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            src_sh.chmod(0o644)
            (pkg_exec / PACKAGE_CONFIG_FILE_NAME).write_text('[package]\nname = "pkg_exec_src"\n', encoding="utf-8")

            # Pass 1 without hook reference -> helper.sh cached in RenderCache at 0o644
            cfg1 = load_package_config_from_source_dir(pkg_exec, self.workspace_config)
            render_hooks(cfg1.hooks, self.workspace_config.render_cache, self.workspace_config.settings, silent=True)
            self.assertFalse(bool(src_sh.stat().st_mode & 0o111))

            # Promote helper.sh into [hooks] while warm in RenderCache -> expected_executable_src_paths forces chmod 0o755!
            (pkg_exec / PACKAGE_CONFIG_FILE_NAME).write_text(
                '[package]\nname = "pkg_exec_src"\n[hooks]\npost_install = "drift_hooks/helper.sh"\n',
                encoding="utf-8",
            )
            cfg2 = load_package_config_from_source_dir(pkg_exec, self.workspace_config)
            render_hooks(cfg2.hooks, self.workspace_config.render_cache, self.workspace_config.settings, silent=True)
            self.assertTrue(bool(src_sh.stat().st_mode & 0o111))

        # 2. Ambient noise (SHLVL) keeps render UP_TO_DATE while [env.fallback] outer var mutation re-renders template
        pkg_env = self.src_dir / "pkg_env_noise"
        pkg_env.mkdir(parents=True, exist_ok=True)
        (pkg_env / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_env_noise"\n[env.fallback]\nDECLARED_OUTER = "default_val"\n',
            encoding="utf-8",
        )
        (pkg_env / "out.envst.txt").write_text("val=${DECLARED_OUTER}\n", encoding="utf-8")
        (pkg_env / "static.txt").write_text("unchanged\n", encoding="utf-8")

        with env_scope({"SHLVL": "1", "UNDECLARED_NOISE": "aaa"}, overwrite=True):
            r_cold = render_package(self.workspace_config, pkg_env)
            self.assertEqual(r_cold.status, "SUCCESS")

        self.workspace_config.render_cache.clear()
        with env_scope({"SHLVL": "99", "UNDECLARED_NOISE": "zzz"}, overwrite=True):
            r_noise = render_package(self.workspace_config, pkg_env)
            self.assertEqual(r_noise.status, "UP_TO_DATE")

        self.workspace_config.render_cache.clear()
        with env_scope({"DECLARED_OUTER": "overridden_by_host"}, overwrite=True):
            r_re = render_package(self.workspace_config, pkg_env)
            self.assertEqual(r_re.status, "SUCCESS")
            self.assertEqual(
                (self.render_dir / "pkg_env_noise" / "out.txt").read_text(encoding="utf-8"),
                "val=overridden_by_host\n",
            )
            static_actions = [a for a in r_re.actions if a.dst_path.name == "static.txt"]
            self.assertEqual([a.action_type for a in static_actions], [FileActionType.SKIP_IDENTICAL])

        # 3. prepare_source dynamically generating drift_package.local.toml triggers Phase 1 reload & converges on Pass 2
        pkg_dyn = self.src_dir / "pkg_dyn_local_cfg"
        (pkg_dyn / "drift_hooks").mkdir(parents=True, exist_ok=True)
        local_toml = pkg_dyn / "drift_package.local.toml"
        prep_py = pkg_dyn / "drift_hooks" / "gen_local.py"
        prep_py.write_text(
            f"import pathlib\npathlib.Path({local_toml.as_posix()!r}).write_text('[env.default]\\nDYN_PORT = \"9090\"\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (pkg_dyn / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_dyn_local_cfg"\n[env.default]\nDYN_PORT = "8080"\n[hooks]\nprepare_source = "drift_hooks/gen_local.py"\n',
            encoding="utf-8",
        )
        (pkg_dyn / "srv.envst.conf").write_text("port=${DYN_PORT}\n", encoding="utf-8")

        res_dyn_1 = render_package(self.workspace_config, pkg_dyn)
        self.assertEqual(res_dyn_1.status, "SUCCESS")
        self.assertEqual(
            (self.render_dir / "pkg_dyn_local_cfg" / "srv.conf").read_text(encoding="utf-8"),
            "port=9090\n",
        )

        # Pass 2: prepare_source rewrites identical drift_package.local.toml -> lockfile converges to UP_TO_DATE!
        res_dyn_2 = render_package(self.workspace_config, pkg_dyn)
        self.assertEqual(res_dyn_2.status, "UP_TO_DATE")

    def test_templated_base_package_config_yields_to_static_local_override(self) -> None:
        """Regression test (P0-1): drift_package.envst.toml + drift_package.local.toml preserves base-before-local precedence."""
        from drift.core.constants import InstallMethod

        pkg_dir = self.src_dir / "pkg_tmpl_local_order"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "drift_package.envst.toml").write_text(
            '[package]\nname = "pkg_tmpl_local_order"\ninstall_method = "copy"\nsudo = false\n'
            '[env.default]\nBASE_ONLY = "from_base"\nOVERRIDE_ME = "from_base"\n',
            encoding="utf-8",
        )
        (pkg_dir / "drift_package.local.toml").write_text(
            '[package]\ninstall_method = "symlink"\nsudo = true\n'
            '[env.default]\nOVERRIDE_ME = "from_local"\n',
            encoding="utf-8",
        )
        (pkg_dir / "app.envst.conf").write_text("b=${BASE_ONLY}\no=${OVERRIDE_ME}\n", encoding="utf-8")

        # Pass 1 (Cold)
        from dataclasses import replace
        ws_symlink = replace(
            self.workspace_config,
            settings=replace(self.workspace_config.settings, enable_symlink_on_windows=True),
        )
        cfg1 = load_package_config_from_source_dir(pkg_dir, ws_symlink)
        self.assertEqual(cfg1.package.install_method, InstallMethod.SYMLINK)
        self.assertTrue(cfg1.package.sudo)
        res1 = render_package(ws_symlink, pkg_dir)
        self.assertEqual(res1.status, "SUCCESS")
        self.assertEqual(
            (self.render_dir / "pkg_tmpl_local_order" / "app.conf").read_text(encoding="utf-8"),
            "b=from_base\no=from_local\n",
        )

        # Pass 2 (Warm idempotent)
        res2 = render_package(ws_symlink, pkg_dir)
        self.assertEqual(res2.status, "UP_TO_DATE")

    def test_internal_envsubst_and_static_package_env_denoise_invariance(self) -> None:
        """Verifies Layer 1 env denoising:
        1. Internal python_envsubst templates only track referenced $VAR/${VAR} (ignoring drift_ip_addresses,
           unrelated workspace/package env vars, and escaped \\$VAR), while tracking referenced host os.environ vars.
        2. Static packages (no templates) keep config_hashes & render_lock.json invariant across IP/unrelated env churn,
           yet still update when a natively interpolated ${VAR} in drift_package.toml changes.
        3. Template digestion never mutates process-global os.environ.
        """
        import drift.utils.host_facts as hf
        from drift.core.constants import RENDER_LOCK_FILE_NAME, WORKSPACE_CONFIG_FILE_NAME

        # Create workspace with two packages: one templated (internal envsubst) and one purely static
        pkg_tmpl = self.src_dir / "pkg_denoise_tmpl"
        pkg_tmpl.mkdir(parents=True, exist_ok=True)
        (pkg_tmpl / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_denoise_tmpl"\n\n[env.default]\nUSED_VAR = "u1"\nUNUSED_PKG_VAR = "p1"\n',
            encoding="utf-8",
        )
        (pkg_tmpl / "app.envst.conf").write_text(
            "used=${USED_VAR}\nhost=${DRIFT_TEST_HOST_AMBIENT}\nescaped=\\$IGNORED_ESC\n",
            encoding="utf-8",
        )

        pkg_static = self.src_dir / "pkg_denoise_static"
        pkg_static.mkdir(parents=True, exist_ok=True)
        (pkg_static / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_denoise_static"\n\n[env.default]\nSTATIC_VAL = "${INTERP_WS_VAR}"\n',
            encoding="utf-8",
        )
        (pkg_static / "plain.txt").write_text("hello static\n", encoding="utf-8")

        def _write_ws(noise: str, interp: str) -> WorkspaceConfig:
            (self.drift_root / "config").mkdir(parents=True, exist_ok=True)
            (self.drift_root / "config" / WORKSPACE_CONFIG_FILE_NAME).write_text(
                '[workspace]\n[packages.enable]\nDEFAULT = true\n'
                f'[env.default]\nWS_NOISE = "{noise}"\nINTERP_WS_VAR = "{interp}"\n'
                '[render.envsubst]\nsuffix = "envst"\nrender_command = "internal"\n',
                encoding="utf-8",
            )
            return WorkspaceConfig.from_workspace_dir(self.drift_root)

        orig_facts = dict(hf.SYSTEM_FACTS)
        orig_host_var = os.environ.get("DRIFT_TEST_HOST_AMBIENT")
        orig_esc_var = os.environ.get("IGNORED_ESC")
        try:
            hf.SYSTEM_FACTS["drift_ip_addresses"] = "10.0.0.1"
            os.environ["DRIFT_TEST_HOST_AMBIENT"] = "ambient_v1"
            os.environ["IGNORED_ESC"] = "esc_v1"
            os.environ.pop("USED_VAR", None)

            ws1 = _write_ws(noise="n1", interp="iv1")
            r_tmpl_1 = render_package(ws1, pkg_tmpl)
            r_stat_1 = render_package(ws1, pkg_static)
            self.assertEqual(r_tmpl_1.status, "SUCCESS")
            self.assertEqual(r_stat_1.status, "SUCCESS")
            # Process-global os.environ must NOT have been polluted with package env vars
            self.assertNotIn("USED_VAR", os.environ)
            self.assertEqual(
                (self.render_dir / "pkg_denoise_tmpl" / "app.conf").read_text(encoding="utf-8"),
                "used=u1\nhost=ambient_v1\nescaped=$IGNORED_ESC\n",
            )

            lock_tmpl = self.render_dir / "pkg_denoise_tmpl" / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME
            lock_stat = self.render_dir / "pkg_denoise_static" / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME
            lock_tmpl_v1 = lock_tmpl.read_text(encoding="utf-8")
            lock_stat_v1 = lock_stat.read_text(encoding="utf-8")

            # Mutate volatile drift_ip_addresses, unrelated workspace env, and escaped var -> 0 churn in BOTH packages!
            hf.SYSTEM_FACTS["drift_ip_addresses"] = "192.168.1.2;10.0.0.2"
            os.environ["IGNORED_ESC"] = "esc_v2"
            ws2 = _write_ws(noise="n2", interp="iv1")
            r_tmpl_2 = render_package(ws2, pkg_tmpl)
            r_stat_2 = render_package(ws2, pkg_static)
            self.assertEqual(r_tmpl_2.status, "UP_TO_DATE")
            self.assertEqual(r_stat_2.status, "UP_TO_DATE")
            self.assertEqual(lock_tmpl.read_text(encoding="utf-8"), lock_tmpl_v1)
            self.assertEqual(lock_stat.read_text(encoding="utf-8"), lock_stat_v1)

            # Mutate host os.environ variable referenced by internal template (even though NOT in [env.fallback]) -> invalidates!
            os.environ["DRIFT_TEST_HOST_AMBIENT"] = "ambient_v2"
            ws3 = _write_ws(noise="n2", interp="iv1")
            r_tmpl_3 = render_package(ws3, pkg_tmpl)
            self.assertEqual(r_tmpl_3.status, "SUCCESS")
            self.assertEqual(
                (self.render_dir / "pkg_denoise_tmpl" / "app.conf").read_text(encoding="utf-8"),
                "used=u1\nhost=ambient_v2\nescaped=$IGNORED_ESC\n",
            )
            # Static package remains untouched
            self.assertEqual(render_package(ws3, pkg_static).status, "UP_TO_DATE")

            # Mutate workspace var natively interpolated into static package's drift_package.toml -> updates config & lockfile!
            ws4 = _write_ws(noise="n2", interp="iv2")
            r_stat_4 = render_package(ws4, pkg_static)
            self.assertEqual(r_stat_4.status, "SUCCESS")
            self.assertIn(
                'STATIC_VAL = "iv2"',
                (self.render_dir / "pkg_denoise_static" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).read_text(encoding="utf-8"),
            )
            self.assertNotEqual(lock_stat.read_text(encoding="utf-8"), lock_stat_v1)
            self.assertEqual(render_package(ws4, pkg_static).status, "UP_TO_DATE")
        finally:
            hf.SYSTEM_FACTS.clear()
            hf.SYSTEM_FACTS.update(orig_facts)
            if orig_host_var is None:
                os.environ.pop("DRIFT_TEST_HOST_AMBIENT", None)
            else:
                os.environ["DRIFT_TEST_HOST_AMBIENT"] = orig_host_var
            if orig_esc_var is None:
                os.environ.pop("IGNORED_ESC", None)
            else:
                os.environ["IGNORED_ESC"] = orig_esc_var


if __name__ == "__main__":
    unittest.main()

