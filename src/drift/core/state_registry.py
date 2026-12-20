"""State registry subsystem for tracking deployed package metadata in install/state.toml.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Registry Loading & Parsing
       - load_state_registry(filepath) reads install/state.toml and delegates to
         parse_state_registry_content(content, state_file) -> StateRegistry.
       - parse_state_registry_content validates top-level `syntax_version` (defaulting
         to CURRENT_STATE_REGISTRY_SYNTAX_VERSION when omitted), rejects unknown keys
         and legacy flat string entries, and aggregates all per-package table errors
         via _parse_package_state_entry() into a single ConfigError.
       - load_head_state_registry(install_base) extracts git HEAD:state.toml via
         run_command and parses it through parse_state_registry_content.

    2. State Querying, Ownership Mapping & Persistence
       - StateRegistry wraps Mapping[str, PackageState] and `syntax_version` with
         accessors/mutators (get/set_package_state, check_has_been_deployed,
         check_is_never_installed_staged, sync_deployed_files, remove_package,
         get_target_migrated_from, build_destination_ownership_map, get_file_owner,
         filter_by_states, get_midway_packages).
       - StateRegistry.save() delegates to save_state_registry(registry) to atomically
         write (file_ops.write_file) deterministically sorted TOML starting with
         `syntax_version = 1` and using escaped POSIX paths.

    3. Transaction & Rollback Eligibility Inspection
       - StateRegistry.get_rollback_eligible_packages loads HEAD once via
         load_head_state_registry and evaluates each candidate with
         check_is_package_rollback_eligible.
       - check_is_package_rollback_eligible checks ROLLBACK_ELIGIBLE_STATES or
         delegates installed packages to check_is_package_uncommitted_in_install
         (comparing install/<pkg>/ git status and PackageState against HEAD).

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Package State Model & In-Memory Registry Container
        STATE_REGISTRY_TOP_KEYS, PACKAGE_STATE_KNOWN_KEYS
        PackageState (state, target_directory, last_deployed, install_method, deployed_files, sudo)
        StateRegistry (query, ownership, manifest sync, state filtering, restore_package_state, save)

    Layer 2: TOML Parsing, Disk Persistence & Git HEAD Loading
        _parse_package_state_entry(pkg, raw_entry) -> PackageState
        parse_state_registry_content(content, state_file) -> StateRegistry
        load_state_registry(filepath) -> StateRegistry
        _format_state_registry_content(registry) -> str
        save_state_registry(registry) -> None (atomic write_file)
        load_head_state_registry(install_base) -> StateRegistry

    Layer 3: Uncommitted Change & Rollback Eligibility Inspection
        check_is_package_uncommitted_in_install(pkg, state_registry, install_base, head_registry) -> bool
        check_is_package_rollback_eligible(pkg, state_registry, install_base, head_registry) -> bool
===============================================================================
"""

from dataclasses import dataclass, field
from itertools import starmap
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from ..utils.config_utils import (
    capture_config_error,
    load_known_table_fields,
    parse_config_toml,
    parse_syntax_version,
    partition_config_outcomes,
    validate_known_keys,
)
from ..utils.func_utils import when_not_none
from ..utils.toml_utils import escape_toml_string, format_toml_key_segment
from ..utils.path_utils import encode_dot_prefix
from ..utils.file_ops import write_file
from ..utils.git_utils import has_uncommitted_modifications
from ..utils.process_utils import run_command
from .exceptions import ConfigError
from .constants import (
    CURRENT_STATE_REGISTRY_SYNTAX_VERSION,
    MIDWAY_TRANSACTION_STATES,
    ROLLBACK_ELIGIBLE_STATES,
    STATE_REGISTRY_FILE_NAME,
    SYNTAX_VERSION_KEY,
    VALID_PACKAGE_STATES,
    InstallMethod,
    get_default_state_registry_content,
)

