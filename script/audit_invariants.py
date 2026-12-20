#!/usr/bin/env python3
"""AST-based architectural invariant gate, smell scanner, and Antigravity Stop hook for Drift.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    CLI / Antigravity Stop Hook (stdin JSON)
      -> collect_python_targets() / collect_text_targets()
      -> audit_repository()
           ├── Hard Invariant Gates (Severity.ERROR — blocks Stop hook / CI):
           │     ├── check_no_object_setattr (INV001)
           │     ├── check_three_state_path_centralization (INV002)
           │     ├── check_frozen_dataclass_purity (INV003)
           │     ├── check_subpackage_layer_dag (INV004)
           │     └── check_no_host_path_leak (INV005)
           └── Structural Smell & Annotation Radar (Severity.WARNING — feeds module-flow-audit):
                 ├── check_dummy_path_default_factory (SML001)
                 ├── check_overview_symbol_drift (SML002)
                 ├── check_first_error_short_circuit (SML003)
                 ├── scan_inline_annotations (SML004)
                 ├── check_validate_method_discipline (SML005)
                 ├── check_non_none_default_is_none (SML006)
                 └── check_cross_os_test_portability (SML007)
      -> format_human_report() / format_json_report() / handle_agy_stop_hook()

Layers (Bottom-Up):
    Layer 1 — Immutable Finding Models & AST Predicates (`AuditFinding`, `_is_frozen_dataclass`, ...)
    Layer 2 — Per-File Pure Checkers (`audit_python_file`, `audit_text_file`)
    Layer 3 — Repository Aggregation (`audit_repository`)
    Layer 4 — CLI & Antigravity `Stop` Hook Protocol (`handle_agy_stop_hook`, `main`)
===============================================================================
"""

from __future__ import annotations

import argparse
import ast
import getpass
import json
import re
import sys
import tokenize
from dataclasses import dataclass
from enum import Enum
from io import StringIO
from itertools import chain
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple


class Severity(str, Enum):
    """Severity level for architectural audit findings."""

    ERROR = "ERROR"
    WARNING = "WARNING"


@dataclass(frozen=True)
class AuditFinding:
    """Single immutable finding emitted by an invariant or smell checker."""

    rule_id: str
    rule_name: str
    severity: Severity
    rel_path: str
    line: int
    symbol: str
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "severity": self.severity.value,
            "path": self.rel_path,
            "line": self.line,
            "symbol": self.symbol,
            "message": self.message,
        }

    def format_line(self) -> str:
        loc = f"{self.rel_path}:{self.line}"
        sym = f" ({self.symbol})" if self.symbol else ""
        return f"[{self.severity.value}] {self.rule_id} ({self.rule_name}) {loc}{sym}: {self.message}"


# Allowed generic synthetic home placeholders in tests/docs.
ALLOWED_HOME_PLACEHOLDERS: FrozenSet[str] = frozenset(
    {
        "user",
        "test",
        "tester",
        "test_user",
        "testuser",
        "runner",
        "developer",
        "alice",
        "bob",
        "admin",
        "root",
        "example",
    }
)

# Forbidden upward import dependencies across src/drift/<subpackage>/ layers.
FORBIDDEN_SUBPACKAGE_IMPORTS: Mapping[str, FrozenSet[str]] = {
    "utils": frozenset({"models", "config", "hooks", "render", "adopt", "primitives", "cli"}),
    "core": frozenset({"models", "config", "hooks", "render", "adopt", "primitives", "cli"}),
    "models": frozenset({"render", "adopt", "primitives", "cli"}),
    "config": frozenset({"adopt", "primitives", "cli"}),
    "hooks": frozenset({"adopt", "primitives", "cli"}),
    "render": frozenset({"adopt", "primitives", "cli"}),
    "adopt": frozenset({"primitives", "cli"}),
    "primitives": frozenset({"cli"}),
}

PATH_UTILS_REL_POSIX = "src/drift/utils/path_utils.py"
HOME_PATH_RE = re.compile(r"/(?:home|Users)/([A-Za-z0-9_.-]+)")
ANNOTATION_RE = re.compile(r"#\s*(TODO|QUESTION|SMELL|FIXME)\b\s*:?\s*(.*)", re.IGNORECASE)
GENERIC_VALIDATE_DOC_RE = re.compile(
    r"^(?:Pure\s+(?:structural\s+|multi-error\s+|canonical\s+)*validation(?:\s+of\s+[^:]+)?|Validates?\s+[A-Za-z0-9_`\s]+\.?)$",
    re.IGNORECASE,
)
OVERVIEW_CALL_RE = re.compile(r"\b([a-z_][a-z0-9_]*)\(")
OVERVIEW_IGNORED_CALL_NAMES: FrozenSet[str] = frozenset(
    {
        "if",
        "for",
        "while",
        "with",
        "return",
        "raise",
        "print",
        "len",
        "str",
        "int",
        "bool",
        "dict",
        "list",
        "set",
        "tuple",
        "map",
        "filter",
        "zip",
        "starmap",
        "branch",
        "choose",
        "replace",
        "getattr",
        "isinstance",
        "open",
        "mkdir",
        "rmdir",
        "resolve",
        "exists",
        "is_file",
    }
)


