"""Subprocess execution, ANSI stream cleaning, privilege checks, and Windows process normalization.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Centralizes external command invocation with strict `List[str]` argument lists
(`shell=False`), cross-platform privilege checks, Windows shell PATH lookup and
`drift_*` environment key lowercasing, and ANSI-cleaned stream logging.

Pipeline Architecture:
    Pre-flight Privilege Check:
        assert_can_escalate(packages=(), operation=None)
          - Windows: has_admin_privileges() -> AdminPrivilegeError if not elevated
          - POSIX:   `sudo -v` (fallback `sudo true`) if euid != 0 -> PermissionError

    Command Execution:
        run_command(cmd, sudo, streaming, suppress_output, mask_env_keys, **kwargs)
          1. Validates `isinstance(cmd, list)` and enforces `shell=False`
          2. Elevation (when sudo=True):
               - Windows: has_admin_privileges() -> AdminPrivilegeError if not elevated
               - POSIX:   prepends "sudo" when not already root
          3. Windows process normalization (win32 only):
               - _resolve_windows_shell_executable(cmd, env)
                   -> _find_windows_shell_executable(shell_stem, path_env) via get_env_path_value
               - normalize_windows_drift_env(base_env) -> lowercase `drift_*` keys
          4. Consolidated env-diff debug logging (when env is provided and DEBUG enabled):
               - format_subprocess_env_diff(effective_env, base_env, mask_keys)
          5. Execution mode:
               - streaming=True:  inherits stdio directly (interactive / real-time)
               - streaming=False: capture_output=True -> debug logging via format_output()
                                  + ANSI cleanup on stdout/stderr via clean_stream_val()

Layers (ordered bottom-up by dependency):
    Layer 1: ANSI & Stream Normalization
        - ANSI_ESCAPE_RE: Compiled regex matching Fe, CSI, OSC, and 2-char charset escapes
        - decode_process_stream(val, encoding) -> str:
          Decodes optional str/bytes stream value into str (errors="replace")
        - strip_ansi(text) -> str:
          Removes ANSI escape codes via decode_process_stream and ANSI_ESCAPE_RE
        - clean_stream_val(stream_val) -> Any:
          Strips ANSI escape codes while preserving the original str or bytes type
        - format_output(stream_val) -> Optional[str]:
          Strips ANSI codes and trailing whitespace, returning None when blank

    Layer 2: Privilege Guards, Env-Diff Formatting & Windows Process Normalization
        - Privilege Checks:
            * has_admin_privileges() -> bool (IsUserAnAdmin on Windows, euid == 0 on POSIX)
            * assert_can_escalate(packages=(), operation=None) -> None (pre-flight Admin/sudo authentication probe)
        - Windows Shell & Environment Normalization:
            * _WINDOWS_SHELL_STEMS: Bare shell stems resolved via effective PATH
              (bash, zsh, fish, nu, pwsh, powershell)
            * _find_windows_shell_executable(shell_stem, path_env) -> Optional[str]
            * _resolve_windows_shell_executable(cmd, env) -> List[str]
            * normalize_windows_drift_env(base_env) -> Dict[str, str]:
              Lowercases all `drift_*` keys into a case-preserving dict for child processes
            * format_subprocess_env_diff(effective_env, base_env, mask_keys) -> Optional[str]:
              Computes a single masked summary of env additions/updates/removals relative to base_env

    Layer 3: Unified Subprocess Execution
        - run_command(cmd, sudo, streaming, suppress_output, mask_env_keys, **kwargs) -> CompletedProcess:
          Executes `shell=False` commands in streaming or captured mode with elevation,
          Windows normalization, masked env-diff debug logging, and ANSI cleanup
===============================================================================
"""

import re
import os
import sys
import shlex
import logging
import subprocess
import shutil
from itertools import starmap
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .env_utils import get_env_path_value
from .func_utils import branch, choose, star_filter, when_none, when_not_none

logger = logging.getLogger(__name__)

ANSI_ESCAPE_RE = re.compile(
    r"""
    \x1B
    (?:
        [@-Z\\^_]                     # 2-character Fe escape sequences (excluding [ and ])
    |
        \[[0-?]*[ -/]*[@-~]           # CSI sequences (colors, cursor control, etc.)
    |
        \][^\x07\x1b]*(?:\x07|\x1b\\) # OSC sequences (window title, hyperlinks, etc.)
    |
        [()#%*+-][@-~]                # Charset and other 2-character sequences
    )
    """,
    re.VERBOSE,
)


