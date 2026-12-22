"""Fresh execution identities shared by the worker, compiler and approval gates."""
from __future__ import annotations

import hashlib
import importlib.metadata
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatch
from pathlib import Path
from stat import S_ISDIR

from bonus_agent.recovery import fingerprint

# Limit concurrent local reads across all cases. Threads start on demand.
# Small manifests and platforms without measured benefits stay sequential.
_READERS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="bonus-code") if os.name == "nt" else None


def _scan(folder, pattern):
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield from _scan(entry.path, pattern)
            elif fnmatch(entry.name, pattern) and entry.is_file():
                yield Path(entry.path), entry


def source_entries(root):
    """Discover sources anew. DirEntry metadata is valid only during this pass."""
    agent = root / "bonus_agent"
    sources = {}
    for folder, pattern in ((agent, "*.py"), (root / "bonus_core", "*.py"),
                            (agent / "scenarios" / "packs", "*.yaml")):
        try:
            mode = folder.stat().st_mode
        except FileNotFoundError:
            # A pack directory may be absent. Errors *during* discovery must
            # propagate, including if a directory disappears while scanning.
            continue
        if not S_ISDIR(mode):
            raise NotADirectoryError(str(folder))
        sources.update(_scan(folder, pattern))
    models = agent / "config" / "models.yaml"
    sources[models] = models
    return sources


def source_paths(root):
    return sorted(source_entries(root))


def _hash(path, *, portable=False):
    data = path.read_bytes()
    if portable:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _digests(paths, *, portable=False):
    # map preserves input order. Every gate schedules fresh reads, including
    # files with unchanged timestamps and sizes. Read errors propagate.
    def read(path):
        return _hash(path, portable=portable)

    if _READERS is not None and len(paths) >= 32:
        return _READERS.map(read, paths)
    return map(read, paths)


def _manifest(root, paths, digests):
    return {p.relative_to(root).as_posix(): value
            for p, value in zip(paths, digests, strict=True)}


def release_label(root):
    """Portable startup diagnostic only. Never authorizes a payment or export."""
    try:
        paths = source_paths(root)
        return fingerprint(_manifest(root, paths, _digests(paths, portable=True)))
    except OSError:
        return None


def strict_profile(root, paths):
    """Hash exact executable bytes and actual dependency versions at each gate."""
    digests = _digests(paths)
    # Resolve installed packages on the calling thread while file reads run.
    versions = {}
    for package in ("openpyxl", "xlsxwriter", "pydantic", "openai", "pandas"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "not-installed"
    return fingerprint({"files": _manifest(root, paths, digests),
                        "python": list(sys.version_info[:3]), "dependencies": versions})


def source_stamp(pairs):
    """Early change detection around model requests. Not used for financial gates."""
    return tuple((str(p), s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                 for p, entry in pairs for s in (entry.stat(),))
