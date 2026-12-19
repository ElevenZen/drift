"""Unit tests for UnpaddedRichHandler, setup_logging, and soft-wrapped Rich CLI output."""

from datetime import datetime
from io import StringIO
import logging
import os
import sys
import unittest
from unittest.mock import patch

from drift.cli import setup_logging
from drift.cli.cli_handlers import DriftCLIContext
from drift.cli.error_boundary import cli_error_boundary
from drift.core.constants import ExitCode, set_test_mode
from drift.core.exceptions import ConfigError
from tests.test_utils import strip_ansi

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.text import Text
    from drift.cli.rich_logging import UnpaddedRichHandler

    HAS_RICH = True
except ImportError:
    HAS_RICH = False


def _assert_no_trailing_spaces(test_case: unittest.TestCase, output: str) -> None:
    """Asserts every raw and ANSI-stripped line in ``output`` has zero trailing spaces."""
    for idx, raw_line in enumerate(output.splitlines()):
        test_case.assertEqual(
            raw_line,
            raw_line.rstrip(" \t"),
            f"Raw line {idx} has trailing whitespace: {raw_line!r}",
        )
        plain_line = strip_ansi(raw_line)
        test_case.assertEqual(
            plain_line,
            plain_line.rstrip(" \t"),
            f"Stripped line {idx} has trailing whitespace: {plain_line!r}",
        )


def _make_record(
    message: str,
    *,
    level: int = logging.INFO,
    created: float = 1700000000.0,
    pathname: str = "/workspace/src/drift/demo.py",
    lineno: int = 42,
    exc_info=None,
) -> logging.LogRecord:
    """Creates a deterministic LogRecord with a fixed timestamp."""
    record = logging.LogRecord(
        name="drift.test",
        level=level,
        pathname=pathname,
        lineno=lineno,
        msg=message,
        args=(),
        exc_info=exc_info,
    )
    record.created = created
    return record


class TestLoggingFallbackAndSoftWrap(unittest.TestCase):
    """Tests logging fallback and soft-wrapped CLI feedback across all environments."""

    def setUp(self) -> None:
        root = logging.getLogger()
        self._saved_handlers = list(root.handlers)
        self._saved_level = root.level

    def tearDown(self) -> None:
        set_test_mode(True, enable_logging=False)
        root = logging.getLogger()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in self._saved_handlers:
            root.addHandler(handler)
        root.setLevel(self._saved_level)

    def test_setup_logging_falls_back_to_stdlib_stderr_on_import_error(self) -> None:
        """Verifies setup_logging falls back cleanly to stderr StreamHandler when Rich is absent."""
        stderr_buf = StringIO()
        stdout_buf = StringIO()

        with patch.dict(sys.modules, {"drift.cli.rich_logging": None}):
            with patch("sys.stderr", stderr_buf), patch("sys.stdout", stdout_buf):
                setup_logging(level=logging.INFO)
                root = logging.getLogger()
                self.assertEqual(root.level, logging.INFO)
                self.assertEqual(len(root.handlers), 1)
                self.assertIsInstance(root.handlers[0], logging.StreamHandler)
                self.assertIs(root.handlers[0].stream, stderr_buf)

                # Re-configuring updates level without duplicating handlers
                setup_logging(level=logging.DEBUG)
                self.assertEqual(root.level, logging.DEBUG)
                self.assertEqual(len(root.handlers), 1)

                set_test_mode(True, enable_logging=True)
                try:
                    logging.getLogger("drift.test.fallback").debug("fallback debug message")
                finally:
                    set_test_mode(True, enable_logging=False)

        self.assertEqual(stdout_buf.getvalue(), "")
        self.assertIn("fallback debug message", stderr_buf.getvalue())
        self.assertIn("[DEBUG]", stderr_buf.getvalue())

    def test_cli_error_boundary_plain_writes_to_stderr_without_trailing_spaces(self) -> None:
        """Verifies plain-mode cli_error_boundary formats DriftError cleanly to stderr."""
        stderr_buf = StringIO()
        stdout_buf = StringIO()
        long_msg = "⚙️ Failed to parse [package] config with a very long diagnostic message exceeding 80 columns"

        with patch("sys.stderr", stderr_buf), patch("sys.stdout", stdout_buf):
            with self.assertRaises(SystemExit) as cm:
                with cli_error_boundary(json_mode=False, use_rich=False):
                    raise ConfigError(long_msg)

        self.assertEqual(cm.exception.code, ExitCode.CONFIG_ERROR)
        self.assertEqual(stdout_buf.getvalue(), "")
        err_text = stderr_buf.getvalue()
        self.assertIn(long_msg, err_text)
        _assert_no_trailing_spaces(self, err_text)

    def test_cli_context_print_message_plain_and_json_mode(self) -> None:
        """Verifies DriftCLIContext.print_message strips markup in plain mode and stays quiet in json mode."""
        stdout_buf = StringIO()
        with patch("sys.stdout", stdout_buf):
            DriftCLIContext(use_rich=False, json_mode=False).print_message(
                "[bold green]✨ Done[/bold green] pkg_a"
            )
            DriftCLIContext(use_rich=False, json_mode=False).print_message(
                "[bold green]✨ Done[/bold green] [pkg_a]",
                plain_text="✨ Done [pkg_a]",
            )
            DriftCLIContext(use_rich=False, json_mode=True).print_message(
                "[bold green]Should be suppressed[/bold green]"
            )

        out = stdout_buf.getvalue()
        self.assertEqual(out.splitlines(), ["✨ Done pkg_a", "✨ Done [pkg_a]"])
        _assert_no_trailing_spaces(self, out)


