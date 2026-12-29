"""The ONE atomic writer: a temp file in the target's directory, flushed and fsynced, given the mode a plain
`open(path, "w")` would create (0666 minus the umask), then `os.replace`d over the target. A reader sees the
old file or the new one, never a part. On any failure the temp file is removed and the target is untouched.

Three shapes, one mechanism:
  write_atomic(path, data)          one file, all at once (str is written as UTF-8)
  with atomic_writer(path) as f:    one file, streamed (the rows of a dataset)
  publish([(path, data), ...])      several files: every temp written first, then replaced in order, so
                                    the LAST path is the commit marker (a reader that sees it sees all)

The umask is honoured for every file (fleet canon review, 2026-12-29). mkstemp creates 0600, so before
this module only profiles_export restored the plain-write mode; the rest left 0600 files, which no rule
asked for. Rejected: 0600 everywhere. These files are profiles, locks, plans and dataset rows, not secrets
(no secret value is ever written; see README "Secrets"), and the operator's umask is the policy for them.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import IO

__all__ = ["atomic_writer", "publish", "write_atomic"]


def _plain_mode() -> int:
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def _temp(path: Path) -> tuple[int, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    return tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")


def _finish(f: IO, tmp: str) -> None:
    f.flush()
    os.fsync(f.fileno())
    os.chmod(tmp, _plain_mode())


def _write_temp(path: Path, data: str | bytes) -> str:
    """The temp file for `path`, written, fsynced and given the plain mode; the caller replaces or removes it."""
    fd, tmp = _temp(path)
    try:
        if isinstance(data, bytes):
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                _finish(f, tmp)
        else:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(data)
                _finish(f, tmp)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return tmp


def write_atomic(path: Path, data: str | bytes) -> None:
    """Replace `path` with `data` atomically (str as UTF-8, newlines as given)."""
    tmp = _write_temp(path, data)
    try:
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextmanager
def atomic_writer(path: Path) -> Generator[IO[str]]:
    """A text file (UTF-8, `\\n` newlines) that replaces `path` only when the block ends without an error."""
    fd, tmp = _temp(path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            yield f
            _finish(f, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def publish(files: Sequence[tuple[Path, str | bytes]], check=None) -> None:
    """Write every file's temp, run `check(temps)` (paths in the same order; raise to abort, nothing is
    replaced), then replace them in order. Leftover temps are removed on any failure."""
    temps: list[str] = []
    try:
        for path, data in files:
            temps.append(_write_temp(Path(path), data))
        if check is not None:
            check([Path(t) for t in temps])
        for i, (path, _) in enumerate(files):
            os.replace(temps[i], path)
            temps[i] = ""
    finally:
        for tmp in temps:
            if tmp:
                Path(tmp).unlink(missing_ok=True)
