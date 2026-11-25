---
name: module-flow-audit
description: >-
  Cold-context architectural flow audit, redundancy/handoff scanner, and inline
  annotation (`# TODO` / `# QUESTION` / `# SMELL`) decision card generator for
  Drift modules. Activate this skill when the user asks to audit a module or
  subpackage for complexity/redundancy, process inline TODO/QUESTION comments,
  or produce a low-burden review & decision summary before/after large changes.
---

# Module Flow Audit & OA Decision Card (`module-flow-audit`)

This skill separates **code authoring context** from **code review context** so
the user does not have to manually read thousands of lines to spot structural
redundancy, handoff mismatches, or subtle default-value traps.

## Architecture of the Audit Pipeline

1. **Stage 1 — Deterministic AST & Annotation Pre-Scan ([`../../script/audit_invariants.py`](../../../script/audit_invariants.py))**:
   - Runs zero-cost AST checks (`INV001`–`INV005` hard gates + `SML001`–`SML004`
     structural smells and inline `# TODO` / `# QUESTION` / `# SMELL` tags) and
     extracts symbol line spans.
   - If `targets` is omitted, automatically discovers files containing inline
     `# TODO` / `# QUESTION` / `# SMELL` annotations across `src/` and `tests/`.
2. **Stage 2 — Cold-Context Parallel Subagent Audit ([`./scripts/run_module_audit.py`](./scripts/run_module_audit.py))**:
   - Launches fresh, zero-history, read-only `research` agents in parallel via
     `run_workflow`:
     - **Flow & Redundancy Auditor**: Inspects internal call chains, duplicate
       validations/conversions, dead pass-through parameters, and abstraction
       bloat.
     - **Handoff & Cross-Repo Pattern Auditor**: Verifies caller/callee
       contracts (`CLI -> primitives -> config/hooks/render/models`) and scans
       sibling modules for identical anti-patterns.
     - **Annotation & Decision Tracer** *(when `# TODO` / `# QUESTION` /
       `# SMELL` or `focus` is present)*: Exhaustively traces every call site in
       `src/` and `tests/` and prepares concrete A/B design options without
       editing files.
3. **Stage 3 — OA Review & Decision Card**:
   - Present results to the user in Chinese (or matching user's language) with
     clickable `[basename](file:///abs/path#Lstart-Lend)` links, structured into
     4 concise sections:
     1. **脉络与交接图 (Call-Chain & Handoff Map)**: 5–10 lines showing real
        dataflow and ownership boundaries.
     2. **待拍板决策单 (Design Decisions Needed)**: Numbered multiple-choice
        decisions (`Option A (Recommended)` vs `Option B`) with call-site facts
        and trade-offs.
     3. **可自动收敛的冗余项 (Auto-Fixable Redundancies & Smells)**: Concrete
        simplifications that need no design debate.
     4. **评审热力锚点 (Focus Hotspots vs Skip Zones)**: Which exact line ranges
        warrant human eyes vs mechanical boilerplate safe to skip.

## How to Run

Invoke `run_workflow` with `ScriptPath` pointing to
[`./scripts/run_module_audit.py`](./scripts/run_module_audit.py):

```python
run_workflow(
    ScriptPath="<workspace>/.agents/skills/module-flow-audit/scripts/run_module_audit.py",
    Description="Cold-context module flow & annotation audit",
    Args={
        # Optional: omit or pass [] to auto-discover files with # TODO / # QUESTION / # SMELL
        "targets": ["src/drift/models/install_models.py"],
        # Optional: extra review question or angle from the user
        "focus": "",
    },
)
```

## Rules When Running This Skill

- **Read-Only First**: Never modify user code during the audit phase unless the
  user explicitly asked to apply fixes immediately. Leave `# QUESTION` /
  `# TODO` comments intact until the user approves an option.
- **Fact-Backed Options**: Every option in the Decision Card must cite real
  caller/test line ranges discovered by the cold-context auditors rather than
  speculation.
- **Proactive Duplicate-Logic & Ownership Checklist**: Always scan sibling
  modules for:
  1. Open-coded helpers in `primitives/` or `loaders/` that belong on an owning
     domain model/registry (`DigestionResult.rebase`,
     `RenderEngineRegistry.find_source_paths_for_rendered_names`,
     `PackageContext.hooks_dir`).
  2. Repeated validation boilerplate (`(val, err)` outcome capture, `Counter`
     duplicate checks, `..` relative-path escape checks, strict `bool` / finite
     `float` checks) that should live in `config_utils.py` / `path_utils.py`.
  3. Unchecked `else` fallthroughs on `Enum` dispatchers (`PackageTier`,
     `InstallMethod`, `HookCommandKind`, `DirMode`) and `(str, Enum)` plain-`str`
     leak-throughs.
  4. Redundant outer `env_ctx` / `cwd` wrappers around self-contained execution
     primitives (`execute_hook_spec`), post-hoc normalization passes that belong
     inside the DAG before hashing, dead functions, and unread `*Result`/`*Plan`
     fields.
- **Large-Changelist Trivial-Staging Triage (Only When Requested by User)**:
  When the user asks to stage trivial changes so human review can focus on core
  logic, `git add` **only** 100% mechanical unstaged files (`__init__.py`
  re-export facades, `.md` documentation/skill syncs, pure variable-type-hint
  edits, pure dead-function deletions, and mechanical test import cleanups),
  leaving all behavioral / core-logic `.py` files unstaged with a concise
  clickable Review Guide.
