"""Held-out judge inputs: evaluation material the worker never has in its worktree.

`protected_paths` stop a worker *editing* the judge's files, but it can still read them,
and an agent that reads the benchmark's inputs can special-case them. A holdout lives
outside the repository and is copied into the judge's own checkout only for the stages
marked `private`, whose output is withheld from every agent prompt.

This is a control against leakage and temptation, not a security boundary: on the host,
the worker runs as the operator and could read the source directory if it went looking.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from dataclasses import dataclass
from typing import List, Tuple

from freemad.config import Config

MAX_HOLDOUT_FILES = 5000
MAX_HOLDOUT_BYTES = 100 * 1024 * 1024

PRIVATE_OUTPUT_WITHHELD = "[withheld: private stage output is not recorded]"


class HoldoutError(Exception):
    """A holdout cannot be read, hashed, placed or removed: the run cannot go on."""


class HoldoutCollision(HoldoutError):
    """The candidate occupies a holdout destination. Its fault, so it is rejected; the
    message names the configured destination only."""


@dataclass(frozen=True)
class HoldoutFile:
    dest: str
    rel: str  # posix path under dest; "" when the source is a single file
    data: bytes
    mode: int


@dataclass(frozen=True)
class HoldoutSnapshot:
    """The holdout read once: what is hashed is exactly what gets placed."""

    files: Tuple[HoldoutFile, ...]
    dests: Tuple[str, ...]
    digest: str


def _raise_walk_error(exc: OSError) -> None:
    raise HoldoutError(
        f"holdout source cannot be read: {exc.filename}: {exc.strerror}"
    ) from exc


def _paths(source: Path) -> List[Tuple[str, Path]]:
    """Every regular file under `source`, as (posix relative path, path), sorted.

    Symlinks and special files are refused rather than followed: a link would copy
    whatever it points at into a directory candidate code can read.
    """
    info = os.lstat(source)
    if stat.S_ISLNK(info.st_mode):
        raise HoldoutError(f"holdout source {source} is a symlink")
    if stat.S_ISREG(info.st_mode):
        return [("", source)]
    if not stat.S_ISDIR(info.st_mode):
        raise HoldoutError(f"holdout source {source} is not a file or directory")
    found: List[Tuple[str, Path]] = []
    for root, dirs, names in os.walk(
        source, followlinks=False, onerror=_raise_walk_error
    ):
        dirs.sort()
        for name in sorted(dirs) + sorted(names):
            path = Path(root) / name
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                raise HoldoutError(f"holdout source contains a symlink: {path}")
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise HoldoutError(f"holdout source contains a special file: {path}")
            found.append((path.relative_to(source).as_posix(), path))
            if len(found) > MAX_HOLDOUT_FILES:
                raise HoldoutError(
                    f"holdout source {source} has more than {MAX_HOLDOUT_FILES} files"
                )
    return sorted(found)


def _read_capped(path: Path, room: int) -> bytes:
    """Read a regular file without following a link, refusing more than `room` bytes."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise HoldoutError(f"holdout source contains a special file: {path}")
        data = handle.read(room + 1)
    if len(data) > room:
        raise HoldoutError(f"holdout sources exceed {MAX_HOLDOUT_BYTES} bytes in total")
    return data


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def check_sources(cfg: Config) -> None:
    """Every holdout source exists and is outside the repository being evolved.

    Inside the repository it would be in every worktree -- or, if untracked, one `ls`
    away from where the worker is told to look.
    """
    repo = Path(cfg.evolve.repo_path).resolve()
    for entry in cfg.evolve.judge.holdout:
        source = Path(entry.source)
        if not os.path.lexists(source):
            raise HoldoutError(f"holdout source does not exist: {source}")
        resolved = source.resolve()
        if _is_within(resolved, repo) or _is_within(repo, resolved):
            raise HoldoutError(
                f"holdout source {source} must be outside evolve.repo_path ({repo}): "
                "inside it the worker has the files in its own worktree"
            )