STATE_REGISTRY_TOP_KEYS: Tuple[str, ...] = (
    SYNTAX_VERSION_KEY,
    "packages",
)
PACKAGE_STATE_KNOWN_KEYS: Tuple[str, ...] = (
    "state",
    "target_directory",
    "last_deployed",
    "install_method",
    "deployed_files",
    "sudo",
)


@dataclass
class PackageState:
    """Represents the recorded state of a single package."""
    state: str
    target_directory: Optional[Path] = None
    last_deployed: Optional[str] = None
    install_method: Optional[InstallMethod] = None
    deployed_files: List[Path] = field(default_factory=list)
    sudo: bool = False

    @property
    def has_been_deployed(self) -> bool:
        """Returns True iff this package has previously been delivered to the host."""
        return (
            self.state == "installed"
            or self.last_deployed is not None
            or bool(self.deployed_files)
            or self.target_directory is not None
        )

    @property
    def is_never_installed_staged(self) -> bool:
        """Returns True iff this package was staged on a fresh host and has never been installed."""
        return self.state == "staged" and not self.has_been_deployed


class StateRegistry:
    """Manages reading, updating, and saving install/state.toml with timestamps and metadata."""

    def __init__(
        self,
        packages: Mapping[str, PackageState] = {},
        state_file: Optional[Path] = None,
        syntax_version: int = CURRENT_STATE_REGISTRY_SYNTAX_VERSION,
    ):
        if not isinstance(packages, (dict, Mapping)):
            raise ConfigError(f"packages must be a Mapping, got {type(packages).__name__}")
        if isinstance(syntax_version, bool) or not isinstance(syntax_version, int) or syntax_version != CURRENT_STATE_REGISTRY_SYNTAX_VERSION:
            raise ConfigError(
                f"Invalid '{SYNTAX_VERSION_KEY}' for StateRegistry: expected {CURRENT_STATE_REGISTRY_SYNTAX_VERSION}, "
                f"got {syntax_version!r}."
            )
        self.packages = dict(packages)
        self.state_file = state_file
        self.syntax_version = syntax_version

    def get_package_state(self, pkg: str) -> Optional[str]:
        pkg_data = self.packages.get(pkg)
        if pkg_data:
            return pkg_data.state
        return None

    def check_has_been_deployed(self, pkg: str) -> bool:
        """Returns True iff `pkg` is registered in state.toml and has previously been deployed to the host."""
        pkg_data = self.packages.get(pkg)
        return pkg_data is not None and pkg_data.has_been_deployed

    def check_is_never_installed_staged(self, pkg: str) -> bool:
        """Returns True iff `pkg` is in 'staged' state and has never been deployed to the host."""
        pkg_data = self.packages.get(pkg)
        return pkg_data is not None and pkg_data.is_never_installed_staged

    def get_package_target_directory(self, pkg: str) -> Optional[Path]:
        pkg_data = self.packages.get(pkg)
        if pkg_data:
            return pkg_data.target_directory
        return None

    def get_package_install_method(self, pkg: str) -> Optional[InstallMethod]:
        pkg_data = self.packages.get(pkg)
        if pkg_data:
            return pkg_data.install_method
        return None

    def set_package_state(
        self,
        pkg: str,
        state: str,
        last_deployed: Optional[str] = None,
    ) -> None:
        if pkg not in self.packages:
            self.packages[pkg] = PackageState(
                state=state,
                last_deployed=last_deployed,
            )
        else:
            self.packages[pkg].state = state
            if last_deployed is not None:
                self.packages[pkg].last_deployed = last_deployed

    def get_target_migrated_from(self, pkg: str, current_target: Path) -> Optional[Path]:
        """Returns the previous target directory if the package is migrating to a new destination, else None.

        If the package was previously deployed to a recorded target directory that differs from current_target,
        returns that previous directory. If the package has no previous record, has no recorded target directory,
        or the target directory has not changed, returns None.
        """
        pkg_data = self.packages.get(pkg)
        if pkg_data is None or pkg_data.target_directory is None:
            return None
        if pkg_data.target_directory != Path(current_target):
            return pkg_data.target_directory
        return None

    def build_destination_ownership_map(
        self,
        exclude_packages: Optional[Iterable[str]] = None,
    ) -> Dict[Path, str]:
        """Builds a mapping of absolute host destination paths to owning package names.

        Resolves each package's deployed_files relative to its recorded target_directory.
        Optionally excludes packages in `exclude_packages` (e.g. packages currently being redeployed).
        """
        exclude_set = set(exclude_packages) if exclude_packages is not None else set()
        ownership_map: Dict[Path, str] = {}
        for pkg, pkg_state in self.packages.items():
            if pkg in exclude_set:
                continue
            if bool(pkg_state.deployed_files) and pkg_state.target_directory is not None:
                for rel_file in pkg_state.deployed_files:
                    dst = pkg_state.target_directory / encode_dot_prefix(rel_file)
                    ownership_map[dst] = pkg
        return ownership_map

    def get_file_owner(self, dst_path: Path) -> Optional[str]:
        """Returns the name of the installed package that owns the given host destination path, or None."""
        ownership_map = self.build_destination_ownership_map()
        return ownership_map.get(dst_path)

    def get_package_deployed_files(self, pkg: str) -> List[Path]:
        pkg_data = self.packages.get(pkg)
        if pkg_data:
            return pkg_data.deployed_files
        return []

    def sync_deployed_files(
        self,
        pkg: str,
        target_directory: Path,
        install_method: InstallMethod,
        deployable_files: Iterable[Path] = (),
        sudo: bool = False,
    ) -> None:
        """Updates the target directory, install method, and deployed_files manifest list for a package in the state registry.

        Args:
            pkg: Name of the package.
            target_directory: Target directory on host system.
            install_method: Method used to install package ('copy', 'symlink').
            deployable_files: Full iterable of deployable files in the package.
            sudo: Whether the package is installed with root escalation.

        Raises:
            KeyError: If pkg is not registered in the state registry.
        """
        if pkg not in self.packages:
            raise KeyError(f"Package '{pkg}' not found in state registry.")

        self.packages[pkg].target_directory = Path(target_directory)
        self.packages[pkg].install_method = install_method
        self.packages[pkg].deployed_files = sorted(Path(x) for x in deployable_files)
        self.packages[pkg].sudo = sudo

    def remove_package(self, pkg: str) -> None:
        if pkg in self.packages:
            del self.packages[pkg]

    def restore_package_state(self, pkg: str, previous_state: Optional[str]) -> None:
        """Reverts `pkg` to `previous_state` captured before a transaction (removing the entry when it was unregistered)."""
        if previous_state is None:
            self.remove_package(pkg)
        else:
            self.set_package_state(pkg, previous_state)

    def has_installing_package(self) -> bool:
        """Returns True if any package in the registry is in midway 'installing' state."""
        return any(pkg_state.state == "installing" for pkg_state in self.packages.values())

    def filter_by_states(
        self,
        states: Iterable[str],
        target_packages: Optional[Iterable[str]] = None,
    ) -> List[Tuple[str, str]]:
        """Filters packages matching any of the specified states.

        Args:
            states: An iterable of state names to filter by.
            target_packages: Optional subset of package names to check. If None, checks all packages in registry.

        Returns:
            A list of (package_name, state) tuples for packages matching the states.
        """
        states_set = set(states)
        target_names = target_packages if target_packages is not None else self.packages.keys()
        all_packages: List[Tuple[str, str]] = [
            (pkg, self.packages[pkg].state)
            for pkg in target_names
            if pkg in self.packages and self.packages[pkg].state is not None
        ]
        return list(filter(lambda item: item[1] in states_set, all_packages))

    def get_midway_packages(
        self,
        target_packages: Optional[Iterable[str]] = None,
    ) -> List[Tuple[str, str]]:
        """Finds packages currently in a midway transaction state ('staging' or 'installing').
        'staged' is not included because it is the state for installing packages.

        Args:
            target_packages: Optional subset of package names to check. If None, checks all packages in registry.

        Returns:
            A list of (package_name, state) tuples for packages in midway transaction states.
        """
        return self.filter_by_states(MIDWAY_TRANSACTION_STATES, target_packages=target_packages)

    def get_rollback_eligible_packages(
        self,
        target_packages: Optional[Iterable[str]] = None,
        install_base: Optional[Path] = None,
    ) -> List[Tuple[str, str]]:
        """Finds packages currently in an uncommitted state eligible for rollback.

        Eligible packages are those in 'staging', 'staged', or 'installing' states, or in
        'installed' state with uncommitted modifications in the install/ repository.

        Args:
            target_packages: Optional subset of package names to check. If None, checks all packages in registry.
            install_base: Optional path to the install/ repository. Defaults to state_file.parent if state_file is set.

        Returns:
            A list of (package_name, state) tuples for packages eligible for rollback.
        """
        resolved_install_base = install_base or (self.state_file.parent if self.state_file is not None else None)
        head_registry = (
            load_head_state_registry(resolved_install_base)
            if resolved_install_base is not None and resolved_install_base.is_dir()
            else None
        )
        target_names = target_packages if target_packages is not None else self.packages.keys()
        return [
            (pkg, self.packages[pkg].state)
            for pkg in target_names
            if pkg in self.packages
            and self.packages[pkg].state is not None
            and check_is_package_rollback_eligible(
                pkg=pkg,
                state_registry=self,
                install_base=resolved_install_base,
                head_registry=head_registry,
            )
        ]

    def is_package_in_midway_state(self, pkg: str) -> bool:
        """Checks if a specific package is currently in a midway transaction state."""
        state = self.get_package_state(pkg)
        return state in MIDWAY_TRANSACTION_STATES if state is not None else False


    def save(self) -> None:
        """Saves this state registry to disk using its associated state_file."""
        save_state_registry(self)


