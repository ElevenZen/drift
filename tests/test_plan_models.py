import json
import sys
import unittest
from pathlib import Path

from drift.utils.path_utils import rebase_path
from drift.core.file_action import (
    NormalFileAction,
    FileActionType,
    NO_CHANGE_ACTION_TYPES,
    NON_MUTATING_ACTION_TYPES,
    rebase_file_action,
    is_mutating_action,
    filter_display_actions,
    format_action_line,
    format_action_summary,
)
from drift.models import (
    PackageRenderResult,
    PackageStagePlan,
    PackageInstallPlan,
    PackageReverseSyncPlan,
    PackageUninstallPlan,
    AddResourcePlan,
    PackageDeployPreview,
    WorkspaceDeployPreview,
    DeployPreview,
)
from drift.core.exceptions import (
    RenderError,
    ConfigError,
    CyclicDependencyError,
    CrossPackageCollisionError,
)


class TestPathRebasing(unittest.TestCase):
    def setUp(self) -> None:
        self.old_base = Path("/tmp/sandbox/pkg")
        self.new_base = Path("/repo/render/pkg")

    def test_rebase_path_within_base(self) -> None:
        child = self.old_base / "nested" / "file.txt"
        rebased = rebase_path(child, self.old_base, self.new_base)
        self.assertEqual(rebased, self.new_base / "nested" / "file.txt")

    def test_rebase_path_exact_base(self) -> None:
        rebased = rebase_path(self.old_base, self.old_base, self.new_base)
        self.assertEqual(rebased, self.new_base)

    def test_rebase_path_outside_base(self) -> None:
        outside = Path("/home/test_user/.config/app/conf")
        rebased = rebase_path(outside, self.old_base, self.new_base)
        self.assertEqual(rebased, outside)

    def test_rebase_path_none(self) -> None:
        self.assertIsNone(rebase_path(None, self.old_base, self.new_base))

    def test_rebase_file_action(self) -> None:
        action = NormalFileAction(
            action_type=FileActionType.CREATE_COPY,
            src_path=self.old_base / "init.lua",
            dst_path=Path("/home/test_user/.config/nvim/init.lua"),
            reason="new static file",
        )
        rebased = rebase_file_action(action, self.old_base, self.new_base)

        # Transformed values
        self.assertEqual(rebased.src_path, self.new_base / "init.lua")
        self.assertEqual(rebased.dst_path, Path("/home/test_user/.config/nvim/init.lua"))
        self.assertEqual(rebased.action_type, FileActionType.CREATE_COPY)
        self.assertEqual(rebased.reason, "new static file")

        # Original remains immutable
        self.assertEqual(action.src_path, self.old_base / "init.lua")

    def test_file_action_rebased_method(self) -> None:
        action = NormalFileAction(
            action_type=FileActionType.RENDER_ITEM,
            src_path=Path("/repo/src/pkg/init.envst.lua"),
            dst_path=self.old_base / "init.lua",
            reason="compiled template",
        )
        rebased = action.rebased(self.old_base, self.new_base)
        self.assertEqual(rebased.dst_path, self.new_base / "init.lua")
        self.assertEqual(rebased.src_path, Path("/repo/src/pkg/init.envst.lua"))


