"""TOML parsing, serialization, and table merging utilities for Drift.

===============================================================================
Fallback Parser Specification Boundaries & Unsupported Features
===============================================================================

For older Python versions (< 3.11) where standard library `tomllib` is absent,
`_parse_toml_fallback` implements a lightweight, self-contained subset tailored
strictly to Drift's configuration files (`drift_workspace.toml`, `drift_package.toml`).

Supported TOML Features:
    - Tables (`[table]`) and dotted table headers (`[parent.child]`).
    - Array of tables (`[[array.of.tables]]`) including nested subtables (`[arr.subtab]`).
    - Multiline strings: triple-quoted basic strings (\"\"\"...\"\"\") with line continuation
      and escape decoding, and triple-quoted literal strings ('''...''') with verbatim content.
    - Scalars: double-quoted strings (with single-pass TOML v1.0 escape decoding: \\n, \\t,
      \\r, \\b, \\f, \\", \\\\, \\uXXXX, \\UXXXXXXXX), single-quoted literal strings (verbatim),
      integers, floats, booleans (true/false).
    - Arrays: single-line, multiline, nested arrays, trailing commas, and inline comments.
    - Inline tables: single and nested inline tables ({ a = { b = 1 } }), arrays of inline tables.

Explicit Specification Boundaries & Unsupported Features:
    - RFC 3339 Datetimes/Timestamps: parsed as unquoted strings.
    - Alternate number bases (hex 0x, octal 0o, binary 0b), scientific notation (1e5),
      and numeric underscores (1_000_000).
    - Special float literals (inf, -inf, nan).
    - Left-hand side dotted assignment keys (a.b = 1 within a table stores "a.b" flatly
      rather than creating a nested dictionary; section headers [a.b] work normally).
    - Duplicate key collision guarding (later definitions overwrite earlier keys rather than raising errors).
    - Lenient Array-of-Tables Mutation: Unlike Python 3.11+ stdlib `tomllib` (which strictly
      enforces TOML v1.0.0 namespace immutability and raises `TOMLDecodeError` if an inline array
      is subsequently extended with `[[...]]`), `_parse_toml_fallback` permissively allows
      appending array-of-tables dictionaries to existing lists. Drift configuration files and tests
      should avoid relying on this mixed syntax to ensure cross-version TOML standard compatibility.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    Parsing:
        parse_toml(content)
          - Python >= 3.11 -> tomllib.loads(content)
          - Python < 3.11  -> _parse_toml_fallback(content)
                                -> _strip_line_comment(raw_line, _ParserState)
                                -> _apply_logical_line(logical_line, root, cursor)
                                     * [[...]] / [...] -> _split_dotted_table_keys()
                                                          -> _navigate_toml_table(data, keys, is_array_entry)
                                     * key = val       -> _find_unquoted() + _unquote_simple_key()
                                                          -> parse_toml_value()
        format_toml_parse_error(err, source_path, is_rendered_template)
          -> actionable syntax diagnostic with Windows backslash-escape hint

    Merging & Serialization:
        merge_toml(dict_a, dict_b) -> recursive dict merge without mutating inputs
        dump_toml(data)
          -> partitions scalars vs sections via _is_section_value() (_is_array_of_tables)
          -> emits top-level scalars via _format_toml_kv_pair() (format_toml_key_segment, _format_toml_value)
          -> emits tables & arrays-of-tables recursively via _dump_section_entry() <-> _dump_table()

Layers (ordered bottom-up by dependency):
    Layer 1: Lexical State & Delimiter Tracking Primitives
        - _ParserState (Dataclass; also reused by `toml_edit.py`):
            * Tracks quote states (`in_double_quote`, `in_single_quote`,
              `in_triple_double`, `in_triple_single`) and nesting depths
              (`open_brackets`, `open_braces`)
            * Properties: `is_clean`, `in_multiline`, `in_string`, `in_brackets`
            * Methods: `consume_quotes(text, i)`, `track_bracket(char, context_str)`

    Layer 2: Decomposed Value Parsing, Fallback Ingestion & Serialization Pipelines
        - Cross-Module Lexical & Key Helpers (shared with `toml_edit.py`):
            * _find_unquoted(raw, targets, start) -> int:
              Finds first char in targets outside quoted strings, or -1
            * _decode_toml_escape(match, *, allow_line_continuation=False) -> str:
              Decodes one TOML basic-string escape token (including \\uXXXX / \\UXXXXXXXX / line continuations)
            * _unescape_string(inner, *, allow_line_continuation=False) -> str:
              Single-pass left-to-right decoder for double-quoted TOML string escapes
            * _unquote_simple_key(key) -> str:
              Strips outer basic/literal quotes from a key (decoding basic escapes)
            * _split_dotted_table_keys(raw) -> List[str]:
              Splits dotted table header names on unquoted dots and unquotes each segment
        - Value Tokenizer & Scalar Parser:
            * split_array_elements(array_str) -> List[str]:
              Splits comma-separated elements respecting quotes, brackets, and braces
            * _parse_inline_table(val_str) -> dict:
              Parses `{ key = "val", ... }` into a Python dict
            * _parse_multiline_basic_string(val_str) -> str:
              Parses `\"\"\"...\"\"\"` with newline trimming, line continuations, and escapes
            * _parse_multiline_literal_string(val_str) -> str:
              Parses `'''...'''` with newline trimming and verbatim content
            * _parse_scalar_value(val_str) -> Any:
              Coerces booleans, integers, floats, and unquoted fallback strings
            * parse_toml_value(val_str) -> Any:
              Dispatches arrays, inline tables, multiline/single-line strings, and scalars
        - Fallback Document Parser:
            * _navigate_toml_table(data, keys, is_array_entry) -> dict:
              Traverses or instantiates nested tables / arrays of tables along dotted keys
            * _strip_line_comment(raw_line, state) -> str:
              Strips `#` comments outside strings while updating `_ParserState` (reused by `toml_edit.py`)
            * _apply_logical_line(logical_line, root, cursor) -> Optional[dict]:
              Dispatches `[[...]]`, `[...]`, and `key = val` logical lines
            * _parse_toml_fallback(content) -> dict:
              Line-accumulating fallback parser for Python < 3.11
        - Document Serializer Helpers:
            * escape_toml_string(val) -> str:
              Escapes backslashes, quotes, and control chars (reused by `toml_edit.py` & `state_registry.py`)
            * format_toml_key_segment(key) -> str:
              Emits bare `[A-Za-z0-9_-]+` segments verbatim and quotes special keys (reused by `state_registry.py`)
            * _is_array_of_tables(val) -> bool:
              True when val is a non-empty list/tuple of dicts
            * _is_section_value(val) -> bool:
              True when val should serialize as `[table]` or `[[array_of_tables]]`
            * _format_toml_kv_pair(key, val) -> Optional[str]:
              Formats `key = val` (returning None when val is None)
            * _format_toml_value(val) -> Optional[str]:
              Formats scalars, inline dicts, lists/tuples, and strings
            * _dump_section_entry(parent_prefix, key, val) -> List[str]:
              Emits a nested table or array-of-tables block under parent_prefix
            * _dump_table(table_name, table_dict, is_array_entry) -> List[str]:
              Recursively formats section tables and nested subtables

    Layer 3: Public Ingestion, Diagnostics, Merge & Serialization Boundaries
        - format_toml_parse_error(err, source_path=None, *, is_rendered_template=False) -> str:
          Formats actionable TOML syntax diagnostics with Windows backslash-escape hints
        - parse_toml(content) -> dict:
          Dispatches to stdlib `tomllib.loads` on Python >= 3.11 or `_parse_toml_fallback`
        - merge_toml(dict_a, dict_b) -> dict:
          Deep recursive dictionary merge for layered configuration tables
        - dump_toml(data) -> str:
          Serializes top-level scalars followed by nested tables and arrays of tables
===============================================================================
"""

