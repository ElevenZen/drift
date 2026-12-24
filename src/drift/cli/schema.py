from dataclasses import dataclass, field
from enum import Enum, auto
from typing import List, Optional, Dict, Any


class SourceType(Enum):
    """Specifies the data source for resolving argument completion candidates."""
    NONE = auto()             # Free-text or no completions
    DYNAMIC_PACKAGES = auto() # Evaluates package folders dynamically (tier-aware)
    DYNAMIC_HOOKS = auto()    # Built-in lifecycle hooks + read-only custom hooks from package TOML
    FIXED_CHOICES = auto()    # Set of predefined static Choice items
    FILES = auto()            # Filesystem files
    DIRECTORIES = auto()      # Filesystem directories


@dataclass(frozen=True)
class Choice:
    """Represents a discrete completion option with an interactive description hint."""
    value: str
    description: str


@dataclass
class OptionSpec:
    """Specification for a command option flag."""
    flags: List[str]                      # e.g., ["-m", "--method"]
    description: str                      # Help / hint text for interactive menus and help output
    takes_value: bool = False             # Whether the option expects an argument
    dest: Optional[str] = None            # Explicit attribute name in parsed namespace
    default: Any = None                   # Default value if not provided
    type: Optional[Any] = None            # Type converter (e.g. int)
    required: bool = False                # Whether this option flag is required
    action: Optional[str] = None          # Custom argparse action (e.g. "store_true")
    choices: List[Choice] = field(default_factory=list) # Predefined allowed values for this option
    is_directory: bool = False            # Whether the argument completes directories
    is_file: bool = False                 # Whether the argument completes files
    mutex_group: Optional[str] = None     # Name of mutually exclusive group if applicable


@dataclass
class PositionalSpec:
    """Specification for positional arguments of a command."""
    name: str                             # e.g., "package", "hook_name", "paths"
    description: str                      # Help / hint text for interactive menus and help output
    source_type: SourceType = SourceType.NONE
    choices: List[Choice] = field(default_factory=list) # Choices when source_type == FIXED_CHOICES or DYNAMIC_HOOKS
    nargs: Optional[str] = None           # Explicit nargs override (e.g. "?", "*", "+")
    default: Any = None                   # Default value if optional
    repeatable: bool = False              # True if accepts 1 or more / 0 or more arguments
    required: bool = True                 # True if at least 1 positional argument is mandatory
    allow_free_text: bool = False         # True if accepts free text or existing packages (e.g. `new`)
    package_tier: Optional[str] = None    # Tier hint for DYNAMIC_PACKAGES: 'source', 'render', 'install', 'auto_from', 'auto_from_all'
    extra_choices: List[Choice] = field(default_factory=list) # Extra static choices merged with DYNAMIC_PACKAGES (e.g. DEFAULT)


@dataclass
class CommandSpec:
    """Complete specification of a subcommand."""
    name: str
    description: str
    positionals: List[PositionalSpec] = field(default_factory=list)
    options: List[OptionSpec] = field(default_factory=list)
    hidden: bool = False


@dataclass
class CompletionSchema:
    """Root completion schema representing the entire CLI application."""
    cli_name: str
    description: str
    global_options: List[OptionSpec]
    commands: Dict[str, CommandSpec]


# =============================================================================
# Predefined Choice Registries with Documentation Hints
# =============================================================================

LIFECYCLE_HOOKS: List[Choice] = [
    Choice("probe", "Run pre-flight dynamic requirement probe"),
    Choice("prepare_source", "Run before reading source templates"),
    Choice("post_render", "Run after sandbox compilation"),
    Choice("pre_install", "Run before first-time installation"),
    Choice("post_install", "Run after successful first-time installation"),
    Choice("pre_update", "Run before update deployment"),
    Choice("post_update", "Run after successful update deployment"),
    Choice("pre_uninstall", "Run before uninstallation"),
    Choice("post_uninstall", "Run after uninstallation"),
    Choice("health", "Run runtime health check probe"),
]

