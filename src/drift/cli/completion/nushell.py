"""Nushell Tab-Completion Script Generator for Drift CLI.

===============================================================================
How Nushell Completion Works:
===============================================================================
Nushell (nu) provides a strongly-typed custom completion engine built around
`export extern` declarations and custom completer commands (`[context: string]`).

1. Native Autoloading & `source` Compatibility:
   - Root command is declared as `export extern "drift"` (NOT `"main"`), so the
     script works directly when placed in Nushell's native autoload directory
     (`$nu.user-autoload-dirs`, e.g. `autoload/drift.nu`) or loaded via `source`.
   - `--help(-h)` is intentionally NOT declared on `export extern` blocks so
     `drift --help` and `drift <subcmd> --help` pass through to the native Drift
     binary instead of being intercepted by Nushell's generic extern help.

2. Context-Aware, Read-Only Dynamic Completers:
   - Custom completers receive `[context: string]`, parse `-C`/`--directory`
     (including quotes and `~`), `--from`/`--from-tier`, and `<pkg>` from the
     active command line, honor `[workspace]` custom directories via native
     `from toml`, filter `FORBIDDEN_PACKAGE_NAMES`, merge `install/state.toml`
     entries on install-tier commands, and discover `[hooks.custom*]` read-only
     without rendering templates or executing Python hooks.
   - All filesystem and TOML reads are wrapped in `try { ... } catch { ... }`
     so permission errors or unrendered templates never break the interactive prompt.

3. Static `extern` Boundary Note:
   - Nushell matches `export extern "drift <subcmd>"` when `<subcmd>` immediately
     follows `drift`. Movable global flags placed *after* `<subcmd>` (e.g.
     `drift deploy -v <TAB>`) are fully supported; placing flags *before* `<subcmd>`
     matches only the root `export extern "drift"`.
===============================================================================
"""

from typing import Dict, List, Set, Tuple

from ...utils.func_utils import branch
from ..schema import (
    Choice,
    CommandSpec,
    CompletionSchema,
    OptionSpec,
    PositionalSpec,
    SourceType,
    is_movable_global_option,
)
from .workspace_markers import (
    get_compiled_package_config_rel_path,
    get_source_package_config_names,
    get_state_registry_filename,
    get_workspace_config_rel_paths,
    render_nu_forbidden_list,
    render_nu_marker_list,
)


