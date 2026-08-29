"""Authenticated, bounded process control for live Evolve runs."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import time
import uuid
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

from freemad.evolve.models import EvolveRunOwner


def capture_run_owner(
    run_id: str, pid: int, command_token: str
) -> EvolveRunOwner:
    """Create a lease record for a controller whose argv contains ``command_token``."""
    return EvolveRunOwner(
        run_id=run_id,
        pid=pid,
        owner_token=str(uuid.uuid4()),
        command_token=command_token,
        acquired_at_ms=int(time.time() * 1000),
    )


def process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = _process_state(pid)
    return state is None or not state.startswith("Z")


def process_has_command_token(pid: int, command_token: str) -> bool:
    """Authenticate a PID against an exact token in its current argv."""
    if not command_token or pid <= 0:
        return False
    return command_token in _process_argv(pid)


def terminate_owned_process_tree(
    owner: EvolveRunOwner, grace_seconds: float = 0.5
) -> bool:
    """Terminate an authenticated controller and all observable descendants.

    The controller is stopped before descendants are enumerated, closing the race in
    which another worker could be launched between the tree snapshot and termination.
    Returns ``False`` without signaling when ownership cannot be authenticated.
    """
    if owner.pid == os.getpid() or not process_has_command_token(
        owner.pid, owner.command_token
    ):
        return False

    try:
        os.kill(owner.pid, signal.SIGSTOP)
    except ProcessLookupError:
        return True

    if not process_has_command_token(owner.pid, owner.command_token):
        _signal((owner.pid,), signal.SIGCONT)
        return False

    descendants = descendant_pids(owner.pid)
    _signal(descendants, signal.SIGTERM)
    _signal((owner.pid,), signal.SIGTERM)
    _signal((owner.pid,), signal.SIGCONT)

    deadline = time.monotonic() + max(0.0, grace_seconds)
    observed = (*descendants, owner.pid)
    while time.monotonic() < deadline and any(
        process_is_alive(pid) for pid in observed
    ):
        time.sleep(0.02)
    _signal(
        tuple(pid for pid in observed if process_is_alive(pid)), signal.SIGKILL
    )
    return True


def descendant_pids(root_pid: int) -> Tuple[int, ...]:
    """Snapshot descendants deepest-first, including children in new sessions."""
    result = _run_ps(["-A", "-o", "pid=,ppid="])
    if result is None:
        return ()
    children: Dict[int, list[int]] = {}
    for line in result.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            pid, parent_pid = (int(field) for field in fields)
        except ValueError:
            continue
        children.setdefault(parent_pid, []).append(pid)

    found: list[tuple[int, int]] = []
    pending = [(pid, 1) for pid in children.get(root_pid, ())]
    while pending:
        pid, depth = pending.pop()
        found.append((pid, depth))
        pending.extend((child, depth + 1) for child in children.get(pid, ()))
    found.sort(key=lambda item: item[1], reverse=True)
    return tuple(pid for pid, _depth in found)


def _process_argv(pid: int) -> Tuple[str, ...]:
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    try:
        if proc_cmdline.is_file():
            raw = proc_cmdline.read_bytes()
            return tuple(
                part.decode(errors="replace") for part in raw.split(b"\0") if part
            )
    except OSError:
        return ()

    command = _run_ps(["-ww", "-p", str(pid), "-o", "command="])
    if not command:
        return ()
    try:
        return tuple(shlex.split(command.strip()))
    except ValueError:
        return tuple(command.strip().split())


def _process_state(pid: int) -> Optional[str]:
    state = _run_ps(["-p", str(pid), "-o", "stat="])
    return state.strip() if state else None


def _run_ps(arguments: list[str]) -> Optional[str]:
    try:
        completed = subprocess.run(  # noqa: S603,S607 - fixed system utility argv
            ["ps", *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.stdout if completed.returncode == 0 else None


def _signal(process_ids: Iterable[int], sig: signal.Signals) -> None:
    for pid in process_ids:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            continue


__all__ = [
    "capture_run_owner",
    "descendant_pids",
    "process_has_command_token",
    "process_is_alive",
    "terminate_owned_process_tree",
]