# =====================================================================
# Layer 1: AST Helpers & Scope Resolution
# =====================================================================


def _call_func_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _is_frozen_dataclass(cls_node: ast.ClassDef) -> bool:
    def _matches(dec: ast.expr) -> bool:
        if not isinstance(dec, ast.Call):
            return False
        if _call_func_name(dec) != "dataclass":
            return False
        return any(
            kw.arg == "frozen" and isinstance(kw.value, ast.Constant) and kw.value.value is True
            for kw in dec.keywords
        )

    return any(map(_matches, cls_node.decorator_list))


def _annotation_mentions_exception(annotation: Optional[ast.expr]) -> bool:
    if annotation is None:
        return False
    text = ast.unparse(annotation) if hasattr(ast, "unparse") else ""
    return "Exception" in text or "BaseException" in text


def _build_symbol_spans(tree: ast.Module) -> Tuple[Tuple[int, int, str], ...]:
    """Builds (start_line, end_line, qualified_name) spans for symbol attribution."""
    spans: List[Tuple[int, int, str]] = []

    def _visit_body(body: Sequence[ast.stmt], prefix: str) -> None:
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                end_ln = getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno
                spans.append((stmt.lineno, end_ln, qual))
                _visit_body(stmt.body, qual)

    _visit_body(tree.body, "")
    return tuple(spans)


def _enclosing_symbol(spans: Sequence[Tuple[int, int, str]], line: int) -> str:
    matching = tuple(filter(lambda item: item[0] <= line <= item[1], spans))
    return matching[-1][2] if matching else ""


