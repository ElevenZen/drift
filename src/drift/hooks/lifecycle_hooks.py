"""Package lifecycle and custom hooks execution, JIT command resolution, and source template compilation.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Source-Tier Compilation & Execution (execute_source_hook_spec -> compile_source_hook_spec)
       ├─ Rebinds `spec` to source context (`_rebind_spec_to_source_context`) and
       │    short-circuits immediately when `exec_flags.no_hooks` is True.
       ├─ Short-circuits dry-run via `_dry_run_skip_hook_spec` (using `_build_base_hook_env`
       │    for PATH binary preflight without mutating `os.environ`) for hooks not in
       │    `DRY_RUN_ENABLED_HOOKS`.
       ├─ Enters `hooks.render_sandbox(enabled=exec_flags.dry_run, render_cache=render_cache)`
       │    to isolate dry-run compilation.
       ├─ Calls `compile_source_hook_spec`: validates internal source hook files via
       │    `assert_valid_hook_file`, renders `drift_hooks/` via `render_hooks()`, and
       │    rebinds `INTERNAL_SCRIPT` commands via `_bind_compiled_source_command`.
       └─ Delegates to `execute_hook_spec(compiled_spec, flags=exec_flags)`.

    2. Modular Spec Execution (execute_hook_spec)
       ├─ Stage 1: Fast-path `no_hooks` skip -> builds pure in-memory `(base_env, secret_keys)`
       │           via `_build_base_hook_env` (zero `os.environ` mutation) -> dry-run gating
       │           (`_dry_run_skip_hook_spec` for non-`DRY_RUN_ENABLED_HOOKS`).
       ├─ Stage 2: Builds Tier 2.5 (filtered non-interactive defaults) & Tier 2
       │           (`drift_hook`, `drift_non_interactive`, `drift_hook_name`,
       │           `drift_hook_tier`) runtime envs via `_build_hook_runtime_envs`,
       │           merging `exec_env = merge_env_dicts(base_env, env_injections)`.
       ├─ Stage 3: Executes HookCommands sequentially under a shared timeout countdown
       │           passing explicit `env=exec_env` and `mask_env_keys=secret_keys`
       │           (_execute_single_hook_command -> resolve_execution_command -> execute_hook_command).
       └─ Stage 4: Assembles HookResult(steps=...) or handles terminal step failure (_handle_hook_spec_failure).

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Execution Control Flags, Interpreter Dispatch & JIT Command Resolution
        _default_hook_output_encoding, HookExecFlags, resolve_options_hook_flags
        build_hook_execution_command_win32, _parse_shebang_args,
        build_hook_execution_command_posix, build_hook_execution_command
        execute_hook_command, assert_valid_hook_file, resolve_execution_command

    Layer 2: Failure Diagnostics & Modular Spec Runner
        HookFailureDetails, _extract_hook_failure_details, _format_hook_error_message
        _fallback_command_target, _build_unresolvable_step_result
        _preflight_check_command, _dry_run_skip_hook_spec, _build_base_hook_env,
        _build_hook_runtime_envs, _execute_single_hook_command
        _handle_hook_spec_failure, execute_hook_spec

    Layer 3: Source-Tier On-the-Fly Compilation & Execution
        _rebind_command_preserving_cwd, _bind_compiled_source_command, _rebind_spec_to_source_context
        compile_source_hook_spec, execute_source_hook_spec
===============================================================================
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
import locale
import logging
import os
from pathlib import Path, PureWindowsPath
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union, TYPE_CHECKING

if TYPE_CHECKING:
    from ..config.workspace_config import SettingsConfig
    from ..render.render_cache import RenderCache

from ..config.package_context import PackageContext
from ..config.package_hooks import HookCommand, HookCommandKind, HookSpec, PackageHooks
from ..core.constants import (
    DEFAULT_HOOK_COMMON_ENVS,
    DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS,
    DRY_RUN_ENABLED_HOOKS,
    PackageTier,
)
from ..core.exceptions import (
    HookBinaryMissingError,
    HookExecutionError,
    HookMissingError,
    mark_logged,
)
from ..models import CommandStepResult, HookResult
from ..utils.env_utils import canonical_env_key, get_env_path_value, merge_env_dicts, normalize_env_dict
from ..utils.func_utils import branch, choose, star_filter, when_none, when_not_none
from ..utils.path_utils import as_posix, as_windows
from ..utils.process_utils import decode_process_stream, run_command

logger = logging.getLogger(__name__)


# =============================================================================
# Layer 1: Execution Control Flags, Interpreter Dispatch & JIT Command Resolution
# =============================================================================

def _default_hook_output_encoding() -> str:
    return locale.getpreferredencoding(False) or "utf-8"


@dataclass
class HookExecFlags:
    """Execution control flags for lifecycle and custom hooks.

    Attributes:
        no_hooks: When True, skips hook execution and returns a SKIPPED HookResult.
        streaming: When True, streams stdout and stderr in real time.
        inject_non_interactive_envs: When True, injects non-interactive environment
            variables (e.g. PAGER=cat, CI=true) into the hook environment.
        raise_on_error: When True, raises HookExecutionError if hook fails or times out.
        load_envs: When True, loads package-defined environments and secrets.
        output_encoding: Text encoding used to decode hook stdout and stderr streams.
    """
    no_hooks: bool = False
    streaming: bool = True
    inject_non_interactive_envs: bool = True
    raise_on_error: bool = True
    load_envs: bool = True
    no_cache: bool = False
    dry_run: bool = False
    output_encoding: str = field(default_factory=_default_hook_output_encoding)

    def __new__(cls, *args: Any, **kwargs: Any) -> "HookExecFlags":
        instance = super().__new__(cls)
        init_fields = [f.name for f in fields(cls) if f.init]
        instance._explicit_fields = frozenset(init_fields[: len(args)]) | frozenset(kwargs.keys())
        return instance

    def __post_init__(self) -> None:
        if not self.output_encoding:
            self.output_encoding = _default_hook_output_encoding()
            self._explicit_fields = self._explicit_fields - {"output_encoding"}
        elif isinstance(self.output_encoding, str) and self.output_encoding.strip().lower() == "system":
            self.output_encoding = _default_hook_output_encoding()

    def explicit_dict(self) -> Dict[str, Any]:
        """Returns a dictionary containing only the fields explicitly provided at initialization."""
        return {name: getattr(self, name) for name in self._explicit_fields}

    def with_overrides(self, **changes: Any) -> "HookExecFlags":
        """Returns a rebound HookExecFlags applying `changes` while preserving `_explicit_fields`."""
        valid_fields = {f.name for f in fields(self) if f.init}
        unknown = set(changes) - valid_fields
        if unknown:
            raise TypeError(f"Unknown HookExecFlags field(s): {', '.join(sorted(unknown))}")
        explicit = self.explicit_dict()
        if all(k in explicit and explicit[k] == v for k, v in changes.items()):
            return self
        return type(self)(**(explicit | changes))

    @classmethod
    def resolve(
        cls,
        flags: Optional["HookExecFlags"] = None,
        settings: Optional["SettingsConfig"] = None,
        fallback: Optional["HookExecFlags"] = None,
        override: Optional["HookExecFlags"] = None,
    ) -> "HookExecFlags":
        """Merges three layers of hook flags: fallback (settings + fallback) < flags (normal) < override."""
        settings_dict: Dict[str, Any] = when_none(
            when_not_none(
                settings,
                lambda s: {
                    "inject_non_interactive_envs": s.hook_inject_non_interactive_envs,
                    "output_encoding": s.hook_output_encoding,
                },
            ),
            dict,
        )
        fallback_dict = when_none(when_not_none(fallback, lambda f: f.explicit_dict()), dict)
        normal_dict = when_none(when_not_none(flags, lambda f: f.explicit_dict()), dict)
        override_dict = when_none(when_not_none(override, lambda f: f.explicit_dict()), dict)
        return cls(**(settings_dict | fallback_dict | normal_dict | override_dict))


def resolve_options_hook_flags(
    flags: Optional[HookExecFlags] = None,
    *,
    settings: Optional["SettingsConfig"] = None,
    dry_run: bool = False,
    no_cache: bool = False,
    fallback_no_hooks: Optional[bool] = None,
) -> HookExecFlags:
    """Shared HookExecFlags resolver for *Options models.

    Propagates `dry_run=True` and `no_cache=True` without clobbering explicit caller `flags`
    when an option's boolean is left at its `False` default.
    """
    fallback = branch(
        fallback_no_hooks is not None,
        lambda: HookExecFlags(no_hooks=bool(fallback_no_hooks)),
        lambda: None,
    )
    override = branch(
        dry_run and no_cache,
        lambda: HookExecFlags(dry_run=True, no_cache=True),
        dry_run,
        lambda: HookExecFlags(dry_run=True),
        no_cache,
        lambda: HookExecFlags(no_cache=True),
        lambda: None,
    )
    return HookExecFlags.resolve(
        flags,
        settings=settings,
        fallback=fallback,
        override=override,
    )


def build_hook_execution_command_win32(hook_path: Path) -> List[str]:
    """Generates Windows invocation command based on file extension."""
    ext = hook_path.suffix.lower()
    win_hook = as_windows(hook_path)
    if ext == ".exe":
        return [win_hook]
    if ext == ".ps1":
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", win_hook]
    if ext in (".bat", ".cmd"):
        return ["cmd.exe", "/c", win_hook]
    if ext == ".py":
        return [sys.executable, win_hook]
    if ext == ".nu":
        return ["nu.exe", win_hook]
    if ext in (".sh", ".bash"):
        # Convert path to forward slashes for the Unix argument convention of bash,
        # preventing Windows backslashes from being treated as shell escape sequences (e.g. \n, \t).
        return ["bash.exe", PureWindowsPath(win_hook).as_posix()]
    if ext == ".zsh":
        return ["zsh.exe", PureWindowsPath(win_hook).as_posix()]
    if ext == ".fish":
        return ["fish.exe", PureWindowsPath(win_hook).as_posix()]
    return [win_hook]


def _parse_shebang_args(hook_path: Path) -> Optional[List[str]]:
    """Extracts shebang interpreter arguments from the script's first line if present."""
    try:
        with hook_path.open("r", encoding="utf-8", errors="ignore") as f:
            first_line = f.readline().strip()
            if first_line.startswith("#!"):
                shebang = first_line[2:].strip()
                args = shlex.split(shebang)
                if args:
                    return args
    except (OSError, ValueError) as exc:
        logger.debug(f"Could not parse shebang from '{hook_path.as_posix()}': {exc}")
    return None


