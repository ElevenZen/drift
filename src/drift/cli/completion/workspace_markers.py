"""Shared workspace root marker & layout snippets for shell completion generators.

Every shell's dynamic package and hook completer must locate the drift workspace root and
layout metadata identically to the Python CLI (`utils.workspace_root.resolve_drift_workspace_root`,
`WorkspaceConfig.get_package_names_from_dir`, and `hook_table_parser.py`). These helpers derive
every shell snippet directly from `core.constants` so Python and generated scripts never diverge.
"""

from typing import Tuple

from ...core.constants import (
    CONFIG_DIR_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    FORBIDDEN_PACKAGE_NAMES,
    PACKAGE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_LOCAL_FILE_NAME,
    STATE_REGISTRY_FILE_NAME,
    WORKSPACE_CONFIG_FILE_NAME,
    WORKSPACE_CONFIG_LOCAL_FILE_NAME,
    WORKSPACE_ROOT_MARKER_FILE_NAMES,
)


def get_workspace_marker_rel_paths() -> Tuple[str, ...]:
    """Returns marker file paths relative to a workspace root (e.g. ``config/drift_workspace.toml``)."""
    return tuple(f"{CONFIG_DIR_NAME}/{name}" for name in WORKSPACE_ROOT_MARKER_FILE_NAMES)


def get_workspace_config_rel_paths() -> Tuple[str, str]:
    """Returns `(base, local)` workspace TOML paths relative to a workspace root."""
    return (
        f"{CONFIG_DIR_NAME}/{WORKSPACE_CONFIG_FILE_NAME}",
        f"{CONFIG_DIR_NAME}/{WORKSPACE_CONFIG_LOCAL_FILE_NAME}",
    )


def get_forbidden_package_names() -> Tuple[str, ...]:
    """Returns sorted `FORBIDDEN_PACKAGE_NAMES` entries excluded from package discovery."""
    return tuple(sorted(FORBIDDEN_PACKAGE_NAMES))


def get_compiled_package_config_rel_path() -> str:
    """Returns the compiled package config path relative to a tier package directory."""
    return f"{DRIFT_INTERNAL_DIR_NAME}/{PACKAGE_CONFIG_FILE_NAME}"


def get_source_package_config_names() -> Tuple[str, str]:
    """Returns static source package config filenames (`drift_package.toml`, `drift_package.local.toml`)."""
    return (PACKAGE_CONFIG_FILE_NAME, PACKAGE_CONFIG_LOCAL_FILE_NAME)


def get_state_registry_filename() -> str:
    """Returns the install state database filename (`state.toml`)."""
    return STATE_REGISTRY_FILE_NAME


def render_bracket_marker_test(dir_var: str) -> str:
    """Renders a Bash/Zsh ``[[ ... ]]`` test that succeeds when ``$dir_var`` is a workspace root."""
    clauses = " || ".join(f'-f "${dir_var}/{rel}"' for rel in get_workspace_marker_rel_paths())
    return f"[[ {clauses} ]]"


def render_fish_marker_test(dir_var: str) -> str:
    """Renders a Fish ``test`` command that succeeds when ``$dir_var`` is a workspace root."""
    clauses = " -o ".join(f'-f "${dir_var}/{rel}"' for rel in get_workspace_marker_rel_paths())
    return f"test {clauses}"


def render_nu_marker_list() -> str:
    """Renders a Nushell list literal of marker paths relative to a workspace root."""
    return "[" + " ".join(f'"{rel}"' for rel in get_workspace_marker_rel_paths()) + "]"


def render_nu_forbidden_list() -> str:
    """Renders a Nushell list literal of forbidden package directory names."""
    return "[" + " ".join(f'"{name}"' for name in get_forbidden_package_names()) + "]"


def render_posix_forbidden_case_pattern() -> str:
    """Renders a Bash/Zsh `case` alternation pattern matching all forbidden package names."""
    return "|".join(f'"{name}"' for name in get_forbidden_package_names())
