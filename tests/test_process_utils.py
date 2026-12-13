"""Unit tests for process_utils module."""

import io
import sys
import unittest
import subprocess
from unittest.mock import patch

from drift.utils.process_utils import (
    strip_ansi,
    format_output,
    has_admin_privileges,
    assert_can_escalate,
    run_command,
    _resolve_windows_shell_executable,
)
from drift.core.constants import set_test_mode


class TestProcessUtils(unittest.TestCase):
    def test_strip_ansi(self) -> None:
        self.assertEqual(strip_ansi(None), "")
        self.assertEqual(strip_ansi(""), "")
        self.assertEqual(strip_ansi("plain text"), "plain text")
        # Color codes
        self.assertEqual(strip_ansi("\x1b[31mRed Text\x1b[0m"), "Red Text")
        self.assertEqual(strip_ansi("\x1b[1;32;40mBold Green\x1b[0m"), "Bold Green")
        self.assertEqual(strip_ansi("\x1b[38;5;196m256 Color\x1b[0m"), "256 Color")
        self.assertEqual(strip_ansi("\x1b[38;2;255;128;0mRGB Color\x1b[0m"), "RGB Color")
        # Style & Cursor sequences
        self.assertEqual(strip_ansi("\x1b[1m\x1b[4mUnderline Bold\x1b[22m\x1b[24m"), "Underline Bold")
        self.assertEqual(strip_ansi("\x1b[2K\x1b[1GProgress Line"), "Progress Line")
        # OSC escape sequences
        self.assertEqual(strip_ansi("\x1b]0;Window Title\x07Message"), "Message")
        # Bytes decoding
        self.assertEqual(strip_ansi(b"\x1b[33mYellow Bytes\x1b[0m"), "Yellow Bytes")

    def test_format_output(self) -> None:
        self.assertIsNone(format_output(None))
        self.assertIsNone(format_output(""))
        self.assertIsNone(format_output("   \n\t  "))
        self.assertIsNone(format_output(b""))
        self.assertEqual(format_output("hello world\n"), "hello world")
        self.assertEqual(format_output(b"hello bytes\n"), "hello bytes")
        self.assertEqual(format_output("\x1b[31;1mError: file missing\x1b[0m\n"), "Error: file missing")

    def test_has_admin_privileges(self) -> None:
        res = has_admin_privileges()
        self.assertIsInstance(res, bool)

    def test_run_command_non_streaming_success(self) -> None:
        res = run_command([sys.executable, "-c", "print('hello stdout')"], text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("hello stdout", res.stdout)

    def test_run_command_rejects_string_and_enforces_shell_false(self) -> None:
        with self.assertRaises(TypeError):
            run_command("echo hello")  # type: ignore[arg-type]

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(args=["echo"], returncode=0, stdout="", stderr="")
            run_command(["echo", "hello"], shell=True, text=True)
            self.assertFalse(mock_run.call_args.kwargs.get("shell"))

            run_command(["echo", "hello"], streaming=True, shell=True, text=True)
            self.assertFalse(mock_run.call_args.kwargs.get("shell"))

    def test_run_command_non_streaming_debug_logging(self) -> None:
        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm:
                run_command([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"], text=True)
            logs = "\n".join(cm.output)
            self.assertIn("[External] ", logs)
            self.assertIn("[External] Command exit code 0:", logs)
            self.assertIn("stdout:\nout", logs)
            self.assertIn("stderr:\nerr", logs)
        finally:
            set_test_mode(True, enable_logging=False)

    def test_run_command_non_streaming_error(self) -> None:
        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.utils.process_utils", level="ERROR") as cm:
                with self.assertRaises(subprocess.CalledProcessError) as ctx:
                    run_command([sys.executable, "-c", "import sys; print('failing', file=sys.stderr); sys.exit(42)"], text=True)
            self.assertEqual(ctx.exception.returncode, 42)
            self.assertIn("failing", ctx.exception.stderr)
            logs = "\n".join(cm.output)
            self.assertIn("Command failed with exit code 42:", logs)
        finally:
            set_test_mode(True, enable_logging=False)

    def test_run_command_streaming_success(self) -> None:
        res = run_command(
            [sys.executable, "-c", "import sys; print('live stream')"],
            streaming=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True
        )
        self.assertEqual(res.returncode, 0)
        self.assertIsNone(res.stdout)
        self.assertIsNone(res.stderr)

    def test_run_command_streaming_no_debug_dump(self) -> None:
        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm:
                run_command(
                    [sys.executable, "-c", "print('live output')"],
                    streaming=True,
                    stdout=subprocess.DEVNULL,
                    text=True
                )
            logs = "\n".join(cm.output)
            self.assertIn("[External] ", logs)
            self.assertNotIn("stdout:\nlive output", logs)
        finally:
            set_test_mode(True, enable_logging=False)

    def test_run_command_streaming_error(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            run_command(
                [sys.executable, "-c", "import sys; print('fatal error', file=sys.stderr); sys.exit(5)"],
                streaming=True,
                stderr=subprocess.DEVNULL,
                text=True
            )
        self.assertEqual(ctx.exception.returncode, 5)

    def test_run_command_streaming_timeout(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            run_command(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                streaming=True,
                text=True,
                timeout=0.1
            )
        self.assertAlmostEqual(ctx.exception.timeout, 0.1, places=1)

    def test_run_command_sudo_passthrough(self) -> None:
        with patch("drift.utils.process_utils.has_admin_privileges", return_value=True):
            res = run_command([sys.executable, "-c", "print('sudo ok')"], sudo=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("sudo ok", res.stdout)

    def test_run_command_suppress_output_success(self) -> None:
        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm:
                res = run_command(
                    [sys.executable, "-c", "import sys; print('hello suppressed'); print('err suppressed', file=sys.stderr)"],
                    text=True,
                    suppress_output=True,
                )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "hello suppressed")
            logs = "\n".join(cm.output)
            self.assertIn("[External] ", logs)
            self.assertIn("[External] Command exit code 0:", logs)
            self.assertNotIn("stdout:\nhello suppressed", logs)
            self.assertNotIn("stderr:\nerr suppressed", logs)
        finally:
            set_test_mode(True, enable_logging=False)

    def test_run_command_suppress_output_error(self) -> None:
        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm:
                with self.assertRaises(subprocess.CalledProcessError) as ctx:
                    run_command(
                        [sys.executable, "-c", "import sys; print('fatal error', file=sys.stderr); sys.exit(3)"],
                        text=True,
                        suppress_output=True,
                    )
            self.assertEqual(ctx.exception.returncode, 3)
            logs = "\n".join(cm.output)
            self.assertIn("Command failed with exit code 3:", logs)
            self.assertIn("stderr:\nfatal error", logs)
        finally:
            set_test_mode(True, enable_logging=False)

    def test_run_command_strips_ansi_in_debug_logs_and_errors(self) -> None:
        set_test_mode(True, enable_logging=True)
        try:
            # 1. Non-streaming success cleans debug logs and CompletedProcess
            with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm:
                res = run_command([
                    sys.executable, "-c",
                    "import sys; print('\\x1b[32mSUCCESS_COLOR\\x1b[0m'); print('\\x1b[33mWARN_COLOR\\x1b[0m', file=sys.stderr)"
                ], text=True)
            logs = "\n".join(cm.output)
            self.assertIn("stdout:\nSUCCESS_COLOR", logs)
            self.assertIn("stderr:\nWARN_COLOR", logs)
            self.assertNotIn("\x1b[32m", logs)
            self.assertNotIn("\x1b[33m", logs)
            self.assertEqual(res.stdout.strip(), "SUCCESS_COLOR")
            self.assertEqual(res.stderr.strip(), "WARN_COLOR")

            # 2. Non-streaming error cleans debug logs and CalledProcessError
            with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm:
                with self.assertRaises(subprocess.CalledProcessError) as ctx:
                    run_command([
                        sys.executable, "-c",
                        "import sys; print('\\x1b[31;1mFATAL_ERROR\\x1b[0m', file=sys.stderr); sys.exit(1)"
                    ], text=True)
            logs = "\n".join(cm.output)
            self.assertIn("stderr:\nFATAL_ERROR", logs)
            self.assertNotIn("\x1b[31;1m", logs)
            self.assertEqual(ctx.exception.stderr.strip(), "FATAL_ERROR")
            self.assertNotIn("\x1b[31;1m", ctx.exception.stderr)
        finally:
            set_test_mode(True, enable_logging=False)

    def test_windows_run_command_case_preserving_env_dedup(self) -> None:
        """Verifies run_command on Windows deduplicates case-colliding env keys while preserving winning casing."""
        from unittest.mock import MagicMock

        raw_env = {
            "Path": "C:/old",
            "PATH": "C:/new",
            "DRIFT_OS": "polluted",
            "drift_os": "windows",
            "DRIFT_CUSTOM_UPPER": "keep_upper",
            "user_lower": "keep_lower",
        }
        with patch.object(sys, "platform", "win32"), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_sub:
            run_command(["echo", "ok"], env=raw_env)
            passed_env = mock_sub.call_args.kwargs["env"]
            self.assertEqual(
                passed_env,
                {
                    "PATH": "C:/new",
                    "drift_os": "windows",
                    "DRIFT_CUSTOM_UPPER": "keep_upper",
                    "user_lower": "keep_lower",
                },
            )
            self.assertNotIn("Path", passed_env)
            self.assertNotIn("DRIFT_OS", passed_env)

            # When env is omitted, run_command leaves env unset rather than synthesizing a copy
            run_command(["echo", "inherit"])
            self.assertNotIn("env", mock_sub.call_args.kwargs)

    def test_resolve_windows_shell_executable(self) -> None:
        shell_paths = {
            "bash": "C:/Program Files/Git/bin/bash.exe",
            "zsh": "C:/msys64/usr/bin/zsh.exe",
            "fish": "C:/msys64/usr/bin/fish.exe",
            "nu": "C:/Users/test_user/AppData/Local/Programs/nu/bin/nu.exe",
            "pwsh": "C:/Program Files/PowerShell/7/pwsh.exe",
            "powershell": "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        }
        with patch(
            "drift.utils.process_utils._find_windows_shell_executable",
            side_effect=lambda stem, path_env=None: shell_paths.get(stem),
        ) as mock_find:
            self.assertEqual(
                _resolve_windows_shell_executable(["bash", "script.sh", "--arg"]),
                [shell_paths["bash"], "script.sh", "--arg"],
            )
            self.assertEqual(
                _resolve_windows_shell_executable(["bash.exe", "script.sh"]),
                [shell_paths["bash"], "script.sh"],
            )
            self.assertEqual(
                _resolve_windows_shell_executable(["zsh", "script.zsh"]),
                [shell_paths["zsh"], "script.zsh"],
            )
            self.assertEqual(
                _resolve_windows_shell_executable(["fish", "script.fish"]),
                [shell_paths["fish"], "script.fish"],
            )
            self.assertEqual(
                _resolve_windows_shell_executable(["nu", "script.nu"], env={"Path": "C:/custom/bin"}),
                [shell_paths["nu"], "script.nu"],
            )
            self.assertEqual(mock_find.call_args.kwargs.get("path_env"), "C:/custom/bin")
            self.assertEqual(
                _resolve_windows_shell_executable(["nu.exe", "script.nu"]),
                [shell_paths["nu"], "script.nu"],
            )
            self.assertEqual(
                _resolve_windows_shell_executable(["pwsh", "-NoProfile", "-File", "script.ps1"]),
                [shell_paths["pwsh"], "-NoProfile", "-File", "script.ps1"],
            )
            self.assertEqual(
                _resolve_windows_shell_executable(["powershell.exe", "-File", "script.ps1"]),
                [shell_paths["powershell"], "-File", "script.ps1"],
            )
            self.assertEqual(
                _resolve_windows_shell_executable(["python", "script.py"]),
                ["python", "script.py"],
            )
            self.assertEqual(_resolve_windows_shell_executable([]), [])

    def test_windows_admin_privilege_error(self) -> None:
        from drift.core.exceptions import AdminPrivilegeError, DriftError
        with patch.object(sys, "platform", "win32"), patch(
            "drift.utils.process_utils.has_admin_privileges", return_value=False
        ):
            with self.assertRaises(AdminPrivilegeError) as ctx1:
                run_command(["echo", "hello"], sudo=True)
            self.assertIsInstance(ctx1.exception, DriftError)
            self.assertIsInstance(ctx1.exception, PermissionError)
            self.assertIn("Administrator", str(ctx1.exception))

            with self.assertRaises(AdminPrivilegeError) as ctx2:
                assert_can_escalate()
            self.assertIsInstance(ctx2.exception, DriftError)
            self.assertIsInstance(ctx2.exception, PermissionError)
            self.assertIn("One or more packages require elevated Administrator privileges", str(ctx2.exception))

            with self.assertRaises(AdminPrivilegeError) as ctx3:
                assert_can_escalate(("sysctl", "udev"), operation="installation")
            self.assertIn("Package(s) sysctl, udev require elevated Administrator privileges", str(ctx3.exception))

    def test_assert_can_escalate_logs_packages_and_operation(self) -> None:
        from io import StringIO
        from unittest.mock import MagicMock
        from drift.core.constants import set_test_mode

        with self.assertRaises(TypeError):
            assert_can_escalate("sysctl")  # type: ignore[arg-type]

        try:
            set_test_mode(True, enable_logging=True)
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), \
                 patch.object(sys, "platform", "linux"), \
                 patch("os.geteuid", return_value=1000, create=True), \
                 patch("subprocess.run", return_value=MagicMock(returncode=0)):
                with self.assertLogs("drift.utils.process_utils", level="INFO") as logs_op:
                    assert_can_escalate(("sysctl", "udev", "sysctl"), operation="staging")
                self.assertTrue(
                    any(
                        "Verifying sudo credentials before staging (required by: sysctl, udev)..." in m
                        for m in logs_op.output
                    ),
                    logs_op.output,
                )

                with self.assertLogs("drift.utils.process_utils", level="INFO") as logs_plain:
                    assert_can_escalate()
                self.assertTrue(
                    any("Verifying sudo credentials..." in m for m in logs_plain.output),
                    logs_plain.output,
                )
        finally:
            set_test_mode(True, enable_logging=False)

        with patch.object(sys, "platform", "linux"), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("subprocess.run", return_value=MagicMock(returncode=1)):
            with self.assertRaises(PermissionError) as ctx_err:
                assert_can_escalate(("sysctl",), operation="installation")
            self.assertIn("(required by: sysctl)", str(ctx_err.exception))

    def test_decode_process_stream(self) -> None:
        from drift.utils.process_utils import decode_process_stream
        self.assertEqual(decode_process_stream(None), "")
        self.assertEqual(decode_process_stream("plain text"), "plain text")
        self.assertEqual(decode_process_stream("héllo".encode("utf-8")), "héllo")
        self.assertEqual(decode_process_stream("héllo".encode("latin-1"), encoding="latin-1"), "héllo")
        # Invalid bytes replace cleanly without raising UnicodeDecodeError
        self.assertIn("\ufffd", decode_process_stream(b"\xff\xfe", encoding="utf-8"))

    def test_format_subprocess_env_diff_and_run_command_debug_log(self) -> None:
        """Verifies consolidated masked env-diff formatting across POSIX/Windows and run_command DEBUG logging."""
        import os
        from io import StringIO
        from unittest.mock import MagicMock
        from drift.utils.process_utils import format_subprocess_env_diff, run_command

        base = {"KEEP": "same", "PAGER": "less", "DROP_ME": "old", "EXISTING_SEC": "old_sec"}
        effective = {
            "KEEP": "same",
            "PAGER": "cat",
            "NEW_VAR": "hello",
            "NEW_SEC": "top_secret_val",
            "EXISTING_SEC": "new_secret_val",
        }
        with patch.object(sys, "platform", "linux"):
            # Identical env -> None (no log spam)
            self.assertIsNone(format_subprocess_env_diff(base, base_env=base))
            msg = format_subprocess_env_diff(
                effective,
                base_env=base,
                mask_keys=frozenset({"NEW_SEC", "EXISTING_SEC"}),
            )
            self.assertIsNotNone(msg)
            assert msg is not None
            self.assertIn("[External] Env diff (+2 added, ~2 updated, -1 removed):", msg)
            self.assertIn("'NEW_VAR': 'hello'", msg)
            self.assertIn("'NEW_SEC': '****'", msg)
            self.assertIn("'EXISTING_SEC': '****'", msg)
            self.assertIn("'PAGER': 'cat'", msg)
            self.assertIn("'removed': ['DROP_ME']", msg)
            self.assertNotIn("top_secret_val", msg)
            self.assertNotIn("new_secret_val", msg)
            self.assertNotIn("KEEP", msg)

        # Windows case-insensitive comparison: pure DRIFT_OS -> drift_os casing normalization yields None
        with patch.object(sys, "platform", "win32"):
            self.assertIsNone(
                format_subprocess_env_diff(
                    {"drift_os": "windows", "PATH": "C:\\bin"},
                    base_env={"DRIFT_OS": "windows", "Path": "C:\\bin"},
                )
            )
            win_msg = format_subprocess_env_diff(
                {"drift_os": "windows", "api_token": "win_secret_123"},
                base_env={"DRIFT_OS": "windows"},
                mask_keys=("API_TOKEN",),
            )
            self.assertIsNotNone(win_msg)
            assert win_msg is not None
            self.assertIn("'api_token': '****'", win_msg)
            self.assertNotIn("win_secret_123", win_msg)

        # run_command emits consolidated masked env-diff line in DEBUG mode without passing mask_env_keys to subprocess.run
        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), \
                 patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_sub:
                child_env = {
                    **os.environ,
                    "MY_TEST_ADDED": "abc",
                    "MY_TEST_SECRET": "raw_hidden_xyz",
                    "DRIFT_TEST_FACT": "fact_val",
                }
                with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm_logs:
                    run_command(
                        ["echo", "hi"],
                        env=child_env,
                        mask_env_keys=frozenset({"MY_TEST_SECRET"}),
                    )
                combined = "\n".join(cm_logs.output)
                self.assertIn("[External] Env diff (+3 added):", combined)
                self.assertIn("'MY_TEST_ADDED': 'abc'", combined)
                self.assertIn("'MY_TEST_SECRET': '****'", combined)
                self.assertIn("'DRIFT_TEST_FACT': 'fact_val'", combined)
                self.assertNotIn("raw_hidden_xyz", combined)
                self.assertNotIn("mask_env_keys", mock_sub.call_args.kwargs)

                # On Windows, case-preserving dedup keeps winning key casing while masking case-insensitively
                with patch.object(sys, "platform", "win32"):
                    win_child_env = {
                        **os.environ,
                        "DRIFT_WIN_PUB": "ok",
                        "DRIFT_WIN_SEC": "win_hidden_val",
                    }
                    with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm_win:
                        run_command(
                            ["echo", "win"],
                            env=win_child_env,
                            mask_env_keys=frozenset({"drift_win_sec"}),
                        )
                    win_combined = "\n".join(cm_win.output)
                    self.assertIn("'DRIFT_WIN_PUB': 'ok'", win_combined)
                    self.assertIn("'DRIFT_WIN_SEC': '****'", win_combined)
                    self.assertNotIn("win_hidden_val", win_combined)

                # Identical env emits zero [External] Env diff lines
                with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm_noop:
                    run_command(["echo", "hi"], env=dict(os.environ))
                self.assertFalse(any("[External] Env diff" in line for line in cm_noop.output))
        finally:
            set_test_mode(True, enable_logging=False)

    def test_run_command_streaming_env_diff_and_generator_mask_keys(self) -> None:
        """Verifies streaming=True emits masked [External] Env diff with generator mask_env_keys and secret removals never leak."""
        import os
        from io import StringIO
        from unittest.mock import MagicMock
        from drift.utils.process_utils import format_subprocess_env_diff, run_command

        # Secret removed from base_env only logs key name (never value); unchanged secret returns None
        with patch.object(sys, "platform", "linux"):
            self.assertIsNone(
                format_subprocess_env_diff(
                    {"KEEP_SEC": "unchanged_secret_val"},
                    base_env={"KEEP_SEC": "unchanged_secret_val"},
                    mask_keys=(k for k in ("KEEP_SEC",)),
                )
            )
            removed_msg = format_subprocess_env_diff(
                {"OTHER": "1"},
                base_env={"OTHER": "1", "DROPPED_SEC": "dropped_secret_val_999"},
                mask_keys=(k for k in ("DROPPED_SEC",)),
            )
            self.assertIsNotNone(removed_msg)
            assert removed_msg is not None
            self.assertIn("[External] Env diff (-1 removed):", removed_msg)
            self.assertIn("'removed': ['DROPPED_SEC']", removed_msg)
            self.assertNotIn("dropped_secret_val_999", removed_msg)

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), \
                 patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=None, stderr=None)) as mock_sub:
                stream_env = {**os.environ, "STREAM_PUB": "ok", "STREAM_SEC": "stream_secret_raw_888"}
                with self.assertLogs("drift.utils.process_utils", level="DEBUG") as cm_stream:
                    run_command(
                        ["echo", "stream"],
                        streaming=True,
                        env=stream_env,
                        mask_env_keys=(k for k in ("STREAM_SEC",)),
                    )
                combined = "\n".join(cm_stream.output)
                self.assertIn("[External] Env diff (+2 added):", combined)
                self.assertIn("'STREAM_PUB': 'ok'", combined)
                self.assertIn("'STREAM_SEC': '****'", combined)
                self.assertNotIn("stream_secret_raw_888", combined)
                self.assertNotIn("mask_env_keys", mock_sub.call_args.kwargs)
                self.assertNotIn("capture_output", mock_sub.call_args.kwargs)
        finally:
            set_test_mode(True, enable_logging=False)


if __name__ == "__main__":
    unittest.main()

