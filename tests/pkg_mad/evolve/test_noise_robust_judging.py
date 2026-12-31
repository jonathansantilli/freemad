"""Relative epsilon and repeated stage measurement: keeping noise out of the lineage."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Dict

import pytest

from freemad.config import ComparatorTermConfig, ConfigError, MAX_STAGE_REPEATS
from freemad.evolve.calibration import NoiseVerdict, summarize_component
from freemad.evolve.judge import (
    Judge,
    compare_scores,
    compare_scores_detail,
    effective_epsilon,
    median_of,
    within_regress_bounds,
)
from freemad.evolve.models import JudgeStageResult, ScoreVector
from freemad.evolve.orchestrator import EvolveOrchestrator, _hashable_evolve
from freemad.types import CompareDirection
from tests.pkg_mad.evolve.test_orchestrator import make_config


PRE_EXISTING_FITNESS_HASH = (
    "316e7f1bed709cf58bc037a9d8524634a3c6a379d086c763fccee50b13a1042c"
)


def sv(value: float) -> ScoreVector:
    return ScoreVector(components={"ops": value})


def term(epsilon: float = 0.0, epsilon_rel: float = 0.0, **kw: Any):
    return ComparatorTermConfig(
        component="ops",
        direction=kw.pop("direction", CompareDirection.MAXIMIZE),
        epsilon=epsilon,
        epsilon_rel=epsilon_rel,
        **kw,
    )


class TestEffectiveEpsilon:
    def test_absolute_only_is_unchanged(self) -> None:
        assert effective_epsilon(term(epsilon=400.0), 10_000_000.0) == 400.0

    def test_relative_scales_with_the_reference(self) -> None:
        assert effective_epsilon(term(epsilon_rel=0.05), 10_000_000.0) == 500_000.0

    def test_absolute_is_a_floor_for_small_scores(self) -> None:
        t = term(epsilon=400.0, epsilon_rel=0.05)
        assert effective_epsilon(t, 3_000.0) == 400.0
        assert effective_epsilon(t, 100_000.0) == 5_000.0

    def test_negative_reference_uses_its_magnitude(self) -> None:
        assert effective_epsilon(term(epsilon_rel=0.1), -50.0) == 5.0

    def test_a_pair_uses_the_larger_magnitude_either_way_round(self) -> None:
        t = term(epsilon_rel=0.05)
        assert effective_epsilon(t, 95.0, 100.0) == 5.0
        assert effective_epsilon(t, 100.0, 95.0) == 5.0


class TestCompareWithRelativeEpsilon:
    T = (term(epsilon=400.0, epsilon_rel=0.05),)

    def test_noise_at_a_large_score_is_a_tie(self) -> None:
        # +200k on 10M is 2%: far beyond the absolute 400, inside the relative 5%.
        assert not compare_scores(sv(10_200_000.0), sv(10_000_000.0), self.T)
        assert compare_scores(
            sv(10_200_000.0), sv(10_000_000.0), (term(epsilon=400.0),)
        )

    def test_a_real_gain_at_a_large_score_still_wins(self) -> None:
        assert compare_scores(sv(10_600_000.0), sv(10_000_000.0), self.T)

    def test_boundary_is_a_tie(self) -> None:
        assert not compare_scores(sv(10_500_000.0), sv(10_000_000.0), self.T)

    def test_detail_reports_the_tolerance_in_force(self) -> None:
        better, detail = compare_scores_detail(
            sv(10_600_000.0), sv(10_000_000.0), self.T
        )
        # 5% of the larger of the two values, 10.6M.
        assert better and "epsilon=530000" in (detail or "")

    def test_a_tie_is_a_tie_in_both_directions(self) -> None:
        # 95 vs 100 at 5%: were the tolerance taken from the incumbent alone, 100 would
        # beat 95 (5 > 4.75) while 95 only tied 100.
        t = (term(epsilon_rel=0.05),)
        assert not compare_scores(sv(100.0), sv(95.0), t)
        assert not compare_scores(sv(95.0), sv(100.0), t)

    def test_two_terms_cannot_cycle(self) -> None:
        # The cycle an asymmetric tolerance allowed: A -> B on the second term, then
        # B -> A on the first, forever, with neither an improvement.
        terms = (
            ComparatorTermConfig(
                component="p", direction=CompareDirection.MAXIMIZE, epsilon_rel=0.05
            ),
            ComparatorTermConfig(
                component="q", direction=CompareDirection.MAXIMIZE, epsilon_rel=0.05
            ),
        )
        a = ScoreVector(components={"p": 100.0, "q": 100.0})
        b = ScoreVector(components={"p": 95.0, "q": 105.2})
        assert not (compare_scores(b, a, terms) and compare_scores(a, b, terms))

    @pytest.mark.parametrize("x", [-200.0, -1.0, 0.0, 1e-9, 3.0, 1e12])
    @pytest.mark.parametrize("y", [-200.0, -1.0, 0.0, 1e-9, 3.0, 1e12])
    @pytest.mark.parametrize("direction", list(CompareDirection))
    def test_never_better_in_both_directions(self, x, y, direction) -> None:
        t = (term(epsilon=0.5, epsilon_rel=0.1, direction=direction),)
        assert not (compare_scores(sv(x), sv(y), t) and compare_scores(sv(y), sv(x), t))

    def test_minimize(self) -> None:
        t = (term(epsilon_rel=0.1, direction=CompareDirection.MINIMIZE),)
        assert not compare_scores(sv(95.0), sv(100.0), t)
        assert compare_scores(sv(85.0), sv(100.0), t)


class TestRegressBoundWithRelativeEpsilon:
    def test_default_bound_follows_the_effective_epsilon(self) -> None:
        t = (term(epsilon=400.0, epsilon_rel=0.05),)
        ok, _ = within_regress_bounds(sv(9_600_000.0), sv(10_000_000.0), t)
        assert ok
        ok, detail = within_regress_bounds(sv(9_400_000.0), sv(10_000_000.0), t)
        assert not ok and "regressed" in (detail or "")

    def test_explicit_max_regress_still_wins(self) -> None:
        t = (term(epsilon_rel=0.05, max_regress=10.0),)
        ok, _ = within_regress_bounds(sv(9_999_000.0), sv(10_000_000.0), t)
        assert not ok


COUNTING_BENCH = (
    "import json, pathlib\n"
    "p = pathlib.Path('.n')\n"
    "n = int(p.read_text()) if p.exists() else 0\n"
    "p.write_text(str(n + 1))\n"
    "values = {values!r}\n"
    "v = values[n]\n"
    "if v is None:\n"
    "    raise SystemExit(7)\n"
    "print(json.dumps({{'components': {{'ops_per_sec': v}}}}))\n"
)


def _judge_with_repeats(tmp_path: Path, values: list, repeats: int):
    work = tmp_path / "work"
    work.mkdir()
    (work / "bench.py").write_text(COUNTING_BENCH.format(values=values))
    cfg = make_config(
        tmp_path / "repo",
        tmp_path,
        judge={
            "stages": [
                {
                    "name": "bench",
                    "command": f"{sys.executable} bench.py",
                    "timeout_sec": 60,
                    "parse": "json_stdout",
                    "provides": ["ops_per_sec"],
                    "repeats": repeats,
                }
            ],
            "gate": [{"component": "ops_per_sec", "op": ">", "value": 0}],
            "comparator": [
                {"component": "ops_per_sec", "direction": "maximize", "epsilon": 1.0}
            ],
            "protected_paths": ["bench.py"],
        },
    )
    return Judge(cfg).judge_worktree(work), work


class TestRepeats:
    def test_component_is_the_median_and_samples_are_recorded(self, tmp_path) -> None:
        # Neither the first (510), the last (100) nor the mean (240) is the median.
        verdict, work = _judge_with_repeats(tmp_path, [510.0, 110.0, 100.0], 3)
        assert verdict.failed_stage is None
        assert verdict.score is not None
        assert verdict.score.get("ops_per_sec") == 110.0
        stage = verdict.stage_results[0]
        assert stage.component_samples == {"ops_per_sec": (510.0, 110.0, 100.0)}
        assert (work / ".n").read_text() == "3"

    def test_even_repeats_take_the_midpoint(self, tmp_path) -> None:
        verdict, _ = _judge_with_repeats(tmp_path, [100.0, 200.0], 2)
        assert verdict.score is not None
        assert verdict.score.get("ops_per_sec") == 150.0

    def test_any_failed_repeat_fails_the_stage_closed(self, tmp_path) -> None:
        verdict, work = _judge_with_repeats(tmp_path, [100.0, None, 110.0], 3)
        assert verdict.failed_stage == "bench"
        assert verdict.score is None or verdict.score.get("ops_per_sec") is None
        # It stops at the failure rather than averaging what is left.
        assert (work / ".n").read_text() == "2"

    def test_huge_samples_do_not_overflow_into_infinity(self, tmp_path) -> None:
        verdict, _ = _judge_with_repeats(tmp_path, [1e308, 1e308], 2)
        assert verdict.score is not None
        assert verdict.score.get("ops_per_sec") == 1e308
        assert median_of([1e308, 1e308]) == 1e308
        assert median_of([-1e308, 1e308]) == 0.0
        assert median_of([3.0, 1.0, 2.0]) == 2.0
        assert median_of([4.0, 1.0, 2.0, 3.0]) == 2.5
        assert median_of([5e-324, 5e-324]) == 5e-324
        assert median_of([-1e308, -1e308]) == -1e308
        assert median_of([7.0]) == 7.0

    def test_timeout_covers_all_repeats_together(self, tmp_path) -> None:
        work = tmp_path / "work"
        work.mkdir()
        (work / "bench.py").write_text(
            "import json, time\n"
            "time.sleep(0.6)\n"
            "print(json.dumps({'components': {'ops_per_sec': 1.0}}))\n"
        )
        cfg = make_config(
            tmp_path / "repo",
            tmp_path,
            judge={
                "stages": [
                    {
                        "name": "bench",
                        "command": f"{sys.executable} bench.py",
                        "timeout_sec": 2,
                        "parse": "json_stdout",
                        "provides": ["ops_per_sec"],
                        "repeats": 25,
                    }
                ],
                "comparator": [
                    {"component": "ops_per_sec", "direction": "maximize", "epsilon": 1}
                ],
                "protected_paths": ["bench.py"],
            },
        )
        started = time.monotonic()
        verdict = Judge(cfg).judge_worktree(work)
        elapsed = time.monotonic() - started
        # 25 repeats of 0.6s would take 15s; the stage's 2s bound applies to all of them.
        assert verdict.failed_stage == "bench"
        assert verdict.stage_results[0].timed_out
        assert elapsed < 5

    def test_single_run_records_no_samples(self, tmp_path) -> None:
        verdict, _ = _judge_with_repeats(tmp_path, [100.0], 1)
        stage = verdict.stage_results[0]
        assert stage.component_samples == {}
        assert "component_samples" not in stage.to_dict()

    def test_stage_result_round_trips_samples(self) -> None:
        result = JudgeStageResult(
            name="bench",
            command="x",
            parse="json_stdout",
            exit_code=0,
            parsed_components={"ops": 2.0},
            component_samples={"ops": (1.0, 2.0, 3.0)},
        )
        assert JudgeStageResult.from_dict(result.to_dict()) == result
        legacy: Dict[str, Any] = {"name": "bench", "parsed_components": {"ops": 2.0}}
        assert JudgeStageResult.from_dict(legacy).component_samples == {}


class TestConfigTypes:
    def _load(self, tmp_path: Path, stage: Dict[str, Any], comparator: Dict[str, Any]):
        return make_config(
            tmp_path / "repo",
            tmp_path,
            judge=_judge_section(stage=stage, comparator=comparator),
        )

    @pytest.mark.parametrize("repeats", [True, 2.9, "3", None])
    def test_repeats_must_be_a_whole_number(self, tmp_path, repeats) -> None:
        with pytest.raises(ConfigError, match="repeats must be a whole number"):
            self._load(tmp_path, {"repeats": repeats}, {})

    @pytest.mark.parametrize("field", ["epsilon", "epsilon_rel", "max_regress"])
    @pytest.mark.parametrize("value", ["5%", True, [1]])
    def test_tolerances_must_be_numbers(self, tmp_path, field, value) -> None:
        with pytest.raises(ConfigError, match=f"{field} must be a number"):
            self._load(tmp_path, {}, {field: value})

    def test_a_numeric_string_is_still_accepted(self, tmp_path) -> None:
        cfg = self._load(tmp_path, {}, {"epsilon": "2.5"})
        assert cfg.evolve.judge.comparator[0].epsilon == 2.5


class TestConfigValidation:
    @pytest.mark.parametrize("repeats", [0, -1, MAX_STAGE_REPEATS + 1])
    def test_repeats_out_of_range_is_rejected(self, tmp_path, repeats: int) -> None:
        with pytest.raises(ConfigError, match="repeats must be between"):
            _judge_with_repeats(tmp_path, [1.0], repeats)

    @pytest.mark.parametrize("value", [-0.1, 1.0, 1.5, float("nan"), float("inf")])
    def test_bad_epsilon_rel_is_rejected(self, tmp_path, value: float) -> None:
        with pytest.raises(ConfigError, match="epsilon_rel must be"):
            make_config(
                tmp_path / "repo",
                tmp_path,
                judge={
                    "stages": [
                        {
                            "name": "bench",
                            "command": "x",
                            "parse": "json_stdout",
                            "provides": ["ops_per_sec"],
                        }
                    ],
                    "comparator": [
                        {
                            "component": "ops_per_sec",
                            "direction": "maximize",
                            "epsilon_rel": value,
                        }
                    ],
                    "protected_paths": ["bench.py"],
                },
            )


def _judge_section(**extra: Dict[str, Any]) -> Dict[str, Any]:
    stage: Dict[str, Any] = {
        "name": "bench",
        "command": "x",
        "parse": "json_stdout",
        "provides": ["ops_per_sec"],
    }
    stage.update(extra.get("stage", {}))
    comparator: Dict[str, Any] = {
        "component": "ops_per_sec",
        "direction": "maximize",
        "epsilon": 1.0,
    }
    comparator.update(extra.get("comparator", {}))
    return {
        "stages": [stage],
        "comparator": [comparator],
        "protected_paths": ["bench.py"],
    }


class TestHashCompatibility:
    """A run created before these fields existed must still resume after the upgrade."""

    def _orch(self, tmp_path: Path, **extra: Dict[str, Any]) -> EvolveOrchestrator:
        return EvolveOrchestrator(
            make_config(tmp_path / "repo", tmp_path, judge=_judge_section(**extra))
        )

    def test_defaults_are_absent_from_the_hashed_view(self, tmp_path) -> None:
        cfg = make_config(tmp_path / "repo", tmp_path, judge=_judge_section())
        judge = _hashable_evolve(cfg)["judge"]
        assert all("repeats" not in stage for stage in judge["stages"])
        assert all("epsilon_rel" not in t for t in judge["comparator"])
        # Fields that predate them are untouched.
        assert judge["comparator"][0]["epsilon"] == 1.0
        assert judge["stages"][0]["timeout_sec"] == 600

    def test_explicit_defaults_hash_like_omitted_ones(self, tmp_path) -> None:
        plain = self._orch(tmp_path / "a")
        explicit = self._orch(
            tmp_path / "b", stage={"repeats": 1}, comparator={"epsilon_rel": 0.0}
        )
        assert plain.fitness_hash() == explicit.fitness_hash()

    def test_hash_matches_the_value_from_before_the_fields_existed(
        self, tmp_path
    ) -> None:
        # Computed for this exact judge section on the commit before `repeats` and
        # `epsilon_rel` were added. If this changes, runs started earlier stop resuming.
        assert self._orch(tmp_path).fitness_hash() == PRE_EXISTING_FITNESS_HASH

    def test_setting_repeats_changes_the_fitness_hash(self, tmp_path) -> None:
        assert (
            self._orch(tmp_path / "a").fitness_hash()
            != self._orch(tmp_path / "b", stage={"repeats": 3}).fitness_hash()
        )

    def test_setting_epsilon_rel_changes_the_fitness_hash(self, tmp_path) -> None:
        assert (
            self._orch(tmp_path / "a").fitness_hash()
            != self._orch(
                tmp_path / "b", comparator={"epsilon_rel": 0.05}
            ).fitness_hash()
        )


class TestCalibrationWithRelativeEpsilon:
    SAMPLES = [1000.0, 1040.0, 960.0, 1010.0, 990.0]

    def test_relative_tolerance_can_cover_the_noise(self) -> None:
        noise = summarize_component(term(epsilon_rel=0.15), self.SAMPLES)
        assert noise.verdict == NoiseVerdict.OK
        assert noise.effective_epsilon == pytest.approx(150.0)
        assert noise.pairs_beyond_epsilon == 0.0

    def test_too_small_a_relative_tolerance_is_flagged(self) -> None:
        noise = summarize_component(term(epsilon_rel=0.01), self.SAMPLES)
        assert noise.verdict == NoiseVerdict.EPSILON_BELOW_NOISE
        # stdev ~29.15 -> 4 sigma ~116.6, over the smallest sample, 960.
        assert noise.recommended_epsilon_rel == pytest.approx(0.12146, abs=1e-4)

    def test_the_relative_recommendation_passes_when_applied(self) -> None:
        for samples in (self.SAMPLES, [100.0, 110.0, 105.0], [-50.0, -52.0, -51.0]):
            rec = summarize_component(term(), samples).recommended_epsilon_rel
            assert rec is not None and 0 < rec < 1
            applied = summarize_component(term(epsilon_rel=rec), samples)
            assert applied.verdict == NoiseVerdict.OK, samples
            # ...and still tells a doubled score from the original.
            top = max(abs(v) for v in samples)
            assert compare_scores(sv(top * 2), sv(top), (term(epsilon_rel=rec),))

    def test_noise_as_large_as_the_score_gets_no_relative_recommendation(self) -> None:
        # A fraction of 1 or more would tie every pair of scores, however far apart.
        noise = summarize_component(term(), [10.0, 100.0, 100.0])
        assert noise.recommended_epsilon_rel is None
        assert noise.verdict == NoiseVerdict.EPSILON_BELOW_NOISE

    def test_scores_too_large_for_statistics_are_not_measured(self) -> None:
        noise = summarize_component(term(), [1e308, 1e308, -1e308])
        assert noise.verdict == NoiseVerdict.NOT_MEASURED

    def test_a_zero_sample_has_no_relative_recommendation(self) -> None:
        # No fraction of zero is a tolerance, so recommending one would be useless.
        assert (
            summarize_component(term(), [0.0, 100.0, 100.0]).recommended_epsilon_rel
            is None
        )


class TestNoCycles:
    """With the default regression bound, the lineage never returns to a score it left.

    Admission needs both `compare_scores` against the incumbent and
    `within_regress_bounds` against the best value each component has reached, so walk
    every ordering of every triple and require that the first score is never admitted
    again.
    """

    VALUES = (-10.0, -1.0, 1.0, 9.5, 10.0)

    @staticmethod
    def _envelope(*scores: ScoreVector) -> ScoreVector:
        return ScoreVector(
            components={
                name: max(s.components[name] for s in scores)
                for name in scores[0].components
            }
        )

    @staticmethod
    def _admit(candidate, incumbent, best_ever, terms) -> bool:
        return within_regress_bounds(candidate, best_ever, terms)[0] and compare_scores(
            candidate, incumbent, terms
        )

    @staticmethod
    def _terms(names, epsilon: float, epsilon_rel: float):
        return tuple(
            ComparatorTermConfig(
                component=name,
                direction=CompareDirection.MAXIMIZE,
                epsilon=epsilon,
                epsilon_rel=epsilon_rel,
            )
            for name in names
        )

    @pytest.mark.parametrize("epsilon_rel", [0.0, 0.05, 0.5, 0.99])
    @pytest.mark.parametrize("epsilon", [0.0, 0.6])
    def test_three_scores_never_cycle(self, epsilon_rel: float, epsilon: float) -> None:
        import itertools

        terms = self._terms(("p", "q"), epsilon, epsilon_rel)
        points = [
            ScoreVector(components={"p": p, "q": q})
            for p in self.VALUES
            for q in self.VALUES
        ]
        for a, b, c in itertools.permutations(points, 3):
            if not self._admit(b, a, a, terms):
                continue
            if not self._admit(c, b, self._envelope(a, b), terms):
                continue
            assert not self._admit(a, c, self._envelope(a, b, c), terms), (a, b, c)

    def test_the_reported_three_term_cycle_is_closed(self) -> None:
        # At epsilon_rel 1.5 these three admitted one another in a ring, each winning
        # on a different term. That value is now rejected at load; just under 1 the
        # ring is broken.
        terms = self._terms(("p", "q", "r"), 0.0, 0.99)
        a = ScoreVector(components={"p": -1.0, "q": 10.0, "r": 1.0})
        b = ScoreVector(components={"p": 1.0, "q": -1.0, "r": 10.0})
        c = ScoreVector(components={"p": 10.0, "q": 1.0, "r": -1.0})
        for x, y, z in ((a, b, c), (b, c, a), (c, a, b)):
            ring = (
                self._admit(y, x, x, terms)
                and self._admit(z, y, self._envelope(x, y), terms)
                and self._admit(x, z, self._envelope(x, y, z), terms)
            )
            assert not ring
