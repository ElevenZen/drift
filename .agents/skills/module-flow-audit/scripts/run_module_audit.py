"""Dynamic Antigravity `run_workflow` script for cold-context module flow & annotation auditing."""

import ast
import json
import re
import subprocess
from pathlib import Path

ws_root = Path(WORKSPACES[0]).resolve()
audit_cli = ws_root / "script" / "audit_invariants.py"

raw_targets = list((args or {}).get("targets") or [])
user_focus = str((args or {}).get("focus") or "").strip()

phase("Stage 1: Deterministic AST, Caller Index & Annotation Pre-Scan")

if not raw_targets:
    # Auto-discover files containing inline # TODO / # QUESTION / # SMELL / # FIXME markers
    scan_proc = subprocess.run(
        ["python3", audit_cli.as_posix(), "--json"],
        cwd=ws_root.as_posix(),
        capture_output=True,
        text=True,
        check=False,
    )
    scan_data = json.loads(scan_proc.stdout or '{"findings": []}')
    discovered = sorted(
        {
            item["path"]
            for item in scan_data.get("findings", [])
            if item.get("rule_id") == "SML004"
        }
    )
    raw_targets = discovered
    log(f"Auto-discovered {len(raw_targets)} target(s) with inline annotations: {raw_targets}")

if not raw_targets:
    print(json.dumps({"status": "NO_TARGETS", "message": "No targets provided and no inline annotations found."}))