def decode_process_stream(
    val: Optional[Union[str, bytes]],
    encoding: str = "utf-8",
) -> str:
    """Normalizes optional str or bytes from process output into a decoded string."""
    return branch(
        val is None,
        lambda: "",
        isinstance(val, bytes),
        lambda: val.decode(encoding, errors="replace"),  # type: ignore[union-attr]
        lambda: str(val),
    )


def strip_ansi(text: Any) -> str:
    """Removes ANSI color and style decoration escape codes from text or decoded bytes."""
    return branch(
        text is None,
        lambda: "",
        lambda: ANSI_ESCAPE_RE.sub("", decode_process_stream(text)),
    )


def clean_stream_val(stream_val: Any) -> Any:
    """Cleans ANSI escape codes from stream values, preserving original str or bytes type."""
    if stream_val is None:
        return None
    if isinstance(stream_val, str):
        return strip_ansi(stream_val)
    if isinstance(stream_val, bytes):
        return strip_ansi(stream_val.decode("utf-8", errors="replace")).encode("utf-8")
    return stream_val


def format_output(stream_val: Any) -> Optional[str]:
    """Formats raw process output (bytes or str) into a clean stripped string without ANSI styling."""
    if stream_val is None:
        return None
    cleaned = strip_ansi(stream_val).rstrip()
    return choose(bool(cleaned.strip()), cleaned, None)


def has_admin_privileges() -> bool:
    """Checks if current process has root / administrator privileges."""
    if sys.platform == "win32":
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    else:
        return os.geteuid() == 0


def assert_can_escalate(
    packages: Sequence[str] = (),
    operation: Optional[str] = None,
) -> None:
    """Checks if administrative/root privileges are available before privileged operations.

    Args:
        packages: Optional sequence of package names that require elevated privileges
            (included in logs and error diagnostics when provided).
        operation: Optional lifecycle operation label (e.g. 'staging', 'installation',
            'uninstallation') included in POSIX sudo verification logs.

    On Windows: ensures the current process is running in an elevated Administrator terminal.
    On POSIX: executes a test probe ('sudo -v' or 'sudo true') to authenticate and prompt the user early.
    If the user fails to authenticate, interrupts, or is not an administrator, raises PermissionError
    (specifically AdminPrivilegeError on Windows).
    """
    if isinstance(packages, str):
        raise TypeError("packages must be a sequence of package names, not str.")
    pkg_names: Tuple[str, ...] = tuple(dict.fromkeys(filter(None, map(str.strip, packages))))
    pkg_suffix = branch(
        bool(pkg_names),
        lambda: f" (required by: {', '.join(pkg_names)})",
        lambda: "",
    )

    if sys.platform == "win32":
        if not has_admin_privileges():
            from ..core.exceptions import AdminPrivilegeError
            win_subject = branch(
                bool(pkg_names),
                lambda: f"Package(s) {', '.join(pkg_names)} require",
                lambda: "One or more packages require",
            )
            raise AdminPrivilegeError(
                f"{win_subject} elevated Administrator privileges (sudo = true).\n"
                "Please run Drift from an elevated Administrator PowerShell / Command Prompt window."
            )
    else:
        if os.geteuid() == 0:
            return

        op_phrase = branch(
            bool(operation),
            lambda: f" before {operation}",
            lambda: "",
        )
        logger.info(f"Verifying sudo credentials{op_phrase}{pkg_suffix}...")
        try:
            # check=False is intentional: we inspect returncode to fall back to 'sudo true' before raising.
            res = subprocess.run(["sudo", "-v"], check=False)
            if res.returncode != 0:
                res = subprocess.run(["sudo", "true"], check=False)
            if res.returncode != 0:
                raise PermissionError(
                    f"Failed to acquire sudo credentials{pkg_suffix}. Operation aborted before modifying files."
                )
        except (subprocess.SubprocessError, FileNotFoundError, KeyboardInterrupt) as e:
            raise PermissionError(
                f"Sudo privilege check failed{pkg_suffix} ({e}). Operation aborted."
            ) from e


_WINDOWS_SHELL_STEMS: FrozenSet[str] = frozenset({"bash", "zsh", "fish", "nu", "pwsh", "powershell"})


def _find_windows_shell_executable(
    shell_stem: str,
    path_env: Optional[str] = None,
) -> Optional[str]:
    """Resolves the full path to a shell executable (e.g. 'bash', 'zsh', 'fish', 'nu') using PATH on Windows."""
    return shutil.which(shell_stem, path=path_env) or shutil.which(f"{shell_stem}.exe", path=path_env)