_POSIX_SCRIPT_INTERPRETERS: Dict[str, Callable[[], Tuple[str, ...]]] = {
    ".sh": lambda: ("/bin/bash",),
    ".bash": lambda: ("/bin/bash",),
    ".zsh": lambda: ("/usr/bin/env", "zsh"),
    ".fish": lambda: ("/usr/bin/env", "fish"),
    ".nu": lambda: ("/usr/bin/env", "nu"),
    ".py": lambda: (sys.executable,),
}


def build_hook_execution_command_posix(
    hook_path: Path,
    package_name: str = "",
    hook_name: str = "",
) -> List[str]:
    """Generates POSIX invocation command based on permissions, shebang, and file extension."""
    try:
        is_exec = bool(hook_path.stat().st_mode & 0o111)
    except OSError:
        is_exec = True

    posix_hook = as_posix(hook_path)
    ext = hook_path.suffix.lower()
    interpreter_factory = _POSIX_SCRIPT_INTERPRETERS.get(ext)
    if is_exec:
        if interpreter_factory is not None and hook_path.is_file() and _parse_shebang_args(hook_path) is None:
            return [*interpreter_factory(), posix_hook]
        return [posix_hook]

    # If not executable on disk, honor explicit shebang first without mutating disk permissions
    shebang_args = _parse_shebang_args(hook_path)
    if shebang_args:
        return [*shebang_args, posix_hook]

    if interpreter_factory is not None:
        return [*interpreter_factory(), posix_hook]

    supported_exts = ", ".join(sorted(_POSIX_SCRIPT_INTERPRETERS))
    hook_ctx = choose(
        bool(hook_name and package_name),
        f" for hook '{hook_name}' in package '{package_name}'",
        bool(hook_name),
        f" for hook '{hook_name}'",
        "",
    )
    raise HookExecutionError(
        package=package_name,
        hook_name=hook_name,
        message=(
            f"Cannot determine how to execute non-executable hook file '{posix_hook}'{hook_ctx}: "
            f"file is missing executable permissions (+x), has no '#!' shebang, and does not use a "
            f"recognized script extension ({supported_exts})."
        ),
    )