def _collect_type_checking_lines(tree: ast.Module) -> FrozenSet[int]:
    """Returns line numbers inside `if TYPE_CHECKING:` blocks (exempt from runtime layer import checks)."""
    lines: List[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            is_tc = (isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING") or (
                isinstance(node.test, ast.Attribute) and node.test.attr == "TYPE_CHECKING"
            )
            if is_tc:
                end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
                lines.extend(range(node.lineno, end_ln + 1))
    return frozenset(lines)


# =====================================================================
# Layer 2: Pure File Checkers
# =====================================================================


def _check_no_object_setattr(
    tree: ast.Module,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    def _is_object_setattr(node: ast.AST) -> Optional[AuditFinding]:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "object"
            and node.func.attr == "__setattr__"
        ):
            return AuditFinding(
                rule_id="INV001",
                rule_name="no-object-setattr",
                severity=Severity.ERROR,
                rel_path=rel_posix,
                line=node.lineno,
                symbol=_enclosing_symbol(spans, node.lineno),
                message=(
                    "Forbidden `object.__setattr__` in `src/drift/`; keep frozen dataclasses canonical "
                    "and normalize inputs in `@classmethod def create(...)` / `from_dict(...)`."
                ),
            )
        return None

    return tuple(filter(None, map(_is_object_setattr, ast.walk(tree))))


def _check_three_state_path_centralization(
    tree: ast.Module,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    if rel_posix == PATH_UTILS_REL_POSIX:
        return ()

    def _inspect(node: ast.AST) -> Optional[AuditFinding]:
        if isinstance(node, ast.Attribute) and node.attr in ("anchor", "is_absolute"):
            return AuditFinding(
                rule_id="INV002",
                rule_name="three-state-path-centralization",
                severity=Severity.ERROR,
                rel_path=rel_posix,
                line=node.lineno,
                symbol=_enclosing_symbol(spans, node.lineno),
                message=(
                    f"Direct `.{node.attr}` access outside `{PATH_UTILS_REL_POSIX}`; use "
                    "`check_is_relative_path`, `check_is_partially_anchored_path`, or `check_is_absolute_path`."
                ),
            )
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "isabs"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "path"
        ):
            return AuditFinding(
                rule_id="INV002",
                rule_name="three-state-path-centralization",
                severity=Severity.ERROR,
                rel_path=rel_posix,
                line=node.lineno,
                symbol=_enclosing_symbol(spans, node.lineno),
                message="Forbidden `os.path.isabs`; use `check_is_absolute_path` from `path_utils.py`.",
            )
        return None

    return tuple(filter(None, map(_inspect, ast.walk(tree))))


def _check_frozen_dataclass_purity(
    tree: ast.Module,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    findings: List[AuditFinding] = []
    frozen_classes = filter(
        lambda n: isinstance(n, ast.ClassDef) and _is_frozen_dataclass(n),
        ast.walk(tree),
    )
    for cls_node in frozen_classes:
        assert isinstance(cls_node, ast.ClassDef)
        for stmt in cls_node.body:
            if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init__":
                findings.append(
                    AuditFinding(
                        rule_id="INV003",
                        rule_name="frozen-dataclass-purity",
                        severity=Severity.ERROR,
                        rel_path=rel_posix,
                        line=stmt.lineno,
                        symbol=f"{cls_node.name}.__init__",
                        message=(
                            "Manual `def __init__` on `@dataclass(frozen=True)` is forbidden; "
                            "use `@classmethod def create(...)` for permissive normalization."
                        ),
                    )
                )
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.value, ast.Call):
                if _call_func_name(stmt.value) == "field":
                    field_name = stmt.target.id if isinstance(stmt.target, ast.Name) else "<field>"
                    for kw in stmt.value.keywords:
                        if kw.arg == "init" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                            findings.append(
                                AuditFinding(
                                    rule_id="INV003",
                                    rule_name="frozen-dataclass-purity",
                                    severity=Severity.ERROR,
                                    rel_path=rel_posix,
                                    line=stmt.lineno,
                                    symbol=f"{cls_node.name}.{field_name}",
                                    message=(
                                        "Forbidden `field(init=False)` on `@dataclass(frozen=True)`; "
                                        "use `@property`, `@cached_property`, or a pure method."
                                    ),
                                )
                            )
                        if (
                            kw.arg == "compare"
                            and isinstance(kw.value, ast.Constant)
                            and kw.value.value is False
                            and not _annotation_mentions_exception(stmt.annotation)
                        ):
                            findings.append(
                                AuditFinding(
                                    rule_id="INV003",
                                    rule_name="frozen-dataclass-purity",
                                    severity=Severity.ERROR,
                                    rel_path=rel_posix,
                                    line=stmt.lineno,
                                    symbol=f"{cls_node.name}.{field_name}",
                                    message=(
                                        "Forbidden `field(compare=False)` on semantic field of `@dataclass(frozen=True)` "
                                        "(breaks `.with_context()` / `.with_workspace()` equality short-circuiting)."
                                    ),
                                )
                            )
    return tuple(findings)


def _check_subpackage_layer_dag(
    tree: ast.Module,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    parts = Path(rel_posix).parts
    # Expects src/drift/<subpkg>/<file>.py
    if len(parts) < 4 or parts[0] != "src" or parts[1] != "drift":
        return ()
    src_pkg = parts[2]
    forbidden = FORBIDDEN_SUBPACKAGE_IMPORTS.get(src_pkg, frozenset())
    if not forbidden:
        return ()

    tc_lines = _collect_type_checking_lines(tree)

    def _target_subpkg(node: ast.AST) -> Tuple[int, Optional[str]]:
        if isinstance(node, ast.ImportFrom) and node.lineno not in tc_lines and node.module:
            if node.level >= 2:
                return (node.lineno, node.module.split(".")[0])
            if node.level == 0 and node.module.startswith("drift."):
                mod_parts = node.module.split(".")
                return (node.lineno, mod_parts[1] if len(mod_parts) >= 2 else None)
        if isinstance(node, ast.Import) and node.lineno not in tc_lines:
            for alias in node.names:
                if alias.name.startswith("drift."):
                    mod_parts = alias.name.split(".")
                    if len(mod_parts) >= 2:
                        return (node.lineno, mod_parts[1])
        return (0, None)

    def _to_finding(item: Tuple[int, Optional[str]]) -> Optional[AuditFinding]:
        lineno, dst_pkg = item
        if dst_pkg and dst_pkg != src_pkg and dst_pkg in forbidden:
            return AuditFinding(
                rule_id="INV004",
                rule_name="subpackage-layer-dag",
                severity=Severity.ERROR,
                rel_path=rel_posix,
                line=lineno,
                symbol=_enclosing_symbol(spans, lineno),
                message=f"Layer violation: `drift.{src_pkg}` must not import upward from `drift.{dst_pkg}`.",
            )
        return None

    return tuple(filter(None, map(_to_finding, map(_target_subpkg, ast.walk(tree)))))


def _check_dummy_path_default_factory(
    tree: ast.Module,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    def _inspect(node: ast.AST) -> Optional[AuditFinding]:
        if isinstance(node, ast.Call) and _call_func_name(node) == "field":
            has_dummy_path = any(
                kw.arg == "default_factory" and isinstance(kw.value, ast.Name) and kw.value.id == "Path"
                for kw in node.keywords
            )
            if has_dummy_path:
                return AuditFinding(
                    rule_id="SML001",
                    rule_name="dummy-path-default-factory",
                    severity=Severity.WARNING,
                    rel_path=rel_posix,
                    line=node.lineno,
                    symbol=_enclosing_symbol(spans, node.lineno),
                    message=(
                        "`field(default_factory=Path)` synthesizes an implicit `Path('.')` sentinel; "
                        "make resolved Path fields required or `Optional[Path] = None`."
                    ),
                )
        return None

    return tuple(filter(None, map(_inspect, ast.walk(tree))))


def _check_overview_symbol_drift(
    tree: ast.Module,
    rel_posix: str,
) -> Tuple[AuditFinding, ...]:
    doc = ast.get_docstring(tree, clean=False) or ""
    if "Architecture & Call Chain Overview" not in doc:
        return ()

    defined_names: FrozenSet[str] = frozenset(
        chain.from_iterable(
            (
                [n.name]
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                else [alias.asname or alias.name.split(".")[0] for alias in n.names]
                if isinstance(n, (ast.Import, ast.ImportFrom))
                else []
            )
            for n in ast.walk(tree)
        )
    )

    missing: List[AuditFinding] = []
    seen: set[str] = set()
    for line_offset, raw_line in enumerate(doc.splitlines(), start=1):
        stripped = raw_line.strip()
        # Skip CLI examples and pure `--` comment continuation lines
        if "cli " in stripped.lower() or stripped.startswith(("drift ", "$ ", "--")):
            continue
        # Strip inline prose descriptions (`-- ...`) and, on bulleted items, prose after `: `
        scan_line = raw_line.split("--", 1)[0]
        if stripped.startswith("-"):
            scan_line = scan_line.split(": ", 1)[0]
        for match in OVERVIEW_CALL_RE.finditer(scan_line):
            fn_name = match.group(1)
            # Ignore method calls (`obj.method(...)`, `.method(...)`) and wildcard shorthand (`filter_*_foo(...)`)
            start_idx = match.start(1)
            if start_idx > 0 and scan_line[start_idx - 1] in (".", "*"):
                continue
            if fn_name in OVERVIEW_IGNORED_CALL_NAMES or fn_name in defined_names or fn_name in seen:
                continue
            # Require snake_case identifier with underscore to avoid matching prose words like `value(...)`
            if "_" not in fn_name:
                continue
            seen.add(fn_name)
            missing.append(
                AuditFinding(
                    rule_id="SML002",
                    rule_name="overview-symbol-drift",
                    severity=Severity.WARNING,
                    rel_path=rel_posix,
                    line=line_offset,
                    symbol="<module-docstring>",
                    message=(
                        f"Top-of-module `Architecture & Call Chain Overview` references `{fn_name}(...)`, "
                        "which is not defined or imported in this module."
                    ),
                )
            )
    return tuple(missing)


def _check_first_error_short_circuit(
    tree: ast.Module,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    findings: List[AuditFinding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and (
            node.name == "validate" or node.name == "from_dict" or node.name.startswith("assert_")
        ):
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Subscript)
                    and isinstance(child.value, ast.Name)
                    and child.value.id in ("errors", "conflicts", "violations", "problems")
                    and isinstance(child.slice, ast.Constant)
                    and child.slice.value == 0
                ):
                    findings.append(
                        AuditFinding(
                            rule_id="SML003",
                            rule_name="first-error-short-circuit",
                            severity=Severity.WARNING,
                            rel_path=rel_posix,
                            line=child.lineno,
                            symbol=_enclosing_symbol(spans, child.lineno),
                            message=(
                                f"`{child.value.id}[0]` slices only the first error; aggregate and report "
                                "all independent errors together."
                            ),
                        )
                    )
    return tuple(findings)


def _scan_inline_annotations(
    source: str,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    findings: List[AuditFinding] = []
    try:
        tokens = tuple(tokenize.generate_tokens(StringIO(source).readline))
    except tokenize.TokenError:
        return ()

    for tok in tokens:
        if tok.type == tokenize.COMMENT:
            match = ANNOTATION_RE.match(tok.string)
            if match:
                tag = match.group(1).upper()
                body = match.group(2).strip()
                findings.append(
                    AuditFinding(
                        rule_id="SML004",
                        rule_name=f"inline-{tag.lower()}",
                        severity=Severity.WARNING,
                        rel_path=rel_posix,
                        line=tok.start[0],
                        symbol=_enclosing_symbol(spans, tok.start[0]),
                        message=f"[{tag}] {body}" if body else f"[{tag}] (empty annotation)",
                    )
                )
    return tuple(findings)


def _check_validate_method_discipline(
    tree: ast.Module,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    """Checks `validate()` methods for pure functional multi-error chains and concrete invariant docstrings (SML005)."""
    findings: List[AuditFinding] = []
    for cls_node in ast.walk(tree):
        if not isinstance(cls_node, ast.ClassDef):
            continue
        for fn_node in cls_node.body:
            if not (isinstance(fn_node, ast.FunctionDef) and fn_node.name == "validate"):
                continue
            sym = f"{cls_node.name}.validate"
            doc = (ast.get_docstring(fn_node) or "").strip()
            if not doc:
                findings.append(
                    AuditFinding(
                        rule_id="SML005",
                        rule_name="validate-pipeline-and-docstring",
                        severity=Severity.WARNING,
                        rel_path=rel_posix,
                        line=fn_node.lineno,
                        symbol=sym,
                        message="`validate()` is missing a docstring stating the concrete invariants it enforces.",
                    )
                )
            elif GENERIC_VALIDATE_DOC_RE.match(doc):
                findings.append(
                    AuditFinding(
                        rule_id="SML005",
                        rule_name="validate-pipeline-and-docstring",
                        severity=Severity.WARNING,
                        rel_path=rel_posix,
                        line=fn_node.lineno,
                        symbol=sym,
                        message=(
                            f"`validate()` docstring (`{doc}`) is a generic placeholder; "
                            "document the concrete field invariants enforced."
                        ),
                    )
                )

            for child in ast.walk(fn_node):
                if isinstance(child, (ast.For, ast.AsyncFor)):
                    findings.append(
                        AuditFinding(
                            rule_id="SML005",
                            rule_name="validate-pipeline-and-docstring",
                            severity=Severity.WARNING,
                            rel_path=rel_posix,
                            line=child.lineno,
                            symbol=_enclosing_symbol(spans, child.lineno) or sym,
                            message=(
                                "`validate()` uses a procedural `for`-loop; prefer pure functional "
                                "multi-error chains (`chain`, `map`, `starmap`, `filter`)."
                            ),
                        )
                    )
                elif isinstance(child, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)) and (
                    len(child.generators) >= 2
                ):
                    findings.append(
                        AuditFinding(
                            rule_id="SML005",
                            rule_name="validate-pipeline-and-docstring",
                            severity=Severity.WARNING,
                            rel_path=rel_posix,
                            line=child.lineno,
                            symbol=_enclosing_symbol(spans, child.lineno) or sym,
                            message=(
                                "`validate()` uses a multi-clause comprehension; decompose into linear "
                                "functional stages (`map` / `starmap` / `chain.from_iterable`)."
                            ),
                        )
                    )
                elif (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr in ("append", "extend")
                ):
                    findings.append(
                        AuditFinding(
                            rule_id="SML005",
                            rule_name="validate-pipeline-and-docstring",
                            severity=Severity.WARNING,
                            rel_path=rel_posix,
                            line=child.lineno,
                            symbol=_enclosing_symbol(spans, child.lineno) or sym,
                            message=(
                                f"`validate()` mutates an accumulator via `.{child.func.attr}(...)`; "
                                "aggregate errors functionally via `tuple(filter(None, chain(...)))`."
                            ),
                        )
                    )
    return tuple(findings)


def _is_non_none_literal_default(node: ast.expr) -> bool:
    """Returns True if `node` is a literal non-None default expression (`()`, `[]`, `{}`, `""`, `0`, `False`, etc.)."""
    if isinstance(node, ast.Constant):
        return node.value is not None
    return isinstance(node, (ast.Tuple, ast.List, ast.Dict, ast.Set))


def _annotation_allows_none(ann: Optional[ast.expr]) -> bool:
    """Returns True if a type annotation explicitly permits `None` (`Optional[...]`, `Union[..., None]`, `X | None`, `Any`)."""
    if ann is None:
        return False
    ann_src = ast.unparse(ann)
    return "Optional" in ann_src or "None" in ann_src or "Any" in ann_src


def _iter_same_scope_nodes(fn_node: ast.AST) -> Iterable[ast.AST]:
    """Yields AST nodes inside `fn_node.body` without descending into nested function/class/lambda scopes."""
    stack: List[ast.AST] = list(reversed(getattr(fn_node, "body", ())))
    while stack:
        cur = stack.pop()
        yield cur
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(cur))))


def _collect_rebound_names(fn_node: ast.AST) -> FrozenSet[str]:
    """Collects local variable names assigned or rebound anywhere in the same function scope."""
    rebound: set[str] = set()
    for node in _iter_same_scope_nodes(fn_node):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                for sub in ast.walk(tgt):
                    if isinstance(sub, ast.Name):
                        rebound.add(sub.id)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            for sub in ast.walk(node.target):
                if isinstance(sub, ast.Name):
                    rebound.add(sub.id)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            rebound.add(node.target.id)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            for sub in ast.walk(node.target):
                if isinstance(sub, ast.Name):
                    rebound.add(sub.id)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    for sub in ast.walk(item.optional_vars):
                        if isinstance(sub, ast.Name):
                            rebound.add(sub.id)
        elif isinstance(node, ast.ExceptHandler) and isinstance(node.name, str):
            rebound.add(node.name)
    return frozenset(rebound)


def _check_non_none_default_is_none(
    tree: ast.Module,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    """Flags `param is None` / `param is not None` checks on non-Optional params with non-None literal defaults (SML006)."""
    findings: List[AuditFinding] = []
    for fn_node in ast.walk(tree):
        if not isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = fn_node.args
        pos_args = list(args.posonlyargs) + list(args.args)
        pos_defaults = args.defaults
        non_none_params: Dict[str, str] = {}
        if pos_defaults:
            for arg, default_node in zip(pos_args[-len(pos_defaults):], pos_defaults):
                if _is_non_none_literal_default(default_node) and not _annotation_allows_none(arg.annotation):
                    non_none_params[arg.arg] = ast.unparse(default_node)
        for arg, default_node in zip(args.kwonlyargs, args.kw_defaults):
            if (
                default_node is not None
                and _is_non_none_literal_default(default_node)
                and not _annotation_allows_none(arg.annotation)
            ):
                non_none_params[arg.arg] = ast.unparse(default_node)
        if not non_none_params:
            continue

        rebound = _collect_rebound_names(fn_node)
        candidates = {k: v for k, v in non_none_params.items() if k not in rebound}
        if not candidates:
            continue

        for node in _iter_same_scope_nodes(fn_node):
            if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1):
                continue
            op = node.ops[0]
            if not isinstance(op, (ast.Is, ast.IsNot)):
                continue
            left, right = node.left, node.comparators[0]
            matched_param: Optional[str] = None
            if (
                isinstance(left, ast.Name)
                and left.id in candidates
                and isinstance(right, ast.Constant)
                and right.value is None
            ):
                matched_param = left.id
            elif (
                isinstance(right, ast.Name)
                and right.id in candidates
                and isinstance(left, ast.Constant)
                and left.value is None
            ):
                matched_param = right.id
            if matched_param is not None:
                op_str = "is None" if isinstance(op, ast.Is) else "is not None"
                findings.append(
                    AuditFinding(
                        rule_id="SML006",
                        rule_name="non-none-default-is-none-check",
                        severity=Severity.WARNING,
                        rel_path=rel_posix,
                        line=node.lineno,
                        symbol=_enclosing_symbol(spans, node.lineno),
                        message=(
                            f"`{matched_param} {op_str}` checks for `None` on a non-Optional parameter whose "
                            f"default is `{candidates[matched_param]}` (likely stale after migrating from `= None`)."
                        ),
                    )
                )
    return tuple(findings)


STRICT_ABSOLUTE_TEST_CTORS: FrozenSet[str] = frozenset(
    {
        "HookCommand",
        "PackageContext",
        "WorkspaceConfig",
        "PackageInstallContext",
        "PackageStagePlan",
        "PackageRenderResult",
        "PackageAdoptPlan",
        "AddResourcePlan",
    }
)


def _build_parent_map(tree: ast.AST) -> Dict[ast.AST, ast.AST]:
    parents: Dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _has_enclosing_guard(
    node: ast.AST,
    parents: Mapping[ast.AST, ast.AST],
    *,
    allow_assert_raises: bool = False,
    allow_platform_guard: bool = False,
) -> bool:
    cur: Optional[ast.AST] = node
    while cur in parents:
        cur = parents[cur]
        if allow_assert_raises and isinstance(cur, ast.With):
            for item in cur.items:
                if isinstance(item.context_expr, ast.Call):
                    fn = item.context_expr.func
                    fn_name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                    if fn_name == "assertRaises":
                        return True
        if allow_platform_guard and isinstance(cur, ast.If):
            test_src = ast.unparse(cur.test)
            if any(tok in test_src for tok in ("win32", "os.name", "sys.platform")):
                return True
        if allow_platform_guard and isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for dec in cur.decorator_list:
                dec_src = ast.unparse(dec)
                if any(tok in dec_src for tok in ("win32", "os.name", "sys.platform")):
                    return True
    return False


def _check_cross_os_test_portability(
    tree: ast.AST,
    source: str,
    rel_posix: str,
    spans: Sequence[Tuple[int, int, str]],
) -> Tuple[AuditFinding, ...]:
    """Flags high-confidence Windows/macOS test portability pitfalls in `tests/` (SML007).

    1. Un-resolved POSIX-rooted `Path("/...")` passed directly into strict-absolute domain
       constructors outside `assertRaises` or `os.name` / `sys.platform` guards.
    2. `.chmod(...)` using POSIX execute bits (`0o111`) without a `win32` / `os.name` guard.
    """
    parents = _build_parent_map(tree)
    source_lines = source.splitlines()
    findings: List[AuditFinding] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue

        # Check 1: strict-absolute constructor called with raw unresolved Path("/...")
        fn_name = (
            node.func.id
            if isinstance(node.func, ast.Name)
            else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
        )
        if fn_name in STRICT_ABSOLUTE_TEST_CTORS and not _has_enclosing_guard(
            node, parents, allow_assert_raises=True, allow_platform_guard=True
        ):
            for arg in chain(node.args, (kw.value for kw in node.keywords)):
                if (
                    isinstance(arg, ast.Call)
                    and isinstance(arg.func, ast.Name)
                    and arg.func.id == "Path"
                    and arg.args
                    and isinstance(arg.args[0], ast.Constant)
                    and isinstance(arg.args[0].value, str)
                    and arg.args[0].value.startswith("/")
                ):
                    findings.append(
                        AuditFinding(
                            rule_id="SML007",
                            rule_name="cross-os-test-portability",
                            severity=Severity.WARNING,
                            rel_path=rel_posix,
                            line=arg.lineno,
                            symbol=_enclosing_symbol(spans, arg.lineno),
                            message=(
                                f"Unresolved POSIX-rooted `Path({arg.args[0].value!r})` passed directly to "
                                f"`{fn_name}(...)` is State 2 (partially anchored) on Windows; use "
                                "`self.root / ...` or `.resolve()`."
                            ),
                        )
                    )

        # Check 2: .chmod(...) using 0o111 without a win32 / os.name guard
        if isinstance(node.func, ast.Attribute) and node.func.attr == "chmod":
            line_text = source_lines[node.lineno - 1] if 0 < node.lineno <= len(source_lines) else ""
            if (
                "0o111" in line_text
                and "win32" not in line_text
                and "os.name" not in line_text
                and not _has_enclosing_guard(node, parents, allow_platform_guard=True)
            ):
                findings.append(
                    AuditFinding(
                        rule_id="SML007",
                        rule_name="cross-os-test-portability",
                        severity=Severity.WARNING,
                        rel_path=rel_posix,
                        line=node.lineno,
                        symbol=_enclosing_symbol(spans, node.lineno),
                        message=(
                            "`.chmod(...)` toggling POSIX execute bits (`0o111`) is a no-op on Windows; "
                            "branch on `sys.platform == 'win32'` (toggle `stat.S_IWRITE`) and restore mode in `finally:`."
                        ),
                    )
                )

    return tuple(findings)


def audit_python_file(
    file_path: Path,
    repo_root: Path,
    include_warnings: bool = True,
) -> Tuple[AuditFinding, ...]:
    """Runs AST invariant and optional smell checks on a single Python file."""
    rel_posix = file_path.relative_to(repo_root).as_posix()
    source = file_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_posix)
    spans = _build_symbol_spans(tree)

    is_prod_drift = rel_posix.startswith("src/drift/")
    is_test_file = rel_posix.startswith("tests/")
    hard_findings: Tuple[AuditFinding, ...] = (
        tuple(
            chain(
                _check_no_object_setattr(tree, rel_posix, spans),
                _check_three_state_path_centralization(tree, rel_posix, spans),
                _check_frozen_dataclass_purity(tree, rel_posix, spans),
                _check_subpackage_layer_dag(tree, rel_posix, spans),
            )
        )
        if is_prod_drift
        else ()
    )

    if not include_warnings:
        return hard_findings

    smell_findings: Tuple[AuditFinding, ...] = tuple(
        chain(
            _check_dummy_path_default_factory(tree, rel_posix, spans) if is_prod_drift else (),
            _check_overview_symbol_drift(tree, rel_posix) if is_prod_drift else (),
            _check_first_error_short_circuit(tree, rel_posix, spans) if is_prod_drift else (),
            _scan_inline_annotations(source, rel_posix, spans),
            _check_validate_method_discipline(tree, rel_posix, spans) if is_prod_drift else (),
            _check_non_none_default_is_none(tree, rel_posix, spans) if is_prod_drift else (),
            _check_cross_os_test_portability(tree, source, rel_posix, spans) if is_test_file else (),
        )
    )
    return hard_findings + smell_findings


