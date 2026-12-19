"""Replace a workspace ``cli.json`` that may be a person's own project settings.

Two writers merge Kiro Crew's keys into ``<work_dir>/.kiro/settings/cli.json``: the
effort and Tool Search overlay (``providers/acp_cli_overlay.py``) and native skill
projection's inheritance overlay (``acp/skill_projection_parts``). Both hold the
shared settings lock (``workspace_cli_settings``) and replace the file whole, and the
file can be the person's own: checked into their project, linked from their dotfiles,
shared with a group. :func:`publish` is the one replacement both use, so the file
comes back the way it was in everything but its content:

* a link at the name, or anything that is not a regular file, is left as it is
  (:class:`CliJsonNotReplaceable`): a replacement would detach the name from the
  file the link points at;
* the permission bits and ACL are carried onto the new file (the macOS extended ACL
  and the Windows DACL too); inside the data home the owner-only default applies;
* a replacement that would not keep the file's owner and group is not made
  (:class:`CliJsonNotReplaceable`): in a setgid folder the new file takes the
  folder's group, which can hand its members a file they could not read;
* a file that changed after its writer read it is not replaced
  (:class:`CliJsonChanged`). An editor saves without Kiro Crew's lock, so the writer
  takes :func:`snapshot` before it reads and passes it here; the writer re-reads and
  merges again, or gives up, rather than publish a document that drops that save.

Where the platform can walk and rename through a folder descriptor (POSIX), the
settings folder is pinned one component at a time, the replaced file is opened
relative to it without following a link and without blocking, and the replacement
is staged and renamed through it, so the mode and ACL are read from that file.
Windows replaces by name. Both errors are ``OSError`` so a caller that answers a
failed write already answers these.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kiro_crew import pinned_fs, platform_compat
from kiro_crew.atomic_write import (
    atomic_write,
    open_access_control_source,
    pinned_parent_replace_supported,
)
from kiro_crew.bounded_read import bounded_read_fd, bounded_read_regular_file
from kiro_crew.owner_only_files import is_owner_only_target

#: What was at the name: device, inode, size, the modification and change times, and a
#: digest of the content. The digest is what tells an in-place save of the same size
#: from no save at all: the kernel stamps times at a coarse tick, so two writes a few
#: milliseconds apart can leave the other five equal.
Identity = tuple[int, int, int, int, int, str]

#: The largest file a digest is taken of. A settings file is kilobytes, and the
#: overlay neither reads nor rewrites one past this size; a larger file is identified
#: by its size and times only, so taking its identity reads none of it.
_DIGEST_LIMIT = 1024 * 1024


class CliJsonNotReplaceable(OSError):
    """The file is one a replacement would change other than in content; it is left as it is."""


class CliJsonChanged(OSError):
    """The file is not the one its writer read: another program saved it in between."""


def _identity(info: os.stat_result, digest: str) -> Identity:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, digest)


def _content_digest(info: os.stat_result, read: Callable[[], bytes]) -> str:
    """The digest of the regular file *info* describes, read with *read*, or ``""``.

    ``""`` for anything that is not a regular file, a file past :data:`_DIGEST_LIMIT`
    (not read at all) and one that does not read.
    """
    if not stat.S_ISREG(info.st_mode) or info.st_size > _DIGEST_LIMIT:
        return ""
    try:
        return hashlib.sha256(read()).hexdigest()
    except OSError:
        return ""


def _read_by_name(path: Path) -> bytes:
    """*path*'s bytes, opened non-blocking so a FIFO at the name cannot park the caller."""
    return bounded_read_regular_file(os.fspath(path), _DIGEST_LIMIT + 1)


def snapshot(path: Path) -> Identity | None:
    """What is at *path* now, taken BEFORE a writer reads it; ``None`` when nothing is.

    Taken first, so a save that lands between this and the read makes :func:`publish`
    refuse rather than pass. Blocking: it reads the file.
    """
    try:
        named = os.lstat(path)
    except FileNotFoundError:
        return None
    return _identity(named, _content_digest(named, lambda: _read_by_name(path)))


