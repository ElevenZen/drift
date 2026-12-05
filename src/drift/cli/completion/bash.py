"""Bash Tab-Completion Script Generator for Drift CLI.

===============================================================================
How Bash Programmable Completion Works:
===============================================================================
Bash completion relies on the `complete` builtin command (compatible with both
stock macOS Bash 3.2 and modern Bash 4+/5+ with `bash-completion` v2).

1. Registration:
   The `complete -F <function_name> <command_name>` directive tells Bash:
   "Whenever the user presses <TAB> while typing <command_name>, call <function_name>."

2. Standard Variables Provided by Bash:
   - `COMP_WORDS`: An array of words typed so far on the command line.
     Example: `COMP_WORDS=("drift" "-v" "deploy" "pk")`
   - `COMP_CWORD`: The integer index in `COMP_WORDS` of the word currently being completed.
     Example: `3` (pointing to `"pk"`).
   - `COMPREPLY`: The output array where the completion function stores matching suggestions.

3. Safe Word Normalization & Bash 3.2 Compatibility:
   - Uses `_init_completion -s` when `bash-completion` v2 is loaded, and falls back
     to a pure Bash 3.2 normalizer that rejoins `=` splits from `COMP_WORDBREAKS`
     and parses `--opt=val`, attached short flags (`-C/path`, `-t-1`), and `--`.
   - Never feeds untrusted filesystem names into `compgen -W` (which performs full
     shell word/command expansion in Bash); instead filters candidates line-by-line
     via `while IFS= read -r` and guards `compopt -o filenames` for Bash 4+.

4. Read-Only Dynamic Discovery:
   - Walks upward from `-C`/`--directory` (unquoted & tilde-expanded) or cwd to the
     nearest workspace root using pure-Bash string stripping (zero `dirname` forks),
     honors `[workspace]` custom directory settings, filters `FORBIDDEN_PACKAGE_NAMES`,
     respects command tiers (`src/`, `render/`, `install/` + `state.toml`), and scans
     custom hooks from package TOML files purely read-only without rendering templates.
===============================================================================
"""

from typing import Dict, List, Set

