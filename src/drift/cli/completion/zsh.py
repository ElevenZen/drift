"""Zsh Tab-Completion Script Generator for Drift CLI.

===============================================================================
How Zsh Programmable Completion (Compsys) Works:
===============================================================================
Zsh provides a declarative completion engine (`compsys`), enabled via
`autoload -Uz compinit && compinit`.

1. Dual-Mode Registration (`fpath` Autoload AND `eval "$(drift complete zsh)"`):
   - When placed in `$fpath` as `_drift` with `#compdef drift`, Zsh autoloads it
     and invokes `_drift "$@"` when `$funcstack[1] == "_drift"`.
   - When sourced dynamically via `eval "$(drift complete zsh)"`, the guarded
     footer registers `compdef _drift drift` without running `_arguments` outside
     a completion widget.

2. `_arguments` Engine & Scope Isolation:
   - Outer `_arguments -C -s -S -A "-*"` stops option parsing at the subcommand
     token (preserving movable global flags after subcommands) and respects `--`.
   - Root `-C` / `--directory` is saved into `drift_dir` before invoking the
     subcommand's inner `_arguments -s -S` (which resets `opt_args`).
   - Value-taking options append `=` on `--long` flags and `+` on `-short` flags
     so `--opt=val`, `-C/path`, and `-t-1` parse cleanly.
   - `OptionSpec.mutex_group` peers are merged into Zsh's `(...)` exclusion lists.

3. Safe Dynamic Discovery:
   - Uses native Zsh globbing `("$target_dir"/*(N-/:t))` (zero `ls` aliasing/forks,
     follows symlinked directories, skips dotfiles even under `GLOB_DOTS`),
     unquoting via `${(Q)...}`, tilde expansion, pure-Zsh `${cur_path:h}` walking,
     `extendedglob`/`NO_UNSET`-safe patterns (`%%\\#*`), `FORBIDDEN_PACKAGE_NAMES`
     filtering, tier-aware package/state lookup, `_wanted ... compadd` (immune to
     `:` splitting), and read-only custom hook extraction without rendering templates.
===============================================================================
"""

from typing import Dict, List, Set, Tuple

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
    render_bracket_marker_test,
    render_posix_forbidden_case_pattern,
)


