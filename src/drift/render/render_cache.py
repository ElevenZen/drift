"""Process-level static lifetime cache storing NodeHashes for rendered files.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    RenderCache maps dst_path -> CachedFileEntry(hashes, source_path,
    source_mtime_ns, source_size, source_mode, dependency_fingerprint).
    check_entry_valid (called by get()) rejects an entry when the caller's
    dependency_fingerprint or source_path differs from the recorded one, when
    dst_path is missing (or is a directory missing its .drift_keep stub), or
    when the source stat fingerprint (st_mtime_ns, st_size, st_mode) changed.
    invalidate_prefix() supports prefix invalidation.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Process-Level In-Memory Cache Primitives
        NodeHashes (own_hash, merkle_hash, subtree_hashes)
        CachedFileEntry (hashes, source_path, source_mtime_ns, source_size,
        source_mode, dependency_fingerprint)
        _stat_source_fingerprint(src_path) -> Tuple[Optional[int], Optional[int], Optional[int]]
        RenderCache (check_entry_valid, get, set, register, contains,
        invalidate_prefix, clear, items)
===============================================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, ItemsView, Tuple

from ..core.constants import DRIFT_KEEP_FILE_NAME
from ..core.mixins import AlwaysTruthy


@dataclass(frozen=True)
class NodeHashes:
    """Immutable record containing node own hash, Merkle hash, and child PathNode active hashes."""

    own_hash: Optional[str] = None
    merkle_hash: Optional[str] = None
    subtree_hashes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CachedFileEntry:
    """Cache entry recording node hashes, source identity + stat fingerprint, and dependency fingerprint.

    `dependency_fingerprint` digests the non-source Merkle dependencies of engine-rendered
    templates (engine definition, env projection, and input file node); it is `None` for
    static files and directories, whose only dependency is their source path.
    """

    hashes: NodeHashes
    source_path: Optional[Path] = None
    source_mtime_ns: Optional[int] = None
    source_size: Optional[int] = None
    source_mode: Optional[int] = None
    dependency_fingerprint: Optional[str] = None


def _stat_source_fingerprint(src_path: Optional[Path]) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """Returns `(st_mtime_ns, st_size, st_mode)` for src_path, or `(None, None, None)` when absent/unreadable."""
    if src_path is None:
        return (None, None, None)
    try:
        st = src_path.stat()
    except OSError:
        return (None, None, None)
    return (st.st_mtime_ns, st.st_size, st.st_mode)


class RenderCache(AlwaysTruthy):
    """Thread-safe cache storing dst_path -> CachedFileEntry.

    Persists across package renders during a render session, allowing downstream
    dependents or later packages to reuse digested files without re-reading disk
    or re-computing hashes. Supports source file stat fingerprinting (mtime_ns + size + mode)
    and engine dependency fingerprints to automatically invalidate entries whenever the
    underlying source file, its permissions, or the template's engine/env/input dependencies change.
    """

    def __init__(self) -> None:
        self._cache: Dict[Path, CachedFileEntry] = {}
        self.existence_check_enabled: bool = True  # Optional runtime toggle for testing or performance

    def set_existence_check_enabled(self, enabled: bool) -> None:
        self.existence_check_enabled = enabled

    def check_entry_valid(
        self,
        dst_path: Path,
        src_path: Optional[Path],
        entry: CachedFileEntry,
        dependency_fingerprint: Optional[str] = None,
    ) -> bool:
        """Validates a cache entry against the caller's expected identity and on-disk state.

        Logical checks (always enforced): `dependency_fingerprint` must equal the recorded one,
        and `src_path` must match the recorded `source_path` when both are known.
        Disk checks (skipped when `existence_check_enabled` is False): `dst_path` must exist,
        directory outputs must still contain their `.drift_keep` stub, and the `src_path`
        stat fingerprint `(st_mtime_ns, st_size, st_mode)` must match the recorded one.
        """
        if entry.dependency_fingerprint != dependency_fingerprint:
            return False
        if src_path is not None and entry.source_path is not None and src_path != entry.source_path:
            return False
        if not self.existence_check_enabled:
            return True
        if not dst_path.exists():
            return False
        if dst_path.is_dir() and not (dst_path / DRIFT_KEEP_FILE_NAME).is_file():
            return False
        if src_path is None:
            return True
        if not src_path.exists():
            return False
        recorded = (entry.source_mtime_ns, entry.source_size, entry.source_mode)
        return None in recorded or _stat_source_fingerprint(src_path) == recorded

    def get(
        self,
        dst_path: Path,
        src_path: Optional[Path] = None,
        dependency_fingerprint: Optional[str] = None,
    ) -> Optional[NodeHashes]:
        """Retrieves NodeHashes for a given destination path if cached and valid."""
        entry = self._cache.get(dst_path)
        if entry is None:
            return None
        if not self.check_entry_valid(dst_path, src_path, entry, dependency_fingerprint):
            self._cache.pop(dst_path, None)
            return None
        return entry.hashes

    def set(
        self,
        dst_path: Path,
        hashes: Optional[NodeHashes],
        src_path: Optional[Path] = None,
        dependency_fingerprint: Optional[str] = None,
    ) -> None:
        """Stores NodeHashes for a given destination path, recording source identity, stat and dependency fingerprints.

        Ignores entries when hashes is None or when either own_hash or merkle_hash is None.
        """
        if hashes is None or hashes.own_hash is None or hashes.merkle_hash is None:
            return
        mtime_ns, size, mode = _stat_source_fingerprint(src_path)
        self._cache[dst_path] = CachedFileEntry(
            hashes=hashes,
            source_path=src_path,
            source_mtime_ns=mtime_ns,
            source_size=size,
            source_mode=mode,
            dependency_fingerprint=dependency_fingerprint,
        )

    def register(
        self,
        dst_path: Path,
        own_hash: Optional[str],
        merkle_hash: Optional[str] = None,
        src_path: Optional[Path] = None,
    ) -> None:
        """Convenience method registering own_hash and merkle_hash as NodeHashes."""
        self.set(
            dst_path,
            NodeHashes(own_hash=own_hash, merkle_hash=merkle_hash),
            src_path=src_path,
        )

    def contains(
        self,
        dst_path: Path,
        src_path: Optional[Path] = None,
        dependency_fingerprint: Optional[str] = None,
    ) -> bool:
        """Checks if a destination path has already been cached and remains valid in this run."""
        return self.get(dst_path, src_path=src_path, dependency_fingerprint=dependency_fingerprint) is not None

    def clear(self) -> None:
        """Clears all cached entries. Used in tests or fresh runs."""
        self._cache.clear()

    def invalidate_prefix(self, prefix: Path) -> None:
        """Removes all cached entries whose paths start with or match prefix."""
        from ..utils.path_utils import is_relative_to
        to_del = [p for p in self._cache if is_relative_to(p, prefix)]
        for p in to_del:
            self._cache.pop(p, None)

    def items(self) -> ItemsView[Path, NodeHashes]:
        """Returns view of all cached (path, hashes) pairs."""
        return {p: entry.hashes for p, entry in self._cache.items()}.items()

    def __contains__(self, dst_path: Path) -> bool:
        return self.contains(dst_path)

    def __len__(self) -> int:
        return len(self._cache)

    def __bool__(self) -> bool:
        return True