def load(cfg: Config) -> HoldoutSnapshot:
    """Read every holdout into memory, within the limits, and hash it.

    The limits are totals across all sources. The digest covers destinations, relative
    file names, modes' executable bit and bytes -- not where the sources live, so moving
    an identical holdout does not change what the judge is.
    """
    check_sources(cfg)
    files: List[HoldoutFile] = []
    total = 0
    digest = hashlib.sha256()
    try:
        for entry in cfg.evolve.judge.holdout:
            digest.update(b"\x00dest\x00" + entry.dest.encode())
            for rel, path in _paths(Path(entry.source)):
                if len(files) >= MAX_HOLDOUT_FILES:
                    raise HoldoutError(
                        f"holdout sources have more than {MAX_HOLDOUT_FILES} files"
                    )
                data = _read_capped(path, MAX_HOLDOUT_BYTES - total)
                total += len(data)
                executable = bool(os.lstat(path).st_mode & stat.S_IXUSR)
                digest.update(b"\x00file\x00" + rel.encode() + b"\x00")
                digest.update(b"x" if executable else b"-")
                digest.update(hashlib.sha256(data).digest())
                files.append(
                    HoldoutFile(
                        dest=entry.dest,
                        rel=rel,
                        data=data,
                        mode=0o755 if executable else 0o644,
                    )
                )
    except OSError as exc:
        raise HoldoutError(
            f"holdout source cannot be read: {exc.filename}: {exc.strerror}"
        ) from exc
    return HoldoutSnapshot(
        files=tuple(files),
        dests=tuple(e.dest for e in cfg.evolve.judge.holdout),
        digest=digest.hexdigest(),
    )


def holdout_digest(cfg: Config) -> str:
    """Digest of the holdout as it is on disk now; "" when none is configured."""
    if not cfg.evolve.judge.holdout:
        return ""
    return load(cfg).digest


def place(snapshot: HoldoutSnapshot, judge_dir: Path) -> None:
    """Write the snapshot into the judge's checkout. Call once, before private stages.

    A destination that already exists is never replaced: the candidate may have put a
    symlink there, and following it would copy the holdout wherever it points.
    """
    for dest in snapshot.dests:
        if os.path.lexists(judge_dir / dest):
            raise HoldoutCollision(
                f"holdout destination '{dest}' already exists in the candidate"
            )
    try:
        for item in snapshot.files:
            out = (
                judge_dir / item.dest / item.rel if item.rel else judge_dir / item.dest
            )
            out.parent.mkdir(parents=True, exist_ok=True)
            # O_EXCL | O_NOFOLLOW: never write through something that appeared since.
            fd = os.open(
                out,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                item.mode,
            )
            with os.fdopen(fd, "wb") as handle:
                # Not left to the umask: the mode is part of what was hashed.
                os.fchmod(handle.fileno(), item.mode)
                handle.write(item.data)
    except OSError as exc:
        remove(snapshot.dests, judge_dir)
        raise HoldoutError(f"holdout could not be placed: {exc.strerror}") from exc


def remove(dests: Tuple[str, ...], judge_dir: Path) -> None:
    """Delete placed holdouts; raise if any of it is still there afterwards.

    Deleting the whole checkout later is best-effort by design, so the holdout does not
    rely on it.
    """
    import shutil

    remaining: List[str] = []
    for dest in dests:
        target = judge_dir / dest
        if target.is_symlink() or target.is_file():
            try:
                target.unlink()
            except OSError:
                pass
        elif target.is_dir():
            # rmtree unlinks a symlink it meets rather than descending into it.
            shutil.rmtree(target, ignore_errors=True)
        if os.path.lexists(target):
            remaining.append(dest)
    if remaining:
        raise HoldoutError(
            f"holdout destination(s) {remaining} could not be removed from {judge_dir}"
        )
