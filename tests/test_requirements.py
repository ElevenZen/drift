"""Tests for package requirements checking and probe hooks in Drift."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from drift.config.package_config import PackageConfig
from drift.config.package_requirements import PackageRequirements
from drift.config.package_hooks import PackageHooks
from drift.hooks.lifecycle_hooks import HookExecFlags
from drift.config.workspace_config import WorkspaceConfig
from drift.render.render_package import render_package
from drift.core.exceptions import ConfigError
from drift.utils.toml_utils import parse_toml
from drift.utils.host_facts import get_cached_system_facts
from drift.core.constants import (
    DRIFT_HOOKS_DIR_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_HOOKS_DIR_NAME,
)


class TestPackageRequirements(unittest.TestCase):
    """Unit tests for declarative PackageRequirements."""

    def test_empty_requirements_satisfied(self) -> None:
        req = PackageRequirements()
        is_met, reason = req.check_requirements()
        self.assertTrue(is_met)
        self.assertIsNone(reason)

    def test_os_requirement_matching(self) -> None:
        req = PackageRequirements(os=("linux", "darwin"))
        is_met, reason = req.check_requirements(facts={"drift_os": "linux"})
        self.assertTrue(is_met)
        self.assertIsNone(reason)

        is_met, reason = req.check_requirements(facts={"drift_os": "windows"})
        self.assertFalse(is_met)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn("Host OS 'windows' not in required list", reason)

    def test_arch_requirement_matching(self) -> None:
        req = PackageRequirements(arch=("x86_64", "aarch64"))
        is_met, reason = req.check_requirements(facts={"drift_arch": "x86_64"})
        self.assertTrue(is_met)
        self.assertIsNone(reason)

        is_met, reason = req.check_requirements(facts={"drift_arch": "armv7l"})
        self.assertFalse(is_met)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn("Host architecture 'armv7l' not in required list", reason)

    def test_distro_requirement_matching(self) -> None:
        req = PackageRequirements(distro=("arch", "ubuntu"))
        is_met, reason = req.check_requirements(facts={"drift_distro": "arch"})
        self.assertTrue(is_met)
        self.assertIsNone(reason)

        is_met, reason = req.check_requirements(facts={"drift_distro": "fedora"})
        self.assertFalse(is_met)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn("Linux distribution 'fedora' not in required list", reason)

    def test_binary_requirement_matching(self) -> None:
        req = PackageRequirements(binary=("git", "nonexistent_binary_xyz_123"))
        with patch("shutil.which", side_effect=lambda b: "/usr/bin/" + b if b == "git" else None):
            is_met, reason = req.check_requirements()
            self.assertFalse(is_met)
            self.assertIsNotNone(reason)
            assert reason is not None
            self.assertIn("Required binary 'nonexistent_binary_xyz_123' not found in PATH", reason)

        with patch("shutil.which", return_value="/usr/bin/tool"):
            is_met, reason = req.check_requirements()
            self.assertTrue(is_met)
            self.assertIsNone(reason)

    def test_env_requirement_matching(self) -> None:
        req = PackageRequirements(env=("WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"))
        with patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": "/run/user/1000"}):
            is_met, reason = req.check_requirements()
            self.assertTrue(is_met)
            self.assertIsNone(reason)

        with patch.dict(os.environ, {"WAYLAND_DISPLAY": "", "XDG_RUNTIME_DIR": "/run/user/1000"}):
            is_met, reason = req.check_requirements()
            self.assertFalse(is_met)
            self.assertIsNotNone(reason)
            assert reason is not None
            self.assertIn("Required environment variable 'WAYLAND_DISPLAY' is unset or empty", reason)

    def test_match_ip_address_function(self) -> None:
        from drift.config.package_requirements import match_ip_address, match_ip_addresses

        # Exact match
        self.assertTrue(match_ip_address("192.168.1.1", "192.168.1.1"))
        self.assertFalse(match_ip_address("192.168.1.1", "192.168.1.2"))

        # Wildcard match (including middle/suffix glob and IPv6 case-insensitivity)
        self.assertTrue(match_ip_address("10.0.*", "10.0.1.5"))
        self.assertTrue(match_ip_address("192.168.*", "192.168.100.1"))
        self.assertFalse(match_ip_address("10.0.*", "10.1.0.5"))
        self.assertTrue(match_ip_address("192.*.1.10", "192.168.1.10"))
        self.assertFalse(match_ip_address("192.*.1.10", "192.168.2.9"))
        self.assertTrue(match_ip_address("2001:DB8:*", "2001:db8:abcd::1"))
        self.assertTrue(match_ip_address("2001:DB8::1", "2001:db8:0:0:0:0:0:1"))

        # CIDR match
        self.assertTrue(match_ip_address("192.168.1.0/24", "192.168.1.254"))
        self.assertFalse(match_ip_address("192.168.1.0/24", "192.168.2.1"))
        self.assertTrue(match_ip_address("10.0.0.0/8", "10.254.254.254"))

        # Invalid CIDR handled gracefully
        self.assertFalse(match_ip_address("invalid/cidr/999", "10.0.0.1"))

        # IPv6 exact match
        self.assertTrue(match_ip_address("2001:db8::1", "2001:db8::1"))
        self.assertFalse(match_ip_address("2001:db8::1", "2001:db8::2"))

        # IPv6 CIDR match
        self.assertTrue(match_ip_address("2001:db8::/32", "2001:db8::abcd"))
        self.assertFalse(match_ip_address("2001:db8::/32", "2001:db9::1"))
        self.assertTrue(match_ip_address("fd00::/8", "fd12:3456:789a::1"))
        self.assertTrue(match_ip_address("fe80::/10", "fe80::1"))

        # IPv6 wildcard match
        self.assertTrue(match_ip_address("2001:db8:*", "2001:db8:abcd::1"))
        self.assertFalse(match_ip_address("2001:db8:*", "2001:db9::1"))

        # Cross-version mismatch handled gracefully (should not crash)
        self.assertFalse(match_ip_address("192.168.1.0/24", "2001:db8::1"))
        self.assertFalse(match_ip_address("2001:db8::/32", "192.168.1.1"))

        # match_ip_addresses list test
        self.assertTrue(match_ip_addresses(["10.0.0.0/8", "172.16.*"], ["192.168.1.1", "172.16.50.2"]))
        self.assertFalse(match_ip_addresses(["10.0.0.0/8"], ["192.168.1.1", "172.16.50.2"]))

        # match_ip_addresses with mixed IPv4 + IPv6
        self.assertTrue(match_ip_addresses(["fd00::/8"], ["192.168.1.1", "fd12::1"]))
        self.assertFalse(match_ip_addresses(["fd00::/8"], ["192.168.1.1", "2001:db8::1"]))

        # match_ip_addresses with lazy generators (unmaterialized)
        patterns_gen = (p for p in ["10.0.0.0/8", "172.16.*"])
        ips_gen = (ip for ip in ["192.168.1.1", "172.16.50.2"])
        self.assertTrue(match_ip_addresses(patterns_gen, ips_gen))

    def test_is_useful_ip_filter(self) -> None:
        from drift.utils.host_facts import _is_useful_ip
        # IPv4
        self.assertTrue(_is_useful_ip("192.168.1.1"))
        self.assertTrue(_is_useful_ip("10.0.0.1"))
        self.assertFalse(_is_useful_ip("127.0.0.1"))
        self.assertFalse(_is_useful_ip("127.0.1.1"))
        # IPv6
        self.assertTrue(_is_useful_ip("2001:db8::1"))
        self.assertTrue(_is_useful_ip("fd00::1"))
        self.assertFalse(_is_useful_ip("::1"))
        self.assertFalse(_is_useful_ip("fe80::1"))
        self.assertFalse(_is_useful_ip("fe80::abcd:1234"))

    def test_system_facts_dataclass(self) -> None:
        from drift.utils.host_facts import SystemFacts
        facts = SystemFacts(
            os="linux",
            arch="x86_64",
            distro="arch",
            hostname="myhost",
            user="alice",
            ip_addresses=["192.168.1.100", "10.0.0.5"]
        )
        envs = facts.to_envs(ip_separator=";")
        self.assertEqual(envs["drift_os"], "linux")
        self.assertEqual(envs["drift_arch"], "x86_64")
        self.assertEqual(envs["drift_distro"], "arch")
        self.assertEqual(envs["drift_hostname"], "myhost")
        self.assertEqual(envs["drift_user"], "alice")
        self.assertEqual(envs["drift_ip_addresses"], "192.168.1.100;10.0.0.5")

    def test_ip_exact_requirement_matching(self) -> None:
        req = PackageRequirements(ip=("192.168.1.50",))
        is_met, reason = req.check_requirements(facts={"drift_ip_addresses": "192.168.1.50;10.0.0.1"})
        self.assertTrue(is_met)
        self.assertIsNone(reason)

        is_met, reason = req.check_requirements(facts={"drift_ip_addresses": "172.16.0.1;10.0.0.1"})
        self.assertFalse(is_met)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn("Host IP addresses", reason)
        self.assertIn("192.168.1.50", reason)

    def test_ip_cidr_subnet_requirement_matching(self) -> None:
        req = PackageRequirements(ip=("192.168.1.0/24", "10.0.0.0/8"))
        is_met, reason = req.check_requirements(facts={"drift_ip_addresses": "192.168.1.150"})
        self.assertTrue(is_met)
        self.assertIsNone(reason)

        is_met, reason = req.check_requirements(facts={"drift_ip_addresses": "10.50.1.20"})
        self.assertTrue(is_met)
        self.assertIsNone(reason)

        is_met, reason = req.check_requirements(facts={"drift_ip_addresses": "172.16.0.1"})
        self.assertFalse(is_met)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn("192.168.1.0/24", reason)

    def test_ip_wildcard_requirement_matching(self) -> None:
        req = PackageRequirements(ip=("192.168.*",))
        is_met, reason = req.check_requirements(facts={"drift_ip_addresses": "192.168.5.12"})
        self.assertTrue(is_met)
        self.assertIsNone(reason)

        is_met, reason = req.check_requirements(facts={"drift_ip_addresses": "10.0.0.1"})
        self.assertFalse(is_met)

    def test_from_dict_parsing_and_canonical_keys(self) -> None:
        data = {
            "os": ["linux"],
            "arch": "x86_64",
            "distro": ["arch", "ubuntu"],
            "binary": ["sway", "waybar"],
            "env": ["WAYLAND_DISPLAY"],
            "ip": ["192.168.1.0/24", "10.0.0.*"],
        }
        req = PackageRequirements.from_dict(data, package_name="sway")
        self.assertEqual(req.os, ("linux",))
        self.assertEqual(req.arch, ("x86_64",))
        self.assertEqual(req.distro, ("arch", "ubuntu"))
        self.assertEqual(req.binary, ("sway", "waybar"))
        self.assertEqual(req.env, ("WAYLAND_DISPLAY",))
        self.assertEqual(req.ip, ("192.168.1.0/24", "10.0.0.*"))
        self.assertEqual(PackageRequirements.from_dict({"binary": "git"}).binary, ("git",))
        self.assertEqual(PackageRequirements.from_dict({"os": []}).os, ())

        # Removed aliases raise ConfigError with 'Did you mean' hints
        for bad_key, expected_hint in (
            ("ips", "Did you mean 'ip'?"),
            ("ip_addresses", "Did you mean 'ip'?"),
            ("binaries", "Did you mean 'binary'?"),
        ):
            with self.assertRaises(ConfigError) as cm_alias:
                PackageRequirements.from_dict({bad_key: ["val"]}, package_name="sway")
            self.assertIn(expected_hint, str(cm_alias.exception))

        # Empty strings in scalar or list are rejected (fail-closed)
        for bad_empty in ({"os": ""}, {"os": "   "}, {"os": [""]}, {"binary": ["git", ""]}):
            with self.assertRaises(ConfigError):
                PackageRequirements.from_dict(bad_empty, package_name="sway")

        # create() strips whitespace and rejects bare strings/bytes; validate() rejects untrimmed strings
        created = PackageRequirements.create(os=[" linux "], binary=(" git ",))
        self.assertEqual(created.os, ("linux",))
        self.assertEqual(created.binary, ("git",))
        with self.assertRaises(ConfigError) as cm_bare:
            PackageRequirements.create(os="linux", binary=b"git")  # type: ignore[arg-type]
        self.assertIn("'os' in PackageRequirements.create()", str(cm_bare.exception))
        self.assertIn("'binary' in PackageRequirements.create()", str(cm_bare.exception))
        with self.assertRaises(ConfigError):
            PackageRequirements(os=(" linux ",))

    def test_from_dict_validation_unknown_keys(self) -> None:
        with self.assertRaises(ConfigError):
            PackageRequirements.from_dict({"unknown_key": "val"}, package_name="test")

    def test_validate_multi_error_aggregation_and_docstring(self) -> None:
        """Verifies PackageRequirements.validate aggregates all field errors functionally and documents its invariants."""
        self.assertIsNotNone(PackageRequirements.validate.__doc__)
        assert PackageRequirements.validate.__doc__ is not None
        self.assertIn("REQUIREMENT_FIELDS", PackageRequirements.validate.__doc__)
        self.assertIn("tuple", PackageRequirements.validate.__doc__)

        with self.assertRaises(ConfigError) as cm:
            PackageRequirements(
                os=["linux"],  # type: ignore[arg-type]
                arch="x86_64",  # type: ignore[arg-type]
                binary=("git", "", 123),  # type: ignore[arg-type]
            )
        err_msg = str(cm.exception)
        self.assertIn("'os' under requirements must be a sequence of non-empty strings.", err_msg)
        self.assertIn("'arch' under requirements must be a sequence of non-empty strings.", err_msg)
        self.assertIn("'binary' under requirements must be a sequence of non-empty strings.", err_msg)

    def test_binary_requirement_explicit_empty_env_and_windows_case_insensitive_path(self) -> None:
        """Regression test (P0-3): explicit env={} must not fall back to host os.environ['PATH']; Windows looks up Path case-insensitively."""
        from unittest.mock import patch
        from drift.utils.env_utils import get_env_path_value

        # 1. Explicit empty env={} must never fall back to host PATH for a standard binary like python3/sh
        req = PackageRequirements(binary=("python3",))
        is_met, reason = req.check_requirements(facts={}, env={})
        self.assertFalse(is_met)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn("python3", reason)

        # 2. Windows case-insensitive PATH lookup via get_env_path_value
        with patch("drift.utils.env_utils.sys.platform", "win32"):
            self.assertEqual(get_env_path_value({"Path": "C:\\Tools;C:\\Bin"}), "C:\\Tools;C:\\Bin")
            self.assertEqual(get_env_path_value({}), "")
        with patch("drift.utils.env_utils.sys.platform", "linux"):
            self.assertEqual(get_env_path_value({"Path": "/ignored"}), "")
            self.assertEqual(get_env_path_value({"PATH": "/usr/bin"}), "/usr/bin")


class TestPackageProbeAndRenderPipeline(unittest.TestCase):
    """Integration tests for requirement evaluation in render_package."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()
        (self.drift_root / "config").mkdir(parents=True)
        (self.drift_root / "src").mkdir(parents=True)
        (self.drift_root / "render").mkdir(parents=True)
        (self.drift_root / "install").mkdir(parents=True)

        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_render_package_skipped_due_to_declarative_requirement(self) -> None:
        """Verifies package is skipped when host OS does not match required OS list."""
        pkg_dir = self.drift_root / "src" / "sway_pkg"
        pkg_dir.mkdir(parents=True)

        host_os = get_cached_system_facts()["drift_os"]
        non_matching_os = "windows" if host_os != "windows" else "darwin"

        (pkg_dir / "drift_package.toml").write_text(f"""
        [package]
        install_method = "symlink"

        [package.requirements]
        os = ["{non_matching_os}"]
        """, encoding="utf-8")

        (pkg_dir / "config.txt").write_text("Sway Config", encoding="utf-8")

        res = render_package(self.workspace_config, pkg_dir)
        self.assertEqual(res.status, "SKIPPED")
        self.assertIsNotNone(res.skip_reason)
        assert res.skip_reason is not None
        self.assertIn(f"Host OS '{host_os}' not in required list", res.skip_reason)
        self.assertIn(non_matching_os, res.skip_reason)
        # Ensure render directory was not populated with config.txt
        render_dest = self.drift_root / "render" / "sway_pkg" / "config.txt"
        self.assertFalse(render_dest.exists())

    def test_render_package_skipped_with_foreign_os_absolute_paths_and_hooks(self) -> None:
        """Verifies OS-excluded packages declaring foreign absolute paths and hooks skip cleanly through render_package."""
        pkg_dir = self.drift_root / "src" / "foreign_abs_pkg"
        pkg_dir.mkdir(parents=True)

        host_os = get_cached_system_facts()["drift_os"]
        if host_os == "windows":
            foreign_os = "linux"
            foreign_target = "/etc/systemd/system"
            foreign_hook_file = "/opt/hooks/foreign_pkg.py"
            foreign_hook_cmd = "/usr/bin/systemctl daemon-reload"
        else:
            foreign_os = "windows"
            foreign_target = "C:/ProgramData/ForeignApp"
            foreign_hook_file = "C:/tools/foreign_pkg.py"
            foreign_hook_cmd = "C:/Windows/System32/cmd.exe /c echo hi"

        (pkg_dir / "drift_package.toml").write_text(
            f"""
            [package]
            target_directory = "{foreign_target}"
            hook_file = "{foreign_hook_file}"

            [package.requirements]
            os = ["{foreign_os}"]

            [hooks]
            post_install = "{foreign_hook_cmd}"
            """,
            encoding="utf-8",
        )
        (pkg_dir / "config.txt").write_text("Foreign OS Config", encoding="utf-8")

        res = render_package(self.workspace_config, pkg_dir)
        self.assertEqual(res.status, "SKIPPED")
        self.assertIsNotNone(res.skip_reason)
        self.assertIn(foreign_os, res.skip_reason or "")
        self.assertFalse((self.drift_root / "render" / "foreign_abs_pkg").exists())

        # Fail-fast guards across downstream primitives on an OS-incompatible source package:
        # 1. drift hook --from source fails loudly with OS mismatch instead of "No hooks are configured"
        from drift.core.constants import PackageTier
        from drift.core.exceptions import ConfigError
        from drift.hooks.trigger_hook import run_primitive_trigger_hook
        from drift.models import PackageHealthStatus
        from drift.primitives.add_resource import prepare_add_resources
        from drift.primitives.package_health import run_one_package_health_probe, run_primitive_health_checks

        with self.assertRaises(ConfigError) as cm_hook:
            run_primitive_trigger_hook(
                self.workspace_config,
                package_name="foreign_abs_pkg",
                hook_name="post_install",
                from_tier=PackageTier.SOURCE,
            )
        self.assertIn(f"Host OS '{host_os}' not in required list", str(cm_hook.exception))
        self.assertNotIn("No hooks are configured", str(cm_hook.exception))

        # 2. drift health --from source reports SKIPPED (not misleading NO_HOOK or ERROR)
        one_health = run_one_package_health_probe(
            self.workspace_config,
            pkg="foreign_abs_pkg",
            from_tier=PackageTier.SOURCE,
        )
        self.assertEqual(one_health.status, PackageHealthStatus.SKIPPED)
        self.assertIn(f"Host OS '{host_os}' not in required list", one_health.error_message or "")

        all_health = run_primitive_health_checks(
            self.workspace_config,
            package_names=["foreign_abs_pkg"],
            from_tier=PackageTier.SOURCE,
        )
        self.assertEqual(all_health.status, "SUCCESS")
        self.assertEqual(all_health.skipped_count, 1)
        self.assertEqual(all_health.unhealthy_count, 0)
        self.assertIn("[SKIPPED]", all_health.format_text())
        self.assertIn(foreign_os, all_health.format_text())

        # 3. drift add refuses to use placeholder target_directory on an OS-incompatible package
        dummy_host_file = Path(self.temp_dir.name) / "dummy_host.txt"
        dummy_host_file.write_text("host", encoding="utf-8")
        with self.assertRaises(ConfigError) as cm_add:
            prepare_add_resources(
                self.workspace_config,
                package_name="foreign_abs_pkg",
                import_paths=[dummy_host_file],
                dry_run=True,
            )
        self.assertIn(f"Host OS '{host_os}' not in required list", str(cm_add.exception))

    def test_render_package_succeeds_when_declarative_os_requirement_matches(self) -> None:
        """Verifies package renders successfully when host OS matches requirement."""
        pkg_dir = self.drift_root / "src" / "matching_os_pkg"
        pkg_dir.mkdir(parents=True)

        host_os = get_cached_system_facts()["drift_os"]

        (pkg_dir / "drift_package.toml").write_text(f"""
        [package]
        install_method = "symlink"

        [package.requirements]
        os = ["{host_os}"]
        """, encoding="utf-8")

        (pkg_dir / "config.txt").write_text("Active OS Config", encoding="utf-8")

        res = render_package(self.workspace_config, pkg_dir)
        self.assertEqual(res.status, "SUCCESS")
        self.assertIsNone(res.skip_reason)
        render_dest = self.drift_root / "render" / "matching_os_pkg" / "config.txt"
        self.assertTrue(render_dest.exists())
        self.assertEqual(render_dest.read_text(encoding="utf-8"), "Active OS Config")

    def test_render_package_multi_os_requirement_evaluation(self) -> None:
        """Verifies package evaluation against multi-OS requirement lists."""
        host_os = get_cached_system_facts()["drift_os"]

        # 1. Matching multi-OS list containing host OS
        pkg_pass = self.drift_root / "src" / "multi_pass_pkg"
        pkg_pass.mkdir(parents=True)
        (pkg_pass / "drift_package.toml").write_text(f"""
        [package]
        install_method = "symlink"

        [package.requirements]
        os = ["unsupported_os_1", "{host_os}", "unsupported_os_2"]
        """, encoding="utf-8")
        (pkg_pass / "data.txt").write_text("multi-pass", encoding="utf-8")

        res_pass = render_package(self.workspace_config, pkg_pass)
        self.assertEqual(res_pass.status, "SUCCESS")
        self.assertIsNone(res_pass.skip_reason)
        self.assertTrue((self.drift_root / "render" / "multi_pass_pkg" / "data.txt").exists())

        # 2. Failing multi-OS list omitting host OS
        pkg_fail = self.drift_root / "src" / "multi_fail_pkg"
        pkg_fail.mkdir(parents=True)
        (pkg_fail / "drift_package.toml").write_text("""
        [package]
        install_method = "symlink"

        [package.requirements]
        os = ["unsupported_os_1", "unsupported_os_2"]
        """, encoding="utf-8")
        (pkg_fail / "data.txt").write_text("multi-fail", encoding="utf-8")

        res_fail = render_package(self.workspace_config, pkg_fail)
        self.assertEqual(res_fail.status, "SKIPPED")
        self.assertIsNotNone(res_fail.skip_reason)
        assert res_fail.skip_reason is not None
        self.assertIn(f"Host OS '{host_os}' not in required list", res_fail.skip_reason)
        self.assertFalse((self.drift_root / "render" / "multi_fail_pkg" / "data.txt").exists())

    def test_render_package_declarative_requirements_immune_to_ambient_environ_pollution(self) -> None:
        """Verifies requirement evaluation uses genuine system facts, isolated from ambient os.environ pollution."""
        host_os = get_cached_system_facts()["drift_os"]
        ambient_spoofed_os = "spoofed_ambient_os"

        with patch.dict(os.environ, {"drift_os": ambient_spoofed_os}, clear=False):
            # A. Ambient spoofing cannot satisfy requirements
            pkg_spoofed = self.drift_root / "src" / "spoofed_pkg"
            pkg_spoofed.mkdir(parents=True)
            (pkg_spoofed / "drift_package.toml").write_text(f"""
            [package]
            install_method = "symlink"

            [package.requirements]
            os = ["{ambient_spoofed_os}"]
            """, encoding="utf-8")
            (pkg_spoofed / "app.conf").write_text("content", encoding="utf-8")

            res_spoofed = render_package(self.workspace_config, pkg_spoofed)
            self.assertEqual(res_spoofed.status, "SKIPPED")
            self.assertIsNotNone(res_spoofed.skip_reason)
            assert res_spoofed.skip_reason is not None
            self.assertIn(f"Host OS '{host_os}' not in required list", res_spoofed.skip_reason)

            # B. Ambient pollution cannot break genuine matching requirements
            pkg_genuine = self.drift_root / "src" / "genuine_pkg"
            pkg_genuine.mkdir(parents=True)
            (pkg_genuine / "drift_package.toml").write_text(f"""
            [package]
            install_method = "symlink"

            [package.requirements]
            os = ["{host_os}"]
            """, encoding="utf-8")
            (pkg_genuine / "app.conf").write_text("content", encoding="utf-8")

            res_genuine = render_package(self.workspace_config, pkg_genuine)
            self.assertEqual(res_genuine.status, "SUCCESS")
            self.assertIsNone(res_genuine.skip_reason)

            # C. Zero environment leaks: caller's ambient environ remains intact
            self.assertEqual(os.environ.get("drift_os"), ambient_spoofed_os)

    def test_render_package_declarative_arch_and_combined_requirements(self) -> None:
        """Verifies architecture requirements and combination OS + Arch matching."""
        host_os = get_cached_system_facts()["drift_os"]
        host_arch = get_cached_system_facts()["drift_arch"]

        # 1. Matching OS but mismatching arch -> SKIPPED
        pkg_bad_arch = self.drift_root / "src" / "bad_arch_pkg"
        pkg_bad_arch.mkdir(parents=True)
        (pkg_bad_arch / "drift_package.toml").write_text(f"""
        [package]
        install_method = "symlink"

        [package.requirements]
        os = ["{host_os}"]
        arch = ["unsupported_arch_99"]
        """, encoding="utf-8")
        (pkg_bad_arch / "file.txt").write_text("bad-arch", encoding="utf-8")

        res_bad_arch = render_package(self.workspace_config, pkg_bad_arch)
        self.assertEqual(res_bad_arch.status, "SKIPPED")
        self.assertIsNotNone(res_bad_arch.skip_reason)
        assert res_bad_arch.skip_reason is not None
        self.assertIn(f"Host architecture '{host_arch}' not in required list", res_bad_arch.skip_reason)
        self.assertFalse((self.drift_root / "render" / "bad_arch_pkg" / "file.txt").exists())

        # 2. Both OS and arch match -> SUCCESS
        pkg_good_both = self.drift_root / "src" / "good_both_pkg"
        pkg_good_both.mkdir(parents=True)
        (pkg_good_both / "drift_package.toml").write_text(f"""
        [package]
        install_method = "symlink"

        [package.requirements]
        os = ["{host_os}"]
        arch = ["{host_arch}"]
        """, encoding="utf-8")
        (pkg_good_both / "file.txt").write_text("good-both", encoding="utf-8")

        res_good_both = render_package(self.workspace_config, pkg_good_both)
        self.assertEqual(res_good_both.status, "SUCCESS")
        self.assertIsNone(res_good_both.skip_reason)
        self.assertTrue((self.drift_root / "render" / "good_both_pkg" / "file.txt").exists())

    def test_render_package_probe_hook_success(self) -> None:
        pkg_dir = self.drift_root / "src" / "probe_pkg"
        pkg_dir.mkdir(parents=True)
        hooks_dir = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True)

        probe_script = hooks_dir / "probe.sh"
        probe_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        probe_script.chmod(0o755)

        (pkg_dir / "drift_package.toml").write_text("""
        [package]
        install_method = "symlink"

        [hooks]
        probe = "drift_hooks/probe.sh"
        """, encoding="utf-8")

        (pkg_dir / "app.conf").write_text("app settings", encoding="utf-8")

        res = render_package(self.workspace_config, pkg_dir)
        self.assertEqual(res.status, "SUCCESS")
        self.assertIsNone(res.skip_reason)
        render_dest = self.drift_root / "render" / "probe_pkg" / "app.conf"
        self.assertTrue(render_dest.exists())

    def test_render_package_probe_hook_failure_skips_package(self) -> None:
        pkg_dir = self.drift_root / "src" / "failed_probe_pkg"
        pkg_dir.mkdir(parents=True)
        hooks_dir = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True)

        probe_script = hooks_dir / "probe.sh"
        probe_script.write_text("#!/bin/sh\necho 'Wayland session not found' >&2\nexit 1\n", encoding="utf-8")
        probe_script.chmod(0o755)

        (pkg_dir / "drift_package.toml").write_text("""
        [package]
        install_method = "symlink"

        [hooks]
        probe = "drift_hooks/probe.sh"
        """, encoding="utf-8")

        (pkg_dir / "app.conf").write_text("app settings", encoding="utf-8")

        from drift.render.render_package import RenderOptions
        res = render_package(
            self.workspace_config, pkg_dir, options=RenderOptions(flags=HookExecFlags(streaming=False))
        )
        self.assertEqual(res.status, "SKIPPED")
        self.assertIsNotNone(res.skip_reason)
        assert res.skip_reason is not None
        self.assertIn("Probe hook failed", res.skip_reason)
        self.assertIn("Wayland session not found", res.skip_reason)

        render_dest = self.drift_root / "render" / "failed_probe_pkg" / "app.conf"
        self.assertFalse(render_dest.exists())

    def test_no_hooks_flag_bypasses_probe_hook(self) -> None:
        pkg_dir = self.drift_root / "src" / "bypassed_probe_pkg"
        pkg_dir.mkdir(parents=True)
        hooks_dir = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True)

        probe_script = hooks_dir / "probe.sh"
        probe_script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        probe_script.chmod(0o755)

        (pkg_dir / "drift_package.toml").write_text("""
        [package]
        install_method = "symlink"

        [hooks]
        probe = "drift_hooks/probe.sh"
        """, encoding="utf-8")

        (pkg_dir / "app.conf").write_text("app settings", encoding="utf-8")

        # Running with no_hooks=True should ignore failing probe hook
        from drift.hooks.lifecycle_hooks import HookExecFlags
        from drift.render.render_package import RenderOptions
        res = render_package(self.workspace_config, pkg_dir, options=RenderOptions(flags=HookExecFlags(no_hooks=True)))
        self.assertEqual(res.status, "SUCCESS")

    def test_render_package_templated_probe_hook(self) -> None:
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry

        self.workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(name="envst", suffix="envst", render_command=("internal",))
        ])

        pkg_dir = self.drift_root / "src" / "templated_probe_pkg"
        pkg_dir.mkdir(parents=True)
        hooks_dir = pkg_dir / DRIFT_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True)

        # Template probe script checking injected variable
        probe_template = hooks_dir / "check.sh.envst"
        probe_template.write_text("""#!/bin/sh
if [ "$PROBE_EXPECTED" = "allow" ]; then
    exit 0
else
    echo "Expected 'allow', got '$PROBE_EXPECTED'" >&2
    exit 1
fi
""", encoding="utf-8")
        probe_template.chmod(0o755)

        (pkg_dir / "drift_package.toml").write_text("""
        [package]
        install_method = "symlink"

        [env.override]
        PROBE_EXPECTED = "allow"

        [hooks]
        probe = "drift_hooks/check.sh"
        """, encoding="utf-8")

        (pkg_dir / "app.conf").write_text("app settings", encoding="utf-8")

        res = render_package(self.workspace_config, pkg_dir)
        self.assertEqual(res.status, "SUCCESS")

        # Verify rendered probe script exists in render directory
        render_probe = self.drift_root / "render" / "templated_probe_pkg" / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "check.sh"
        self.assertTrue(render_probe.exists())
        self.assertIn('"allow" = "allow"', render_probe.read_text(encoding="utf-8"))

    def test_render_package_ip_requirement(self) -> None:
        """Verifies render_package respects IP subnet requirement."""
        pkg_dir = self.drift_root / "src" / "lan_pkg"
        pkg_dir.mkdir(parents=True)

        (pkg_dir / "drift_package.toml").write_text("""
        [package]
        install_method = "symlink"

        [package.requirements]
        ip = ["192.168.1.0/24"]
        """, encoding="utf-8")

        (pkg_dir / "lan_app.conf").write_text("lan app settings", encoding="utf-8")

        # 1. Failing IP check
        with patch.dict("drift.utils.host_facts.SYSTEM_FACTS", {"drift_ip_addresses": "10.0.0.5;172.16.0.1"}):
            res = render_package(self.workspace_config, pkg_dir)
            self.assertEqual(res.status, "SKIPPED")
            self.assertIsNotNone(res.skip_reason)
            assert res.skip_reason is not None
            self.assertIn("192.168.1.0/24", res.skip_reason)
            self.assertFalse((self.drift_root / "render" / "lan_pkg" / "lan_app.conf").exists())

        # 2. Passing IP check
        with patch.dict("drift.utils.host_facts.SYSTEM_FACTS", {"drift_ip_addresses": "192.168.1.42;10.0.0.5"}):
            res = render_package(self.workspace_config, pkg_dir)
            self.assertEqual(res.status, "SUCCESS")
            self.assertTrue((self.drift_root / "render" / "lan_pkg" / "lan_app.conf").exists())

    def test_package_requirements_from_dict_aggregates_multiple_type_errors(self) -> None:
        """Verifies PackageRequirements.from_dict collects all simultaneous field errors into one ConfigError."""
        from drift.config.package_requirements import PackageRequirements
        from drift.core.exceptions import ConfigError

        with self.assertRaises(ConfigError) as cm:
            PackageRequirements.from_dict(
                {"os": 123, "arch": True, "ip": 456},
                package_name="bad_reqs_pkg",
            )
        err_msg = str(cm.exception)
        self.assertIn("'os' under requirements", err_msg)
        self.assertIn("'arch' under requirements", err_msg)
        self.assertIn("'ip' under requirements", err_msg)

    def test_58a_host_startup_isolation_and_skipped_deploy_stage_plan_contract(self) -> None:
        """Verifies 58A (pure host facts & startup env without package [env] self-satisfaction)
        and full downstream SKIPPED handling across render, stage, deploy, and plan.
        """
        from drift.core.exceptions import MissingDependencyError
        from drift.primitives.deploy_repo import execute_deploy_pipeline
        from drift.primitives.plan_repo import preview_deploy
        from drift.primitives.stage_repo import prepare_stage_packages
        from drift.utils.git_utils import configure_repo_git_user, git_init_repo

        for repo_name in ("render", "install"):
            repo_dir = self.drift_root / repo_name
            git_init_repo(repo_dir, repo_name)
            configure_repo_git_user(repo_dir, "Test User", "test@example.com")

        ws_cfg = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable_default=True,
        )
        host_os = get_cached_system_facts()["drift_os"]
        other_os = "darwin" if host_os != "darwin" else "linux"
        target_dir = self.drift_root.parent / f"{self.drift_root.name}_host_target"
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            # 1. 58A: [env.default]/[env.fallback]/[env.override] cannot spoof drift_os or self-satisfy requirements.env
            self_sat_dir = self.drift_root / "src" / "self_sat_pkg"
            self_sat_dir.mkdir(parents=True)
            (self_sat_dir / "drift_package.toml").write_text(
                f"""
[package]
install_method = "copy"
target_directory = "{target_dir.as_posix()}"

[package.requirements]
os = ["{host_os}"]
env = ["UNSET_HOST_STARTUP_VAR_58A"]

[env.override]
drift_os = "{other_os}"
UNSET_HOST_STARTUP_VAR_58A = "injected_by_package_env"
""",
                encoding="utf-8",
            )
            (self_sat_dir / "payload.txt").write_text("hello", encoding="utf-8")

            # Standalone evaluate_requirements works without outer package_envs() and rejects unset startup var
            standalone_cfg = PackageConfig.from_source_dir(self_sat_dir, ws_cfg, dry_run=True)
            is_ok, skip_msg = standalone_cfg.evaluate_requirements()
            self.assertFalse(is_ok)
            assert skip_msg is not None
            self.assertIn("UNSET_HOST_STARTUP_VAR_58A", skip_msg)

            # Cold render_package returns SKIPPED and leaves NO newly created render/<pkg>/ stub behind
            res_cold_skip = render_package(ws_cfg, self_sat_dir)
            self.assertEqual(res_cold_skip.status, "SKIPPED")
            self.assertFalse((self.drift_root / "render" / "self_sat_pkg").exists())

            # Remove self_sat_pkg before multi-package deploy/plan tests
            shutil.rmtree(self_sat_dir)

            # 2. Deploy & Stage & Plan with SKIPPED package + optional vs required dependent packages
            skip_pkg = self.drift_root / "src" / "skip_pkg"
            skip_pkg.mkdir(parents=True)
            (skip_pkg / "drift_package.toml").write_text(
                f"""
[package]
install_method = "copy"
target_directory = "{target_dir.as_posix()}"

[package.requirements]
os = ["{other_os}"]

[hooks]
post_install = "nonexistent_host_binary_for_other_os_xyz --reload"
""",
                encoding="utf-8",
            )
            (skip_pkg / "skip_only.conf").write_text("skip", encoding="utf-8")

            # Deploying ONLY a skipped package completes cleanly without staging, installing, or HookMissingError
            deploy_only_skip = execute_deploy_pipeline(ws_cfg, packages_to_deploy=["skip_pkg"])
            self.assertEqual(deploy_only_skip.deployed_packages, [])
            self.assertFalse((self.drift_root / "install" / "skip_pkg").exists())
            self.assertFalse((target_dir / "skip_only.conf").exists())

            # Package with OPTIONAL dependency on skip_pkg deploys cleanly while skip_pkg stays skipped
            opt_dep = self.drift_root / "src" / "opt_dep_pkg"
            opt_dep.mkdir(parents=True)
            (opt_dep / "drift_package.toml").write_text(
                f"""
[package]
install_method = "copy"
target_directory = "{target_dir.as_posix()}"
dependencies = [{{ name = "skip_pkg", optional = true }}]
""",
                encoding="utf-8",
            )
            (opt_dep / "opt.conf").write_text("opt_ok", encoding="utf-8")

            deploy_opt = execute_deploy_pipeline(ws_cfg)
            self.assertEqual([p.package for p in deploy_opt.deployed_packages], ["opt_dep_pkg"])
            self.assertTrue((target_dir / "opt.conf").is_file())
            self.assertFalse((self.drift_root / "install" / "skip_pkg").exists())

            # Even if a pre-existing render/skip_pkg/.drift/drift_package.toml exists (e.g. shared Git render/ repo),
            # standalone prepare_stage_packages excludes it because its declarative requirements are unmet
            preexisting_render_skip = self.drift_root / "render" / "skip_pkg" / DRIFT_INTERNAL_DIR_NAME
            preexisting_render_skip.mkdir(parents=True, exist_ok=True)
            (preexisting_render_skip / "drift_package.toml").write_text(
                f'[package]\nname = "skip_pkg"\ninstall_method = "copy"\ntarget_directory = "{target_dir.as_posix()}"\n'
                f'[package.requirements]\nos = ["{other_os}"]\n',
                encoding="utf-8",
            )
            stage_plan = prepare_stage_packages(ws_cfg)
            self.assertNotIn("skip_pkg", stage_plan.pkg_metadata)
            shutil.rmtree(self.drift_root / "render" / "skip_pkg")

            # Package with REQUIRED (optional = false) dependency on skipped uninstalled skip_pkg fails fast
            # in BOTH drift plan (preview_deploy) and drift deploy (execute_deploy_pipeline)
            req_dep = self.drift_root / "src" / "req_dep_pkg"
            req_dep.mkdir(parents=True)
            (req_dep / "drift_package.toml").write_text(
                f"""
[package]
install_method = "copy"
target_directory = "{target_dir.as_posix()}"
dependencies = ["skip_pkg"]
""",
                encoding="utf-8",
            )
            (req_dep / "req.conf").write_text("req_fail", encoding="utf-8")

            preview = preview_deploy(ws_cfg)
            self.assertEqual(preview.status, "FAILED")
            self.assertTrue(any(isinstance(err, MissingDependencyError) for err in preview.global_errors))

            with self.assertRaises(RuntimeError) as cm_dep:
                execute_deploy_pipeline(ws_cfg)
            self.assertIsInstance(cm_dep.exception.__cause__, MissingDependencyError)
            self.assertFalse((target_dir / "req.conf").exists())
        finally:
            shutil.rmtree(target_dir, ignore_errors=True)

    def test_check_requirements_env_case_insensitivity_on_windows_vs_unix(self) -> None:
        """Verifies [package.requirements] env lookup uses platform-aware get_env_value (case-insensitive on Windows, exact on Unix)."""
        import sys
        from unittest.mock import patch
        from drift.config.package_requirements import PackageRequirements

        reqs = PackageRequirements(env=("app_token",))
        with patch.object(sys, "platform", "win32"):
            ok_win, reason_win = reqs.check_requirements(env={"APP_TOKEN": "present"})
            self.assertTrue(ok_win)
            self.assertIsNone(reason_win)
            bad_win, bad_reason = reqs.check_requirements(env={"APP_TOKEN": ""})
            self.assertFalse(bad_win)
            self.assertIsNotNone(bad_reason)

        with patch.object(sys, "platform", "linux"):
            ok_unix, reason_unix = reqs.check_requirements(env={"APP_TOKEN": "present"})
            self.assertFalse(ok_unix)
            self.assertIsNotNone(reason_unix)
            ok_exact, _ = reqs.check_requirements(env={"app_token": "present"})
            self.assertTrue(ok_exact)


if __name__ == "__main__":
    unittest.main()