class NushellGenerator:
    """Generates a native Nushell completion script for Drift CLI.

    Translates a declarative CompletionSchema into `export extern` declarations
    and context-aware custom completers with rich inline documentation.
    """

    def __init__(self, schema: CompletionSchema) -> None:
        self.schema = schema
        self._choice_fn_map: Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]] = {}

    def generate(self) -> str:
        """Compiles and returns the full Nushell completion script as a string."""
        cli = self.schema.cli_name
        ws_base_rel, ws_local_rel = get_workspace_config_rel_paths()
        compiled_pkg_rel = get_compiled_package_config_rel_path()
        src_pkg_base, src_pkg_local = get_source_package_config_names()
        state_file_name = get_state_registry_filename()
        visible_commands = {k: v for k, v in self.schema.commands.items() if not v.hidden}
        visible_cmd_list = "[" + " ".join(f'"{k}"' for k in visible_commands) + "]"

        self._choice_fn_map = self._collect_choice_registries(visible_commands)

        # Value-taking subcommand flags for accurate positional extraction in _parse-context
        val_flag_pairs: List[str] = []
        for cmd_name, cmd in visible_commands.items():
            for opt in cmd.options:
                if opt.takes_value:
                    for flag in opt.flags:
                        val_flag_pairs.append(f'"{cmd_name}:{flag}"')
        val_flags_nu = "[" + " ".join(val_flag_pairs) + "]"

        hook_pos = self.schema.commands["hook"].positionals[1]
        hook_static_completer_cmd = self._choice_completer_name(hook_pos.choices).strip('"')

        lines: List[str] = [
            f"# Nushell completion script for {cli}",
            f"# Auto-generated from {cli}.cli.schema. DO NOT EDIT MANUALLY.",
            "",
            "# =============================================================================",
            "# Private Context, Workspace & Read-Only TOML Helpers",
            "# =============================================================================",
            "",
            f"def _{cli}-tokenize [context: string] {{",
            "  try {",
            "    $context | parse --regex r#'((?:\"(?:\\\\.|[^\"\\\\])*\"|'[^']*'|[^\\s\"'])+)'# | each { |r|",
            "      $r.capture0 | parse --regex r#'(?:\"((?:\\\\.|[^\"\\\\])*)\"|'([^']*)'|([^\\s\"']+))'# | each { |p|",
            "        if ($p.capture0 | is-not-empty) {",
            "          $p.capture0 | str replace --all '\\\"' '\"' | str replace --all '\\\\' '\\'",
            "        } else if ($p.capture1 | is-not-empty) {",
            "          $p.capture1",
            "        } else {",
            "          $p.capture2",
            "        }",
            '      } | str join ""',
            "    } | where { |t| ($t | is-not-empty) }",
            "  } catch {",
            "    []",
            "  }",
            "}",
            "",
            f"def _{cli}-parse-context [context: string] {{",
            f"  let tokens = (_{cli}-tokenize $context)",
            f"  let subcommands = {visible_cmd_list}",
            f"  let val_flags = {val_flags_nu}",
            '  mut cmd = ""',
            '  mut drift_dir = ""',
            '  mut from_tier = ""',
            '  mut first_pos = ""',
            '  mut expect_opt = ""',
            "  mut after_dd = false",
            "  for tok in ($tokens | skip 1) {",
            '    if ($expect_opt | is-not-empty) {',
            '      if $expect_opt == "-C" or $expect_opt == "--directory" {',
            "        $drift_dir = $tok",
            '      } else if $expect_opt == "--from" or $expect_opt == "--from-tier" {',
            "        $from_tier = $tok",
            "      }",
            '      $expect_opt = ""',
            "      continue",
            "    }",
            '    if ($cmd | is-empty) {',
            '      if $tok == "-C" or $tok == "--directory" {',
            "        $expect_opt = $tok",
            '      } else if ($tok | str starts-with "--directory=") {',
            '        $drift_dir = ($tok | str substring 12..)',
            '      } else if ($tok | str starts-with "-C") and (($tok | str length) > 2) {',
            '        $drift_dir = ($tok | str substring 2..)',
            '      } else if $tok in $subcommands {',
            "        $cmd = $tok",
            "      }",
            "    } else {",
            "      if $after_dd {",
            '        if ($first_pos | is-empty) { $first_pos = $tok }',
            '      } else if $tok == "--" {',
            "        $after_dd = true",
            '      } else if ($tok | str starts-with "--from=") {',
            '        $from_tier = ($tok | str substring 7..)',
            '      } else if ($tok | str starts-with "--from-tier=") {',
            '        $from_tier = ($tok | str substring 12..)',
            '      } else if ($tok | str starts-with "-") {',
            '        if $"($cmd):($tok)" in $val_flags {',
            "          $expect_opt = $tok",
            "        }",
            "      } else {",
            '        if ($first_pos | is-empty) { $first_pos = $tok }',
            "      }",
            "    }",
            "  }",
            "  { cmd: $cmd, drift_dir: $drift_dir, from_tier: $from_tier, first_pos: $first_pos }",
            "}",
            "",
            f"def _{cli}-find-root [start_dir: string] {{",
            f"  let markers = {render_nu_marker_list()}",
            '  let base = (if ($start_dir | is-not-empty) { $start_dir } else { $env.PWD })',
            "  mut dir = (try { $base | path expand } catch { return null })",
            '  if (try { ($dir | path type) != "dir" } catch { true }) { return null }',
            "  loop {",
            "    let here = $dir",
            '    if ($markers | any { |m| (try { ($here | path join $m | path type) == "file" } catch { false }) }) {',
            "      return $here",
            "    }",
            "    let parent = ($here | path dirname)",
            "    if $parent == $here { return null }",
            "    $dir = $parent",
            "  }",
            "}",
            "",
            f"def _{cli}-ws-dir [root: string, key: string, default_dir: string] {{",
            "  mut val = $default_dir",
            f'  for rel in ["{ws_base_rel}" "{ws_local_rel}"] {{',
            "    let cfg = ($root | path join $rel)",
            '    if (try { ($cfg | path type) == "file" } catch { false }) {',
            "      let parsed = (try { open --raw $cfg | from toml | get workspace | get $key } catch { null })",
            '      if ($parsed != null) and (($parsed | describe) == "string") and ($parsed | is-not-empty) {',
            '        if (not ($parsed | str contains "$")) and (not ($parsed | str contains "{")) {',
            "          $val = $parsed",
            "        }",
            "      }",
            "    }",
            "  }",
            "  let final_val = $val",
            '  if ($final_val == "~") or ($final_val | str starts-with "~/") or ($final_val | str starts-with "~\\\\") { try { $final_val | path expand } catch { $final_val } } else { $root | path join $final_val }',
            "}",
            "",
            f"def _{cli}-dir-packages [target_dir: string] {{",
            f"  let forbidden = {render_nu_forbidden_list()}",
            '  if (try { ($target_dir | path type) != "dir" } catch { true }) { return [] }',
            "  try {",
            '    ls $target_dir | where type == dir | get name | path basename | where { |p| ($p not-in $forbidden) and (not ($p | str starts-with ".")) }',
            "  } catch {",
            "    []",
            "  }",
            "}",
            "",
            f"def _{cli}-state-packages [install_dir: string] {{",
            f"  let forbidden = {render_nu_forbidden_list()}",
            f'  let state_file = ($install_dir | path join "{state_file_name}")',
            '  if (try { ($state_file | path type) != "file" } catch { true }) { return [] }',
            "  try {",
            "    let pkgs_tbl = (open --raw $state_file | from toml | get packages)",
            "    if $pkgs_tbl == null { return [] }",
            '    $pkgs_tbl | columns | where { |p| ($p not-in $forbidden) and (not ($p | str starts-with ".")) }',
            "  } catch {",
            "    []",
            "  }",
            "}",
            "",
            f"def _{cli}-list-packages [context: string, tier: string, extras: list<record<value: string, description: string>>] {{",
            f"  let parsed = (_{cli}-parse-context $context)",
            f"  let root = (_{cli}-find-root $parsed.drift_dir)",
            "  if $root == null { return $extras }",
            "  let from_tier = ($parsed.from_tier | str downcase)",
            '  let resolved_tier = (if $tier == "auto_from" {',
            '    if ($from_tier | is-not-empty) { $from_tier } else { "install" }',
            '  } else if $tier == "auto_from_all" {',
            '    if ($from_tier | is-not-empty) { $from_tier } else { "install_and_source" }',
            "  } else { $tier })",
            "  let names = (match $resolved_tier {",
            '    "src" | "source" => {',
            f'      _{cli}-dir-packages (_{cli}-ws-dir $root "source_directory" "src")',
            "    }",
            '    "render" | "rendered" => {',
            f'      _{cli}-dir-packages (_{cli}-ws-dir $root "render_directory" "render")',
            "    }",
            '    "install" | "installed" => {',
            f'      let idir = (_{cli}-ws-dir $root "install_directory" "install")',
            f"      (_{cli}-dir-packages $idir) | append (_{cli}-state-packages $idir)",
            "    }",
            '    "install_and_source" => {',
            f'      let idir = (_{cli}-ws-dir $root "install_directory" "install")',
            f'      let sdir = (_{cli}-ws-dir $root "source_directory" "src")',
            f"      (_{cli}-dir-packages $idir) | append (_{cli}-state-packages $idir) | append (_{cli}-dir-packages $sdir)",
            "    }",
            "    _ => []",
            "  } | uniq)",
            "  let extra_vals = ($extras | get value)",
            "  let pkg_records = ($names | where { |p| $p not-in $extra_vals } | each { |pkg|",
            '    { value: $pkg, description: $"Drift package \'($pkg)\'" }',
            "  })",
            "  $extras | append $pkg_records",
            "}",
            "",
            "# Read-only custom hook extractor (never renders templates or runs Python hooks)",
            f"def _{cli}-scan-custom-hooks-file [cfg: string] {{",
            '  if (try { ($cfg | path type) != "file" } catch { true }) { return [] }',
            "  let raw = (try { open --raw $cfg } catch { return [] })",
            "  let parsed = (try { $raw | from toml } catch { null })",
            "  if $parsed != null {",
            "    let c1 = (try { $parsed | get hooks | get custom | columns } catch { [] })",
            "    let c2 = (try { $parsed | get hooks | get windows | get custom | columns } catch { [] })",
            "    return ($c1 | append $c2 | where { |h| $h =~ '^[A-Za-z0-9_-]+$' } | uniq)",
            "  }",
            "  # Fallback read-only text scan for unrendered TOML templates (e.g. drift_package.envst.toml)",
            '  mut section = ""',
            "  mut found = []",
            "  for raw_line in ($raw | lines) {",
            '    let line = ($raw_line | str replace --regex "#.*" "" | str trim)',
            "    if ($line | is-empty) { continue }",
            "    if ($line =~ '^\\[.*\\]$') {",
            "      $section = ($line | str substring 1..-2 | str trim)",
            "      let hm = ($section | parse --regex '^hooks\\.(?:windows\\.)?custom\\.([^.]+)')",
            "      if ($hm | is-not-empty) {",
            "        let name = ($hm | first | get capture0 | str trim --char '\"' | str trim --char \"'\")",
            "        if ($name =~ '^[A-Za-z0-9_-]+$') { $found = ($found | append $name) }",
            "      }",
            "      continue",
            "    }",
            '    if ($line | str contains "=") {',
            '      let key = ($line | split row "=" | first | str trim)',
            '      if $section == "hooks.custom" or $section == "hooks.windows.custom" {',
            '        let name = ($key | split row "." | first | str trim --char \'"\' | str trim --char "\'")',
            "        if ($name =~ '^[A-Za-z0-9_-]+$') { $found = ($found | append $name) }",
            '      } else if ($section == "hooks" or $section == "hooks.windows") and ($key | str starts-with "custom.") {',
            '        let name = ($key | str substring 7.. | split row "." | first | str trim --char \'"\' | str trim --char "\'")',
            "        if ($name =~ '^[A-Za-z0-9_-]+$') { $found = ($found | append $name) }",
            "      }",
            "    }",
            "  }",
            "  $found | uniq",
            "}",
            "",
            "# =============================================================================",
            "# Custom Completer Functions",
            "# =============================================================================",
            "",
            f'def "nu-complete {cli}-packages" [context: string] {{ _{cli}-list-packages $context "source" [] }}',
            f'def "nu-complete {cli}-packages-render" [context: string] {{ _{cli}-list-packages $context "render" [] }}',
            f'def "nu-complete {cli}-packages-install" [context: string] {{ _{cli}-list-packages $context "install" [] }}',
            f'def "nu-complete {cli}-packages-auto-from" [context: string] {{ _{cli}-list-packages $context "auto_from" [] }}',
            f'def "nu-complete {cli}-packages-auto-from-all" [context: string] {{ _{cli}-list-packages $context "auto_from_all" [] }}',
        ]

        # Dedicated package completers for commands with extra_choices (e.g. enable/disable DEFAULT)
        for cmd_name, cmd in visible_commands.items():
            for pos in cmd.positionals:
                if pos.source_type == SourceType.DYNAMIC_PACKAGES and pos.extra_choices:
                    tier = pos.package_tier or "source"
                    extra_items = ", ".join(
                        f'{{ value: "{self._escape_nu_str(c.value)}", description: "{self._escape_nu_str(c.description)}" }}'
                        for c in pos.extra_choices
                    )
                    lines.append(
                        f'def "nu-complete {cli}-packages-{cmd_name}" [context: string] {{ '
                        f'_{cli}-list-packages $context "{tier}" [{extra_items}] }}'
                    )

        lines.extend([
            "",
            f'def "nu-complete {cli}-hooks" [context: string] {{',
            f"  let builtins = ({hook_static_completer_cmd})",
            '  let builtin_names = ($builtins | get value)',
            f"  let parsed = (_{cli}-parse-context $context)",
            '  if ($parsed.first_pos | is-empty) { return $builtins }',
            f"  let root = (_{cli}-find-root $parsed.drift_dir)",
            "  if $root == null { return $builtins }",
            "  let pkg = $parsed.first_pos",
            "  let from_tier = ($parsed.from_tier | str downcase)",
            "  let files = (match $from_tier {",
            '    "render" | "rendered" => {',
            f'      let rdir = (_{cli}-ws-dir $root "render_directory" "render")',
            f'      [($rdir | path join $pkg "{compiled_pkg_rel}")]',
            "    }",
            '    "src" | "source" => {',
            f'      let sdir = (_{cli}-ws-dir $root "source_directory" "src")',
            '      let pdir = ($sdir | path join $pkg)',
            f'      let tmpls = (try {{ ls $pdir | where type == file | get name | where {{ |n| ($n | path basename | str starts-with "drift_package.") and ($n | str ends-with ".toml") }} }} catch {{ [] }})',
            f'      [($pdir | path join "{src_pkg_base}") ($pdir | path join "{src_pkg_local}")] | append $tmpls | uniq',
            "    }",
            '    "install" | "installed" => {',
            f'      let idir = (_{cli}-ws-dir $root "install_directory" "install")',
            f'      [($idir | path join $pkg "{compiled_pkg_rel}")]',
            "    }",
            '    "" => {',
            f'      let idir = (_{cli}-ws-dir $root "install_directory" "install")',
            f'      let icfg = ($idir | path join $pkg "{compiled_pkg_rel}")',
            '      if (try { ($icfg | path type) == "file" } catch { false }) {',
            "        [$icfg]",
            "      } else {",
            f'        let sdir = (_{cli}-ws-dir $root "source_directory" "src")',
            '        let pdir = ($sdir | path join $pkg)',
            f'        let tmpls = (try {{ ls $pdir | where type == file | get name | where {{ |n| ($n | path basename | str starts-with "drift_package.") and ($n | str ends-with ".toml") }} }} catch {{ [] }})',
            f'        [($pdir | path join "{src_pkg_base}") ($pdir | path join "{src_pkg_local}")] | append $tmpls | uniq',
            "      }",
            "    }",
            "    _ => []",
            "  })",
            "  mut custom_names = []",
            "  for f in $files {",
            f"    $custom_names = ($custom_names | append (_{cli}-scan-custom-hooks-file $f))",
            "  }",
            "  let custom_records = ($custom_names | uniq | where { |h| $h not-in $builtin_names } | each { |h|",
            '    { value: $h, description: "Custom package hook" }',
            "  })",
            "  $builtins | append $custom_records",
            "}",
            "",
        ])

        # Emit all distinct static choice completers dynamically from schema
        for name, choices in sorted(self._choice_fn_map.values(), key=lambda pair: pair[0]):
            lines.append(self._render_static_completer(f"{cli}-{name}", choices))
            lines.append("")

        # Root CLI Command (`export extern "drift"` works with both `source` and `autoload/`,
        # and omits `--help(-h)` so `drift --help` invokes the real Drift binary!)
        root_desc = self._sanitize_comment(self.schema.description)
        lines.extend([
            "# =============================================================================",
            "# Root CLI Command",
            "# =============================================================================",
            "",
            f"# {root_desc}",
            f'export extern "{cli}" [',
        ])

        for opt in self.schema.global_options:
            for sig in self._render_option_signatures(opt):
                lines.append(f"  {sig}")
        lines.append("]")
        lines.append("")

        lines.extend([
            "# =============================================================================",
            "# Subcommands",
            "# =============================================================================",
            "",
        ])

        for cmd_spec in visible_commands.values():
            lines.extend(self._render_command(cmd_spec))
            lines.append("")

        return "\n".join(lines) + "\n"

    def _choices_signature(self, choices: List[Choice]) -> Tuple[Tuple[str, str], ...]:
        return tuple((c.value, c.description) for c in choices)

    def _collect_choice_registries(
        self, visible_commands: Dict[str, CommandSpec]
    ) -> Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]]:
        """Collects distinct choice sets dynamically from schema with stable kebab-case names."""
        preferred_names = {
            "shell": "shells",
            "topic": "help-topics",
            "method": "install-methods",
            "hook_name": "lifecycle-hooks",
            "from_tier": "tiers",
            "rollback": "rollback-policies",
        }
        registry: Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]] = {}
        used_names: Set[str] = set()

        def _register(raw_key: str, choices: List[Choice]) -> None:
            sig = self._choices_signature(choices)
            if sig in registry:
                return
            base = preferred_names.get(raw_key, raw_key.replace("_", "-"))
            name = base
            suffix = 2
            while name in used_names:
                name = f"{base}-{suffix}"
                suffix += 1
            used_names.add(name)
            registry[sig] = (name, choices)

        for cmd in visible_commands.values():
            for pos in cmd.positionals:
                if pos.source_type in (SourceType.FIXED_CHOICES, SourceType.DYNAMIC_HOOKS) and pos.choices:
                    _register(pos.name, pos.choices)
            for opt in cmd.options:
                if opt.choices:
                    key = opt.dest or opt.flags[0].lstrip("-").replace("-", "_")
                    _register(key, opt.choices)
        return registry

    def _choice_completer_name(self, choices: List[Choice]) -> str:
        cli = self.schema.cli_name
        name, _ = self._choice_fn_map[self._choices_signature(choices)]
        return f'"nu-complete {cli}-{name}"'

    def _escape_nu_str(self, text: str) -> str:
        """Escapes backslashes, double quotes, and newlines for Nushell double-quoted strings."""
        cleaned = text.replace("\n", " ").strip()
        return cleaned.replace("\\", "\\\\").replace('"', '\\"')

    def _sanitize_comment(self, text: str) -> str:
        """Sanitizes single-line Nushell `# ...` comments so newlines never break syntax."""
        return text.replace("\n", " ").strip()

    def _render_static_completer(self, name: str, choices: List[Choice]) -> str:
        """Renders a static record list completer for Nushell."""
        items: List[str] = []
        for c in choices:
            val_esc = self._escape_nu_str(c.value)
            desc_esc = self._escape_nu_str(c.description)
            items.append(f'    {{ value: "{val_esc}", description: "{desc_esc}" }}')
        return f'def "nu-complete {name}" [] {{\n  [\n' + "\n".join(items) + "\n  ]\n}"

    def _resolve_option_type_anno(self, opt: OptionSpec) -> str:
        """Resolves the Nushell type/completer annotation for an OptionSpec."""
        if not opt.takes_value:
            return ""
        if opt.is_directory:
            return ": directory"
        if opt.is_file:
            return ": path"
        if opt.choices:
            return f": string@{self._choice_completer_name(opt.choices)}"
        if opt.type is int:
            return ": int"
        if opt.type is float:
            return ": number"
        return ": string"

    def _render_option_signatures(self, opt: OptionSpec) -> List[str]:
        """Renders an OptionSpec (including any secondary --long aliases) as Nushell extern flag lines."""
        long_flags = [f for f in opt.flags if f.startswith("--")]
        short_flag = next((f for f in opt.flags if f.startswith("-") and not f.startswith("--")), None)
        type_anno = self._resolve_option_type_anno(opt)
        desc = self._sanitize_comment(opt.description)

        if not long_flags:
            flag_str = short_flag or opt.flags[0]
            full_decl = f"{flag_str}{type_anno}"
            return [f"{full_decl:<48} # {desc}"]

        rendered: List[str] = []
        for idx, lf in enumerate(long_flags):
            flag_name = lf[2:]
            flag_str = branch(
                idx == 0 and short_flag is not None,
                lambda fn=flag_name: f"--{fn}(-{short_flag[1:]})",  # type: ignore[index]
                lambda fn=flag_name: f"--{fn}",
            )
            full_decl = f"{flag_str}{type_anno}"
            rendered.append(f"{full_decl:<48} # {desc}")
        return rendered

    def _render_positional_signature(self, pos: PositionalSpec, cmd_name: str) -> str:
        """Renders a single PositionalSpec as a Nushell extern positional signature."""
        cli = self.schema.cli_name
        name = pos.name.replace("-", "_")

        if pos.source_type == SourceType.DYNAMIC_PACKAGES:
            if pos.extra_choices:
                completer = f'"nu-complete {cli}-packages-{cmd_name}"'
            else:
                tier = pos.package_tier or "source"
                suffix_map = {
                    "source": "packages",
                    "render": "packages-render",
                    "install": "packages-install",
                    "auto_from": "packages-auto-from",
                    "auto_from_all": "packages-auto-from-all",
                }
                completer = f'"nu-complete {cli}-{suffix_map.get(tier, "packages")}"'
            type_anno = f"string@{completer}"
        elif pos.source_type == SourceType.DYNAMIC_HOOKS:
            type_anno = f'string@"nu-complete {cli}-hooks"'
        elif pos.source_type == SourceType.FIXED_CHOICES and pos.choices:
            type_anno = f"string@{self._choice_completer_name(pos.choices)}"
        elif pos.source_type == SourceType.DIRECTORIES:
            type_anno = "directory"
        elif pos.source_type == SourceType.FILES:
            type_anno = "path"
        else:
            type_anno = "string"

        if pos.repeatable or pos.nargs in ("*", "+"):
            arg_str = f"...{name}: {type_anno}"
        elif not pos.required or pos.nargs == "?":
            arg_str = f"{name}?: {type_anno}"
        else:
            arg_str = f"{name}: {type_anno}"

        desc = self._sanitize_comment(pos.description)
        return f"{arg_str:<48} # {desc}"

    def _render_command(self, cmd: CommandSpec) -> List[str]:
        """Renders a complete subcommand extern block for Nushell (without hijacking --help)."""
        cli = self.schema.cli_name
        cmd_desc = self._sanitize_comment(cmd.description)
        lines: List[str] = [
            f"# {cmd_desc}",
            f'export extern "{cli} {cmd.name}" [',
        ]

        existing_flags: Set[str] = {f for o in cmd.options for f in o.flags}
        for opt in cmd.options:
            for sig in self._render_option_signatures(opt):
                lines.append(f"  {sig}")

        for g_opt in self.schema.global_options:
            if is_movable_global_option(g_opt) and not any(f in existing_flags for f in g_opt.flags):
                for sig in self._render_option_signatures(g_opt):
                    lines.append(f"  {sig}")

        for pos in cmd.positionals:
            lines.append(f"  {self._render_positional_signature(pos, cmd.name)}")

        lines.append("]")
        return lines