def _resolve_windows_shell_executable(
    cmd: List[str],
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """Resolves leading bare shell tokens ('bash', 'zsh', 'fish', 'nu', 'pwsh', 'powershell') to full paths on Windows.

    When subprocess.run executes with shell=False on Windows, CreateProcessW searches
    the parent process's Win32 environment rather than Python's updated os.environ["PATH"]
    (or custom env parameter) when lpApplicationName is omitted. Resolving bare shell binaries
    via shutil.which ensures the exact executable on the effective PATH is invoked.
    """
    if not cmd:
        return cmd
    head_lower = cmd[0].lower()
    stem = choose(head_lower.endswith(".exe"), head_lower[:-4], head_lower)
    if stem not in _WINDOWS_SHELL_STEMS:
        return cmd
    path_env = when_not_none(env, lambda m: get_env_path_value(m, case_insensitive=True))
    resolved_exe = _find_windows_shell_executable(stem, path_env=path_env)
    return branch(
        resolved_exe is not None,
        lambda: [resolved_exe, *cmd[1:]],  # type: ignore[list-item]
        lambda: cmd,
    )


def normalize_windows_drift_env(
    base_env: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Normalizes all 'drift_*' environment variable keys to lowercase for Windows child processes.

    On Windows, Python's os.environ is backed by a case-insensitive mapping that automatically
    uppercases all environment variable keys upon insertion (e.g., os.environ['drift_os'] is
    stored internally as 'DRIFT_OS'). When spawning POSIX-emulated child processes on Windows
    (such as Git Bash / MSYS2 hook scripts or template engines like envsubst), they inherit
    the raw environment block and treat variable names case-sensitively, seeing '$DRIFT_OS'
    instead of Drift's canonical lowercase '$drift_os'.

    Converting the environment into a plain case-preserving Python dict with all 'drift_*'
    keys explicitly lowercased ensures CreateProcessW passes exact lowercase 'drift_*' names
    to the child process.
    """
    source_env = branch(base_env is not None, lambda: base_env, lambda: os.environ)  # type: ignore[return-value]
    return dict(map(
            lambda kv: (choose(kv[0].lower().startswith("drift_"), kv[0].lower(), kv[0]), kv[1]),
            source_env.items(),  # type: ignore[union-attr]
        ))


def format_subprocess_env_diff(
    effective_env: Mapping[str, str],
    base_env: Optional[Mapping[str, str]] = None,
    mask_keys: Iterable[str] = (),
) -> Optional[str]:
    """Formats a single masked summary of environment additions, updates, and removals relative to base_env.

    Returns None when effective_env introduces no changes relative to base_env (comparing keys
    case-insensitively on Windows so pure casing normalization is ignored). Values for keys in
    `mask_keys` are replaced with `'****'`.
    """
    base: Mapping[str, str] = when_none(base_env, lambda: os.environ)
    canon: Callable[[str], str] = choose(sys.platform == "win32", str.upper, lambda k: k)

    base_by_canon: Dict[str, Tuple[str, str]] = dict(
        starmap(lambda k, v: (canon(k), (k, str(v))), base.items())
    )
    eff_by_canon: Dict[str, Tuple[str, str]] = dict(
        starmap(lambda k, v: (canon(k), (k, str(v))), effective_env.items())
    )
    mask_canon: FrozenSet[str] = frozenset(map(canon, mask_keys))

    def _display(key: str, val: str) -> str:
        return choose(canon(key) in mask_canon, "****", val)

    added: Dict[str, str] = dict(sorted(starmap(
                lambda _ck, kv: (kv[0], _display(kv[0], kv[1])),
                star_filter(lambda ck, _kv: ck not in base_by_canon, eff_by_canon.items()),
            )))
    updated: Dict[str, str] = dict(sorted(starmap(
                lambda _ck, kv: (kv[0], _display(kv[0], kv[1])),
                star_filter(
                    lambda ck, kv: ck in base_by_canon and base_by_canon[ck][1] != kv[1],
                    eff_by_canon.items(),
                ),
            )))
    removed: List[str] = sorted(starmap(
            lambda _ck, kv: kv[0],
            star_filter(lambda ck, _kv: ck not in eff_by_canon, base_by_canon.items()),
        ))

    if not added and not updated and not removed:
        return None

    counts: Tuple[str, ...] = tuple(filter(None, (
                choose(bool(added), f"+{len(added)} added", None),
                choose(bool(updated), f"~{len(updated)} updated", None),
                choose(bool(removed), f"-{len(removed)} removed", None),
            )))
    diff_payload: Dict[str, Any] = dict(star_filter(
            lambda _label, entries: bool(entries),
            (("added", added), ("updated", updated), ("removed", removed)),
        ))
    return f"[External] Env diff ({', '.join(counts)}): {diff_payload}"


def run_command(
    cmd: List[str],
    sudo: bool = False,
    streaming: bool = False,
    suppress_output: bool = False,
    mask_env_keys: Iterable[str] = (),
    **kwargs: Any,
) -> "subprocess.CompletedProcess[Any]":
    """Executes a command via subprocess with logging, ANSI cleanup, and optional privilege elevation.

    Strictly accepts an argument list (List[str]) and enforces shell=False.

    If sudo is True:
      - On Linux/macOS: prepends 'sudo' if user is not already root (euid != 0).
      - On Windows: verifies admin privileges, raising AdminPrivilegeError if not elevated.

    Modes:
      - streaming=False (default): subprocess.run is executed with capture_output=True (by default).
        Output is cleaned of ANSI escape codes. If suppress_output=False, stdout and stderr are dumped
        to logger.debug on success. On failure (CalledProcessError), error details are always logged.
      - streaming=True: Child processes inherit standard file descriptors (stdin, stdout, stderr) directly
        without in-memory buffering, allowing real-time terminal streaming and interactive user inputs (e.g.
        typing into interactive editor sessions, sudo passwords, or hook scripts). Consequently,
        CompletedProcess.stdout and CompletedProcess.stderr will be None. Supports standard timeout parameter,
        raising subprocess.TimeoutExpired on timeout.

    When `env` is passed via `kwargs` and DEBUG logging is enabled, emits a single consolidated
    `[External] Env diff ...` summary masking any keys listed in `mask_env_keys` as `'****'`.
    """
    if not isinstance(cmd, list):
        raise TypeError(f"run_command expects cmd to be a list of strings (List[str]), got {type(cmd).__name__}.")

    if sudo:
        if sys.platform == "win32":
            if not has_admin_privileges():
                from ..core.exceptions import AdminPrivilegeError
                raise AdminPrivilegeError(
                    "This operation requires elevated Administrator privileges (sudo = true). "
                    "Please run drift from an elevated Administrator terminal / PowerShell window."
                )
        else:
            if not has_admin_privileges():
                if not cmd or cmd[0] != "sudo":
                    cmd = ["sudo"] + list(cmd)

    kwargs["shell"] = False

    if sys.platform == "win32":
        # Resolve bare shell stems against effective PATH and lowercase drift_* keys for Windows child processes.
        cmd = _resolve_windows_shell_executable(cmd, env=kwargs.get("env"))
        kwargs["env"] = normalize_windows_drift_env(kwargs.get("env"))

    cmd_str = shlex.join(cmd)
    logger.debug(f"[External]  {cmd_str}")

    effective_env = kwargs.get("env")
    if effective_env is not None and logger.isEnabledFor(logging.DEBUG):
        env_diff_msg = format_subprocess_env_diff(effective_env, mask_keys=mask_env_keys)
        if env_diff_msg is not None:
            logger.debug(env_diff_msg)

    if streaming:
        params: Any = {"check": True}
        params.update(kwargs)
        params["shell"] = False
        params.pop("capture_output", None)
        if params.get("text") or params.get("universal_newlines"):
            params.setdefault("encoding", "utf-8")
            params.setdefault("errors", "replace")
        try:
            return subprocess.run(cmd, **params)
        except subprocess.CalledProcessError as e:
            logger.error(f"Command failed with exit code {e.returncode}: {cmd_str}")
            raise

    params = {"check": True, "capture_output": True}
    params.update(kwargs)
    params["shell"] = False
    if params.get("text") or params.get("universal_newlines"):
        params.setdefault("encoding", "utf-8")
        params.setdefault("errors", "replace")
    try:
        res = subprocess.run(cmd, **params)
        logger.debug(f"[External] Command exit code {res.returncode}: {cmd_str}")
        if not suppress_output:
            stdout_msg = format_output(res.stdout)
            if stdout_msg:
                logger.debug(f"stdout:\n{stdout_msg}")
            stderr_msg = format_output(res.stderr)
            if stderr_msg:
                logger.debug(f"stderr:\n{stderr_msg}")
        res.stdout = clean_stream_val(res.stdout)
        res.stderr = clean_stream_val(res.stderr)
        return res
    except subprocess.CalledProcessError as e:
        logger.error(f"Command failed with exit code {e.returncode}: {cmd_str}")
        stdout_msg = format_output(e.stdout)
        if stdout_msg:
            logger.debug(f"stdout:\n{stdout_msg}")
        stderr_msg = format_output(e.stderr)
        if stderr_msg:
            logger.debug(f"stderr:\n{stderr_msg}")
        e.stdout = clean_stream_val(e.stdout)
        e.stderr = clean_stream_val(e.stderr)
        raise