from ..schema import (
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


class BashGenerator:
    """Generates a native, Bash 3.2+ compatible programmable completion script for Drift CLI.

    Translates a declarative CompletionSchema into a self-contained Bash completion
    script that executes in native shell memory without spawning a Python interpreter.
    """

    def __init__(self, schema: CompletionSchema) -> None:
        self.schema = schema

    def generate(self) -> str:
        """Compiles and returns the full Bash completion script as a string."""
        cli = self.schema.cli_name
        ws_base_rel, ws_local_rel = get_workspace_config_rel_paths()
        compiled_pkg_rel = get_compiled_package_config_rel_path()
        src_pkg_base, src_pkg_local = get_source_package_config_names()
        state_file_name = get_state_registry_filename()
        forbidden_case = render_posix_forbidden_case_pattern()
        visible_commands = {k: v for k, v in self.schema.commands.items() if not v.hidden}

        lines: List[str] = [
            f"# Bash completion script for {cli}",
            f"# Auto-generated from {cli}.cli.schema. DO NOT EDIT MANUALLY.",
            "",
            "# -----------------------------------------------------------------------------",
            "# Helpers: Safe Filtering, Path Unquoting, Workspace & Tier Discovery",
            "# -----------------------------------------------------------------------------",
            f"_{cli}_add_words() {{",
            '    local _prefix="$1"',
            "    shift",
            "    local _w",
            '    for _w in "$@"; do',
            '        [[ "$_w" == "$_prefix"* ]] && COMPREPLY+=("$_w")',
            "    done",
            "}",
            "",
            f"_{cli}_filter_stdin() {{",
            '    local _prefix="$1" _line',
            "    while IFS= read -r _line; do",
            '        [[ -n "$_line" && "$_line" == "$_prefix"* ]] && COMPREPLY+=("$_line")',
            "    done",
            "}",
            "",
            f"_{cli}_complete_files() {{",
            '    local _prefix="$1" _line',
            "    if declare -F _filedir >/dev/null 2>&1; then",
            "        _filedir",
            "        return 0",
            "    fi",
            '    _prefix="${_prefix//\\\\ / }"',
            "    type compopt >/dev/null 2>&1 && compopt -o filenames 2>/dev/null",
            "    while IFS= read -r _line; do",
            '        COMPREPLY+=("$_line")',
            '    done < <(compgen -f -- "$_prefix")',
            "}",
            "",
            f"_{cli}_complete_dirs() {{",
            '    local _prefix="$1" _line',
            "    if declare -F _filedir >/dev/null 2>&1; then",
            "        _filedir -d",
            "        return 0",
            "    fi",
            '    _prefix="${_prefix//\\\\ / }"',
            "    type compopt >/dev/null 2>&1 && compopt -o filenames 2>/dev/null",
            "    while IFS= read -r _line; do",
            '        COMPREPLY+=("$_line")',
            '    done < <(compgen -d -- "$_prefix")',
            "}",
            "",
            f"_{cli}_unquote_token() {{",
            '    local _p="$1"',
            '    if [[ ${#_p} -ge 2 && "${_p:0:1}" == "\'" && "${_p:$(( ${#_p} - 1 )):1}" == "\'" ]]; then',
            '        _p="${_p:1:$(( ${#_p} - 2 ))}"',
            '    elif [[ ${#_p} -ge 2 && "${_p:0:1}" == "\\"" && "${_p:$(( ${#_p} - 1 )):1}" == "\\"" ]]; then',
            '        _p="${_p:1:$(( ${#_p} - 2 ))}"',
            "    else",
            '        _p="${_p//\\\\ / }"',
            "    fi",
            '    printf \'%s\\n\' "$_p"',
            "}",
            "",
            f"_{cli}_unquote_path() {{",
            f'    local _p="$(_{cli}_unquote_token "$1")"',
            '    if [[ "$_p" == "~" ]]; then',
            '        _p="$HOME"',
            '    elif [[ "$_p" == "~/"* ]]; then',
            '        _p="$HOME/${_p#\\~/}"',
            "    fi",
            '    printf \'%s\\n\' "$_p"',
            "}",
            "",
            f"_{cli}_find_workspace_root() {{",
            '    local _start="$1"',
            f'    [[ -n "$_start" ]] && _start="$(_{cli}_unquote_path "$_start")"',
            "    local _cur_path _next_path _pfx",
            '    _cur_path="$(CDPATH= cd -- "${_start:-.}" 2>/dev/null && pwd -P)" || return 1',
            "    while true; do",
            '        _pfx="${_cur_path%/}"',
            f"        if {render_bracket_marker_test('_pfx')}; then",
            '            printf \'%s\\n\' "$_cur_path"',
            "            return 0",
            "        fi",
            '        _next_path="${_cur_path%/*}"',
            '        [[ -z "$_next_path" ]] && _next_path="/"',
            '        [[ "$_next_path" == "$_cur_path" ]] && return 1',
            '        _cur_path="$_next_path"',
            "    done",
            "}",
            "",
            f"_{cli}_ws_dir() {{",
            '    local _root="$1" _key="$2" _default="$3"',
            '    local _val="$_default" _cfg _in_ws _line _raw',
            f'    for _cfg in "$_root/{ws_base_rel}" "$_root/{ws_local_rel}"; do',
            '        [[ -f "$_cfg" ]] || continue',
            "        _in_ws=0",
            "        while IFS= read -r _line || [[ -n \"$_line\" ]]; do",
            '            _line="${_line%%#*}"',
            '            _line="${_line#"${_line%%[![:space:]]*}"}"',
            '            _line="${_line%"${_line##*[![:space:]]}"}"',
            '            if [[ "$_line" == "["* ]]; then',
            '                [[ "$_line" == "[workspace]" ]] && _in_ws=1 || _in_ws=0',
            "                continue",
            "            fi",
            '            if [[ $_in_ws -eq 1 && "$_line" == *"="* ]]; then',
            '                local _lhs="${_line%%=*}"',
            '                _lhs="${_lhs%"${_lhs##*[![:space:]]}"}"',
            '                [[ "$_lhs" == "$_key" ]] || continue',
            '                _raw="${_line#*=}"',
            '                _raw="${_raw#"${_raw%%[![:space:]]*}"}"',
            '                _raw="${_raw%"${_raw##*[![:space:]]}"}"',
            '                if [[ ${#_raw} -ge 2 ]]; then',
            '                    if [[ ( "${_raw:0:1}" == "\\"" && "${_raw:$(( ${#_raw} - 1 )):1}" == "\\"" ) || ( "${_raw:0:1}" == "\'" && "${_raw:$(( ${#_raw} - 1 )):1}" == "\'" ) ]]; then',
            '                        _raw="${_raw:1:$(( ${#_raw} - 2 ))}"',
            '                        if [[ -n "$_raw" && "$_raw" != *\'$\'* && "$_raw" != *\'{\'* ]]; then',
            '                            _val="$_raw"',
            "                        fi",
            "                    fi",
            "                fi",
            "            fi",
            '        done < "$_cfg"',
            "    done",
            '    if [[ "$_val" == "~" ]]; then',
            '        _val="$HOME"',
            '    elif [[ "$_val" == "~/"* ]]; then',
            '        _val="${HOME}/${_val#\\~/}"',
            "    fi",
            '    if [[ "$_val" == /* ]]; then',
            '        printf \'%s\\n\' "$_val"',
            "    else",
            '        printf \'%s/%s\\n\' "$_root" "$_val"',
            "    fi",
            "}",
            "",
            f"_{cli}_emit_dir_packages() {{",
            '    local _dir="$1" _d _name',
            '    [[ -d "$_dir" ]] || return 0',
            '    for _d in "$_dir"/*/; do',
            '        [[ -d "$_d" ]] || continue',
            '        _name="${_d%/}"',
            '        _name="${_name##*/}"',
            '        case "$_name" in',
            f'            .*|{forbidden_case}) continue ;;',
            "        esac",
            '        printf \'%s\\n\' "$_name"',
            "    done",
            "}",
            "",
            f"_{cli}_emit_state_packages() {{",
            f'    local _state="$1/{state_file_name}" _line _pkg',
            '    [[ -f "$_state" ]] || return 0',
            '    while IFS= read -r _line || [[ -n "$_line" ]]; do',
            '        _line="${_line%%#*}"',
            '        _line="${_line#"${_line%%[![:space:]]*}"}"',
            '        _line="${_line%"${_line##*[![:space:]]}"}"',
            '        if [[ "$_line" == "[packages."*"]" ]]; then',
            '            _pkg="${_line#\\[packages.}"',
            '            _pkg="${_pkg%\\]}"',
            '            if [[ "$_pkg" == \\"*\\"* ]]; then',
            '                _pkg="${_pkg#\\"}"',
            '                _pkg="${_pkg%%\\"*}"',
            "            elif [[ \"$_pkg\" == \\'*\\'* ]]; then",
            "                _pkg=\"${_pkg#\\'}\"",
            "                _pkg=\"${_pkg%%\\'*}\"",
            "            else",
            '                _pkg="${_pkg%%.*}"',
            "            fi",
            '            case "$_pkg" in',
            f'                ""|.*|{forbidden_case}) continue ;;',
            "            esac",
            '            printf \'%s\\n\' "$_pkg"',
            "        fi",
            '    done < "$_state"',
            "}",
            "",
            f"_{cli}_packages() {{",
            '    local _drift_dir="${1:-}"',
            '    local _tier="${2:-source}"',
            '    local _from_tier="${3:-}"',
            '    if [[ $# -eq 0 && ${#COMP_WORDS[@]} -gt 1 ]]; then',
            "        local _ci=1 _ctok",
            '        while [[ $_ci -lt ${#COMP_WORDS[@]} ]]; do',
            '            _ctok="${COMP_WORDS[$_ci]}"',
            '            if [[ "$_ctok" == "-C" || "$_ctok" == "--directory" ]]; then',
            '                if [[ $(( _ci + 1 )) -lt ${#COMP_WORDS[@]} ]]; then',
            '                    _drift_dir="${COMP_WORDS[$(( _ci + 1 ))]}"',
            "                fi",
            "                (( _ci += 2 ))",
            "                continue",
            '            elif [[ "$_ctok" == --directory=* ]]; then',
            '                _drift_dir="${_ctok#--directory=}"',
            '            elif [[ "$_ctok" == -C?* ]]; then',
            '                _drift_dir="${_ctok#-C}"',
            '            elif [[ "$_ctok" == "--" || "$_ctok" != -* ]]; then',
            "                break",
            "            fi",
            "            (( _ci++ ))",
            "        done",
            "    fi",
            '    shift $(( $# >= 3 ? 3 : $# ))',
            "    local _root _resolved_tier _tdir _seen _item",
            '    _seen=$\'\\n\'',
            '    for _item in "$@"; do',
            '        if [[ "$_seen" != *$\'\\n\'"$_item"$\'\\n\'* ]]; then',
            '            _seen="${_seen}${_item}"$\'\\n\'',
            '            printf \'%s\\n\' "$_item"',
            "        fi",
            "    done",
            f'    _root="$(_{cli}_find_workspace_root "$_drift_dir")" || return 0',
            '    _resolved_tier="$_tier"',
            '    if [[ "$_tier" == "auto_from" ]]; then',
            '        _resolved_tier="${_from_tier:-install}"',
            '    elif [[ "$_tier" == "auto_from_all" ]]; then',
            '        _resolved_tier="${_from_tier:-install_and_source}"',
            "    fi",
            '    case "$_resolved_tier" in',
            '        [Ss][Rr][Cc]|[Ss][Oo][Uu][Rr][Cc][Ee])',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "source_directory" "src")"',
            f'            while IFS= read -r _item; do [[ "$_seen" != *$\'\\n\'"$_item"$\'\\n\'* ]] && {{ _seen="${{_seen}}${{_item}}"$\'\\n\'; printf \'%s\\n\' "$_item"; }}; done < <(_{cli}_emit_dir_packages "$_tdir")',
            "            ;;",
            '        [Rr][Ee][Nn][Dd][Ee][Rr]|[Rr][Ee][Nn][Dd][Ee][Rr][Ee][Dd])',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "render_directory" "render")"',
            f'            while IFS= read -r _item; do [[ "$_seen" != *$\'\\n\'"$_item"$\'\\n\'* ]] && {{ _seen="${{_seen}}${{_item}}"$\'\\n\'; printf \'%s\\n\' "$_item"; }}; done < <(_{cli}_emit_dir_packages "$_tdir")',
            "            ;;",
            '        [Ii][Nn][Ss][Tt][Aa][Ll][Ll]|[Ii][Nn][Ss][Tt][Aa][Ll][Ll][Ee][Dd])',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "install_directory" "install")"',
            f'            while IFS= read -r _item; do [[ "$_seen" != *$\'\\n\'"$_item"$\'\\n\'* ]] && {{ _seen="${{_seen}}${{_item}}"$\'\\n\'; printf \'%s\\n\' "$_item"; }}; done < <(_{cli}_emit_dir_packages "$_tdir"; _{cli}_emit_state_packages "$_tdir")',
            "            ;;",
            '        install_and_source)',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "install_directory" "install")"',
            f'            while IFS= read -r _item; do [[ "$_seen" != *$\'\\n\'"$_item"$\'\\n\'* ]] && {{ _seen="${{_seen}}${{_item}}"$\'\\n\'; printf \'%s\\n\' "$_item"; }}; done < <(_{cli}_emit_dir_packages "$_tdir"; _{cli}_emit_state_packages "$_tdir")',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "source_directory" "src")"',
            f'            while IFS= read -r _item; do [[ "$_seen" != *$\'\\n\'"$_item"$\'\\n\'* ]] && {{ _seen="${{_seen}}${{_item}}"$\'\\n\'; printf \'%s\\n\' "$_item"; }}; done < <(_{cli}_emit_dir_packages "$_tdir")',
            "            ;;",
            "    esac",
            "}",
            "",
            "# Read-only custom hook extractor (never renders templates or runs Python hooks)",
            f"_{cli}_scan_custom_hooks_file() {{",
            '    local _file="$1" _section="" _line _hdr _key _name',
            '    [[ -f "$_file" ]] || return 0',
            '    while IFS= read -r _line || [[ -n "$_line" ]]; do',
            '        _line="${_line%%#*}"',
            '        _line="${_line#"${_line%%[![:space:]]*}"}"',
            '        _line="${_line%"${_line##*[![:space:]]}"}"',
            '        [[ -z "$_line" ]] && continue',
            '        if [[ "$_line" == "["*"]" ]]; then',
            '            _hdr="${_line#\\[}"',
            '            _hdr="${_hdr%\\]}"',
            '            _hdr="${_hdr#"${_hdr%%[![:space:]]*}"}"',
            '            _hdr="${_hdr%"${_hdr##*[![:space:]]}"}"',
            '            _section="$_hdr"',
            '            if [[ "$_hdr" == hooks.custom.* ]]; then',
            '                _name="${_hdr#hooks.custom.}"',
            '            elif [[ "$_hdr" == hooks.windows.custom.* ]]; then',
            '                _name="${_hdr#hooks.windows.custom.}"',
            "            else",
            '                _name=""',
            "            fi",
            '            if [[ -n "$_name" ]]; then',
            '                if [[ "$_name" == \\"*\\"* ]]; then',
            '                    _name="${_name#\\"}"',
            '                    _name="${_name%%\\"*}"',
            "                elif [[ \"$_name\" == \\'*\\'* ]]; then",
            "                    _name=\"${_name#\\'}\"",
            "                    _name=\"${_name%%\\'*}\"",
            "                else",
            '                    _name="${_name%%.*}"',
            "                fi",
            '                [[ "$_name" =~ ^[A-Za-z0-9_-]+$ ]] && printf \'%s\\n\' "$_name"',
            "            fi",
            "            continue",
            "        fi",
            '        if [[ "$_line" == *"="* ]]; then',
            '            _key="${_line%%=*}"',
            '            _key="${_key#"${_key%%[![:space:]]*}"}"',
            '            _key="${_key%"${_key##*[![:space:]]}"}"',
            '            _name=""',
            '            if [[ "$_section" == "hooks.custom" || "$_section" == "hooks.windows.custom" ]]; then',
            '                _name="$_key"',
            '            elif [[ ( "$_section" == "hooks" || "$_section" == "hooks.windows" ) && "$_key" == custom.* ]]; then',
            '                _name="${_key#custom.}"',
            "            fi",
            '            if [[ -n "$_name" ]]; then',
            '                if [[ "$_name" == \\"*\\"* ]]; then',
            '                    _name="${_name#\\"}"',
            '                    _name="${_name%%\\"*}"',
            "                elif [[ \"$_name\" == \\'*\\'* ]]; then",
            "                    _name=\"${_name#\\'}\"",
            "                    _name=\"${_name%%\\'*}\"",
            "                else",
            '                    _name="${_name%%.*}"',
            "                fi",
            '                [[ "$_name" =~ ^[A-Za-z0-9_-]+$ ]] && printf \'%s\\n\' "$_name"',
            "            fi",
            "        fi",
            '    done < "$_file"',
            "}",
            "",
            f"_{cli}_hooks() {{",
            '    local _drift_dir="$1" _pkg="$2" _from_tier="$3"',
            "    local _root _tdir _cfg _f _item _seen",
            '    _seen=$\'\\n\'',
        ]

        # Built-in lifecycle hooks baseline
        hook_pos = self.schema.commands["hook"].positionals[1]
        builtin_hooks = " ".join(c.value for c in hook_pos.choices)
        lines.extend([
            f"    for _item in {builtin_hooks}; do",
            '        _seen="${_seen}${_item}"$\'\\n\'',
            '        printf \'%s\\n\' "$_item"',
            "    done",
            '    [[ -z "$_pkg" ]] && return 0',
            f'    _root="$(_{cli}_find_workspace_root "$_drift_dir")" || return 0',
            "    local -a _files",
            "    _files=()",
            '    case "$_from_tier" in',
            '        [Rr][Ee][Nn][Dd][Ee][Rr]|[Rr][Ee][Nn][Dd][Ee][Rr][Ee][Dd])',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "render_directory" "render")"',
            f'            _files+=("$_tdir/$_pkg/{compiled_pkg_rel}")',
            "            ;;",
            '        [Ss][Rr][Cc]|[Ss][Oo][Uu][Rr][Cc][Ee])',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "source_directory" "src")"',
            f'            for _f in "$_tdir/$_pkg/{src_pkg_base}" "$_tdir/$_pkg/{src_pkg_local}" "$_tdir/$_pkg"/drift_package.*.toml; do',
            '                [[ -f "$_f" ]] && _files+=("$_f")',
            "            done",
            "            ;;",
            '        [Ii][Nn][Ss][Tt][Aa][Ll][Ll]|[Ii][Nn][Ss][Tt][Aa][Ll][Ll][Ee][Dd])',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "install_directory" "install")"',
            f'            _files+=("$_tdir/$_pkg/{compiled_pkg_rel}")',
            "            ;;",
            '        "")',
            f'            _tdir="$(_{cli}_ws_dir "$_root" "install_directory" "install")"',
            f'            _cfg="$_tdir/$_pkg/{compiled_pkg_rel}"',
            '            if [[ -f "$_cfg" ]]; then',
            '                _files+=("$_cfg")',
            "            else",
            f'                _tdir="$(_{cli}_ws_dir "$_root" "source_directory" "src")"',
            f'                for _f in "$_tdir/$_pkg/{src_pkg_base}" "$_tdir/$_pkg/{src_pkg_local}" "$_tdir/$_pkg"/drift_package.*.toml; do',
            '                    [[ -f "$_f" ]] && _files+=("$_f")',
            "                done",
            "            fi",
            "            ;;",
            "    esac",
            "    if [[ ${#_files[@]} -gt 0 ]]; then",
            '        for _f in "${_files[@]}"; do',
            f'            while IFS= read -r _item; do',
            '                if [[ -n "$_item" && "$_seen" != *$\'\\n\'"$_item"$\'\\n\'* ]]; then',
            '                    _seen="${_seen}${_item}"$\'\\n\'',
            '                    printf \'%s\\n\' "$_item"',
            "                fi",
            f'            done < <(_{cli}_scan_custom_hooks_file "$_f")',
            "        done",
            "    fi",
            "}",
            "",
            "# -----------------------------------------------------------------------------",
            f"# Main Programmable Completion Dispatcher for '{cli}'",
            "# -----------------------------------------------------------------------------",
            f"_{cli}_completion() {{",
            '    local cur="" prev="" split=false',
            "    local -a words",
            "    local cword=0",
            "    COMPREPLY=()",
            "    if declare -F _init_completion >/dev/null 2>&1; then",
            "        _init_completion -s || return",
            "    else",
            "        local _raw_i=0 _n=${#COMP_WORDS[@]} _tok _last_idx",
            "        words=()",
            "        while [[ $_raw_i -lt $_n ]]; do",
            '            _tok="${COMP_WORDS[_raw_i]}"',
            '            if [[ "$_tok" == "=" && ${#words[@]} -gt 0 ]]; then',
            "                _last_idx=$(( ${#words[@]} - 1 ))",
            "                if [[ $(( _raw_i + 1 )) -lt $_n ]]; then",
            '                    words[_last_idx]="${words[_last_idx]}=${COMP_WORDS[_raw_i+1]}"',
            "                    if [[ $_raw_i -eq $COMP_CWORD || $(( _raw_i + 1 )) -eq $COMP_CWORD ]]; then",
            "                        cword=$_last_idx",
            "                    fi",
            "                    ((_raw_i += 2))",
            "                    continue",
            "                else",
            '                    words[_last_idx]="${words[_last_idx]}="',
            "                    [[ $_raw_i -eq $COMP_CWORD ]] && cword=$_last_idx",
            "                    ((_raw_i++))",
            "                    continue",
            "                fi",
            "            fi",
            "            [[ $_raw_i -eq $COMP_CWORD ]] && cword=${#words[@]}",
            '            words+=("$_tok")',
            "            ((_raw_i++))",
            "        done",
            '        cur="${words[cword]}"',
            '        (( cword > 0 )) && prev="${words[cword-1]}"',
            '        if [[ "$cur" == --*=* ]]; then',
            '            prev="${cur%%=*}"',
            '            cur="${cur#*=}"',
            "            split=true",
            "        fi",
            "    fi",
            "",
            f'    local -a subcommands=({" ".join(visible_commands.keys())})',
            f'    local -a global_options=({" ".join(self._get_global_flags())})',
            f'    local _subcommands_str=" {" ".join(visible_commands.keys())} "',
            "",
            "    # 1. Single-pass scan over words[1..cword-1]: active cmd, -C, --from, mutex, positionals",
            '    local cmd="" drift_dir="" from_tier="" first_pos=""',
            '    local expecting_opt="" seen_mutex=" "',
            "    local pos_count=0 after_double_dash=0 i=1",
            "    local word _opt_key _opt_val _ci _ch _cflag",
            "",
            "    while [[ $i -lt $cword ]]; do",
            '        word="${words[i]}"',
            '        if [[ -n "$expecting_opt" ]]; then',
            '            case "$expecting_opt" in',
            '                -C|--directory) drift_dir="$word" ;;',
            f'                --from|--from-tier) from_tier="$(_{cli}_unquote_token "$word")" ;;',
            "            esac",
            '            expecting_opt=""',
            "            ((i++))",
            "            continue",
            "        fi",
            "",
            '        if [[ -z "$cmd" ]]; then',
            '            if [[ "$word" == "--" ]]; then',
            "                after_double_dash=1",
            '            elif [[ $after_double_dash -eq 0 && ( "$word" == "-C" || "$word" == "--directory" ) ]]; then',
            '                expecting_opt="$word"',
            '            elif [[ $after_double_dash -eq 0 && "$word" == --directory=* ]]; then',
            '                drift_dir="${word#--directory=}"',
            '            elif [[ $after_double_dash -eq 0 && "$word" == -C?* ]]; then',
            '                drift_dir="${word#-C}"',
            '            elif [[ $after_double_dash -eq 0 && "$word" == -* && "$word" != --* && ${#word} -gt 2 ]]; then',
            "                for (( _ci=1; _ci<${#word}; _ci++ )); do",
            '                    if [[ "${word:_ci:1}" == "C" ]]; then',
            "                        if [[ $(( _ci + 1 )) -eq ${#word} ]]; then",
            '                            expecting_opt="-C"',
            "                        else",
            '                            drift_dir="${word:$(( _ci + 1 ))}"',
            "                        fi",
            "                        break",
            "                    fi",
            "                done",
            '            elif [[ $after_double_dash -eq 1 || "$word" != -* ]]; then',
            '                case "$_subcommands_str" in',
            '                    *" $word "*) cmd="$word" ;;',
            "                esac",
            "            fi",
            "        else",
            "            if [[ $after_double_dash -eq 1 ]]; then",
            f'                [[ $pos_count -eq 0 ]] && first_pos="$(_{cli}_unquote_token "$word")"',
            "                ((pos_count++))",
            '            elif [[ "$word" == "--" ]]; then',
            "                after_double_dash=1",
            '            elif [[ "$word" == --*=* ]]; then',
            '                _opt_key="${word%%=*}"',
            '                _opt_val="${word#*=}"',
            '                if [[ "$_opt_key" == "--from" || "$_opt_key" == "--from-tier" ]]; then',
            f'                    from_tier="$(_{cli}_unquote_token "$_opt_val")"',
            "                fi",
            '                case "$cmd:$_opt_key" in',
        ])

        # Record mutex groups for `--opt=val` (none currently take values, kept symmetrical)
        lines.extend(self._emit_mutex_cases(visible_commands, indent="                    "))
        lines.extend([
            "                esac",
            '            elif [[ "$word" == -* && "$word" != "-" ]]; then',
            '                case "$cmd:$word" in',
        ])

        # Value-taking options (exact flag)
        for cmd_name, cmd in visible_commands.items():
            for opt in cmd.options:
                if opt.takes_value:
                    for flag in opt.flags:
                        lines.append(f'                    "{cmd_name}:{flag}") expecting_opt="{flag}" ;;')
        # Mutex groups for exact flags
        lines.extend(self._emit_mutex_cases(visible_commands, indent="                    "))
        lines.extend([
            "                esac",
            "                # Walk short-flag clusters left-to-right: stop at first value-taking short flag",
            "                # (preventing attached values like -mvim or -t/opt from swallowing the next token)",
            "                # while recording mutex groups for clustered boolean flags (e.g. -ty).",
            '                if [[ -z "$expecting_opt" && "$word" != --* && ${#word} -gt 2 ]]; then',
            "                    for (( _ci=1; _ci<${#word}; _ci++ )); do",
            '                        _cflag="-${word:_ci:1}"',
            '                        case "$cmd:$_cflag" in',
        ])
        for cmd_name, cmd in visible_commands.items():
            for opt in cmd.options:
                for flag in opt.flags:
                    if flag.startswith("-") and not flag.startswith("--") and len(flag) == 2:
                        if opt.takes_value:
                            lines.append(
                                f'                            "{cmd_name}:{flag}") '
                                f'[[ $(( _ci + 1 )) -eq ${{#word}} ]] && expecting_opt="{flag}"; break ;;'
                            )
                        elif opt.mutex_group:
                            lines.append(
                                f'                            "{cmd_name}:{flag}") '
                                f'seen_mutex="${{seen_mutex}}{opt.mutex_group} " ;;'
                            )
        lines.extend([
            "                        esac",
            "                    done",
            "                fi",
            "            else",
            f'                [[ $pos_count -eq 0 ]] && first_pos="$(_{cli}_unquote_token "$word")"',
            "                ((pos_count++))",
            "            fi",
            "        fi",
            "        ((i++))",
            "    done",
            "",
            "    # If cursor is inside an `--opt=val` token (before `--`), complete that option's value",
            '    if [[ "$split" == "true" && $after_double_dash -eq 0 ]]; then',
            '        expecting_opt="$prev"',
            "    fi",
            "",
            "    # 2. Root-level completion (before any subcommand is chosen)",
            '    if [[ -z "$cmd" ]]; then',
            '        if [[ "$expecting_opt" == "-C" || "$expecting_opt" == "--directory" ]]; then',
            f'            _{cli}_complete_dirs "$cur"',
            "            return 0",
            "        fi",
            '        if [[ $after_double_dash -eq 1 ]]; then',
            f'            _{cli}_add_words "$cur" "${{subcommands[@]}}"',
            "            return 0",
            "        fi",
            '        if [[ "$cur" == -* ]]; then',
            f'            _{cli}_add_words "$cur" "${{global_options[@]}}"',
            "            return 0",
            "        fi",
            f'        _{cli}_add_words "$cur" "${{subcommands[@]}}" "${{global_options[@]}}"',
            "        return 0",
            "    fi",
            "",
            "    # 3. Complete value for a pending option (strictly tracked via expecting_opt)",
            '    if [[ -n "$expecting_opt" ]]; then',
            '        case "$cmd:$expecting_opt" in',
        ])

        for cmd_name, cmd in visible_commands.items():
            for opt in cmd.options:
                if not opt.takes_value:
                    continue
                for flag in opt.flags:
                    lines.append(f'            "{cmd_name}:{flag}")')
                    if opt.choices:
                        choice_vals = " ".join(c.value for c in opt.choices)
                        lines.append(f'                _{cli}_add_words "$cur" {choice_vals}')
                    elif opt.is_directory:
                        lines.append(f'                _{cli}_complete_dirs "$cur"')
                    elif opt.is_file:
                        lines.append(f'                _{cli}_complete_files "$cur"')
                    lines.append("                return 0")
                    lines.append("                ;;")

        lines.extend([
            "        esac",
            "        return 0",
            "    fi",
            "",
            "    # 4. Complete subcommand flags when cursor starts with '-' (before '--')",
            '    if [[ $after_double_dash -eq 0 && "$cur" == -* ]]; then',
            '        case "$cmd" in',
        ])

        for cmd_name, cmd in visible_commands.items():
            lines.append(f'            "{cmd_name}")')
            lines.extend(self._emit_command_flag_completion(cmd))
            lines.append("                return 0")
            lines.append("                ;;")

        lines.extend([
            "        esac",
            "    fi",
            "",
            "    # 5. Complete positional arguments based on exact pos_count",
            '    case "$cmd" in',
        ])

        for cmd_name, cmd in visible_commands.items():
            lines.append(f'        "{cmd_name}")')
            lines.append(self._generate_command_positionals(cmd))
            lines.append("            ;;")

        lines.extend([
            "    esac",
            "} &&",
            f"complete -F _{cli}_completion {cli}",
            "",
        ])

        return "\n".join(lines)

    def _get_global_flags(self) -> List[str]:
        flags: List[str] = ["-h", "--help"]
        for opt in self.schema.global_options:
            for f in opt.flags:
                if f not in flags:
                    flags.append(f)
        return flags

    def _get_command_options_with_globals(self, cmd: CommandSpec) -> List[OptionSpec]:
        opts: List[OptionSpec] = [OptionSpec(flags=["-h", "--help"], description="Show help message and exit")]
        existing: Set[str] = {"-h", "--help"}
        for opt in cmd.options:
            opts.append(opt)
            existing.update(opt.flags)
        for g_opt in self.schema.global_options:
            if is_movable_global_option(g_opt) and not any(f in existing for f in g_opt.flags):
                opts.append(g_opt)
                existing.update(g_opt.flags)
        return opts

    def _emit_mutex_cases(self, visible_commands: Dict[str, CommandSpec], indent: str) -> List[str]:
        lines: List[str] = []
        for cmd_name, cmd in visible_commands.items():
            for opt in cmd.options:
                if opt.mutex_group:
                    for flag in opt.flags:
                        lines.append(f'{indent}"{cmd_name}:{flag}") seen_mutex="${{seen_mutex}}{opt.mutex_group} " ;;')
        return lines

    def _emit_command_flag_completion(self, cmd: CommandSpec) -> List[str]:
        cli = self.schema.cli_name
        all_opts = self._get_command_options_with_globals(cmd)
        plain_flags: List[str] = []
        mutex_groups: Dict[str, List[str]] = {}
        for opt in all_opts:
            if opt.mutex_group:
                mutex_groups.setdefault(opt.mutex_group, []).extend(opt.flags)
            else:
                plain_flags.extend(opt.flags)
        lines: List[str] = [f'                _{cli}_add_words "$cur" {" ".join(plain_flags)}']
        for group_name, group_flags in mutex_groups.items():
            lines.append(
                f'                [[ "$seen_mutex" != *" {group_name} "* ]] && '
                f'_{cli}_add_words "$cur" {" ".join(group_flags)}'
            )
        return lines

    def _generate_command_positionals(self, cmd: CommandSpec) -> str:
        if not cmd.positionals:
            return "            return 0"

        lines: List[str] = ['            case "$pos_count" in']
        for idx, pos in enumerate(cmd.positionals):
            lines.append(f"                {idx})")
            lines.append(self._get_completion_for_source_type(pos))
            lines.append("                    return 0")
            lines.append("                    ;;")

        last_pos = cmd.positionals[-1]
        if last_pos.repeatable or last_pos.nargs in ("*", "+"):
            lines.append("                *)")
            lines.append(self._get_completion_for_source_type(last_pos))
            lines.append("                    return 0")
            lines.append("                    ;;")
        else:
            lines.append("                *)")
            lines.append("                    return 0")
            lines.append("                    ;;")

        lines.append("            esac")
        return "\n".join(lines)

    def _get_completion_for_source_type(self, pos: PositionalSpec) -> str:
        cli = self.schema.cli_name
        if pos.source_type == SourceType.DYNAMIC_PACKAGES:
            tier = pos.package_tier or "source"
            extras = " ".join(f'"{c.value}"' for c in pos.extra_choices)
            extra_args = f" {extras}" if extras else ""
            return (
                f'                    _{cli}_filter_stdin "$cur" '
                f'< <(_{cli}_packages "$drift_dir" "{tier}" "$from_tier"{extra_args})'
            )
        if pos.source_type == SourceType.DYNAMIC_HOOKS:
            return (
                f'                    _{cli}_filter_stdin "$cur" '
                f'< <(_{cli}_hooks "$drift_dir" "$first_pos" "$from_tier")'
            )
        if pos.source_type == SourceType.FIXED_CHOICES and pos.choices:
            vals = " ".join(c.value for c in pos.choices)
            return f'                    _{cli}_add_words "$cur" {vals}'
        if pos.source_type == SourceType.FILES:
            return f'                    _{cli}_complete_files "$cur"'
        if pos.source_type == SourceType.DIRECTORIES:
            return f'                    _{cli}_complete_dirs "$cur"'
        return "                    COMPREPLY=()"
