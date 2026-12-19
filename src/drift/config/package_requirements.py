"""Package host platform and environment requirements.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Layer 1: Declarative Requirements Model & Matchers
    PackageRequirements (Dataclass)
        - validate(): Functional multi-error validation of requirement tuple fields
        - format_os_mismatch_reason(host_os=None) / check_is_os_compatible(host_os=None) /
          is_posix_only / is_windows_only / check_foreign_os_path_is_inactive_absolute:
          Pure OS-applicability predicates used for cross-OS path validation & fail-fast guards
        - check_requirements(): Evaluates declarative checks against genuine host facts & startup env
        - create() / from_dict(): Normalization and [package.requirements] table parsers
    match_ip_address(pattern, ip): Evaluates single IP against exact, CIDR, or wildcard
    match_ip_addresses(patterns, host_ips): Evaluates multiple host IPs against patterns
===============================================================================
"""

import fnmatch
import ipaddress
import os
import shutil
from dataclasses import dataclass
from itertools import product, starmap
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Callable, ClassVar, Iterable, Mapping, Optional, Tuple

from ..core.exceptions import ConfigError
from ..core.mixins import AlwaysTruthy
from ..utils.config_utils import load_known_table_fields, parse_string_or_list_field
from ..utils.env_utils import get_env_path_value, get_env_value
from ..utils.func_utils import branch, choose, star_filter, when_none
from ..utils.host_facts import get_cached_system_facts, get_host_os
from ..utils.path_utils import check_is_absolute_path, check_is_partially_anchored_path

_FACT_REQUIREMENT_SPECS: Tuple[Tuple[str, str, str], ...] = (
    ("os", "drift_os", "Host OS"),
    ("arch", "drift_arch", "Host architecture"),
    ("distro", "drift_distro", "Linux distribution"),
)


def match_ip_address(pattern: str, ip: str) -> bool:
    """Matches a single IP address against an exact IP, CIDR subnet, or wildcard pattern."""
    if pattern == ip:
        return True
    if "*" in pattern:
        return fnmatch.fnmatchcase(ip.lower(), pattern.lower())
    if "/" in pattern:
        try:
            net = ipaddress.ip_network(pattern, strict=False)
            addr = ipaddress.ip_address(ip)
            return addr in net
        except (ValueError, TypeError):
            return False
    try:
        return ipaddress.ip_address(pattern) == ipaddress.ip_address(ip)
    except (ValueError, TypeError):
        return False


def match_ip_addresses(patterns: Iterable[str], host_ips: Iterable[str]) -> bool:
    """Returns True if any host IP matches any of the given IP patterns."""
    return any(starmap(match_ip_address, product(patterns, tuple(host_ips))))


def _is_valid_requirement_tuple(val: Any) -> bool:
    """Returns True iff val is a tuple whose elements are all trimmed, non-empty strings."""
    return isinstance(val, tuple) and all(
        isinstance(item, str) and bool(item) and item == item.strip()
        for item in val
    )


def _normalize_create_field(field_name: str, val: Any) -> Tuple[Optional[Tuple[Any, ...]], Optional[str]]:
    """Normalizes one sequence input in `PackageRequirements.create()`, rejecting bare strings/bytes."""
    if isinstance(val, (str, bytes, bytearray)) or not isinstance(val, Iterable):
        return (
            None,
            f"'{field_name}' in PackageRequirements.create() must be a sequence of strings, got {type(val).__name__}.",
        )
    normalized: Tuple[Any, ...] = tuple(
        map(lambda item: branch(isinstance(item, str), lambda: item.strip(), lambda: item), val)
    )
    return normalized, None