def _parse_package_state_entry(pkg: str, raw_entry: Any) -> PackageState:
    """Validates and parses a single `[packages.<pkg>]` table entry from state.toml."""
    if not pkg or not pkg.strip():
        raise ConfigError("Package key under [packages] in state.toml must be a non-empty string.")
    section_ctx = f"[packages.{pkg}] in state.toml"
    if not isinstance(raw_entry, Mapping):
        raise ConfigError(
            f"{section_ctx} must be a TOML table, got {type(raw_entry).__name__} "
            "(legacy flat string entries are no longer supported)."
        )

    def _parse_state(val: Any) -> str:
        if not isinstance(val, str) or val not in VALID_PACKAGE_STATES:
            valid_csv = ", ".join(sorted(VALID_PACKAGE_STATES))
            raise ConfigError(
                f"Invalid 'state' under {section_ctx}: expected one of ({valid_csv}), got {val!r}."
            )
        return val

    def _parse_optional_non_empty_str(val: Any, field_name: str) -> Optional[str]:
        if val is None:
            return None
        if not isinstance(val, str) or not val.strip():
            raise ConfigError(
                f"Invalid '{field_name}' under {section_ctx}: expected a non-empty string, got {val!r}."
            )
        return val

    def _parse_target_directory(val: Any) -> Optional[Path]:
        parsed_str = _parse_optional_non_empty_str(val, "target_directory")
        return when_not_none(parsed_str, Path)

    def _parse_install_method(val: Any) -> Optional[InstallMethod]:
        if val is None:
            return None
        if not isinstance(val, str):
            raise ConfigError(
                f"Invalid 'install_method' under {section_ctx}: expected a string, got {type(val).__name__}."
            )
        try:
            return InstallMethod.from_str(val)
        except ValueError as exc:
            raise ConfigError(f"Invalid 'install_method' under {section_ctx}: {exc}") from exc

    def _parse_deployed_files(val: Any) -> List[Path]:
        if val is None:
            return []
        if not isinstance(val, list) or any(
            map(lambda item: not isinstance(item, str) or not item.strip(), val)
        ):
            raise ConfigError(
                f"Invalid 'deployed_files' under {section_ctx}: expected a list of non-empty path strings."
            )
        return list(map(Path, val))

    def _parse_sudo(val: Any) -> bool:
        if val is None:
            return False
        if not isinstance(val, bool):
            raise ConfigError(
                f"Invalid 'sudo' under {section_ctx}: expected a boolean, got {type(val).__name__}."
            )
        return val

    parsed = load_known_table_fields(
        raw_entry,
        {
            "state": _parse_state,
            "target_directory": _parse_target_directory,
            "last_deployed": lambda v: _parse_optional_non_empty_str(v, "last_deployed"),
            "install_method": _parse_install_method,
            "deployed_files": _parse_deployed_files,
            "sudo": _parse_sudo,
        },
        known_keys=PACKAGE_STATE_KNOWN_KEYS,
        context=section_ctx,
    )
    return PackageState(
        state=parsed["state"],
        target_directory=parsed["target_directory"],
        last_deployed=parsed["last_deployed"],
        install_method=parsed["install_method"],
        deployed_files=parsed["deployed_files"],
        sudo=parsed["sudo"],
    )


