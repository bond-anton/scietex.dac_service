"""``dac:write`` data-plane task: set one channel by value, code or output.

The request carries exactly one of ``value``, ``code`` and ``output``. A code
goes through the HAL's raw-code path, which validates the range, and bypasses
the fit's inversion: a raw code names the register value, not a target output.
A ``value`` is the same register quantity carried as a float; the worker rounds
it half away from zero and writes it through the raw-code path, so no client
has to round. An output is inverted through the channel's active fit when one
is configured, and through the HAL's affine, clamped path otherwise, so a value
slightly beyond the span writes the span's end instead of being rejected.

The response pairs the realized output with ``calibrated``: whether an active
fit produced those volts or the nominal register span did. A consumer that only
consumes volts reads the pair and never inspects the code or the fit. It also
reports ``requested_code``, the code the caller asked for before any clamp, and
``clamped``, whether a range clamp moved the realized code away from it — so a
consumer displays what happened instead of deriving it from the request.

A write is refused while a calibration sweep owns the channel: the sweep both
drives the code and restores it, so a concurrent write would corrupt the
measurement or be silently undone. After a successful write the result is also
recorded in the registry's last-written cache and reported to the poller, which
publishes one immediate reading to the channel's stream and updates the
telemetry snapshot — the UI reflects the setpoint without waiting for the next
tick.
"""

import logging
import math
from decimal import ROUND_HALF_UP, Decimal
from typing import ClassVar

import msgspec

from scietex.service.task_handler import (
    TaskCapabilities,
    TaskData,
    TaskHandler,
    TaskHandlerContext,
    TaskResult,
)

from ..devices import (
    ChannelCalibrating,
    DacDeviceRegistry,
    _code_for_output,
    _output_for_code,
    _requested_code_for_output,
    calibration_applies,
    read_cached_channel,
)
from ..poller import DacPoller
from ._request import decode_request, error_result, ok_result, require_exactly_one

_LOG = logging.getLogger(__name__)

#: Task name for a single-channel write.
DAC_WRITE_TASK_NAME = "dac:write"


def _round_code(value: float) -> int:
    """Round a fractional raw code to the nearest integer, half away from zero.

    ``Decimal`` on the exact binary value keeps the tie rule honest, where
    Python's banker's ``round`` would send ``100.5`` down to ``100``.
    """
    if not math.isfinite(value):
        raise msgspec.ValidationError(f"value must be finite, got {value!r}")
    return int(Decimal(value).to_integral_value(rounding=ROUND_HALF_UP))


class DacWriteRequest(msgspec.Struct, forbid_unknown_fields=True):
    """Request payload for ``dac:write``.

    Args:
        device_id: Device to write.
        channel: Output channel index.
        code: Raw code to write, mutually exclusive with ``value`` and
            ``output``.
        value: Raw code carried as a float, rounded half away from zero and
            written like ``code``; mutually exclusive with ``code`` and
            ``output``.
        output: Scaled output in the channel's unit, mutually exclusive with
            ``code`` and ``value``.
    """

    device_id: str
    channel: int = 0
    value: float | None = None
    code: int | None = None
    output: float | None = None


class DacWriteResponse(msgspec.Struct, frozen=True):
    """Result payload of a ``dac:write`` task.

    Args:
        device_id: Device that was written.
        channel: Index that was written.
        code: Raw code the channel holds after the write.
        requested_code: Code the caller asked for before any clamp: ``code``,
            or ``value`` rounded half away from zero, or the code an ``output``
            implies. ``None`` when an uncalibrated channel has no reference to
            invert, which cannot be a successful write.
        clamped: Whether the realized ``code`` differs from ``requested_code``
            because the range clamp moved it. The raw-code paths reject an
            out-of-range code instead of clamping it.
        output: Output in the channel's unit. It is computed from the code and
            the active fit without a register read, so it is ``None`` only when
            an uncalibrated channel has no reference.
        calibrated: Whether an active fit produced ``output``. ``False`` means
            the nominal register span did — no fit is configured, or the
            configured one is corrupt. The caller reads this instead of
            re-deriving the choice from a configuration it does not own.
        unit: Output unit symbol the channel drives.
        max_code: Largest raw code the channel accepts.
    """

    device_id: str
    channel: int
    code: int
    requested_code: int | None
    clamped: bool
    output: float | None
    calibrated: bool
    unit: str
    max_code: int