from dataclasses import dataclass
from itertools import chain, starmap
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, List, Mapping, Match, Optional

from .func_utils import branch, choose, star_partition, when_not_none
from .path_utils import as_posix

try:
    import tomllib  # type: ignore[import-not-found, unused-ignore] # pyright: ignore[reportMissingImports]
    HAS_TOMLLIB = True
except ImportError:
    tomllib = None  # type: ignore[assignment]
    HAS_TOMLLIB = False


# =============================================================================
# Layer 1: Lexical State & Delimiter Tracking Primitives
# =============================================================================


@dataclass
class _ParserState:
    """Tracks parser quoting and bracket/brace nesting depth during tokenization.

    Maintains single-pass tokenizer state across characters and multiline buffers,
    ensuring that commas, comments, and delimiters inside quoted strings or nested
    brackets/braces are handled accurately.
    """
    in_double_quote: bool = False
    in_single_quote: bool = False
    in_triple_double: bool = False
    in_triple_single: bool = False
    open_brackets: int = 0
    open_braces: int = 0

    @property
    def is_clean(self) -> bool:
        """Returns True if no quotes, brackets, or braces are currently open."""
        return (
            not self.in_string
            and self.open_brackets == 0
            and self.open_braces == 0
        )

    @property
    def in_multiline(self) -> bool:
        """Returns True if currently inside a multiline string (triple double or single quotes)."""
        return self.in_triple_double or self.in_triple_single

    @property
    def in_string(self) -> bool:
        """Returns True if currently inside either a single or multiline quoted string."""
        return (
            self.in_double_quote
            or self.in_single_quote
            or self.in_triple_double
            or self.in_triple_single
        )

    @property
    def in_brackets(self) -> bool:
        """Returns True if currently inside brackets or braces."""
        return self.open_brackets != 0 or self.open_braces != 0

    def consume_quotes(self, text: str, i: int) -> Optional[int]:
        """Checks for and toggles single, double, or triple quote state at index i.

        Returns:
            Number of characters consumed (1 for ' or ", 3 for ''' or \"\"\"),
            or None if text[i] is not a valid quote delimiter.
        """
        # 1. Triple double quotes: """
        if not self.in_single_quote and not self.in_triple_single and text[i:i + 3] == '"""':
            self.in_triple_double = not self.in_triple_double
            return 3

        # 2. Triple single quotes: '''
        if not self.in_double_quote and not self.in_triple_double and text[i:i + 3] == "'''":
            self.in_triple_single = not self.in_triple_single
            return 3

        # 3. Single double quote: "
        if not self.in_triple_double and not self.in_triple_single and not self.in_single_quote:
            if text[i] == '"':
                self.in_double_quote = not self.in_double_quote
                return 1

        # 4. Single single quote: '
        if not self.in_triple_double and not self.in_triple_single and not self.in_double_quote:
            if text[i] == "'":
                self.in_single_quote = not self.in_single_quote
                return 1

        return None

    def track_bracket(self, char: str, context_str: str = "") -> bool:
        """Tracks nesting level for '[' / ']' and '{' / '}'.

        Returns:
            True if `char` was a recognized bracket/brace delimiter; False otherwise.

        Raises:
            ValueError: If an unmatched closing bracket ']' or brace '}' is encountered.
        """
        if char == '[':
            self.open_brackets += 1
            return True
        elif char == ']':
            if self.open_brackets == 0:
                ctx = f" in: {context_str}" if context_str else ""
                raise ValueError(f"Toml format error, unmatched closing bracket ']'{ctx}")
            self.open_brackets -= 1
            return True
        elif char == '{':
            self.open_braces += 1
            return True
        elif char == '}':
            if self.open_braces == 0:
                ctx = f" in: {context_str}" if context_str else ""
                raise ValueError(f"Toml format error, unmatched closing brace '}}'{ctx}")
            self.open_braces -= 1
            return True
        return False