def check_no_host_path_leak(file_path: Path, repo_root: Path, current_user: str) -> Tuple[AuditFinding, ...]:
    """Scans a text file for host-specific `/home/<user>` or `/Users/<user>` leaks (INV005)."""
    rel_posix = file_path.relative_to(repo_root).as_posix()
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    findings: List[AuditFinding] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        for match in HOME_PATH_RE.finditer(raw_line):
            user_seg = match.group(1)
            if user_seg.lower() not in ALLOWED_HOME_PLACEHOLDERS or (
                current_user and current_user.lower() not in ALLOWED_HOME_PLACEHOLDERS and user_seg == current_user
            ):
                findings.append(
                    AuditFinding(
                        rule_id="INV005",
                        rule_name="no-host-path-leak",
                        severity=Severity.ERROR,
                        rel_path=rel_posix,
                        line=line_no,
                        symbol="",
                        message=f"Host-specific user path `{match.group(0)}` detected; use `~`, `$HOME`, or `test_user`.",
                    )
                )
    return tuple(findings)


# =====================================================================
# Layer 3: Repository Target Discovery & Aggregation
# =====================================================================


def _expand_python_targets(
    repo_root: Path,
    raw_targets: Sequence[str],
    include_tests: bool = True,
) -> Tuple[Path, ...]:
    default_roots = (
        (repo_root / "src" / "drift", repo_root / "tests")
        if include_tests
        else (repo_root / "src" / "drift",)
    )
    roots = tuple((repo_root / t).resolve() for t in raw_targets) if raw_targets else default_roots
    files: List[Path] = []
    for target in roots:
        if target.is_file() and target.suffix == ".py":
            files.append(target)
        elif target.is_dir():
            files.extend(sorted(target.rglob("*.py")))
    return tuple(dict.fromkeys(files))


