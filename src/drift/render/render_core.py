"""Template rendering core primitives and execution pipeline.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Layer 3: File Output Compilation (Public Entry Point)
    render_template_to_file(engine_config, drift_root, template_file_path, output_file_path, input_file_path, env, mask_env_keys)
        1. Render Template Content:
            render_template [Layer 2]
        2. Write Destination & Preserve Mode:
            output_file_path.parent.mkdir
            output_file_path.write_text
            shutil.copymode (preserve permissions/mode)

Layer 2: Core Render Execution
    render_template(engine_config, drift_root, template_file_path, input_file_path, env, mask_env_keys)
        1. Internal Engine Path (is_internal):
            render_template_internal [Layer 2]
                _format_internal_template_env_log (masked DEBUG summary of referenced vars)
                python_envsubst(content, error_cls, env=env)
        2. External Engine Validation & Input Resolution:
            validate_render_template_args [Layer 1]
            resolve_render_input_file [Layer 1]
        3. Subprocess Command Execution:
            run_command (with %i and %s placeholder substitution, explicit env, and mask_env_keys)

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Validation & Path Resolution Helpers
        validate_render_template_args
        resolve_render_input_file
        _format_internal_template_env_log
    Layer 2: Core Render Execution
        render_template_internal
        render_template
    Layer 3: File Output Compilation
        render_template_to_file
===============================================================================
"""

import os
import shutil
import logging
import subprocess
from pathlib import Path
import re
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple, Type

from ..config.render_engine_config import RenderEngineConfig
from ..core.constants import CONFIG_DIR_NAME
from ..utils.func_utils import branch, choose, when_none, when_not_none
from ..utils.process_utils import run_command
from ..core.exceptions import DriftError, RenderError
from ..utils.env_utils import canonical_env_key, extract_var_refs, prepare_env_lookup, python_envsubst

logger = logging.getLogger(__name__)


# =====================================================================
# Layer 1: Validation & Path Resolution Helpers
# =====================================================================

def validate_render_template_args(
    engine_config: RenderEngineConfig,
    template_file_path: Path,
) -> None:
    """Validates that the template file exists."""
    if engine_config.is_internal:
        return

    if not template_file_path.exists():
        raise FileNotFoundError(f"Template file not found: {template_file_path}")


def resolve_render_input_file(
    engine_config: RenderEngineConfig,
    engine_config_input_base_dir: Path,
    input_file_path_override: Optional[Path] = None,
) -> Path:
    """Resolves and validates the input file path for an external render engine."""
    if input_file_path_override:
        if not input_file_path_override.exists():
            raise FileNotFoundError(f"Input file does not exist: {input_file_path_override}")
        return input_file_path_override

    if not engine_config.render_command or engine_config.input_file is None:
        raise RenderError(f"Render engine '{engine_config.name}' has an empty render_command or invalid/empty input file.")

    input_file = engine_config.input_file
    from ..utils.func_utils import choose
    from ..utils.path_utils import check_is_absolute_path, resolve_hybrid_path

    config_path = resolve_hybrid_path(
        input_file,
        engine_config_input_base_dir,
        field_desc=f"Render engine '{engine_config.name}' input_file",
        error_cls=RenderError,
    )
    is_abs = check_is_absolute_path(input_file)
    if not config_path.exists():
        msg = choose(
            is_abs,
            f"Input file specified in engine config does not exist: {input_file.as_posix()}",
            f"Input file specified in engine config does not exist under '{CONFIG_DIR_NAME}' folder: {config_path.as_posix()}",
        )
        raise FileNotFoundError(msg)
    return config_path


def _format_internal_template_env_log(
    template_file_path: Path,
    template_content: str,
    env: Optional[Mapping[str, str]] = None,
    mask_env_keys: Iterable[str] = (),
) -> str:
    """Formats a single masked debug summary of variables referenced by an internal python_envsubst template."""
    used_vars: List[str] = sorted(extract_var_refs(template_content))
    raw_env: Mapping[str, str] = when_none(env, lambda: os.environ)
    lookup_env: Mapping[str, str] = prepare_env_lookup(raw_env)
    mask_canon: FrozenSet[str] = frozenset(map(canonical_env_key, mask_env_keys))

    def _display_var(var_name: str) -> Tuple[str, str]:
        lookup_key = canonical_env_key(var_name)
        if lookup_key not in lookup_env:
            return (var_name, "<UNSET>")
        return (var_name, choose(lookup_key in mask_canon, "****", str(lookup_env[lookup_key])))

    used_map: Dict[str, str] = dict(map(_display_var, used_vars))
    return f"[Internal] Template vars ({len(used_vars)} used) for '{template_file_path.as_posix()}': {used_map}"


# =====================================================================
# Layer 2: Core Render Execution
# =====================================================================

