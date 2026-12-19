import sys
import logging

from ..core.constants import configure_utf8_streams
from .argparse_backend import run_argparse_cli
from .actions import check_sudo_and_root

# Ensure standard output and error streams are configured for UTF-8 cross-platform
configure_utf8_streams()

# Try importing Typer to check availability
try:
    import typer
    HAS_TYPER = True
except ImportError:
    HAS_TYPER = False


def setup_logging(level: int = logging.INFO) -> None:
    """Configures application-wide logging to stderr, re-entrant across level changes.

    Uses ``UnpaddedRichHandler`` when Rich is installed (emitting styled, unpadded
    lines on ``Console(stderr=True, soft_wrap=True)`` with ``markup=False`` and
    ``rich_tracebacks=True``), falling back seamlessly to stdlib ``StreamHandler``
    on ``sys.stderr`` when Rich is absent.
    """
    try:
        from .rich_logging import UnpaddedRichHandler
        handler = UnpaddedRichHandler(rich_tracebacks=True, markup=False, show_path=False)
        logging.basicConfig(
            level=level,
            format="%(message)s",
            datefmt="[%X]",
            handlers=[handler],
            force=True,
        )
    except ImportError:
        logging.basicConfig(
            level=level,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            stream=sys.stderr,
            force=True,
        )


def main(argv=None) -> None:
    configure_utf8_streams()
    args_list = argv if argv is not None else sys.argv[1:]
    setup_logging()
    if HAS_TYPER:
        from .typer_backend import app
        try:
            app(args=args_list)
        except SystemExit as e:
            if e.code == 0 and not any(h in args_list for h in ("--help", "-h")):
                return
            raise
    else:
        run_argparse_cli(argv)

