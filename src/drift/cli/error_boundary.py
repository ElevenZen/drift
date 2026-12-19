"""Centralized CLI error boundary context manager for Drift commands."""

import sys
from contextlib import contextmanager
from ..core.exceptions import DriftError
from ..core.constants import ExitCode


def _print_error_message(message: str, use_rich: bool) -> None:
    """Prints a formatted CLI error message to stderr without Rich hard-wrapping."""
    if use_rich:
        try:
            from rich.console import Console
            from rich.markup import escape
        except ImportError:
            pass
        else:
            Console(stderr=True, soft_wrap=True).print(
                f"[bold red]❌ [ERROR][/bold red] [red]{escape(message)}[/red]"
            )
            return
    print(f"❌ [ERROR] {message}", file=sys.stderr)


@contextmanager
def cli_error_boundary(json_mode: bool = False, use_rich: bool = False, raw_errors: bool = False):
    """Intercepts exceptions, formats user-facing error messages, and terminates with standard exit codes.

    If raw_errors is True, exceptions (other than SystemExit) are re-raised without interception,
    allowing the full Python traceback to be displayed.
    """
    if raw_errors:
        yield
        return

    try:
        yield
    except SystemExit as se:
        if use_rich:
            import typer
            int_code = se.code if isinstance(se.code, int) else (ExitCode.SUCCESS if se.code is None else ExitCode.GENERAL_ERROR)
            raise typer.Exit(code=int_code)
        code = se.code if se.code is not None else ExitCode.SUCCESS
        sys.exit(code)
    except DriftError as de:
        if not json_mode:
            _print_error_message(str(de), use_rich=use_rich)
        if use_rich:
            import typer
            raise typer.Exit(code=de.exit_code)
        sys.exit(de.exit_code)
    except Exception as e:
        if not json_mode:
            _print_error_message(str(e), use_rich=use_rich)
        if use_rich:
            import typer
            raise typer.Exit(code=ExitCode.GENERAL_ERROR)
        sys.exit(ExitCode.GENERAL_ERROR)