def render_template_internal(
    template_file_path: Path,
    error_cls: Type[DriftError] = RenderError,
    env: Optional[Mapping[str, str]] = None,
    mask_env_keys: Iterable[str] = (),
) -> str:
    """Validates template file existence and renders its content using the internal python_envsubst engine."""
    if not template_file_path.exists():
        raise FileNotFoundError(f"Template file not found: {template_file_path}")
    content = template_file_path.read_text(encoding="utf-8")
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            _format_internal_template_env_log(
                template_file_path=template_file_path,
                template_content=content,
                env=env,
                mask_env_keys=mask_env_keys,
            )
        )
    return python_envsubst(content, error_cls=error_cls, env=env)


def render_template(
    engine_config: RenderEngineConfig,
    drift_root: Path,
    template_file_path: Path,
    input_file_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    mask_env_keys: Iterable[str] = (),
) -> str:
    """Renders a template file to a string using a specified render engine configuration.

    The engine configuration provides the render command as a list of tokens
    (e.g. ["bash", "-c", "source %i && envsubst < %s"]), where %i is replaced with
    the path to the input file and %s with the template file.
    If the engine is internal (render_command=["internal"]), uses python_envsubst directly.

    Args:
        engine_config: The RenderEngineConfig instance to use.
        drift_root: The root directory of the drift workspace, used to resolve relative paths.
        template_file_path: The physical path to the template file to render.
        input_file_path: Optional explicit path to the engine's input file.
        env: Optional read-only environment mapping passed directly to python_envsubst
            or the external subprocess without mutating process-global os.environ.
        mask_env_keys: Optional secret variable names to mask as `'****'` in DEBUG env logs.

    Returns:
        The rendered template content as a string.

    Raises:
        FileNotFoundError: If the template file or input file is missing.
        RenderError: If the render engine has an empty command or subprocess fails.
    """
    if engine_config.is_internal:
        logger.debug(f"Using internal python_envsubst engine for '{template_file_path.as_posix()}'")
        return render_template_internal(
            template_file_path,
            env=env,
            mask_env_keys=mask_env_keys,
        )

    validate_render_template_args(engine_config, template_file_path)
    if not engine_config.render_command:
        raise RenderError(f"Render engine '{engine_config.name}' has an empty render_command.")

    template_posix = template_file_path.as_posix()
    if engine_config.requires_input_file:
        resolved_input_posix = resolve_render_input_file(
            engine_config=engine_config,
            engine_config_input_base_dir=drift_root / CONFIG_DIR_NAME,
            input_file_path_override=input_file_path,
        ).as_posix()
        cmd = list(map(
                lambda token: re.sub(
                    r"%[is]",
                    lambda m: resolved_input_posix if m.group(0) == "%i" else template_posix,
                    token,
                ),
                engine_config.render_command,
            ))
    else:
        if any("%i" in token for token in engine_config.render_command):
            raise RenderError(
                f"Render engine '{engine_config.name}' command contains '%i', but requires_input_file is False."
            )
        cmd = list(map(
                lambda token: token.replace("%s", template_posix),
                engine_config.render_command,
            ))

    subprocess_env = when_not_none(
        env,
        lambda m: branch(isinstance(m, dict), lambda: m, lambda: dict(m)),
    )

    try:
        result = run_command(
            cmd,
            text=True,
            suppress_output=True,
            env=subprocess_env,
            mask_env_keys=mask_env_keys,
        )
        return result.stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        err_msg = (
            f"Render command failed with exit code {getattr(e, 'returncode', 'unknown')}.\n"
            f"Command: {cmd}\n"
            f"Stderr: {getattr(e, 'stderr', str(e))}"
        )
        raise RenderError(err_msg) from e


# =====================================================================
# Layer 3: File Output Compilation (Public Entry Point)
# =====================================================================

def render_template_to_file(
    engine_config: RenderEngineConfig,
    drift_root: Path,
    template_file_path: Path,
    output_file_path: Path,
    input_file_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    mask_env_keys: Iterable[str] = (),
) -> None:
    """Renders a template file and writes the output directly to the specified file path.

    Automatically creates any missing parent directories for the output file.
    Preserves file permissions (mode) from the template file onto the rendered output file.

    Args:
        engine_config: The RenderEngineConfig instance to use.
        drift_root: The root directory of the drift workspace, used to resolve relative paths.
        template_file_path: The physical path to the template file to render.
        output_file_path: The path where the rendered content will be written.
        input_file_path: Optional explicit path to the engine's input file.
        env: Optional read-only environment mapping passed directly to template rendering.
        mask_env_keys: Optional secret variable names to mask as `'****'` in DEBUG env logs.

    Raises:
        FileNotFoundError, ValueError, RuntimeError: Same as render_template.
    """
    rendered_content = render_template(
        engine_config=engine_config,
        drift_root=drift_root,
        template_file_path=template_file_path,
        input_file_path=input_file_path,
        env=env,
        mask_env_keys=mask_env_keys,
    )

    from ..utils.file_ops import write_file
    try:
        mode = template_file_path.stat().st_mode & 0o777
    except OSError as exc:
        mode = None
        logger.debug(
            f"Failed to read permissions from '{template_file_path.as_posix()}' "
            f"for '{output_file_path.as_posix()}': {exc}"
        )
    write_file(output_file_path, rendered_content, permission=mode)
