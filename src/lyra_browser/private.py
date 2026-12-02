"""Owner-only files and directories for what lyra keeps on disk.

Captures, HARs with response bodies, downloads, deliverables, the audit trail and a
profile import's staged cookies all come from the person's logged-in browser. On a host
where other users can traverse ``$HOME`` (a 0755 home, a shared dev box), the defaults of
``mkdir`` and ``open`` (0755 and 0644 under umask 022) let them read every one. So each
directory lyra makes for them is 0700 and each file 0600, whatever the umask.

Only the mode changes; ``chmod`` on a path the process does not own fails quietly, since
an operator who points ``LYRA_BROWSER_DOWNLOAD_DIR`` at a shared directory chose that.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

DIR_MODE = 0o700
FILE_MODE = 0o600


def private_dir(path: Path | str, *, close_existing: bool = False) -> Path:
    """``mkdir -p`` with every directory it makes owner-only.

    A directory that already exists keeps its mode, unless ``close_existing`` (lyra's own
    data dir): an operator who points the download or capture dir at a group-shared
    directory chose its mode, and lyra does not take that away.
    """
    path = Path(path)
    missing = []
    for parent in (path, *path.parents):
        if parent.exists():
            break
        missing.append(parent)
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    for made in (*missing, *((path,) if close_existing else ())):
        with contextlib.suppress(OSError):
            os.chmod(made, DIR_MODE)
    return path


def private_file(path: Path | str) -> Path:
    """Make an existing file owner-only (after a copy or a save that set its own mode)."""
    with contextlib.suppress(OSError):
        os.chmod(path, FILE_MODE)
    return Path(path)


def write_private(path: Path | str, data: bytes | str) -> Path:
    """Write ``data`` to ``path``, created (or truncated) owner-only."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(raw)
    finally:
        if fd >= 0:
            os.close(fd)
    return private_file(path)


def open_private_append(path: Path | str):
    """A text handle appending to ``path``, which is created owner-only."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, FILE_MODE)
    private_file(path)
    return os.fdopen(fd, "a", encoding="utf-8")
