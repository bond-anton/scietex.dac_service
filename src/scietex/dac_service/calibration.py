"""Calibration math and the ``dac:calibrate`` wire contract.

A calibration run sweeps raw codes and measures each resulting output on an ADC
input of another service, then fits one affine model per run:
``measured_v(code) = step_v * code + offset_v``. The fit is absolute — it
absorbed the span's floor — so, once active, it replaces the nominal mapping in
every code-to-output conversion and inverts every ``output`` write.

This module owns the one definition of that math on the worker side: the write
handler and the poll loop convert through `devices._output_for_code`, and the
calibrate handler measures through `devices._nominal_output_for_code`. The fit
must never be fed through an active calibration — the nominal conversion is the
uncalibrated one for exactly that reason.
"""

import math
from collections.abc import Sequence

import msgspec

from scietex.hal.dac import DACChannel, DACReferenceError

__all__ = [
    "CalibrationFit",
    "CalibrationPoint",
    "DacCalibrateRequest",
    "DacCalibrateResponse",
    "fit_affine",
    "step_nominal",
]

#: Bounds a calibration request is validated against. The code range depends on
#: the part and is checked by the handler against the live channel.
MAX_CALIBRATION_POINTS: int = 256
MAX_SAMPLES_PER_POINT: int = 256
MAX_SETTLE_MS: int = 5_000


class DacCalibrateRequest(msgspec.Struct, forbid_unknown_fields=True):
    """Request payload for ``dac:calibrate``.

    ``codes`` is already resolved from the run's preset by the API: the worker
    never owns presets. ``run_id`` is the API's run row id and names the live
    progress stream. ``samples_per_point`` is forwarded to ``adc:read`` as
    ``samples``, and ``call_timeout_s`` bounds one such call.
    """

    device_id: str
    adc_service: str
    adc_device: str
    adc_channel: int
    run_id: str
    codes: list[int]
    channel: int = 0
    settle_ms: int = 5
    samples_per_point: int = 1
    call_timeout_s: float = 15.0

    def __post_init__(self) -> None:
        if not 1 <= len(self.codes) <= MAX_CALIBRATION_POINTS:
            raise msgspec.ValidationError(f"codes must have 1..{MAX_CALIBRATION_POINTS} entries, got {len(self.codes)}")
        if any(code < 0 for code in self.codes):
            raise msgspec.ValidationError("codes must be non-negative")
        if len(set(self.codes)) != len(self.codes):
            raise msgspec.ValidationError("codes must not repeat")
        if not 1 <= self.samples_per_point <= MAX_SAMPLES_PER_POINT:
            raise msgspec.ValidationError(
                f"samples_per_point must be 1..{MAX_SAMPLES_PER_POINT}, got {self.samples_per_point}"
            )
        if not 0 <= self.settle_ms <= MAX_SETTLE_MS:
            raise msgspec.ValidationError(f"settle_ms must be 0..{MAX_SETTLE_MS}, got {self.settle_ms}")


class CalibrationPoint(msgspec.Struct, frozen=True):
    """One measured code: the nominal output and the ADC's measurement of it."""

    code: int
    nominal_v: float
    measured_v: float


class CalibrationFit(msgspec.Struct, frozen=True):
    """Least-squares affine model of one run's points.

    ``step_v`` and ``offset_v`` define ``measured_v(code)``. ``slope`` is
    ``step_v / step_nominal``, informational only. The residuals describe how
    well the affine model tracks the hardware; they are not used to apply it.
    """

    slope: float
    step_v: float
    offset_v: float
    r2: float
    max_abs_residual_v: float
    rms_residual_v: float
    n_points: int


class DacCalibrateResponse(msgspec.Struct, frozen=True):
    """Result payload of a ``dac:calibrate`` task.

    ``code_before`` is the code the sweep found on the channel and restored
    afterwards; ``restored`` is ``False`` when that restore failed. ``stopped``
    marks a run the operator stopped early: it is still a success and carries
    the points collected up to the stop. ``fit`` is ``None`` when the points do
    not clear the two-distinct-code minimum — which is exactly what a stop
    after one point leaves — or describe a non-physical (non-increasing)
    transfer function.
    """

    device_id: str
    channel: int
    code_before: int
    restored: bool
    points: list[CalibrationPoint]
    fit: CalibrationFit | None
    stopped: bool = False


def step_nominal(channel: DACChannel) -> float:
    """Volts per code of the channel's nominal span, before any calibration.

    Args:
        channel: A HAL channel of the part being calibrated.

    Returns:
        ``(reference - lower_bound) / max_code``.

    Raises:
        DACReferenceError: The channel has no reference, so it has no full scale.
        ValueError: The part reports a non-positive ``max_code``.
    """
    reference = channel.reference
    if reference is None:
        raise DACReferenceError(f"Channel {channel.index} has no reference configured")
    if channel.max_code <= 0:
        raise ValueError(f"Channel {channel.index} has max_code {channel.max_code}, expected positive")
    return (reference - channel.lower_bound) / channel.max_code


def _linear_fit(xs: Sequence[float], ys: Sequence[float]) -> tuple[float, float, float] | None:
    """Least-squares ``y = a*x + b``; ``None`` when x has no variance.

    Returns:
        ``(a, b, mean_y)``, or ``None`` when every x is identical.
    """
    count = float(len(xs))
    if not xs:
        return None
    sum_x = sum(xs)
    sum_y = sum(ys)
    sum_xx = sum(x * x for x in xs)
    sum_xy = sum(x * y for x, y in zip(xs, ys, strict=True))
    denominator = count * sum_xx - sum_x * sum_x
    if denominator <= 0:
        return None
    a = (count * sum_xy - sum_x * sum_y) / denominator
    b = (sum_y - a * sum_x) / count
    return a, b, sum_y / count


def fit_affine(points: Sequence[CalibrationPoint]) -> CalibrationFit | None:
    """Fit the absolute affine model ``measured_v = step_v * code + offset_v``.

    The nominal step used for ``slope`` is recovered from the points' own
    ``nominal_v`` column, so the fit needs nothing but the points and stays
    correct for any span. A fit whose ``step_v`` is not positive is rejected:
    a flat or inverted transfer function cannot be inverted back into a code, so
    it must never become an active model.

    Args:
        points: Measured points of one run. Order is irrelevant.

    Returns:
        The fit, or ``None`` when the points have fewer than two distinct codes
        or describe a non-physical transfer function.
    """
    if len({point.code for point in points}) < 2:
        return None
    codes = [float(point.code) for point in points]
    measured = [point.measured_v for point in points]
    nominal = [point.nominal_v for point in points]

    measured_fit = _linear_fit(codes, measured)
    nominal_fit = _linear_fit(codes, nominal)
    if measured_fit is None or nominal_fit is None:
        return None
    step_v, offset_v, mean_measured = measured_fit
    nominal_step = nominal_fit[0]
    if step_v <= 0 or nominal_step <= 0:
        return None

    residuals = [y - (step_v * x + offset_v) for x, y in zip(codes, measured, strict=True)]
    sum_squares = sum(residual * residual for residual in residuals)
    total_squares = sum((y - mean_measured) ** 2 for y in measured)
    r2 = 1.0 - sum_squares / total_squares if total_squares > 0 else 1.0
    return CalibrationFit(
        slope=step_v / nominal_step,
        step_v=step_v,
        offset_v=offset_v,
        r2=r2,
        max_abs_residual_v=max(abs(residual) for residual in residuals),
        rms_residual_v=math.sqrt(sum_squares / len(points)),
        n_points=len(points),
    )
