"""Calibrated, pinned judge configuration for graded evals."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class JudgeSampling:
    temperature: float
    top_p: float
    top_k: int
    stop: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "temperature": self.temperature,
            "top_p": self.top_p,
            "top_k": self.top_k,
            "stop": list(self.stop),
        }


@dataclass(frozen=True)
class JudgeConfig:
    model_id: str
    prompt: str
    sampling: JudgeSampling
    preferred_scoring_mode: str = "classification"
    numerical_scale: tuple[int, int] = (1, 5)
    calibration_note: str = (
        "AIE defaults: prefer classification over numerical scoring; if numerical "
        "is required use discrete 1-5; few-shot examples can improve consistency, "
        "but consistency != accuracy."
    )

    def pinned_tuple(self) -> dict:
        """Return the model+prompt+sampling tuple and stable content hashes."""
        prompt_hash = hashlib.sha256(self.prompt.encode("utf-8")).hexdigest()
        payload = {
            "model_id": self.model_id,
            "prompt_sha256": prompt_hash,
            "sampling": self.sampling.as_dict(),
        }
        tuple_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return {**payload, "tuple_sha256": tuple_hash}


@dataclass(frozen=True)
class LocalRubric:
    criterion: str
    rubric: str
    labels: Mapping[int, str]


def validate_local_rubrics(rubrics: list[LocalRubric]) -> None:
    """Require criterion-local semantics instead of trusting shared metric names."""
    if not rubrics:
        raise ValueError("at least one explicit local rubric is required")
    for rubric in rubrics:
        if not rubric.criterion.strip() or not rubric.rubric.strip() or not rubric.labels:
            raise ValueError(f"{rubric.criterion or 'criterion'} needs an explicit local rubric")
        if any(not str(label).strip() for label in rubric.labels.values()):
            raise ValueError(f"{rubric.criterion} has an empty rubric label")


def assert_judge_change_compatible(previous: JudgeConfig, current: JudgeConfig) -> None:
    """Raise when the pinned judge tuple changes, because metrics are not comparable."""
    old_hash = previous.pinned_tuple()["tuple_sha256"]
    new_hash = current.pinned_tuple()["tuple_sha256"]
    if old_hash != new_hash:
        raise ValueError("judge tuple changed; this is a breaking metric change")