HELP_TOPICS: List[Choice] = [
    Choice("overall", "High-level architectural model and loop overview"),
    Choice("quickstart", "5-minute walkthrough from init to deploy and adopt"),
    Choice("package", "Package structure, directory layouts, and configuration"),
    Choice("src", "Declarative source templates and dot-prefix rules"),
    Choice("render", "Sandbox rendering zone, compilers, and DAG pipelines"),
    Choice("env", "6-tier environment model, built-in facts, render/hook scoping, and OS rules"),
    Choice("hooks", "Lifecycle, custom, and Python hooks, Windows overrides, cwd, and timeout rules"),
    Choice("install", "State database mechanics, delta staging, and collision guards"),
    Choice("deploy", "End-to-end composite deployment pipeline, flags, and safeguards"),
    Choice("fcd", "Fully-Controlled Directories, wild file tracking, and adoption"),
    Choice("ignore", "PCRE ignore pattern rules and .drift_ignore mechanics"),
    Choice("drift_package.toml", "Package-level configuration reference"),
    Choice("drift_workspace.toml", "Workspace-level configuration reference"),
    Choice("workspace", "Multi-machine workflows, host profiling, and local overrides"),
    Choice("health", "Package runtime health check probes (drift health)"),
    Choice("rollback", "Transactional WAL rollback recovery and auto-rollback configuration"),
    Choice("clone", "Workspace cloning, bootstrap self-healing, and legacy migration"),
    Choice("faq", "Frequently asked questions and troubleshooting guides"),
]

INSTALL_METHODS: List[Choice] = [
    Choice("symlink", "Symlink-based deployment (ideal for user dotfiles)"),
    Choice("copy", "Direct physical copy deployment (ideal for system configs)"),
]

PACKAGE_TIERS: List[Choice] = [
    Choice("install", "Read hook from install/ directory (default)"),
    Choice("render", "Read compiled hook from render/ directory"),
    Choice("source", "Read and render hook from src/ directory"),
]

ROLLBACK_POLICIES: List[Choice] = [
    Choice("auto", "Automatically rollback if the failing package has auto_rollback = true (default)"),
    Choice("always", "Always rollback all batch packages upon any fatal installation failure"),
    Choice("yes", "Alias for 'always': always rollback all batch packages upon fatal failure"),
    Choice("never", "Never automatically rollback on failure"),
    Choice("no", "Alias for 'never': never automatically rollback on failure"),
]

SHELLS: List[Choice] = [
    Choice("bash", "GNU Bourne-Again Shell completion script"),
    Choice("zsh", "Z Shell completion script with rich descriptions"),
    Choice("fish", "Fish Shell declarative completion script"),
    Choice("nu", "Nushell custom completion script"),
    Choice("nushell", "Alias for 'nu': Nushell custom completion script"),
]

GLOBAL_OPTIONS: List[OptionSpec] = [
    OptionSpec(
        flags=["-C", "--directory"],
        description="Run as if drift was started in <directory> instead of current working directory",
        takes_value=True,
        is_directory=True
    ),
    OptionSpec(
        flags=["-v", "--verbose"],
        description="Enable verbose (DEBUG) logging output"
    ),
    OptionSpec(
        flags=["--json"],
        description="Output results in structured machine-readable JSON format"
    ),
    OptionSpec(
        flags=["--raw-errors"],
        dest="raw_errors",
        description="Bypass CLI error boundary to print raw exceptions and full stack trace"
    ),
    OptionSpec(
        flags=["--trace"],
        dest="trace",
        description="Enable trace/debug logging and bypass CLI error boundary for full stack traces"
    ),
]

# =============================================================================
# Movable Global Flags
# =============================================================================
# Global flags that can be specified anywhere on the command line:
# either before the subcommand (e.g. `drift -v deploy`) or after the subcommand
# (e.g. `drift deploy -v`, `drift deploy --json`).
MOVABLE_GLOBAL_FLAGS: List[str] = [
    "--json",
    "-v",
    "--verbose",
    "--raw-errors",
    "--trace",
]


def is_movable_global_option(opt: OptionSpec) -> bool:
    """Returns True if any flag of the option is designated as a movable global flag."""
    return any(flag in MOVABLE_GLOBAL_FLAGS for flag in opt.flags)


# =============================================================================
# Schema Factory
# =============================================================================