def _expand_privacy_targets(repo_root: Path, raw_targets: Sequence[str]) -> Tuple[Path, ...]:
    if raw_targets:
        roots = tuple((repo_root / t).resolve() for t in raw_targets)
    else:
        roots = (
            repo_root / "AGENTS.md",
            repo_root / ".agents",
            repo_root / "docs",
            repo_root / "src",
            repo_root / "tests",
        )
    allowed_suffixes = {".py", ".md", ".toml", ".json"}
    files: List[Path] = []
    for target in roots:
        if target.is_file() and target.suffix in allowed_suffixes:
            files.append(target)
        elif target.is_dir():
            files.extend(
                sorted(
                    p
                    for p in target.rglob("*")
                    if p.is_file() and p.suffix in allowed_suffixes and "__pycache__" not in p.parts
                )
            )
    return tuple(dict.fromkeys(files))


def audit_repository(
    repo_root: Path,
    targets: Sequence[str] = (),
    include_warnings: bool = True,
) -> Tuple[AuditFinding, ...]:
    """Runs all invariant and optional smell checks across requested targets."""
    resolved_root = repo_root.resolve()
    current_user = getpass.getuser()
    py_files = _expand_python_targets(resolved_root, targets, include_tests=include_warnings)
    privacy_files = _expand_privacy_targets(resolved_root, targets)

    py_findings = chain.from_iterable(
        audit_python_file(p, resolved_root, include_warnings=include_warnings) for p in py_files
    )
    privacy_findings = chain.from_iterable(
        check_no_host_path_leak(p, resolved_root, current_user=current_user) for p in privacy_files
    )
    all_findings = tuple(chain(py_findings, privacy_findings))
    return tuple(
        sorted(
            all_findings,
            key=lambda f: (0 if f.severity == Severity.ERROR else 1, f.rel_path, f.line, f.rule_id),
        )
    )


