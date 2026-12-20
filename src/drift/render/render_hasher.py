"""Deterministic cryptographic hashing and Merkle tree hash calculations.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Disk & Primitive Hashing
       - resolve_hash_path_key normalizes a path to a package-relative POSIX
         key when inside package_render_dir (or absolute POSIX otherwise).
       - hash_file_disk hashes (path_key, mode_oct, content) and
         hash_directory_disk hashes (DIR, path_key, mode_oct) with SHA-256;
         hash_text hashes raw text payloads.
       - format_hash_log shortens hashes and hash collections for readable logs.

    2. Node & Merkle Hash Assembly
       - compute_node_own_hash dispatches by Node subtype to existing own_hash,
         hash_directory_disk, hash_file_disk, or hash_text.
       - combine_merkle_hash joins a node's class name, own_hash, and resolved
         prerequisite merkle_hashes (shared with RenderLockfile.check_lockfile_matches
         so cache probes and post-digest hashing use one formula), reporting
         unresolved prerequisites via describe_unresolved_dependencies.
       - compute_merkle_node_hash populates NodeHashes via combine_merkle_hash
         (returning None if own_hash or any dependency hash is unresolved).

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Log Formatting, Path Key Normalization & Low-Level Disk/Byte Hashes
        format_hash_log(hash_val, length) -> str
        resolve_hash_path_key(path, package_render_dir) -> str
        hash_text(text) -> str
        hash_file_disk(file_path, package_render_dir) -> Optional[str]
        hash_directory_disk(dir_path, package_render_dir) -> Optional[str]

    Layer 2: Node Hashing & Merkle Invariants
        compute_node_own_hash(node, package_render_dir) -> Optional[str]
        describe_unresolved_dependencies(node) -> Tuple[str, ...]
        combine_merkle_hash(node, own_hash) -> Optional[str]
        compute_merkle_node_hash(node, package_render_dir) -> Optional[str]
===============================================================================
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

from ..utils.func_utils import when_none, when_not_none
from ..utils.path_utils import to_relative_posix
from .render_dag import (
    Node,
    FileNode,
    DirectoryNode,
    PackagePayloadNode,
    PackageHooksNode,
)


def format_hash_log(hash_val: Any, length: int = 10) -> str:
    """Formats a hash or hash collection into a shortened string (first N chars, default 10) for clean log presentation."""
    if hash_val is None:
        return "none"
    if isinstance(hash_val, str):
        if not hash_val:
            return "none"
        if ":" in hash_val:
            return ":".join(format_hash_log(part, length) for part in hash_val.split(":"))
        return hash_val[:length]
    if isinstance(hash_val, (list, tuple, set)):
        return "[" + ", ".join(format_hash_log(item, length) for item in hash_val) + "]"
    return str(hash_val)[:length]


# =====================================================================
# Layer 1: Low-Level Disk & Byte Hashes
# =====================================================================

def resolve_hash_path_key(path: Path, package_render_dir: Optional[Path] = None) -> str:
    """Returns package-relative POSIX path if within package_render_dir, or absolute POSIX path otherwise."""
    if package_render_dir is not None:
        return to_relative_posix(path.resolve(), package_render_dir.resolve())
    return path.resolve().as_posix()


def hash_text(text: str) -> str:
    """Computes a deterministic SHA-256 hex digest over UTF-8 encoded text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_file_disk(file_path: Path, package_render_dir: Optional[Path] = None) -> Optional[str]:
    """Computes SHA-256 hash of a file on disk combining path, mode, and content.

    If package_render_dir is provided and file_path is within it, uses the package-relative
    POSIX path for the path segment of the hash; otherwise uses the absolute POSIX path.
    Returns None if the file does not exist or is not a regular file.
    """
    if not file_path.is_file():
        return None
    mode_oct = oct(file_path.stat().st_mode & 0o777)
    content = file_path.read_bytes()
    path_key = resolve_hash_path_key(file_path, package_render_dir)
    hasher = hashlib.sha256()
    hasher.update(path_key.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(mode_oct.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(content)
    return hasher.hexdigest()


def hash_directory_disk(dir_path: Path, package_render_dir: Optional[Path] = None) -> Optional[str]:
    """Computes SHA-256 hash of a directory on disk combining path and mode.

    If package_render_dir is provided and dir_path is within it, uses the package-relative
    POSIX path for the path segment of the hash; otherwise uses the absolute POSIX path.
    Returns None if the path does not exist or is not a directory.
    """
    if not dir_path.is_dir():
        return None
    mode_oct = oct(dir_path.stat().st_mode & 0o777)
    path_key = resolve_hash_path_key(dir_path, package_render_dir)
    hasher = hashlib.sha256()
    hasher.update(b"DIR\0")
    hasher.update(path_key.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(mode_oct.encode("utf-8"))
    return hasher.hexdigest()


# =====================================================================
# Layer 2: Node Hashing & Merkle Invariants
# =====================================================================

def compute_node_own_hash(node: Node, package_render_dir: Optional[Path] = None) -> Optional[str]:
    """Computes the own_hash for a given Node from disk or raw content.

    - TextNode / JsonNode / CachedNode: returns existing own_hash.
    - IndependentFileNode: hashes source asset from disk (absolute path).
    - FileNode (StaticFileNode, EngineOutputFileNode, PackageConfigNode):
      hashes rendered target artifact from disk (package-relative if inside package_render_dir).
    - DirectoryNode: hashes directory presence and permissions on disk.
    - PackageHooksNode / PackagePayloadNode: hashes type name and package name.
    """
    if node.own_hash is not None:
        return node.own_hash

    if isinstance(node, DirectoryNode):
        return hash_directory_disk(node.dst_path, package_render_dir=package_render_dir)
    elif isinstance(node, FileNode):
        return hash_file_disk(node.dst_path, package_render_dir=package_render_dir)
    elif isinstance(node, (PackageHooksNode, PackagePayloadNode)):
        return hash_text(f"{node.__class__.__name__}:{node.value}")
    else:
        return hash_text(node.value)


def describe_unresolved_dependencies(node: Node) -> Tuple[str, ...]:
    """Returns display labels (POSIX dst/src path or node value) of prerequisites whose merkle_hash is unresolved."""
    def _label(dep: Node) -> str:
        path = when_none(getattr(dep, "dst_path", None), lambda: getattr(dep, "src_path", None))
        return when_none(when_not_none(path, lambda p: p.as_posix()), dep.value)

    return tuple(map(_label, filter(lambda dep: dep.merkle_hash is None, node.depends_on)))


def combine_merkle_hash(node: Node, own_hash: str) -> Optional[str]:
    """Combines node class name, own_hash, and resolved prerequisite merkle_hashes into a Merkle hash.

    Shared by `compute_merkle_node_hash` (post-digest) and `RenderLockfile.check_lockfile_matches`
    (pre-digest cache probe) so both evaluate the identical formula. Returns None when any
    prerequisite merkle_hash is unresolved.
    """
    if describe_unresolved_dependencies(node):
        return None
    dep_hashes: Tuple[str, ...] = tuple(filter(None, map(lambda dep: dep.merkle_hash, node.depends_on)))
    return hash_text(":".join((node.__class__.__name__, own_hash, *dep_hashes)))


def compute_merkle_node_hash(node: Node, package_render_dir: Optional[Path] = None) -> Optional[str]:
    """Computes and populates NodeHashes for a given Node using its dependencies.

    Returns None if the node's own_hash cannot be resolved (e.g. unrendered on disk)
    or if any prerequisite in depends_on has an unresolved merkle_hash.
    """
    if node.merkle_hash is not None:
        return node.merkle_hash

    from .render_cache import NodeHashes

    own_h = when_none(node.own_hash, lambda: compute_node_own_hash(node, package_render_dir=package_render_dir))
    if own_h is None:
        node.hashes = NodeHashes(own_hash=None, merkle_hash=None)
        logger.debug(
            f"[Merkle Hash] Failed to resolve own_hash for {node.__class__.__name__} "
            f"(value='{node.value}')."
        )
        return None

    m_hash = combine_merkle_hash(node, own_h)
    node.hashes = NodeHashes(own_hash=own_h, merkle_hash=m_hash)
    if m_hash is None:
        logger.debug(
            f"[Merkle Hash] Failed for {node.__class__.__name__} "
            f"('{node.value}'): unresolved deps {list(describe_unresolved_dependencies(node))}."
        )
    return m_hash
