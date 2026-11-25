"""Nushell Tab-Completion Script Generator for Drift CLI.

===============================================================================
How Nushell Completion Works:
===============================================================================
Nushell (nu) provides a modern, strongly-typed custom completion engine built
around `export extern` definitions and custom completer commands.

1. Custom Completer Functions (`def "nu-complete <name>" []`):
   - Custom completers return structured records containing `value` and `description`:
     `[ { value: "pkg1", description: "Drift package 'pkg1'" }, ... ]`
   - These records render interactive dropdown completion menus in the terminal.

2. Declarative `extern` Definitions:
   - External CLI tools are declared with `export extern "<command>" [ ... ]`.
   - Flags specify long and short names: `--force(-f)` or `--target(-t): path`.
   - Positional arguments specify types (`string`, `path`, `int`) and optionality:
     - Required: `pkg: string@"nu-complete drift-packages"`
     - Optional: `topic?: string@"nu-complete drift-help-topics"`
     - Variadic/Rest: `...packages: string@"nu-complete drift-packages"`

3. Loading in Nushell:
   Users source or import the module in `~/.config/nushell/config.nu`:
   `use ~/.config/nushell/completions/drift.nu *`

-------------------------------------------------------------------------------
Minimal Standalone Nushell Completion Example:
-------------------------------------------------------------------------------
```nu
# 1. Custom package completer
def "nu-complete drift-packages" [] {
  let root = ($env.PWD | path expand)
  let src_dir = ($root | path join "src")
  if ($src_dir | path exists) {
    ls $src_dir | where type == dir | get name | path basename | each { |pkg|
      { value: $pkg, description: $"Drift package '($pkg)'" }
    }
  } else {
    []
  }
}

# 2. Root command definition (named 'main' in module file drift.nu)
export extern "main" [
  --help(-h)                   # Display help message
  --version(-V)                # Display version information
  --json                       # Machine-readable JSON output
  --verbose(-v)                # Enable verbose logging
  --directory(-C): path        # Target workspace directory
]

# 3. Subcommand definitions
export extern "drift deploy" [
  --force(-f)                  # Overwrite uncommitted system drift and force deployment
  --no-hooks                   # Skip lifecycle hook scripts
  --json                       # Machine-readable JSON output
  ...packages: string@"nu-complete drift-packages" # Packages to deploy
]
```
===============================================================================
"""

from typing import List, Optional
from ..schema import (
    CompletionSchema,
    CommandSpec,
    OptionSpec,
    PositionalSpec,
    SourceType,
    Choice,
    is_movable_global_option,
    SHELLS,
    HELP_TOPICS,
    INSTALL_METHODS,
    LIFECYCLE_HOOKS,
    PACKAGE_TIERS,
    ROLLBACK_POLICIES,
)
from .workspace_markers import render_nu_marker_list