else:
    target_proc = subprocess.run(
        ["python3", audit_cli.as_posix(), "--json", *raw_targets],
        cwd=ws_root.as_posix(),
        capture_output=True,
        text=True,
        check=False,
    )
    pre_scan = json.loads(target_proc.stdout or '{"findings": []}')
    findings = pre_scan.get("findings", [])
    inline_notes = [f for f in findings if f.get("rule_id") == "SML004"]
    ast_smells = [f for f in findings if f.get("rule_id") != "SML004"]

    # Build compact AST symbol outline AND pre-indexed caller map in pure Python (<0.2s)
    outlines = {}
    tracked_symbols = []
    annotated_identifiers = []
    ident_re = re.compile(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*[:=]")

    for rel in raw_targets:
        fpath = (ws_root / rel).resolve()
        if fpath.is_file() and fpath.suffix == ".py":
            src = fpath.read_text(encoding="utf-8")
            src_lines = src.splitlines()
            tree = ast.parse(src, filename=rel)
            top_symbols = []
            for n in tree.body:
                if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    top_symbols.append(
                        f"{type(n).__name__.replace('Def', '')} {n.name} "
                        f"(L{n.lineno}-L{getattr(n, 'end_lineno', n.lineno)})"
                    )
                    tracked_symbols.append(n.name)
            outlines[rel] = {"lines": len(src_lines), "top_symbols": top_symbols}

            # Also capture the field/def immediately following any inline annotation line
            for note in inline_notes:
                if note.get("path") == rel:
                    start_idx = int(note.get("line", 1))
                    for probe_line in src_lines[start_idx : min(len(src_lines), start_idx + 4)]:
                        m = ident_re.match(probe_line)
                        if m:
                            annotated_identifiers.append(m.group(1))
                            break

    query_terms = list(dict.fromkeys([*annotated_identifiers, *tracked_symbols]))[:25]
    caller_index = {}
    if query_terms:
        pattern = r"\b(" + "|".join(re.escape(s) for s in query_terms) + r")\b"
        rg_proc = subprocess.run(
            ["rg", "-n", "--no-heading", pattern, "src/drift", "tests"],
            cwd=ws_root.as_posix(),
            capture_output=True,
            text=True,
            check=False,
        )
        if rg_proc.returncode in (0, 1):
            for raw_hit in rg_proc.stdout.splitlines():
                for sym in query_terms:
                    if re.search(rf"\b{re.escape(sym)}\b", raw_hit):
                        bucket = caller_index.setdefault(sym, [])
                        if len(bucket) < 30:
                            bucket.append(raw_hit[:180])

    log(
        f"Pre-scan complete across {len(raw_targets)} target(s): "
        f"{len(ast_smells)} AST finding(s), {len(inline_notes)} inline annotation(s), "
        f"pre-indexed {len(caller_index)} symbol(s)."
    )

    phase("Stage 2: Cold-Context Parallel Subagent Audit")

    budget_note = (
        "Efficiency rule: `Pre-indexed callers` below already lists exact `file:line` references across "
        "`src/drift/` and `tests/`. Jump directly to key lines with `read_file` instead of running broad "
        "repository-wide searches, and aim to call `finish` within 10-15 tool steps.\n"
    )
    context_header = (
        f"Target files: {json.dumps(raw_targets, ensure_ascii=False)}\n"
        f"AST outlines: {json.dumps(outlines, ensure_ascii=False)}\n"
        f"Deterministic AST findings: {json.dumps(ast_smells, ensure_ascii=False)}\n"
        f"Pre-indexed callers (capped at 30 hits/symbol): {json.dumps(caller_index, ensure_ascii=False)}\n"
        + (f"Extra user focus: {user_focus}\n" if user_focus else "")
        + budget_note
    )

    flow_schema = {
        "type": "object",
        "required": ["call_chain_summary", "redundancies", "focus_hotspots", "skip_zones"],
        "properties": {
            "call_chain_summary": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Concise step-by-step dataflow / responsibility chain of the target module(s).",
            },
            "redundancies": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["severity", "location", "title", "problem", "proposal", "needs_decision"],
                    "properties": {
                        "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                        "location": {"type": "string"},
                        "title": {"type": "string"},
                        "problem": {"type": "string"},
                        "proposal": {"type": "string"},
                        "needs_decision": {"type": "boolean"},
                    },
                },
            },
            "focus_hotspots": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Exact path:Lstart-Lend ranges with non-trivial logic that deserve human review.",
            },
            "skip_zones": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Exact path:Lstart-Lend ranges that are clean/mechanical boilerplate safe to skip.",
            },
        },
    }

    handoff_schema = {
        "type": "object",
        "required": ["handoff_findings", "cross_repo_parallels"],
        "properties": {
            "handoff_findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["severity", "caller_to_callee", "location", "issue", "recommendation"],
                    "properties": {
                        "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                        "caller_to_callee": {"type": "string"},
                        "location": {"type": "string"},
                        "issue": {"type": "string"},
                        "recommendation": {"type": "string"},
                    },
                },
            },
            "cross_repo_parallels": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["location", "pattern", "note"],
                    "properties": {
                        "location": {"type": "string"},
                        "pattern": {"type": "string"},
                        "note": {"type": "string"},
                    },
                },
            },
        },
    }

    decision_schema = {
        "type": "object",
        "required": ["decisions"],
        "properties": {
            "decisions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["annotation_location", "question_summary", "call_site_facts", "options"],
                    "properties": {
                        "annotation_location": {"type": "string"},
                        "question_summary": {"type": "string"},
                        "call_site_facts": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "options": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["label", "summary", "pros_cons", "blast_radius"],
                                "properties": {
                                    "label": {"type": "string"},
                                    "summary": {"type": "string"},
                                    "pros_cons": {"type": "string"},
                                    "blast_radius": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            }
        },
    }

    jobs = [
        (
            "flow",
            agent(
                prompt=(
                    "Flow & Redundancy Auditor (Cold-Context Read-Only Review)\n\n"
                    f"{context_header}\n"
                    "Read the target module(s) and their subpackage `AGENT_MODULE.md` with fresh eyes. "
                    "Identify:\n"
                    "1. The real internal responsibility & dataflow chain (`call_chain_summary`).\n"
                    "2. Any structural redundancy, mutable/non-frozen models that should be frozen or purified, "
                    "pass-through/dead fields, duplicate conversion logic, or ambiguous defaults (`redundancies`).\n"
                    "3. Which exact line ranges require human architectural attention (`focus_hotspots`) vs "
                    "clean mechanical serialization/formatting ranges safe for the reviewer to skip (`skip_zones`)."
                ),
                schema=flow_schema,
                role="Flow & Redundancy Auditor",
                type_name="research",
                workspace="inherit",
            ),
        ),
        (
            "handoff",
            agent(
                prompt=(
                    "Handoff & Cross-Repo Pattern Auditor (Cold-Context Read-Only Review)\n\n"
                    f"{context_header}\n"
                    "Inspect the key callers and callees of the target module(s) across `src/drift/`. Check:\n"
                    "1. Precondition/postcondition mismatches, hidden cross-layer coupling, or silent default "
                    "divergences between CLI entrypoints, standalone primitives, `drift plan`, and `drift deploy` "
                    "(`handoff_findings`).\n"
                    "2. Any sibling models/modules in `src/drift/` exhibiting the same structural smell "
                    "(`cross_repo_parallels`)."
                ),
                schema=handoff_schema,
                role="Handoff & Pattern Auditor",
                type_name="research",
                workspace="inherit",
            ),
        ),
    ]

    if inline_notes or user_focus:
        jobs.append(
            (
                "decisions",
                agent(
                    prompt=(
                        "Inline Annotation & Decision Tracer (Cold-Context Read-Only Review)\n\n"
                        f"{context_header}\n"
                        f"Inline annotations found: {json.dumps(inline_notes, ensure_ascii=False)}\n"
                        "Focus strictly on the annotated symbol(s) (and any extra user focus). "
                        "Read all production call sites in `src/drift/` and representative test sites in `tests/` "
                        "for those annotated symbol(s), record exact `path:line` facts (`call_site_facts`), "
                        "explain why the current behavior exists, and formulate 2-3 clear architectural options "
                        "(`Option A (Recommended)`, `Option B`, ...) with concrete trade-offs and blast radius."
                    ),
                    schema=decision_schema,
                    role="Annotation & Decision Tracer",
                    type_name="research",
                    workspace="inherit",
                ),
            )
        )

    results = await parallel(jobs, lambda item: item[1])
    keyed_results = {jobs[idx][0]: results[idx] for idx in range(len(jobs))}

    phase("Stage 3: Synthesize Structured Audit Payload")
    final_report = {
        "targets": raw_targets,
        "outlines": outlines,
        "ast_smells": ast_smells,
        "inline_annotations": inline_notes,
        "flow_audit": keyed_results.get("flow"),
        "handoff_audit": keyed_results.get("handoff"),
        "decision_audit": keyed_results.get("decisions"),
    }
    log("Cold-context audit synthesis complete.")
    print(json.dumps(final_report, indent=2, ensure_ascii=False))