@dataclass(frozen=True)
class PackageRequirements(AlwaysTruthy):
    """Declarative host platform and environment requirements for a package."""

    REQUIREMENT_FIELDS: ClassVar[Tuple[str, ...]] = ("os", "arch", "distro", "binary", "env", "ip")
    KNOWN_KEYS: ClassVar[Tuple[str, ...]] = REQUIREMENT_FIELDS

    os: Tuple[str, ...] = ()
    arch: Tuple[str, ...] = ()
    distro: Tuple[str, ...] = ()
    binary: Tuple[str, ...] = ()
    env: Tuple[str, ...] = ()
    ip: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.validate()

    @classmethod
    def create(
        cls,
        os: Iterable[str] = (),
        arch: Iterable[str] = (),
        distro: Iterable[str] = (),
        binary: Iterable[str] = (),
        env: Iterable[str] = (),
        ip: Iterable[str] = (),
    ) -> "PackageRequirements":
        """Normalizes string sequences (rejecting bare strings/bytes and stripping whitespace) into a PackageRequirements."""
        raw_inputs: Tuple[Tuple[str, Any], ...] = (
            ("os", os),
            ("arch", arch),
            ("distro", distro),
            ("binary", binary),
            ("env", env),
            ("ip", ip),
        )
        outcomes: Tuple[Tuple[str, Tuple[Optional[Tuple[Any, ...]], Optional[str]]], ...] = tuple(
            starmap(lambda name, val: (name, _normalize_create_field(name, val)), raw_inputs)
        )
        errs: Tuple[str, ...] = tuple(
            filter(None, starmap(lambda _name, outcome: outcome[1], outcomes))
        )
        if errs:
            raise ConfigError("\n".join(errs))
        kwargs = dict(starmap(lambda name, outcome: (name, outcome[0]), outcomes))
        return cls(**kwargs)  # type: ignore[arg-type]

    def validate(self) -> None:
        """Validates canonical PackageRequirements invariants across all requirement fields:
        - Every field in REQUIREMENT_FIELDS (`os`, `arch`, `distro`, `binary`, `env`, `ip`) must be
          a `tuple` whose elements are all trimmed, non-empty `str` instances.
        Collects all failing fields in a single pass and raises ConfigError.
        """
        field_pairs = map(lambda field_name: (field_name, getattr(self, field_name)), self.REQUIREMENT_FIELDS)
        invalid_fields = star_filter(
            lambda _field_name, val: not _is_valid_requirement_tuple(val),
            field_pairs,
        )
        errors: Tuple[str, ...] = tuple(
            starmap(
                lambda field_name, _val: f"'{field_name}' under requirements must be a sequence of non-empty strings.",
                invalid_fields,
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))

    def format_os_mismatch_reason(self, host_os: Optional[str] = None) -> Optional[str]:
        """Returns a descriptive mismatch reason if `self.os` excludes `host_os`, else `None`."""
        if not self.os:
            return None
        resolved_os = when_none(host_os, get_host_os)
        if resolved_os in self.os:
            return None
        return f"Host OS '{resolved_os}' not in required list: {self.os}"

    def check_is_os_compatible(self, host_os: Optional[str] = None) -> bool:
        """Returns True if `self.os` is unset or includes the normalized running host OS."""
        return self.format_os_mismatch_reason(host_os=host_os) is None

    @property
    def is_windows_only(self) -> bool:
        """Returns True iff `self.os` is explicitly restricted exclusively to `'windows'`."""
        return bool(self.os) and all(os_name == "windows" for os_name in self.os)

    @property
    def is_posix_only(self) -> bool:
        """Returns True iff `self.os` is non-empty and explicitly excludes `'windows'`."""
        return bool(self.os) and "windows" not in self.os

    def check_foreign_os_path_is_inactive_absolute(
        self,
        raw_text: str,
        field_desc: str,
        host_os: Optional[str] = None,
    ) -> bool:
        """Validates `raw_text` for a foreign-OS package and returns True when it is a valid
        foreign absolute path that cannot be bound to the running host's `Path` flavor.

        - Returns `False` immediately when this package is compatible with `host_os`.
        - When `is_posix_only` and running on Windows (`resolved_os == 'windows'`): returns
          `True` iff `PurePosixPath(raw_text).is_absolute()` (so `/etc/...` is accepted as
          an inactive foreign path, while `C:bad` or `\\bad` falls through to host validation).
        - When `is_windows_only` (running on POSIX): rejects partially anchored
          `PureWindowsPath` values (e.g. `/bad`, `\\bad`, `C:bad`) with `ConfigError`, and
          returns `True` iff `PureWindowsPath(raw_text).is_absolute()` (e.g. `C:/...`).
        """
        resolved_os = when_none(host_os, get_host_os)
        if self.check_is_os_compatible(host_os=resolved_os):
            return False
        if self.is_posix_only:
            return resolved_os == "windows" and check_is_absolute_path(PurePosixPath(raw_text))
        if self.is_windows_only:
            win_p = PureWindowsPath(raw_text)
            if check_is_partially_anchored_path(win_p):
                raise ConfigError(
                    f"{field_desc} '{raw_text}' must be a relative or valid Windows absolute path."
                )
            return check_is_absolute_path(win_p)
        return False

    def check_requirements(
        self,
        facts: Optional[Mapping[str, str]] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Evaluates declarative requirements against genuine host facts and host startup environment.

        Args:
            facts: Optional authoritative host facts mapping (`drift_os`, `drift_arch`, `drift_distro`,
                `drift_ip_addresses`). Defaults to `get_cached_system_facts()`.
            env: Optional host startup environment mapping (`PATH` for `binary`, variable lookup for `env`).
                Defaults to `os.environ`.

        Returns:
            Tuple of `(is_satisfied: bool, failure_reason: Optional[str])`.
        """
        resolved_facts: Mapping[str, str] = when_none(facts, get_cached_system_facts)
        resolved_env: Mapping[str, str] = when_none(env, lambda: os.environ)

        def _check_fact(field_name: str, fact_key: str, label: str) -> Optional[str]:
            allowed: Tuple[str, ...] = getattr(self, field_name)
            if not allowed:
                return None
            current = resolved_facts.get(fact_key, "")
            return choose(
                current in allowed,
                None,
                f"{label} '{current}' not in required list: {allowed}",
            )

        fact_failure = next(filter(None, starmap(_check_fact, _FACT_REQUIREMENT_SPECS)), None)
        if fact_failure is not None:
            return False, fact_failure

        lookup_bin: Callable[[str], Optional[str]] = branch(
            env is None,
            lambda: shutil.which,
            lambda: (lambda b: shutil.which(b, path=get_env_path_value(resolved_env))),
        )
        missing_binary = next(filter(lambda b: not lookup_bin(b), self.binary), None)
        if missing_binary is not None:
            return False, f"Required binary '{missing_binary}' not found in PATH"

        missing_env = next(filter(lambda e: not get_env_value(resolved_env, e), self.env), None)
        if missing_env is not None:
            return False, f"Required environment variable '{missing_env}' is unset or empty"

        if self.ip:
            raw_ips = resolved_facts.get("drift_ip_addresses", "")
            host_ips: Tuple[str, ...] = tuple(filter(None, map(str.strip, raw_ips.split(";"))))
            if not match_ip_addresses(self.ip, host_ips):
                return False, f"Host IP addresses {list(host_ips)} do not match any required IP pattern: {self.ip}"

        return True, None

    @classmethod
    def from_dict(cls, data: Any, package_name: str = "") -> "PackageRequirements":
        """Parses and validates a PackageRequirements instance from a dictionary."""
        if data is None:
            return cls()
        name_str = choose(bool(package_name), f" for package '{package_name}'", "")
        if not isinstance(data, dict):
            raise ConfigError(f"[package.requirements] must be a table{name_str}.")
        if not data:
            return cls()

        field_parsers: Mapping[str, Callable[[Any], Any]] = dict(
            map(
                lambda field_name: (
                    field_name,
                    lambda raw_val, fn=field_name: parse_string_or_list_field(
                        raw_val,
                        fn,
                        context="requirements",
                        suffix=name_str,
                    ),
                ),
                cls.REQUIREMENT_FIELDS,
            )
        )
        resolved_kwargs = load_known_table_fields(
            data,
            field_parsers,
            known_keys=cls.KNOWN_KEYS,
            context="requirements",
            suffix=name_str,
        )
        return cls(**resolved_kwargs)
