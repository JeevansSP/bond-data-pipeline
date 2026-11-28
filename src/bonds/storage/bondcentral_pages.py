"""Store immutable BondCentral pages at their dated paths and share identical copies."""

from __future__ import annotations

import datetime as dt
import errno
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def _lock_directory(directory: Path, *, exclusive: bool) -> Iterator[None]:
    """Coordinate page replacement and compaction without a persistent lock file."""
    import fcntl

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def write_page(path: Path, content: bytes) -> None:
    """Publish a complete page atomically, including when replacing a shared inode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as scratch:
        staged = Path(scratch) / path.name
        staged.write_bytes(content)
        with _lock_directory(path.parent, exclusive=True) if os.name == "posix" else nullcontext():
            if path.exists() and not path.is_symlink():
                staged.chmod(stat.S_IMODE(path.stat().st_mode))
            staged.replace(path)


def snapshot_dirs(root: Path, *, before: dt.date) -> list[Path]:
    """Dated snapshot directories strictly before the cutoff, oldest first."""
    pattern = "[0-9]" * 4 + "-" + "[0-9]" * 2 + "-" + "[0-9]" * 2
    return sorted(
        p
        for p in root.glob(pattern)
        if p.name < before.isoformat() and not p.is_symlink() and p.is_dir()
    )


def compact_snapshot(previous: Path, current: Path, *, apply: bool) -> tuple[int, int]:
    """Count duplicate pages and reclaimable allocated bytes, optionally sharing their inodes.

    Lock the older directory first. Both page names stay stable from comparison through
    replacement, including if another process refreshes a historical snapshot concurrently.
    """
    if os.name != "posix":
        raise OSError(errno.ENOTSUP, "Snapshot compaction requires POSIX directory locks")
    pages = allocated = 0
    with (
        _lock_directory(previous, exclusive=False),
        _lock_directory(current, exclusive=apply),
        TemporaryDirectory(dir=current) if apply else nullcontext(str(current)) as scratch,
    ):
        staged = Path(scratch) / "page"
        for page in current.glob("page_*.json"):
            old = previous / page.name
            if page.is_symlink() or old.is_symlink() or not page.is_file() or not old.is_file():
                continue
            current_stat, old_stat = page.stat(), old.stat()
            if (
                current_stat.st_size != old_stat.st_size
                or current_stat.st_dev != old_stat.st_dev
                or current_stat.st_ino == old_stat.st_ino
                or current_stat.st_mode != old_stat.st_mode
                or current_stat.st_uid != old_stat.st_uid
                or current_stat.st_gid != old_stat.st_gid
                or page.read_bytes() != old.read_bytes()
            ):
                continue
            if apply:
                try:
                    staged.hardlink_to(old)
                except OSError as exc:
                    if exc.errno in {errno.EMLINK, errno.ENOTSUP, errno.EPERM, errno.EXDEV}:
                        continue  # This volume cannot share the inode. Both copies are intact.
                    raise
                staged.replace(page)
            pages += 1
            if current_stat.st_nlink == 1:
                allocated += current_stat.st_blocks * 512
    return pages, allocated