class ZshGenerator:
    """Generates a native Zsh completion function script for Drift CLI.

    Translates a declarative CompletionSchema into an interactive Zsh compsys
    definition with rich inline documentation menus and dynamic discovery.
    """

    def __init__(self, schema: CompletionSchema) -> None:
        self.schema = schema
        self._choice_fn_map: Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]] = {}

    def generate(self) -> str:
        """Compiles and returns the full Zsh completion script as a string."""
        cli = self.schema.cli_name
        ws_base_rel, ws_local_rel = get_workspace_config_rel_paths()
        compiled_pkg_rel = get_compiled_package_config_rel_path()
        src_pkg_base, src_pkg_local = get_source_package_config_names()
        state_file_name = get_state_registry_filename()
        forbidden_case = render_posix_forbidden_case_pattern()
        visible_commands = {k: v for k, v in self.schema.commands.items() if not v.hidden}

        self._choice_fn_map = self._collect_choice_registries(visible_commands)

        lines: List[str] = [
            f"#compdef {cli}",
            f"# Zsh completion script for {cli}",
            f"# Auto-generated from {cli}.cli.schema. DO NOT EDIT MANUALLY.",
            "",
            "# -----------------------------------------------------------------------------",
            "# Helpers: Workspace Discovery, Tier-Aware Packages & Read-Only Custom Hooks",
            "# -----------------------------------------------------------------------------",
            f"_{cli}_find_workspace_root() {{",
            '    local search_dir="${1:-.}"',
            '    search_dir="${(Q)search_dir}"',
            '    search_dir="${search_dir//\\\\:/:}"',
            '    if [[ "$search_dir" == "~" ]]; then',
            '        search_dir="$HOME"',
            '    elif [[ "$search_dir" == "~/"* ]]; then',
            '        search_dir="$HOME/${search_dir#\\~/}"',
            "    fi",
            "    local cur_path next_path pfx",
            '    cur_path="$(CDPATH= cd -- "${search_dir:-.}" 2>/dev/null && pwd -P)" || return 1',
            "    while true; do",
            '        pfx="${cur_path%/}"',
            f"        if {render_bracket_marker_test('pfx')}; then",
            '            print -r -- "$cur_path"',
            "            return 0",
            "        fi",
            '        next_path="${cur_path:h}"',
            '        [[ "$next_path" == "$cur_path" ]] && return 1',
            '        cur_path="$next_path"',
            "    done",
            "}",
            "",
            f"_{cli}_ws_dir() {{",
            '    local root="$1" key="$2" default_dir="$3"',
            '    local val="$default_dir" cfg in_ws line lhs raw',
            f'    for cfg in "$root/{ws_base_rel}" "$root/{ws_local_rel}"; do',
            '        [[ -f "$cfg" ]] || continue',
            "        in_ws=0",
            '        while IFS= read -r line || [[ -n "$line" ]]; do',
            '            line="${line%%\\#*}"',
            '            line="${line#"${line%%[![:space:]]*}"}"',
            '            line="${line%"${line##*[![:space:]]}"}"',
            '            if [[ "$line" == "["* ]]; then',
            '                [[ "$line" == "[workspace]" ]] && in_ws=1 || in_ws=0',
            "                continue",
            "            fi",
            '            if (( in_ws )) && [[ "$line" == *"="* ]]; then',
            '                lhs="${line%%=*}"',
            '                lhs="${lhs%"${lhs##*[![:space:]]}"}"',
            '                [[ "$lhs" == "$key" ]] || continue',
            '                raw="${line#*=}"',
            '                raw="${raw#"${raw%%[![:space:]]*}"}"',
            '                raw="${raw%"${raw##*[![:space:]]}"}"',
            '                if (( ${#raw} >= 2 )) && [[ ( "${raw[1]}" == "\\"" && "${raw[-1]}" == "\\"" ) || ( "${raw[1]}" == "\'" && "${raw[-1]}" == "\'" ) ]]; then',
            '                    raw="${raw[2,-2]}"',
            '                    if [[ -n "$raw" && "$raw" != *\'$\'* && "$raw" != *\'{\'* ]]; then',
            '                        val="$raw"',
            "                    fi",
            "                fi",
            "            fi",
            '        done < "$cfg"',
            "    done",
            '    if [[ "$val" == "~" ]]; then',
            '        val="$HOME"',
            '    elif [[ "$val" == "~/"* ]]; then',
            '        val="${HOME}/${val#\\~/}"',
            "    fi",
            '    if [[ "$val" == /* ]]; then',
            '        print -r -- "$val"',
            "    else",
            '        print -r -- "$root/$val"',
            "    fi",
            "}",
            "",
            f"_{cli}_collect_dir_packages() {{",
            '    local target_dir="$1" name',
            '    [[ -d "$target_dir" ]] || return 0',
            "    local -a entries",
            '    entries=("$target_dir"/*(N-/:t))',
            '    for name in "${entries[@]}"; do',
            '        case "$name" in',
            f'            .*|{forbidden_case}) continue ;;',
            "        esac",
            '        print -r -- "$name"',
            "    done",
            "}",
            "",
            f"_{cli}_collect_state_packages() {{",
            f'    local state_file="$1/{state_file_name}" line pkg',
            '    [[ -f "$state_file" ]] || return 0',
            '    while IFS= read -r line || [[ -n "$line" ]]; do',
            '        line="${line%%\\#*}"',
            '        line="${line#"${line%%[![:space:]]*}"}"',
            '        line="${line%"${line##*[![:space:]]}"}"',
            '        if [[ "$line" == "[packages."*"]" ]]; then',
            '            pkg="${line#\\[packages.}"',
            '            pkg="${pkg%\\]}"',
            '            if [[ "$pkg" == \\"*\\"* ]]; then',
            '                pkg="${pkg#\\"}"',
            '                pkg="${pkg%%\\"*}"',
            "            elif [[ \"$pkg\" == \\'*\\'* ]]; then",
            "                pkg=\"${pkg#\\'}\"",
            "                pkg=\"${pkg%%\\'*}\"",
            "            else",
            '                pkg="${pkg%%.*}"',
            "            fi",
            '            case "$pkg" in',
            f'                ""|.*|{forbidden_case}) continue ;;',
            "            esac",
            '            print -r -- "$pkg"',
            "        fi",
            '    done < "$state_file"',
            "}",
            "",
            f"_{cli}_packages() {{",
            '    local tier="${1:-source}"',
            "    shift $(( $# > 0 ? 1 : 0 ))",
            "    local -a extra_items pkgs raw_pkgs",
            "    local -U uniq_pkgs",
            "    local expl root resolved_tier tdir from_tier",
            '    extra_items=("$@")',
            '    from_tier="${(Q)${opt_args[--from]:-${opt_args[--from-tier]:-}}}"',
            '    from_tier="${from_tier:l}"',
            '    resolved_tier="$tier"',
            '    if [[ "$tier" == "auto_from" ]]; then',
            '        resolved_tier="${from_tier:-install}"',
            '    elif [[ "$tier" == "auto_from_all" ]]; then',
            '        resolved_tier="${from_tier:-install_and_source}"',
            "    fi",
            "",
            f'    if root="$(_{cli}_find_workspace_root "${{drift_dir:-}}")"; then',
            '        case "$resolved_tier" in',
            '            src|source)',
            f'                tdir="$(_{cli}_ws_dir "$root" "source_directory" "src")"',
            f'                raw_pkgs=(${{(f)"$(_{cli}_collect_dir_packages "$tdir")"}})',
            "                ;;",
            '            render|rendered)',
            f'                tdir="$(_{cli}_ws_dir "$root" "render_directory" "render")"',
            f'                raw_pkgs=(${{(f)"$(_{cli}_collect_dir_packages "$tdir")"}})',
            "                ;;",
            '            install|installed)',
            f'                tdir="$(_{cli}_ws_dir "$root" "install_directory" "install")"',
            f'                raw_pkgs=(${{(f)"$(_{cli}_collect_dir_packages "$tdir"; _{cli}_collect_state_packages "$tdir")"}})',
            "                ;;",
            '            install_and_source)',
            f'                tdir="$(_{cli}_ws_dir "$root" "install_directory" "install")"',
            f'                raw_pkgs=(${{(f)"$(_{cli}_collect_dir_packages "$tdir"; _{cli}_collect_state_packages "$tdir")"}})',
            f'                tdir="$(_{cli}_ws_dir "$root" "source_directory" "src")"',
            f'                raw_pkgs+=(${{(f)"$(_{cli}_collect_dir_packages "$tdir")"}})',
            "                ;;",
            "        esac",
            "    fi",
            '    uniq_pkgs=(${raw_pkgs:#})',
            '    pkgs=("${uniq_pkgs[@]}")',
            "",
            "    local ret=1",
            "    if (( ${#extra_items} )); then",
            "        _describe -t special-targets 'target' extra_items && ret=0",
            "    fi",
            "    if (( ${#pkgs} )); then",
            "        _wanted packages expl 'package' compadd -a -- pkgs && ret=0",
            "    fi",
            "    return ret",
            "}",
            "",
            f"_{cli}_packages_source() {{ _{cli}_packages source; }}",
            f"_{cli}_packages_render() {{ _{cli}_packages render; }}",
            f"_{cli}_packages_install() {{ _{cli}_packages install; }}",
            f"_{cli}_packages_auto_from() {{ _{cli}_packages auto_from; }}",
            f"_{cli}_packages_auto_from_all() {{ _{cli}_packages auto_from_all; }}",
        ]

        # Emit dedicated zero-arg wrappers for commands whose DYNAMIC_PACKAGES include extra_choices (e.g. enable/disable DEFAULT)
        for cmd_name, cmd in visible_commands.items():
            for pos in cmd.positionals:
                if pos.source_type == SourceType.DYNAMIC_PACKAGES and pos.extra_choices:
                    tier = pos.package_tier or "source"
                    extras_args = " ".join(
                        f"'{self._escape_zsh_desc(c.value)}:{self._escape_zsh_desc(c.description)}'"
                        for c in pos.extra_choices
                    )
                    fn_name = f"_{cli}_packages_{cmd_name.replace('-', '_')}"
                    lines.append(f"{fn_name}() {{ _{cli}_packages {tier} {extras_args}; }}")

        lines.extend([
            "",
            "# Read-only custom hook scanner (never renders templates or runs Python hooks)",
            f"_{cli}_scan_custom_hooks_file() {{",
            '    local cfg_file="$1" section="" line hdr key name',
            '    [[ -f "$cfg_file" ]] || return 0',
            '    while IFS= read -r line || [[ -n "$line" ]]; do',
            '        line="${line%%\\#*}"',
            '        line="${line#"${line%%[![:space:]]*}"}"',
            '        line="${line%"${line##*[![:space:]]}"}"',
            '        [[ -z "$line" ]] && continue',
            '        if [[ "$line" == "["*"]" ]]; then',
            '            hdr="${line[2,-2]}"',
            '            hdr="${hdr#"${hdr%%[![:space:]]*}"}"',
            '            hdr="${hdr%"${hdr##*[![:space:]]}"}"',
            '            section="$hdr"',
            '            name=""',
            '            if [[ "$hdr" == hooks.custom.* ]]; then',
            '                name="${hdr#hooks.custom.}"',
            '            elif [[ "$hdr" == hooks.windows.custom.* ]]; then',
            '                name="${hdr#hooks.windows.custom.}"',
            "            fi",
            '            if [[ -n "$name" ]]; then',
            '                if [[ "$name" == \\"*\\"* ]]; then',
            '                    name="${name#\\"}"',
            '                    name="${name%%\\"*}"',
            "                elif [[ \"$name\" == \\'*\\'* ]]; then",
            "                    name=\"${name#\\'}\"",
            "                    name=\"${name%%\\'*}\"",
            "                else",
            '                    name="${name%%.*}"',
            "                fi",
            '                [[ "$name" =~ ^[A-Za-z0-9_-]+$ ]] && print -r -- "$name"',
            "            fi",
            "            continue",
            "        fi",
            '        if [[ "$line" == *"="* ]]; then',
            '            key="${line%%=*}"',
            '            key="${key#"${key%%[![:space:]]*}"}"',
            '            key="${key%"${key##*[![:space:]]}"}"',
            '            name=""',
            '            if [[ "$section" == "hooks.custom" || "$section" == "hooks.windows.custom" ]]; then',
            '                name="$key"',
            '            elif [[ ( "$section" == "hooks" || "$section" == "hooks.windows" ) && "$key" == custom.* ]]; then',
            '                name="${key#custom.}"',
            "            fi",
            '            if [[ -n "$name" ]]; then',
            '                if [[ "$name" == \\"*\\"* ]]; then',
            '                    name="${name#\\"}"',
            '                    name="${name%%\\"*}"',
            "                elif [[ \"$name\" == \\'*\\'* ]]; then",
            "                    name=\"${name#\\'}\"",
            "                    name=\"${name%%\\'*}\"",
            "                else",
            '                    name="${name%%.*}"',
            "                fi",
            '                [[ "$name" =~ ^[A-Za-z0-9_-]+$ ]] && print -r -- "$name"',
            "            fi",
            "        fi",
            '    done < "$cfg_file"',
            "}",
            "",
            f"_{cli}_hooks() {{",
            '    local pkg="${(Q)line[1]:-}"',
            '    local from_tier="${(Q)${opt_args[--from]:-${opt_args[--from-tier]:-}}}"',
            '    from_tier="${from_tier:l}"',
            "    local root tdir cfg f name",
            "    local -a files custom_items",
            "    local -U custom_names",
            "    local ret=1",
        ])

        hook_pos = self.schema.commands["hook"].positionals[1]
        hook_choice_fn = self._choice_func_name(hook_pos.choices)
        lines.extend([
            f'    if [[ -n "$pkg" ]] && root="$(_{cli}_find_workspace_root "${{drift_dir:-}}")"; then',
            '        case "$from_tier" in',
            '            render|rendered)',
            f'                tdir="$(_{cli}_ws_dir "$root" "render_directory" "render")"',
            f'                files=("$tdir/$pkg/{compiled_pkg_rel}")',
            "                ;;",
            '            src|source)',
            f'                tdir="$(_{cli}_ws_dir "$root" "source_directory" "src")"',
            f'                files=("$tdir/$pkg/{src_pkg_base}" "$tdir/$pkg/{src_pkg_local}" "$tdir/$pkg"/drift_package.*.toml(N))',
            "                ;;",
            '            install|installed)',
            f'                tdir="$(_{cli}_ws_dir "$root" "install_directory" "install")"',
            f'                files=("$tdir/$pkg/{compiled_pkg_rel}")',
            "                ;;",
            '            "")',
            f'                tdir="$(_{cli}_ws_dir "$root" "install_directory" "install")"',
            f'                cfg="$tdir/$pkg/{compiled_pkg_rel}"',
            '                if [[ -f "$cfg" ]]; then',
            '                    files=("$cfg")',
            "                else",
            f'                    tdir="$(_{cli}_ws_dir "$root" "source_directory" "src")"',
            f'                    files=("$tdir/$pkg/{src_pkg_base}" "$tdir/$pkg/{src_pkg_local}" "$tdir/$pkg"/drift_package.*.toml(N))',
            "                fi",
            "                ;;",
            "        esac",
            '        for f in "${files[@]}"; do',
            '            [[ -f "$f" ]] || continue',
            f'            custom_names+=(${{(f)"$(_{cli}_scan_custom_hooks_file "$f")"}})',
            "        done",
            "    fi",
            '    for name in "${custom_names[@]}"; do',
            '        [[ -n "$name" ]] && custom_items+=("${name}:Custom package hook")',
            "    done",
            "    if (( ${#custom_items} )); then",
            "        _describe -t custom-hooks 'custom hook' custom_items && ret=0",
            "    fi",
            f"    {hook_choice_fn} && ret=0",
            "    return ret",
            "}",
            "",
        ])

        lines.extend(self._emit_choice_registries())

        # Main command entry point
        root_opts = [
            OptionSpec(flags=["-h", "--help"], description="Show help message and exit"),
            *self.schema.global_options,
        ]
        lines.extend([
            "# -----------------------------------------------------------------------------",
            f"# Main Entry Point for '{cli}'",
            "# -----------------------------------------------------------------------------",
            f"_{cli}() {{",
            '    local curcontext="$curcontext" state line',
            "    local ret=1",
            "    typeset -A opt_args",
            "",
            '    _arguments -C -s -S -A "-*" \\',
        ])

        for opt in root_opts:
            for opt_spec in self._format_zsh_options(opt, mutex_peers={}):
                lines.append(f"        {opt_spec} \\")

        lines.extend([
            "        '1: :->command' \\",
            "        '*:: :->args' && ret=0",
            "",
            "    # Capture root -C/--directory before inner subcommand _arguments resets opt_args",
            '    local drift_dir="${opt_args[-C]:-${opt_args[--directory]:-}}"',
            "",
            "    case ${state:-} in",
            "        command)",
            "            local -a subcommands",
            "            subcommands=(",
        ])

        for cmd in visible_commands.values():
            desc = self._escape_zsh_desc(cmd.description)
            lines.append(f"                '{cmd.name}:{desc}'")

        lines.extend([
            "            )",
            "            _describe -t subcommands 'subcommand' subcommands && ret=0",
            "            ;;",
            "        args)",
            '            case "${line[1]:-}" in',
        ])

        for cmd_name, cmd in visible_commands.items():
            lines.append(f"                {cmd_name})")
            lines.append("                    local -A opt_args")
            lines.append("                    _arguments -s -S \\")

            mutex_peers = self._build_mutex_peer_map(cmd.options)
            cmd_opts = [
                OptionSpec(flags=["-h", "--help"], description="Show help message and exit"),
                *cmd.options,
            ]
            for opt in cmd_opts:
                for opt_spec in self._format_zsh_options(opt, mutex_peers=mutex_peers):
                    lines.append(f"                        {opt_spec} \\")

            existing_flags: Set[str] = {"-h", "--help"} | {f for o in cmd.options for f in o.flags}
            for g_opt in self.schema.global_options:
                if is_movable_global_option(g_opt) and not any(f in existing_flags for f in g_opt.flags):
                    for opt_spec in self._format_zsh_options(g_opt, mutex_peers={}):
                        lines.append(f"                        {opt_spec} \\")

            for idx, pos in enumerate(cmd.positionals, start=1):
                pos_spec = self._format_zsh_positional(idx, pos, cmd_name=cmd_name)
                lines.append(f"                        {pos_spec} \\")

            lines.append("                        && ret=0")
            lines.append("                    ;;")

        lines.extend([
            "            esac",
            "            ;;",
            "    esac",
            "    return ret",
            "}",
            "",
            f'if [[ "${{funcstack[1]:-}}" == "_{cli}" ]]; then',
            f'    _{cli} "$@"',
            "elif (( $+functions[compdef] )); then",
            f"    compdef _{cli} {cli}",
            "fi",
            "",
        ])

        return "\n".join(lines)

    def _choices_signature(self, choices: List[Choice]) -> Tuple[Tuple[str, str], ...]:
        return tuple((c.value, c.description) for c in choices)

    def _collect_choice_registries(
        self, visible_commands: Dict[str, CommandSpec]
    ) -> Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]]:
        """Collects distinct choice sets keyed by content with collision-free canonical names."""
        registry: Dict[Tuple[Tuple[str, str], ...], Tuple[str, List[Choice]]] = {}
        used_names: Set[str] = set()

        def _register(preferred_key: str, choices: List[Choice]) -> None:
            sig = self._choices_signature(choices)
            if sig in registry:
                return
            name = preferred_key
            suffix = 2
            while name in used_names:
                name = f"{preferred_key}_{suffix}"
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

    def _choice_func_name(self, choices: List[Choice]) -> str:
        cli = self.schema.cli_name
        name, _ = self._choice_fn_map[self._choices_signature(choices)]
        return f"_{cli}_{name}_choices"

    def _emit_choice_registries(self) -> List[str]:
        lines: List[str] = [
            "# -----------------------------------------------------------------------------",
            "# Choice Registries with Interactive Menu Descriptions",
            "# -----------------------------------------------------------------------------",
        ]
        cli = self.schema.cli_name
        for name, choices in sorted(self._choice_fn_map.values(), key=lambda pair: pair[0]):
            func_name = f"_{cli}_{name}_choices"
            lines.append(f"{func_name}() {{")
            lines.append("    local -a items")
            lines.append("    items=(")
            for c in choices:
                val = self._escape_zsh_desc(c.value)
                desc = self._escape_zsh_desc(c.description)
                lines.append(f"        '{val}:{desc}'")
            lines.append("    )")
            lines.append(f"    _describe -t {name} '{name}' items")
            lines.append("}")
            lines.append("")
        return lines

    def _build_mutex_peer_map(self, options: List[OptionSpec]) -> Dict[str, List[str]]:
        groups: Dict[str, List[str]] = {}
        for opt in options:
            if opt.mutex_group:
                groups.setdefault(opt.mutex_group, []).extend(opt.flags)
        return groups

    def _format_zsh_options(
        self, opt: OptionSpec, mutex_peers: Dict[str, List[str]]
    ) -> List[str]:
        """Formats an OptionSpec into valid individual Zsh _arguments option specifications."""
        desc = self._escape_zsh_desc(opt.description)

        excl_flags: List[str] = []
        for f in opt.flags:
            if f not in excl_flags:
                excl_flags.append(f)
        if opt.mutex_group and opt.mutex_group in mutex_peers:
            for peer_f in mutex_peers[opt.mutex_group]:
                if peer_f not in excl_flags:
                    excl_flags.append(peer_f)

        mutex = f"({' '.join(excl_flags)})" if len(excl_flags) > 1 else ""

        action = ""
        if opt.takes_value:
            arg_name = opt.dest or opt.flags[0].lstrip("-").replace("-", "_")
            if opt.choices:
                action = f":{arg_name}:{self._choice_func_name(opt.choices)}"
            elif opt.is_directory:
                action = ":directory:_files -/"
            elif opt.is_file:
                action = ":file:_files"
            else:
                action = f":{arg_name}:"

        result: List[str] = []
        for flag in opt.flags:
            val_suffix = ""
            if opt.takes_value:
                val_suffix = "=" if flag.startswith("--") else "+"
            result.append(f"'{mutex}{flag}{val_suffix}[{desc}]{action}'")
        return result

    def _format_zsh_positional(self, index: int, pos: PositionalSpec, cmd_name: str = "") -> str:
        cli = self.schema.cli_name
        desc = self._escape_zsh_desc(pos.description)
        is_multi = pos.repeatable or pos.nargs in ("*", "+")
        prefix = "*" if is_multi else str(index)

        action = " "
        if pos.source_type == SourceType.DYNAMIC_PACKAGES:
            tier = pos.package_tier or "source"
            if pos.extra_choices:
                action = f"_{cli}_packages_{cmd_name.replace('-', '_')}"
            else:
                action = f"_{cli}_packages_{tier}"
        elif pos.source_type == SourceType.DYNAMIC_HOOKS:
            action = f"_{cli}_hooks"
        elif pos.source_type == SourceType.FIXED_CHOICES and pos.choices:
            action = self._choice_func_name(pos.choices)
        elif pos.source_type == SourceType.FILES:
            action = "_files"
        elif pos.source_type == SourceType.DIRECTORIES:
            action = "_files -/"

        return f"'{prefix}:{desc}:{action}'"

    def _escape_zsh_desc(self, text: str) -> str:
        """Escapes characters that have special meaning inside Zsh single-quoted descriptions."""
        cleaned = text.replace("\n", " ").strip()
        return (
            cleaned.replace("\\", "\\\\")
            .replace(":", "\\:")
            .replace("[", "\\[")
            .replace("]", "\\]")
            .replace("'", "'\\''")
        )
