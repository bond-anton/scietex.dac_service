"""``dac:calibrate`` data-plane task: sweep one channel and fit one affine model.

A sweep owns the channel for its whole run: it drives raw codes, waits for the
output to settle, measures it on an ADC input of another service, and restores
the code it found on the way in. The measured points are the run's result; the
live stream is only the chart, so a failed stream write is logged and never
raised.

Each point's nominal column comes from `devices._nominal_output_for_code`, never
from the dispatching `_output_for_code`: the fit describes the physical span, so
an active model on this very channel must not scale the data that is meant to
replace it.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, ClassVar

import msgspec
from glide import ConnectionError as GlideConnectionError
from glide import RequestError
from glide import TimeoutError as GlideTimeoutError

from scietex.hal.dac import DACChannel
from scietex.service.task_handler import (
    TaskCapabilities,
    TaskData,
    TaskHandler,
    TaskHandlerContext,
    TaskResult,
)
from scietex.service.valkey import ServiceTaskClient, ServiceTaskError, ServiceTaskTimeout
from scietex.service.valkey._glide import StreamAddOptions, TrimByMaxLen

from ..calibration import (
    MAX_CALIBRATION_POINTS,
    MAX_SAMPLES_PER_POINT,
    MAX_SETTLE_MS,
    CalibrationPoint,
    DacCalibrateRequest,
    DacCalibrateResponse,
    fit_affine,
    step_nominal,
)
from ..devices import DacDeviceRegistry, _nominal_output_for_code, _output_for_code
from ._request import decode_request, error_result, ok_result

_LOG = logging.getLogger(__name__)

#: Task name for a calibration sweep.
DAC_CALIBRATE_TASK_NAME = "dac:calibrate"

#: Task verb the sweep calls on the ADC service. A literal, not an import: the
#: ADC package is a peer service, never a dependency.
ADC_READ_TASK_NAME = "adc:read"

#: Live progress stream template. Frozen contract: the API's stream reader
#: builds the same key, so nothing type-checks across that boundary.
CALIBRATION_STREAM_TEMPLATE: str = "scietex:{service}:calibration:{run_id}"

#: Cooperative stop flag, one segment past the run's stream. The API writes it
#: when the operator stops a run; the sweep reads it between points. It is never
#: deleted — the per-run segment and the writer's TTL make a stale key harmless.
CALIBRATION_STOP_TEMPLATE: str = "scietex:{service}:calibration:{run_id}:stop"

#: One retry per point after this delay; a second failure aborts the run.
RETRY_DELAY_S: float = 0.25

#: Headroom over the point count in the stream's MAXLEN, so the chart can show a
#: run's run-up without trimming a measured point.
STREAM_KEY_RESERVE: int = 16


class AdcReadCall(msgspec.Struct, frozen=True):
    """Request payload of ``adc:read``, mirroring the ADC service's struct."""

    device_id: str
    channel: int
    samples: int


class AdcReadResult(msgspec.Struct, frozen=True):
    """The slice of an ``adc:read`` response a sweep consumes."""

    voltage: float | None


def _is_retryable(exc: ServiceTaskError) -> bool:
    """Whether one ``adc:read`` failure deserves the single retry.

    A deadline is as transient as an outright failure — the peer may simply be
    busy — so it is retried too. The worker's own ``retryable`` flag decides the
    rest.
    """
    return exc.retryable or isinstance(exc, ServiceTaskTimeout)


