"""Drift lifecycle hooks and extensibility systems."""

from .lifecycle_hooks import (
    HookExecFlags,
    HookFailureDetails,
    resolve_options_hook_flags,
    assert_valid_hook_file,
    resolve_execution_command,
    execute_hook_spec,
    compile_source_hook_spec,
    execute_source_hook_spec,
)
from .workspace_config_hook import (
    WorkspaceHookContext,
    execute_workspace_hook,
    apply_workspace_hook,
)
from .package_config_hook import (
    PackageHookContext,
    resolve_package_hook_path,
    execute_package_hook,
    apply_package_hook,
)
from .trigger_hook import (
    run_primitive_trigger_hook,
)

__all__ = [
    "HookExecFlags",
    "HookFailureDetails",
    "resolve_options_hook_flags",
    "assert_valid_hook_file",
    "resolve_execution_command",
    "execute_hook_spec",
    "compile_source_hook_spec",
    "execute_source_hook_spec",
    "WorkspaceHookContext",
    "execute_workspace_hook",
    "apply_workspace_hook",
    "PackageHookContext",
    "resolve_package_hook_path",
    "execute_package_hook",
    "apply_package_hook",
    "run_primitive_trigger_hook",
]
