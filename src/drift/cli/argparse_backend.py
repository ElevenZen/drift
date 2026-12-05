"""Zero-dependency standard-library `argparse` CLI backend compiled from `CompletionSchema`.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Compiles a stdlib `argparse.ArgumentParser` directly from the same declarative
`CompletionSchema` used by `typer_backend.py` and shell completion generators,
ensuring full flag and subcommand parity when Typer/Rich is unavailable or
bypassed.

Pipeline Architecture:
    run_argparse_cli(argv)
      -> configure_utf8_streams()
      -> make_parser()
           -> build_completion_schema()
           -> generate_argparse_parser(schema)  [2-stage dynamic synthesis]
                Stage 1: Attach schema.global_options to root ArgumentParser
                         via _add_option_to_parser()
                Stage 2: Register subparsers for schema.commands:
                           - Positionals with inferred nargs (+, *, ?)
                           - Command options grouped by opt.mutex_group into
                             cmd_parser.add_mutually_exclusive_group()
                           - Non-colliding movable global flags attached with
                             default_override=argparse.SUPPRESS so subcommand
                             parsing preserves root-level global flags
      -> parser.parse_args(argv)
      -> Optional DEBUG logging on --verbose / --trace
      -> Build DriftCLIContext(use_rich=False, ...)
      -> Strip global option keys and dispatch CLI_HANDLERS[args.command](cli_ctx, **kwargs)

Layers (ordered bottom-up by dependency):
    Layer 1: Option Registration Helper
        - _add_option_to_parser(target_parser, opt, default_override):
          Translates OptionSpec into target_parser.add_argument() (dest, action,
          default/SUPPRESS override, type, required)

    Layer 2: 2-Stage Dynamic Parser Synthesis
        - generate_argparse_parser(schema) -> argparse.ArgumentParser:
          Builds root global options, subparsers, positionals, mutex groups, and
          SUPPRESS-defaulted movable global options
        - make_parser() -> argparse.ArgumentParser:
          Convenience wrapper compiling build_completion_schema() into a parser

    Layer 3: CLI Execution & Dispatch Entry Point
        - run_argparse_cli(argv=None) -> None:
          Configures UTF-8 streams, parses argv, initializes DriftCLIContext,
          and dispatches to CLI_HANDLERS (printing help on missing/unknown command)
===============================================================================
"""

import argparse
from typing import Dict, Any

from ..core.constants import configure_utf8_streams
from .schema import (
    CompletionSchema,
    OptionSpec,
    build_completion_schema,
    is_movable_global_option,
)
from .cli_handlers import DriftCLIContext, CLI_HANDLERS


def generate_argparse_parser(schema: CompletionSchema) -> argparse.ArgumentParser:
    """Constructs an argparse.ArgumentParser programmatically from a CompletionSchema."""
    parser = argparse.ArgumentParser(description=schema.description)

    # 1. Global options on root parser
    for opt in schema.global_options:
        _add_option_to_parser(parser, opt)

    # 2. Subcommands
    subparsers = parser.add_subparsers(dest="command", help="Subcommands")

    for cmd_name, cmd in schema.commands.items():
        help_text = argparse.SUPPRESS if cmd.hidden else cmd.description
        cmd_parser = subparsers.add_parser(cmd.name, help=help_text)

        # Positional arguments
        for pos in cmd.positionals:
            nargs = pos.nargs
            if nargs is None:
                if pos.repeatable:
                    nargs = "+" if pos.required else "*"
                elif not pos.required:
                    nargs = "?"

            kwargs: Dict[str, Any] = {"help": pos.description}
            if nargs is not None:
                kwargs["nargs"] = nargs
            if pos.default is not None:
                kwargs["default"] = pos.default

            cmd_parser.add_argument(pos.name, **kwargs)

        # Command Options (handling mutually exclusive groups)
        mutex_groups: Dict[str, Any] = {}
        for opt in cmd.options:
            target_parser = cmd_parser
            if opt.mutex_group:
                if opt.mutex_group not in mutex_groups:
                    mutex_groups[opt.mutex_group] = cmd_parser.add_mutually_exclusive_group()
                target_parser = mutex_groups[opt.mutex_group]
            _add_option_to_parser(target_parser, opt)

        # Attach movable global options (like --json, -v/--verbose) to subparsers with SUPPRESS default
        existing_flags = {flag for option in cmd.options for flag in option.flags}
        for opt in schema.global_options:
            if not is_movable_global_option(opt):
                continue
            if any(f in existing_flags for f in opt.flags):
                continue
            _add_option_to_parser(cmd_parser, opt, default_override=argparse.SUPPRESS)

    return parser


def _add_option_to_parser(target_parser: Any, opt: OptionSpec, default_override: Any = None) -> None:
    """Helper to attach an OptionSpec to an ArgumentParser or MutuallyExclusiveGroup."""
    kwargs: Dict[str, Any] = {"help": opt.description}
    if opt.dest:
        kwargs["dest"] = opt.dest
    if opt.action:
        kwargs["action"] = opt.action
    elif not opt.takes_value:
        kwargs["action"] = "store_true"

    if default_override is not None:
        kwargs["default"] = default_override
    elif opt.default is not None:
        kwargs["default"] = opt.default

    if opt.takes_value:
        if opt.type is not None:
            kwargs["type"] = opt.type
        if opt.required:
            kwargs["required"] = True

    target_parser.add_argument(*opt.flags, **kwargs)


def make_parser() -> argparse.ArgumentParser:
    """Constructs the argparse ArgumentParser dynamically from the CLI schema."""
    schema = build_completion_schema()
    return generate_argparse_parser(schema)


def run_argparse_cli(argv=None) -> None:
    """Executes the CLI command using the argparse parser and unified CLI handlers."""
    configure_utf8_streams()
    schema = build_completion_schema()
    parser = make_parser()
    args = parser.parse_args(argv)

    is_verbose = getattr(args, "verbose", False)
    is_trace = getattr(args, "trace", False)
    raw_errors = getattr(args, "raw_errors", False) or is_trace

    if is_verbose or is_trace:
        from . import setup_logging
        import logging
        setup_logging(level=logging.DEBUG)

    if not args.command:
        parser.print_help()
        return

    cmd_spec = schema.commands.get(args.command)
    handler = CLI_HANDLERS.get(args.command)
    if not cmd_spec or not handler:
        parser.print_help()
        return

    cli_ctx = DriftCLIContext(
        directory=getattr(args, "directory", None),
        json_mode=getattr(args, "json", False),
        use_rich=False,
        raw_errors=raw_errors,
        verbose=is_verbose or is_trace,
    )

    global_keys = {"command", "verbose", "json", "directory", "raw_errors", "trace"}
    kwargs = {k: v for k, v in vars(args).items() if k not in global_keys}
    handler(cli_ctx, **kwargs)