# =============================================================================
# Layer 2: Decomposed Value Parsing Pipeline
# =============================================================================


def split_array_elements(array_str: str) -> List[str]:
    """Splits a TOML array or inline table string by commas, respecting quotes, brackets, and braces.

    Iterates through the raw content string and accumulates character tokens into elements.
    Commas encountered inside quoted strings or nested brackets/braces are treated as literal
    characters rather than element separators.

    Args:
        array_str: Inner content of an array `[...]` or inline table `{...}`.

    Returns:
        List of unparsed element substring tokens with outer whitespace trimmed.

    Raises:
        ValueError: If there are unclosed quotes, brackets, or braces, or unmatched closing delimiters.
    """
    elements: List[str] = []
    pending_element: List[str] = []
    state = _ParserState()
    escaped = False
    i = 0
    n = len(array_str)

    def _submit_pending() -> None:
        """Appends the accumulated pending characters to elements if non-empty, then resets."""
        nonlocal pending_element
        elem = "".join(pending_element).strip()
        pending_element = []
        if elem:
            elements.append(elem)

    while i < n:
        char = array_str[i]

        # Handle backslash escapes within double or triple-double quoted strings
        if escaped:
            pending_element.append(char)
            escaped = False
            i += 1
            continue

        if char == "\\" and (state.in_double_quote or state.in_triple_double):
            pending_element.append(char)
            escaped = True
            i += 1
            continue

        # 1. Quote delimiters (single, double, or triple)
        consumed = state.consume_quotes(array_str, i)
        if consumed is not None:
            pending_element.append(array_str[i:i + consumed])
            i += consumed
            continue

        # 2. Inside strings: preserve all characters literally
        if state.in_string:
            pending_element.append(char)
            i += 1
            continue

        # 3. Nested brackets and braces: preserve commas inside sub-structures
        if state.track_bracket(char, array_str) or state.in_brackets:
            pending_element.append(char)
            i += 1
            continue

        # 4. Non-comma scalars: accumulate normal characters
        if char != ',':
            pending_element.append(char)
            i += 1
            continue

        # 5. Top-level comma delimiter: split current element
        _submit_pending()
        i += 1

    # Flush any remaining token after the last comma
    _submit_pending()

    if not state.is_clean:
        raise ValueError(f"Toml format error, unclosed brackets, braces, or quotes in: {array_str}")

    return elements


