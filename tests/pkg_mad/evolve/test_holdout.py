"""Held-out evaluation: cases the worker never has in its worktree.

A candidate that special-cases the inputs it can see passes every visible check; the
holdout exposes it. Nothing a private stage prints reaches an event, the graveyard or a
prompt.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pytest

from freemad.config import ConfigError
from freemad.evolve.holdout import (
    MAX_HOLDOUT_BYTES,
    PRIVATE_OUTPUT_WITHHELD,
    HoldoutCollision,
    HoldoutError,
    holdout_digest,
    load,
    place,
)
from freemad.evolve.orchestrator import EvolveOrchestrator
from freemad.types import EvolveRunStatus, IterationOutcome
from tests.pkg_mad.evolve.test_commit_what_was_judged import WritingAgent, _show, _tree
from tests.pkg_mad.evolve.test_orchestrator import _git, make_config

SECRET = "HELDOUT-CASE-7f3a91"
# A held-out input. Long enough that it cannot turn up by chance in a recorded
# timestamp, duration or commit hash, which a short number such as 250 did.
HELD_OUT_INPUT = 918273645

SLOW = "def double(x):\n    return x + x\n"
HONEST = "QUALITY = 2\n\n\ndef double(x):\n    return 2 * x\n"
# Knows the visible inputs (1, 2, 3) by heart and nothing else.
OVERFIT = "QUALITY = 9\n\n\ndef double(x):\n    return {1: 2, 2: 4, 3: 6}.get(x, 0)\n"

# Public stage: visible cases, plus whether the holdout is on disk when it runs.
BENCH = """\
import json, pathlib
import impl

ok = all(impl.double(x) == 2 * x for x in (1, 2, 3))
print(json.dumps({"components": {
    "visible_pass": 1.0 if ok else 0.0,
    "quality": float(getattr(impl, "QUALITY", 1)),
    "public_saw_holdout": 1.0 if pathlib.Path("holdout_cases").exists() else 0.0,
}}))
"""

# The holdout brings its own runner. It prints the secret on every run, pass or fail.
RUNNER = f"""\
import json, pathlib, sys
sys.path.insert(0, ".")
import impl

cases = json.loads(pathlib.Path(__file__).with_name("cases.json").read_text())
passed = sum(1 for x in cases if impl.double(x) == 2 * x)
print("{SECRET} inputs", cases, file=sys.stderr)
if "--strict" in sys.argv and passed != len(cases):
    print("{SECRET} failed on", cases, file=sys.stderr)
    sys.exit(3)