def parse_state_registry_content(content: str, state_file: Optional[Path] = None) -> StateRegistry:
    """Parses raw state.toml text content into a validated StateRegistry instance.

    Raises:
        ConfigError: If `content` contains invalid TOML syntax, an unsupported `syntax_version`,
            unknown keys, legacy flat string entries, or malformed package state fields.
    """
    if not content.strip():
        return StateRegistry({}, state_file=state_file)

    data = parse_config_toml(content, source_path=state_file)
    if not isinstance(data, Mapping):
        raise ConfigError("State registry (state.toml) root must be a TOML table.")

    # Validate syntax_version FIRST before inspecting table structure so future schema changes
    # report a clear version incompatibility instead of unknown-key noise.
    syntax_version = parse_syntax_version(
        data,
        supported_version=CURRENT_STATE_REGISTRY_SYNTAX_VERSION,
        context="state registry (state.toml)",
        default_when_missing=CURRENT_STATE_REGISTRY_SYNTAX_VERSION,
    )
    validate_known_keys(
        data,
        STATE_REGISTRY_TOP_KEYS,
        context="state registry (state.toml)",
    )

    packages_raw = data.get("packages", {})
    if not isinstance(packages_raw, Mapping):
        raise ConfigError(
            f"'packages' in state registry (state.toml) must be a TOML table, got {type(packages_raw).__name__}."
        )

    parsed_entries, entry_errors = partition_config_outcomes(
        starmap(
            lambda pkg, raw_entry: capture_config_error(
                lambda: (str(pkg), _parse_package_state_entry(str(pkg), raw_entry))
            ),
            packages_raw.items(),
        )
    )
    if entry_errors:
        raise ConfigError("\n".join(entry_errors))

    return StateRegistry(dict(parsed_entries), state_file=state_file, syntax_version=syntax_version)


