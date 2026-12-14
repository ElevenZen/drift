"""Structured help documentation loading and terminal Markdown rendering for `drift help`.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    print_help_document(topic, raw=False, list_topics=False)
      ├── list_topics=True -> print(format_help_topics_list())
      ├── get_help_page(topic) -> resolve_help_topic(topic) -> pkgutil / help_docs/<topic>.md
      ├── Non-TTY or raw=True -> print(content) (pure raw Markdown for pipes / redirection)
      └── Interactive TTY ->
            1. _render_with_glow(content, file_path)  (if `glow` binary is on PATH; uses file path so TTY stdin stays attached)
            2. _render_with_rich(content)             (if `rich` is installed; `Console.pager(styles=...)` + `Markdown`)
            3. pydoc.pager(content)                   (zero-dependency stdlib fallback)

Layers (ordered bottom-up by dependency):
    Layer 1: Topic Registry, Grouping, Resolution & Markdown Content Loading
        - HELP_TOPIC_GROUPS, HELP_TOPIC_ALIASES, format_help_topics_list,
          resolve_help_topic, _resolve_help_file_path, get_help_page

    Layer 2: Interactive TTY Renderers & Entry Point
        - _render_with_glow, _render_with_rich, print_help_document
===============================================================================
"""

from itertools import chain, starmap
import os
import pydoc
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple

from ..utils.func_utils import choose

HELP_TOPIC_GROUPS: Tuple[Tuple[str, Tuple[Tuple[str, str], ...]], ...] = (
    (
        "Getting Started",
        (
            ("overall", "High-level 4-zone model and daily command overview"),
            ("quickstart", "5-minute walkthrough from init to deploy and adopt"),
            ("clone", "Workspace cloning, bootstrapping, and legacy migration"),
            ("package", "Package layout, symlink vs copy, and core capabilities"),
            ("workspace", "Multi-machine layout, local overrides, and secrets"),
        ),
    ),
    (
        "Core Workflow",
        (
            ("src", "Declarative source files, dot- prefixes, and templates"),
            ("render", "Sandbox compilation, custom engines, and caching"),
            ("install", "State database mechanics, staging, and drift apply"),
            ("deploy", "End-to-end drift deploy pipeline, flags, and guards"),
        ),
    ),
    (
        "Configuration & Scripting",
        (
            ("env", "6-tier environment model, built-in facts, and OS rules"),
            ("hooks", "Lifecycle, custom, and Python hooks, cwd, and timeouts"),
            ("drift_package.toml", "Package-level configuration reference"),
            ("drift_workspace.toml", "Workspace-level configuration reference"),
            ("fcd", "Fully-Controlled Directories and untracked file tracking"),
            ("ignore", ".drift_ignore PCRE syntax and filtering rules"),
        ),
    ),
    (
        "Safety & Troubleshooting",
        (
            ("health", "Runtime health check probes (drift health)"),
            ("rollback", "Transactional rollback and auto-rollback policy"),
            ("faq", "Troubleshooting recipes and terminal rendering tips"),
        ),
    ),
)


