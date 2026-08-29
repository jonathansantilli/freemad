from __future__ import annotations

import os
import signal
import subprocess
from typing import Dict, List, Optional

from .cli_adapter import CLIAdapter


class OpenAICodexAgent(CLIAdapter):
    """OpenAI Codex adapter using CLIAdapter mechanics."""

    def _execute_cli_process(
        self,
        cmd: List[str],
        input_text: str,
        timeout_s: float,
        cwd: Optional[str],
        environment: Optional[Dict[str, str]] = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run Codex in its own process group so descendants cannot outlive a call."""
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            env=environment,
            start_new_session=os.name == "posix",
        )
        try:
            stdout, stderr = process.communicate(input=input_text, timeout=timeout_s)
        except BaseException:
            self._terminate_process_group(process)
            raise
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=process.returncode,
            stdout=stdout,
            stderr=stderr,
        )

    @staticmethod
    def _terminate_process_group(process: subprocess.Popen[str]) -> None:
        if os.name == "posix":
            descendant_pids = OpenAICodexAgent._descendant_pids(process.pid)
            OpenAICodexAgent._signal_processes(
                descendant_pids,
                signal.SIGTERM,
            )
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        else:  # pragma: no cover - exercised by Windows integration environments
            process.terminate()
        try:
            process.communicate(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        if os.name == "posix":
            OpenAICodexAgent._signal_processes(
                descendant_pids,
                signal.SIGKILL,
            )
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:  # pragma: no cover - exercised by Windows integration environments
            process.kill()
        try:
            process.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            # A missed, re-parented descendant may still hold a copied pipe descriptor.
            # Do not let that defeat the caller's timeout after the Codex parent is dead.
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
            process.wait(timeout=2.0)

    @staticmethod
    def _descendant_pids(root_pid: int) -> tuple[int, ...]:
        """Snapshot all POSIX descendants, including children in new sessions."""
        try:
            result = subprocess.run(  # noqa: S603,S607 - fixed system utility argv
                ["ps", "-A", "-o", "pid=,ppid="],
                capture_output=True,
                text=True,
                check=False,
                timeout=2.0,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ()

        children_by_parent: dict[int, list[int]] = {}
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) != 2:
                continue
            try:
                pid, parent_pid = (int(field) for field in fields)
            except ValueError:
                continue
            children_by_parent.setdefault(parent_pid, []).append(pid)

        descendants: list[int] = []
        pending = list(children_by_parent.get(root_pid, ()))
        while pending:
            pid = pending.pop()
            descendants.append(pid)
            pending.extend(children_by_parent.get(pid, ()))
        return tuple(reversed(descendants))

    @staticmethod
    def _signal_processes(process_ids: tuple[int, ...], sig: signal.Signals) -> None:
        for pid in process_ids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                continue