def publish(
    path: Path,
    text: str,
    *,
    expected: Identity | None,
    write: Callable[..., Any] = atomic_write,
) -> None:
    """Replace *path* with *text*, or create it, keeping what the file it replaces had.

    *expected* is the :func:`snapshot` the writer took before it read; ``None`` means
    it read the file as absent. *write* is the ``atomic_write`` to publish with, so a
    caller's own patch seam for it still holds. Raises :class:`CliJsonNotReplaceable`
    and :class:`CliJsonChanged`, and any other ``OSError`` of the write.
    """
    try:
        named = os.lstat(path)
    except FileNotFoundError:
        if expected is not None:
            raise CliJsonChanged(f"{path} was removed after it was read; it is not recreated")
        write(path, text, newline="")  # atomic: readers never see a partial file
        return
    if platform_compat.is_link_or_junction(path) or not stat.S_ISREG(named.st_mode):
        raise CliJsonNotReplaceable(f"{path} is not a regular file; it is left unchanged")
    if expected is None or _identity(named, expected[5])[:5] != expected[:5]:
        raise CliJsonChanged(f"{path} changed after it was read; it is left unchanged")
    dir_fd = _pin_folder(path)
    source: int | None = None
    try:
        source = _open_replaced(path, dir_fd)
        held = os.fstat(source) if source is not None else named
        if not stat.S_ISREG(held.st_mode):
            raise CliJsonNotReplaceable(f"{path} is not a regular file; it is left unchanged")
        opened = source
        if opened is not None:
            digest = _content_digest(held, lambda: bounded_read_fd(opened, _DIGEST_LIMIT + 1))
        else:
            digest = _content_digest(held, lambda: _read_by_name(path))
        if _identity(held, digest) != expected:
            raise CliJsonChanged(f"{path} changed after it was read; it is left unchanged")
        if not _keeps_ownership(path, held, dir_fd):
            raise CliJsonNotReplaceable(
                f"{path} would lose its owner or group if replaced; it is left unchanged"
            )
        write(
            path,
            text,
            newline="",
            mode=None if is_owner_only_target(path) else stat.S_IMODE(held.st_mode),
            preserve_access_control_from=source,
            parent_dir_fd=dir_fd,
            preserve_windows_dacl=True,
            on_staged=lambda fd: _check_staged_ownership(path, held, fd),
        )
    finally:
        for fd in (source, dir_fd):
            if fd is not None:
                os.close(fd)


def _pin_folder(path: Path) -> int | None:
    """A descriptor for *path*'s folder, walked one component at a time, or ``None``.

    ``None`` where the platform cannot walk or rename through a folder descriptor
    (Windows), which replaces by name.
    """
    if not (pinned_fs.supports_pinned_walk() and pinned_parent_replace_supported()):
        return None
    return pinned_fs.pin_parent(
        os.path.realpath(path.parent), what="workspace CLI settings folder", refusal=OSError
    )


def _open_replaced(path: Path, dir_fd: int | None) -> int | None:
    """The replaced file's descriptor for the carry, or ``None`` where there is nothing to carry.

    Relative to *dir_fd*, without following a link and non-blocking, so a FIFO swapped
    in at the name cannot park the write in ``open``.
    """
    if dir_fd is None:
        return open_access_control_source(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    return os.open(path.name, flags, dir_fd=dir_fd)


def _keeps_ownership(path: Path, held: os.stat_result, dir_fd: int | None) -> bool:
    """Whether a file this process creates in *path*'s folder gets *held*'s owner and group.

    Its owner is this process's; its group is the folder's on macOS and the BSDs, and
    on Linux when the folder is setgid, else this process's. Always true where files
    have no POSIX owner (Windows).
    """
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return True
    if held.st_uid != geteuid():
        return False
    folder = os.fstat(dir_fd) if dir_fd is not None else os.stat(path.parent)
    return held.st_gid == _new_file_group(folder)


def _new_file_group(folder: os.stat_result) -> int:
    """The group a file this process creates in *folder* gets (POSIX)."""
    from_folder = sys.platform == "darwin" or "bsd" in sys.platform
    if from_folder or folder.st_mode & stat.S_ISGID:
        return folder.st_gid
    return os.getegid()


def _check_staged_ownership(path: Path, held: os.stat_result, fd: int) -> None:
    """Refuse a staged replacement whose owner or group is not *held*'s (the write is undone)."""
    if getattr(os, "geteuid", None) is None:
        return
    staged = os.fstat(fd)
    if (staged.st_uid, staged.st_gid) != (held.st_uid, held.st_gid):
        raise CliJsonNotReplaceable(
            f"{path} would lose its owner or group if replaced; it is left unchanged"
        )