HELP_TOPIC_ALIASES = {
    # overall / architectural overview
    "overall": "overall",
    "overview": "overall",
    "all": "overall",
    "intro": "overall",
    "architecture": "overall",
    "arch": "overall",

    # 5-minute quickstart tutorial
    "quickstart": "quickstart",
    "start": "quickstart",
    "getting-started": "quickstart",
    "getting_started": "quickstart",
    "tutorial": "quickstart",
    "guide": "quickstart",
    "newbie": "quickstart",

    # package concept
    "package": "package",
    "packages": "package",
    "pkg": "package",
    "pkgs": "package",

    # src templates
    "src": "src",
    "source": "src",
    "templates": "src",
    "template": "src",

    # render sandbox
    "render": "render",
    "rendering": "render",
    "compile": "render",
    "compiler": "render",
    "engine": "render",
    "engines": "render",
    "sandbox": "render",

    # environment variables, built-in facts, and execution scoping
    "env": "env",
    "envs": "env",
    "environment": "env",
    "variables": "env",
    "vars": "env",
    "facts": "env",

    # install state database & apply primitive
    "install": "install",
    "staging": "install",
    "apply": "install",
    "state": "install",

    # composite deployment pipeline
    "deploy": "deploy",
    "deployment": "deploy",

    # fully controlled directories
    "fcd": "fcd",
    "fully_controlled_dirs": "fcd",
    "fully-controlled-dirs": "fcd",
    "controlled_dirs": "fcd",

    # ignore engine
    "ignore": "ignore",
    "drift_ignore": "ignore",
    ".drift_ignore": "ignore",
    "driftignore": "ignore",
    ".driftignore": "ignore",

    # drift_package.toml configuration reference
    "drift_package.toml": "drift_package_toml",
    "drift_package": "drift_package_toml",
    "drift_package_toml": "drift_package_toml",
    "drift-package.toml": "drift_package_toml",
    "drift-package": "drift_package_toml",
    "package_config": "drift_package_toml",
    "pkg_config": "drift_package_toml",
    "package-config": "drift_package_toml",
    "pkg-config": "drift_package_toml",
    "package.toml": "drift_package_toml",
    "pkg.toml": "drift_package_toml",

    # drift_workspace.toml global configuration reference
    "drift_workspace.toml": "drift_workspace_toml",
    "drift_workspace": "drift_workspace_toml",
    "drift_workspace_toml": "drift_workspace_toml",
    "drift-workspace.toml": "drift_workspace_toml",
    "drift-workspace": "drift_workspace_toml",
    "workspace_config": "drift_workspace_toml",
    "ws_config": "drift_workspace_toml",
    "workspace-config": "drift_workspace_toml",
    "ws-config": "drift_workspace_toml",
    "workspace.toml": "drift_workspace_toml",
    "ws.toml": "drift_workspace_toml",
    "drift.toml": "drift_workspace_toml",
    "drift_toml": "drift_workspace_toml",

    # workspace structure, multi-machine overrides, and secrets
    "workspace": "workspace",
    "ws": "workspace",
    "workspaces": "workspace",
    "overrides": "workspace",
    "secrets": "workspace",
    "secrets.env": "workspace",

    # lifecycle, custom, and dynamic Python hooks
    "hooks": "hooks",
    "hook": "hooks",
    "lifecycle": "hooks",
    "lifecycle_hooks": "hooks",
    "lifecycle-hooks": "hooks",
    "custom_hooks": "hooks",
    "custom-hooks": "hooks",
    "python": "hooks",
    "python_hooks": "hooks",
    "python-hooks": "hooks",
    "drift_workspace.py": "hooks",
    "drift_package.py": "hooks",

    # runtime health checks
    "health": "health",
    "check": "health",
    "checks": "health",
    "probe": "health",
    "probes": "health",

    # transactional rollback recovery and auto-rollback policy
    "rollback": "rollback",
    "auto_rollback": "rollback",
    "auto-rollback": "rollback",
    "wal": "rollback",
    "recovery": "rollback",

    # repository cloning and bootstrapping
    "clone": "clone",
    "cloning": "clone",
    "migration": "clone",
    "migrate": "clone",
    "bootstrap": "clone",

    # frequently asked questions and troubleshooting
    "faq": "faq",
    "troubleshooting": "faq",
    "troubleshoot": "faq",
    "qna": "faq",
    "questions": "faq",
}


def format_help_topics_list() -> str:
    """Formats the categorized directory of all built-in `drift help` topics."""
    def _format_group(title: str, entries: Tuple[Tuple[str, str], ...]) -> Tuple[str, ...]:
        rows: Tuple[str, ...] = tuple(
            starmap(lambda name, desc: f"  {name:<22} {desc}", entries)
        )
        return (f"{title}:", *rows, "")

    sections: Tuple[str, ...] = tuple(
        chain.from_iterable(starmap(_format_group, HELP_TOPIC_GROUPS))
    )
    return "\n".join((
        "Drift Offline Manual Topics (run `drift help <topic>`):",
        "",
        *sections,
        "Tip: pass `--raw` (or pipe stdout) to print unrendered Markdown.",
    ))


