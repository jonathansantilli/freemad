"""Measure the judge's own noise on the unmodified seed.

A comparator term admits a candidate when its score beats the incumbent by more than
`epsilon`. If two judgings of *identical* code differ by more than that, noise alone is
committed as progress. Calibration runs the judge several times on the seed, reports how
much each scored component moves on its own, and says what epsilon would sit above it.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Callable, Dict, List, Sequence, Tuple

from freemad.config import ComparatorTermConfig
from freemad.evolve.models import JudgeVerdict
from freemad.types import CompareDirection, StrEnum

MIN_RUNS = 3
DEFAULT_RUNS = 10
MAX_RUNS = 200
# An epsilon at four standard deviations of a single judging, and never below the widest
# gap actually seen. The difference of two independent judgings has a standard deviation
# sqrt(2) larger, so this is about 2.8 sigma of what the comparator actually looks at.
SIGMA_MULTIPLIER = 4.0


class NoiseVerdict(StrEnum):
    OK = "ok"
    # No two samples differed by more than epsilon, but epsilon is below the recommended
    # value: a handful of ties is not a guarantee about the next judging.
    MARGINAL = "marginal"
    EPSILON_BELOW_NOISE = "epsilon_below_noise"
    NOT_MEASURED = "not_measured"


class CalibrationRunError(RuntimeError):
    """One calibration run could not produce a verdict (e.g. the judge altered a
    protected path); it is counted as a failed run with this message."""


@dataclass(frozen=True)
class ComponentNoise:
    component: str
    direction: CompareDirection
    samples: Tuple[float, ...]
    minimum: float
    maximum: float
    median: float
    mean: float
    stdev: float
    spread: float
    epsilon: float
    recommended_epsilon: float
    # Share of sample pairs that differ by more than the configured epsilon: how often
    # two judgings of the same code would not be treated as a tie.
    pairs_beyond_epsilon: float
    verdict: NoiseVerdict

    def to_dict(self) -> Dict[str, Any]:
        return {
            "component": self.component,
            "direction": self.direction.value,
            "samples": list(self.samples),
            "min": self.minimum,
            "max": self.maximum,
            "median": self.median,
            "mean": self.mean,
            "stdev": self.stdev,
            "spread": self.spread,
            "epsilon": self.epsilon,
            "recommended_epsilon": self.recommended_epsilon,
            "pairs_beyond_epsilon": self.pairs_beyond_epsilon,
            "verdict": self.verdict.value,
        }


@dataclass(frozen=True)
class CalibrationReport:
    runs: int
    failed_runs: int
    failures: Tuple[str, ...]
    components: Tuple[ComponentNoise, ...]

    @property
    def ok(self) -> bool:
        return self.failed_runs == 0 and all(
            c.verdict in (NoiseVerdict.OK, NoiseVerdict.MARGINAL)
            for c in self.components
        )

    def problems(self) -> List[str]:
        out: List[str] = []
        if self.failed_runs:
            out.append(
                f"the judge failed on the unmodified seed in {self.failed_runs} of "
                f"{self.runs} runs: {'; '.join(self.failures)}"
            )
        for c in self.components:
            if c.verdict == NoiseVerdict.EPSILON_BELOW_NOISE:
                out.append(
                    f"component '{c.component}': epsilon {c.epsilon:g} is inside the "
                    f"judge's own noise (stdev {c.stdev:g}, spread {c.spread:g}; "
                    f"{c.pairs_beyond_epsilon:.0%} of identical-code pairs differ by "
                    f"more). Raise epsilon to about {c.recommended_epsilon:g}."
                )
            elif c.verdict == NoiseVerdict.NOT_MEASURED:
                out.append(
                    f"component '{c.component}' was not reported by enough passing runs "
                    f"to measure"
                )
        return out

    def warnings(self) -> List[str]:
        out: List[str] = []
        for c in self.components:
            if c.verdict == NoiseVerdict.MARGINAL:
                out.append(
                    f"component '{c.component}': no two of {len(c.samples)} samples "
                    f"differed by more than epsilon {c.epsilon:g}, but that is below "
                    f"the recommended {c.recommended_epsilon:g} (stdev {c.stdev:g}); "
                    f"more runs, or a larger epsilon, would settle it"
                )
        if any(c.stdev > 0 for c in self.components):
            out.append(
                "each component is measured on its own; a term's max_regress defaults "
                "to its epsilon, so raising epsilon also loosens that regression bound "
                "unless max_regress is set explicitly"
            )
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "runs": self.runs,
            "failed_runs": self.failed_runs,
            "problems": self.problems(),
            "warnings": self.warnings(),
            "components": [c.to_dict() for c in self.components],
        }


def summarize_component(
    term: ComparatorTermConfig, samples: Sequence[float]
) -> ComponentNoise:
    values = tuple(float(v) for v in samples)
    if len(values) < 2:
        return ComponentNoise(
            component=term.component,
            direction=term.direction,
            samples=values,
            minimum=values[0] if values else 0.0,
            maximum=values[0] if values else 0.0,
            median=values[0] if values else 0.0,
            mean=values[0] if values else 0.0,
            stdev=0.0,
            spread=0.0,
            epsilon=term.epsilon,
            recommended_epsilon=term.epsilon,
            pairs_beyond_epsilon=0.0,
            verdict=NoiseVerdict.NOT_MEASURED,
        )
    stdev = statistics.stdev(values)
    spread = max(values) - min(values)
    recommended = max(SIGMA_MULTIPLIER * stdev, spread)
    pair_count = len(values) * (len(values) - 1) // 2
    beyond = (
        sum(1 for a, b in combinations(values, 2) if abs(a - b) > term.epsilon)
        / pair_count
    )
    # A pair of identical-code judgings beyond epsilon is a pair the comparator would
    # not call a tie, so one is enough to say the epsilon is too tight.
    if beyond > 0:
        verdict = NoiseVerdict.EPSILON_BELOW_NOISE
    elif term.epsilon < recommended:
        verdict = NoiseVerdict.MARGINAL
    else:
        verdict = NoiseVerdict.OK
    return ComponentNoise(
        component=term.component,
        direction=term.direction,
        samples=values,
        minimum=min(values),
        maximum=max(values),
        median=statistics.median(values),
        mean=statistics.fmean(values),
        stdev=stdev,
        spread=spread,
        epsilon=term.epsilon,
        recommended_epsilon=recommended,
        pairs_beyond_epsilon=beyond,
        verdict=verdict,
    )


def calibrate(
    judge_once: Callable[[int], JudgeVerdict],
    comparator: Sequence[ComparatorTermConfig],
    runs: int,
) -> CalibrationReport:
    """Judge the seed `runs` times and summarise each comparator component.

    `judge_once(index)` must judge a *fresh* copy of the seed each time, as a real
    iteration does: a benchmark that caches into its working directory would otherwise
    report no variance here and plenty in a run.
    """
    if not MIN_RUNS <= runs <= MAX_RUNS:
        raise ValueError(
            f"calibration takes between {MIN_RUNS} and {MAX_RUNS} runs, got {runs}"
        )
    passing: List[JudgeVerdict] = []
    failures: List[str] = []
    for index in range(runs):
        label = f"run {index + 1}"
        try:
            verdict = judge_once(index)
        except CalibrationRunError as exc:
            failures.append(f"{label}: {exc}")
            continue
        if verdict.failed_stage:
            failures.append(f"{label}: stage '{verdict.failed_stage}' failed")
        elif not verdict.gate_passed:
            failures.append(
                f"{label}: gate failed ("
                + "; ".join(f.describe() for f in verdict.gate_failures)
                + ")"
            )
        else:
            passing.append(verdict)
    return CalibrationReport(
        runs=runs,
        failed_runs=len(failures),
        failures=tuple(failures),
        components=tuple(
            summarize_component(
                term,
                [
                    value
                    for value in (
                        v.score.get(term.component) if v.score is not None else None
                        for v in passing
                    )
                    if value is not None
                ],
            )
            for term in comparator
        ),
    )