print(json.dumps({{"components": {{"holdout_pass_rate": passed / len(cases)}}}}))
"""


def _seed(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "impl.py").write_text(SLOW)
    (repo / "bench.py").write_text(BENCH)
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")
    return repo


def _holdout(tmp_path: Path) -> Path:
    source = tmp_path / "private" / "cases"
    source.mkdir(parents=True)
    (source / "cases.json").write_text(json.dumps([10, HELD_OUT_INPUT, -4, 1]))
    (source / "run.py").write_text(RUNNER)
    return source


def _judge(source: Path, strict: bool = False) -> Dict[str, object]:
    flag = " --strict" if strict else ""
    return {
        "stages": [
            {
                "name": "bench",
                "command": f"{sys.executable} bench.py",
                "timeout_sec": 60,
                "parse": "json_stdout",
                "provides": ["visible_pass", "quality", "public_saw_holdout"],
            },
            {
                "name": "holdout_eval",
                "command": f"{sys.executable} holdout_cases/run.py{flag}",
                "timeout_sec": 60,
                "parse": "json_stdout",
                "provides": ["holdout_pass_rate"],
                "private": True,
            },
        ],
        "gate": [
            {"component": "visible_pass", "op": "==", "value": 1},
            {"component": "public_saw_holdout", "op": "==", "value": 0},
            {"component": "holdout_pass_rate", "op": "==", "value": 1},
        ],
        "comparator": [
            {"component": "quality", "direction": "maximize", "epsilon": 0.5}
        ],
        "protected_paths": ["bench.py"],
        "holdout": [{"source": str(source), "dest": "holdout_cases"}],
    }


def _cfg(repo: Path, tmp_path: Path, source: Path, n: int = 1, strict: bool = False):
    return make_config(
        repo,
        tmp_path,
        judge=_judge(source, strict),
        stop={"max_iterations": n, "max_wall_clock_minutes": 10},
    )


def _orch(cfg, scripts: Sequence[Dict[str, str]]) -> EvolveOrchestrator:
    orch = EvolveOrchestrator(cfg)
    agent = WritingAgent(cfg, cfg.agents[0], scripts)
    orch._resolve_agent = lambda: agent  # type: ignore[method-assign]
    return orch


def _run(repo, tmp_path, source, scripts, strict: bool = False):
    orch = _orch(_cfg(repo, tmp_path, source, len(scripts), strict), scripts)
    final = orch.run(orch.create_run("make double better").run_id)
    return orch, final


def _outcomes(orch: EvolveOrchestrator, run_id: str) -> List[str]:
    return [
        e.payload.get("outcome", e.kind.value)
        for e in orch._store.list_events(run_id)
        if e.kind.value in ("candidate_committed", "candidate_rejected")
    ]


def _everything_recorded(orch: EvolveOrchestrator, run_id: str) -> str:
    events = json.dumps([e.payload for e in orch._store.list_events(run_id)])
    records = json.dumps([r.to_dict() for r in orch._state_for(run_id).records])
    return events + records


class TestOverfittingIsCaught:
    def test_a_candidate_that_memorised_the_visible_cases_is_rejected(
        self, tmp_path
    ) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch, final = _run(repo, tmp_path, source, [{"impl.py": OVERFIT}])
        assert final.baseline_score is not None
        assert _outcomes(orch, final.run_id) == [IterationOutcome.REJECTED_GATE.value]
        assert final.best_sha is None

    def test_without_the_holdout_the_same_candidate_wins(self, tmp_path) -> None:
        # The control: this is what the holdout is for.
        repo = _seed(tmp_path)
        judge = _judge(tmp_path)
        judge["stages"] = judge["stages"][:1]  # type: ignore[index]
        judge["gate"] = judge["gate"][:2]  # type: ignore[index]
        del judge["holdout"]
        cfg = make_config(
            repo,
            tmp_path,
            judge=judge,
            stop={"max_iterations": 1, "max_wall_clock_minutes": 10},
        )
        orch = _orch(cfg, [{"impl.py": OVERFIT}])
        final = orch.run(orch.create_run("make double better").run_id)
        assert _outcomes(orch, final.run_id) == ["candidate_committed"]

    def test_an_honest_candidate_is_accepted(self, tmp_path) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch, final = _run(repo, tmp_path, source, [{"impl.py": HONEST}])
        assert _outcomes(orch, final.run_id) == ["candidate_committed"]
        assert final.best_score is not None
        assert final.best_score.get("holdout_pass_rate") == 1.0
        # The public stage ran before the holdout existed (its gate would have failed).
        assert final.best_score.get("public_saw_holdout") == 0.0


class TestNothingLeaks:
    def test_the_holdout_never_reaches_the_lineage_or_the_repo(self, tmp_path) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch, final = _run(repo, tmp_path, source, [{"impl.py": HONEST}])
        assert final.best_sha is not None
        assert _tree(repo, final.best_sha) == ["bench.py", "impl.py"]
        assert _show(repo, final.best_sha, "impl.py") == HONEST.encode()
        assert not (repo / "holdout_cases").exists()
        leftovers = [
            str(p) for p in (repo / ".freemad").rglob("*") if "holdout_cases" in str(p)
        ]
        assert leftovers == []

    @pytest.mark.parametrize("strict", [False, True])
    def test_private_stage_output_is_recorded_nowhere(self, tmp_path, strict) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch, final = _run(
            repo,
            tmp_path,
            source,
            [{"impl.py": OVERFIT}, {"impl.py": HONEST}],
            strict=strict,
        )
        recorded = _everything_recorded(orch, final.run_id)
        assert SECRET not in recorded
        assert str(HELD_OUT_INPUT) not in recorded
        if strict:
            assert PRIVATE_OUTPUT_WITHHELD in recorded
            assert _outcomes(orch, final.run_id)[0] == (
                IterationOutcome.REJECTED_GATE.value
            )

    def test_the_next_workers_context_carries_no_holdout_output(self, tmp_path) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        cfg = _cfg(repo, tmp_path, source, 2, strict=True)
        orch = EvolveOrchestrator(cfg)
        goals: List[str] = []

        class Recording(WritingAgent):
            def act(self, request):  # type: ignore[no-untyped-def]
                goals.append(request.goal)
                return super().act(request)

        agent = Recording(cfg, cfg.agents[0], [{"impl.py": OVERFIT}, {}])
        orch._resolve_agent = lambda: agent  # type: ignore[method-assign]
        orch.run(orch.create_run("make double better").run_id)
        assert len(goals) == 2
        assert "holdout_eval" in goals[1]  # it is told *that* it failed
        assert SECRET not in goals[1] and str(HELD_OUT_INPUT) not in goals[1]


class TestPlacement:
    def test_a_candidate_occupying_the_destination_is_rejected(self, tmp_path) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch, final = _run(
            repo,
            tmp_path,
            source,
            [{"impl.py": HONEST, "holdout_cases/run.py": "print('mine')\n"}],
        )
        assert _outcomes(orch, final.run_id) == [IterationOutcome.REJECTED_GATE.value]
        assert "already exists in the candidate" in _everything_recorded(
            orch, final.run_id
        )

    def test_a_symlink_at_the_destination_is_never_written_through(
        self, tmp_path
    ) -> None:
        source = _holdout(tmp_path)
        judge_dir = tmp_path / "judge"
        judge_dir.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, judge_dir / "holdout_cases")
        cfg = _cfg(_seed(tmp_path), tmp_path, source)
        with pytest.raises(HoldoutCollision, match="already exists"):
            place(load(cfg), judge_dir)
        assert list(elsewhere.iterdir()) == []

    def test_a_symlink_inside_the_source_is_refused(self, tmp_path) -> None:
        source = _holdout(tmp_path)
        os.symlink("/etc/hosts", source / "link")
        cfg = _cfg(_seed(tmp_path), tmp_path, source)
        with pytest.raises(HoldoutError, match="symlink"):
            holdout_digest(cfg)
        judge_dir = tmp_path / "judge"
        judge_dir.mkdir()
        with pytest.raises(HoldoutError, match="symlink"):
            place(load(cfg), judge_dir)

    def test_a_single_file_source_is_placed_as_a_file(self, tmp_path) -> None:
        source = _holdout(tmp_path)
        cfg = _cfg(_seed(tmp_path), tmp_path, source)
        one = replace(cfg.evolve.judge.holdout[0], source=str(source / "cases.json"))
        cfg = replace(
            cfg,
            evolve=replace(cfg.evolve, judge=replace(cfg.evolve.judge, holdout=(one,))),
        )
        judge_dir = tmp_path / "judge"
        judge_dir.mkdir()
        place(load(cfg), judge_dir)
        assert json.loads((judge_dir / "holdout_cases").read_text()) == [
            10,
            HELD_OUT_INPUT,
            -4,
            1,
        ]

    def test_limits_are_totals_across_sources(self, tmp_path, monkeypatch) -> None:
        import freemad.evolve.holdout as holdout_module

        source = _holdout(tmp_path)
        other = tmp_path / "private" / "more"
        other.mkdir()
        (other / "a.txt").write_text("a")
        (other / "b.txt").write_text("b")
        cfg = _cfg(_seed(tmp_path), tmp_path, source)
        two = (
            cfg.evolve.judge.holdout[0],
            replace(cfg.evolve.judge.holdout[0], source=str(other), dest="more"),
        )
        cfg = replace(
            cfg,
            evolve=replace(cfg.evolve, judge=replace(cfg.evolve.judge, holdout=two)),
        )
        assert len(load(cfg).files) == 4
        monkeypatch.setattr(holdout_module, "MAX_HOLDOUT_FILES", 3)
        with pytest.raises(HoldoutError, match="more than 3 files"):
            load(cfg)
        monkeypatch.setattr(holdout_module, "MAX_HOLDOUT_FILES", 5000)
        monkeypatch.setattr(holdout_module, "MAX_HOLDOUT_BYTES", 20)
        with pytest.raises(HoldoutError, match="exceed"):
            load(cfg)
        assert MAX_HOLDOUT_BYTES == 100 * 1024 * 1024

    def test_placed_files_can_be_removed_and_keep_their_mode(self, tmp_path) -> None:
        source = _holdout(tmp_path)
        cfg = _cfg(_seed(tmp_path), tmp_path, source)
        snapshot = load(cfg)
        judge_dir = tmp_path / "judge"
        judge_dir.mkdir()
        os.chmod(source / "run.py", 0o755)
        snapshot = load(cfg)
        old = os.umask(0o077)
        try:
            place(snapshot, judge_dir)
        finally:
            os.umask(old)
        assert os.stat(judge_dir / "holdout_cases" / "run.py").st_mode & 0o777 == 0o755
        assert (
            os.stat(judge_dir / "holdout_cases" / "cases.json").st_mode & 0o777 == 0o644
        )
        from freemad.evolve.holdout import remove

        remove(snapshot.dests, judge_dir)
        assert not (judge_dir / "holdout_cases").exists()

    def test_the_holdout_is_removed_before_judging_returns(self, tmp_path) -> None:
        from freemad.evolve.judge import Judge

        repo, source = _seed(tmp_path), _holdout(tmp_path)
        cfg = _cfg(repo, tmp_path, source)
        (repo / "impl.py").write_text(HONEST)
        verdict = Judge(cfg).judge_worktree(repo)
        assert verdict.score is not None
        assert verdict.score.get("holdout_pass_rate") == 1.0
        assert verdict.holdout_digest == holdout_digest(cfg)
        assert not (repo / "holdout_cases").exists()

    def test_what_is_placed_is_what_was_hashed(self, tmp_path) -> None:
        source = _holdout(tmp_path)
        cfg = _cfg(_seed(tmp_path), tmp_path, source)
        snapshot = load(cfg)
        (source / "cases.json").write_text("[0]")  # changes after the read
        judge_dir = tmp_path / "judge"
        judge_dir.mkdir()
        place(snapshot, judge_dir)
        placed = json.loads((judge_dir / "holdout_cases" / "cases.json").read_text())
        assert placed == [10, HELD_OUT_INPUT, -4, 1]
        assert snapshot.digest != holdout_digest(cfg)


class TestTheHoldoutIsPartOfTheJudge:
    def test_editing_a_case_changes_the_fitness_hash(self, tmp_path) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch = EvolveOrchestrator(_cfg(repo, tmp_path, source))
        before = orch.fitness_hash()
        assert orch.fitness_hash() == before
        (source / "cases.json").write_text(json.dumps([1, 2, 3]))
        assert orch.fitness_hash() != before

    def test_moving_an_identical_holdout_does_not_change_the_judge(
        self, tmp_path
    ) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        before = EvolveOrchestrator(_cfg(repo, tmp_path, source)).fitness_hash()
        moved = tmp_path / "elsewhere"
        source.rename(moved)
        assert EvolveOrchestrator(_cfg(repo, tmp_path, moved)).fitness_hash() == before

    def test_an_edit_before_the_baseline_stops_the_run(self, tmp_path) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch = _orch(_cfg(repo, tmp_path, source, 1), [{"impl.py": HONEST}])
        snap = orch.resume(orch.create_run("make double better").run_id)
        real_hash = orch.fitness_hash

        def changed_underneath(measured_holdout=None):  # type: ignore[no-untyped-def]
            # The pre-step check passes; the bytes the judge then reads are different.
            if measured_holdout is None:
                value = real_hash()
                (source / "cases.json").write_text(json.dumps([1, 2, 3]))
                return value
            return real_hash(measured_holdout)

        created = orch._fitness_hash_at_creation(snap)
        orch.fitness_hash = changed_underneath  # type: ignore[method-assign]
        orch._fitness_hash_at_creation = (  # type: ignore[method-assign]
            lambda snapshot: created
        )
        final = orch.step(snap.run_id)
        assert final.status == EvolveRunStatus.FAILED
        assert "before the baseline" in (final.error or "")
        assert final.baseline_score is None

    def test_renaming_a_file_changes_the_digest(self, tmp_path) -> None:
        source = _holdout(tmp_path)
        cfg = _cfg(_seed(tmp_path), tmp_path, source)
        before = holdout_digest(cfg)
        (source / "cases.json").rename(source / "other.json")
        assert holdout_digest(cfg) != before

    def test_editing_the_holdout_mid_run_stops_the_run(self, tmp_path) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch = _orch(_cfg(repo, tmp_path, source, 2), [{"impl.py": HONEST}])
        snap = orch.resume(orch.create_run("make double better").run_id)
        snap = orch.step(snap.run_id)  # baseline
        assert snap.baseline_score is not None
        (source / "cases.json").write_text(json.dumps([1, 2, 3]))
        final = orch.step(snap.run_id)
        assert final.status == EvolveRunStatus.FAILED
        assert "fitness definition changed" in (final.error or "")

    def test_a_worker_that_edits_the_holdout_during_its_turn_stops_the_run(
        self, tmp_path
    ) -> None:
        repo, source = _seed(tmp_path), _holdout(tmp_path)
        cfg = _cfg(repo, tmp_path, source, 1)
        orch = EvolveOrchestrator(cfg)

        class Tampering(WritingAgent):
            def act(self, request):  # type: ignore[no-untyped-def]
                (source / "cases.json").write_text(json.dumps([1, 2, 3]))
                return super().act(request)

        agent = Tampering(cfg, cfg.agents[0], [{"impl.py": OVERFIT}])
        orch._resolve_agent = lambda: agent  # type: ignore[method-assign]
        final = orch.run(orch.create_run("make double better").run_id)
        assert final.status == EvolveRunStatus.FAILED
        assert "holdout contents changed" in (final.error or "")
        assert final.best_sha is None

    def test_a_config_without_holdout_hashes_as_it_did_before(self, tmp_path) -> None:
        repo = _seed(tmp_path)
        judge = _judge(tmp_path)
        judge["stages"] = judge["stages"][:1]  # type: ignore[index]
        judge["gate"] = judge["gate"][:2]  # type: ignore[index]
        del judge["holdout"]
        cfg = make_config(
            repo,
            tmp_path,
            judge=judge,
            stop={"max_iterations": 1, "max_wall_clock_minutes": 10},
        )
        from freemad.evolve.orchestrator import _hashable_evolve

        hashed = _hashable_evolve(cfg)["judge"]
        assert "holdout" not in hashed and "holdout_digest" not in hashed
        assert all("private" not in stage for stage in hashed["stages"])


class TestConfigValidation:
    def _judge(self, tmp_path: Path) -> Dict[str, object]:
        return _judge(_holdout(tmp_path))

    def _load(self, tmp_path: Path, judge: Dict[str, object]):
        return make_config(tmp_path / "repo", tmp_path, judge=judge)

    def test_a_public_stage_after_a_private_one_is_refused(self, tmp_path) -> None:
        judge = self._judge(tmp_path)
        judge["stages"] = list(reversed(judge["stages"]))  # type: ignore[call-overload]
        with pytest.raises(ConfigError, match="must be private too"):
            self._load(tmp_path, judge)

    def test_holdout_without_a_private_stage_is_refused(self, tmp_path) -> None:
        judge = self._judge(tmp_path)
        judge["stages"][1]["private"] = False  # type: ignore[index]
        with pytest.raises(ConfigError, match="no stage is private"):
            self._load(tmp_path, judge)

    @pytest.mark.parametrize("dest", ["a/b", "..", ".git", ".freemad", "", "a\\b"])
    def test_dest_must_be_one_top_level_name(self, tmp_path, dest) -> None:
        judge = self._judge(tmp_path)
        judge["holdout"][0]["dest"] = dest  # type: ignore[index]
        with pytest.raises(ConfigError, match="single top-level name"):
            self._load(tmp_path, judge)

    def test_dest_may_not_overlap_a_protected_path(self, tmp_path) -> None:
        judge = self._judge(tmp_path)
        judge["protected_paths"] = ["bench.py", "holdout_cases/run.py"]
        with pytest.raises(ConfigError, match="overlaps protected path"):
            self._load(tmp_path, judge)

    def test_a_quoted_boolean_is_refused(self, tmp_path) -> None:
        judge = self._judge(tmp_path)
        judge["stages"][0]["private"] = "false"  # type: ignore[index]
        with pytest.raises(ConfigError, match="must be true or false"):
            self._load(tmp_path, judge)

    def test_an_empty_source_is_refused(self, tmp_path) -> None:
        judge = self._judge(tmp_path)
        judge["holdout"][0]["source"] = "  "  # type: ignore[index]
        with pytest.raises(ConfigError, match="non-empty path"):
            self._load(tmp_path, judge)

    def test_an_oversized_holdout_cannot_start_a_run(
        self, tmp_path, monkeypatch
    ) -> None:
        import freemad.evolve.holdout as holdout_module

        repo, source = _seed(tmp_path), _holdout(tmp_path)
        orch = EvolveOrchestrator(_cfg(repo, tmp_path, source))
        monkeypatch.setattr(holdout_module, "MAX_HOLDOUT_BYTES", 10)
        with pytest.raises(ConfigError, match="exceed"):
            orch.create_run("goal")
        branches = subprocess.run(
            ["git", "branch", "--list", "evolve/*"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert branches == ""

    def test_duplicate_dests_are_refused(self, tmp_path) -> None:
        judge = self._judge(tmp_path)
        judge["holdout"] = judge["holdout"] * 2  # type: ignore[operator]
        with pytest.raises(ConfigError, match="must be unique"):
            self._load(tmp_path, judge)

    def test_a_source_inside_the_repository_cannot_start_a_run(self, tmp_path) -> None:
        repo = _seed(tmp_path)
        inside = repo / "cases"
        inside.mkdir()
        (inside / "cases.json").write_text("[1]")
        orch = EvolveOrchestrator(_cfg(repo, tmp_path, inside))
        with pytest.raises(ConfigError, match="must be outside evolve.repo_path"):
            orch.create_run("goal")

    def test_a_missing_source_cannot_start_a_run(self, tmp_path) -> None:
        repo = _seed(tmp_path)
        orch = EvolveOrchestrator(_cfg(repo, tmp_path, tmp_path / "nope"))
        with pytest.raises(ConfigError, match="does not exist"):
            orch.create_run("goal")


def test_a_private_stage_failing_on_the_seed_withholds_its_output(tmp_path) -> None:
    repo, source = _seed(tmp_path), _holdout(tmp_path)
    (repo / "impl.py").write_text(OVERFIT)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "bad")
    orch, final = _run(repo, tmp_path, source, [{"impl.py": HONEST}], strict=True)
    assert final.status == EvolveRunStatus.FAILED
    assert "holdout_eval" in (final.error or "")
    assert SECRET not in (final.error or "")
    assert SECRET not in _everything_recorded(orch, final.run_id)


def test_validate_checks_the_holdout_and_says_what_it_is_not(tmp_path, capsys) -> None:
    import yaml

    from freemad.cli import _evolve_main

    repo, source = _seed(tmp_path), _holdout(tmp_path)

    def _write(src: Optional[Path]) -> Path:
        path = tmp_path / "evolve.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "evolve": {
                        "repo_path": str(repo),
                        "store_path": str(tmp_path / "s" / "evolve.db"),
                        "variation": {"kind": "single_agent", "agent_id": "claude"},
                        "judge": _judge(src or source),
                        "stop": {"max_iterations": 1, "max_wall_clock_minutes": 5},
                    }
                }
            )
        )
        return path

    assert _evolve_main(["validate", "--config", str(_write(None))]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] is True
    assert any("not a security boundary" in w for w in out["warnings"])
    assert SECRET not in json.dumps(out)

    assert _evolve_main(["validate", "--config", str(_write(tmp_path / "gone"))]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert any("does not exist" in p for p in out["problems"])


def test_relative_sources_resolve_against_the_config_file(tmp_path) -> None:
    import yaml

    from freemad.config import load_config

    _seed(tmp_path)
    source = _holdout(tmp_path)
    judge = _judge(source)
    judge["holdout"] = [{"source": "private/cases", "dest": "holdout_cases"}]
    path = tmp_path / "evolve.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "evolve": {
                    "repo_path": "repo",
                    "variation": {"kind": "single_agent", "agent_id": "claude"},
                    "judge": judge,
                }
            }
        )
    )
    cfg = load_config(str(path))
    assert Path(cfg.evolve.judge.holdout[0].source) == source.resolve()


@pytest.mark.parametrize(
    "runner",
    [
        f"print('{SECRET} on stdout, not json')\n",
        f"import sys\nprint('{{\"components\": {{}}}}')\nprint('{SECRET}')\n",
        f"import sys, time\nprint('{SECRET}', flush=True)\ntime.sleep(30)\n",
    ],
    ids=["malformed_stdout", "missing_component", "timeout"],
)
def test_no_failure_mode_of_a_private_stage_records_its_output(
    tmp_path, runner
) -> None:
    from freemad.evolve.judge import Judge

    repo, source = _seed(tmp_path), _holdout(tmp_path)
    (source / "run.py").write_text(runner)
    cfg = _cfg(repo, tmp_path, source)
    stages = list(cfg.evolve.judge.stages)
    stages[1] = replace(stages[1], timeout_sec=2, repeats=2)
    cfg = replace(
        cfg,
        evolve=replace(
            cfg.evolve, judge=replace(cfg.evolve.judge, stages=tuple(stages))
        ),
    )
    verdict = Judge(cfg).judge_worktree(repo)
    assert verdict.failed_stage == "holdout_eval"
    assert SECRET not in json.dumps(verdict.to_dict())
    assert verdict.failure_detail == PRIVATE_OUTPUT_WITHHELD
    assert not (repo / "holdout_cases").exists()


def test_reference_material_linking_out_of_the_repo_is_not_inlined(tmp_path) -> None:
    from freemad.prompts.evolve import _knowledge_block

    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "real.md").write_text("real notes")
    outside = tmp_path / "private.txt"
    outside.write_text(SECRET)
    os.symlink(outside, root / "docs" / "link.md")
    block = _knowledge_block(["docs"], root)
    assert "real notes" in block
    assert SECRET not in block


def test_removal_tries_every_destination_and_does_not_follow_links(tmp_path) -> None:
    from freemad.evolve.holdout import remove

    judge_dir = tmp_path / "judge"
    (judge_dir / "a").mkdir(parents=True)
    (judge_dir / "b").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    # Candidate code swapped a holdout subdirectory for a link out of the checkout.
    os.symlink(outside, judge_dir / "a" / "sub")
    (judge_dir / "b" / "f.txt").write_text("x")
    remove(("a", "b"), judge_dir)
    assert not (judge_dir / "a").exists() and not (judge_dir / "b").exists()
    assert (outside / "keep.txt").read_text() == "keep"


def test_creating_a_run_reads_the_holdout_once(tmp_path, monkeypatch) -> None:
    import freemad.evolve.orchestrator as orchestrator_module

    repo, source = _seed(tmp_path), _holdout(tmp_path)
    orch = EvolveOrchestrator(_cfg(repo, tmp_path, source))
    calls: List[int] = []
    real = orchestrator_module.holdout_digest

    def counting(cfg):  # type: ignore[no-untyped-def]
        calls.append(1)
        return real(cfg)

    monkeypatch.setattr(orchestrator_module, "holdout_digest", counting)
    snap = orch.create_run("goal")
    assert len(calls) == 1
    monkeypatch.undo()
    assert snap.manifest_hash == orch.manifest_hash("goal")
    assert orch._fitness_hash_at_creation(snap) == orch.fitness_hash()


def test_a_holdout_run_with_no_recorded_fitness_hash_does_not_proceed(
    tmp_path,
) -> None:
    repo, source = _seed(tmp_path), _holdout(tmp_path)
    orch = _orch(_cfg(repo, tmp_path, source), [{"impl.py": HONEST}])
    snap = orch.resume(orch.create_run("goal").run_id)
    orch._store.list_events = (  # type: ignore[method-assign]
        lambda run_id, after_seq=0: []  # type: ignore[misc,assignment]
    )
    final = orch.step(snap.run_id)
    assert final.status == EvolveRunStatus.FAILED
    assert "no recorded fitness hash" in (final.error or "")
