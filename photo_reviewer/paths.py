"""Path helpers shared by the scanner, the pipeline and the web layer.

Windows treats ``E:\\Photos`` and ``e:\\photos`` as the same directory, but
SQLite string comparison does not. Without canonicalisation the same folder can
be indexed twice under two spellings, and the gallery then shows an empty album
for whichever spelling the user happens to type. ``canonical_path`` resolves a
path to the on-disk spelling so every stored path compares equal.
"""

from __future__ import annotations

import os
import sys

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

_DARWIN_F_GETPATH = getattr(fcntl, "F_GETPATH", None) if fcntl is not None else None


def _darwin_canonical_case(resolved: str) -> str:
    """Resolve the on-disk casing of ``resolved`` on macOS case-insensitive APFS.

    ``os.path.realpath`` resolves symlinks on macOS but leaves the caller's
    casing intact (e.g. ``/USERS/...`` stays uppercase). Opening the longest
    existing ancestor and querying ``F_GETPATH`` returns the canonical kernel
    spelling in one syscall without scanning directories.
    """
    if sys.platform != "darwin" or _DARWIN_F_GETPATH is None or not resolved:
        return resolved
    current = resolved
    tail: list[str] = []
    while current:
        if os.path.exists(current):
            try:
                fd = os.open(current, os.O_RDONLY)
            except OSError:
                return resolved
            try:
                buf = fcntl.fcntl(fd, _DARWIN_F_GETPATH, b"\x00" * 1024)
            except OSError:
                return resolved
            finally:
                os.close(fd)
            actual = buf.split(b"\x00", 1)[0].decode(
                sys.getfilesystemencoding() or "utf-8", errors="surrogateescape"
            )
            if not tail:
                return actual
            return os.path.join(actual, *reversed(tail))
        parent, name = os.path.split(current)
        if parent == current:
            return resolved
        if name:
            tail.append(name)
        current = parent
    return resolved


def canonical_path(path: str | None) -> str:
    """Return the canonical absolute form of ``path``.

    The result is what ``os.path.realpath`` reports on this filesystem, plus
    on-disk case normalisation on Windows and macOS APFS. Non-existent paths
    (trash entries, deleted originals) still resolve their existing prefix
    canonically and keep the remaining tail lexically.
    """
    if not path:
        return ""
    expanded = os.path.expanduser(str(path).strip())
    if not expanded:
        return ""
    resolved = os.path.realpath(os.path.abspath(expanded))
    return _darwin_canonical_case(resolved)


def canonical_folder(path: str | None) -> str:
    """Canonicalise a photo folder, raising when it is not a directory."""
    resolved = canonical_path(path)
    if not resolved or not os.path.isdir(resolved):
        raise NotADirectoryError(f"文件夹不存在或所在磁盘未连接: {resolved or path}")
    return resolved


def same_path(left: str | None, right: str | None) -> bool:
    """Compare two paths the way the filesystem does."""
    if not left or not right:
        return False
    return os.path.normcase(canonical_path(left)) == os.path.normcase(
        canonical_path(right)
    )


def is_within(child: str | None, parent: str | None) -> bool:
    """Return True when ``child`` resolves inside ``parent``.

    Used as a guard before touching the filesystem with a path that ultimately
    came from the browser.
    """
    child_path = canonical_path(child)
    parent_path = canonical_path(parent)
    if not child_path or not parent_path:
        return False
    try:
        return os.path.commonpath(
            [os.path.normcase(child_path), os.path.normcase(parent_path)]
        ) == os.path.normcase(parent_path)
    except ValueError:  # different drives
        return False


def is_in_named_dir(path: str | None, name: str) -> bool:
    """Return True when a directory called ``name`` is one of ``path``'s parents.

    This is the last line of defence before an irreversible ``os.remove``: the
    only files the app is allowed to erase outright are the ones it put in its
    own ``.photo-trash``/``.photo-review-cache`` directories. A row whose
    ``path`` or ``original_path`` somehow still points at a live photo is refused
    by this check, so a stale database entry can never delete an original.
    """
    if not path or not name:
        return False
    resolved = canonical_path(path)
    if not resolved:
        return False
    wanted = os.path.normcase(name)
    parts = os.path.normcase(resolved).split(os.sep)
    # The final component is the file itself, so only its ancestors count.
    return any(part == wanted for part in parts[:-1])
