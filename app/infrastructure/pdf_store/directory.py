"""Directory implementation of the temporary PDF store (docs/phase3/03-cad-and-email-contracts.md, "Temporary
PDF lifecycle"). Used when ``TEMP_PDF_STORE=directory`` (the default).

Rules:

* A file name is always generated here: ``secrets.token_hex(16)`` plus ``.pdf``. Nothing from a request
  (job id, file name, result field) ever becomes part of a path.
* Files are written with mode 0600 to a hidden temporary name in the same directory and moved into place
  with ``os.replace``, so a reader never sees a partial file. The hidden name does not match the
  reference pattern, so the orphan sweep never confuses it with a stored PDF.
* ``delete_pdf`` and ``cleanup_orphans`` only touch regular files whose name matches ``PDF_REF_PATTERN``.
  They never follow symbolic links and never leave the directory.
* The directory is never served over HTTP.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets
import stat
from datetime import datetime
from pathlib import Path

from app.infrastructure.pdf_store.base import is_valid_ref

logger = logging.getLogger("app.cad.storage")

FILE_MODE = 0o600
DIRECTORY_MODE = 0o700


def ensure_directory(directory: Path) -> None:
    directory.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)


def store_pdf(directory: Path, content: bytes) -> str:
    """Write ``content`` under a new random name in ``directory`` and return that name (the reference)."""
    ensure_directory(directory)
    token = secrets.token_hex(16)
    final_name = f"{token}.pdf"
    temporary = directory / f".{token}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, FILE_MODE)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), FILE_MODE)  # the umask can only remove bits, this fixes the mode
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, directory / final_name)
    except BaseException:
        _unlink_quietly(temporary)
        raise
    return final_name


def read_pdf(directory: Path, ref: str) -> bytes | None:
    """The stored bytes, or ``None`` when the reference is invalid, missing or not a regular file."""
    if not is_valid_ref(ref):
        return None
    path = directory / ref
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as handle:
        return handle.read()


def delete_pdf(directory: Path, ref: str) -> bool:
    """Delete one stored PDF. ``True`` when a file was removed, ``False`` when there was nothing to remove.

    Raises ``ValueError`` for a reference that does not match the pattern (it is never used as a path).
    """
    if not is_valid_ref(ref):
        raise ValueError("invalid temporary PDF reference")
    path = directory / ref
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            logger.warning("temporary PDF reference is not a regular file, left alone")
            return False
        os.unlink(path)
    except FileNotFoundError:
        return False
    return True


def cleanup_orphans(directory: Path, older_than: datetime) -> list[str]:
    """Remove stored PDFs whose modification time is before ``older_than``; return the removed names.

    Only regular files named like ``PDF_REF_PATTERN`` are considered. Symbolic links, sub-directories,
    leftovers of other programs and anything else are ignored. Leftover hidden temporary files of an
    interrupted write (``.<hex>.tmp``) older than the limit are removed too.
    """
    removed: list[str] = []
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return removed
    cutoff = older_than.timestamp()
    for entry in entries:
        name = entry.name
        if not (is_valid_ref(name) or _is_temporary_name(name)):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                continue
            os.unlink(entry.path)
        except FileNotFoundError:
            continue
        removed.append(name)
    return removed


class DirectoryPdfStore:
    """The storage functions bound to one directory (the ``TempPdfStore`` of a shared disk)."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def is_valid_ref(self, ref: str) -> bool:
        return is_valid_ref(ref)

    def put(self, content: bytes) -> str:
        return store_pdf(self.directory, content)

    def read(self, ref: str) -> bytes | None:
        return read_pdf(self.directory, ref)

    def delete(self, ref: str) -> bool:
        return delete_pdf(self.directory, ref)

    def sweep(self, older_than: datetime) -> list[str]:
        return cleanup_orphans(self.directory, older_than)


_TEMPORARY_PATTERN = re.compile(r"^\.[a-f0-9]{32}\.tmp$")


def _is_temporary_name(name: str) -> bool:
    return _TEMPORARY_PATTERN.fullmatch(name) is not None


def _unlink_quietly(path: Path) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)
