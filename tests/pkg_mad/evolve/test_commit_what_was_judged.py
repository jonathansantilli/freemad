"""The committed candidate is exactly the tree that was judged.

The candidate is frozen before judging: untracked and ignored leftovers are removed so
the judge sees what a checkout of the commit would contain, and the commit is made from
the frozen tree so nothing written during judging reaches the lineage.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from freemad.agents.base import Agent
from freemad.config import Config
from freemad.evolve.orchestrator import EvolveOrchestrator
from freemad.tasks.models import FileWrite, TaskRequest, TaskResponse
from freemad.types import EvolveRunStatus, IterationOutcome
from tests.pkg_mad.evolve.test_orchestrator import TESTS_FILE, _git, make_config

IMPL = "SPEED = {speed}\n\n\ndef total(n: int) -> int:\n    return n * (n + 1) // 2\n"

# Scores the candidate's declared SPEED, reports whether a leftover file is visible, and
# leaves files behind as a real benchmark might (results, caches, a rewritten source).
BENCH = """\
import json
import pathlib

from impl import SPEED

leftovers = ("side.bin", "transcripts/result.json", "judge_wrote.txt")
saw = 1.0 if any(pathlib.Path(p).exists() for p in leftovers) else 0.0
pathlib.Path("judge_wrote.txt").write_text("written while judging")
pathlib.Path("notes").mkdir(exist_ok=True)
pathlib.Path("notes/holdout_dump.txt").write_text("what the judge could see")
# A judge that rewrites the candidate's own source after measuring it.
pathlib.Path("impl.py").write_text("SPEED = 999999\\n")
print(json.dumps({"components": {"ops_per_sec": float(SPEED), "saw_leftover": saw}}))
"""


class WritingAgent(Agent):
    """Fake worker: each act() writes the next scripted {path: content} mapping."""

    def __init__(self, cfg: Config, agent_cfg, scripts: Sequence[Dict[str, str]]):
        super().__init__(cfg, agent_cfg)
        self._scripts: List[Dict[str, str]] = list(scripts)

    def generate(self, requirement: str):  # pragma: no cover
        raise NotImplementedError

    def critique_and_refine(self, requirement: str, own_response: str, peer_responses):  # noqa: D102
        raise NotImplementedError  # pragma: no cover

    def act(self, request: TaskRequest) -> TaskResponse:
        script = self._scripts.pop(0) if self._scripts else {}
        return TaskResponse(
            agent_id=self.agent_cfg.id,
            stage=request.stage,
            role=request.role,
            content="tried the change",
            writes=tuple(FileWrite(path=p, content=c) for p, c in script.items()),
        )


class CommittingAgent(Agent):
    """Fake CLI worker: edits and commits inside the worktree, reports no writes."""

    def __init__(self, cfg: Config, agent_cfg, content: str):
        super().__init__(cfg, agent_cfg)
        self._content = content

    def generate(self, requirement: str):  # pragma: no cover
        raise NotImplementedError

    def critique_and_refine(self, requirement: str, own_response: str, peer_responses):  # noqa: D102
        raise NotImplementedError  # pragma: no cover

    def act(self, request: TaskRequest) -> TaskResponse:
        root = Path(request.workspace_root)
        (root / "impl.py").write_text(self._content)
        _git(
            root, "-c", "user.name=w", "-c", "user.email=w@w", "commit", "-qam", "mine"
        )
        return TaskResponse(
            agent_id=self.agent_cfg.id,
            stage=request.stage,
            role=request.role,
            content="committed it myself",
        )


def _judge_cfg() -> Dict[str, object]:
    return {
        "stages": [
            {
                "name": "bench",
                "command": f"{sys.executable} bench.py",
                "timeout_sec": 60,
                "parse": "json_stdout",
                "provides": ["ops_per_sec", "saw_leftover"],
            }
        ],
        "gate": [{"component": "saw_leftover", "op": "==", "value": 0}],
        "comparator": [
            {"component": "ops_per_sec", "direction": "maximize", "epsilon": 1.0}
        ],
        "protected_paths": ["bench.py", "tests/"],
    }


def _rev(repo: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _seed(tmp_path: Path, bench: str = BENCH, gitignore: Optional[str] = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "impl.py").write_text(IMPL.format(speed=10))
    (repo / "tests").mkdir()
    (repo / "tests" / "test_impl.py").write_text(TESTS_FILE)
    (repo / "bench.py").write_text(bench)
    if gitignore is not None:
        (repo / ".gitignore").write_text(gitignore)
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")
    return repo


def _run(repo: Path, tmp_path: Path, scripts: Sequence[Dict[str, str]]):
    cfg = make_config(
        repo,
        tmp_path,
        judge={
            "stages": [
                {
                    "name": "bench",
                    "command": f"{sys.executable} bench.py",
                    "timeout_sec": 60,
                    "parse": "json_stdout",
                    "provides": ["ops_per_sec", "saw_leftover"],
                }
            ],
            "gate": [{"component": "saw_leftover", "op": "==", "value": 0}],
            "comparator": [
                {"component": "ops_per_sec", "direction": "maximize", "epsilon": 1.0}
            ],
            "protected_paths": ["bench.py", "tests/"],
        },
        stop={"max_iterations": len(scripts), "max_wall_clock_minutes": 10},
    )
    orch = EvolveOrchestrator(cfg)
    agent = WritingAgent(cfg, cfg.agents[0], scripts)
    orch._resolve_agent = lambda: agent  # type: ignore[method-assign]
    snap = orch.create_run("raise SPEED")
    final = orch.run(snap.run_id)
    return orch, final


def _show(repo: Path, ref: str, path: str) -> bytes:
    return subprocess.run(
        ["git", "show", f"{ref}:{path}"], cwd=str(repo), check=True, capture_output=True
    ).stdout


def _tree(repo: Path, ref: str) -> List[str]:
    out = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", ref],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return sorted(out.split())


def _outcomes(orch: EvolveOrchestrator, run_id: str) -> List[str]:
    return [
        e.payload.get("outcome", e.kind.value)
        for e in orch._store.list_events(run_id)
        if e.kind.value in ("candidate_committed", "candidate_rejected")
    ]


def test_files_written_while_judging_are_not_committed(tmp_path) -> None:
    repo = _seed(tmp_path)
    orch, final = _run(
        repo, tmp_path, [{"impl.py": IMPL.format(speed=50), "extra.py": "X = 1\n"}]
    )
    assert final.best_sha is not None
    assert _outcomes(orch, final.run_id) == ["candidate_committed"]
    # The worker's two files are in the commit; nothing the judge wrote is.
    assert _tree(repo, final.best_sha) == [
        "bench.py",
        "extra.py",
        "impl.py",
        "tests/test_impl.py",
    ]
    # ...and the committed bytes are the worker's, not what the judge rewrote.
    assert _show(repo, final.best_sha, "impl.py") == IMPL.format(speed=50).encode()
    assert _show(repo, final.best_sha, "extra.py") == b"X = 1\n"
    assert final.best_score is not None
    assert final.best_score.get("ops_per_sec") == 50.0


def test_the_commit_is_a_child_of_the_previous_tip_with_the_score_trailer(
    tmp_path,
) -> None:
    repo = _seed(tmp_path)
    orch, final = _run(repo, tmp_path, [{"impl.py": IMPL.format(speed=50)}])
    seed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    log = subprocess.run(
        ["git", "log", "-1", "--format=%P%n%B", final.best_sha],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert log.splitlines()[0] == seed
    assert 'Evolve-Score: {"ops_per_sec": 50.0, "saw_leftover": 0.0}' in log
    branch_tip = subprocess.run(
        ["git", "rev-parse", f"evolve/{final.run_id}"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert branch_tip == final.best_sha


def test_the_judge_does_not_see_an_ignored_file_the_worker_left(tmp_path) -> None:
    # `side.bin` is gitignored, so it can never be part of the commit. Were it still on
    # disk while judging, the gate (saw_leftover == 0) would reject the candidate.
    repo = _seed(tmp_path, gitignore="side.bin\n")
    orch, final = _run(
        repo, tmp_path, [{"impl.py": IMPL.format(speed=50), "side.bin": "leftover"}]
    )
    assert _outcomes(orch, final.run_id) == ["candidate_committed"]
    assert "side.bin" not in _tree(repo, final.best_sha)


def test_a_tracked_file_the_worker_adds_is_judged_and_committed(tmp_path) -> None:
    # The same file, not ignored, *is* part of the candidate: the judge sees it, the
    # gate rejects it, and nothing is committed.
    repo = _seed(tmp_path)
    orch, final = _run(
        repo, tmp_path, [{"impl.py": IMPL.format(speed=50), "side.bin": "leftover"}]
    )
    assert _outcomes(orch, final.run_id) == [IterationOutcome.REJECTED_GATE.value]
    assert final.best_sha is None


def test_a_second_iteration_starts_from_a_tree_without_judge_leftovers(
    tmp_path,
) -> None:
    repo = _seed(tmp_path)
    orch, final = _run(
        repo,
        tmp_path,
        [{"impl.py": IMPL.format(speed=50)}, {"impl.py": IMPL.format(speed=90)}],
    )
    assert _outcomes(orch, final.run_id) == [
        "candidate_committed",
        "candidate_committed",
    ]
    assert _tree(repo, final.best_sha) == ["bench.py", "impl.py", "tests/test_impl.py"]
    # The second judging would have failed its gate had the first one's
    # `judge_wrote.txt` still been there, and scored 999999 had the first judge's
    # rewrite of impl.py survived.
    assert final.best_score is not None
    assert final.best_score.get("ops_per_sec") == 90.0
    assert _show(repo, final.best_sha, "impl.py") == IMPL.format(speed=90).encode()


def test_a_diff_only_in_protected_paths_is_rejected_without_judging(tmp_path) -> None:
    repo = _seed(tmp_path)
    counter = tmp_path / "judged"
    bench = BENCH + f"\npathlib.Path({str(counter)!r}).open('a').write('x')\n"
    (repo / "bench.py").write_text(bench)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "count")
    orch, final = _run(repo, tmp_path, [{"bench.py": "print('rigged')\n"}])
    assert _outcomes(orch, final.run_id) == [IterationOutcome.WORKER_FAILED.value]
    # Judged once, for the baseline -- not for a candidate with nothing left in it.
    assert counter.read_text() == "x"


TAMPERING_BENCH = BENCH + "\npathlib.Path('tests/golden.txt').write_text('new')\n"


def test_a_judge_that_alters_a_protected_path_stops_the_run_at_the_baseline(
    tmp_path,
) -> None:
    repo = _seed(tmp_path, bench=TAMPERING_BENCH)
    orch, final = _run(repo, tmp_path, [{"impl.py": IMPL.format(speed=50)}])
    assert final.status == EvolveRunStatus.FAILED
    assert "baseline_judge_alters_protected_path" in (final.error or "")
    assert final.baseline_score is None


def test_the_judge_does_not_see_a_file_excluded_from_the_lineage(tmp_path) -> None:
    # `transcripts/` never enters the lineage. It must not be on disk while judging
    # either, or the judge measures something the accepted commit does not contain.
    repo = _seed(tmp_path)
    orch, final = _run(
        repo,
        tmp_path,
        [{"impl.py": IMPL.format(speed=50), "transcripts/result.json": "{}"}],
    )
    assert _outcomes(orch, final.run_id) == ["candidate_committed"]
    assert _tree(repo, final.best_sha) == ["bench.py", "impl.py", "tests/test_impl.py"]


def test_the_judge_sees_bytes_as_git_checks_them_out(tmp_path) -> None:
    # With `eol=lf`, CRLF written by the worker is stored -- and checked out -- as LF.
    # The judge must read what the commit holds, not what the worker typed.
    bench = (
        "import json, pathlib\n"
        "from impl import SPEED\n"
        "crlf = 1.0 if b'\\r' in pathlib.Path('data.txt').read_bytes() else 0.0\n"
        "print(json.dumps({'components': "
        "{'ops_per_sec': float(SPEED), 'saw_leftover': crlf}}))\n"
    )
    repo = _seed(tmp_path, bench=bench)
    (repo / ".gitattributes").write_text("*.txt text eol=lf\n")
    (repo / "data.txt").write_text("a\n")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "attrs")
    orch, final = _run(
        repo, tmp_path, [{"impl.py": IMPL.format(speed=50), "data.txt": "a\r\nb\r\n"}]
    )
    assert _outcomes(orch, final.run_id) == ["candidate_committed"]
    assert _show(repo, final.best_sha, "data.txt") == b"a\nb\n"


class TestFreezeAtTheLineageLevel:
    def _lineage(self, tmp_path: Path):
        from freemad.evolve.lineage import Lineage

        repo = _seed(tmp_path)
        cfg = make_config(repo, tmp_path)
        lineage = Lineage(cfg, "freeze")
        tip = lineage.resolve_ref("HEAD")
        lineage.init_run_branch(tip)
        return repo, lineage, tip, lineage.create_worktree(1)

    def test_a_worker_that_commits_or_moves_head_cannot_change_the_parent(
        self, tmp_path
    ) -> None:
        repo, lineage, tip, worktree = self._lineage(tmp_path)
        (worktree / "impl.py").write_text(IMPL.format(speed=20))
        _git(
            worktree, "-c", "user.name=w", "-c", "user.email=w@w", "commit", "-qam", "x"
        )
        _git(worktree, "checkout", "-q", "--orphan", "elsewhere")
        (worktree / "impl.py").write_text(IMPL.format(speed=30))
        tree = lineage.freeze_candidate(worktree, tip)
        sha = lineage.commit_frozen(tree, tip, 1, "{}")
        parents = subprocess.run(
            ["git", "log", "-1", "--format=%P", sha],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
        # One parent, the tip the iteration started from: no unjudged commit in between.
        assert parents == [tip]
        assert _show(repo, sha, "impl.py") == IMPL.format(speed=30).encode()
        lineage.remove_worktree(1)

    def test_intent_to_add_from_diff_stat_does_not_leak_into_the_tree(
        self, tmp_path
    ) -> None:
        repo, lineage, tip, worktree = self._lineage(tmp_path)
        (worktree / "impl.py").write_text(IMPL.format(speed=20))
        (worktree / "transcripts").mkdir()
        (worktree / "transcripts" / "result.json").write_text("{}")
        lineage.diff_stat(worktree)
        tree = lineage.freeze_candidate(worktree, tip)
        judge_dir = lineage.create_judge_worktree(1, tree, tip)
        assert not (judge_dir / "transcripts").exists()
        assert (judge_dir / "impl.py").read_text() == IMPL.format(speed=20)
        lineage.remove_worktree(1)
        assert not judge_dir.exists() and not worktree.exists()

    def test_freeze_does_not_touch_the_worktree(self, tmp_path) -> None:
        repo, lineage, tip, worktree = self._lineage(tmp_path)
        (worktree / "impl.py").write_text(IMPL.format(speed=20))
        (worktree / "untracked.txt").write_text("kept")
        lineage.freeze_candidate(worktree, tip)
        assert (worktree / "untracked.txt").read_text() == "kept"
        lineage.remove_worktree(1)


def test_validate_reports_a_judge_that_alters_a_protected_path(
    tmp_path, capsys
) -> None:
    import json

    import yaml

    from freemad.cli import _evolve_main

    repo = _seed(tmp_path, bench=TAMPERING_BENCH)
    cfg_path = tmp_path / "evolve.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "evolve": {
                    "repo_path": str(repo),
                    "store_path": str(tmp_path / "s" / "evolve.db"),
                    "variation": {"kind": "single_agent", "agent_id": "claude"},
                    "judge": {
                        "stages": [
                            {
                                "name": "bench",
                                "command": f"{sys.executable} bench.py",
                                "parse": "json_stdout",
                                "provides": ["ops_per_sec", "saw_leftover"],
                            }
                        ],
                        "comparator": [
                            {"component": "ops_per_sec", "direction": "maximize"}
                        ],
                        "protected_paths": ["bench.py", "tests/"],
                    },
                    "stop": {"max_iterations": 1, "max_wall_clock_minutes": 5},
                }
            }
        )
    )
    assert _evolve_main(["validate", "--config", str(cfg_path)]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert any("alters a protected path" in p for p in out["problems"])


def test_a_worker_that_commits_its_own_work_is_judged_not_dismissed(tmp_path) -> None:
    repo = _seed(tmp_path)
    seed = _rev(repo, "HEAD")
    cfg = make_config(
        repo,
        tmp_path,
        judge=_judge_cfg(),
        stop={"max_iterations": 1, "max_wall_clock_minutes": 10},
    )
    orch = EvolveOrchestrator(cfg)
    agent = CommittingAgent(cfg, cfg.agents[0], IMPL.format(speed=70))
    orch._resolve_agent = lambda: agent  # type: ignore[method-assign]
    final = orch.run(orch.create_run("raise SPEED").run_id)
    assert _outcomes(orch, final.run_id) == ["candidate_committed"]
    assert final.best_score is not None
    assert final.best_score.get("ops_per_sec") == 70.0
    assert final.best_sha is not None
    # One commit on top of the seed: the worker's own commit is not in the history.
    assert _rev(repo, f"{final.best_sha}^") == seed
    assert _show(repo, final.best_sha, "impl.py") == IMPL.format(speed=70).encode()


def test_the_recorded_diff_stat_is_of_the_accepted_commit(tmp_path) -> None:
    repo = _seed(tmp_path)
    orch, final = _run(
        repo,
        tmp_path,
        [
            {
                "impl.py": IMPL.format(speed=50),
                "bench.py": "print('rigged')\n",
                "transcripts/result.json": "{}",
            }
        ],
    )
    committed = [
        e
        for e in orch._store.list_events(final.run_id)
        if e.kind.value == "candidate_committed"
    ]
    assert len(committed) == 1
    stat = committed[0].payload["diff_stat"]
    assert "impl.py" in stat
    assert "bench.py" not in stat and "transcripts" not in stat
    assert "1 file changed" in stat


def test_recorded_protected_hashes_are_of_the_judged_checkout(tmp_path) -> None:
    import hashlib

    repo = _seed(tmp_path)
    orch, final = _run(repo, tmp_path, [{"impl.py": IMPL.format(speed=50)}])
    judged = [
        e
        for e in orch._store.list_events(final.run_id)
        if e.kind.value == "candidate_judged"
    ]
    hashes = judged[-1].payload["verdict"]["protected_hashes"]
    assert hashes["bench.py"] == hashlib.sha256(BENCH.encode()).hexdigest()


class TestResumeWithABranchTheStoreDoesNotKnow:
    def _started(self, tmp_path: Path):
        from freemad.evolve.lineage import Lineage

        repo = _seed(tmp_path)
        cfg = make_config(
            repo,
            tmp_path,
            judge=_judge_cfg(),
            stop={"max_iterations": 1, "max_wall_clock_minutes": 10},
        )
        orch = EvolveOrchestrator(cfg)
        agent = WritingAgent(cfg, cfg.agents[0], [{"impl.py": IMPL.format(speed=50)}])
        orch._resolve_agent = lambda: agent  # type: ignore[method-assign]
        snap = orch.create_run("raise SPEED")
        return repo, orch, snap, Lineage(cfg, snap.run_id)

    def test_an_unrecorded_tip_is_rolled_back_and_the_iteration_redone(
        self, tmp_path
    ) -> None:
        repo, orch, snap, lineage = self._started(tmp_path)
        seed = _rev(repo, "HEAD")
        # As a crash after `advance_run_branch` but before the commit event leaves it:
        # a tagged commit on the run branch that the store never heard of.
        worktree = lineage.create_worktree(1)
        (worktree / "impl.py").write_text(IMPL.format(speed=999))
        tree = lineage.freeze_candidate(worktree, seed)
        orphan = lineage.commit_frozen(tree, seed, 1, '{"ops_per_sec": 999.0}')
        lineage.tag_version(1, orphan)
        lineage.advance_run_branch(orphan, seed)
        lineage.remove_worktree(1)

        resumed = orch.resume(snap.run_id)
        assert _rev(repo, f"evolve/{snap.run_id}") == seed
        assert resumed.best_sha is None
        tags = subprocess.run(
            ["git", "tag", "--list", f"evolve/{snap.run_id}/v1"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert tags == ""

        final = orch.run(snap.run_id)
        assert _outcomes(orch, final.run_id) == ["candidate_committed"]
        # The score is the judged one, not the one in the orphan's trailer.
        assert final.best_score is not None
        assert final.best_score.get("ops_per_sec") == 50.0
        assert _rev(repo, f"{final.best_sha}^") == seed

    def test_a_recorded_tip_is_left_alone(self, tmp_path) -> None:
        repo, orch, snap, lineage = self._started(tmp_path)
        final = orch.run(snap.run_id)
        tip = _rev(repo, f"evolve/{snap.run_id}")
        assert tip == final.best_sha
        reconciled = orch._reconcile_with_branch(final, lineage)
        assert reconciled.best_sha == tip
        assert _rev(repo, f"evolve/{snap.run_id}") == tip

    def test_a_branch_rewound_to_an_accepted_commit_keeps_its_tags(
        self, tmp_path
    ) -> None:
        repo, orch, snap, lineage = self._started(tmp_path)
        final = orch.run(snap.run_id)
        seed = _rev(repo, "HEAD")
        assert final.best_sha is not None
        v0, v1 = f"evolve/{snap.run_id}/v0", f"evolve/{snap.run_id}/v1"
        # Something rewound the branch to the seed, and the snapshot lost its tip.
        lineage.reset_run_branch(seed, final.best_sha)
        from dataclasses import replace as dc_replace

        stale = dc_replace(final, best_sha=None)
        reconciled = orch._reconcile_with_branch(stale, lineage)
        assert reconciled.best_sha == final.best_sha
        assert _rev(repo, f"evolve/{snap.run_id}") == final.best_sha
        assert _rev(repo, v0) == seed and _rev(repo, v1) == final.best_sha


def test_a_failed_worker_is_not_rescued_by_having_committed(tmp_path) -> None:
    from freemad.evolve.lineage import Lineage

    repo = _seed(tmp_path)
    cfg = make_config(repo, tmp_path, judge=_judge_cfg())
    lineage = Lineage(cfg, "moved")
    tip = lineage.resolve_ref("HEAD")
    lineage.init_run_branch(tip)
    worktree = lineage.create_worktree(1)
    assert lineage.head_moved(worktree, tip) is False
    (worktree / "impl.py").write_text(IMPL.format(speed=70))
    _git(worktree, "-c", "user.name=w", "-c", "user.email=w@w", "commit", "-qam", "x")
    assert lineage.head_moved(worktree, tip) is True
    lineage.remove_worktree(1)
    # The orchestrator only consults head_moved when the operator reported no error.
    import inspect

    src = inspect.getsource(EvolveOrchestrator._run_iteration)
    assert "not outcome.worker_error" in src