class DacCalibrateHandler(TaskHandler):
    """Handle ``dac:calibrate`` on the data lane."""

    control: ClassVar[bool] = False

    def __init__(
        self,
        name: str,
        context: TaskHandlerContext,
        *,
        devices: DacDeviceRegistry,
        client_provider: Callable[[], Any | None],
        service_name: str,
        tasks: ServiceTaskClient | None = None,
    ) -> None:
        """Initialize the handler.

        Args:
            name: Human-readable name for this handler instance.
            context: Narrow context provided by the owning processor.
            devices: Shared registry injected by the worker, so the sweep sees
                live rebuilds instead of a startup snapshot.
            client_provider: Late-bound getter for the connected Valkey client,
                the same seam the poller uses. The sweep needs it for the
                progress stream and for ``adc:read``.
            service_name: This worker's service name; it names the stream.
            tasks: Cross-service task client. Built from ``client_provider``
                when omitted; tests inject a recording double.
        """
        super().__init__(name, context)
        self._devices = devices
        self._client_provider = client_provider
        self._service_name = service_name
        self._tasks = ServiceTaskClient(client_provider) if tasks is None else tasks

    @property
    def supported_tasks(self) -> list[str]:
        """Task types this handler serves."""
        return [DAC_CALIBRATE_TASK_NAME]

    async def handle(self, task_data: TaskData, *, capabilities: TaskCapabilities) -> TaskResult:
        """Sweep one channel, then report every point and the fit over them."""
        try:
            request = decode_request(task_data, DacCalibrateRequest)
            response = await self._sweep(request, capabilities)
        except Exception as exc:
            return error_result(exc)
        return ok_result(response)

    async def _sweep(self, request: DacCalibrateRequest, capabilities: TaskCapabilities) -> DacCalibrateResponse:
        """Own the channel for one sweep and leave it as it was found."""
        async with self._devices.calibration_guard(request.device_id, request.channel):
            channel = self._devices.channel(request.device_id, request.channel)
            self._validate(request, channel)
            # A point's nominal column needs a defined volts-per-code span; this
            # raises DACReferenceError before the first write.
            step_nominal(channel)
            code_before = channel.value
            points: list[CalibrationPoint] = []
            stopped = False
            try:
                for index, code in enumerate(request.codes):
                    # Between points the channel is free for a moment, so a stop
                    # costs at most the point in flight, never the collected ones.
                    if await self._stop_requested(request):
                        stopped = True
                        break
                    channel.value = code
                    self._record(request, channel, code)
                    await self._sleep(request.settle_ms / 1000)
                    measured_v = await self._measure(request)
                    # Nominal span, never the active fit: the run measures the
                    # mapping it is about to replace.
                    nominal_v = _nominal_output_for_code(channel, code)
                    assert nominal_v is not None, "step_nominal() proved the span is defined"
                    point = CalibrationPoint(code=code, nominal_v=nominal_v, measured_v=measured_v)
                    points.append(point)
                    await self._publish_point(request, index, point)
                    await capabilities.report_progress(2 + 96 * (index + 1) / len(request.codes))
            finally:
                restored = self._restore(request, code_before)
        if stopped:
            _LOG.info(
                "Calibration %s stopped after %d of %d points",
                request.run_id,
                len(points),
                len(request.codes),
            )
        return DacCalibrateResponse(
            device_id=request.device_id,
            channel=request.channel,
            code_before=code_before,
            restored=restored,
            points=points,
            fit=fit_affine(points),
            stopped=stopped,
        )

    @staticmethod
    async def _sleep(delay: float) -> None:
        """Wait for the output to settle; a seam so tests drive the sweep."""
        await asyncio.sleep(delay)

    def _validate(self, request: DacCalibrateRequest, channel: DACChannel) -> None:
        """Reject a sweep that could not produce a usable run.

        The request struct already constrains the shape; this checks the bounds
        against the part actually being swept, which the struct cannot know.

        Raises:
            msgspec.ValidationError: The code list, sample count, or settle
                time is outside the supported bounds.
        """
        if not 1 <= len(request.codes) <= MAX_CALIBRATION_POINTS:
            raise msgspec.ValidationError(f"codes must have 1..{MAX_CALIBRATION_POINTS} entries, got {len(request.codes)}")
        if len(set(request.codes)) != len(request.codes):
            raise msgspec.ValidationError("codes must not repeat")
        out_of_range = [code for code in request.codes if not 0 <= code <= channel.max_code]
        if out_of_range:
            raise msgspec.ValidationError(f"codes {out_of_range} are outside 0..{channel.max_code}")
        if not 1 <= request.samples_per_point <= MAX_SAMPLES_PER_POINT:
            raise msgspec.ValidationError(
                f"samples_per_point must be 1..{MAX_SAMPLES_PER_POINT}, got {request.samples_per_point}"
            )
        if not 0 <= request.settle_ms <= MAX_SETTLE_MS:
            raise msgspec.ValidationError(f"settle_ms must be 0..{MAX_SETTLE_MS}, got {request.settle_ms}")

    def _record(self, request: DacCalibrateRequest, channel: DACChannel, code: int) -> None:
        """Cache the swept code so telemetry describes the live output mid-run."""
        self._devices.record_write(
            request.device_id,
            request.channel,
            code,
            _output_for_code(channel, code, self._devices.calibration(request.device_id, request.channel)),
        )

    async def _measure(self, request: DacCalibrateRequest) -> float:
        """Read the settled output once, retrying one transient failure.

        Raises:
            ServiceTaskError: ``adc:read`` failed twice, aborting the run.
            msgspec.ValidationError: The ADC channel reports no voltage, so a
                point has no meaning.
            msgspec.DecodeError: The ADC service answered with a foreign payload.
        """
        call = AdcReadCall(
            device_id=request.adc_device,
            channel=request.adc_channel,
            samples=request.samples_per_point,
        )
        payload = msgspec.json.encode(call)
        try:
            raw = await self._tasks.call(
                request.adc_service,
                ADC_READ_TASK_NAME,
                payload,
                timeout=request.call_timeout_s,
            )
        except ServiceTaskError as exc:
            if not _is_retryable(exc):
                raise
            _LOG.warning("Calibration %s: adc:read failed (%s); retrying once", request.run_id, exc)
            await self._sleep(RETRY_DELAY_S)
            raw = await self._tasks.call(
                request.adc_service,
                ADC_READ_TASK_NAME,
                payload,
                timeout=request.call_timeout_s,
            )
        result = msgspec.json.decode(raw, type=AdcReadResult)
        if result.voltage is None:
            raise msgspec.ValidationError(
                f"ADC {request.adc_service}/{request.adc_device}[{request.adc_channel}] has no reference voltage"
            )
        return result.voltage

    async def _stop_requested(self, request: DacCalibrateRequest) -> bool:
        """Whether the API asked this run to stop.

        A broken Valkey link reads as "not stopped": the points already collected
        are worth more than the operator's request, and the sweep must never be
        aborted by the very channel it reports through.
        """
        client = self._client_provider()
        if client is None:
            return False
        key = CALIBRATION_STOP_TEMPLATE.format(service=self._service_name, run_id=request.run_id)
        try:
            value = await client.get(key)
        except (GlideConnectionError, RequestError, GlideTimeoutError) as exc:
            _LOG.warning("Failed to read the stop key of calibration %s: %s", request.run_id, exc)
            return False
        except Exception:
            # An unknown client failure is still not a reason to lose the run.
            _LOG.warning("Failed to read the stop key of calibration %s", request.run_id, exc_info=True)
            return False
        return value is not None

    async def _publish_point(self, request: DacCalibrateRequest, index: int, point: CalibrationPoint) -> None:
        """Append one point to the run's live stream.

        The trim is exact (``MAXLEN``, not ``MAXLEN ~``): an approximate trim may
        drop a point in the middle of a run, and the chart would show a hole for
        a run that is otherwise complete. A failed write is logged, never raised:
        the stream is the chart, the result payload is the run.
        """
        client = self._client_provider()
        if client is None:
            return
        key = CALIBRATION_STREAM_TEMPLATE.format(service=self._service_name, run_id=request.run_id)
        try:
            await client.xadd(
                key,
                [
                    (b"seq", str(index).encode()),
                    (b"code", str(point.code).encode()),
                    (b"nominal_v", f"{point.nominal_v:.6f}".encode()),
                    (b"measured_v", f"{point.measured_v:.6f}".encode()),
                    (b"ts", str(int(time.time() * 1000)).encode()),
                ],
                StreamAddOptions(trim=TrimByMaxLen(exact=True, threshold=len(request.codes) + STREAM_KEY_RESERVE)),
            )
        except (GlideConnectionError, RequestError, GlideTimeoutError) as exc:
            _LOG.warning("Failed to publish calibration point %d of run %s: %s", index, request.run_id, exc)

    def _restore(self, request: DacCalibrateRequest, code_before: int) -> bool:
        """Put the found code back on the live channel object.

        The channel is re-resolved through the registry: a config apply during
        the sweep may have replaced the device objects the loop holds, and the
        stale object would take the write while the live part kept the last
        swept code. A failure is logged and reported as ``restored=False``
        rather than raised, so it cannot mask the error that aborted the run.
        """
        try:
            channel = self._devices.channel(request.device_id, request.channel)
            channel.value = code_before
            self._record(request, channel, code_before)
        except Exception:
            _LOG.exception(
                "Failed to restore %s[%d] to code %d after calibration %s",
                request.device_id,
                request.channel,
                code_before,
                request.run_id,
            )
            return False
        return True
