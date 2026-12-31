"""`evolve calibrate`: measure the judge's noise on the seed against each epsilon."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Iterator, List

import pytest

from freemad.cli import _evolve_main
from freemad.config import ComparatorTermConfig
from freemad.config import ConfigError, load_config
from freemad.evolve.calibration import (
    MAX_RUNS,
    MIN_RUNS,
    SIGMA_MULTIPLIER,
    CalibrationRunError,
    NoiseVerdict,
    calibrate,
    summarize_component,
)
from freemad.evolve.models import GateFailure, JudgeVerdict, ScoreVector
from freemad.types import CompareDirection
from tests.pkg_mad.evolve.test_cli import _json_out, _write_config, _write_repo


def _term(epsilon: float) -> ComparatorTermConfig:
    return ComparatorTermConfig(
        component="ops", direction=CompareDirection.MAXIMIZE, epsilon=epsilon
    )


def _verdict(value: float) -> JudgeVerdict:
    return JudgeVerdict(
        stage_results=(),
        score=ScoreVector(components={"ops": value}),
        gate_passed=True,
        gate_failures=(),
        protected_hashes={},
    )


def _judge(values: List[float]):
    it: Iterator[float] = iter(values)
    return lambda _index: _verdict(next(it))


def test_epsilon_inside_noise_is_flagged_with_a_recommendation() -> None:
    samples = [100.0, 104.0, 96.0, 101.0, 99.0]
    noise = summarize_component(_term(2.0), samples)
    assert noise.verdict == NoiseVerdict.EPSILON_BELOW_NOISE
    assert noise.spread == 8.0
    # stdev of these five is sqrt(8.5) ~ 2.915, so 4 sigma ~ 11.66 beats the spread.
    assert noise.stdev == pytest.approx(2.9155, abs=1e-3)
    assert noise.recommended_epsilon == pytest.approx(11.662, abs=1e-3)
    assert SIGMA_MULTIPLIER == 4.0
    # Pairs further apart than 2: 7 of 10.
    assert noise.pairs_beyond_epsilon == pytest.approx(0.7)
    assert noise.direction is CompareDirection.MAXIMIZE
    assert noise.to_dict()["direction"] == "maximize"


def test_recommended_epsilon_is_itself_accepted() -> None:
    samples = [100.0, 104.0, 96.0, 101.0, 99.0]
    recommended = summarize_component(_term(2.0), samples).recommended_epsilon
    again = summarize_component(_term(recommended), samples)
    assert again.verdict == NoiseVerdict.OK
    assert again.pairs_beyond_epsilon == 0.0


def test_deterministic_component_is_ok_at_zero_epsilon() -> None:
    noise = summarize_component(_term(0.0), [7.0, 7.0, 7.0])
    assert noise.verdict == NoiseVerdict.OK
    assert noise.stdev == 0.0
    assert noise.recommended_epsilon == 0.0


def test_no_pair_beyond_epsilon_but_below_recommended_is_marginal() -> None:
    # |diff| <= epsilon is a tie for the comparator, so nothing here was beyond 8 --
    # but three ties are not a promise about the fourth judging.
    noise = summarize_component(_term(8.0), [96.0, 104.0, 100.0])
    assert noise.verdict == NoiseVerdict.MARGINAL
    assert noise.pairs_beyond_epsilon == 0.0
    assert noise.recommended_epsilon == pytest.approx(16.0)


def test_marginal_is_a_warning_not_a_failure() -> None:
    report = calibrate(_judge([96.0, 104.0, 100.0]), [_term(8.0)], runs=3)
    assert report.ok
    assert report.problems() == []
    assert any("recommended" in w for w in report.warnings())
    assert any("max_regress" in w for w in report.warnings())


def test_a_run_that_raises_is_counted_as_failed() -> None:
    def judge(index: int) -> JudgeVerdict:
        if index == 1:
            raise CalibrationRunError("the judge altered a protected path")
        return _verdict(5.0)

    report = calibrate(judge, [_term(1.0)], runs=3)
    assert report.failed_runs == 1
    assert "run 2: the judge altered a protected path" in report.problems()[0]


def test_calibrate_collects_samples_and_reports_ok() -> None:
    report = calibrate(_judge([10.0, 10.5, 9.5]), [_term(5.0)], runs=3)
    assert report.ok
    assert report.problems() == []
    assert report.components[0].samples == (10.0, 10.5, 9.5)
    assert report.to_dict()["components"][0]["verdict"] == "ok"


def test_calibrate_reports_a_flaky_seed() -> None:
    verdicts = [
        _verdict(10.0),
        JudgeVerdict(
            stage_results=(),
            score=ScoreVector(components={}),
            gate_passed=False,
            gate_failures=(),
            protected_hashes={},
            failed_stage="tests",
        ),
        _verdict(10.0),
        JudgeVerdict(
            stage_results=(),
            score=ScoreVector(components={"ops": 0.0}),
            gate_passed=False,
            gate_failures=(
                GateFailure(component="ops", op=">", value=0.0, actual=0.0),
            ),
            protected_hashes={},
        ),
    ]
    it = iter(verdicts)
    report = calibrate(lambda _i: next(it), [_term(5.0)], runs=4)
    assert not report.ok
    assert report.failed_runs == 2
    assert "2 of 4 runs" in report.problems()[0]
    assert report.components[0].samples == (10.0, 10.0)


def test_calibrate_flags_a_component_no_run_reported() -> None:
    it = iter([_verdict(1.0)] * 3)
    other = ComparatorTermConfig(
        component="missing", direction=CompareDirection.MINIMIZE, epsilon=0.0
    )
    report = calibrate(lambda _i: next(it), [other], runs=3)
    assert report.components[0].verdict == NoiseVerdict.NOT_MEASURED
    assert not report.ok


def test_calibrate_rejects_too_few_runs() -> None:
    with pytest.raises(ValueError):
        calibrate(_judge([1.0]), [_term(1.0)], runs=MIN_RUNS - 1)
    with pytest.raises(ValueError):
        calibrate(_judge([1.0]), [_term(1.0)], runs=MAX_RUNS + 1)


NOISY_BENCH = (
    "import json, os, pathlib\n"
    "p = pathlib.Path(os.environ.get('TMPDIR', '/tmp')) / '{name}'\n"
    "n = int(p.read_text()) if p.exists() else 0\n"
    "p.write_text(str(n + 1))\n"
    "print(json.dumps({{'components': {{'ops_per_sec': 100.0 + (n % 3) * 10}}}}))\n"
)
STEADY_BENCH = (
    "import json\nprint(json.dumps({'components': {'ops_per_sec': 100.0}}))\n"
)


def _repo_with_bench(tmp_path: Path, bench: str, epsilon: float) -> Path:
    repo = tmp_path / "repo"
    _write_repo(repo)
    (repo / "bench.py").write_text(bench)
    from tests.pkg_mad.evolve.test_orchestrator import _git

    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "bench")
    return _write_config(
        tmp_path / "evolve.yaml",
        repo,
        tmp_path / "state" / "evolve.db",
        comparator=[
            {"component": "ops_per_sec", "direction": "maximize", "epsilon": epsilon}
        ],
        env_passthrough=["TMPDIR"],
    )


def test_cli_calibrate_steady_judge_is_ok(tmp_path, capsys) -> None:
    cfg = _repo_with_bench(tmp_path, STEADY_BENCH, epsilon=1.0)
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "3"]) == 0
    out = _json_out(capsys)
    assert out["ok"] is True
    assert out["runs"] == 3
    assert out["components"][0]["samples"] == [100.0, 100.0, 100.0]


def test_cli_calibrate_noisy_judge_fails_with_recommendation(
    tmp_path, capsys, monkeypatch
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    cfg = _repo_with_bench(
        tmp_path, NOISY_BENCH.format(name="calibrate-counter"), epsilon=1.0
    )
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "3"]) == 2
    out = _json_out(capsys)
    assert out["ok"] is False
    component = out["components"][0]
    assert component["verdict"] == "epsilon_below_noise"
    assert component["spread"] == 20.0
    assert component["recommended_epsilon"] == pytest.approx(40.0)
    assert "Raise epsilon" in out["problems"][0]


def _registered_worktrees(repo: Path) -> int:
    listed = subprocess.run(
        ["git", "worktree", "list"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return len(listed.strip().splitlines())


def test_cli_calibrate_leaves_no_worktree_behind(tmp_path, capsys) -> None:
    cfg = _repo_with_bench(tmp_path, STEADY_BENCH, epsilon=1.0)
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "3"]) == 0
    assert _json_out(capsys)["runs"] == 3
    repo = tmp_path / "repo"
    assert _registered_worktrees(repo) == 1
    root = repo / ".freemad" / "evolve" / "worktrees"
    assert not root.exists() or list(root.iterdir()) == []
    assert _evolve_main(["validate", "--config", str(cfg)]) == 0


RUN_ID_BENCH = (
    "import json, os\n"
    "assert os.environ['FREEMAD_EVOLVE_RUN_ID'].startswith('calibrate-')\n"
    "assert os.environ['COMPOSE_PROJECT_NAME'].startswith('freemad-calibrate-')\n"
    "print(json.dumps({'components': {'ops_per_sec': 100.0}}))\n"
)


def test_cli_calibrate_gives_the_judge_the_run_environment(tmp_path, capsys) -> None:
    cfg = _repo_with_bench(tmp_path, RUN_ID_BENCH, epsilon=1.0)
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "3"]) == 0
    assert _json_out(capsys)["failed_runs"] == 0


def test_cli_calibrate_stops_at_the_first_worktree_failure(
    tmp_path, capsys, monkeypatch
) -> None:
    cfg = _repo_with_bench(tmp_path, STEADY_BENCH, epsilon=1.0)
    repo = tmp_path / "repo"
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "5"]) == 2
    out = _json_out(capsys)
    assert out["ok"] is False and out["stage"] == "repo"
    assert _registered_worktrees(repo) == 1
    root = repo / ".freemad" / "evolve" / "worktrees"
    assert not root.exists() or list(root.iterdir()) == []


def test_cli_calibrate_container_runtime_missing_is_a_structured_error(
    tmp_path, capsys
) -> None:
    repo = tmp_path / "repo"
    _write_repo(repo)
    cfg = _write_config(
        tmp_path / "evolve.yaml",
        repo,
        tmp_path / "s" / "evolve.db",
        container={
            "enabled": True,
            "image": "x",
            "runtime": "no-such-container-runtime",
        },
    )
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "3"]) == 2
    assert _json_out(capsys)["stage"] in ("container", "config")


def test_cli_calibrate_rejects_too_few_runs(tmp_path) -> None:
    cfg = _repo_with_bench(tmp_path, STEADY_BENCH, epsilon=1.0)
    with pytest.raises(SystemExit):
        _evolve_main(["calibrate", "--config", str(cfg), "--runs", "1"])


CACHING_BENCH = (
    "import json, os, pathlib\n"
    "cache = pathlib.Path('.bench_cache')\n"
    "counter = pathlib.Path(os.environ['TMPDIR']) / 'calibrate-cache-counter'\n"
    "if cache.exists():\n"
    "    value = float(cache.read_text())\n"
    "else:\n"
    "    n = int(counter.read_text()) if counter.exists() else 0\n"
    "    counter.write_text(str(n + 1))\n"
    "    value = 100.0 + n * 10\n"
    "    cache.write_text(str(value))\n"
    "print(json.dumps({'components': {'ops_per_sec': value}}))\n"
)


def test_cli_calibrate_judges_a_fresh_worktree_each_time(
    tmp_path, capsys, monkeypatch
) -> None:
    # A benchmark that caches into its working directory would report zero variance if
    # every sample reused one worktree. A real iteration never does.
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    cfg = _repo_with_bench(tmp_path, CACHING_BENCH, epsilon=1.0)
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "3"]) == 2
    out = _json_out(capsys)
    assert out["components"][0]["samples"] == [100.0, 110.0, 120.0]


TAMPERING_BENCH = (
    "import json, pathlib\n"
    "pathlib.Path('tests/golden.txt').write_text('rewritten by the judge')\n"
    "print(json.dumps({'components': {'ops_per_sec': 100.0}}))\n"
)


def test_cli_calibrate_reports_a_judge_that_alters_a_protected_path(
    tmp_path, capsys
) -> None:
    cfg = _repo_with_bench(tmp_path, TAMPERING_BENCH, epsilon=1.0)
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "3"]) == 2
    out = _json_out(capsys)
    assert out["failed_runs"] == 3
    assert "protected path" in out["problems"][0]


def test_cli_calibrate_missing_repo_is_a_structured_error(tmp_path, capsys) -> None:
    cfg = _write_config(
        tmp_path / "evolve.yaml", tmp_path / "nowhere", tmp_path / "s" / "evolve.db"
    )
    assert _evolve_main(["calibrate", "--config", str(cfg), "--runs", "3"]) == 2
    assert _json_out(capsys)["ok"] is False


@pytest.mark.parametrize("field", ["epsilon", "max_regress"])
def test_config_rejects_a_non_finite_threshold(tmp_path, field: str) -> None:
    repo = tmp_path / "repo"
    _write_repo(repo)
    term = {"component": "ops_per_sec", "direction": "maximize", "epsilon": 1.0}
    term[field] = float("nan")
    cfg = _write_config(
        tmp_path / "evolve.yaml", repo, tmp_path / "s" / "evolve.db", comparator=[term]
    )
    with pytest.raises(ConfigError):
        load_config(path=str(cfg))