class DacWriteHandler(TaskHandler):
    """Handle ``dac:write`` on the data lane."""

    control: ClassVar[bool] = False

    def __init__(
        self,
        name: str,
        context: TaskHandlerContext,
        *,
        devices: DacDeviceRegistry,
        poller: DacPoller | None = None,
    ) -> None:
        """Initialize the handler.

        Args:
            name: Human-readable name for this handler instance.
            context: Narrow context provided by the owning processor.
            devices: Shared registry injected by the worker, so the handler
                sees live rebuilds instead of a startup snapshot.
            poller: Poll loop owner that publishes the immediate reading and
                keeps the telemetry snapshot current. Omitted only by unit
                tests that exercise the write path without a stream client.
        """
        super().__init__(name, context)
        self._devices = devices
        self._poller = poller

    @property
    def supported_tasks(self) -> list[str]:
        """Task types this handler serves."""
        return [DAC_WRITE_TASK_NAME]

    async def handle(self, task_data: TaskData, *, capabilities: TaskCapabilities) -> TaskResult:
        """Write one channel and report the state it ended in."""
        try:
            request = decode_request(task_data, DacWriteRequest)
            require_exactly_one(request, "value", "code", "output")
            channel = self._devices.channel(request.device_id, request.channel)
            if self._devices.is_calibrating(request.device_id, request.channel):
                raise ChannelCalibrating(request.device_id, request.channel)
            calibration = self._devices.calibration(request.device_id, request.channel)
            fit = calibration if calibration_applies(calibration) else None
            if request.code is not None:
                requested_code = request.code
            elif request.value is not None:
                requested_code = _round_code(request.value)
            else:
                requested_code = None
            if requested_code is not None:
                channel.value = requested_code
                # The raw path rejects an out-of-range code, so a successful
                # write realized exactly the requested code: it never clamps.
                clamped = False
            else:
                output_value = request.output
                assert output_value is not None, "require_exactly_one guarantees an output target"
                if fit is not None:
                    channel.value = _code_for_output(channel, output_value, fit)
                else:
                    if calibration is not None:
                        # A corrupt model must not brick the channel: report it
                        # and fall back to the nominal span rather than divide
                        # by a non-positive step.
                        _LOG.warning(
                            "Device %s[%d]: calibration step_v=%r is not positive; using the nominal span",
                            request.device_id,
                            request.channel,
                            calibration.step_v,
                        )
                    channel.output = output_value
                # Derived after the write so a span the HAL rejects cannot be
                # divided here and misreported as an I/O failure.
                requested_code = _requested_code_for_output(channel, output_value, fit)
                clamped = requested_code is not None and requested_code != channel.value
            # `DACChannel.value` asks the bus only on a readable part; a
            # write-only part returns the code cached by the write above
            # (scietex/hal/dac/channel.py:125-136), so this is bus-free there.
            code = channel.value
            # The fit (or the nominal span) is applied here instead of reading
            # `DACChannel.output`, which would ask a readable part for a second
            # bus transaction. The reported flag is read off the conversion's
            # own source, never re-derived from the configuration.
            output, source = _output_for_code(channel, code, fit)
            # A raw-code write bypasses the fit for the code, but its echoed
            # volts still come from the fit when one applies, so the flag
            # describes the echo, not the request form.
            calibrated = source == "calibrated"
        except Exception as exc:
            return error_result(exc)
        self._devices.record_write(request.device_id, request.channel, code, output)
        if self._poller is not None:
            # The write cache now holds the code, so the shared cache accessor
            # recomputes the output from the live span with no bus traffic.
            reading = await read_cached_channel(self._devices, request.device_id, request.channel)
            if reading is not None:
                await self._poller.publish_reading(request.device_id, request.channel, reading)
        return ok_result(
            DacWriteResponse(
                device_id=request.device_id,
                channel=request.channel,
                code=code,
                requested_code=requested_code,
                clamped=clamped,
                output=output,
                calibrated=calibrated,
                unit=str(channel.unit),
                max_code=channel.max_code,
            )
        )
