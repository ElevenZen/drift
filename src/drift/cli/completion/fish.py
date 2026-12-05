"""Fish Tab-Completion Script Generator for Drift CLI.

===============================================================================
How Fish Shell Completion Works:
===============================================================================
Fish provides a declarative completion system built around the `complete` builtin.
Because Fish's built-in `__fish_use_subcommand`, `__fish_seen_subcommand_from`, and
raw `count (commandline -poc)` do not skip root-level value options (`-C <dir>`) or
command-level flags, this generator emits lightweight pure-Fish inspection helpers:

1. Context Helpers:
   - `__drift_subcommand`: scans `commandline -opc` skipping `-C`/`--directory`
     (and their argument) to return the true active subcommand token.
   - `__drift_is_root` / `__drift_using_command <cmd>`: exact predicates immune to
     `-C <dir>` and colliding help topics / package names (e.g. `help deploy`).
   - `__drift_pos_count` / `__drift_first_pos`: counts only true positional tokens
     after the active subcommand, skipping all option flags/values and respecting `--`.
   - `__drift_not_seen_mutex <flags...>`: enforces `OptionSpec.mutex_group` rules
     (including combined short-flag clusters such as `-yt`).

2. Read-Only Workspace, Tier-Aware Package & Custom Hook Discovery:
   - Unquotes and tilde-expands `-C`/`--directory` (supporting `-C /dir`,
     `--directory=/dir`, `-C/dir`, quoted spaces, and `~/`).
   - Walks upward stopping cleanly when `dirname` reaches a root fixed point.
   - Honors `[workspace]` custom directory settings, enumerates directories only,
     excludes hidden dirs & `FORBIDDEN_PACKAGE_NAMES`, merges `install/state.toml`
     entries on install-tier commands, includes `DEFAULT` for `enable`/`disable`,
     and scans custom hooks purely read-only without rendering templates.

3. Rich Interactive Descriptions:
   - Choice-taking options reference deduplicated `__drift_choices_<name>` helper
     functions that emit tab-separated `printf '%s\t%s\n'` output under a single
     `complete -x` rule, preserving both flag-menu descriptions and per-choice
     value descriptions without nested-quoting fragility.
===============================================================================
"""

from typing import Dict, List, Optional, Set, Tuple

from ...utils.func_utils import choose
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
    get_forbidden_package_names,
    get_source_package_config_names,
    get_state_registry_filename,
    get_workspace_config_rel_paths,
    render_fish_marker_test,
)


