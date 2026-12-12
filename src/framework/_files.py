"""Checks and staged writes shared by data, outputs, settings and caches."""

from __future__ import annotations

import shutil
import stat
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from framework.errors import FrameworkError, IntegrityError


def check_destination(path: Path, caller: str, overwrite: bool = True) -> None:
    """Check a file before replacing or removing it."""
    check_destinations([path], caller, overwrite)


def check_destinations(paths: Iterable[Path], caller: str, overwrite: bool = True) -> None:
    """Preflight all existing paths before mutating any of them."""
    from framework.data import data_locks, file_key, locked_message

    existing = [p for p in paths if p.exists()]
    if not existing:
        return
    if not overwrite:
        raise FrameworkError(f"File already exists: {existing[0]}. Use overwrite=True to replace.")
    keys = {file_key(p) for p in existing}
    for held in data_locks():
        if file_key(held.file) in keys:
            raise IntegrityError(locked_message(caller, held, "Save under another name."))


@contextmanager
def prepare_file(path: Path) -> Iterator[Path]:
    """Serialize next to the destination before taking a database write lock."""
    with tempfile.TemporaryDirectory(dir=path.resolve().parent, prefix=".fw-") as folder:
        yield Path(folder) / path.name


def install_file(temporary: Path, path: Path) -> None:
    """Replace a file, keeping its mode and symlink target."""
    target = path.resolve() if path.is_symlink() else path
    if target.is_file():
        temporary.chmod(stat.S_IMODE(target.stat().st_mode))
    temporary.replace(target)


@contextmanager
def staged_file(path: Path) -> Iterator[Path]:
    """Replace a file only after a successful write."""
    with prepare_file(path) as temporary:
        yield temporary
        install_file(temporary, path)


def write_text(path: Path, text: str) -> None:
    with staged_file(path) as temporary:
        temporary.write_text(text, encoding="utf-8")


@contextmanager
def recover_files(paths: Iterable[Path]) -> Iterator[None]:
    """Restore a batch of replaced or deleted files on failure.

    Use only with writers that replace whole files. A hard link saves the previous
    contents without copying large datasets. Fall back to copying across devices.
    """
    with tempfile.TemporaryDirectory(prefix="fw-rollback-") as folder:
        previous: dict[Path, Path | None] = {}
        for path in dict.fromkeys(paths):
            if path.is_symlink():
                raise FrameworkError(f"Cannot replace a symbolic link in a batch: {path}")
            backup = None
            if path.exists():
                backup = Path(folder) / str(len(previous))
                try:
                    backup.hardlink_to(path)
                except OSError:
                    shutil.copy2(path, backup)
            previous[path] = backup
        try:
            yield
        except BaseException:
            for path, backup in reversed(previous.items()):
                if backup is None:
                    path.unlink(missing_ok=True)
                elif not path.exists() or not backup.samefile(path):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with staged_file(path) as temp:
                        shutil.copy2(backup, temp)
            raise