def build_hook_execution_command(
    hook_path: Path,
    package_name: str = "",
    hook_name: str = "",
) -> List[str]:
    """Generates cross-platform invocation command based on file extension, shebang, permissions, and OS."""
    return branch(
        sys.platform == "win32",
        lambda: build_hook_execution_command_win32(hook_path),
        lambda: build_hook_execution_command_posix(
            hook_path,
            package_name=package_name,
            hook_name=hook_name,
        ),
    )


def execute_hook_command(
    cmd: List[str],
    cwd: Path,
    timeout_seconds: Optional[Union[int, float]] = None,
    streaming: bool = True,
    encoding: str = "utf-8",
    env: Optional[Mapping[str, str]] = None,
    mask_env_keys: Iterable[str] = (),
) -> subprocess.CompletedProcess:
    """Executes a lifecycle hook command in user space with explicit subprocess env, timeout, and output encoding."""
    subprocess_env = when_not_none(
        env,
        lambda m: branch(isinstance(m, dict), lambda: m, lambda: dict(m)),
    )
    return run_command(
        cmd,
        cwd=cwd,
        text=True,
        encoding=encoding,
        timeout=timeout_seconds,  # type: ignore[arg-type]
        streaming=streaming,
        env=subprocess_env,
        mask_env_keys=mask_env_keys,
    )


