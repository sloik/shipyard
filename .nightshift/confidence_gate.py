"""Confidence-scored escalation decisions for Nightshift agent outputs.

This module is intentionally pure: callers provide repeated decision outputs or
a native logprob-derived confidence, and the gate returns whether human review
is needed. It does not rerun models itself.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import json
import hashlib
import math
from pathlib import Path
from typing import Iterable


DEFAULT_CONFIDENCE_FLOOR = 0.70
DEFAULT_VARIANCE_BOUND = 0.20
DEFAULT_CONSEQUENCE_FLOOR = 0.50
DEFAULT_CALIBRATION_BINS = 10
DEFAULT_ECE_THRESHOLD = 0.10


@dataclass(frozen=True)
class ConfidenceGateConfig:
    confidence_floor: float = DEFAULT_CONFIDENCE_FLOOR
    variance_bound: float = DEFAULT_VARIANCE_BOUND
    consequence_floor: float = DEFAULT_CONSEQUENCE_FLOOR

    def __post_init__(self) -> None:
        _assert_unit("confidence_floor", self.confidence_floor)
        _assert_unit("variance_bound", self.variance_bound)
        _assert_unit("consequence_floor", self.consequence_floor)


@dataclass(frozen=True)
class DecisionRerun:
    decision: str
    model: str | None = None
    seed: int | None = None
    temperature: float | None = None


@dataclass(frozen=True)
class ConfidenceGateResult:
    decision_id: str
    selected_decision: str
    confidence: float
    variance: float
    consequence: float
    method: str
    voter_count: int
    diversity_ok: bool
    needs_escalation: bool
    reasons: tuple[str, ...]

    @property
    def auto_proceed(self) -> bool:
        return not self.needs_escalation


@dataclass(frozen=True)
class ConfidenceOutcome:
    key: str
    decision_id: str
    confidence: float
    actual_outcome: bool
    confidence_bin: int
    timestamp: str | None = None


@dataclass(frozen=True)
class ReliabilityBin:
    index: int
    lower_bound: float
    upper_bound: float
    count: int
    average_confidence: float | None
    accuracy: float | None
    gap: float | None


@dataclass(frozen=True)
class CalibrationReport:
    key: str
    bins: tuple[ReliabilityBin, ...]
    ece: float
    sample_count: int
    bin_count: int


@dataclass(frozen=True)
class CalibrationRecommendation:
    miscalibrated: bool
    action: str
    current_confidence_floor: float
    tuned_confidence_floor: float
    ece: float
    reason: str


def score_majority_vote(
    decision_id: str,
    reruns: list[DecisionRerun],
    *,
    consequence: float,
    config: ConfidenceGateConfig | None = None,
) -> ConfidenceGateResult:
    """Score a discrete decision from repeated model runs."""
    if not 3 <= len(reruns) <= 5:
        raise ValueError("majority-vote confidence requires 3 to 5 reruns")
    _assert_unit("consequence", consequence)

    cfg = config or ConfidenceGateConfig()
    selected, winning_count = Counter(rerun.decision for rerun in reruns).most_common(1)[0]
    confidence = winning_count / len(reruns)
    variance = 1.0 - confidence
    diversity_ok = _has_diversity(reruns)

    return _gate_result(
        decision_id=decision_id,
        selected_decision=selected,
        confidence=confidence,
        variance=variance,
        consequence=consequence,
        method="majority_vote",
        voter_count=len(reruns),
        diversity_ok=diversity_ok,
        config=cfg,
    )


def score_logprob_decision(
    decision_id: str,
    decision: str,
    *,
    logprob_confidence: float,
    consequence: float,
    config: ConfidenceGateConfig | None = None,
) -> ConfidenceGateResult:
    """Score a discrete decision using a caller-provided 0-1 logprob confidence."""
    _assert_unit("logprob_confidence", logprob_confidence)
    _assert_unit("consequence", consequence)
    cfg = config or ConfidenceGateConfig()

    return _gate_result(
        decision_id=decision_id,
        selected_decision=decision,
        confidence=logprob_confidence,
        variance=0.0,
        consequence=consequence,
        method="logprob",
        voter_count=1,
        diversity_ok=True,
        config=cfg,
    )


def record_confidence_outcome(
    store_path: str | Path,
    *,
    key: str,
    decision_id: str,
    confidence: float,
    actual_outcome: bool,
    bin_count: int = DEFAULT_CALIBRATION_BINS,
) -> ConfidenceOutcome:
    """Append one labeled confidence outcome to a durable JSONL calibration store."""
    _assert_unit("confidence", confidence)
    if bin_count <= 0:
        raise ValueError("bin_count must be positive")

    outcome = ConfidenceOutcome(
        key=key,
        decision_id=decision_id,
        confidence=confidence,
        actual_outcome=bool(actual_outcome),
        confidence_bin=_confidence_bin(confidence, bin_count),
        timestamp=datetime.now(UTC).isoformat(),
    )
    path = Path(store_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(outcome.__dict__, sort_keys=True) + "\n")
    return outcome


def load_confidence_outcomes(store_path: str | Path, *, key: str | None = None) -> list[ConfidenceOutcome]:
    """Load persisted confidence outcomes, optionally filtering to one accumulation key."""
    path = Path(store_path)
    if not path.exists():
        return []

    outcomes: list[ConfidenceOutcome] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            if key is not None and row.get("key") != key:
                continue
            confidence = float(row["confidence"])
            _assert_unit("confidence", confidence)
            outcomes.append(
                ConfidenceOutcome(
                    key=str(row["key"]),
                    decision_id=str(row["decision_id"]),
                    confidence=confidence,
                    actual_outcome=bool(row["actual_outcome"]),
                    confidence_bin=int(row["confidence_bin"]),
                    timestamp=row.get("timestamp"),
                )
            )
    return outcomes


def build_reliability_report(
    outcomes: Iterable[ConfidenceOutcome],
    *,
    key: str = "default",
    bin_count: int = DEFAULT_CALIBRATION_BINS,
) -> CalibrationReport:
    """Compute reliability-diagram bins and Expected Calibration Error."""
    if bin_count <= 0:
        raise ValueError("bin_count must be positive")

    grouped: list[list[ConfidenceOutcome]] = [[] for _ in range(bin_count)]
    for outcome in outcomes:
        _assert_unit("confidence", outcome.confidence)
        grouped[_confidence_bin(outcome.confidence, bin_count)].append(outcome)

    bins: list[ReliabilityBin] = []
    total = sum(len(rows) for rows in grouped)
    ece = 0.0
    for index, rows in enumerate(grouped):
        lower = index / bin_count
        upper = (index + 1) / bin_count
        if not rows:
            bins.append(ReliabilityBin(index, lower, upper, 0, None, None, None))
            continue

        avg_confidence = sum(row.confidence for row in rows) / len(rows)
        accuracy = sum(1 for row in rows if row.actual_outcome) / len(rows)
        gap = abs(accuracy - avg_confidence)
        ece += (len(rows) / total) * gap if total else 0.0
        bins.append(
            ReliabilityBin(
                index=index,
                lower_bound=lower,
                upper_bound=upper,
                count=len(rows),
                average_confidence=round(avg_confidence, 6),
                accuracy=round(accuracy, 6),
                gap=round(gap, 6),
            )
        )

    return CalibrationReport(
        key=key,
        bins=tuple(bins),
        ece=round(ece, 6),
        sample_count=total,
        bin_count=bin_count,
    )


def render_reliability_diagram(report: CalibrationReport) -> str:
    """Render the reliability diagram as a compact Markdown table."""
    lines = [
        f"# Reliability Diagram - {report.key}",
        "",
        f"Samples: {report.sample_count}",
        f"ECE: {report.ece:.6f}",
        "",
        "| Bin | Count | Avg confidence | Accuracy | Gap |",
        "|---:|---:|---:|---:|---:|",
    ]
    for item in report.bins:
        label = f"{item.lower_bound:.1f}-{item.upper_bound:.1f}"
        avg = "-" if item.average_confidence is None else f"{item.average_confidence:.3f}"
        acc = "-" if item.accuracy is None else f"{item.accuracy:.3f}"
        gap = "-" if item.gap is None else f"{item.gap:.3f}"
        lines.append(f"| {label} | {item.count} | {avg} | {acc} | {gap} |")
    return "\n".join(lines) + "\n"


def recommend_confidence_floor(
    report: CalibrationReport,
    *,
    current_floor: float = DEFAULT_CONFIDENCE_FLOOR,
    ece_threshold: float = DEFAULT_ECE_THRESHOLD,
    target_accuracy: float = DEFAULT_CONFIDENCE_FLOOR,
) -> CalibrationRecommendation:
    """Retune the SPEC-098 confidence floor when observed calibration is poor."""
    _assert_unit("current_floor", current_floor)
    _assert_unit("ece_threshold", ece_threshold)
    _assert_unit("target_accuracy", target_accuracy)

    if report.ece <= ece_threshold:
        return CalibrationRecommendation(
            miscalibrated=False,
            action="keep_floor",
            current_confidence_floor=current_floor,
            tuned_confidence_floor=current_floor,
            ece=report.ece,
            reason=f"ECE {report.ece:.6f} is within threshold {ece_threshold:.6f}",
        )

    tuned = _derive_tuned_floor(report, target_accuracy)
    return CalibrationRecommendation(
        miscalibrated=True,
        action="retune_floor",
        current_confidence_floor=current_floor,
        tuned_confidence_floor=tuned,
        ece=report.ece,
        reason=(
            f"ECE {report.ece:.6f} exceeds threshold {ece_threshold:.6f}; "
            f"retune floor to first bin reaching {target_accuracy:.2f} observed accuracy"
        ),
    )


def _gate_result(
    *,
    decision_id: str,
    selected_decision: str,
    confidence: float,
    variance: float,
    consequence: float,
    method: str,
    voter_count: int,
    diversity_ok: bool,
    config: ConfidenceGateConfig,
) -> ConfidenceGateResult:
    reasons: list[str] = []
    if not diversity_ok:
        reasons.append("rerun_diversity_missing")
    if confidence < config.confidence_floor:
        reasons.append("confidence_below_floor")
    if variance > config.variance_bound:
        reasons.append("variance_above_bound")

    material_consequence = consequence >= config.consequence_floor
    needs_escalation = material_consequence and bool(reasons)

    return ConfidenceGateResult(
        decision_id=decision_id,
        selected_decision=selected_decision,
        confidence=confidence,
        variance=variance,
        consequence=consequence,
        method=method,
        voter_count=voter_count,
        diversity_ok=diversity_ok,
        needs_escalation=needs_escalation,
        reasons=tuple(reasons),
    )


def _has_diversity(reruns: list[DecisionRerun]) -> bool:
    signatures = {(rerun.model, rerun.seed, rerun.temperature) for rerun in reruns}
    return len(signatures) > 1


def _confidence_bin(confidence: float, bin_count: int) -> int:
    return min(int(confidence * bin_count), bin_count - 1)


def _derive_tuned_floor(report: CalibrationReport, target_accuracy: float) -> float:
    non_empty = [item for item in report.bins if item.count and item.accuracy is not None]
    for item in non_empty:
        if item.accuracy >= target_accuracy:
            return round(item.lower_bound, 6)
    return 1.0


def _assert_unit(name: str, value: float) -> None:
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"{name} must be between 0 and 1")



def bind_parent_confidence_result(result: ConfidenceGateResult | None) -> dict | None:
    """Bind an existing parent-produced decision without rescoring or clearing its hold.

    A JSON proposal or a Boolean is not a scored result. This is custody of an
    existing gate output, not authentication of model measurements or a new
    human approval mechanism. Original scoring/configuration semantics remain.
    """
    if result is None:
        return None
    if (type(result) is not ConfidenceGateResult or type(result.needs_escalation) is not bool
            or type(result.diversity_ok) is not bool or type(result.voter_count) is not int or result.voter_count < 1
            or any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1
                   for value in (result.confidence, result.variance, result.consequence))
            or any(not isinstance(value, str) or not value.strip()
                   for value in (result.decision_id, result.selected_decision, result.method))
            or not isinstance(result.reasons, tuple)
            or any(not isinstance(reason, str) or not reason for reason in result.reasons)):
        raise ValueError('confidence_parent_context_invalid')
    body = json.dumps(asdict(result), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return {'result_sha256': hashlib.sha256(body).hexdigest(), 'needs_escalation': result.needs_escalation}