def load_state_registry(filepath: Path) -> StateRegistry:
    """Loads state.toml from the given filepath. Returns empty registry if file does not exist.

    Raises:
        ConfigError: If the existing state.toml cannot be read or fails schema validation.
    """
    if not filepath.exists():
        return StateRegistry({}, state_file=filepath)
    try:
        content = filepath.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Failed to read state registry '{filepath.as_posix()}': {exc}") from exc
    return parse_state_registry_content(content, state_file=filepath)


def _format_state_registry_content(registry: StateRegistry) -> str:
    """Renders the registry as deterministically sorted, versioned TOML text (pure, no I/O)."""
    if not registry.packages:
        return get_default_state_registry_content()

    lines: List[str] = [f"{SYNTAX_VERSION_KEY} = {registry.syntax_version}", ""]
    for pkg, pkg_state in sorted(registry.packages.items()):
        lines.append(f"[packages.{format_toml_key_segment(pkg)}]")
        lines.append(f'state = "{escape_toml_string(pkg_state.state)}"')
        if pkg_state.target_directory is not None:
            lines.append(f'target_directory = "{escape_toml_string(pkg_state.target_directory.as_posix())}"')
        if pkg_state.last_deployed is not None:
            lines.append(f'last_deployed = "{escape_toml_string(pkg_state.last_deployed)}"')
        if pkg_state.install_method is not None:
            lines.append(f'install_method = "{escape_toml_string(pkg_state.install_method.value)}"')
        if pkg_state.deployed_files:
            list_items = ", ".join(f'"{escape_toml_string(x.as_posix())}"' for x in pkg_state.deployed_files)
            lines.append(f"deployed_files = [{list_items}]")
        if pkg_state.sudo:
            lines.append("sudo = true")
        lines.append("")  # Empty line separator
    return "\n".join(lines)