@unittest.skipUnless(HAS_RICH, "rich is not installed")
class TestUnpaddedRichHandler(unittest.TestCase):
    """Tests UnpaddedRichHandler formatting, soft-wrapping, ANSI styles, and tracebacks."""

    def setUp(self) -> None:
        root = logging.getLogger()
        self._saved_handlers = list(root.handlers)
        self._saved_level = root.level

    def tearDown(self) -> None:
        set_test_mode(True, enable_logging=False)
        root = logging.getLogger()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in self._saved_handlers:
            root.addHandler(handler)
        root.setLevel(self._saved_level)

    def _make_handler(
        self,
        buf: StringIO,
        *,
        width: int = 25,
        force_terminal: bool = True,
        color_system: str = "standard",
        soft_wrap: bool = True,
        datefmt: str = "[%X]",
        **handler_kwargs,
    ) -> "UnpaddedRichHandler":
        console = Console(
            file=buf,
            width=width,
            force_terminal=force_terminal,
            color_system=color_system if force_terminal else None,
            no_color=not force_terminal,
            soft_wrap=soft_wrap,
        )
        handler = UnpaddedRichHandler(console=console, **handler_kwargs)
        handler.setFormatter(logging.Formatter("%(message)s", datefmt=datefmt))
        return handler

    def test_default_console_uses_stderr_dynamically_with_soft_wrap(self) -> None:
        """Verifies default UnpaddedRichHandler writes to sys.stderr with soft_wrap=True and zero stdout pollution."""
        handler = UnpaddedRichHandler()
        handler.setFormatter(logging.Formatter("%(message)s", datefmt="[%X]"))
        self.assertTrue(handler.console.stderr)
        self.assertTrue(handler.console.soft_wrap)

        stderr_buf = StringIO()
        stdout_buf = StringIO()
        with patch("sys.stderr", stderr_buf), patch("sys.stdout", stdout_buf):
            handler.emit(_make_record("✨ Routed strictly to stderr"))

        self.assertEqual(stdout_buf.getvalue(), "")
        self.assertIn("✨ Routed strictly to stderr", strip_ansi(stderr_buf.getvalue()))
        _assert_no_trailing_spaces(self, stderr_buf.getvalue())

    def test_zero_trailing_spaces_wide_emojis_cjk_and_no_hard_wrap(self) -> None:
        """Verifies narrow consoles never pad right edges or split long emoji/CJK lines."""
        buf = StringIO()
        handler = self._make_handler(buf, width=25, force_terminal=True)

        messages = [
            "Short msg",
            "⚙️ Rendering package pkg_a with ✨ success and 🛡️ safeguard check and 🪝 hook",
            "⚠️ 中文配置测试: 这是一条故意超过二十五列宽度的日志消息用于验证零尾随空格",
        ]
        for idx, msg in enumerate(messages):
            handler.emit(_make_record(msg, created=1700000000.0 + idx))

        out = buf.getvalue()
        _assert_no_trailing_spaces(self, out)
        lines = [strip_ansi(line) for line in out.splitlines()]
        # Each single-line message must stay on exactly one line (no Rich hard-wrapping)
        self.assertEqual(len(lines), len(messages))
        for msg, line in zip(messages, lines):
            self.assertTrue(line.endswith(msg), f"Expected line to end with {msg!r}, got {line!r}")

    def test_markup_false_preserves_square_brackets_verbatim(self) -> None:
        """Verifies literal [brackets] are never stripped or interpreted as Rich markup."""
        buf = StringIO()
        handler = self._make_handler(buf, width=40, force_terminal=True, markup=False)

        msg = "[DRY-RUN] [CREATE_COPY] [bold red]literal[/bold red] [pkg_a]"
        handler.emit(_make_record(msg))

        out = buf.getvalue()
        _assert_no_trailing_spaces(self, out)
        plain = strip_ansi(out)
        self.assertIn(msg, plain)

    def test_empty_leading_newline_crlf_and_multiline_messages(self) -> None:
        """Verifies empty, leading-newline, CRLF, and multi-line logs emit zero trailing spaces."""
        buf = StringIO()
        handler = self._make_handler(buf, width=30, force_terminal=False)

        handler.emit(_make_record("", level=logging.INFO, created=1700000000.0))
        handler.emit(_make_record("\nsecond line after leading LF", level=logging.WARNING, created=1700000001.0))
        handler.emit(_make_record("\r\nsecond line after leading CRLF", level=logging.ERROR, created=1700000002.0))
        handler.emit(
            _make_record(
                "Rendered config:\n[package]\nname = \"demo\"\n\n[hooks]",
                level=logging.DEBUG,
                created=1700000003.0,
            )
        )

        out = buf.getvalue()
        _assert_no_trailing_spaces(self, out)
        lines = out.splitlines()
        # Header-only lines for empty and leading-newline messages must end right at level name
        self.assertTrue(lines[0].endswith("INFO"))
        self.assertTrue(lines[1].endswith("WARNING"))
        self.assertEqual(lines[2], "second line after leading LF")
        self.assertTrue(lines[3].endswith("ERROR"))
        self.assertEqual(lines[4], "second line after leading CRLF")
        # Multi-line continuations remain flush-left (copy-pasteable)
        self.assertIn("DEBUG    Rendered config:", lines[5])
        self.assertEqual(lines[6], "[package]")
        self.assertEqual(lines[7], 'name = "demo"')
        self.assertEqual(lines[8], "")
        self.assertEqual(lines[9], "[hooks]")

    def test_omit_repeated_times_and_callable_time_format(self) -> None:
        """Verifies repeated timestamp omission, non-omission, and callable log_time_format."""
        # 1. omit_repeated_times=True (default)
        buf = StringIO()
        handler = self._make_handler(buf, width=60, force_terminal=True, omit_repeated_times=True)
        handler.emit(_make_record("first", created=1700000000.0))
        handler.emit(_make_record("second same sec", created=1700000000.5))
        handler.emit(_make_record("", created=1700000000.9))
        handler.emit(_make_record("next sec", created=1700000001.0))

        out = buf.getvalue()
        _assert_no_trailing_spaces(self, out)
        raw_lines = out.splitlines()
        plain_lines = [strip_ansi(line) for line in raw_lines]
        self.assertEqual(len(plain_lines), 4)
        self.assertTrue(plain_lines[0].startswith("["))
        self.assertTrue(plain_lines[1].startswith("           INFO"))
        # Blank timestamp indent must not emit redundant ANSI styling before the spaces
        self.assertTrue(raw_lines[1].startswith("           "))
        self.assertEqual(plain_lines[2], "           INFO")
        self.assertTrue(plain_lines[3].startswith("["))

        # 2. omit_repeated_times=False
        buf_no_omit = StringIO()
        handler_no_omit = self._make_handler(
            buf_no_omit, width=60, force_terminal=False, omit_repeated_times=False
        )
        handler_no_omit.emit(_make_record("a", created=1700000000.0))
        handler_no_omit.emit(_make_record("b", created=1700000000.2))
        lines_no_omit = buf_no_omit.getvalue().splitlines()
        self.assertTrue(lines_no_omit[0].startswith("["))
        self.assertTrue(lines_no_omit[1].startswith("["))
        _assert_no_trailing_spaces(self, buf_no_omit.getvalue())

        # 3. Callable log_time_format without formatter datefmt
        buf_cb = StringIO()
        console_cb = Console(
            file=buf_cb,
            width=60,
            force_terminal=True,
            color_system="standard",
            no_color=False,
            soft_wrap=True,
        )
        handler_cb = UnpaddedRichHandler(
            console=console_cb,
            log_time_format=lambda dt: Text(dt.strftime("<%H:%M>"), style="bold"),
        )
        handler_cb.setFormatter(logging.Formatter("%(message)s"))
        handler_cb.emit(_make_record("custom time", created=1700000000.0))
        expected_tok = datetime.fromtimestamp(1700000000.0).strftime("<%H:%M>")
        self.assertIn(expected_tok, strip_ansi(buf_cb.getvalue()))
        self.assertIn("\x1b[", buf_cb.getvalue())
        _assert_no_trailing_spaces(self, buf_cb.getvalue())

    def test_show_flags_and_show_path_combinations(self) -> None:
        """Verifies show_time/show_level/show_path toggles produce unpadded output."""
        # show_time=False, show_level=False
        buf_bare = StringIO()
        h_bare = self._make_handler(
            buf_bare, width=40, force_terminal=False, show_time=False, show_level=False
        )
        h_bare.emit(_make_record("bare message"))
        self.assertEqual(buf_bare.getvalue(), "bare message\n")

        # show_time=True, show_level=False, repeated time + empty message -> blank line, zero spaces
        buf_time_only = StringIO()
        h_time_only = self._make_handler(
            buf_time_only, width=40, force_terminal=False, show_time=True, show_level=False
        )
        h_time_only.emit(_make_record("first", created=1700000000.0))
        h_time_only.emit(_make_record("", created=1700000000.2))
        h_time_only.emit(_make_record("aligned", created=1700000000.4))
        _assert_no_trailing_spaces(self, buf_time_only.getvalue())
        time_only_lines = buf_time_only.getvalue().splitlines()
        self.assertEqual(time_only_lines[1], "")
        self.assertTrue(time_only_lines[2].endswith(" aligned"))

        # show_path=True with enable_link_path=False & True
        for link_enabled in (False, True):
            buf_path = StringIO()
            h_path = self._make_handler(
                buf_path,
                width=80,
                force_terminal=False,
                show_path=True,
                enable_link_path=link_enabled,
            )
            h_path.emit(_make_record("hello", pathname="/tmp/demo.py", lineno=99))
            h_path.emit(_make_record("", pathname="/tmp/demo.py", lineno=100))
            h_path.emit(_make_record("line1\nline2", pathname="/tmp/demo.py", lineno=101))
            h_path.emit(_make_record("no line num", pathname="/tmp/demo.py", lineno=0))
            h_path.emit(_make_record("no path", pathname="", lineno=12))
            out_path = buf_path.getvalue()
            _assert_no_trailing_spaces(self, out_path)
            path_lines = out_path.splitlines()
            self.assertIn("INFO     [demo.py:99] hello", path_lines[0])
            self.assertTrue(path_lines[1].endswith("INFO     [demo.py:100]"))
            self.assertIn("INFO     [demo.py:101] line1", path_lines[2])
            self.assertEqual(path_lines[3], "line2")
            self.assertIn("INFO     [demo.py] no line num", path_lines[4])
            self.assertNotIn("demo.py:0", out_path)
            self.assertIn("INFO     no path", path_lines[5])

        # show_time=False, show_level=False, show_path=True with empty message
        buf_path_only = StringIO()
        h_path_only = self._make_handler(
            buf_path_only,
            width=40,
            force_terminal=False,
            show_time=False,
            show_level=False,
            show_path=True,
        )
        h_path_only.emit(_make_record("", pathname="/tmp/only.py", lineno=5))
        self.assertEqual(buf_path_only.getvalue(), "[only.py:5]\n")

        # Empty callable time_format produces no spurious leading space before level
        buf_empty_time = StringIO()
        console_empty_time = Console(
            file=buf_empty_time,
            width=40,
            force_terminal=False,
            soft_wrap=True,
        )
        h_empty_time = UnpaddedRichHandler(
            console=console_empty_time,
            log_time_format=lambda _dt: Text(""),
        )
        h_empty_time.setFormatter(logging.Formatter("%(message)s"))
        h_empty_time.emit(_make_record("msg"))
        self.assertEqual(buf_empty_time.getvalue(), "INFO     msg\n")

    def test_non_text_renderable_fallback(self) -> None:
        """Verifies render() handles non-Text ConsoleRenderable objects without error."""
        buf = StringIO()
        handler = self._make_handler(buf, width=40, force_terminal=False, show_path=True)
        rec = _make_record("ignored", pathname="/tmp/mod.py", lineno=7)
        renderable = handler.render(
            record=rec,
            traceback=None,
            message_renderable=Panel("inner payload"),
        )
        handler.console.print(renderable)
        out = buf.getvalue()
        lines = out.splitlines()
        self.assertIn("INFO     [mod.py:7]", lines[0])
        self.assertIn("inner payload", out)

    def test_ansi_styling_enabled_on_tty_and_absent_on_plain(self) -> None:
        """Verifies ANSI level/time styling appears when TTY is active and vanishes when disabled."""
        buf_tty = StringIO()
        h_tty = self._make_handler(buf_tty, width=60, force_terminal=True, color_system="standard")
        h_tty.emit(_make_record("styled warning", level=logging.WARNING))
        tty_out = buf_tty.getvalue()
        self.assertIn("\x1b[", tty_out)
        self.assertIn("WARNING", strip_ansi(tty_out))
        _assert_no_trailing_spaces(self, tty_out)

        buf_plain = StringIO()
        h_plain = self._make_handler(buf_plain, width=60, force_terminal=False)
        h_plain.emit(_make_record("plain warning", level=logging.WARNING))
        plain_out = buf_plain.getvalue()
        self.assertNotIn("\x1b[", plain_out)
        self.assertIn("WARNING  plain warning", plain_out)
        _assert_no_trailing_spaces(self, plain_out)

    def test_rich_tracebacks_rendered_with_exc_info(self) -> None:
        """Verifies rich_tracebacks=True renders formatted tracebacks while keeping log header unpadded."""
        buf = StringIO()
        handler = self._make_handler(
            buf,
            width=60,
            force_terminal=False,
            rich_tracebacks=True,
            tracebacks_width=60,
        )
        try:
            raise ValueError("synthetic rich traceback failure with a long explanation message")
        except ValueError:
            rec = _make_record(
                "💥 Operation failed for [pkg_a]",
                level=logging.ERROR,
                exc_info=sys.exc_info(),
            )
            handler.emit(rec)

        out = buf.getvalue()
        _assert_no_trailing_spaces(self, out)
        lines = out.splitlines()
        self.assertIn("ERROR    💥 Operation failed for [pkg_a]", lines[0])
        self.assertIn("Traceback (most recent call last)", out)
        self.assertIn("ValueError: synthetic rich traceback failure", out)

    def test_setup_logging_installs_unpadded_rich_handler_and_reconfigures(self) -> None:
        """Verifies setup_logging installs UnpaddedRichHandler on stderr and supports re-configuration."""
        stderr_buf = StringIO()
        stdout_buf = StringIO()

        with patch("sys.stderr", stderr_buf), patch("sys.stdout", stdout_buf):
            setup_logging(level=logging.INFO)
            root = logging.getLogger()
            self.assertEqual(root.level, logging.INFO)
            self.assertEqual(len(root.handlers), 1)
            self.assertIsInstance(root.handlers[0], UnpaddedRichHandler)
            handler = root.handlers[0]
            assert isinstance(handler, UnpaddedRichHandler)
            self.assertTrue(handler.console.stderr)
            self.assertTrue(handler.console.soft_wrap)
            self.assertFalse(handler.markup)
            self.assertTrue(handler.rich_tracebacks)

            # Re-configuring to DEBUG replaces handler cleanly
            setup_logging(level=logging.DEBUG)
            self.assertEqual(root.level, logging.DEBUG)
            self.assertEqual(len(root.handlers), 1)
            self.assertIsInstance(root.handlers[0], UnpaddedRichHandler)

            set_test_mode(True, enable_logging=True)
            try:
                logging.getLogger("drift.test.rich").debug(
                    "⚙️ [DRY-RUN] unpadded log line exceeding narrow terminal width easily"
                )
            finally:
                set_test_mode(True, enable_logging=False)

        self.assertEqual(stdout_buf.getvalue(), "")
        err_out = stderr_buf.getvalue()
        self.assertIn("⚙️ [DRY-RUN] unpadded log line", strip_ansi(err_out))
        _assert_no_trailing_spaces(self, err_out)

    def test_rich_error_boundary_and_print_message_soft_wrap_under_narrow_columns(self) -> None:
        """Verifies Rich cli_error_boundary and DriftCLIContext.print_message never hard-wrap at COLUMNS."""
        from drift.cli.error_boundary import _print_error_message

        stderr_buf = StringIO()
        stdout_buf = StringIO()
        long_err = "⚙️ Very long error message with [brackets] and ✨ emoji that exceeds twenty-five columns"
        long_msg = "[bold green]✨ Successfully rendered 5 package(s):[/bold green] pkg_alpha, pkg_beta, pkg_gamma"

        with patch.dict(os.environ, {"COLUMNS": "25"}):
            with patch("sys.stderr", stderr_buf), patch("sys.stdout", stdout_buf):
                DriftCLIContext(use_rich=True, json_mode=False).print_message(long_msg)
                try:
                    import typer
                except ImportError:
                    _print_error_message(long_err, use_rich=True)
                else:
                    with self.assertRaises(typer.Exit) as cm:
                        with cli_error_boundary(json_mode=False, use_rich=True):
                            raise ConfigError(long_err)
                    self.assertEqual(cm.exception.exit_code, ExitCode.CONFIG_ERROR)

        out_lines = [strip_ansi(line) for line in stdout_buf.getvalue().splitlines()]
        err_lines = [strip_ansi(line) for line in stderr_buf.getvalue().splitlines()]
        self.assertEqual(len(out_lines), 1)
        self.assertIn("pkg_gamma", out_lines[0])
        self.assertEqual(len(err_lines), 1)
        self.assertIn(long_err, err_lines[0])
        _assert_no_trailing_spaces(self, stdout_buf.getvalue())
        _assert_no_trailing_spaces(self, stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