class TestPackageDeployPreview(unittest.TestCase):
    def setUp(self) -> None:
        self.drift_root = Path("/workspace").resolve()

    def test_empty_preview(self) -> None:
        preview = PackageDeployPreview(package="nvim", drift_root=self.drift_root)
        self.assertEqual(preview.package, "nvim")
        self.assertFalse(preview.has_changes)
        self.assertIsNone(preview.error)
        self.assertIsNone(preview.error_message)
        self.assertIsNone(preview.error_type)

    def test_has_changes_with_render_actions(self) -> None:
        render_res = PackageRenderResult(
            package="nvim",
            drift_root=self.drift_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.RENDER_ITEM,
                    src_path=Path("/src/init.envst.lua"),
                    dst_path=Path("/render/init.lua"),
                )
            ],
        )
        preview = PackageDeployPreview(package="nvim", drift_root=self.drift_root, render_plan=render_res)
        self.assertTrue(preview.has_changes)

    def test_has_changes_with_stage_actions(self) -> None:
        stage_plan = PackageStagePlan(
            package="nvim",
            drift_root=self.drift_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.CREATE_COPY,
                    src_path=Path("/render/init.lua"),
                    dst_path=Path("/install/init.lua"),
                )
            ],
        )
        preview = PackageDeployPreview(package="nvim", drift_root=self.drift_root, stage_plan=stage_plan)
        self.assertTrue(preview.has_changes)

    def test_has_changes_with_install_actions(self) -> None:
        install_plan = PackageInstallPlan(
            package="nvim",
            drift_root=self.drift_root,
            target_directory="/host/target",
            actions=[
                NormalFileAction(
                    action_type=FileActionType.CREATE_SYMLINK,
                    src_path=Path("/install/init.lua"),
                    dst_path=Path("/host/target/init.lua"),
                )
            ],
        )
        preview = PackageDeployPreview(package="nvim", drift_root=self.drift_root, install_plan=install_plan)
        self.assertTrue(preview.has_changes)

    def test_has_no_changes_when_only_skip_identical(self) -> None:
        render_res = PackageRenderResult(
            package="nvim",
            drift_root=self.drift_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=Path("/src/init.lua"),
                    dst_path=Path("/render/init.lua"),
                ),
                NormalFileAction(
                    action_type=FileActionType.INFO_MESSAGE,
                    reason="info message",
                ),
            ],
        )
        self.assertFalse(render_res.has_changes)

        stage_plan = PackageStagePlan(
            package="nvim",
            drift_root=self.drift_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=Path("/render/init.lua"),
                    dst_path=Path("/install/init.lua"),
                ),
                NormalFileAction(
                    action_type=FileActionType.INFO_MESSAGE,
                    reason="info message",
                ),
            ],
        )
        self.assertFalse(stage_plan.has_changes)
        self.assertFalse(stage_plan.has_mutations)
        self.assertEqual(len(stage_plan.skipped), 1)

        stage_plan_with_mutation = PackageStagePlan(
            package="nvim",
            drift_root=self.drift_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.CREATE_COPY,
                    src_path=Path("/render/init.lua"),
                    dst_path=Path("/install/init.lua"),
                ),
            ],
        )
        self.assertTrue(stage_plan_with_mutation.has_changes)
        self.assertTrue(stage_plan_with_mutation.has_mutations)

        install_plan = PackageInstallPlan(
            package="nvim",
            drift_root=self.drift_root,
            target_directory="/host/target",
            can_skip=True,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=Path("/install/init.lua"),
                    dst_path=Path("/host/target/init.lua"),
                )
            ],
        )
        self.assertFalse(install_plan.has_changes)

        reverse_sync_plan = PackageReverseSyncPlan(
            package="nvim",
            drift_root=self.drift_root,
            target_directory="/host/target",
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=Path("/install/init.lua"),
                    dst_path=Path("/host/target/init.lua"),
                ),
                NormalFileAction(
                    action_type=FileActionType.INFO_MESSAGE,
                    reason="info message",
                ),
            ],
        )
        self.assertFalse(reverse_sync_plan.has_changes)
        self.assertFalse(reverse_sync_plan.has_mutations)

        uninstall_plan = PackageUninstallPlan(
            package="nvim",
            drift_root=self.drift_root,
            target_directory="/host/target",
            actions=[
                NormalFileAction(
                    action_type=FileActionType.INFO_MESSAGE,
                    reason="info message",
                ),
            ],
        )
        self.assertFalse(uninstall_plan.has_changes)
        self.assertFalse(uninstall_plan.has_mutations)

        preview = PackageDeployPreview(
            package="nvim",
            drift_root=self.drift_root,
            render_plan=render_res,
            stage_plan=stage_plan,
            install_plan=install_plan,
        )
        self.assertFalse(preview.has_changes)

    def test_no_change_action_types_constant(self) -> None:
        self.assertEqual(
            NO_CHANGE_ACTION_TYPES,
            frozenset({FileActionType.SKIP_IDENTICAL, FileActionType.INFO_MESSAGE}),
        )
        self.assertIs(NO_CHANGE_ACTION_TYPES, NON_MUTATING_ACTION_TYPES)
        self.assertIn(FileActionType.SKIP_IDENTICAL, NO_CHANGE_ACTION_TYPES)
        self.assertIn(FileActionType.INFO_MESSAGE, NO_CHANGE_ACTION_TYPES)
        self.assertNotIn(FileActionType.CREATE_COPY, NO_CHANGE_ACTION_TYPES)
        self.assertNotIn(FileActionType.UPDATE_COPY, NO_CHANGE_ACTION_TYPES)
        self.assertNotIn(FileActionType.DELETE_ITEM, NO_CHANGE_ACTION_TYPES)

    def test_error_object_preservation(self) -> None:
        err = RenderError("syntax error in template: line 42")
        preview = PackageDeployPreview(package="nvim", drift_root=self.drift_root, error=err)
        self.assertIs(preview.error, err)
        self.assertIsInstance(preview.error, RenderError)
        self.assertEqual(preview.error_type, "RenderError")
        self.assertIn("syntax error in template: line 42", preview.error_message or "")

        bare_preview = PackageDeployPreview(package="bare", drift_root=self.drift_root, error=RuntimeError())
        self.assertEqual(bare_preview.error_message, "RuntimeError")
        self.assertEqual(bare_preview.error_type, "RuntimeError")
        bare_dict = bare_preview.to_dict()
        self.assertNotIn("error", bare_dict)
        self.assertEqual(bare_dict["error_message"], "RuntimeError")
        self.assertEqual(bare_dict["error_type"], "RuntimeError")
        bare_text = bare_preview.format_text()
        self.assertIn("ERROR: RuntimeError", bare_text)
        self.assertIn("❌ Error: RuntimeError", bare_text)