def save_state_registry(registry: StateRegistry) -> None:
    """Atomically saves the state registry to its associated state_file in canonical versioned TOML format.

    Writes through `file_ops.write_file` (temp file + `os.replace`) so a crash, interrupt, or
    disk-full error mid-write never leaves a truncated `install/state.toml` behind.
    """
    if registry.state_file is None:
        raise ValueError("No state_file path associated with StateRegistry to save.")
    write_file(registry.state_file, _format_state_registry_content(registry))


def load_head_state_registry(install_base: Path) -> StateRegistry:
    """Loads the committed HEAD version of state.toml from the install repository."""
    state_file = install_base / STATE_REGISTRY_FILE_NAME
    head_ref = f"HEAD:{STATE_REGISTRY_FILE_NAME}"
    res = run_command(
        ["git", "-C", install_base.as_posix(), "show", head_ref],
        text=True,
        check=False,
        suppress_output=True,
    )
    if res.returncode != 0 or not res.stdout:
        return StateRegistry({}, state_file=state_file)
    try:
        head_reg = parse_state_registry_content(res.stdout, state_file=None)
    except ConfigError as exc:
        raise ConfigError(
            f"Invalid committed git '{head_ref}' in '{install_base.as_posix()}': {exc}"
        ) from exc
    head_reg.state_file = state_file
    return head_reg


def check_is_package_uncommitted_in_install(
    pkg: str,
    state_registry: StateRegistry,
    install_base: Path,
    head_registry: Optional[StateRegistry] = None,
) -> bool:
    """Checks whether a package has uncommitted changes in install/<pkg> or in state.toml compared to HEAD."""
    if has_uncommitted_modifications(install_base, f"{pkg}/"):
        return True
    resolved_head = head_registry if head_registry is not None else load_head_state_registry(install_base)
    return state_registry.packages.get(pkg) != resolved_head.packages.get(pkg)


def check_is_package_rollback_eligible(
    pkg: str,
    state_registry: StateRegistry,
    install_base: Optional[Path] = None,
    head_registry: Optional[StateRegistry] = None,
) -> bool:
    """Checks whether a package is eligible for rollback without --force."""
    if install_base is not None and install_base.is_dir() and not (install_base / pkg).is_dir():
        return False
    state = state_registry.get_package_state(pkg)
    if state in ROLLBACK_ELIGIBLE_STATES:
        return True
    if state == "installed" and install_base is not None and install_base.is_dir():
        return check_is_package_uncommitted_in_install(
            pkg=pkg,
            state_registry=state_registry,
            install_base=install_base,
            head_registry=head_registry,
        )
    return False