def assert_valid_hook_file(
    hook_path: Optional[Path],
    package_name: str,
    hook_name: str,
) -> Path:
    """Validates that a resolved hook path exists and is a regular file.

    Raises:
        HookMissingError: If the hook file does not exist or is not a regular file.
    """
    path_str = when_not_none(hook_path, as_posix)
    if not hook_path or not hook_path.exists():
        err_msg = f"Lifecycle hook file specified for '{hook_name}' in package '{package_name}' not found: {path_str}"
        logger.error(err_msg)
        raise mark_logged(
            HookMissingError(err_msg, packages=[package_name], hook_name=hook_name, hook_file=hook_path)
        )
    if not hook_path.is_file():
        err_msg = f"Lifecycle hook path specified for '{hook_name}' in package '{package_name}' is not a regular file: {path_str}"
        logger.error(err_msg)
        raise mark_logged(
            HookMissingError(err_msg, packages=[package_name], hook_name=hook_name, hook_file=hook_path)
        )
    return hook_path


def resolve_execution_command(
    cmd: HookCommand,
    hook_name: str,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Path, List[str]]:
    """Validates executable existence at runtime and builds (executable_path, execution_command)."""
    pkg = cmd.ctx.package_name
    if cmd.kind in (HookCommandKind.INTERNAL_SCRIPT, HookCommandKind.EXTERNAL_SCRIPT):
        target_path = assert_valid_hook_file(
            hook_path=cmd.script_path,
            package_name=pkg,
            hook_name=hook_name,
        )
        base_cmd = build_hook_execution_command(
            target_path,
            package_name=pkg,
            hook_name=hook_name,
        )
        return target_path, [*base_cmd, *cmd.args]

    if cmd.kind != HookCommandKind.SYSTEM_BINARY:
        raise ValueError(f"Unsupported HookCommandKind: {cmd.kind!r}")
    assert cmd.binary_name is not None
    path_env = when_not_none(env, get_env_path_value)
    which_res = shutil.which(cmd.binary_name, path=path_env)
    if which_res is None:
        err_msg = (
            f"Lifecycle hook '{hook_name}' in package '{pkg}' requires command "
            f"'{cmd.binary_name}' on PATH, but it was not found."
        )
        logger.error(err_msg)
        raise mark_logged(
            HookBinaryMissingError(
                err_msg,
                binary_name=cmd.binary_name,
                packages=[pkg],
                hook_name=hook_name,
            )
        )

    resolved_bin = Path(which_res)
    base_cmd = branch(
        sys.platform == "win32",
        lambda: build_hook_execution_command_win32(resolved_bin),
        lambda: [as_posix(resolved_bin)],
    )
    return resolved_bin, [*base_cmd, *cmd.args]


# =============================================================================
# Layer 2: Failure Diagnostics & Modular Spec Runner
# =============================================================================

@dataclass(frozen=True)
class HookFailureDetails:
    """Diagnostic details extracted from a hook execution failure or timeout."""
    exit_code: int
    stdout: str
    stderr: str