class TestWorkspaceDeployPreview(unittest.TestCase):
    def setUp(self) -> None:
        self.drift_root = Path("/workspace").resolve()
        self.render_res = PackageRenderResult(
            package="zsh",
            drift_root=self.drift_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.RENDER_ITEM,
                    src_path=Path("/src/dot-zshrc"),
                    dst_path=Path("/render/.zshrc"),
                )
            ],
        )
        self.err = RenderError("Engine failed")
        self.p1 = PackageDeployPreview(package="zsh", drift_root=self.drift_root, render_plan=self.render_res)
        self.p2 = PackageDeployPreview(package="tmux", drift_root=self.drift_root, error=self.err)
        self.p3 = PackageDeployPreview(package="git", drift_root=self.drift_root)

    def test_alias_equality(self) -> None:
        self.assertIs(DeployPreview, WorkspaceDeployPreview)

    def test_order_and_aggregation(self) -> None:
        preview = WorkspaceDeployPreview(
            command="plan",
            packages_install_order=["zsh", "tmux", "git"],
            package_previews={
                "tmux": self.p2,
                "zsh": self.p1,
                "git": self.p3,
            },
            drift_warnings={"zsh": "1 file modified on host"},
        )

        self.assertTrue(preview.has_changes)
        self.assertEqual(preview.packages_install_order, ["zsh", "tmux", "git"])
        self.assertEqual(preview.packages_with_changes, ["zsh"])
        self.assertEqual(preview.packages_unchanged, ["git"])
        self.assertEqual(preview.packages_with_errors, ["tmux"])
        self.assertEqual(preview.drifted_packages, ["zsh"])

    def test_global_error_objects(self) -> None:
        collision_err = CrossPackageCollisionError("Cross-package destination path collision")
        cyclic_err = CyclicDependencyError("Cyclic package dependency detected: a -> b -> a", cycle=["a", "b", "a"])
        preview = WorkspaceDeployPreview(
            global_errors=[collision_err, cyclic_err],
        )
        self.assertIs(preview.global_errors[0], collision_err)
        self.assertIsInstance(preview.global_errors[0], CrossPackageCollisionError)
        self.assertIs(preview.global_errors[1], cyclic_err)
        self.assertIsInstance(preview.global_errors[1], CyclicDependencyError)
        self.assertIsInstance(preview.global_errors[1], ConfigError)
        self.assertIsInstance(preview.global_errors[1], ValueError)
        self.assertEqual(cyclic_err.cycle, ["a", "b", "a"])

    def test_json_serialization_roundtrip(self) -> None:
        preview = WorkspaceDeployPreview(
            command="plan",
            status="SUCCESS",
            packages_install_order=["zsh", "tmux", "git"],
            package_previews={
                "zsh": self.p1,
                "tmux": self.p2,
                "git": self.p3,
            },
            global_errors=[CrossPackageCollisionError("test collision error")],
            drift_warnings={"zsh": "1 file modified on host"},
        )

        dict_output = preview.to_dict()
        self.assertEqual(dict_output["command"], "plan")
        self.assertEqual(dict_output["packages_install_order"], ["zsh", "tmux", "git"])
        self.assertIn("zsh", dict_output["package_previews"])
        self.assertEqual(dict_output["package_previews"]["zsh"]["package"], "zsh")
        self.assertNotIn("package_name", dict_output["package_previews"]["zsh"])
        self.assertEqual(dict_output["drift_warnings"]["zsh"], "1 file modified on host")
        self.assertEqual(len(dict_output["global_errors"]), 1)
        self.assertIn("test collision error", dict_output["global_errors"][0])

        json_str = preview.to_json()
        parsed = json.loads(json_str)
        self.assertEqual(parsed["command"], "plan")
        self.assertEqual(parsed["status"], "SUCCESS")
        self.assertEqual(parsed["packages_install_order"], ["zsh", "tmux", "git"])
        self.assertEqual(parsed["package_previews"]["zsh"]["package"], "zsh")
        self.assertNotIn("error", parsed["package_previews"]["zsh"])
        self.assertIsNone(parsed["package_previews"]["zsh"]["error_message"])
        self.assertIsNone(parsed["package_previews"]["zsh"]["error_type"])
        self.assertNotIn("error", parsed["package_previews"]["tmux"])
        self.assertIn("Engine failed", parsed["package_previews"]["tmux"]["error_message"])
        self.assertEqual(parsed["package_previews"]["tmux"]["error_type"], "RenderError")

    def test_format_text_summary(self) -> None:
        preview = WorkspaceDeployPreview(
            command="plan",
            status="SUCCESS",
            packages_install_order=["zsh", "tmux", "git"],
            package_previews={
                "zsh": self.p1,
                "tmux": self.p2,
                "git": self.p3,
            },
            drift_warnings={"zsh": "Host drift detected"},
        )
        text = preview.format_text()
        self.assertIn("Workspace Deployment Preview: plan", text)
        self.assertIn("Host drift detected", text)
        self.assertIn("Package: zsh", text)
        self.assertIn("Package: tmux", text)
        self.assertIn("1 package(s) unchanged: git", text)

    def test_verbose_format_text_filtering_across_plans(self) -> None:
        """Verifies that format_text(verbose=False) hides SKIP_IDENTICAL and INFO_MESSAGE, and verbose=True shows them."""
        ws_root = Path("/workspace").resolve()
        host_home = Path("/home/user").resolve()
        ws_prefix = f"{ws_root.as_posix()}/"
        # 1. PackageRenderResult
        render_res = PackageRenderResult(
            package="render_test",
            drift_root=ws_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=ws_root / "src/render_test/unchanged.txt",
                    dst_path=ws_root / "render/render_test/unchanged.txt",
                    reason="hash match",
                ),
                NormalFileAction(
                    action_type=FileActionType.INFO_MESSAGE,
                    reason="Render cache hit",
                ),
                NormalFileAction(
                    action_type=FileActionType.RENDER_ITEM,
                    src_path=ws_root / "src/render_test/changed.txt",
                    dst_path=ws_root / "render/render_test/changed.txt",
                ),
            ],
        )
        non_verbose_render = render_res.format_text(verbose=False)
        self.assertNotIn("SKIP_IDENTICAL", non_verbose_render)
        self.assertNotIn("[INFO]", non_verbose_render)
        self.assertIn("RENDER", non_verbose_render)
        self.assertIn("1 to render, 1 up-to-date", non_verbose_render)

        verbose_render = render_res.format_text(verbose=True)
        self.assertIn("SKIP_IDENTICAL", verbose_render)
        self.assertIn("[INFO]", verbose_render)
        self.assertIn("RENDER", verbose_render)

        # 2. PackageStagePlan
        stage_plan = PackageStagePlan(
            package="stage_test",
            drift_root=ws_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=ws_root / "render/stage_test/same.txt",
                    dst_path=ws_root / "install/stage_test/same.txt",
                ),
                NormalFileAction(
                    action_type=FileActionType.INFO_MESSAGE,
                    reason="Staged metadata",
                ),
                NormalFileAction(
                    action_type=FileActionType.CREATE_COPY,
                    src_path=ws_root / "render/stage_test/new.txt",
                    dst_path=ws_root / "install/stage_test/new.txt",
                ),
            ],
        )
        non_verbose_stage = stage_plan.format_text(verbose=False)
        self.assertNotIn("SKIP_IDENTICAL", non_verbose_stage)
        self.assertNotIn("[INFO]", non_verbose_stage)
        self.assertIn("CREATE_COPY", non_verbose_stage)
        self.assertIn("1 to create, 1 up-to-date", non_verbose_stage)

        verbose_stage = stage_plan.format_text(verbose=True)
        self.assertIn("SKIP_IDENTICAL", verbose_stage)
        self.assertIn("[INFO]", verbose_stage)
        self.assertIn("CREATE_COPY", verbose_stage)

        # 3. PackageInstallPlan
        install_plan = PackageInstallPlan(
            package="install_test",
            drift_root=ws_root,
            target_directory=host_home.as_posix(),
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=ws_root / "install/install_test/dot-link",
                    dst_path=host_home / ".link",
                ),
                NormalFileAction(
                    action_type=FileActionType.INFO_MESSAGE,
                    reason="Symlink verified",
                ),
                NormalFileAction(
                    action_type=FileActionType.CREATE_SYMLINK,
                    src_path=ws_root / "install/install_test/dot-newlink",
                    dst_path=host_home / ".newlink",
                ),
            ],
        )
        non_verbose_install = install_plan.format_text(verbose=False)
        self.assertNotIn("SKIP_IDENTICAL", non_verbose_install)
        self.assertNotIn("[INFO]", non_verbose_install)
        self.assertIn("CREATE_SYMLINK", non_verbose_install)
        self.assertIn("1 to create, 1 up-to-date", non_verbose_install)

        verbose_install = install_plan.format_text(verbose=True)
        self.assertIn("SKIP_IDENTICAL", verbose_install)
        self.assertIn("[INFO]", verbose_install)
        self.assertIn("CREATE_SYMLINK", verbose_install)

        # 4. PackageReverseSyncPlan
        rev_plan = PackageReverseSyncPlan(
            package="rev_test",
            drift_root=ws_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=host_home / ".dotfile",
                    dst_path=ws_root / "install/rev_test/dot-dotfile",
                ),
                NormalFileAction(
                    action_type=FileActionType.UPDATE_COPY,
                    src_path=host_home / ".changed",
                    dst_path=ws_root / "install/rev_test/dot-changed",
                ),
            ],
        )
        non_verbose_rev = rev_plan.format_text(verbose=False)
        self.assertNotIn("SKIP_IDENTICAL", non_verbose_rev)
        self.assertIn("UPDATE_COPY", non_verbose_rev)
        self.assertIn("1 to update, 1 up-to-date", non_verbose_rev)

        verbose_rev = rev_plan.format_text(verbose=True)
        self.assertIn("SKIP_IDENTICAL", verbose_rev)
        self.assertIn("UPDATE_COPY", verbose_rev)

        # 5. PackageDeployPreview
        pkg_preview = PackageDeployPreview(
            package="combo_test",
            drift_root=ws_root,
            render_plan=render_res,
            stage_plan=stage_plan,
            install_plan=install_plan,
            reverse_sync_plan=rev_plan,
        )
        non_verbose_deploy = pkg_preview.format_text(verbose=False)
        self.assertNotIn("SKIP_IDENTICAL", non_verbose_deploy)
        self.assertNotIn("[INFO]", non_verbose_deploy)
        self.assertIn("RENDER", non_verbose_deploy)
        self.assertIn("CREATE_COPY", non_verbose_deploy)
        self.assertIn("CREATE_SYMLINK", non_verbose_deploy)
        self.assertIn("UPDATE_COPY", non_verbose_deploy)

        verbose_deploy = pkg_preview.format_text(verbose=True)
        self.assertIn("SKIP_IDENTICAL", verbose_deploy)
        self.assertIn("[INFO]", verbose_deploy)
        self.assertIn("src/render_test/changed.txt", verbose_deploy)
        self.assertNotIn(ws_prefix, verbose_deploy)

        # 6. Self-contained drift_root-relative formatting across all 4 sections + external host path preservation
        self.assertIn("render/stage_test/new.txt -> install/stage_test/new.txt", non_verbose_stage)
        self.assertNotIn(ws_prefix, non_verbose_stage)

        self.assertIn(f"install/install_test/dot-newlink -> {host_home.as_posix()}/.newlink", non_verbose_install)
        self.assertNotIn(ws_prefix, non_verbose_install)

        self.assertIn(f"{host_home.as_posix()}/.changed -> install/rev_test/dot-changed", non_verbose_rev)
        self.assertNotIn(ws_prefix, non_verbose_rev)

        ws_preview_rel = WorkspaceDeployPreview(
            command="plan",
            status="DRIFT_DETECTED",
            packages_install_order=["combo_test"],
            package_previews={"combo_test": pkg_preview},
        )
        ws_text = ws_preview_rel.format_text(verbose=True)
        self.assertIn("src/render_test/changed.txt -> render/render_test/changed.txt", ws_text)
        self.assertIn("render/stage_test/new.txt -> install/stage_test/new.txt", ws_text)
        self.assertIn(f"install/install_test/dot-newlink -> {host_home.as_posix()}/.newlink", ws_text)
        self.assertIn(f"{host_home.as_posix()}/.changed -> install/rev_test/dot-changed", ws_text)
        self.assertNotIn(ws_prefix, ws_text)
        self.assertNotIn("drift_root", pkg_preview.to_dict())
        self.assertNotIn("drift_root", ws_preview_rel.to_dict())

    def test_package_deploy_preview_format_text_hooks_and_staging_matrix(self) -> None:
        """Verifies format_text displays hooks and install block when package is staged, even without host file mutations."""
        action_skip = NormalFileAction(
            action_type=FileActionType.SKIP_IDENTICAL,
            src_path=Path("/render/pkg/file.txt"),
            dst_path=Path("/target/file.txt"),
        )
        action_stage = NormalFileAction(
            action_type=FileActionType.CREATE_COPY,
            src_path=Path("/render/pkg/.drift/hooks/post_install.sh"),
            dst_path=Path("/install/pkg/.drift/hooks/post_install.sh"),
        )

        stage_plan_with_changes = PackageStagePlan(
            package="pkg_hooks",
            drift_root=self.drift_root,
            actions=[action_stage],
        )
        stage_plan_no_changes = PackageStagePlan(
            package="pkg_hooks",
            drift_root=self.drift_root,
            actions=[action_skip],
        )
        install_plan_no_mutations_with_hooks = PackageInstallPlan(
            package="pkg_hooks",
            drift_root=self.drift_root,
            target_directory="/target",
            actions=[action_skip],
            hooks_to_trigger=["post_install", "post_update"],
            can_skip=True,
        )
        install_plan_no_mutations_no_hooks = PackageInstallPlan(
            package="pkg_hooks",
            drift_root=self.drift_root,
            target_directory="/target",
            actions=[action_skip],
            hooks_to_trigger=[],
            can_skip=True,
        )
        install_plan_with_mutations = PackageInstallPlan(
            package="pkg_hooks",
            drift_root=self.drift_root,
            target_directory="/target",
            actions=[
                NormalFileAction(
                    action_type=FileActionType.UPDATE_COPY,
                    src_path=Path("/install/pkg/file.txt"),
                    dst_path=Path("/target/file.txt"),
                )
            ],
            hooks_to_trigger=["post_install"],
            can_skip=False,
        )

        # Case A: Staging has control-plane changes, 0 host mutations, but hooks present -> Must display Install Actions and Hooks
        preview_a = PackageDeployPreview(
            package="pkg_hooks",
            drift_root=self.drift_root,
            stage_plan=stage_plan_with_changes,
            install_plan=install_plan_no_mutations_with_hooks,
        )
        text_a = preview_a.format_text(verbose=False)
        self.assertIn("Install Actions: (no host file changes)", text_a)
        self.assertIn("Hooks: post_install, post_update", text_a)

        # Case B: Staging has control-plane changes, 0 host mutations, NO hooks -> Install Actions cleanly suppressed in non-verbose
        preview_b = PackageDeployPreview(
            package="pkg_hooks",
            drift_root=self.drift_root,
            stage_plan=stage_plan_with_changes,
            install_plan=install_plan_no_mutations_no_hooks,
        )
        text_b = preview_b.format_text(verbose=False)
        self.assertNotIn("Install Actions", text_b)
        self.assertNotIn("Hooks:", text_b)

        # Case B2: Symlink package with payload stage changes and 0 host symlink mutations -> Shows in-place symlink note!
        from drift.core.constants import InstallMethod
        stage_plan_payload_update = PackageStagePlan(
            package="pkg_symlink",
            drift_root=self.drift_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.UPDATE_COPY,
                    src_path=Path("/render/pkg_symlink/dot-zshrc"),
                    dst_path=Path("/install/pkg_symlink/dot-zshrc"),
                )
            ],
        )
        install_plan_symlink_in_place = PackageInstallPlan(
            package="pkg_symlink",
            drift_root=self.drift_root,
            target_directory="/target",
            actions=[
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=Path("/install/pkg_symlink/dot-zshrc"),
                    dst_path=Path("/target/.zshrc"),
                )
            ],
            hooks_to_trigger=[],
            can_skip=True,
            install_method=InstallMethod.SYMLINK,
        )
        preview_b2 = PackageDeployPreview(
            package="pkg_symlink",
            drift_root=self.drift_root,
            stage_plan=stage_plan_payload_update,
            install_plan=install_plan_symlink_in_place,
        )
        text_b2 = preview_b2.format_text(verbose=False)
        self.assertIn("Install Actions: (in-place via existing symlinks)", text_b2)
        self.assertIn("(already linked)", text_b2)
        self.assertNotIn("Hooks:", text_b2)

        # Case B3: Symlink package where ONLY an ignored (non-linked) file changed -> Suppressed (no false in-place note)
        stage_plan_ignored_only = PackageStagePlan(
            package="pkg_symlink",
            drift_root=self.drift_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.UPDATE_COPY,
                    src_path=Path("/render/pkg_symlink/README.md"),
                    dst_path=Path("/install/pkg_symlink/README.md"),
                )
            ],
        )
        preview_b3 = PackageDeployPreview(
            package="pkg_symlink",
            drift_root=self.drift_root,
            stage_plan=stage_plan_ignored_only,
            install_plan=install_plan_symlink_in_place,
        )
        self.assertNotIn("Install Actions", preview_b3.format_text(verbose=False))

        # Case B4: Symlink package with BOTH a newly added symlink AND an in-place updated existing symlink
        install_plan_mixed_symlink = PackageInstallPlan(
            package="pkg_symlink",
            drift_root=self.drift_root,
            target_directory="/target",
            actions=[
                NormalFileAction(
                    action_type=FileActionType.CREATE_SYMLINK,
                    src_path=Path("/install/pkg_symlink/dot-bashrc"),
                    dst_path=Path("/target/.bashrc"),
                ),
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=Path("/install/pkg_symlink/dot-zshrc"),
                    dst_path=Path("/target/.zshrc"),
                ),
            ],
            hooks_to_trigger=[],
            can_skip=False,
            install_method=InstallMethod.SYMLINK,
        )
        preview_b4 = PackageDeployPreview(
            package="pkg_symlink",
            drift_root=self.drift_root,
            stage_plan=stage_plan_payload_update,
            install_plan=install_plan_mixed_symlink,
        )
        text_b4 = preview_b4.format_text(verbose=False)
        self.assertIn("Install Actions: (1 action)", text_b4)
        self.assertIn("(1 updated in-place via existing symlinks)", text_b4)

        # Case C: Staging has NO changes, 0 host mutations, hooks defined (Untouched package) -> Suppressed
        preview_c = PackageDeployPreview(
            package="pkg_hooks",
            drift_root=self.drift_root,
            stage_plan=stage_plan_no_changes,
            install_plan=install_plan_no_mutations_with_hooks,
        )
        text_c = preview_c.format_text(verbose=False)
        self.assertNotIn("Install Actions", text_c)
        self.assertNotIn("Hooks:", text_c)
        self.assertIn("UNCHANGED", text_c)

        # Case D: Host mutations present -> Install Actions and Hooks displayed regardless of stage plan
        preview_d = PackageDeployPreview(
            package="pkg_hooks",
            drift_root=self.drift_root,
            stage_plan=stage_plan_no_changes,
            install_plan=install_plan_with_mutations,
        )
        text_d = preview_d.format_text(verbose=False)
        self.assertIn("Install Actions", text_d)
        self.assertIn("Hooks: post_install", text_d)
        self.assertIn("1 action", text_d)

        # Case E: Verbose mode -> displays install actions for untouched package with skip actions
        text_c_verbose = preview_c.format_text(verbose=True)
        self.assertIn("Install Actions", text_c_verbose)
        self.assertIn("Hooks: post_install", text_c_verbose)
        self.assertIn("SKIP_IDENTICAL", text_c_verbose)