# =====================================================================
# Layer 4: CLI Formatting & Antigravity Stop Hook Protocol
# =====================================================================


def _turn_performed_file_mutation(transcript_path: Optional[str]) -> bool:
    """Inspects the active turn in `transcript.jsonl` to check whether the agent edited/wrote files."""
    if not transcript_path:
        return True
    p = Path(transcript_path)
    if not p.is_file():
        return True

    mutating_tools = {"edit_file", "write_file"}
    # Read tail chunk safely to avoid loading huge transcripts into memory
    with p.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - 262144))
        tail_text = fh.read().decode("utf-8", errors="ignore")

    lines = tail_text.splitlines()
    # Skip partial first line if seek landed mid-line
    if size > 262144 and lines:
        lines = lines[1:]

    mutated_since_last_user_input = False
    for raw in lines:
        raw_s = raw.strip()
        if not raw_s:
            continue
        try:
            step = json.loads(raw_s)
        except json.JSONDecodeError:
            continue
        if step.get("type") == "USER_INPUT":
            mutated_since_last_user_input = False
        elif step.get("type") == "PLANNER_RESPONSE":
            tool_calls = step.get("tool_calls") or []
            if any(isinstance(tc, dict) and tc.get("name") in mutating_tools for tc in tool_calls):
                mutated_since_last_user_input = True
    return mutated_since_last_user_input


