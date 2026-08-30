from __future__ import annotations

import subprocess
import sys
import time
import uuid
import os
import signal
import sqlite3
from pathlib import Path

import yaml

from freemad.config import load_config
from freemad.cli import _evolve_main
from freemad.evolve.container import ContainerCleanupResult
from freemad.evolve.models import EvolveRunOwner, EvolveRunSnapshot
from freemad.evolve.process_control import (
    capture_run_owner,
    descendant_pids,
    process_is_alive,
)
from freemad.evolve.store import EvolveStore
from freemad.types import EvolveRunStatus
from tests.pkg_mad.evolve.test_cli import _write_config, _write_repo

CLI_ENTRYPOINT = (
    "import sys; from freemad.cli import main; raise SystemExit(main(sys.argv[1:]))"
)


def _wait_for(predicate: object, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if callable(predicate) and predicate():
            return True
        time.sleep(0.02)
    return bool(callable(predicate) and predicate())


def test_store_round_trips_and_conditionally_releases_run_owner(tmp_path: Path) -> None:
    store = EvolveStore(tmp_path / "evolve.db")
    owner = EvolveRunOwner(
        run_id="run-1",
        pid=123,
        owner_token="owner-token",
        command_token="command-token",
        acquired_at_ms=456,
    )

    assert store.claim_run_owner(owner)
    assert store.get_run_owner(owner.run_id) == owner
    assert not store.release_run_owner(owner.run_id, "different-token")
    assert store.get_run_owner(owner.run_id) == owner
    assert store.release_run_owner(owner.run_id, owner.owner_token)
    assert store.get_run_owner(owner.run_id) is None
    store.close()


def test_cli_stop_preempts_verified_owner_and_detached_descendant(
    tmp_path: Path, capsys
) -> None:
    repo = tmp_path / "repo"
    store_path = tmp_path / "state" / "evolve.db"
    config_path = tmp_path / "evolve.yaml"
    _write_repo(repo)
    _write_config(config_path, repo, store_path)

    run_id = "run-1"
    owner_token = str(uuid.uuid4())
    ready = tmp_path / "ready"
    escaped = tmp_path / "detached-descendant-survived"
    child_code = (
        "import pathlib,time; "
        "time.sleep(1.0); "
        f"pathlib.Path({str(escaped)!r}).write_text('escaped', encoding='utf-8')"
    )
    controller_code = (
        "import pathlib,subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "start_new_session=True, close_fds=True); "
        f"pathlib.Path({str(ready)!r}).write_text('ready', encoding='utf-8'); "
        "time.sleep(60)"
    )
    controller = subprocess.Popen(  # noqa: S603 - fixed test interpreter argv
        [sys.executable, "-c", controller_code, owner_token],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert _wait_for(ready.exists), "test controller did not start"
        owner = capture_run_owner(run_id, controller.pid, owner_token)
        store = EvolveStore(store_path)
        store.create_run(
            EvolveRunSnapshot(
                run_id=run_id,
                goal="stop safely",
                manifest_hash="deadbeef",
                status=EvolveRunStatus.RUNNING,
                seed_ref="HEAD",
                run_branch=f"evolve/{run_id}",
                repo_path=str(repo),
            )
        )
        assert store.claim_run_owner(owner)
        store.close()

        assert _evolve_main(["stop", run_id, "--config", str(config_path)]) == 0
        stopped = EvolveStore(store_path, read_only=True)
        try:
            snapshot = stopped.get_run(run_id)
            remaining_owner = stopped.get_run_owner(run_id)
        finally:
            stopped.close()

        assert snapshot is not None
        assert snapshot.status == EvolveRunStatus.STOPPED
        assert remaining_owner is None
        assert _wait_for(lambda: not process_is_alive(controller.pid), timeout_s=3.0)
        time.sleep(1.2)
        assert not escaped.exists(), "stop left a detached controller descendant alive"
    finally:
        if controller.poll() is None:
            controller.kill()
        controller.wait(timeout=5)


def test_cli_stop_refuses_to_signal_a_process_without_the_recorded_token(
    tmp_path: Path, capsys
) -> None:
    repo = tmp_path / "repo"
    store_path = tmp_path / "state" / "evolve.db"
    config_path = tmp_path / "evolve.yaml"
    _write_repo(repo)
    _write_config(config_path, repo, store_path)

    run_id = "run-1"
    actual_token = str(uuid.uuid4())
    process = subprocess.Popen(  # noqa: S603 - fixed test interpreter argv
        [sys.executable, "-c", "import time; time.sleep(60)", actual_token],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        owner = capture_run_owner(run_id, process.pid, "not-the-command-token")
        store = EvolveStore(store_path)
        store.create_run(
            EvolveRunSnapshot(
                run_id=run_id,
                goal="do not kill strangers",
                manifest_hash="deadbeef",
                status=EvolveRunStatus.RUNNING,
                seed_ref="HEAD",
                run_branch=f"evolve/{run_id}",
                repo_path=str(repo),
            )
        )
        assert store.claim_run_owner(owner)
        store.close()

        assert _evolve_main(["stop", run_id, "--config", str(config_path)]) == 0
        assert process.poll() is None, "stop signaled a process it could not authenticate"
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def test_stop_cleans_exactly_run_labelled_container_resources(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    store_path = tmp_path / "state" / "evolve.db"
    config_path = tmp_path / "evolve.yaml"
    _write_repo(repo)
    _write_config(config_path, repo, store_path)
    store = EvolveStore(store_path)
    store.create_run(
        EvolveRunSnapshot(
            run_id="run-1",
            goal="clean owned resources",
            manifest_hash="deadbeef",
            status=EvolveRunStatus.RUNNING,
            seed_ref="HEAD",
            run_branch="evolve/run-1",
            repo_path=str(repo),
        )
    )
    store.close()
    calls: list[tuple[str, str]] = []

    def fake_cleanup(runtime: str, run_id: str) -> ContainerCleanupResult:
        calls.append((runtime, run_id))
        return ContainerCleanupResult(runtime=runtime, run_id=run_id)

    monkeypatch.setattr(
        "freemad.evolve.orchestrator.cleanup_owned_containers", fake_cleanup
    )
    from freemad.evolve.orchestrator import EvolveOrchestrator

    orch = EvolveOrchestrator(load_config(path=config_path))
    try:
        orch.stop("run-1")
    finally:
        orch.close()

    assert calls == [("docker", "run-1")]


def test_start_registers_a_controller_that_preempts_parallel_agents_end_to_end(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).resolve().parents[3]
    repo = tmp_path / "repo"
    store_path = tmp_path / "state" / "evolve.db"
    config_path = tmp_path / "evolve.yaml"
    _write_repo(repo)
    worker_commands: list[str] = []
    process_pid_paths: list[Path] = []
    for agent_id in ("worker-a", "worker-b"):
        process_pid_path = tmp_path / f"{agent_id}.pid"
        descendant_pid_path = tmp_path / f"{agent_id}-descendant.pid"
        process_pid_paths.extend((process_pid_path, descendant_pid_path))
        descendant_code = (
            "import os,pathlib,time; "
            f"pathlib.Path({str(descendant_pid_path)!r}).write_text(str(os.getpid()), "
            "encoding='utf-8'); "
            "time.sleep(60)"
        )
        worker = repo / f"blocking_{agent_id}.py"
        worker.write_text(
            "import os,pathlib,subprocess,sys,time\n"
            "sys.stdin.read()\n"
            f"pathlib.Path({str(process_pid_path)!r}).write_text(str(os.getpid()), "
            "encoding='utf-8')\n"
            "subprocess.Popen(\n"
            f"    [sys.executable, '-c', {descendant_code!r}],\n"
            "    start_new_session=True, close_fds=True,\n"
            ")\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        worker_commands.append(f"{sys.executable} {worker}")
    subprocess.run(  # noqa: S603 - fixed git test setup argv
        ["git", "add", "blocking_worker-a.py", "blocking_worker-b.py"],
        cwd=repo,
        check=True,
    )
    subprocess.run(  # noqa: S603 - fixed git test setup argv
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "add blocking worker",
        ],
        cwd=repo,
        check=True,
    )
    config_path.write_text(
        yaml.safe_dump(
            {
                "agents": [
                    {
                        "id": "worker-a",
                        "type": "openai_codex",
                        "cli_command": worker_commands[0],
                        "timeout": 60,
                    },
                    {
                        "id": "worker-b",
                        "type": "openai_codex",
                        "cli_command": worker_commands[1],
                        "timeout": 60,
                    },
                ],
                "security": {
                    "cli_allowed_commands": [sys.executable],
                    "cli_timeout_ms": 60000,
                },
                    "budget": {
                        "max_agent_time_sec": 60,
                        "max_concurrent_agents": 2,
                    },
                "evolve": {
                    "repo_path": str(repo),
                    "store_path": str(store_path),
                        "variation": {
                            "kind": "debate",
                            "debate_agent_ids": ["worker-a", "worker-b"],
                            "debate_rounds": 1,
                    },
                    "judge": {
                        "stages": [
                            {
                                "name": "tests",
                                "command": f"{sys.executable} -m pytest tests -q",
                                "timeout_sec": 30,
                            },
                            {
                                "name": "bench",
                                "command": f"{sys.executable} bench.py",
                                "timeout_sec": 30,
                                "parse": "json_stdout",
                                "provides": ["ops_per_sec"],
                            },
                        ],
                        "gate": [
                            {"component": "ops_per_sec", "op": ">", "value": 0}
                        ],
                        "comparator": [
                            {
                                "component": "ops_per_sec",
                                "direction": "maximize",
                                "epsilon": 1.0,
                            }
                        ],
                        "protected_paths": ["bench.py", "tests/"],
                    },
                    "stop": {
                        "max_iterations": 2,
                        "max_wall_clock_minutes": 10,
                        "target": [
                            {
                                "component": "ops_per_sec",
                                "op": ">=",
                                "value": 10**12,
                            }
                        ],
                    },
                    "worker_budget": {"max_minutes": 1},
                },
            }
        ),
        encoding="utf-8",
    )

    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(project_root) + os.pathsep + environment.get(
        "PYTHONPATH", ""
    )
    stdout_path = tmp_path / "start.stdout"
    stderr_path = tmp_path / "start.stderr"
    with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
        start = subprocess.Popen(  # noqa: S603 - fixed test interpreter argv
            [
                sys.executable,
                "-c",
                CLI_ENTRYPOINT,
                "evolve",
                "start",
                "--config",
                str(config_path),
                "stop integration",
            ],
            cwd=repo,
            env=environment,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        try:
            assert _wait_for(store_path.exists, timeout_s=10.0)

            def live_owner() -> EvolveRunOwner | None:
                try:
                    store = EvolveStore(store_path, read_only=True)
                    try:
                        runs = store.list_runs()
                        return store.get_run_owner(runs[0].run_id) if runs else None
                    finally:
                        store.close()
                except sqlite3.OperationalError:
                    # The SQLite file becomes visible just before schema creation commits.
                    return None

            assert _wait_for(lambda: live_owner() is not None, timeout_s=30.0), (
                stderr_path.read_text(encoding="utf-8")
            )
            for pid_path in process_pid_paths:
                assert _wait_for(pid_path.exists, timeout_s=30.0), (
                    stderr_path.read_text(encoding="utf-8")
                )
            agent_process_ids = tuple(
                int(path.read_text(encoding="utf-8")) for path in process_pid_paths
            )
            owner = live_owner()
            assert owner is not None

            stopped = subprocess.run(  # noqa: S603 - fixed test interpreter argv
                [
                    sys.executable,
                    "-c",
                    CLI_ENTRYPOINT,
                    "evolve",
                    "stop",
                    owner.run_id,
                    "--config",
                    str(config_path),
                ],
                cwd=repo,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert stopped.returncode == 0, stopped.stderr
            assert _wait_for(lambda: start.poll() is not None, timeout_s=5.0)
            for pid in agent_process_ids:
                assert _wait_for(
                    lambda pid=pid: not process_is_alive(pid), timeout_s=3.0
                ), f"stop left parallel agent process {pid} alive"
            run_worktrees = repo / ".freemad" / "evolve" / "worktrees" / owner.run_id
            registered = subprocess.run(  # noqa: S603,S607 - fixed git inspection
                ["git", "worktree", "list", "--porcelain"],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            assert not run_worktrees.exists(), "stop left an iteration worktree behind"
            assert str(run_worktrees) not in registered
        finally:
            if start.poll() is None:
                for pid in descendant_pids(start.pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                start.kill()
            start.wait(timeout=5)
