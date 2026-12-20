"""Unit tests for `script/audit_invariants.py` AST gates, smell scanners, and Stop hook protocol."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path


def _load_audit_module():
    repo_root = Path(__file__).resolve().parent.parent
    script_path = repo_root / "script" / "audit_invariants.py"
    spec = importlib.util.spec_from_file_location("audit_invariants", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["audit_invariants"] = module
    spec.loader.exec_module(module)
    return module


audit_mod = _load_audit_module()


class TestAuditInvariants(unittest.TestCase):
    """Tests AST architectural invariant checks, smell radar, and Antigravity Stop hook behavior."""

    def test_current_repository_has_zero_hard_invariant_errors(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        findings = audit_mod.audit_repository(repo_root, include_warnings=False)
        errors = [f for f in findings if f.severity == audit_mod.Severity.ERROR]
        self.assertEqual(errors, [])

    def test_detects_hard_invariants_and_smells_in_synthetic_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            utils_dir = root / "src" / "drift" / "utils"
            cfg_dir = root / "src" / "drift" / "config"
            utils_dir.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)

            # Allowed in path_utils.py: .anchor and .is_absolute()
            (utils_dir / "path_utils.py").write_text(
                "from pathlib import PurePath\n"
                "def check_is_absolute_path(p: PurePath) -> bool:\n"
                "    return bool(p.anchor) and p.is_absolute()\n",
                encoding="utf-8",
            )

            # Upward layer import violation in utils -> cli (INV004), plus TYPE_CHECKING exemption
            (utils_dir / "bad_layer.py").write_text(
                "from typing import TYPE_CHECKING\n"
                "from ..cli import main\n"
                "if TYPE_CHECKING:\n"
                "    from ..primitives import deploy_workspace\n",
                encoding="utf-8",
            )

            # INV001, INV002, INV003, SML001, SML002, SML003, SML004, SML005 in config/bad_model.py
            (cfg_dir / "bad_model.py").write_text(
                '"""Module doc.\n\n'
                "Architecture & Call Chain Overview\n"
                "    nonexistent_helper_fn(x)\n"
                '"""\n'
                "import os\n"
                "from dataclasses import dataclass, field\n"
                "from pathlib import Path\n"
                "from typing import Optional\n\n"
                "@dataclass(frozen=True)\n"
                "class BadFrozen:\n"
                "    p: Path = field(default_factory=Path)\n"
                "    cached: int = field(init=False, default=0)\n"
                "    hidden: str = field(default='x', compare=False)\n"
                "    err: Optional[Exception] = field(default=None, compare=False)\n"
                "    def __init__(self, p: Path) -> None:\n"
                "        object.__setattr__(self, 'p', p)\n"
                "    def validate(self, errors: list[str]) -> bool:\n"
                "        # QUESTION: should validate aggregate all errors?\n"
                "        for item in errors:\n"
                "            errors.append(item)\n"
                "        if errors:\n"
                "            raise ValueError(errors[0])\n"
                "        return bool(self.p.anchor) or self.p.is_absolute() or os.path.isabs('a')\n\n"
                "@dataclass(frozen=True)\n"
                "class VagueValidate:\n"
                "    x: int = 1\n"
                "    def validate(self) -> None:\n"
                '        """Pure structural validation of VagueValidate fields."""\n'
                "        _ = [a + b for a in (1, 2) for b in (3, 4)]\n\n"
                "@dataclass(frozen=True)\n"
                "class CleanValidated:\n"
                "    x: int = 1\n"
                "    def validate(self) -> None:\n"
                '        """Validates CleanValidated invariants: `x` must be a positive int."""\n'
                "        if not isinstance(self.x, int) or self.x <= 0:\n"
                "            raise ValueError('bad x')\n",
                encoding="utf-8",
            )

            # INV005: host path leak vs allowed test_user placeholder
            slash_home = "/" + "home"
            (root / "AGENTS.md").write_text(
                f"Allowed: {slash_home}/test_user/dots\n"
                f"Forbidden: {slash_home}/synthetic_leaked_acct/dots\n",
                encoding="utf-8",
            )

            findings = audit_mod.audit_repository(root, include_warnings=True)
            by_rule: dict[str, list] = {}
            for item in findings:
                by_rule.setdefault(item.rule_id, []).append(item)

            self.assertEqual(len(by_rule["INV001"]), 1)
            self.assertEqual(len(by_rule["INV002"]), 3)  # .anchor, .is_absolute, os.path.isabs
            # manual __init__, field(init=False), semantic field(compare=False) — Exception field is allowed!
            self.assertEqual(len(by_rule["INV003"]), 3)
            self.assertEqual(len(by_rule["INV004"]), 1)
            self.assertEqual(len(by_rule["INV005"]), 1)
            self.assertEqual(len(by_rule["SML001"]), 1)
            self.assertEqual(len(by_rule["SML002"]), 1)
            self.assertEqual(len(by_rule["SML003"]), 1)
            self.assertEqual(len(by_rule["SML004"]), 1)
            self.assertIn("[QUESTION]", by_rule["SML004"][0].message)
            # SML005: BadFrozen.validate (missing doc + for + .append) + VagueValidate.validate (placeholder doc + 2-gen comp); CleanValidated emits 0!
            self.assertEqual(len(by_rule["SML005"]), 5)
            self.assertTrue(all("CleanValidated" not in f.symbol for f in by_rule["SML005"]))

    def test_agy_stop_hook_protocol_safety_and_gate_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg_dir = root / "src" / "drift" / "config"
            cfg_dir.mkdir(parents=True)
            bad_file = cfg_dir / "broken.py"
            bad_file.write_text(
                "def bad(x):\n    object.__setattr__(x, 'a', 1)\n",
                encoding="utf-8",
            )

            transcript = root / "transcript.jsonl"

            # 1. Read-only Q&A turn (no edit_file / write_file since last USER_INPUT) -> allow!
            transcript.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file"}]}),
                        json.dumps({"type": "USER_INPUT", "content": "Explain this file"}),
                        json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            res_readonly = audit_mod.handle_agy_stop_hook(
                json.dumps(
                    {
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "workspacePaths": [root.as_posix()],
                        "transcriptPath": transcript.as_posix(),
                    }
                ),
                default_repo_root=root,
            )
            self.assertEqual(res_readonly, {"decision": "allow"})

            # 2. Mutating turn with hard invariant error -> continue with violation report!
            transcript.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "USER_INPUT", "content": "Refactor model"}),
                        json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file"}]}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            res_block = audit_mod.handle_agy_stop_hook(
                json.dumps(
                    {
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "workspacePaths": [root.as_posix()],
                        "transcriptPath": transcript.as_posix(),
                    }
                ),
                default_repo_root=root,
            )
            self.assertEqual(res_block["decision"], "continue")
            self.assertIn("INV001", res_block["reason"])

            # 3. Loop prevention: continuationActive=True -> allow!
            res_loop_guard = audit_mod.handle_agy_stop_hook(
                json.dumps(
                    {
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": True,
                        "workspacePaths": [root.as_posix()],
                        "transcriptPath": transcript.as_posix(),
                    }
                ),
                default_repo_root=root,
            )
            self.assertEqual(res_loop_guard, {"decision": "allow"})

            # 4. Non-normal stop reason (e.g. USER_CANCELED) -> allow!
            res_canceled = audit_mod.handle_agy_stop_hook(
                json.dumps(
                    {
                        "terminationReason": "USER_CANCELED",
                        "continuationActive": False,
                        "workspacePaths": [root.as_posix()],
                        "transcriptPath": transcript.as_posix(),
                    }
                ),
                default_repo_root=root,
            )
            self.assertEqual(res_canceled, {"decision": "allow"})

            # 5. Mutating turn after error is fixed -> allow!
            bad_file.write_text("def clean(x):\n    return x\n", encoding="utf-8")
            res_clean = audit_mod.handle_agy_stop_hook(
                json.dumps(
                    {
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "workspacePaths": [root.as_posix()],
                        "transcriptPath": transcript.as_posix(),
                    }
                ),
                default_repo_root=root,
            )
            self.assertEqual(res_clean, {"decision": "allow"})

    def test_sml002_bullet_drift_and_sml006_non_none_default_is_none(self) -> None:
        """Verifies SML002 catches bulleted stale symbols without prose false positives and SML006 flags stale `is None` checks."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            mod_dir = root / "src" / "drift" / "primitives"
            mod_dir.mkdir(parents=True)
            sample = mod_dir / "sample_mod.py"
            sample.write_text(
                '"""Architecture & Call Chain Overview\n'
                "Layer 1:\n"
                "    - stale_deleted_helper(x): Removed function\n"
                "    - valid_fn(x): Invokes user_callback(ctx) and checks converged_files (when empty)\n"
                '"""\n'
                "from typing import Optional, Sequence\n\n"
                "def valid_fn(items: Sequence[str] = (), opt: Optional[int] = 0, flag: bool = False) -> bool:\n"
                "    if items is None:\n"
                "        return True\n"
                "    if opt is None:\n"
                "        return False\n"
                "    flag = None  # type: ignore[assignment]\n"
                "    if flag is None:\n"
                "        return False\n"
                "    return False\n",
                encoding="utf-8",
            )
            findings = audit_mod.audit_python_file(sample, root, include_warnings=True)
            sml002 = [f for f in findings if f.rule_id == "SML002"]
            sml006 = [f for f in findings if f.rule_id == "SML006"]
            self.assertEqual(len(sml002), 1)
            self.assertIn("stale_deleted_helper", sml002[0].message)
            self.assertEqual(len(sml006), 1)
            self.assertIn("items is None", sml006[0].message)

    def test_sml007_cross_os_test_portability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "tests" / "test_sample_portability.py"
            sample.parent.mkdir(parents=True)
            sample.write_text(
                "import os\n"
                "import stat\n"
                "import sys\n"
                "from pathlib import Path\n"
                "\n"
                "def test_bad(self, p):\n"
                "    HookCommand(external_path=Path('/bad/script.sh'), cwd=Path('/tmp'))\n"
                "    p.chmod(p.stat().st_mode ^ 0o111)\n"
                "\n"
                "def test_good(self, p):\n"
                "    HookCommand(external_path=Path('/ok/script.sh').resolve(), cwd=self.root)\n"
                "    with self.assertRaises(ValueError):\n"
                "        HookCommand(external_path=Path('/expected_error.sh'))\n"
                "    if os.name != 'nt':\n"
                "        PackageContext(target_dir=Path('/posix/only'))\n"
                "    bit = stat.S_IWRITE if sys.platform == 'win32' else 0o111\n"
                "    p.chmod(p.stat().st_mode ^ bit)\n",
                encoding="utf-8",
            )
            findings = audit_mod.audit_python_file(sample, root, include_warnings=True)
            sml007 = [f for f in findings if f.rule_id == "SML007"]
            self.assertEqual(len(sml007), 3)
            self.assertTrue(any("/bad/script.sh" in f.message for f in sml007))
            self.assertTrue(any("/tmp" in f.message for f in sml007))
            self.assertTrue(any("0o111" in f.message for f in sml007))


if __name__ == "__main__":
    unittest.main()