def handle_agy_stop_hook(stdin_text: str, default_repo_root: Path) -> Dict[str, str]:
    """Evaluates the Antigravity `Stop` hook contract without risking infinite loops or blocking Q&A."""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except json.JSONDecodeError:
        return {"decision": "allow"}

    # 1. Never block non-normal stops or re-trigger in a loop
    if payload.get("continuationActive") is True:
        return {"decision": "allow"}
    if payload.get("terminationReason") not in (None, "", "NO_TOOL_CALL"):
        return {"decision": "allow"}

    # 2. Skip read-only Q&A turns and read-only research subagents
    if not _turn_performed_file_mutation(payload.get("transcriptPath")):
        return {"decision": "allow"}

    workspace_paths = payload.get("workspacePaths") or []
    repo_root = Path(workspace_paths[0]).resolve() if workspace_paths else default_repo_root.resolve()
    errors = tuple(
        f
        for f in audit_repository(repo_root, include_warnings=False)
        if f.severity == Severity.ERROR
    )
    if not errors:
        return {"decision": "allow"}

    preview = "\n".join(f.format_line() for f in errors[:15])
    extra = f"\n... and {len(errors) - 15} more violation(s)." if len(errors) > 15 else ""
    return {
        "decision": "continue",
        "reason": (
            "Architectural invariant gate (`script/audit_invariants.py`) detected hard violations "
            f"after file edits:\n{preview}{extra}\nPlease resolve all ERROR violations before finishing."
        ),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Drift AST architectural invariant gate and structural smell scanner."
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="Optional relative file or directory paths to audit (defaults to full repo).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Explicit repository root path (defaults to parent of script/).",
    )
    parser.add_argument(
        "--errors-only",
        action="store_true",
        help="Run only hard invariant ERROR checks (skipping structural smell warnings).",
    )
    parser.add_argument(
        "--strict-warnings",
        action="store_true",
        help="Exit non-zero when WARNING smells are present in addition to ERRORs.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output for workflow consumption.",
    )
    parser.add_argument(
        "--agy-stop-hook",
        action="store_true",
        help="Run in Antigravity `Stop` lifecycle hook mode (reads JSON from stdin, writes JSON to stdout).",
    )
    args = parser.parse_args(argv)
    default_root = Path(__file__).resolve().parent.parent
    repo_root = Path(args.repo_root).resolve() if args.repo_root else default_root

    if args.agy_stop_hook:
        try:
            decision = handle_agy_stop_hook(sys.stdin.read(), default_repo_root=repo_root)
        except Exception:
            decision = {"decision": "allow"}
        sys.stdout.write(json.dumps(decision) + "\n")
        return 0

    findings = audit_repository(
        repo_root=repo_root,
        targets=args.targets,
        include_warnings=not args.errors_only,
    )
    errors = tuple(f for f in findings if f.severity == Severity.ERROR)
    warnings = tuple(f for f in findings if f.severity == Severity.WARNING)

    if args.as_json:
        payload = {
            "error_count": len(errors),
            "warning_count": len(warnings),
            "findings": [f.to_dict() for f in findings],
        }
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    else:
        for finding in findings:
            sys.stdout.write(finding.format_line() + "\n")
        sys.stdout.write(
            f"Audit summary: {len(errors)} error(s), {len(warnings)} warning(s).\n"
        )

    should_fail = bool(errors) or (args.strict_warnings and bool(warnings))
    return 1 if should_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