def resolve_help_topic(topic: Optional[str]) -> str:
    """Resolves a user-supplied topic name or alias to its canonical markdown filename stem."""
    if not topic:
        return "overall"
    topic_lower = topic.lower().strip()
    topic_file_name = HELP_TOPIC_ALIASES.get(topic_lower)
    if not topic_file_name:
        raise ValueError(
            f"Unknown help topic: '{topic}'.\n"
            "Available topics are: 'overall', 'quickstart', 'package', 'src', 'render', 'env', 'hooks', 'install', 'deploy', 'fcd', 'ignore', 'drift_package.toml' (or 'package_config'), 'drift_workspace.toml' (or 'workspace_config'), 'workspace', 'health', 'rollback', 'clone', 'faq'.\n"
            "Run 'drift help --list' to browse topics by category."
        )
    return topic_file_name


def _resolve_help_file_path(topic_file_name: str) -> Path:
    """Returns the on-disk path to a bundled markdown manual under `help_docs/`."""
    return Path(__file__).resolve().parent / "help_docs" / f"{topic_file_name}.md"


def get_help_page(topic: Optional[str]) -> str:
    """Returns the Markdown content matching the requested help topic dynamically from markdown files."""
    topic_file_name = resolve_help_topic(topic)

    # Try pkgutil first (supports zipapp and installed packages)
    try:
        import pkgutil
        data = pkgutil.get_data("drift.cli", f"help_docs/{topic_file_name}.md")
        if data is not None:
            return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (ImportError, OSError, LookupError):
        pass

    md_file_path = _resolve_help_file_path(topic_file_name)
    if not md_file_path.exists():
        raise FileNotFoundError(f"Help file not found at: {md_file_path.as_posix()}")

    return md_file_path.read_text(encoding="utf-8")


def _render_with_glow(content: str, file_path: Optional[Path] = None) -> bool:
    """Renders help Markdown via `glow -p <file>` when available, keeping TTY stdin open for paging and theme detection."""
    glow_bin = shutil.which("glow")
    if not glow_bin:
        return False

    try:
        if file_path is not None and file_path.is_file():
            res = subprocess.run([glow_bin, "-p", os.fspath(file_path)], check=False)
            return res.returncode == 0
        with tempfile.TemporaryDirectory(prefix="drift_help_") as tmp_dir:
            tmp_md = Path(tmp_dir) / "help.md"
            tmp_md.write_text(content, encoding="utf-8")
            res = subprocess.run([glow_bin, "-p", os.fspath(tmp_md)], check=False)
            return res.returncode == 0
    except OSError:
        return False


def _render_with_rich(content: str) -> bool:
    """Renders help Markdown via Rich's `Markdown` + `Console.pager`, returning False when Rich is unavailable."""
    try:
        from rich.console import Console
        from rich.markdown import Markdown
    except ImportError:
        return False

    use_styles = choose(
        sys.platform == "win32",
        bool(os.environ.get("PAGER") or shutil.which("less")),
        True,
    )
    console = Console()
    with console.pager(styles=use_styles):
        console.print(Markdown(content))
    return True


def print_help_document(
    topic: Optional[str] = None,
    raw: bool = False,
    list_topics: bool = False,
) -> None:
    """Retrieves and displays the requested help manual (or categorized topic directory when `list_topics=True`)."""
    if list_topics:
        print(format_help_topics_list())
        return

    try:
        topic_file_name = resolve_help_topic(topic)
        content = get_help_page(topic)
    except Exception as e:
        print(f"❌ [ERROR] {e}", file=sys.stderr)
        sys.exit(1)

    if raw or not sys.stdout.isatty():
        print(content)
        return

    md_path = _resolve_help_file_path(topic_file_name)
    if _render_with_glow(content, file_path=md_path):
        return
    if _render_with_rich(content):
        return
    pydoc.pager(content)