class TestFilterDisplayActions(unittest.TestCase):
    """Exhaustive tests for filter_display_actions and is_mutating_action predicates."""

    def test_filter_display_actions_none_and_empty(self) -> None:
        """Verifies filter_display_actions gracefully returns an empty list for None or empty sequences."""
        self.assertEqual(filter_display_actions(None, verbose=False), [])
        self.assertEqual(filter_display_actions(None, verbose=True), [])
        self.assertEqual(filter_display_actions([], verbose=False), [])
        self.assertEqual(filter_display_actions([], verbose=True), [])

    def test_filter_display_actions_filtering(self) -> None:
        """Verifies NO_CHANGE actions are filtered out when verbose=False, and preserved when verbose=True."""
        mutating_action = NormalFileAction(
            action_type=FileActionType.CREATE_COPY,
            src_path=Path("/src/file.txt"),
            dst_path=Path("/dst/file.txt"),
        )
        skip_action = NormalFileAction(
            action_type=FileActionType.SKIP_IDENTICAL,
            src_path=Path("/src/file.txt"),
            dst_path=Path("/dst/file.txt"),
        )
        info_action = NormalFileAction(
            action_type=FileActionType.INFO_MESSAGE,
            reason="Informational note",
        )
        actions = [mutating_action, skip_action, info_action]

        # Non-verbose: only mutating actions kept
        non_verbose = filter_display_actions(actions, verbose=False)
        self.assertEqual(non_verbose, [mutating_action])

        # Verbose: all actions kept
        verbose = filter_display_actions(actions, verbose=True)
        self.assertEqual(verbose, actions)

    def test_is_mutating_action_predicate(self) -> None:
        """Verifies is_mutating_action identifies mutating actions vs NO_CHANGE actions."""
        for no_change_type in NO_CHANGE_ACTION_TYPES:
            action = NormalFileAction(
                action_type=no_change_type,
                src_path=Path("/src/file.txt"),
                dst_path=Path("/dst/file.txt"),
                reason="test",
            )
            self.assertFalse(is_mutating_action(action))

        mutating_types = [
            FileActionType.CREATE_COPY,
            FileActionType.UPDATE_COPY,
            FileActionType.CREATE_SYMLINK,
            FileActionType.RENDER_ITEM,
            FileActionType.WRITE_CONFIG,
            FileActionType.WRITE_CACHE,
            FileActionType.ENSURE_DIR,
            FileActionType.DELETE_ITEM,
        ]
        for mut_type in mutating_types:
            action = NormalFileAction(
                action_type=mut_type,
                src_path=Path("/src/file.txt"),
                dst_path=Path("/dst/file.txt"),
            )
            self.assertTrue(is_mutating_action(action))

        ws_root = Path("/workspace").resolve()
        cache_action = NormalFileAction(
            action_type=FileActionType.WRITE_CACHE,
            dst_path=ws_root / "render/pkg/.drift/render_lock.json",
        )
        self.assertIn(
            "💾 [WRITE_CACHE]     render/pkg/.drift/render_lock.json",
            format_action_line(cache_action, drift_root=ws_root),
        )
        self.assertEqual(format_action_summary([cache_action]), "1 cache")

    def test_package_uninstall_plan_verbose_filtering(self) -> None:
        """Verifies PackageUninstallPlan.format_text obeys verbosity filtering and relative backup path formatting."""
        repo_root = Path("/repo").resolve()
        opt_app = Path("/opt/app").resolve()
        plan = PackageUninstallPlan(
            package="uninstall_test",
            drift_root=repo_root,
            target_directory=opt_app.as_posix(),
            actions=[
                NormalFileAction(
                    action_type=FileActionType.DELETE_ITEM,
                    dst_path=opt_app / "binary",
                ),
                NormalFileAction(
                    action_type=FileActionType.BACKUP_PRUNE,
                    src_path=repo_root / "backup/uninstall_test/overwritten/binary",
                    dst_path=opt_app / "binary",
                ),
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=opt_app / "keep",
                    dst_path=opt_app / "keep",
                ),
                NormalFileAction(
                    action_type=FileActionType.INFO_MESSAGE,
                    reason="Skipped unmanaged file",
                ),
            ],
        )
        non_verbose = plan.format_text(verbose=False)
        self.assertIn("DELETE_ITEM", non_verbose)
        self.assertIn("backup/uninstall_test/overwritten/binary", non_verbose)
        self.assertNotIn(f"{repo_root.as_posix()}/", non_verbose)
        self.assertNotIn("SKIP_IDENTICAL", non_verbose)
        self.assertNotIn("[INFO]", non_verbose)

        verbose = plan.format_text(verbose=True)
        self.assertIn("DELETE_ITEM", verbose)
        self.assertIn("SKIP_IDENTICAL", verbose)
        self.assertIn("[INFO]", verbose)

    def test_add_resource_plan_verbose_filtering(self) -> None:
        """Verifies AddResourcePlan.format_text obeys verbosity filtering and relative destination path formatting."""
        repo_root = Path("/repo").resolve()
        host_dir = Path("/host").resolve()
        plan = AddResourcePlan(
            package="add_test",
            drift_root=repo_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.CREATE_COPY,
                    src_path=host_dir / "file.conf",
                    dst_path=repo_root / "src/add_test/file.conf",
                ),
                NormalFileAction(
                    action_type=FileActionType.SKIP_IDENTICAL,
                    src_path=host_dir / "same.conf",
                    dst_path=repo_root / "src/add_test/same.conf",
                ),
            ],
        )
        non_verbose = plan.format_text(verbose=False)
        self.assertIn("CREATE_COPY", non_verbose)
        self.assertIn(f"{host_dir.as_posix()}/file.conf -> src/add_test/file.conf", non_verbose)
        self.assertNotIn(f"{repo_root.as_posix()}/", non_verbose)
        self.assertNotIn("SKIP_IDENTICAL", non_verbose)

        verbose = plan.format_text(verbose=True)
        self.assertIn("CREATE_COPY", verbose)
        self.assertIn("SKIP_IDENTICAL", verbose)

    def test_required_drift_root_validation_and_json_omission_across_leaf_plans(self) -> None:
        """Verifies all 7 leaf plan/preview models require an absolute Path drift_root and omit it from JSON."""
        leaf_classes = (
            PackageRenderResult,
            PackageStagePlan,
            PackageInstallPlan,
            PackageUninstallPlan,
            PackageReverseSyncPlan,
            AddResourcePlan,
            PackageDeployPreview,
        )
        for cls in leaf_classes:
            with self.assertRaises(TypeError):
                cls("pkg")  # type: ignore[call-arg]
            for bad_type in ("relative/path", None, 123):
                with self.assertRaises(TypeError):
                    cls("pkg", bad_type)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                cls("pkg", Path("relative/path"))
            if sys.platform == "win32":
                for part_p in (Path("/workspace"), Path("\\workspace"), Path("C:workspace")):
                    with self.assertRaises(ValueError):
                        cls("pkg", part_p)

            valid = cls("pkg", Path("/workspace").resolve())
            self.assertNotIn("drift_root", valid.to_dict())
            self.assertNotIn("drift_root", json.loads(valid.to_json()))


if __name__ == "__main__":
    unittest.main()

