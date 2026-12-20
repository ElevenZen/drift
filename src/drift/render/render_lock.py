"""Atomic 3-bucket lockfile persistence for package render caching.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Persistence & Atomic IO (RenderLockfile.load_from_dir / save_to_dir)
       - Loads <package_render_dir>/.drift/render_lock.json into three isolated
         buckets (config_hashes, hook_hashes, payload_hashes), falling back to
         an empty RenderLockfile when missing, malformed, or carrying a missing/
         mismatched `syntax_version`.
       - Serializes deterministically via to_json_text() (`syntax_version = 1`
         and sorted hash lists) and writes atomically via file_ops.write_file
         (unique temp file + os.replace), skipping disk writes when existing
         content is identical.

    2. Bucket Updates & Merkle Cache Matching
       - get_bucket_hashes and update_bucket_hashes (delegating to
         update_config_hashes / update_hook_hashes / update_payload_hashes)
         isolate Phase 1, Phase 2, and Phase 3 active hash sets.
       - check_lockfile_matches(bucket, node, drift_root, package_render_dir)
         hashes FileNode or DirectoryNode on disk relative to package_render_dir,
         combines resolved dependency hashes into a candidate Merkle hash via
         the shared render_hasher.combine_merkle_hash formula, and returns
         NodeHashes on bucket membership hit (or None on miss).

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Bucket Enum & Lockfile Model
        RenderBucket (CONFIG, HOOKS, PAYLOAD)
        RenderLockfile (config_hashes, hook_hashes, payload_hashes;
        load_from_dir, to_json_text, save_to_dir, get_bucket_hashes,
        update_bucket_hashes, update_config_hashes, update_hook_hashes,
        update_payload_hashes, check_lockfile_matches(bucket, node, drift_root,
        package_render_dir), contains_hash, get_all_hashes)
===============================================================================
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Set, Iterable, Any, Dict, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from .render_cache import NodeHashes
    from .render_dag import Node

from ..core.constants import (
    CURRENT_RENDER_LOCK_SYNTAX_VERSION,
    DRIFT_INTERNAL_DIR_NAME,
    RENDER_LOCK_FILE_NAME,
    SYNTAX_VERSION_KEY,
)

from ..utils.file_ops import write_file
from ..utils.func_utils import choose

logger = logging.getLogger(__name__)


class RenderBucket(str, Enum):
    """Enumeration of isolated lockfile hash buckets."""

    CONFIG = "config_hashes"
    HOOKS = "hook_hashes"
    PAYLOAD = "payload_hashes"

    def __str__(self) -> str:
        return self.value


@dataclass
class RenderLockfile:
    """In-memory representation of render_lock.json with 3 distinct hash buckets."""

    config_hashes: Set[str] = field(default_factory=set)
    hook_hashes: Set[str] = field(default_factory=set)
    payload_hashes: Set[str] = field(default_factory=set)

    @classmethod
    def load_from_dir(cls, package_render_dir: Path) -> RenderLockfile:
        """Loads RenderLockfile from <package_render_dir>/.drift/render_lock.json.

        Gracefully handles missing, malformed, or missing/mismatched `syntax_version`
        lockfiles by returning an empty RenderLockfile so the next render refreshes cache.
        """
        lock_path = package_render_dir / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME
        if not lock_path.is_file():
            return cls()

        try:
            raw_text = lock_path.read_text(encoding="utf-8")
            data: Dict[str, Any] = json.loads(raw_text)
            if not isinstance(data, dict):
                return cls()

            # Invalidate cache cleanly whenever lockfile syntax_version mismatches or is missing
            raw_ver = data.get(SYNTAX_VERSION_KEY)
            if (
                isinstance(raw_ver, bool)
                or not isinstance(raw_ver, int)
                or raw_ver != CURRENT_RENDER_LOCK_SYNTAX_VERSION
            ):
                return cls()

            def extract_hashes(bucket_key: str) -> Set[str]:
                items = data.get(bucket_key)
                if not isinstance(items, list):
                    return set()
                return set(filter(lambda x: isinstance(x, str), items))

            return cls(
                config_hashes=extract_hashes("config_hashes"),
                hook_hashes=extract_hashes("hook_hashes"),
                payload_hashes=extract_hashes("payload_hashes"),
            )
        except (json.JSONDecodeError, OSError):
            return cls()

    def to_json_text(self) -> str:
        """Serializes the lockfile to deterministic formatted JSON text with sorted hash lists."""
        payload = {
            SYNTAX_VERSION_KEY: CURRENT_RENDER_LOCK_SYNTAX_VERSION,
            "config_hashes": sorted(self.config_hashes),
            "hook_hashes": sorted(self.hook_hashes),
            "payload_hashes": sorted(self.payload_hashes),
        }
        return json.dumps(payload, indent=2) + "\n"

    def save_to_dir(self, package_render_dir: Path) -> None:
        """Atomically writes lockfile to <package_render_dir>/.drift/render_lock.json.

        Outputs formatted JSON with sorted hash lists to ensure clean, deterministic git diffs,
        skipping disk writes when the existing lockfile content already matches.
        """
        internal_dir = package_render_dir / DRIFT_INTERNAL_DIR_NAME
        internal_dir.mkdir(parents=True, exist_ok=True)

        lock_path = internal_dir / RENDER_LOCK_FILE_NAME
        json_text = self.to_json_text()
        if lock_path.is_file():
            try:
                if lock_path.read_text(encoding="utf-8") == json_text:
                    return
            except OSError:
                pass

        write_file(lock_path, json_text)

    def get_bucket_hashes(self, bucket: RenderBucket) -> Set[str]:
        """Returns the set of hashes for the specified bucket."""
        if bucket == RenderBucket.CONFIG:
            return self.config_hashes
        elif bucket == RenderBucket.HOOKS:
            return self.hook_hashes
        elif bucket == RenderBucket.PAYLOAD:
            return self.payload_hashes
        raise ValueError(f"Unknown render bucket: {bucket}")

    def update_bucket_hashes(self, bucket: RenderBucket, hashes: Iterable[Optional[str]]) -> RenderLockfile:
        """Replaces the specified bucket with the provided hashes."""
        if bucket == RenderBucket.CONFIG:
            return self.update_config_hashes(hashes)
        elif bucket == RenderBucket.HOOKS:
            return self.update_hook_hashes(hashes)
        elif bucket == RenderBucket.PAYLOAD:
            return self.update_payload_hashes(hashes)
        raise ValueError(f"Unknown render bucket: {bucket}")

    def update_config_hashes(self, hashes: Iterable[Optional[str]]) -> RenderLockfile:
        """Replaces the config_hashes bucket with the provided hashes."""
        self.config_hashes = {h for h in hashes if h is not None}
        return self

    def update_hook_hashes(self, hashes: Iterable[Optional[str]]) -> RenderLockfile:
        """Replaces the hook_hashes bucket with the provided hashes."""
        self.hook_hashes = {h for h in hashes if h is not None}
        return self

    def update_payload_hashes(self, hashes: Iterable[Optional[str]]) -> RenderLockfile:
        """Replaces the payload_hashes bucket with the provided hashes."""
        self.payload_hashes = {h for h in hashes if h is not None}
        return self

    def check_lockfile_matches(
        self,
        bucket: RenderBucket,
        node: Node,
        drift_root: Path,
        package_render_dir: Optional[Path] = None,
    ) -> Optional[NodeHashes]:
        """Checks if a node matches the recorded lockfile Merkle hash for the bucket.

        Hashes the FileNode / DirectoryNode output on disk and combines it with resolved
        dependency hashes via the shared `combine_merkle_hash` formula.
        Returns NodeHashes(own_hash, merkle_hash) on a cache hit.
        Returns None if missing on disk, unhashable, dependencies unresolved, or not in the lockfile bucket.
        """
        from .render_cache import NodeHashes
        from .render_hasher import (
            combine_merkle_hash,
            describe_unresolved_dependencies,
            format_hash_log,
            hash_directory_disk,
            hash_file_disk,
        )
        from .render_dag import FileNode, DirectoryNode

        if not isinstance(node, (FileNode, DirectoryNode)):
            return None
        is_dir_node = isinstance(node, DirectoryNode)
        label = choose(is_dir_node, "directory ", "")
        disk_path = drift_root / node.dst_path
        dst_posix = node.dst_path.as_posix()
        if not choose(is_dir_node, disk_path.is_dir, disk_path.is_file)():
            logger.debug(f"[Lockfile] MISS for {label}'{dst_posix}': not found on disk at '{disk_path.as_posix()}'.")
            return None
        own_h = choose(is_dir_node, hash_directory_disk, hash_file_disk)(disk_path, package_render_dir=package_render_dir)
        if own_h is None:
            logger.debug(f"[Lockfile] MISS for {label}'{dst_posix}': failed to compute own_hash.")
            return None
        candidate_m = combine_merkle_hash(node, own_h)
        if candidate_m is None:
            logger.debug(
                f"[Lockfile] MISS for {label}'{dst_posix}': dependency merkle_hash unresolved: "
                f"{list(describe_unresolved_dependencies(node))}."
            )
            return None
        bucket_hashes = self.get_bucket_hashes(bucket)
        if candidate_m in bucket_hashes:
            logger.debug(
                f"[Lockfile] HIT for {label}'{dst_posix}' in bucket '{bucket.value}': cand={format_hash_log(candidate_m)}."
            )
            return NodeHashes(own_hash=own_h, merkle_hash=candidate_m)
        sample_hashes = list(map(format_hash_log, sorted(bucket_hashes)[:5]))
        logger.debug(
            f"[Lockfile] MISS for {label}'{dst_posix}' in bucket '{bucket.value}': "
            f"cand={format_hash_log(candidate_m)} not in bucket (sample={sample_hashes}) "
            f"(own_h={format_hash_log(own_h)})."
        )
        return None

    def contains_hash(self, hash_str: Optional[str]) -> bool:
        """Returns True if the given hash exists in any of the 3 buckets."""
        if hash_str is None:
            return False
        return (
            hash_str in self.config_hashes
            or hash_str in self.hook_hashes
            or hash_str in self.payload_hashes
        )

    def get_all_hashes(self) -> Set[str]:
        """Returns the combined set of all hashes across all 3 buckets."""
        return self.config_hashes | self.hook_hashes | self.payload_hashes