def _parse_inline_table(val_str: str) -> dict:
    """Parses a TOML inline table string like `{ a = 1, b = "val" }` into a Python dictionary.

    Splits key-value assignments using `split_array_elements` to safely handle commas inside
    nested strings, arrays, or sub-inline tables.

    Args:
        val_str: Raw inline table string enclosed in curly braces `{...}`.

    Returns:
        Dictionary mapping parsed keys to their recursively parsed values.
    """
    content = val_str[1:-1].strip()
    if not content:
        return {}

    elements = split_array_elements(content)
    table: dict = {}
    for elem in elements:
        eq = _find_unquoted(elem, "=")
        if eq > 0:
            key = _unquote_simple_key(elem[:eq].strip())
            table[key] = parse_toml_value(elem[eq + 1:].strip())
    return table


def _find_unquoted(raw: str, targets: str, start: int = 0) -> int:
    """Returns the index of the first char in `targets` outside quoted strings, or -1."""
    state = _ParserState()
    escaped = False
    i = start
    n = len(raw)
    while i < n:
        char = raw[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if char == "\\" and (state.in_double_quote or state.in_triple_double):
            escaped = True
            i += 1
            continue
        consumed = state.consume_quotes(raw, i)
        if consumed is not None:
            i += consumed
            continue
        if not state.in_string and char in targets:
            return i
        i += 1
    return -1


def _unquote_simple_key(key: str) -> str:
    """Strips quotes from a basic (\"...\") or literal ('...') quoted key, decoding basic escapes."""
    if len(key) >= 2 and key[0] == key[-1] == '"':
        return _unescape_string(key[1:-1])
    if len(key) >= 2 and key[0] == key[-1] == "'":
        return key[1:-1]
    return key


_TOML_BASIC_ESCAPES: Mapping[str, str] = MappingProxyType({
    '"': '"',
    "\\": "\\",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
})
_TOML_BASIC_ESCAPE_RE = re.compile(
    r'\\(["\\bfnrt]|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|.|\Z)'
)
_TOML_MULTILINE_ESCAPE_RE = re.compile(
    r'\\([ \t]*\r?\n[ \t\r\n]*|["\\bfnrt]|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|.|\Z)'
)


def _decode_toml_escape(match: Match[str], *, allow_line_continuation: bool = False) -> str:
    """Decodes a single matched TOML basic-string escape sequence in one left-to-right pass."""
    token = match.group(1)
    if not token:
        raise ValueError("Unescaped '\\' at end of TOML string.")
    if allow_line_continuation and ("\n" in token or "\r" in token):
        return ""
    if token in _TOML_BASIC_ESCAPES:
        return _TOML_BASIC_ESCAPES[token]
    if token.startswith(("u", "U")) and len(token) in (5, 9):
        code_point = int(token[1:], 16)
        if code_point > 0x10FFFF or 0xD800 <= code_point <= 0xDFFF:
            raise ValueError(f"Escaped character '\\{token}' is not a Unicode scalar value.")
        return chr(code_point)
    raise ValueError(f"Illegal character '\\' in TOML escape sequence '\\{token}'.")


def _unescape_string(inner: str, *, allow_line_continuation: bool = False) -> str:
    """Unescapes double-quoted TOML string escape sequences in a single left-to-right pass.

    Supports standard TOML v1.0 escapes (\\b, \\t, \\n, \\f, \\r, \\", \\\\, \\uXXXX, \\UXXXXXXXX)
    and optional multiline line-ending backslash continuations without corrupting escaped
    backslashes followed by escape letters (e.g. Windows paths like `C:\\\\Users\\\\runneradmin\\\\tmp`).

    Args:
        inner: String content stripped of outer quotation marks.
        allow_line_continuation: When True, strips line-ending backslashes (`\\` + optional
            horizontal whitespace + newline + following whitespace) per TOML multiline basic strings.

    Returns:
        Unescaped Python string.

    Raises:
        ValueError: On unrecognized escape sequences or invalid Unicode scalar values.
    """
    pattern = choose(allow_line_continuation, _TOML_MULTILINE_ESCAPE_RE, _TOML_BASIC_ESCAPE_RE)
    return pattern.sub(
        lambda m: _decode_toml_escape(m, allow_line_continuation=allow_line_continuation),
        inner,
    )


def _parse_multiline_basic_string(val_str: str) -> str:
    """Parses a multiline basic TOML string (\"\"\"...\"\"\").

    Trims an immediate first newline per TOML specification, resolves line-continuation
    backslashes (`\\` followed by newline and optional whitespace), and decodes escapes
    in a single left-to-right pass.

    Args:
        val_str: Raw multiline string token starting and ending with `\"\"\"`.

    Returns:
        Parsed Python string.
    """
    inner = val_str[3:-3]
    if inner.startswith('\r\n'):
        inner = inner[2:]
    elif inner.startswith('\n'):
        inner = inner[1:]

    return _unescape_string(inner, allow_line_continuation=True)


def _parse_multiline_literal_string(val_str: str) -> str:
    """Parses a multiline literal TOML string ('''...''').

    Trims an immediate first newline per TOML specification, preserving all other
    characters verbatim without escape sequence evaluation.

    Args:
        val_str: Raw multiline string token starting and ending with `'''`.

    Returns:
        Parsed verbatim Python string.
    """
    inner = val_str[3:-3]
    if inner.startswith('\r\n'):
        inner = inner[2:]
    elif inner.startswith('\n'):
        inner = inner[1:]
    return inner


def _parse_scalar_value(val_str: str) -> Any:
    """Parses booleans, integers, floats, and unquoted fallback strings.

    Args:
        val_str: Raw scalar string token.

    Returns:
        Coerced Python bool, int, float, or original unquoted string.
    """
    val_lower = val_str.lower()
    if val_lower == "true":
        return True
    if val_lower == "false":
        return False

    # Integer match (e.g. 42, -12, +5)
    if re.match(r'^[-+]?\d+$', val_str):
        try:
            return int(val_str)
        except ValueError:
            pass

    # Float match (e.g. 3.14, -0.5, +2.0)
    if re.match(r'^[-+]?\d+\.\d+$', val_str):
        try:
            return float(val_str)
        except ValueError:
            pass

    # Fallback to unquoted string representation
    return val_str


def parse_toml_value(val_str: str) -> Any:
    """Parses a raw TOML value string into its appropriate Python type.

    Evaluates values across data type boundaries:
    1. Arrays (`[...]`) -> recursive list parsing
    2. Inline tables (`{...}`) -> recursive dictionary parsing
    3. Multiline basic strings (`\"\"\"...\"\"\"`) -> newline trimmed, line continuation, unescaped
    4. Multiline literal strings (`'''...'''`) -> newline trimmed, literal content
    5. Double-quoted strings (`"..."`) -> unescaped string
    6. Single-quoted literal strings (`'...'`) -> literal string
    7. Scalars (booleans, integers, floats, unquoted strings)

    Args:
        val_str: Raw TOML value representation.

    Returns:
        Parsed Python object (list, dict, str, int, float, or bool).
    """
    val_str = val_str.strip()
    if not val_str:
        return ""

    # 1. Array
    if val_str.startswith('[') and val_str.endswith(']'):
        content = val_str[1:-1].strip()
        if not content:
            return []
        elements = split_array_elements(content)
        return [parse_toml_value(elem) for elem in elements]

    # 2. Inline table
    if val_str.startswith('{') and val_str.endswith('}'):
        return _parse_inline_table(val_str)

    # 3. Multiline basic string: """..."""
    if val_str.startswith('"""') and val_str.endswith('"""') and len(val_str) >= 6:
        return _parse_multiline_basic_string(val_str)

    # 4. Multiline literal string: '''...'''
    if val_str.startswith("'''") and val_str.endswith("'''") and len(val_str) >= 6:
        return _parse_multiline_literal_string(val_str)

    # 5. Double-quoted string
    if len(val_str) >= 2 and val_str.startswith('"') and val_str.endswith('"'):
        return _unescape_string(val_str[1:-1])

    # 6. Single-quoted literal string (TOML v1.0: verbatim, zero escape processing)
    if len(val_str) >= 2 and val_str.startswith("'") and val_str.endswith("'"):
        return val_str[1:-1]

    # 7. Scalars (bool, int, float, fallback string)
    return _parse_scalar_value(val_str)


# =============================================================================
# Layer 2: Decomposed Fallback Document Ingestion Pipeline
# =============================================================================


def _navigate_toml_table(data: dict, keys: List[str], is_array_entry: bool = False) -> dict:
    """Navigates to or creates a TOML table dictionary from a dot-path of keys.

    Handles standard nested tables (e.g., `[packages.enable]`), array of tables
    (e.g., `[[package.dependencies]]`), and subtables within arrays (e.g., `[arr.subtab]`).

    Args:
        data: The root dictionary being populated.
        keys: List of dotted key segments (e.g. `['package', 'dependencies']`).
        is_array_entry: If True, indicates an array-of-tables header `[[...]]`.

    Returns:
        The target dictionary for subsequent key-value assignments.
    """
    current = data

    # Traverse intermediate table path segments
    for k in keys[:-1]:
        # If intermediate key points to an array of tables, navigate into its most recent entry
        if k in current and isinstance(current[k], list) and current[k] and isinstance(current[k][-1], dict):
            current = current[k][-1]
        elif k not in current or not isinstance(current[k], dict):
            current[k] = {}
            current = current[k]
        else:
            current = current[k]

    leaf = keys[-1]

    # Array of tables (`[[table]]`): append a new table entry and return it
    if is_array_entry:
        if leaf not in current or not isinstance(current[leaf], list):
            current[leaf] = []
        new_table: dict = {}
        current[leaf].append(new_table)
        return new_table

    # Standard table (`[table]`): navigate into active table or create a new one
    if leaf in current and isinstance(current[leaf], list) and current[leaf] and isinstance(current[leaf][-1], dict):
        return current[leaf][-1]
    elif leaf not in current or not isinstance(current[leaf], dict):
        current[leaf] = {}
        return current[leaf]
    else:
        return current[leaf]


def _strip_line_comment(raw_line: str, state: _ParserState) -> str:
    """Strips comments from a TOML line outside quoted strings while updating nesting state.

    Iterates through characters in `raw_line`, respecting backslash escapes within double
    and triple-double quotes and tracking quote toggles. If an unquoted `#` is reached,
    character collection terminates immediately. Non-string bracket delimiters update the parser state.

    Args:
        raw_line: A single raw line from the TOML document.
        state: Shared `_ParserState` instance tracking multi-line delimiters.

    Returns:
        Line content with comments stripped. Preserves indentation and newlines if inside
        a multiline string.
    """
    clean_chars: List[str] = []
    escaped = False
    i = 0
    n = len(raw_line)

    while i < n:
        char = raw_line[i]

        # Handle backslash escapes inside double-quoted or triple-double-quoted strings
        if escaped:
            clean_chars.append(char)
            escaped = False
            i += 1
            continue

        if char == "\\" and (state.in_double_quote or state.in_triple_double):
            clean_chars.append(char)
            escaped = True
            i += 1
            continue

        # Quote delimiters (single, double, or triple)
        consumed = state.consume_quotes(raw_line, i)
        if consumed is not None:
            clean_chars.append(raw_line[i:i + consumed])
            i += consumed
            continue

        # Inside strings: preserve all characters literally (including '#' and quotes)
        if state.in_string:
            clean_chars.append(char)
            i += 1
            continue

        # Comment delimiter outside strings: stop processing this line
        if char == '#':
            break

        # Delimiter brackets/braces update state and append
        state.track_bracket(char, raw_line)
        clean_chars.append(char)
        i += 1

    result = "".join(clean_chars)
    # Retain indentation and trailing spaces when inside multiline strings
    return result if state.in_multiline else result.strip()


def _split_dotted_table_keys(raw: str) -> List[str]:
    """Splits a TOML dotted key or table header name on unquoted dots and unquotes each segment."""
    segments: List[str] = []
    rest = raw
    while True:
        idx = _find_unquoted(rest, ".")
        if idx < 0:
            segments.append(_unquote_simple_key(rest.strip()))
            return segments
        segments.append(_unquote_simple_key(rest[:idx].strip()))
        rest = rest[idx + 1:]


def _apply_logical_line(
    logical_line: str,
    root: dict,
    cursor: Optional[dict],
) -> Optional[dict]:
    """Applies a complete logical TOML line (table header or key-value pair) to root.

    Args:
        logical_line: A fully assembled logical line (comments stripped, multi-line joined).
        root: The root document dictionary.
        cursor: The active dictionary table context for assignments, or None for top-level.

    Returns:
        The updated active table dictionary for subsequent assignments.
    """
    # 1. Array of tables header: `[[name]]`
    if logical_line.startswith('[[') and logical_line.endswith(']]'):
        table_name = logical_line[2:-2].strip()
        keys = _split_dotted_table_keys(table_name)
        return _navigate_toml_table(root, keys, is_array_entry=True)

    # 2. Standard table header: `[name]`
    if logical_line.startswith('[') and logical_line.endswith(']'):
        table_name = logical_line[1:-1].strip()
        keys = _split_dotted_table_keys(table_name)
        return _navigate_toml_table(root, keys, is_array_entry=False)

    # 3. Key-value assignment: `key = val`
    eq = _find_unquoted(logical_line, "=")
    if eq > 0:
        key = _unquote_simple_key(logical_line[:eq].strip())
        val = parse_toml_value(logical_line[eq + 1:].strip())
        target = root if cursor is None else cursor
        target[key] = val
        return cursor

    return cursor


def _parse_toml_fallback(content: str) -> dict:
    """Hand-rolled lightweight TOML parser for older Python versions (< 3.11).

    Parses single and multi-line TOML expressions, section headers (`[table]`),
    and array-of-tables (`[[arr]]`). See the module header for full supported
    features and explicit specification boundaries.

    Note on stdlib `tomllib` divergence:
        Unlike Python 3.11+ `tomllib.loads` (which strictly raises `TOMLDecodeError`
        if an inline array is extended via `[[...]]`), this fallback parser permissively
        permits appending array-of-tables elements to an existing list. Standard Drift
        configurations and tests must avoid this mixed syntax to ensure cross-version compatibility.

    Args:
        content: Raw TOML document string.

    Returns:
        Parsed configuration dictionary.

    Raises:
        ValueError: If unclosed brackets, braces, or quotes remain at end of content.
    """
    root: dict = {}
    state = _ParserState()
    buffer: List[str] = []
    cursor: Optional[dict] = None

    for raw_line in content.splitlines():
        line_clean = _strip_line_comment(raw_line, state)

        # Skip empty lines outside multiline strings when buffer is empty
        if not line_clean and not buffer and not state.in_multiline:
            continue

        buffer.append(line_clean)

        # Wait until all multiline brackets/braces/quotes are closed before executing line
        if not state.is_clean:
            continue

        # Join line buffer into a single logical line and apply it
        logical_line = "\n".join(buffer).strip()
        buffer = []
        if not logical_line:
            continue

        cursor = _apply_logical_line(logical_line, root, cursor)

    # Invariant: file must not terminate with unclosed delimiters
    if not state.is_clean:
        raise ValueError("Toml format error, unclosed brackets or quotes.")

    return root


# =============================================================================
# Layer 3: Public Ingestion & Serialization Boundaries
# =============================================================================


_TOML_ESCAPE_ERR_RE = re.compile(
    r"invalid hex value|unescaped '\\'|illegal character '\\'|unicode scalar value",
    re.IGNORECASE,
)


def format_toml_parse_error(
    err: Exception,
    source_path: Optional[Path] = None,
    *,
    is_rendered_template: bool = False,
) -> str:
    """Formats a TOML parse failure with file provenance and Windows backslash-escape guidance."""
    source_label = branch(
        source_path is None,
        lambda: "TOML",
        is_rendered_template,
        lambda: f"rendered TOML from template '{as_posix(source_path)}'",  # type: ignore[arg-type]
        lambda: f"TOML in '{as_posix(source_path)}'",  # type: ignore[arg-type]
    )
    base_msg = f"Failed to parse {source_label}: {err}"
    if not _TOML_ESCAPE_ERR_RE.search(str(err)):
        return base_msg

    hint = choose(
        is_rendered_template,
        (
            "Hint: Double-quoted TOML strings (\"...\") treat backslashes (such as Windows paths like "
            "'C:\\Users\\test_user') as escape sequences (for example, '\\U' begins a Unicode hex escape). "
            "Use single-quoted TOML literal strings ('...'), forward slashes ('/'), '~/' paths, "
            "or move '${VAR}' interpolation into a static '.toml' file instead of a rendered template."
        ),
        (
            "Hint: Double-quoted TOML strings (\"...\") treat backslashes (such as Windows paths like "
            "'C:\\Users\\test_user') as escape sequences (for example, '\\U' begins a Unicode hex escape). "
            "Use forward slashes ('/'), double backslashes ('\\\\'), or single-quoted TOML literal strings ('...')."
        ),
    )
    return f"{base_msg}\n{hint}"


def parse_toml(content: str) -> dict:
    """Parses a TOML string into a dictionary.

    Uses native `tomllib` on Python 3.11+, and falls back to a custom
    fallback parser on older Python versions (< 3.11).

    Note:
        Standard library `tomllib` (Python 3.11+) strictly enforces namespace immutability
        and rejects extending inline arrays with array-of-tables syntax (`[[...]]`), whereas
        the fallback parser is lenient. TOML configuration files must avoid mixing these
        syntaxes to guarantee parser parity across all Python versions.

    Args:
        content: The raw TOML string to parse.

    Returns:
        Parsed configuration dictionary.
    """
    if HAS_TOMLLIB and tomllib is not None:
        return tomllib.loads(content)
    return _parse_toml_fallback(content)


def merge_toml(dict_a: dict, dict_b: dict) -> dict:
    """Recursively merges dictionary dict_b into dict_a, returning a new dictionary.

    Keys present only in `dict_a` or only in `dict_b` are preserved. When both dictionaries
    contain the same key, nested dictionaries are merged recursively; all other values in
    `dict_b` overwrite those in `dict_a`.

    Args:
        dict_a: Base dictionary.
        dict_b: Overriding dictionary.

    Returns:
        A new merged dictionary without mutating the inputs.
    """
    result = {}
    for key, value in dict_a.items():
        if key in dict_b:
            if isinstance(value, dict) and isinstance(dict_b[key], dict):
                result[key] = merge_toml(value, dict_b[key])
            else:
                result[key] = dict_b[key]
        else:
            result[key] = value

    for key, value in dict_b.items():
        if key not in result:
            result[key] = value

    return result


_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def escape_toml_string(val: Any) -> str:
    """Escapes special characters in TOML string literals (including newlines and control characters)."""
    raw = as_posix(val)
    return (
        raw
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\f", "\\f")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def format_toml_key_segment(key: str) -> str:
    """Formats a single TOML key or table path segment, quoting keys outside `[A-Za-z0-9_-]+`."""
    return branch(
        bool(_BARE_TOML_KEY_RE.match(key)),
        lambda: key,
        lambda: f'"{escape_toml_string(key)}"',
    )


def _is_array_of_tables(val: Any) -> bool:
    """Returns True when `val` is a non-empty list or tuple whose elements are all dicts."""
    return isinstance(val, (list, tuple)) and bool(val) and all(map(lambda item: isinstance(item, dict), val))


def _is_section_value(val: Any) -> bool:
    """Returns True when `val` should be emitted as a nested `[table]` or `[[array_of_tables]]` block."""
    return isinstance(val, dict) or _is_array_of_tables(val)


def _format_toml_kv_pair(key: Any, val: Any) -> Optional[str]:
    """Formats a `key = val` line (or inline-table entry), returning None when `val` is None."""
    return when_not_none(
        _format_toml_value(val),
        lambda fv: f"{format_toml_key_segment(str(key))} = {fv}",
    )


def _format_toml_value(val: Any) -> Optional[str]:
    """Formats a scalar Python value, list/tuple, or inline dict into a valid TOML value string representation."""
    if val is None:
        return None
    if isinstance(val, bool):
        return str(val).lower()
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, dict):
        inline_pairs = filter(None, starmap(_format_toml_kv_pair, val.items()))
        return "{ " + ", ".join(inline_pairs) + " }"
    if isinstance(val, (list, tuple)):
        formatted_items = filter(None, map(_format_toml_value, val))
        return f"[{', '.join(formatted_items)}]"
    return f'"{escape_toml_string(val)}"'


def _dump_section_entry(parent_prefix: str, key: str, val: Any) -> List[str]:
    """Formats a nested dict or array-of-dicts entry under `parent_prefix`."""
    seg = format_toml_key_segment(str(key))
    full_name = branch(bool(parent_prefix), lambda: f"{parent_prefix}.{seg}", lambda: seg)
    if isinstance(val, dict):
        return _dump_table(full_name, val, is_array_entry=False)
    return list(
        chain.from_iterable(
            map(lambda item: _dump_table(full_name, item, is_array_entry=True), val)
        )
    )


def _dump_table(table_name: str, table_dict: dict, is_array_entry: bool = False) -> List[str]:
    """Recursively formats a TOML table (or `[[array_of_tables]]` entry) and all nested subtables."""
    section_items, scalar_items = star_partition(
        lambda _k, v: _is_section_value(v),
        table_dict.items(),
    )
    scalar_lines = list(filter(None, starmap(_format_toml_kv_pair, scalar_items)))
    child_lines = list(
        chain.from_iterable(
            starmap(lambda k, v: _dump_section_entry(table_name, k, v), section_items)
        )
    )
    emit_header = is_array_entry or bool(scalar_lines) or not bool(child_lines)
    own_lines: List[str] = branch(
        emit_header,
        lambda: [
            branch(is_array_entry, lambda: f"[[{table_name}]]", lambda: f"[{table_name}]"),
            *scalar_lines,
        ],
        list,
    )
    sep: List[str] = branch(bool(own_lines) and bool(child_lines), lambda: [""], list)
    return [*own_lines, *sep, *child_lines]


def dump_toml(data: dict) -> str:
    """Serializes a dictionary of package/workspace settings back to TOML v1.0 format.

    Serializes any top-level scalar values first, followed by section tables (`[name]`),
    arbitrary-depth nested subtables (`[name.sub.leaf]`), and arrays of tables (`[[name.items]]`).

    Args:
        data: Dictionary to serialize.

    Returns:
        Formatted TOML document string with a trailing newline.
    """
    section_items, scalar_items = star_partition(
        lambda _k, v: _is_section_value(v),
        data.items(),
    )
    scalar_lines = list(filter(None, starmap(_format_toml_kv_pair, scalar_items)))
    section_blocks = list(
        filter(
            bool,
            starmap(lambda k, v: _dump_section_entry("", k, v), section_items),
        )
    )
    scalar_block = branch(bool(scalar_lines), lambda: ("\n".join(scalar_lines),), lambda: ())
    blocks: List[str] = [
        *scalar_block,
        *map("\n".join, section_blocks),
    ]
    return "\n\n".join(blocks) + "\n"