def build_completion_schema() -> CompletionSchema:
    """Builds and returns the authoritative Drift completion schema."""
    return CompletionSchema(
        cli_name="drift",
        description="drift: Decoupled Two-Stage Git-Backed Dotfiles Manager",
        global_options=GLOBAL_OPTIONS,
        commands={
            # =================================================================
            # High-Level User Commands (Ordered by Lifecycle)
            # =================================================================
            "clone": CommandSpec(
                name="clone",
                description="Clone a Git repository and automatically bootstrap/repair the Drift workspace",
                positionals=[
                    PositionalSpec(
                        name="git_url",
                        description="Remote or local Git repository URL/path",
                        source_type=SourceType.NONE,
                        required=True
                    ),
                    PositionalSpec(
                        name="destination",
                        description="Optional destination directory for the clone (defaults to repo name)",
                        source_type=SourceType.DIRECTORIES,
                        nargs="?",
                        default=None,
                        required=False
                    )
                ],
                options=[
                    OptionSpec(["-b", "--branch"], "Specific branch to clone", takes_value=True, default=None),
                    OptionSpec(
                        flags=["--depth"],
                        description="Create a shallow clone with a history truncated to the specified number of commits",
                        takes_value=True,
                        type=int,
                        default=None
                    ),
                    OptionSpec(
                        flags=["--no-repair"],
                        description="Skip automatic workspace database and repository repair after cloning"
                    ),
                ]
            ),
            "init": CommandSpec(
                name="init",
                description="Initialize a new drift workspace",
                positionals=[],
                options=[
                    OptionSpec(["-f", "--force"], "Force re-initialization and overwrite existing files"),
                ]
            ),
            "new": CommandSpec(
                name="new",
                description="Scaffold a new package directory and drift_package.toml",
                positionals=[
                    PositionalSpec(
                        name="package_name",
                        description="Name of the new package to create",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        required=True,
                        allow_free_text=True
                    )
                ],
                options=[
                    OptionSpec(["-f", "--force"], "Forcefully overwrite any existing config file inside the package"),
                    OptionSpec(
                        flags=["-t", "--target"],
                        description="Explicitly configure the deployment target directory inside drift_package.toml",
                        dest="target",
                        takes_value=True,
                        is_directory=True
                    ),
                    OptionSpec(
                        flags=["-m", "--method"],
                        description="Explicitly configure the installation method ('symlink' or 'copy') inside drift_package.toml",
                        dest="method",
                        takes_value=True,
                        choices=INSTALL_METHODS
                    ),
                ]
            ),
            "add": CommandSpec(
                name="add",
                description="Import files or folders from the system into a package (with dot-prefix translation)",
                positionals=[
                    PositionalSpec(
                        name="package_name",
                        description="Name of the package to add resources into",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        required=True
                    ),
                    PositionalSpec(
                        name="paths",
                        description="One or more file/folder paths to import",
                        source_type=SourceType.FILES,
                        nargs="+",
                        repeatable=True,
                        required=True
                    )
                ],
                options=[
                    OptionSpec(["-n", "--dry-run"], "Preview the import without making changes"),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass and do not execute package lifecycle hooks",
                        dest="no_hooks"
                    ),
                ]
            ),
            "enable": CommandSpec(
                name="enable",
                description="Enable package(s) in [packages.enable] of drift_workspace.toml (format-preserving edit)",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="One or more package names to enable (DEFAULT sets the default)",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="+",
                        repeatable=True,
                        required=True,
                        extra_choices=[Choice("DEFAULT", "Set default workspace package enablement policy")],
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["--local"],
                        description="Edit machine-local drift_workspace.local.toml instead (created if missing)",
                        dest="local"
                    ),
                    OptionSpec(["-n", "--dry-run"], "Preview the configuration change as a unified diff without writing"),
                ]
            ),
            "disable": CommandSpec(
                name="disable",
                description="Disable package(s) in [packages.enable] of drift_workspace.toml (does not uninstall)",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="One or more package names to disable (DEFAULT sets the default)",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="+",
                        repeatable=True,
                        required=True,
                        extra_choices=[Choice("DEFAULT", "Set default workspace package enablement policy")],
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["--local"],
                        description="Edit machine-local drift_workspace.local.toml instead (created if missing)",
                        dest="local"
                    ),
                    OptionSpec(["-n", "--dry-run"], "Preview the configuration change as a unified diff without writing"),
                ]
            ),
            "adopt": CommandSpec(
                name="adopt",
                description="Adopt active system drifts and incorporate them back into source templates",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to adopt specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False
                    )
                ],
                options=[
                    OptionSpec(["-i", "--interactive"], "Interactively reconcile each drifted file"),
                    OptionSpec(
                        flags=["--accept-conflicts"],
                        description="Apply conflicting patches, writing merge conflict markers directly into templates"
                    ),
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Force adoption even if the package source directory has uncommitted modifications"
                    ),
                    OptionSpec(
                        flags=["-n", "--dry-run"],
                        description="Simulate the adoption, previewing changes and conflict results"
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass and do not execute package lifecycle hooks",
                        dest="no_hooks"
                    ),
                    OptionSpec(
                        flags=["--no-render"],
                        description="Skip rendering source templates before adopting drifts",
                        dest="no_render",
                        mutex_group="render_mode",
                    ),
                    OptionSpec(
                        flags=["--with-render"],
                        description="Render source templates before adopting drifts (even in --dry-run mode)",
                        dest="with_render",
                        mutex_group="render_mode",
                    ),
                    OptionSpec(
                        flags=["--no-reverse-sync", "--no-sync"],
                        description="Skip reverse-syncing host changes into install/ before adopting drifts",
                        dest="no_reverse_sync"
                    ),
                ]
            ),
            "plan": CommandSpec(
                name="plan",
                description="Simulate full deployment workflow across all pipeline phases and preview planned actions without modifying system state.",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional specific package(s) to plan deployment for",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Simulate deployment bypassing all safeguards (includes --adhoc, --no-deps, host drift sentinel, and midway transaction locks)",
                        dest="force",
                    ),
                    OptionSpec(
                        flags=["--adhoc", "--ad-hoc"],
                        description="Allow planning disabled package(s) without enabling them in workspace config",
                        dest="adhoc",
                    ),
                    OptionSpec(
                        flags=["--gc"],
                        description="Preview garbage collection (uninstalling disabled/orphan packages and purging stale databases)",
                        dest="gc",
                    ),
                    OptionSpec(
                        flags=["-r", "--reinstall"],
                        description="Simulate full reinstallation of packages",
                        dest="reinstall",
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass package lifecycle hooks (default behavior in plan)",
                        dest="no_hooks",
                        mutex_group="hooks_mode",
                    ),
                    OptionSpec(
                        flags=["--with-hooks", "--with-hook"],
                        description="Execute Phase 1 lifecycle hooks (probe, prepare_source, post_render) during planning",
                        dest="with_hooks",
                        mutex_group="hooks_mode",
                    ),
                    OptionSpec(
                        flags=["--no-deps"],
                        description="Bypass missing package dependency errors",
                        dest="no_deps",
                    ),
                    OptionSpec(
                        flags=["-c", "--clean", "--no-cache"],
                        description="Bypass render cache and force clean re-rendering simulation",
                        dest="no_cache",
                    ),
                    OptionSpec(
                        flags=["-a", "--all", "--show-all"],
                        description="Show action details for all packages, including unchanged ones",
                        dest="show_all",
                    ),
                ],
            ),
            "deploy": CommandSpec(
                name="deploy",
                description="Sandbox-compiles, stages, and deploys declarative configuration templates to target hosts.",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional specific package(s) to deploy",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Forcefully deploy bypassing all safeguards (includes --adhoc, --no-deps, host drift sentinel, and midway transaction locks)"
                    ),
                    OptionSpec(
                        flags=["--adhoc", "--ad-hoc"],
                        description="Allow deploying disabled package(s) without enabling them in workspace config",
                        dest="adhoc",
                    ),
                    OptionSpec(
                        flags=["--gc"],
                        description="Run garbage collection after deployment to uninstall disabled or orphaned packages",
                        dest="gc",
                    ),
                    OptionSpec(
                        flags=["-r", "--reinstall"],
                        description="Force full reinstallation of all packages, bypassing stage change skipping",
                        dest="reinstall",
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass and do not execute package lifecycle hooks",
                        dest="no_hooks"
                    ),
                    OptionSpec(
                        flags=["--no-deps"],
                        description="Bypass missing required package dependency errors and proceed with deployment",
                        dest="no_deps"
                    ),
                    OptionSpec(
                        flags=["-c", "--clean", "--no-cache"],
                        description="Bypass render cache and force clean re-rendering of all files",
                        dest="no_cache"
                    ),
                    OptionSpec(
                        flags=["-n", "--dry-run"],
                        description="Simulate full deployment workflow and preview planned actions without modifying system state",
                        dest="dry_run",
                    ),
                    OptionSpec(
                        flags=["--rollback"],
                        description="Automatic rollback policy on fatal failure ('auto', 'always'/'yes', 'never'/'no')",
                        dest="rollback",
                        takes_value=True,
                        type=str,
                        choices=ROLLBACK_POLICIES,
                        default=None,
                    ),
                ]
            ),
            "health": CommandSpec(
                name="health",
                description="Run runtime health check probes on installed packages",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to check health specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                        package_tier="auto_from",
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-t", "--timeout"],
                        description="Custom execution timeout in seconds per probe, or -1 to disable timeout (default: package/workspace hook timeout, or unlimited)",
                        takes_value=True,
                        type=float,
                        default=None
                    ),
                    OptionSpec(
                        flags=["--from-tier", "--from"],
                        dest="from_tier",
                        description="Directory tier to load health probe from ('install', 'render', or 'source')",
                        takes_value=True,
                        type=str,
                        choices=PACKAGE_TIERS,
                        default="install"
                    ),
                ]
            ),
            "uninstall": CommandSpec(
                name="uninstall",
                description="Uninstall a package from the system and restore any backups",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="One or more package names to uninstall",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="+",
                        repeatable=True,
                        required=True,
                        package_tier="install",
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Force uninstallation bypassing all safeguards (includes --adhoc, --no-deps, and --remove-modified unless --keep-modified is set)"
                    ),
                    OptionSpec(
                        flags=["--keep-modified"],
                        description="Keep locally modified files or foreign symlinks on the host instead of aborting or removing them",
                        dest="keep_modified",
                        mutex_group="modified_mode",
                    ),
                    OptionSpec(
                        flags=["--remove-modified"],
                        description="Back up locally modified files or foreign symlinks to backup/<pkg>/deleted/ and remove them",
                        dest="remove_modified",
                        mutex_group="modified_mode",
                    ),
                    OptionSpec(
                        flags=["--adhoc", "--ad-hoc"],
                        description="Allow uninstalling enabled package(s) without disabling them in workspace config",
                        dest="adhoc",
                    ),
                    OptionSpec(["-n", "--dry-run"], "Preview uninstallation without making changes"),
                    OptionSpec(
                        flags=["--detach"],
                        description="Remove management relationship but keep configurations as actual physical files on host system"
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass and do not execute package lifecycle hooks",
                        dest="no_hooks"
                    ),
                    OptionSpec(
                        flags=["--no-deps"],
                        description="Bypass dependency checks and proceed with uninstallation even if remaining packages require this package",
                        dest="no_deps"
                    ),
                ]
            ),
            "rollback": CommandSpec(
                name="rollback",
                description="Rollback failed deployments and restore systems to the last committed clean state.",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to rollback specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                        package_tier="install",
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Force the rollback and skip failed interlock checking"
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass and do not execute package lifecycle hooks",
                        dest="no_hooks"
                    ),
                ]
            ),
            "status": CommandSpec(
                name="status",
                description="Audit and aggregate configuration status across active packages",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to audit specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-l", "--list"],
                        description="List installed packages and deployment info (skips render and compare)",
                        dest="list_only"
                    ),
                ]
            ),
            "diff": CommandSpec(
                name="diff",
                description="Visualize changes between configuration layers (Default: Pending Delta / Diff Δ)",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to diff specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-t", "--template"],
                        description="Visualize Template Evolution (Diff A: src -> render)",
                        mutex_group="diff_mode"
                    ),
                    OptionSpec(
                        flags=["-s", "--system"],
                        description="Visualize System Drift (Diff B: System -> install)",
                        mutex_group="diff_mode"
                    ),
                    OptionSpec(
                        flags=["-y", "--side-by-side"],
                        description="Show side-by-side comparison (Note: relies on git/diff capabilities)"
                    ),
                    OptionSpec(
                        flags=["--stat"],
                        description="Show concise summary of changes (diffstat)"
                    ),
                ]
            ),
            "gc": CommandSpec(
                name="gc",
                description="Identify and uninstall orphan packages (present in state but disabled in config)",
                positionals=[],
                options=[
                    OptionSpec(["-n", "--dry-run"], "Simulate the garbage collection without making changes"),
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Force garbage collection bypassing orphan uninstallation safeguards (includes --no-deps and --remove-modified unless --keep-modified is set)",
                        dest="force",
                    ),
                    OptionSpec(
                        flags=["--keep-modified"],
                        description="Keep locally modified files or foreign symlinks of orphan packages on the host instead of aborting or removing them",
                        dest="keep_modified",
                        mutex_group="modified_mode",
                    ),
                    OptionSpec(
                        flags=["--remove-modified"],
                        description="Back up locally modified files or foreign symlinks of orphan packages to backup/<pkg>/deleted/ and remove them",
                        dest="remove_modified",
                        mutex_group="modified_mode",
                    ),
                    OptionSpec(
                        flags=["--no-deps"],
                        description="Bypass dependency checks when uninstalling orphan packages",
                        dest="no_deps",
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass and do not execute package lifecycle hooks",
                        dest="no_hooks"
                    ),
                ]
            ),
            "repair": CommandSpec(
                name="repair",
                description="Repair missing, damaged, or partially-initialized components in the drift workspace.",
                positionals=[],
                options=[
                    OptionSpec(["-n", "--dry-run"], "Show repair actions without executing them"),
                ]
            ),
            "help": CommandSpec(
                name="help",
                description="Show overall model of drift and its detailed manual pages.",
                positionals=[
                    PositionalSpec(
                        name="topic",
                        description="Specific topic to display (use `drift help --list` to browse all topics)",
                        source_type=SourceType.FIXED_CHOICES,
                        choices=HELP_TOPICS,
                        nargs="?",
                        required=False
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-l", "--list"],
                        description="List all available help topics grouped by category",
                        action="store_true",
                        dest="list_topics",
                    ),
                    OptionSpec(
                        flags=["--raw"],
                        description="Print raw Markdown without terminal rendering or paging",
                        action="store_true",
                    ),
                ]
            ),
            "complete": CommandSpec(
                name="complete",
                description="Generate interactive shell tab-completion scripts for bash, zsh, fish, or nu",
                positionals=[
                    PositionalSpec(
                        name="shell",
                        description="Target shell (bash, zsh, fish, or nu/nushell). If omitted, automatically detects active shell from $SHELL / $NU_VERSION",
                        source_type=SourceType.FIXED_CHOICES,
                        choices=SHELLS,
                        nargs="?",
                        default=None,
                        required=False
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["--install", "-i"],
                        description="Install completion script directly into standard user completion directory on disk",
                        action="store_true"
                    )
                ]
            ),

            # =================================================================
            # Low-Level Control Commands (Ordered by Pipeline Lifecycle)
            # =================================================================
            "reverse-sync": CommandSpec(
                name="reverse-sync",
                description="(Low-Level) Synchronize changes from host system back to install/ state database",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to reverse-sync specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                        package_tier="install",
                    )
                ],
                options=[]
            ),
            "render": CommandSpec(
                name="render",
                description="(Low-Level) Render templates of a package or all enabled packages",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to render specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-c", "--clean", "--no-cache"],
                        description="Bypass render cache and force clean re-rendering of all files",
                        dest="no_cache"
                    ),
                    OptionSpec(
                        flags=["-n", "--dry-run"],
                        description="Simulate render planning and digestion without modifying filesystem or executing hooks",
                        dest="dry_run"
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass and do not execute package lifecycle hooks",
                        dest="no_hooks",
                        mutex_group="hooks_mode",
                    ),
                    OptionSpec(
                        flags=["--with-hooks", "--with-hook"],
                        description="Execute pre-flight requirement probes (probe) and dynamic source generators (prepare_source) during dry-run render planning",
                        dest="with_hooks",
                        mutex_group="hooks_mode",
                    ),
                ]
            ),
            "render-commit": CommandSpec(
                name="render-commit",
                description="(Low-Level) Stage and commit compiled render sandbox changes",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to commit specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                        package_tier="render",
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-m", "--message"],
                        description="Commit message",
                        takes_value=True,
                        required=True
                    ),
                ]
            ),
            "stage": CommandSpec(
                name="stage",
                description="(Low-Level) Stage compiled sandbox templates from render/ to install/ state database",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to stage specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                        package_tier="render",
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Force staging bypassing all safeguards (includes --no-deps, uncommitted install modifications, and midway transaction locks)"
                    ),
                    OptionSpec(
                        flags=["--no-deps"],
                        description="Bypass missing required package dependency errors and proceed with staging",
                        dest="no_deps"
                    ),
                    OptionSpec(
                        flags=["-n", "--dry-run"],
                        description="Simulate staging changes from render/ to install/ without modifying files or state registry",
                        dest="dry_run"
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Skip lifecycle hook pre-flight existence assertions during staging",
                        dest="no_hooks"
                    ),
                ]
            ),
            "apply": CommandSpec(
                name="apply",
                description="(Low-Level) Apply configurations from state database to active host system",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to apply specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                        package_tier="install",
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Force deployment bypassing all safeguards (includes --no-deps and midway transaction locks)"
                    ),
                    OptionSpec(
                        flags=["-n", "--dry-run"],
                        description="Simulate deployment planning without modifying host filesystem or executing hooks",
                    ),
                    OptionSpec(
                        flags=["-r", "--reinstall"],
                        description="Force full reinstallation, bypassing host change skipping (required to execute hooks when only non-deployable files changed)",
                        dest="reinstall",
                    ),
                    OptionSpec(
                        flags=["--no-hooks", "--no-hook"],
                        description="Bypass and do not execute package lifecycle hooks",
                        dest="no_hooks"
                    ),
                    OptionSpec(
                        flags=["--no-deps"],
                        description="Bypass missing required package dependency errors and proceed with deployment",
                        dest="no_deps"
                    ),
                    OptionSpec(
                        flags=["--rollback"],
                        description="Automatic rollback policy on fatal failure ('auto', 'always'/'yes', 'never'/'no')",
                        dest="rollback",
                        takes_value=True,
                        type=str,
                        choices=ROLLBACK_POLICIES,
                        default=None,
                    ),
                ]
            ),
            "install-commit": CommandSpec(
                name="install-commit",
                description="(Low-Level) Stage and commit install state directory changes",
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s) to commit specifically",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                        package_tier="install",
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-m", "--message"],
                        description="Commit message",
                        takes_value=True,
                        required=True
                    ),
                ]
            ),
            "hook": CommandSpec(
                name="hook",
                description="(Low-Level) Trigger a specific lifecycle or custom hook script for a single package",
                positionals=[
                    PositionalSpec(
                        name="package",
                        description="Package name to trigger hook for",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        required=True,
                        package_tier="auto_from_all",
                    ),
                    PositionalSpec(
                        name="hook_name",
                        description="Name of the lifecycle or custom hook to execute",
                        source_type=SourceType.DYNAMIC_HOOKS,
                        choices=LIFECYCLE_HOOKS,
                        required=True,
                        allow_free_text=True,
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["--from-tier", "--from"],
                        dest="from_tier",
                        description="Directory tier to load hook from ('install', 'render', or 'source')",
                        takes_value=True,
                        type=str,
                        choices=PACKAGE_TIERS,
                        default=None
                    ),
                ]
            ),
            "install": CommandSpec(
                name="install",
                description="(Didactic Guidance) 'drift install' is not a command; use 'drift deploy' or 'drift apply'",
                hidden=True,
                positionals=[
                    PositionalSpec(
                        name="packages",
                        description="Optional package name(s)",
                        source_type=SourceType.DYNAMIC_PACKAGES,
                        nargs="*",
                        repeatable=True,
                        required=False,
                    )
                ],
                options=[
                    OptionSpec(
                        flags=["-f", "--force"],
                        description="Ignored flag for command stub",
                    ),
                    OptionSpec(
                        flags=["-n", "--dry-run"],
                        description="Ignored flag for command stub",
                    ),
                ],
            ),
        }
    )