class NushellGenerator:
    """Generates a native Nushell completion script for Drift CLI.

    Translates a declarative CompletionSchema into modular `export extern`
    commands and custom completers with rich inline documentation.
    """

    def __init__(self, schema: CompletionSchema) -> None:
        self.schema = schema

    def generate(self) -> str:
        """Compiles and returns the full Nushell completion script as a string."""
        cli = self.schema.cli_name

        lines: List[str] = [
            f"# Nushell completion script for {cli}",
            f"# Auto-generated from {cli}.cli.schema. DO NOT EDIT MANUALLY.",
            "",
            "# =============================================================================",
            "# Custom Completer Functions",
            "# =============================================================================",
            "",
            f'def "nu-complete {cli}-packages" [] {{',
            "  # Walk up from $env.PWD to the nearest workspace root (config marker),",
            "  # mirroring the CLI's workspace discovery.",
            f'  let markers = {render_nu_marker_list()}',
            '  mut dir = ($env.PWD | path expand)',
            '  loop {',
            '    let here = $dir',
            '    if ($markers | any { |m| ($here | path join $m | path type) == "file" }) {',
            '      let src_dir = ($here | path join "src")',
            '      if not ($src_dir | path exists) { return [] }',
            '      return (ls $src_dir | where type == dir | get name | path basename | each { |pkg|',
            f'        {{ value: $pkg, description: $"Drift package \'($pkg)\'" }}',
            '      })',
            '    }',
            '    let parent = ($here | path dirname)',
            '    if $parent == $here { return [] }',
            '    $dir = $parent',
            '  }',
            '}',
            "",
            self._render_static_completer(f"{cli}-shells", SHELLS),
            "",
            self._render_static_completer(f"{cli}-help-topics", HELP_TOPICS),
            "",
            self._render_static_completer(f"{cli}-install-methods", INSTALL_METHODS),
            "",
            self._render_static_completer(f"{cli}-lifecycle-hooks", LIFECYCLE_HOOKS),
            "",
            self._render_static_completer(f"{cli}-tiers", PACKAGE_TIERS),
            "",
            self._render_static_completer(f"{cli}-rollback-policies", ROLLBACK_POLICIES),
            "",
            "# =============================================================================",
            "# Root CLI Command",
            "# =============================================================================",
            "",
            f"# {self.schema.description}",
            'export extern "main" [',
        ]

        # Add global options to root extern
        lines.append(f'  --help(-h)                                      # Display help information')
        for opt in self.schema.global_options:
            for sig in self._render_option_signatures(opt):
                lines.append(f"  {sig}")
        lines.append("]")
        lines.append("")

        # Add subcommands
        lines.append("# =============================================================================")
        lines.append("# Subcommands")
        lines.append("# =============================================================================")
        lines.append("")

        for cmd_spec in self.schema.commands.values():
            if cmd_spec.hidden:
                continue
            lines.extend(self._render_command(cmd_spec))
            lines.append("")

        return "\n".join(lines) + "\n"

    def _render_static_completer(self, name: str, choices: List[Choice]) -> str:
        """Renders a static record list completer for Nushell."""
        items: List[str] = []
        for c in choices:
            val_esc = c.value.replace('"', '\\"')
            desc_esc = c.description.replace('"', '\\"')
            items.append(f'    {{ value: "{val_esc}", description: "{desc_esc}" }}')
        return f'def "nu-complete {name}" [] {{\n  [\n' + "\n".join(items) + "\n  ]\n}"

    def _resolve_option_type_anno(self, opt: OptionSpec) -> str:
        """Resolves the Nushell type/completer annotation for an OptionSpec."""
        if not opt.takes_value:
            return ""
        if opt.is_directory or opt.is_file:
            return ": path"
        if opt.choices:
            if opt.choices == SHELLS:
                return f': string@"nu-complete {self.schema.cli_name}-shells"'
            if opt.choices == INSTALL_METHODS:
                return f': string@"nu-complete {self.schema.cli_name}-install-methods"'
            if opt.choices == HELP_TOPICS:
                return f': string@"nu-complete {self.schema.cli_name}-help-topics"'
            if opt.choices == LIFECYCLE_HOOKS:
                return f': string@"nu-complete {self.schema.cli_name}-lifecycle-hooks"'
            if opt.choices == PACKAGE_TIERS:
                return f': string@"nu-complete {self.schema.cli_name}-tiers"'
            if opt.choices == ROLLBACK_POLICIES:
                return f': string@"nu-complete {self.schema.cli_name}-rollback-policies"'
        return ": string"

    def _render_option_signatures(self, opt: OptionSpec) -> List[str]:
        """Renders an OptionSpec (including any secondary --long aliases) as Nushell extern flag lines."""
        long_flags = [f for f in opt.flags if f.startswith("--")]
        short_flag = next((f for f in opt.flags if f.startswith("-") and not f.startswith("--")), None)
        type_anno = self._resolve_option_type_anno(opt)
        desc = opt.description.replace("\n", " ").strip()

        if not long_flags:
            flag_str = short_flag or opt.flags[0]
            full_decl = f"{flag_str}{type_anno}"
            return [f"{full_decl:<48} # {desc}"]

        rendered: List[str] = []
        for idx, lf in enumerate(long_flags):
            flag_name = lf[2:]
            flag_str = f"--{flag_name}(-{short_flag[1:]})" if (idx == 0 and short_flag) else f"--{flag_name}"
            full_decl = f"{flag_str}{type_anno}"
            rendered.append(f"{full_decl:<48} # {desc}")
        return rendered

    def _render_positional_signature(self, pos: PositionalSpec) -> str:
        """Renders a single PositionalSpec as a Nushell extern positional signature."""
        name = pos.name.replace("-", "_")

        # Determine completer / type
        if pos.source_type == SourceType.DYNAMIC_PACKAGES:
            type_anno = f'string@"nu-complete {self.schema.cli_name}-packages"'
        elif pos.source_type == SourceType.FIXED_CHOICES:
            if pos.choices == SHELLS:
                type_anno = f'string@"nu-complete {self.schema.cli_name}-shells"'
            elif pos.choices == HELP_TOPICS:
                type_anno = f'string@"nu-complete {self.schema.cli_name}-help-topics"'
            elif pos.choices == INSTALL_METHODS:
                type_anno = f'string@"nu-complete {self.schema.cli_name}-install-methods"'
            elif pos.choices == LIFECYCLE_HOOKS:
                type_anno = f'string@"nu-complete {self.schema.cli_name}-lifecycle-hooks"'
            else:
                type_anno = "string"
        elif pos.source_type in (SourceType.DIRECTORIES, SourceType.FILES):
            type_anno = "path"
        else:
            type_anno = "string"

        # Determine prefix and optionality
        if pos.nargs in ("*", "+"):
            arg_str = f"...{name}: {type_anno}"
        elif not pos.required or pos.nargs == "?":
            arg_str = f"{name}?: {type_anno}"
        else:
            arg_str = f"{name}: {type_anno}"

        desc = pos.description.replace("\n", " ").strip()
        return f"{arg_str:<48} # {desc}"

    def _render_command(self, cmd: CommandSpec) -> List[str]:
        """Renders a complete subcommand extern block for Nushell."""
        cli = self.schema.cli_name
        lines: List[str] = [
            f"# {cmd.description}",
            f'export extern "{cli} {cmd.name}" [',
            f'  --help(-h)                                      # Display help information',
        ]

        # Options for this command
        existing_flags = {f for o in cmd.options for f in o.flags}
        for opt in cmd.options:
            for sig in self._render_option_signatures(opt):
                lines.append(f"  {sig}")

        # Movable global options
        for g_opt in self.schema.global_options:
            if is_movable_global_option(g_opt) and not any(f in existing_flags for f in g_opt.flags):
                for sig in self._render_option_signatures(g_opt):
                    lines.append(f"  {sig}")

        # Positional arguments
        for pos in cmd.positionals:
            lines.append(f"  {self._render_positional_signature(pos)}")

        lines.append("]")
        return lines