class FishGenerator:
    """Generates a native Fish shell completion script for Drift CLI.

    Translates a declarative CompletionSchema into modular `complete` rules
    with accurate subcommand/positional parsing, mutex suppression, and dynamic discovery.
    """

    def __init__(self, schema: CompletionSchema) -> None:
        self.schema = schema
        self._choice_fn_map: Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]] = {}

    def generate(self) -> str:
        """Compiles and returns the full Fish completion script as a string."""
        cli = self.schema.cli_name
        ws_base_rel, ws_local_rel = get_workspace_config_rel_paths()
        compiled_pkg_rel = get_compiled_package_config_rel_path()
        src_pkg_base, src_pkg_local = get_source_package_config_names()
        state_file_name = get_state_registry_filename()
        forbidden_case = " ".join(f'"{name}"' for name in get_forbidden_package_names())
        visible_commands = {k: v for k, v in self.schema.commands.items() if not v.hidden}
        visible_cmd_list = " ".join(f'"{k}"' for k in visible_commands)

        self._choice_fn_map = self._collect_option_choice_helpers(visible_commands)

        lines: List[str] = [
            f"# Fish completion script for {cli}",
            f"# Auto-generated from {cli}.cli.schema. DO NOT EDIT MANUALLY.",
            f"complete -c {cli} -f",
            "",
            "# -----------------------------------------------------------------------------",
            "# Helpers: Accurate Command-Line Scanner (Subcommand, Positionals, Options)",
            "# -----------------------------------------------------------------------------",
            f"function __{cli}_unescape_token",
            '    set -l raw "$argv[1]"',
            '    set -l val (string unescape -- "$raw" 2>/dev/null)',
            "    if test $status -ne 0",
            '        set val "$raw"',
            "    end",
            "    printf '%s\\n' \"$val\"",
            "end",
            "",
            f"function __{cli}_unescape",
            f'    set -l val (__{cli}_unescape_token "$argv[1]")',
            '    if test "$val" = "~"',
            "        printf '%s\\n' \"$HOME\"",
            '    else if string match -q -- "~/*" "$val"',
            "        printf '%s%s\\n' \"$HOME\" (string sub -s 2 -- \"$val\")",
            "    else",
            "        printf '%s\\n' \"$val\"",
            "    end",
            "end",
            "",
            f"function __{cli}_subcommand",
            "    set -l tokens (commandline -opc)",
            "    set -l n (count $tokens)",
            "    if test $n -lt 2",
            "        return 1",
            "    end",
            "    set -l expect_val 0",
            "    for i in (seq 2 $n)",
            '        set -l tok "$tokens[$i]"',
            "        if test $expect_val -eq 1",
            "            set expect_val 0",
            "            continue",
            "        end",
            '        switch "$tok"',
            "            case '--'",
            "                return 1",
            "            case '-C' '--directory'",
            "                set expect_val 1",
            "            case '--directory=*' '-C*' '-*'",
            "                continue",
            f"            case {visible_cmd_list}",
            "                printf '%s\\n' \"$tok\"",
            "                return 0",
            "            case '*'",
            "                return 1",
            "        end",
            "    end",
            "    return 1",
            "end",
            "",
            f"function __{cli}_is_root",
            f"    not __{cli}_subcommand >/dev/null",
            "end",
            "",
            f"function __{cli}_using_command",
            f"    set -l cmd (__{cli}_subcommand)",
            '    test "$cmd" = "$argv[1]"',
            "end",
            "",
            f"function __{cli}_drift_dir",
            "    set -l tokens (commandline -opc)",
            "    set -l n (count $tokens)",
            '    set -l dir ""',
            "    set -l expect_val 0",
            "    if test $n -ge 2",
            "        for i in (seq 2 $n)",
            '            set -l tok "$tokens[$i]"',
            "            if test $expect_val -eq 1",
            '                set dir "$tok"',
            "                set expect_val 0",
            "                continue",
            "            end",
            '            switch "$tok"',
            "                case '--'",
            "                    break",
            "                case '-C' '--directory'",
            "                    set expect_val 1",
            "                case '--directory=*'",
            '                    set dir (string sub -s 13 -- "$tok")',
            "                case '-C*'",
            '                    set dir (string sub -s 3 -- "$tok")',
            "                case '-*'",
            "                    continue",
            "                case '*'",
            "                    break",
            "            end",
            "        end",
            "    end",
            '    if test -n "$dir"',
            f'        __{cli}_unescape "$dir"',
            "    end",
            "end",
            "",
            f"function __{cli}_from_tier",
            "    set -l tokens (commandline -opc)",
            "    set -l n (count $tokens)",
            '    set -l cmd ""',
            '    set -l tier ""',
            "    set -l expect_root_val 0",
            "    set -l expect_tier 0",
            "    if test $n -ge 2",
            "        for i in (seq 2 $n)",
            '            set -l tok "$tokens[$i]"',
            '            if test -z "$cmd"',
            "                if test $expect_root_val -eq 1",
            "                    set expect_root_val 0",
            "                    continue",
            "                end",
            '                switch "$tok"',
            "                    case '-C' '--directory'",
            "                        set expect_root_val 1",
            "                    case '-*'",
            "                        continue",
            f"                    case {visible_cmd_list}",
            '                        set cmd "$tok"',
            "                end",
            "                continue",
            "            end",
            "            if test $expect_tier -eq 1",
            f'                set tier (__{cli}_unescape_token "$tok")',
            "                set expect_tier 0",
            "                continue",
            "            end",
            '            switch "$tok"',
            "                case '--'",
            "                    break",
            "                case '--from' '--from-tier'",
            "                    set expect_tier 1",
            "                case '--from=*'",
            f'                    set tier (__{cli}_unescape_token (string sub -s 8 -- "$tok"))',
            "                case '--from-tier=*'",
            f'                    set tier (__{cli}_unescape_token (string sub -s 13 -- "$tok"))',
            "            end",
            "        end",
            "    end",
            "    printf '%s\\n' (string lower -- \"$tier\")",
            "end",
            "",
            f"function __{cli}_not_seen_mutex",
            "    set -l tokens (commandline -opc)",
            "    set -l n (count $tokens)",
            '    set -l cmd ""',
            "    set -l expect_root_val 0",
            "    if test $n -lt 2",
            "        return 0",
            "    end",
            "    for i in (seq 2 $n)",
            '        set -l tok "$tokens[$i]"',
            '        if test -z "$cmd"',
            "            if test $expect_root_val -eq 1",
            "                set expect_root_val 0",
            "                continue",
            "            end",
            '            switch "$tok"',
            "                case '-C' '--directory'",
            "                    set expect_root_val 1",
            "                case '-*'",
            "                    continue",
            f"                case {visible_cmd_list}",
            '                    set cmd "$tok"',
            "            end",
            "            continue",
            "        end",
            '        if test "$tok" = "--"',
            "            break",
            "        end",
            "        for flag in $argv",
            '            if test "$tok" = "$flag"',
            "                return 1",
            "            end",
            '            if string match -q -- "--*" "$flag"',
            '                if string match -q -- "$flag=*" "$tok"',
            "                    return 1",
            "                end",
            '            else if string match -rq -- \'^-[^-]$\' "$flag"; and string match -rq -- \'^-[^-].+\' "$tok"',
            '                set -l ch (string sub -s 2 -l 1 -- "$flag")',
            '                if string match -q -- "*$ch*" (string sub -s 2 -- "$tok")',
            "                    return 1",
            "                end",
            "            end",
            "        end",
            "    end",
            "    return 0",
            "end",
            "",
            f"function __{cli}_scan_positionals",
            "    set -l tokens (commandline -opc)",
            "    set -l n (count $tokens)",
            '    set -l cmd ""',
            "    set -l expect_val 0",
            "    set -l after_dd 0",
            "    if test $n -lt 2",
            "        return",
            "    end",
            "    for i in (seq 2 $n)",
            '        set -l tok "$tokens[$i]"',
            '        if test -z "$cmd"',
            "            if test $expect_val -eq 1",
            "                set expect_val 0",
            "                continue",
            "            end",
            '            switch "$tok"',
            "                case '-C' '--directory'",
            "                    set expect_val 1",
            "                case '-*'",
            "                    continue",
            f"                case {visible_cmd_list}",
            '                    set cmd "$tok"',
            "            end",
            "            continue",
            "        end",
            "        if test $expect_val -eq 1",
            "            set expect_val 0",
            "            continue",
            "        end",
            "        if test $after_dd -eq 1",
            f'            __{cli}_unescape_token "$tok"',
            "            continue",
            "        end",
            '        if test "$tok" = "--"',
            "            set after_dd 1",
            "            continue",
            "        end",
            '        if string match -q -- "--*=*" "$tok"',
            "            continue",
            "        end",
            '        if string match -q -- "-?*" "$tok"',
            '            switch "$cmd:$tok"',
        ]

        for cmd_name, cmd in visible_commands.items():
            for opt in cmd.options:
                if opt.takes_value:
                    for flag in opt.flags:
                        lines.append(f'                case "{cmd_name}:{flag}"')
                        lines.append("                    set expect_val 1")

        lines.extend([
            "            end",
            '            if test $expect_val -eq 0; and not string match -q -- "--*" "$tok"; and test (string length -- "$tok") -gt 2',
            '                set -l tok_len (string length -- "$tok")',
            "                for ci in (seq 2 $tok_len)",
            '                    set -l ch (string sub -s $ci -l 1 -- "$tok")',
            '                    switch "$cmd:-$ch"',
        ])
        for cmd_name, cmd in visible_commands.items():
            for opt in cmd.options:
                if opt.takes_value:
                    for flag in opt.flags:
                        if flag.startswith("-") and not flag.startswith("--") and len(flag) == 2:
                            lines.append(f'                        case "{cmd_name}:{flag}"')
                            lines.append("                            if test $ci -eq $tok_len; set expect_val 1; end")
                            lines.append("                            break")

        lines.extend([
            "                    end",
            "                end",
            "            end",
            "            continue",
            "        end",
            f'        __{cli}_unescape_token "$tok"',
            "    end",
            "end",
            "",
            f"function __{cli}_pos_count",
            f"    count (__{cli}_scan_positionals)",
            "end",
            "",
            f"function __{cli}_first_pos",
            f"    set -l pos (__{cli}_scan_positionals)",
            "    if test (count $pos) -ge 1",
            "        printf '%s\\n' \"$pos[1]\"",
            "    end",
            "end",
            "",
            "# -----------------------------------------------------------------------------",
            "# Helpers: Workspace Root, Tier-Aware Packages & Read-Only Custom Hooks",
            "# -----------------------------------------------------------------------------",
            f"function __{cli}_find_workspace_root",
            f"    set -l start (__{cli}_drift_dir)",
            '    if test -z "$start"',
            "        set start (pwd)",
            "    end",
            '    set -l root (builtin realpath -- "$start" 2>/dev/null); or return 1',
            '    test -d "$root"; or return 1',
            "    while true",
            "        set -l pfx (string replace -r -- '/$' '' \"$root\")",
            f"        if {render_fish_marker_test('pfx')}",
            "            printf '%s\\n' \"$root\"",
            "            return 0",
            "        end",
            '        set -l parent (dirname -- "$root")',
            '        if test "$parent" = "$root"',
            "            return 1",
            "        end",
            '        set root "$parent"',
            "    end",
            "end",
            "",
            f"function __{cli}_ws_dir",
            '    set -l root "$argv[1]"',
            '    set -l key "$argv[2]"',
            '    set -l val "$argv[3]"',
            f'    for cfg in "$root/{ws_base_rel}" "$root/{ws_local_rel}"',
            '        test -f "$cfg"; or continue',
            "        set -l in_ws 0",
            "        while read -l line",
            "            set line (string replace -r -- '#.*' '' \"$line\" | string trim)",
            '            if string match -q -- "[*" "$line"',
            '                if test "$line" = "[workspace]"',
            "                    set in_ws 1",
            "                else",
            "                    set in_ws 0",
            "                end",
            "                continue",
            "            end",
            '            if test $in_ws -eq 1; and string match -q -- "*=*" "$line"',
            '                set -l kv (string split -m 1 "=" -- "$line")',
            '                set -l k (string trim -- "$kv[1]")',
            '                if test "$k" = "$key"',
            '                    set -l raw_v (string trim -- "$kv[2]")',
            '                    set -l v (string trim -c "\\"\'" -- "$raw_v")',
            '                    if test -n "$v"; and not string match -rq -- \'[${]\' "$v"',
            '                        set val "$v"',
            "                    end",
            "                end",
            "            end",
            '        end < "$cfg"',
            "    end",
            '    if test "$val" = "~"',
            "        printf '%s\\n' \"$HOME\"",
            '    else if string match -q -- "~/*" "$val"',
            "        printf '%s%s\\n' \"$HOME\" (string sub -s 2 -- \"$val\")",
            '    else if string match -q -- "/*" "$val"',
            "        printf '%s\\n' \"$val\"",
            "    else",
            "        printf '%s/%s\\n' \"$root\" \"$val\"",
            "    end",
            "end",
            "",
            f"function __{cli}_emit_dir_packages",
            '    set -l dir "$argv[1]"',
            '    test -d "$dir"; or return',
            '    for d in "$dir"/*/',
            '        test -d "$d"; or continue',
            '        set -l name (basename -- "$d")',
            '        switch "$name"',
            f"            case '.*' {forbidden_case}",
            "                continue",
            "        end",
            "        printf '%s\\n' \"$name\"",
            "    end",
            "end",
            "",
            f"function __{cli}_emit_state_packages",
            f'    set -l state_file "$argv[1]/{state_file_name}"',
            '    test -f "$state_file"; or return',
            "    while read -l line",
            "        set line (string replace -r -- '#.*' '' \"$line\" | string trim)",
            "        set -l m (string match -r -- '^\\[packages\\.(?:\"([^\"]+)\"|\'([^\']+)\'|([^.\\]]+))' \"$line\")",
            "        if test (count $m) -ge 2",
            '            set -l pkg ""',
            '            if test -n "$m[2]"; set pkg "$m[2]"; else if test (count $m) -ge 3; and test -n "$m[3]"; set pkg "$m[3]"; else if test (count $m) -ge 4; set pkg "$m[4]"; end',
            '            switch "$pkg"',
            f"                case '' '.*' {forbidden_case}",
            "                    continue",
            "            end",
            "            printf '%s\\n' \"$pkg\"",
            "        end",
            '    end < "$state_file"',
            "end",
            "",
            f"function __{cli}_packages",
            '    set -l tier "source"',
            "    if test (count $argv) -ge 1",
            '        set tier "$argv[1]"',
            "    end",
            "    set -l seen",
            f"    set -l root (__{cli}_find_workspace_root); or return",
            f"    set -l from_tier (__{cli}_from_tier)",
            '    set -l resolved "$tier"',
            '    if test "$tier" = "auto_from"',
            '        if test -n "$from_tier"; set resolved "$from_tier"; else; set resolved "install"; end',
            '    else if test "$tier" = "auto_from_all"',
            '        if test -n "$from_tier"; set resolved "$from_tier"; else; set resolved "install_and_source"; end',
            "    end",
            "    set -l raw",
            '    switch "$resolved"',
            "        case src source",
            f'            set -l tdir (__{cli}_ws_dir "$root" "source_directory" "src")',
            f'            set raw (__{cli}_emit_dir_packages "$tdir")',
            "        case render rendered",
            f'            set -l tdir (__{cli}_ws_dir "$root" "render_directory" "render")',
            f'            set raw (__{cli}_emit_dir_packages "$tdir")',
            "        case install installed",
            f'            set -l tdir (__{cli}_ws_dir "$root" "install_directory" "install")',
            f'            set raw (__{cli}_emit_dir_packages "$tdir") (__{cli}_emit_state_packages "$tdir")',
            "        case install_and_source",
            f'            set -l idir (__{cli}_ws_dir "$root" "install_directory" "install")',
            f'            set -l sdir (__{cli}_ws_dir "$root" "source_directory" "src")',
            f'            set raw (__{cli}_emit_dir_packages "$idir") (__{cli}_emit_state_packages "$idir") (__{cli}_emit_dir_packages "$sdir")',
            "    end",
            "    for item in $raw",
            '        if test -n "$item"; and not contains -- "$item" $seen',
            '            set -a seen "$item"',
            "            printf '%s\\n' \"$item\"",
            "        end",
            "    end",
            "end",
            "",
            "# Read-only custom hook scanner (never renders templates or runs Python hooks)",
            f"function __{cli}_scan_custom_hooks_file",
            '    set -l cfg "$argv[1]"',
            '    test -f "$cfg"; or return',
            '    set -l section ""',
            "    while read -l line",
            "        set line (string replace -r -- '#.*' '' \"$line\" | string trim)",
            '        test -n "$line"; or continue',
            "        if string match -rq -- '^\\[.*\\]$' \"$line\"",
            "            set section (string replace -r -- '^\\[(.*)\\]$' '$1' \"$line\" | string trim)",
            "            set -l hm (string match -r -- '^hooks\\.(?:windows\\.)?custom\\.([^.]+)' \"$section\")",
            "            if test (count $hm) -ge 2",
            '                set -l hname (string trim -c "\\"\'" -- "$hm[2]")',
            "                if string match -rq -- '^[A-Za-z0-9_-]+$' \"$hname\"",
            "                    printf '%s\\n' \"$hname\"",
            "                end",
            "            end",
            "            continue",
            "        end",
            '        if string match -q -- "*=*" "$line"',
            '            set -l kv (string split -m 1 "=" -- "$line")',
            '            set -l key (string trim -- "$kv[1]")',
            '            if test "$section" = "hooks.custom"; or test "$section" = "hooks.windows.custom"',
            '                set -l seg (string split -m 1 "." -- "$key")[1]',
            '                set -l hname (string trim -c "\\"\'" -- "$seg")',
            "                if string match -rq -- '^[A-Za-z0-9_-]+$' \"$hname\"",
            "                    printf '%s\\n' \"$hname\"",
            "                end",
            '            else if test "$section" = "hooks"; or test "$section" = "hooks.windows"',
            "                set -l km (string match -r -- '^custom\\.([^.]+)' \"$key\")",
            "                if test (count $km) -ge 2",
            '                    set -l hname (string trim -c "\\"\'" -- "$km[2]")',
            "                    if string match -rq -- '^[A-Za-z0-9_-]+$' \"$hname\"",
            "                        printf '%s\\n' \"$hname\"",
            "                    end",
            "                end",
            "            end",
            "        end",
            '    end < "$cfg"',
            "end",
            "",
            f"function __{cli}_hooks",
            "    set -l seen",
        ])

        hook_pos = self.schema.commands["hook"].positionals[1]
        for c in hook_pos.choices:
            c_val = self._escape_fish_single(c.value)
            c_desc = self._escape_fish_single(c.description)
            lines.append(f"    set -a seen '{c_val}'")
            lines.append(f"    printf '%s\\t%s\\n' '{c_val}' '{c_desc}'")

        lines.extend([
            f"    set -l pkg (__{cli}_first_pos)",
            '    test -n "$pkg"; or return',
            f"    set -l root (__{cli}_find_workspace_root); or return",
            f"    set -l from_tier (__{cli}_from_tier)",
            "    set -l files",
            '    switch "$from_tier"',
            "        case render rendered",
            f'            set -l tdir (__{cli}_ws_dir "$root" "render_directory" "render")',
            f'            set files "$tdir/$pkg/{compiled_pkg_rel}"',
            "        case src source",
            f'            set -l tdir (__{cli}_ws_dir "$root" "source_directory" "src")',
            f'            set files "$tdir/$pkg/{src_pkg_base}" "$tdir/$pkg/{src_pkg_local}"',
            '            for tf in "$tdir/$pkg"/drift_package.*.toml',
            '                set -a files "$tf"',
            "            end",
            "        case install installed",
            f'            set -l idir (__{cli}_ws_dir "$root" "install_directory" "install")',
            f'            set files "$idir/$pkg/{compiled_pkg_rel}"',
            "        case ''",
            f'            set -l idir (__{cli}_ws_dir "$root" "install_directory" "install")',
            f'            set -l icfg "$idir/$pkg/{compiled_pkg_rel}"',
            '            if test -f "$icfg"',
            '                set files "$icfg"',
            "            else",
            f'                set -l sdir (__{cli}_ws_dir "$root" "source_directory" "src")',
            f'                set files "$sdir/$pkg/{src_pkg_base}" "$sdir/$pkg/{src_pkg_local}"',
            '                for tf in "$sdir/$pkg"/drift_package.*.toml',
            '                    set -a files "$tf"',
            "                end",
            "            end",
            "    end",
            "    for f in $files",
            '        test -f "$f"; or continue',
            f'        for h in (__{cli}_scan_custom_hooks_file "$f")',
            '            if test -n "$h"; and not contains -- "$h" $seen',
            '                set -a seen "$h"',
            '                printf \'%s\\t%s\\n\' "$h" \'Custom package hook\'',
            "            end",
            "        end",
            "    end",
            "end",
            "",
        ])

        # Emit deduplicated choice helper functions for option value menus
        if self._choice_fn_map:
            lines.extend([
                "# -----------------------------------------------------------------------------",
                "# Helpers: Deduplicated Choice Value Menus",
                "# -----------------------------------------------------------------------------",
            ])
            for fn_name, choices in sorted(self._choice_fn_map.values(), key=lambda pair: pair[0]):
                lines.append(f"function {fn_name}")
                for c in choices:
                    c_val = self._escape_fish_single(c.value)
                    c_desc = self._escape_fish_single(c.description)
                    lines.append(f"    printf '%s\\t%s\\n' '{c_val}' '{c_desc}'")
                lines.append("end")
                lines.append("")

        lines.extend([
            "# -----------------------------------------------------------------------------",
            "# 1. Global options at root level",
            "# -----------------------------------------------------------------------------",
        ])

        root_cond = f"__{cli}_is_root"
        lines.append(
            f'complete -c {cli} -n "{root_cond}" -s h -l help -d "Show help message and exit"'
        )
        for opt in self.schema.global_options:
            lines.extend(self._format_fish_option(opt, condition=root_cond, mutex_peers={}))

        lines.extend([
            "",
            "# -----------------------------------------------------------------------------",
            "# 2. Subcommands with interactive menu descriptions",
            "# -----------------------------------------------------------------------------",
        ])

        for cmd in visible_commands.values():
            desc = self._escape_fish_desc(cmd.description)
            lines.append(
                f'complete -c {cli} -n "{root_cond}" '
                f'-a "{cmd.name}" -d "{desc}"'
            )

        lines.extend([
            "",
            "# -----------------------------------------------------------------------------",
            "# 3. Subcommand options and positional arguments",
            "# -----------------------------------------------------------------------------",
        ])

        for cmd_name, cmd in visible_commands.items():
            cond = f"__{cli}_using_command {cmd_name}"
            mutex_peers = self._build_mutex_peer_map(cmd.options)

            lines.append(
                f'complete -c {cli} -n "{cond}" -s h -l help -d "Show help message and exit"'
            )

            for opt in cmd.options:
                lines.extend(self._format_fish_option(opt, condition=cond, mutex_peers=mutex_peers))

            existing_flags: Set[str] = {"-h", "--help"} | {f for o in cmd.options for f in o.flags}
            for g_opt in self.schema.global_options:
                if is_movable_global_option(g_opt) and not any(f in existing_flags for f in g_opt.flags):
                    lines.extend(self._format_fish_option(g_opt, condition=cond, mutex_peers={}))

            for idx, pos in enumerate(cmd.positionals):
                is_multi = (pos.repeatable or pos.nargs in ("*", "+")) and idx == len(cmd.positionals) - 1
                cmp_op = choose(is_multi, "-ge", "-eq")
                pos_cond = f"{cond}; and test (__{cli}_pos_count) {cmp_op} {idx}"
                lines.extend(self._format_fish_positional(pos, pos_cond))

        lines.append("")
        return "\n".join(lines)

    def _choices_signature(self, choices: List[Choice]) -> Tuple[Tuple[str, str], ...]:
        return tuple((c.value, c.description) for c in choices)

    def _collect_option_choice_helpers(
        self, visible_commands: Dict[str, CommandSpec]
    ) -> Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]]:
        """Collects distinct choice sets from value-taking options into helper functions."""
        cli = self.schema.cli_name
        registry: Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]] = {}
        used_names: Set[str] = set()

        def _register(raw_key: str, choices: List[Choice]) -> None:
            sig = self._choices_signature(choices)
            if sig in registry:
                return
            base = f"__{cli}_choices_{raw_key.replace('-', '_')}"
            name = base
            suffix = 2
            while name in used_names:
                name = f"{base}_{suffix}"
                suffix += 1
            used_names.add(name)
            registry[sig] = (name, choices)

        for opt in self.schema.global_options:
            if opt.takes_value and opt.choices:
                key = opt.dest or opt.flags[0].lstrip("-")
                _register(key, opt.choices)
        for cmd in visible_commands.values():
            for opt in cmd.options:
                if opt.takes_value and opt.choices:
                    key = opt.dest or opt.flags[0].lstrip("-")
                    _register(key, opt.choices)
        return registry

    def _build_mutex_peer_map(self, options: List[OptionSpec]) -> Dict[str, List[str]]:
        groups: Dict[str, List[str]] = {}
        for opt in options:
            if opt.mutex_group:
                groups.setdefault(opt.mutex_group, []).extend(opt.flags)
        return groups

    def _format_fish_option(
        self,
        opt: OptionSpec,
        condition: Optional[str] = None,
        mutex_peers: Optional[Dict[str, List[str]]] = None,
    ) -> List[str]:
        cli = self.schema.cli_name
        desc = self._escape_fish_desc(opt.description)

        short_flags: List[str] = []
        long_flags: List[str] = []
        for f in opt.flags:
            if f.startswith("--"):
                long_flags.append(f.lstrip("-"))
            elif f.startswith("-"):
                short_flags.append(f.lstrip("-"))

        full_cond = condition or ""
        if opt.mutex_group and mutex_peers and opt.mutex_group in mutex_peers:
            peers = " ".join(mutex_peers[opt.mutex_group])
            mutex_clause = f"__{cli}_not_seen_mutex {peers}"
            full_cond = choose(bool(full_cond), f"{full_cond}; and {mutex_clause}", mutex_clause)

        parts = [f"complete -c {cli}"]
        if full_cond:
            parts.append(f'-n "{full_cond}"')
        for short_flag in short_flags:
            parts.append(f"-s {short_flag}")
        for long_flag in long_flags:
            parts.append(f"-l {long_flag}")
        if desc:
            parts.append(f'-d "{desc}"')

        if opt.takes_value:
            if opt.choices:
                fn_name, _ = self._choice_fn_map[self._choices_signature(opt.choices)]
                parts.append("-x")
                parts.append(f'-a "({fn_name})"')
            elif opt.is_directory:
                parts.append("-x")
                parts.append('-a "(__fish_complete_directories)"')
            elif opt.is_file:
                parts.append("-r")
                parts.append("-F")
            else:
                parts.append("-x")

        return [" ".join(parts)]

    def _format_fish_positional(self, pos: PositionalSpec, condition: str) -> List[str]:
        cli = self.schema.cli_name
        desc = self._escape_fish_desc(pos.description)
        lines: List[str] = []

        if pos.source_type == SourceType.DYNAMIC_PACKAGES:
            tier = pos.package_tier or "source"
            for extra in pos.extra_choices:
                e_desc = self._escape_fish_desc(extra.description)
                lines.append(
                    f'complete -c {cli} -n "{condition}" '
                    f'-a "{extra.value}" -d "{e_desc}"'
                )
            lines.append(
                f'complete -c {cli} -n "{condition}" '
                f'-a "(__{cli}_packages {tier})" -d "{desc}"'
            )
        elif pos.source_type == SourceType.DYNAMIC_HOOKS:
            lines.append(
                f'complete -c {cli} -n "{condition}" '
                f'-a "(__{cli}_hooks)"'
            )
        elif pos.source_type == SourceType.FIXED_CHOICES and pos.choices:
            for c in pos.choices:
                c_desc = self._escape_fish_desc(c.description)
                lines.append(
                    f'complete -c {cli} -n "{condition}" '
                    f'-a "{c.value}" -d "{c_desc}"'
                )
        elif pos.source_type == SourceType.FILES:
            desc_part = choose(bool(desc), f' -d "{desc}"', "")
            lines.append(f'complete -c {cli} -n "{condition}" -F{desc_part}')
        elif pos.source_type == SourceType.DIRECTORIES:
            desc_part = choose(bool(desc), f' -d "{desc}"', "")
            lines.append(
                f'complete -c {cli} -n "{condition}" '
                f'-a "(__fish_complete_directories)"{desc_part}'
            )

        return lines

    def _escape_fish_desc(self, text: str) -> str:
        """Escapes special characters inside Fish double-quoted strings (leaving `'` unescaped)."""
        cleaned = text.replace("\n", " ").strip()
        return cleaned.replace("\\", "\\\\").replace("$", "\\$").replace('"', '\\"')

    def _escape_fish_single(self, text: str) -> str:
        """Escapes special characters inside Fish single-quoted strings (`\\` and `'`)."""
        cleaned = text.replace("\n", " ").strip()
        return cleaned.replace("\\", "\\\\").replace("'", "\\'")