def _extract_hook_failure_details(
    exc: Union[subprocess.TimeoutExpired, subprocess.CalledProcessError, Exception],
    encoding: str = "utf-8",
) -> HookFailureDetails:
    """Extracts exit code, stdout, and stderr from a subprocess failure."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return HookFailureDetails(
            exit_code=124,
            stdout=decode_process_stream(
                getattr(exc, "stdout", None) or getattr(exc, "output", None),
                encoding=encoding,
            ),
            stderr=decode_process_stream(getattr(exc, "stderr", None), encoding=encoding),
        )
    if isinstance(exc, subprocess.CalledProcessError):
        return HookFailureDetails(
            exit_code=exc.returncode,
            stdout=decode_process_stream(exc.stdout, encoding=encoding),
            stderr=decode_process_stream(exc.stderr, encoding=encoding),
        )
    return HookFailureDetails(
        exit_code=1,
        stdout="",
        stderr="",
    )


def _format_hook_error_message(
    headline: str,
    cmd: List[str],
    stdout_str: str,
    stderr_str: str,
) -> str:
    """Formats a detailed multiline error message for hook failures."""
    err_msg = (
        f"{headline}\n"
        f"Command: {shlex.join(cmd)}\n"
    )
    if stdout_str.strip():
        err_msg += f"Stdout:\n{stdout_str.strip()}\n"
    if stderr_str.strip():
        err_msg += f"Stderr:\n{stderr_str.strip()}\n"
    return err_msg


def _fallback_command_target(cmd: HookCommand) -> Path:
    """Returns `cmd.script_path` when available, falling back to `Path(cmd.binary_name or '')`."""
    return when_none(cmd.script_path, lambda: Path(cmd.binary_name or ""))


def _build_unresolvable_step_result(cmd: HookCommand, exc: Union[HookExecutionError, HookMissingError]) -> CommandStepResult:
    """Builds a canonical exit-126 CommandStepResult when command/interpreter resolution fails."""
    return CommandStepResult(
        executable_path=_fallback_command_target(cmd),
        command=(cmd.display_command,),
        cwd=cmd.cwd,
        exit_code=126,
        duration_ms=0.0,
        stderr=getattr(exc, "message", str(exc)),
        error=exc,
    )


def _preflight_check_command(
    cmd: HookCommand,
    spec: HookSpec,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[CommandStepResult]:
    """Validates a single HookCommand in dry-run mode, returning a failed CommandStepResult on non-executable script error."""
    try:
        if cmd.is_internal and cmd.tier == PackageTier.SOURCE:
            src_match = cmd.resolve_source_match()
            if src_match is not None and src_match.engine is not None:
                # Templated source hooks compile to .drift/hooks/<relpath> with 0o755 mode at execution time;
                # verify the raw template file exists rather than checking +x / extension on the uncompiled suffix.
                assert_valid_hook_file(
                    hook_path=src_match.path,
                    package_name=cmd.ctx.package_name,
                    hook_name=spec.hook_name,
                )
                return None
        resolve_execution_command(cmd=cmd, hook_name=spec.hook_name, env=env)
        return None
    except (HookExecutionError, HookMissingError) as exc:
        return _build_unresolvable_step_result(cmd, exc)


def _dry_run_skip_hook_spec(
    spec: HookSpec,
    exec_flags: HookExecFlags,
    env: Optional[Mapping[str, str]] = None,
) -> HookResult:
    """Validates pre-flight-enabled commands in dry-run mode and returns a SKIPPED HookResult (or handles fatal errors)."""
    checked_cmds = filter(lambda cmd: cmd.is_internal or spec.preflight_check, spec.commands)
    failures: Tuple[CommandStepResult, ...] = tuple(
        filter(None, map(lambda cmd: _preflight_check_command(cmd, spec, env=env), checked_cmds))
    )
    if failures:
        return _handle_hook_spec_failure(spec, failures, exec_flags=exec_flags)
    logger.info(f"🪝  [DRY-RUN] Would run hook: {spec.hook_name} ({spec.ctx.package_name}) -> {spec.display_command}")
    return HookResult.skipped_spec(spec)


def _build_base_hook_env(
    spec: HookSpec,
    exec_flags: HookExecFlags,
) -> Tuple[Dict[str, str], FrozenSet[str]]:
    """Builds the base subprocess environment dict and secret mask keys without mutating os.environ."""
    if exec_flags.load_envs:
        impact = spec.ctx.env_resolve.impact
        return impact.full_env(os.environ), impact.secret_keys
    return normalize_env_dict(os.environ), frozenset()


def _build_hook_runtime_envs(spec: HookSpec, exec_flags: HookExecFlags) -> Dict[str, str]:
    """Constructs Tier 2.5 (filtered non-interactive defaults) and Tier 2 (runtime hook facts) env vars."""
    # Filter out Tier 2.5 external non-interactive defaults overridden by effective [env.override] keys
    # (DEFAULT_HOOK_COMMON_ENVS are always injected unconditionally below).
    override_canon: FrozenSet[str] = frozenset(map(canonical_env_key, spec.ctx.override_env_keys))
    ext_envs = branch(
        exec_flags.inject_non_interactive_envs,
        lambda: dict(star_filter(
                lambda k, _v: canonical_env_key(k) not in override_canon,
                DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS.items(),
            )),
        dict,
    )
    runtime_facts = {
        **DEFAULT_HOOK_COMMON_ENVS,
        "drift_hook_name": spec.hook_name,
        "drift_hook_tier": spec.tier.value,
    }
    return merge_env_dicts(ext_envs, runtime_facts)


def _execute_single_hook_command(
    cmd: HookCommand,
    spec: HookSpec,
    exec_flags: HookExecFlags,
    remaining_timeout: Optional[float],
    env: Optional[Mapping[str, str]] = None,
    mask_env_keys: Iterable[str] = (),
) -> CommandStepResult:
    """Resolves, validates, and runs a single HookCommand, returning its self-contained CommandStepResult."""
    cmd_cwd = cmd.cwd
    from ..utils.path_utils import check_is_absolute_path

    if not check_is_absolute_path(cmd_cwd):
        raise ValueError(f"Working directory '{cmd_cwd.as_posix()}' must be absolute.")
    if remaining_timeout is not None and remaining_timeout <= 0:
        fallback_target = _fallback_command_target(cmd)
        fallback_cmd = (fallback_target.as_posix(), *cmd.args)
        return CommandStepResult(
            executable_path=fallback_target,
            command=fallback_cmd,
            cwd=cmd_cwd,
            exit_code=124,
            duration_ms=0.0,
            timed_out=True,
            error=subprocess.TimeoutExpired(cmd=list(fallback_cmd), timeout=when_none(spec.timeout, 0.0)),
        )

    try:
        executable_path, exec_cmd = resolve_execution_command(cmd=cmd, hook_name=spec.hook_name, env=env)
    except HookExecutionError as exc:
        return _build_unresolvable_step_result(cmd, exc)

    encoding = exec_flags.output_encoding
    step_start = time.perf_counter()
    try:
        proc = execute_hook_command(
            cmd=exec_cmd,
            cwd=cmd_cwd,
            timeout_seconds=remaining_timeout,
            streaming=exec_flags.streaming,
            encoding=encoding,
            env=env,
            mask_env_keys=mask_env_keys,
        )
        duration_ms = (time.perf_counter() - step_start) * 1000
        return CommandStepResult(
            executable_path=executable_path,
            command=tuple(exec_cmd),
            cwd=cmd_cwd,
            exit_code=when_none(when_not_none(proc, lambda p: p.returncode), 0),
            duration_ms=duration_ms,
            stdout=when_none(when_not_none(proc, lambda p: p.stdout), ""),
            stderr=when_none(when_not_none(proc, lambda p: p.stderr), ""),
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        duration_ms = (time.perf_counter() - step_start) * 1000
        details = _extract_hook_failure_details(exc=exc, encoding=encoding)
        return CommandStepResult(
            executable_path=executable_path,
            command=tuple(exec_cmd),
            cwd=cmd_cwd,
            exit_code=details.exit_code,
            duration_ms=duration_ms,
            stdout=details.stdout,
            stderr=details.stderr,
            timed_out=isinstance(exc, subprocess.TimeoutExpired),
            error=exc,
        )


def _handle_hook_spec_failure(
    spec: HookSpec,
    steps: Sequence[CommandStepResult],
    exec_flags: HookExecFlags,
) -> HookResult:
    """Formats diagnostics from all failed steps in `steps` and raises HookExecutionError or returns FAILED HookResult."""
    pkg = spec.ctx.package_name
    hook_name = spec.hook_name
    if not steps:
        raise ValueError(f"_handle_hook_spec_failure requires at least one step for hook '{hook_name}'.")
    failed_steps = tuple(filter(lambda s: not s.is_success, steps))
    reported_steps: Tuple[CommandStepResult, ...] = branch(
        bool(failed_steps),
        lambda: failed_steps,
        lambda: (steps[-1],),
    )

    def _format_step(step: CommandStepResult) -> str:
        timeout_str = when_none(
            when_not_none(spec.timeout, lambda t: f"{t:g} seconds"),
            "configured timeout",
        )
        headline = branch(
            step.timed_out,
            lambda: f"Lifecycle hook '{hook_name}' for package '{pkg}' timed out after {timeout_str}.",
            lambda: f"Lifecycle hook '{hook_name}' for package '{pkg}' failed with exit code {step.exit_code}.",
        )
        return _format_hook_error_message(
            headline=headline,
            cmd=list(step.command),
            stdout_str=step.stdout,
            stderr_str=step.stderr,
        )

    err_msg = "\n".join(map(_format_step, reported_steps))
    primary_failed = reported_steps[-1]
    logger.error(err_msg)

    if exec_flags.raise_on_error:
        raise mark_logged(
            HookExecutionError(
                package=pkg,
                hook_name=hook_name,
                message=err_msg,
                is_fatal=spec.is_fatal,
                exit_code=primary_failed.exit_code,
            )
        ) from primary_failed.error

    return HookResult(
        package=pkg,
        hook_name=hook_name,
        tier=spec.tier,
        package_tier_dir=spec.pkg_tier_dir,
        status="FAILED",
        steps=list(steps),
        error_message=err_msg,
    )


def execute_hook_spec(
    spec: HookSpec,
    flags: Optional[HookExecFlags] = None,
) -> HookResult:
    """Executes all commands in a HookSpec sequentially with explicit subprocess env and a shared timeout budget."""
    exec_flags = HookExecFlags.resolve(flags)

    # Stage 1: Fast-path skip & dry-run gating (resolving PATH binaries against base_env without mutating os.environ)
    if exec_flags.no_hooks:
        return HookResult.skipped_spec(spec)

    base_env, secret_keys = _build_base_hook_env(spec, exec_flags)
    # Hooks not in DRY_RUN_ENABLED_HOOKS (probe, prepare_source) skip execution in dry_run,
    # running preflight checks on all INTERNAL_SCRIPT commands (and EXTERNAL_SCRIPT/SYSTEM_BINARY
    # commands when spec.preflight_check=True) before returning SKIPPED or handling failure.
    # Preflight uses base_env so PATH-based SYSTEM_BINARY lookups reflect package envs without mutating os.environ.
    if exec_flags.dry_run and spec.hook_name not in DRY_RUN_ENABLED_HOOKS:
        return _dry_run_skip_hook_spec(spec, exec_flags=exec_flags, env=base_env)

    # Stage 2: Sequential execution with explicit subprocess env dict and shared timeout countdown
    logger.info(f"🪝  Triggering hook: {spec.hook_name} ({spec.ctx.package_name})")
    env_injections = _build_hook_runtime_envs(spec, exec_flags)
    exec_env: Dict[str, str] = merge_env_dicts(base_env, env_injections)
    start_time = time.perf_counter()
    steps: List[CommandStepResult] = []

    for cmd in spec.commands:
        remaining_timeout: Optional[float] = when_not_none(
            spec.timeout,
            lambda total: total - (time.perf_counter() - start_time),
        )
        step = _execute_single_hook_command(
            cmd=cmd,
            spec=spec,
            exec_flags=exec_flags,
            remaining_timeout=remaining_timeout,
            env=exec_env,
            mask_env_keys=secret_keys,
        )
        steps.append(step)
        if not step.is_success:
            return _handle_hook_spec_failure(spec, steps, exec_flags=exec_flags)

    # Stage 3: Return HookResult backed by completed CommandStepResults
    return HookResult(
        package=spec.ctx.package_name,
        hook_name=spec.hook_name,
        tier=spec.tier,
        package_tier_dir=spec.pkg_tier_dir,
        status="SUCCESS",
        steps=steps,
    )


# =============================================================================
# Layer 3: Source-Tier On-the-Fly Compilation & Execution
# =============================================================================

def _rebind_command_preserving_cwd(
    cmd: HookCommand,
    ctx: PackageContext,
    tier: PackageTier,
) -> HookCommand:
    """Rebinds `cmd` to `(ctx, tier)` while preserving any explicit custom `cwd` override."""
    has_custom_cwd = cmd.cwd != cmd.default_cwd(cmd.tier)
    rebound = cmd.with_context(ctx, tier=tier)
    return branch(
        has_custom_cwd,
        lambda: rebound.with_overrides(cwd=cmd.cwd),
        lambda: rebound,
    )


def _bind_compiled_source_command(
    cmd: HookCommand,
    ctx: PackageContext,
) -> HookCommand:
    """Rebinds an internal source HookCommand to its compiled script in the RENDER tier."""
    return branch(
        cmd.is_internal,
        lambda: _rebind_command_preserving_cwd(cmd, ctx, PackageTier.RENDER),
        lambda: cmd,
    )


def _rebind_spec_to_source_context(spec: HookSpec, ctx: PackageContext) -> HookSpec:
    """Rebinds `spec` to `(ctx, PackageTier.SOURCE)` while preserving any explicit command `cwd` overrides."""
    if spec.ctx == ctx and spec.tier == PackageTier.SOURCE:
        return spec
    rebound_cmds: Tuple[HookCommand, ...] = tuple(
        map(lambda cmd: _rebind_command_preserving_cwd(cmd, ctx, PackageTier.SOURCE), spec.commands)
    )
    return replace(spec, commands=rebound_cmds, tier=PackageTier.SOURCE, ctx=ctx)


def compile_source_hook_spec(
    hooks: PackageHooks,
    spec: HookSpec,
    render_cache: Optional["RenderCache"] = None,
    no_cache: bool = False,
) -> HookSpec:
    """Compiles internal source hook templates via render_hooks and returns a rebound HookSpec."""
    from ..config.workspace_config import SettingsConfig
    from ..render.render_cache import RenderCache
    from ..render.render_hooks import render_hooks

    source_spec = _rebind_spec_to_source_context(spec, hooks.ctx)
    if not source_spec.internal_commands:
        return source_spec

    tuple(map(
            lambda cmd: assert_valid_hook_file(
                hook_path=cmd.source_path,
                package_name=hooks.ctx.package_name,
                hook_name=source_spec.hook_name,
            ),
            source_spec.internal_commands,
        ))

    eff_cache = when_none(render_cache, RenderCache)
    render_hooks(
        hooks=hooks,
        render_cache=eff_cache,
        settings=SettingsConfig(ensure_hooks_executable_in_src=False),
        no_cache=no_cache,
    )
    compiled_cmds: Tuple[HookCommand, ...] = tuple(map(
            lambda cmd: _bind_compiled_source_command(cmd, hooks.ctx),
            source_spec.commands,
        ))
    return source_spec.with_commands(compiled_cmds)


def execute_source_hook_spec(
    hooks: PackageHooks,
    spec: HookSpec,
    render_cache: Optional["RenderCache"] = None,
    flags: Optional[HookExecFlags] = None,
) -> HookResult:
    """Executes a HookSpec from the source tier with automatic template rendering and explicit subprocess env."""
    exec_flags = HookExecFlags.resolve(flags)
    source_spec = _rebind_spec_to_source_context(spec, hooks.ctx)
    if exec_flags.no_hooks:
        return HookResult.skipped_spec(source_spec)

    if exec_flags.dry_run and source_spec.hook_name not in DRY_RUN_ENABLED_HOOKS:
        base_env, _ = _build_base_hook_env(source_spec, exec_flags)
        return _dry_run_skip_hook_spec(source_spec, exec_flags=exec_flags, env=base_env)
    with hooks.render_sandbox(enabled=exec_flags.dry_run, render_cache=render_cache) as (eff_hooks, eff_cache):
        compiled_spec = compile_source_hook_spec(
            hooks=eff_hooks,
            spec=source_spec,
            render_cache=eff_cache,
            no_cache=exec_flags.no_cache,
        )
        return execute_hook_spec(compiled_spec, flags=exec_flags)
