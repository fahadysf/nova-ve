"""Versioned netem options shared by link control and the host adapter."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

ADVANCED_IMPAIRMENT_VERSION = 1
DEFAULT_QUEUE_LIMIT_PACKETS = 1000
MAX_QUEUE_LIMIT_PACKETS = 100_000
JitterDistribution = Literal["default", "uniform", "normal", "pareto", "paretonormal"]


def _hundredths(value: float) -> float:
    if round(value, 2) != value:
        raise ValueError("use at most two decimal places")
    return value


def _integer_version(value: object) -> object:
    if type(value) is not int:
        raise ValueError("use an integer impairment settings version")
    return value


_Percent = Annotated[
    float, Field(strict=True, ge=0, le=100, allow_inf_nan=False), AfterValidator(_hundredths)
]
_PositivePercent = Annotated[_Percent, Field(gt=0)]
_Version = Annotated[Literal[1], BeforeValidator(_integer_version)]


class ObservedBurstLoss(BaseModel):
    """The four Gilbert–Elliott probabilities, in percent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enter_pct: _Percent
    exit_pct: _Percent
    bad_loss_pct: _Percent
    good_loss_pct: _Percent


class BurstLoss(ObservedBurstLoss):
    exit_pct: _PositivePercent


class AdvancedImpairment(BaseModel):
    """Desired advanced netem options, with zero disabling each numeric option."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: _Version = ADVANCED_IMPAIRMENT_VERSION
    jitter_distribution: JitterDistribution = "default"
    jitter_correlation_pct: _Percent = 0
    loss_correlation_pct: _Percent = 0
    burst_loss: BurstLoss | None = None
    duplicate_pct: _Percent = 0
    corrupt_pct: _Percent = 0
    reorder_pct: _Percent = 0
    queue_limit_packets: Annotated[int, Field(strict=True, ge=0, le=MAX_QUEUE_LIMIT_PACKETS)] = 0

    @property
    def active(self) -> bool:
        return self != AdvancedImpairment()

    def validate_dependencies(self, *, delay_ms: int, jitter_ms: int, loss_pct: int) -> None:
        if not jitter_ms and (self.jitter_distribution != "default" or self.jitter_correlation_pct):
            raise ValueError("Jitter distribution and correlation require positive jitter.")
        if self.loss_correlation_pct and (not loss_pct or self.burst_loss is not None):
            raise ValueError("Loss correlation requires positive random loss.")
        if self.reorder_pct and not delay_ms:
            raise ValueError("Reordering requires positive delay.")


class ObservedAdvancedImpairment(BaseModel):
    """Netem readback. A missing numeric value means it could not be read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: _Version
    jitter_distribution: JitterDistribution | None
    jitter_correlation_pct: _Percent | None
    loss_correlation_pct: _Percent | None
    burst_loss: ObservedBurstLoss | None
    duplicate_pct: _Percent | None
    corrupt_pct: _Percent | None
    reorder_pct: _Percent | None
    queue_limit_packets: Annotated[int, Field(strict=True, ge=0)] | None
