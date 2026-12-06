"""Tests for the ``dac:`` task handlers, including the calibration sweep."""

import asyncio
import logging
from uuid import uuid4

import msgspec
import pytest
from conftest import RecordingStreamClient
from glide import RequestError

from scietex.dac_service.calibration import DacCalibrateRequest, DacCalibrateResponse, fit_affine
from scietex.dac_service.config import (
    DacCalibrationSettings,
    DacChannelSettings,
    DacDeviceSettings,
    DacServiceSettings,
)
from scietex.dac_service.devices import (
    ChannelCalibrating,
    ChannelNotFound,
    DacDeviceRegistry,
    DeviceConfigError,
    DeviceNotFound,
    DeviceOpenError,
    DeviceUnavailable,
)
from scietex.dac_service.poller import DacPoller
from scietex.dac_service.task_handlers import (
    DAC_CALIBRATE_TASK_NAME,
    DAC_CONFIGURE_TASK_NAME,
    DAC_LIST_TASK_NAME,
    DAC_READ_TASK_NAME,
    DAC_STATUS_TASK_NAME,
    DAC_WRITE_TASK_NAME,
    DacCalibrateHandler,
    DacChannelState,
    DacConfigureHandler,
    DacConfigureResponse,
    DacListHandler,
    DacListResponse,
    DacReadHandler,
    DacReadResponse,
    DacStatusHandler,
    DacStatusResponse,
    DacWriteHandler,
    DacWriteResponse,
)
from scietex.dac_service.task_handlers._request import ConfigureUnsupported, error_result
from scietex.dac_service.task_handlers.write import _round_code
from scietex.hal.dac import (
    DACCodeError,
    DACError,
    DACOutputDisabledError,
    DACReadbackError,
    DACReferenceError,
    DACStrobeError,
)
from scietex.hal.spi import TransportClosed, TransportError
from scietex.service.task_handler import TaskCapabilities, TaskData, TaskHandlerContext
from scietex.service.valkey import ServiceTaskError


def _context() -> TaskHandlerContext:
    return TaskHandlerContext(service_name="test", instance_id="inst", logger=logging.getLogger("test"))


def _capabilities() -> TaskCapabilities:
    async def _noop(_task_id, _value) -> None:
        return None

    return TaskCapabilities(task_id=uuid4(), _write_progress=_noop)


def _handler(handler_class, registry: DacDeviceRegistry, **kwargs):
    return handler_class("test", _context(), devices=registry, **kwargs)


def _task(task: str, payload: bytes | str | dict | None = None) -> TaskData:
    """Build task data; a mapping is JSON-encoded, a str/bytes is passed through."""
    if isinstance(payload, dict):
        raw: bytes | str = msgspec.json.encode(payload)
    else:
        raw = payload if payload is not None else b""
    return TaskData(task_id=str(uuid4()), task=task, payload=raw)


def _json(payload: dict) -> bytes:
    return msgspec.json.encode(payload)


def _registry(settings: DacServiceSettings) -> DacDeviceRegistry:
    registry = DacDeviceRegistry(logging.getLogger("test.dac_service.handlers"))
    registry.rebuild(settings)
    return registry


def _decode(result, response_type):
    assert result.status == "success"
    return msgspec.json.decode(result.payload, type=response_type)


def _device(registry: DacDeviceRegistry, device_id: str = "dac0"):
    """Return the open fake device so a test can script its channels."""
    return registry.get(device_id)


def test_error_result_maps_the_dac_taxonomy() -> None:
    """Every exception family maps to its wire code and retry policy."""
    cases = [
        (DeviceNotFound("missing"), "DEVICE_NOT_FOUND", False),
        (ChannelNotFound("dac0[9]"), "CHANNEL_NOT_FOUND", False),
        (DeviceUnavailable("dac0", "SPI bus is gone"), "DEVICE_UNAVAILABLE", True),
        (DeviceOpenError("dac0", OSError("gone")), "DEVICE_UNAVAILABLE", True),
        (DACReadbackError("write-only"), "DAC_READBACK_ERROR", False),
        (DACOutputDisabledError("disabled"), "DAC_OUTPUT_DISABLED", False),
        (DACCodeError("out of range"), "DAC_CODE_OUT_OF_RANGE", False),
        (DACReferenceError("no reference"), "DAC_REFERENCE_ERROR", False),
        (DACStrobeError("no strobe"), "DAC_STROBE_ERROR", True),
        (TransportClosed("closed"), "TRANSPORT_ERROR", True),
        (TransportError("bus error"), "TRANSPORT_ERROR", True),
        (DeviceConfigError("bad settings"), "INVALID_REQUEST", False),
        (ConfigureUnsupported("no configure()"), "DAC_CONFIGURE_UNSUPPORTED", False),
        (ChannelCalibrating("dac0", 0), "CHANNEL_BUSY", True),
        (msgspec.ValidationError("bad type"), "INVALID_REQUEST", False),
        (DACError("generic DAC failure"), "DAC_ERROR", True),
        (OSError("bus error"), "DEVICE_IO_ERROR", True),
    ]

    for exc, error_code, retryable in cases:
        result = error_result(exc)
        assert result.status == "error"
        assert result.error_code == error_code
        assert result.retryable is retryable


def test_list_declares_control_lane_and_task_name() -> None:
    handler = _handler(DacListHandler, _registry(DacServiceSettings()))
    assert handler.supported_tasks == [DAC_LIST_TASK_NAME]
    assert DacListHandler.control is True


@pytest.mark.asyncio
async def test_list_empty_registry_is_a_normal_result() -> None:
    result = await _handler(DacListHandler, _registry(DacServiceSettings())).handle(
        _task(DAC_LIST_TASK_NAME), capabilities=_capabilities()
    )

    assert _decode(result, DacListResponse).devices == []


@pytest.mark.asyncio
async def test_list_reports_available_device_with_geometry(fake_parts) -> None:
    """A live device reports part type, geometry, unit, and scaling."""
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)})
    result = await _handler(DacListHandler, _registry(settings)).handle(
        _task(DAC_LIST_TASK_NAME), capabilities=_capabilities()
    )

    [device] = _decode(result, DacListResponse).devices
    assert device.device_id == "dac0"
    assert device.type == "FAKE"
    assert device.available is True
    assert device.error is None
    assert device.channels == 2
    assert device.resolution == 12
    assert device.max_code == 4095
    assert device.unit == "V"
    assert device.reference == 3.3
    assert device.readable is True


@pytest.mark.asyncio
async def test_list_reports_open_failure(fake_parts) -> None:
    """A configured device that failed to open is listed, not raised."""
    settings = DacServiceSettings(devices={"broken": DacDeviceSettings(type="BROKEN")})
    result = await _handler(DacListHandler, _registry(settings)).handle(
        _task(DAC_LIST_TASK_NAME), capabilities=_capabilities()
    )

    [device] = _decode(result, DacListResponse).devices
    assert device.available is False
    assert device.type == "BROKEN"
    assert device.error is not None
    assert "SPI bus is gone" in device.error
    assert device.channels == 0
    assert device.resolution is None
    assert device.max_code is None
    assert device.unit is None
    assert device.reference is None
    assert device.readable is False


@pytest.mark.asyncio
async def test_list_filters_by_device_id(fake_parts) -> None:
    settings = DacServiceSettings(
        devices={
            "a": DacDeviceSettings(type="FAKE", device=0),
            "b": DacDeviceSettings(type="FAKE", device=1),
        }
    )
    result = await _handler(DacListHandler, _registry(settings)).handle(
        _task(DAC_LIST_TASK_NAME, _json({"device_id": "b"})), capabilities=_capabilities()
    )

    assert [device.device_id for device in _decode(result, DacListResponse).devices] == ["b"]


@pytest.mark.asyncio
async def test_list_unfiltered_reports_every_device_sorted(fake_parts) -> None:
    settings = DacServiceSettings(
        devices={
            "b": DacDeviceSettings(type="FAKE", device=0),
            "a": DacDeviceSettings(type="FAKE", device=1),
            "broken": DacDeviceSettings(type="BROKEN", device=2),
        }
    )
    result = await _handler(DacListHandler, _registry(settings)).handle(
        _task(DAC_LIST_TASK_NAME), capabilities=_capabilities()
    )

    infos = _decode(result, DacListResponse).devices
    assert [device.device_id for device in infos] == ["a", "b", "broken"]
    assert [device.available for device in infos] == [True, True, False]


def test_read_declares_data_lane_and_task_name() -> None:
    handler = _handler(DacReadHandler, _registry(DacServiceSettings()))
    assert handler.supported_tasks == [DAC_READ_TASK_NAME]
    assert DacReadHandler.control is False


@pytest.mark.asyncio
async def test_read_returns_code_and_channel_metadata(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)})
    registry = _registry(settings)
    _device(registry).channels[1].value = 2048

    result = await _handler(DacReadHandler, registry).handle(
        _task(DAC_READ_TASK_NAME, _json({"device_id": "dac0", "channel": 1})), capabilities=_capabilities()
    )

    response = _decode(result, DacReadResponse)
    assert response.device_id == "dac0"
    assert response.channel == 1
    assert response.code == 2048
    assert response.unit == "V"
    assert response.reference == 3.3
    assert response.max_code == 4095


@pytest.mark.asyncio
async def test_read_unknown_device_is_terminal() -> None:
    result = await _handler(DacReadHandler, _registry(DacServiceSettings())).handle(
        _task(DAC_READ_TASK_NAME, _json({"device_id": "missing"})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DEVICE_NOT_FOUND", False)


@pytest.mark.asyncio
async def test_read_out_of_range_channel_is_terminal(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")})
    result = await _handler(DacReadHandler, _registry(settings)).handle(
        _task(DAC_READ_TASK_NAME, _json({"device_id": "dac0", "channel": 99})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "CHANNEL_NOT_FOUND", False)


@pytest.mark.asyncio
async def test_read_write_only_part_surfaces_readback_error(fake_parts) -> None:
    """The HAL's DACReadbackError maps to a non-retryable code, not to I/O."""
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="WRITEONLY")})
    result = await _handler(DacReadHandler, _registry(settings)).handle(
        _task(DAC_READ_TASK_NAME, _json({"device_id": "dac0"})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DAC_READBACK_ERROR", False)


@pytest.mark.asyncio
async def test_read_configured_failed_device_is_retryable(fake_parts) -> None:
    settings = DacServiceSettings(devices={"broken": DacDeviceSettings(type="BROKEN")})
    result = await _handler(DacReadHandler, _registry(settings)).handle(
        _task(DAC_READ_TASK_NAME, _json({"device_id": "broken"})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DEVICE_UNAVAILABLE", True)
    assert "SPI bus is gone" in str(result.error)


def test_write_declares_data_lane_and_task_name() -> None:
    handler = _handler(DacWriteHandler, _registry(DacServiceSettings()))
    assert handler.supported_tasks == [DAC_WRITE_TASK_NAME]
    assert DacWriteHandler.control is False


@pytest.mark.asyncio
async def test_write_by_code(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)})
    registry = _registry(settings)
    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "channel": 1, "code": 1234})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacWriteResponse)
    assert response.device_id == "dac0"
    assert response.channel == 1
    assert response.code == 1234
    assert response.unit == "V"
    assert response.max_code == 4095
    # The output is computed from the code and the span, so even a readable
    # part reports it without a second bus transaction.
    assert response.output == pytest.approx(1234 * 3.3 / 4095)
    # No fit is configured, so the register span produced the volts.
    assert response.calibrated is False
    assert response.requested_code == 1234
    assert response.clamped is False
    assert _device(registry).channels[1].value == 1234


@pytest.mark.asyncio
async def test_write_by_fractional_value_rounds_onto_the_raw_path(fake_parts) -> None:
    """``value`` is a raw code carried as a float; the worker rounds it, half away from zero."""
    registry = _registry(_calibrated_settings())
    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "value": 100.5})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacWriteResponse)
    # Banker's rounding would send the half-step down to 100.
    assert response.code == 101
    assert response.requested_code == 101
    assert response.clamped is False
    # The raw path bypasses the fit, so the register holds the rounded code.
    assert _device(registry).channels[0].value == 101


@pytest.mark.parametrize(
    ("value", "code"),
    [(100.5, 101), (-100.5, -101), (0.5, 1), (-0.5, -1), (0.49999999999999994, 0), (4095.0, 4095)],
)
def test_fractional_value_rounds_half_away_from_zero(value, code) -> None:
    assert _round_code(value) == code


@pytest.mark.asyncio
async def test_write_fractional_value_out_of_range_is_terminal(fake_parts) -> None:
    """A rounded ``value`` beyond the range is an error, never a clamped success."""
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")})
    result = await _handler(DacWriteHandler, _registry(settings)).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "value": 4095.6})),
        capabilities=_capabilities(),
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DAC_CODE_OUT_OF_RANGE", False)


@pytest.mark.asyncio
async def test_write_by_output(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)})
    registry = _registry(settings)
    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 1.65})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacWriteResponse)
    assert response.code == round(1.65 / 3.3 * 4095)
    assert response.output == pytest.approx(response.code * 3.3 / 4095)
    assert response.calibrated is False
    assert _device(registry).channels[0].value == response.code


@pytest.mark.asyncio
async def test_write_reports_output_for_a_write_only_part(fake_parts) -> None:
    """The cached code makes the output computable with no extra bus traffic."""
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="WRITEONLY", reference=3.3)})
    result = await _handler(DacWriteHandler, _registry(settings)).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 1.65})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacWriteResponse)
    assert response.code == round(1.65 / 3.3 * 4095)
    assert response.output == pytest.approx(response.code * 3.3 / 4095)
    assert response.calibrated is False


@pytest.mark.asyncio
async def test_write_zero_output_is_a_value_not_an_absent_field(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")})
    registry = _registry(settings)
    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 0.0})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacWriteResponse)
    assert response.code == 0
    assert _device(registry).channels[0].value == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"code": 10, "output": 1.0},
        {"value": 10.0, "code": 10},
        {"value": 10.0, "output": 1.0},
        {"value": 10.0, "code": 10, "output": 1.0},
    ],
)
async def test_write_requires_exactly_one_target(fake_parts, payload) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")})
    result = await _handler(DacWriteHandler, _registry(settings)).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", **payload})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "INVALID_REQUEST", False)
    assert "Exactly one of value, code, output" in str(result.error)


@pytest.mark.asyncio
async def test_write_out_of_range_code_is_terminal(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")})
    result = await _handler(DacWriteHandler, _registry(settings)).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "code": 4096})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DAC_CODE_OUT_OF_RANGE", False)


@pytest.mark.asyncio
async def test_write_output_disabled_is_non_retryable(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")})
    registry = _registry(settings)
    _device(registry).channels[0].write_error = DACOutputDisabledError("output disabled")

    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "code": 10})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DAC_OUTPUT_DISABLED", False)
    assert registry.last_written() == {}


@pytest.mark.asyncio
async def test_write_records_the_last_written_state(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="WRITEONLY", reference=3.3)})
    registry = _registry(settings)

    await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "channel": 1, "code": 321})),
        capabilities=_capabilities(),
    )

    written = registry.last_written()
    assert list(written) == ["dac0"]
    [(channel, code, output)] = written["dac0"]
    assert (channel, code) == (1, 321)
    assert output == pytest.approx(321 * 3.3 / 4095)


#: A fit as the plugin would push it: absolute volts per code, the code 0
#: offset absorbed, and the informational slope from a 5 V span.
_ACTIVE_CALIBRATION = DacCalibrationSettings(slope=0.981154, step_v=0.019238, offset_v=0.01978)


def _calibrated_settings(
    calibration: DacCalibrationSettings = _ACTIVE_CALIBRATION,
    *,
    channel: int = 0,
    reference: float = 5.0,
) -> DacServiceSettings:
    return DacServiceSettings(
        devices={
            "dac0": DacDeviceSettings(
                type="FAKE",
                reference=reference,
                channels=[DacChannelSettings(channel=channel, calibration=calibration)],
            )
        }
    )


@pytest.mark.asyncio
async def test_write_with_output_applies_active_calibration(fake_parts) -> None:
    """An output target is inverted through the fit and echoed as calibrated volts."""
    registry = _registry(_calibrated_settings())
    handler = _handler(DacWriteHandler, registry)

    result = await handler.handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 2.5})), capabilities=_capabilities()
    )

    response = _decode(result, DacWriteResponse)
    expected_code = round((2.5 - _ACTIVE_CALIBRATION.offset_v) / _ACTIVE_CALIBRATION.step_v)
    assert response.code == expected_code
    assert response.output == pytest.approx(_ACTIVE_CALIBRATION.step_v * expected_code + _ACTIVE_CALIBRATION.offset_v)
    assert response.calibrated is True
    assert response.requested_code == expected_code
    assert response.clamped is False
    assert _device(registry).channels[0].value == expected_code

    # Beyond the fit's range the code clamps; the echo is the model's value at
    # that code, not the unreachable target.
    clamped = _decode(
        await handler.handle(
            _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 100.0})), capabilities=_capabilities()
        ),
        DacWriteResponse,
    )
    assert clamped.code == 4095
    assert clamped.output == pytest.approx(_ACTIVE_CALIBRATION.step_v * 4095 + _ACTIVE_CALIBRATION.offset_v)


@pytest.mark.asyncio
async def test_write_clamped_output_reports_the_requested_code(fake_parts) -> None:
    """An output past the fit's range reports both what was asked and the clamp."""
    registry = _registry(_calibrated_settings())
    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 100.0})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacWriteResponse)
    requested = round((100.0 - _ACTIVE_CALIBRATION.offset_v) / _ACTIVE_CALIBRATION.step_v)
    assert response.code == 4095
    assert response.requested_code == requested
    assert response.requested_code > response.code
    assert response.clamped is True


@pytest.mark.asyncio
async def test_write_beyond_the_nominal_span_reports_the_requested_code(fake_parts) -> None:
    """The HAL's clamped affine path is reported as a clamp too."""
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)})
    registry = _registry(settings)
    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 3.4})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacWriteResponse)
    assert response.code == 4095
    assert response.requested_code == round(3.4 / 3.3 * 4095)
    assert response.clamped is True


@pytest.mark.asyncio
async def test_write_with_raw_code_bypasses_calibration(fake_parts) -> None:
    """A raw code names the register value; only the echo is calibrated."""
    registry = _registry(_calibrated_settings())
    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "code": 100})), capabilities=_capabilities()
    )

    response = _decode(result, DacWriteResponse)
    assert response.code == 100
    assert response.output == pytest.approx(_ACTIVE_CALIBRATION.step_v * 100 + _ACTIVE_CALIBRATION.offset_v)
    # The request did not use the fit, but the echoed volts did, so the flag
    # describes the echo rather than the request form.
    assert response.calibrated is True
    assert _device(registry).channels[0].value == 100


@pytest.mark.asyncio
async def test_write_without_calibration_is_unchanged(fake_parts) -> None:
    """With no fit the write is exactly the HAL's own clamped affine path."""
    registry = _registry(DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)}))
    result = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 1.65})), capabilities=_capabilities()
    )

    response = _decode(result, DacWriteResponse)
    hal_channel = _device(registry).channels[0]
    assert response.code == hal_channel.value
    assert response.output == pytest.approx(hal_channel.output)


@pytest.mark.asyncio
async def test_calibration_never_derails_a_sweep(fake_parts) -> None:
    """A write racing a sweep is refused retryable, and succeeds once it ends."""
    registry = _registry(DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")}))
    handler = _handler(DacWriteHandler, registry)
    payload = _json({"device_id": "dac0", "code": 7})

    async with registry.calibration_guard("dac0", 0):
        busy = await handler.handle(_task(DAC_WRITE_TASK_NAME, payload), capabilities=_capabilities())

        assert (busy.status, busy.error_code, busy.retryable) == ("error", "CHANNEL_BUSY", True)
        assert _device(registry).channels[0].value == 0

    retried = await handler.handle(_task(DAC_WRITE_TASK_NAME, payload), capabilities=_capabilities())
    assert _decode(retried, DacWriteResponse).code == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("step_v", [0.0, -0.01])
async def test_non_positive_step_falls_back_to_the_nominal_span(fake_parts, caplog, step_v) -> None:
    """A corrupt fit is reported and ignored instead of dividing by zero."""
    corrupt = DacCalibrationSettings(slope=0.0, step_v=step_v, offset_v=0.0)
    registry = _registry(_calibrated_settings(corrupt))

    with caplog.at_level(logging.WARNING):
        result = await _handler(DacWriteHandler, registry).handle(
            _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 1.65})), capabilities=_capabilities()
        )

    response = _decode(result, DacWriteResponse)
    assert response.code == round(1.65 / 5.0 * 4095)
    assert response.output == pytest.approx(response.code * 5.0 / 4095)
    assert response.calibrated is False
    assert "not positive" in caplog.text


def _recording_poller(registry: DacDeviceRegistry, client: RecordingStreamClient) -> DacPoller:
    return DacPoller(
        registry,
        logging.getLogger("test.dac_service.handlers.poller"),
        service_name="DacService",
        instance_id="inst",
        client_provider=lambda: client,
    )


@pytest.mark.asyncio
async def test_write_publishes_an_immediate_reading(fake_parts) -> None:
    """A write reports its setpoint to the stream without waiting for a tick."""
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)})
    registry = _registry(settings)
    client = RecordingStreamClient()
    poller = _recording_poller(registry, client)

    result = await _handler(DacWriteHandler, registry, poller=poller).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "channel": 1, "code": 1234})),
        capabilities=_capabilities(),
    )

    assert _decode(result, DacWriteResponse).output == pytest.approx(1234 * 3.3 / 4095)
    [entry] = client.entries
    key, fields, _ = entry
    assert key == "scietex:DacService:inst:dac:dac0:1:readings"
    assert fields[2] == (b"code", b"1234")
    assert float(fields[3][1]) == pytest.approx(1234 * 3.3 / 4095)
    assert poller.states["dac0"].channels[1].code == 1234


@pytest.mark.asyncio
async def test_write_publishes_the_cached_output_of_a_write_only_part(fake_parts) -> None:
    """A write-only part's immediate reading carries its scaled output."""
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="WRITEONLY", reference=3.3)})
    registry = _registry(settings)
    client = RecordingStreamClient()
    poller = _recording_poller(registry, client)

    await _handler(DacWriteHandler, registry, poller=poller).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "output": 1.65})),
        capabilities=_capabilities(),
    )

    [entry] = client.entries
    fields = entry[1]
    code = int(fields[2][1])
    assert float(fields[3][1]) == pytest.approx(code * 3.3 / 4095)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"device_id": "dac0", "code": 17},
        '{"device_id": "dac0", "code": 17}',
        b'{"device_id": "dac0", "code": 17}',
    ],
    ids=["mapping", "str", "bytes"],
)
async def test_write_decodes_every_payload_form(fake_parts, payload) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")})
    result = await _handler(DacWriteHandler, _registry(settings)).handle(
        _task(DAC_WRITE_TASK_NAME, payload), capabilities=_capabilities()
    )

    assert _decode(result, DacWriteResponse).code == 17


def _ad54x0_registry() -> DacDeviceRegistry:
    """Registry with one configurable, register-readable AD54x0 double."""
    return _registry(DacServiceSettings(devices={"dac0": DacDeviceSettings(type="AD54X0")}))


def test_configure_declares_control_lane_and_task_name() -> None:
    handler = _handler(DacConfigureHandler, _registry(DacServiceSettings()))
    assert handler.supported_tasks == [DAC_CONFIGURE_TASK_NAME]
    assert DacConfigureHandler.control is True


@pytest.mark.asyncio
async def test_configure_forwards_only_the_fields_it_was_given(fake_parts) -> None:
    """A ``False`` or ``0`` is forwarded; an omitted field is not."""
    registry = _ad54x0_registry()
    result = await _handler(DacConfigureHandler, registry).handle(
        _task(
            DAC_CONFIGURE_TASK_NAME,
            _json({"device_id": "dac0", "range": "0-24mA", "slew": False, "sr_clock": 0, "rext": True}),
        ),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacConfigureResponse)
    assert _device(registry).configure_calls == [{"range": "0-24mA", "slew": False, "sr_clock": 0, "rext": True}]
    assert (response.range, response.slew, response.sr_clock, response.rext) == ("0-24mA", False, 0, True)


@pytest.mark.asyncio
async def test_configure_enables_the_output_after_configure(fake_parts) -> None:
    registry = _ad54x0_registry()
    result = await _handler(DacConfigureHandler, registry).handle(
        _task(DAC_CONFIGURE_TASK_NAME, _json({"device_id": "dac0", "range": "0-20mA", "output": True})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacConfigureResponse)
    assert response.output_enabled is True
    # The control word is written before the output bit is touched.
    assert _device(registry).events == ["configure", "enable_output"]


@pytest.mark.asyncio
async def test_configure_disables_the_output(fake_parts) -> None:
    registry = _ad54x0_registry()
    _device(registry).outen = True

    result = await _handler(DacConfigureHandler, registry).handle(
        _task(DAC_CONFIGURE_TASK_NAME, _json({"device_id": "dac0", "output": False})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacConfigureResponse)
    assert response.output_enabled is False
    assert _device(registry).events == ["configure", "disable_output"]


@pytest.mark.asyncio
async def test_configure_leaves_the_output_bit_alone_when_not_asked(fake_parts) -> None:
    registry = _ad54x0_registry()
    _device(registry).outen = True

    result = await _handler(DacConfigureHandler, registry).handle(
        _task(DAC_CONFIGURE_TASK_NAME, _json({"device_id": "dac0", "range": "4-20mA"})),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacConfigureResponse)
    # OUTEN is read from the control register, not inferred from the omitted
    # request field.
    assert response.output_enabled is True
    assert _device(registry).events == ["configure"]


@pytest.mark.asyncio
async def test_configure_reports_the_state_read_back_from_the_control_register(fake_parts) -> None:
    registry = _ad54x0_registry()
    result = await _handler(DacConfigureHandler, registry).handle(
        _task(
            DAC_CONFIGURE_TASK_NAME,
            _json(
                {
                    "device_id": "dac0",
                    "range": "0-24mA",
                    "slew": True,
                    "sr_clock": 5,
                    "sr_step": 3,
                    "rext": True,
                    "dcen": True,
                }
            ),
        ),
        capabilities=_capabilities(),
    )

    response = _decode(result, DacConfigureResponse)
    assert (
        response.range,
        response.slew,
        response.sr_clock,
        response.sr_step,
        response.rext,
        response.dcen,
    ) == ("0-24mA", True, 5, 3, True, True)
    assert _device(registry).control_calls == 1


@pytest.mark.asyncio
async def test_configure_rejects_an_unknown_field(fake_parts) -> None:
    registry = _ad54x0_registry()
    result = await _handler(DacConfigureHandler, registry).handle(
        _task(DAC_CONFIGURE_TASK_NAME, _json({"device_id": "dac0", "current": 0.01})),
        capabilities=_capabilities(),
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "INVALID_REQUEST", False)
    assert _device(registry).configure_calls == []


@pytest.mark.asyncio
async def test_configure_unknown_device_is_terminal() -> None:
    result = await _handler(DacConfigureHandler, _registry(DacServiceSettings())).handle(
        _task(DAC_CONFIGURE_TASK_NAME, _json({"device_id": "missing"})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DEVICE_NOT_FOUND", False)


@pytest.mark.asyncio
async def test_configure_configured_failed_device_is_retryable(fake_parts) -> None:
    settings = DacServiceSettings(devices={"broken": DacDeviceSettings(type="BROKEN")})
    result = await _handler(DacConfigureHandler, _registry(settings)).handle(
        _task(DAC_CONFIGURE_TASK_NAME, _json({"device_id": "broken", "range": "4-20mA"})),
        capabilities=_capabilities(),
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DEVICE_UNAVAILABLE", True)
    assert "SPI bus is gone" in str(result.error)


@pytest.mark.asyncio
async def test_configure_part_without_configure_is_rejected(fake_parts) -> None:
    """A part with no ``configure()`` fails instead of silently doing nothing."""
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")})
    registry = _registry(settings)
    _device(registry).channels[0].value = 42

    result = await _handler(DacConfigureHandler, registry).handle(
        _task(DAC_CONFIGURE_TASK_NAME, _json({"device_id": "dac0", "range": "0-20mA"})),
        capabilities=_capabilities(),
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DAC_CONFIGURE_UNSUPPORTED", False)
    assert _device(registry).channels[0].value == 42


def test_status_declares_control_lane_and_task_name() -> None:
    handler = _handler(DacStatusHandler, _registry(DacServiceSettings()))
    assert handler.supported_tasks == [DAC_STATUS_TASK_NAME]
    assert DacStatusHandler.control is True


@pytest.mark.asyncio
async def test_status_of_a_plain_part_reports_geometry_without_registers(fake_parts) -> None:
    settings = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)})
    registry = _registry(settings)
    registry.record_write("dac0", 1, 2048, 1.65)

    result = await _handler(DacStatusHandler, registry).handle(
        _task(DAC_STATUS_TASK_NAME, _json({"device_id": "dac0"})), capabilities=_capabilities()
    )

    response = _decode(result, DacStatusResponse)
    assert response.device_id == "dac0"
    assert response.type == "FAKE"
    assert response.available is True
    assert response.error is None
    assert response.readable is True
    assert response.channels == 2
    assert response.resolution == 12
    assert response.max_code == 4095
    assert response.unit == "V"
    assert response.reference == 3.3
    assert response.last_written == [DacChannelState(channel=1, code=2048, output=1.65)]
    assert response.status is None
    assert response.control is None


@pytest.mark.asyncio
async def test_status_filters_last_written_to_the_requested_device(fake_parts) -> None:
    settings = DacServiceSettings(
        devices={
            "a": DacDeviceSettings(type="FAKE", device=0),
            "b": DacDeviceSettings(type="FAKE", device=1),
        }
    )
    registry = _registry(settings)
    registry.record_write("a", 0, 1, 0.1)
    registry.record_write("b", 1, 2, 0.2)

    result = await _handler(DacStatusHandler, registry).handle(
        _task(DAC_STATUS_TASK_NAME, _json({"device_id": "b"})), capabilities=_capabilities()
    )

    assert _decode(result, DacStatusResponse).last_written == [DacChannelState(channel=1, code=2, output=0.2)]


@pytest.mark.asyncio
async def test_status_of_an_ad54x0_decodes_both_registers(fake_parts) -> None:
    registry = _ad54x0_registry()
    device = _device(registry)
    device.range = "0-20mA"
    device.rext = True

    result = await _handler(DacStatusHandler, registry).handle(
        _task(DAC_STATUS_TASK_NAME, _json({"device_id": "dac0"})), capabilities=_capabilities()
    )

    response = _decode(result, DacStatusResponse)
    assert (response.unit, response.channels) == ("A", 1)
    assert response.status == {"iout_fault": False, "slew_active": False, "overtemp": False}
    assert response.control == {
        "range_code": 0b110,
        "rext": True,
        "outen": False,
        "sr_clock": 0,
        "sr_step": 0,
        "sr_enabled": False,
        "dcen": False,
        "raw": 0,
    }
    assert (device.status_calls, device.control_calls) == (1, 1)


@pytest.mark.asyncio
async def test_status_configured_failed_device_is_retryable(fake_parts) -> None:
    settings = DacServiceSettings(devices={"broken": DacDeviceSettings(type="BROKEN")})
    result = await _handler(DacStatusHandler, _registry(settings)).handle(
        _task(DAC_STATUS_TASK_NAME, _json({"device_id": "broken"})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DEVICE_UNAVAILABLE", True)
    assert "SPI bus is gone" in str(result.error)


@pytest.mark.asyncio
async def test_status_unknown_device_is_terminal() -> None:
    result = await _handler(DacStatusHandler, _registry(DacServiceSettings())).handle(
        _task(DAC_STATUS_TASK_NAME, _json({"device_id": "missing"})), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "DEVICE_NOT_FOUND", False)


#: The ADC device the sweep is told to read; nothing in this file talks to it.
_ADC_CALL = {"device_id": "adc0", "channel": 2, "samples": 4}


def _calibrate_payload(**overrides: object) -> dict:
    """A valid ``dac:calibrate`` payload, overridable per test."""
    payload: dict = {
        "device_id": "dac0",
        "adc_service": "adc",
        "adc_device": "adc0",
        "adc_channel": 2,
        "run_id": "run-1",
        "codes": [0, 128, 255],
        "settle_ms": 5,
        "samples_per_point": 4,
        "call_timeout_s": 7.5,
    }
    payload.update(overrides)
    return payload


def _recording_capabilities() -> tuple[TaskCapabilities, list[float]]:
    """Capabilities whose progress reports land in a list."""
    values: list[float] = []

    async def _record(_task_id, value) -> None:
        values.append(value)

    return TaskCapabilities(task_id=uuid4(), _write_progress=_record), values


def _calibrate_request(**overrides: object) -> DacCalibrateRequest:
    """The request a sweep's payload decodes to."""
    return msgspec.convert(_calibrate_payload(**overrides), DacCalibrateRequest)


class FakeServiceTaskClient:
    """``ServiceTaskClient`` double: records calls and answers from a volt script.

    ``failures`` scripted failures are raised before any volt is served, so a
    test can put a transient error on the first call of a point. ``on_call`` and
    ``release`` let a test act while a sweep is in flight; ``events`` interleaves
    the read with the channel writes and the settle sleeps.
    """

    def __init__(
        self,
        volts: float | list[float] = 0.0,
        *,
        failures: int = 0,
        retryable: bool = True,
        on_call=None,
        release: asyncio.Event | None = None,
        events: list | None = None,
    ) -> None:
        self.volts = [volts] if isinstance(volts, (int, float)) else list(volts)
        self.failures = failures
        self.retryable = retryable
        self.on_call = on_call
        self.release = release
        self.events = events
        self.entered = asyncio.Event()
        self.calls: list[tuple[str, str, dict, float | None]] = []
        self._answered = 0

    async def call(self, service: str, task: str, payload: bytes = b"", *, timeout: float | None = None) -> bytes:
        request = msgspec.json.decode(payload)
        self.calls.append((service, task, request, timeout))
        if self.events is not None:
            self.events.append(("read", request))
        self.entered.set()
        if self.on_call is not None:
            self.on_call(len(self.calls))
        if self.release is not None:
            await self.release.wait()
        if self.failures:
            self.failures -= 1
            raise ServiceTaskError("ADC_UNAVAILABLE", "adc input is not available", retryable=self.retryable)
        voltage = self.volts[min(self._answered, len(self.volts) - 1)]
        self._answered += 1
        return msgspec.json.encode({"device_id": "adc0", "channel": 2, "code": 0, "voltage": voltage})


class _FailingStreamClient(RecordingStreamClient):
    """Stream client whose ``fail_on``-th ``xadd`` raises after recording."""

    def __init__(self, fail_on: int) -> None:
        super().__init__()
        self.fail_on = fail_on

    async def xadd(self, key, fields, options=None):
        await super().xadd(key, fields, options)
        if len(self.entries) == self.fail_on:
            raise RequestError("stream unavailable")


class _StoppingClient(RecordingStreamClient):
    """Stream client whose stop key appears once ``stop_after`` points are in.

    The sweep reads the flag at the head of an iteration, before that point is
    published, so ``stop_after=1`` stops it before the second code is written.
    """

    def __init__(self, stop_after: int) -> None:
        super().__init__()
        self.stop_after = stop_after
        self.read_keys: list[str] = []

    async def get(self, key):
        self.read_keys.append(key)
        return b"1" if len(self.entries) >= self.stop_after else None


class _BrokenStopClient(RecordingStreamClient):
    """Stream client whose stop-key read fails like a lost Valkey link."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    async def get(self, key):
        raise self.error


class _RecordingCalibrateHandler(DacCalibrateHandler):
    """Calibrate handler whose settle sleeps land in the shared event log."""

    def __init__(self, *args: object, events: list, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.events = events

    async def _sleep(self, delay: float) -> None:
        self.events.append(("sleep", delay))


def _calibrate(
    registry: DacDeviceRegistry,
    tasks: FakeServiceTaskClient,
    *,
    client=None,
) -> _RecordingCalibrateHandler:
    """Build a calibrate handler wired to the recording doubles."""
    return _handler(
        _RecordingCalibrateHandler,
        registry,
        client_provider=lambda: client,
        service_name="DacService",
        tasks=tasks,
        events=tasks.events if tasks.events is not None else [],
    )


def _plain_registry() -> DacDeviceRegistry:
    return _registry(DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=5.0)}))


def test_calibrate_declares_data_lane_and_task_name() -> None:
    handler = _handler(
        DacCalibrateHandler,
        _registry(DacServiceSettings()),
        client_provider=lambda: None,
        service_name="DacService",
    )
    assert handler.supported_tasks == [DAC_CALIBRATE_TASK_NAME]
    assert DacCalibrateHandler.control is False


@pytest.mark.asyncio
async def test_calibrate_sets_sleeps_reads_and_restores(fake_parts) -> None:
    """Every code is written, settled, then measured; the found code returns last."""
    registry = _plain_registry()
    channel = _device(registry).channels[0]
    channel.value = 77
    events: list = []
    channel.events = events
    tasks = FakeServiceTaskClient([0.1, 2.5, 4.9], events=events)

    result = await _calibrate(registry, tasks).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload()), capabilities=_capabilities()
    )

    response = _decode(result, DacCalibrateResponse)
    assert (response.device_id, response.channel, response.code_before) == ("dac0", 0, 77)
    assert response.stopped is False
    assert response.restored is True
    assert [kind for kind, _ in events] == [
        "write",
        "sleep",
        "read",
        "write",
        "sleep",
        "read",
        "write",
        "sleep",
        "read",
        "write",
    ]
    assert [value for kind, value in events if kind == "write"] == [0, 128, 255, 77]
    assert [value for kind, value in events if kind == "sleep"] == [pytest.approx(0.005)] * 3
    assert [event[1]["samples"] for event in events if event[0] == "read"] == [4, 4, 4]
    assert channel.value == 77
    [first, *_] = tasks.calls
    assert (first[0], first[1]) == ("adc", "adc:read")
    assert first[2] == _ADC_CALL
    assert first[3] == pytest.approx(7.5)


@pytest.mark.asyncio
async def test_calibrate_returns_every_point_and_the_fit(fake_parts) -> None:
    """The result carries the whole sweep and the same fit the math module computes."""
    codes = [0, 64, 128, 255]
    step_v, offset_v = 0.019238, 0.01978
    tasks = FakeServiceTaskClient([step_v * code + offset_v for code in codes])

    result = await _calibrate(_plain_registry(), tasks).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload(codes=codes)), capabilities=_capabilities()
    )

    response = _decode(result, DacCalibrateResponse)
    assert [point.code for point in response.points] == codes
    assert [point.measured_v for point in response.points] == pytest.approx([step_v * code + offset_v for code in codes])
    assert [point.nominal_v for point in response.points] == pytest.approx([5.0 * code / 4095 for code in codes])
    assert response.fit == fit_affine(response.points)
    assert response.fit is not None
    assert response.fit.step_v == pytest.approx(step_v)
    assert response.fit.n_points == 4


@pytest.mark.asyncio
async def test_calibrate_nominal_points_ignore_an_active_calibration(fake_parts) -> None:
    """A fit on the swept channel must not contaminate the data that replaces it."""
    registry = _registry(_calibrated_settings())
    tasks = FakeServiceTaskClient([0.01, 0.5, 0.99])

    result = await _calibrate(registry, tasks).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload()), capabilities=_capabilities()
    )

    response = _decode(result, DacCalibrateResponse)
    for point in response.points:
        assert point.nominal_v == pytest.approx(5.0 * point.code / 4095)
    # The active model would report ~5.0 V at code 255; the nominal span is 5.0
    # only at full scale, so the two differ everywhere below it.
    assert response.points[1].nominal_v == pytest.approx(5.0 * 128 / 4095, abs=0.01)
    assert response.points[1].nominal_v != pytest.approx(_ACTIVE_CALIBRATION.step_v * 128 + _ACTIVE_CALIBRATION.offset_v)


@pytest.mark.asyncio
async def test_calibrate_survives_a_stream_failure_and_still_restores(fake_parts) -> None:
    """A lost chart point never fails a run that owns the channel."""
    registry = _plain_registry()
    channel = _device(registry).channels[0]
    channel.value = 31
    tasks = FakeServiceTaskClient([0.1, 2.5, 4.9])

    result = await _calibrate(registry, tasks, client=_FailingStreamClient(fail_on=2)).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload()), capabilities=_capabilities()
    )

    response = _decode(result, DacCalibrateResponse)
    assert response.restored is True
    assert [point.code for point in response.points] == [0, 128, 255]
    assert channel.value == 31


@pytest.mark.asyncio
async def test_calibrate_retries_one_adc_failure(fake_parts) -> None:
    """One transient ``adc:read`` failure costs a retry, not the run."""
    registry = _plain_registry()
    events: list = []
    _device(registry).channels[0].events = events
    tasks = FakeServiceTaskClient([0.1, 4.9], failures=1, events=events)

    result = await _calibrate(registry, tasks).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload(codes=[0, 255])), capabilities=_capabilities()
    )

    response = _decode(result, DacCalibrateResponse)
    assert [point.measured_v for point in response.points] == pytest.approx([0.1, 4.9])
    assert len(tasks.calls) == 3
    assert events.count(("sleep", 0.25)) == 1


@pytest.mark.asyncio
async def test_calibrate_aborts_after_a_second_adc_failure(fake_parts) -> None:
    """A point that fails twice aborts the run, which still restores the code."""
    registry = _plain_registry()
    channel = _device(registry).channels[0]
    channel.value = 55
    tasks = FakeServiceTaskClient([0.1, 4.9], failures=2)

    result = await _calibrate(registry, tasks).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload(codes=[0, 255])), capabilities=_capabilities()
    )

    assert result.status == "error"
    assert result.error_code == "DEVICE_IO_ERROR"
    assert "adc input is not available" in str(result.error)
    assert len(tasks.calls) == 2
    assert channel.value == 55
    assert not registry.is_calibrating("dac0", 0)


@pytest.mark.asyncio
async def test_calibrate_blocks_a_concurrent_write(fake_parts) -> None:
    """A ``dac:write`` racing a sweep is refused retryable while it owns the channel."""
    registry = _plain_registry()
    registry.channel("dac0", 0).value = 99
    tasks = FakeServiceTaskClient([0.1, 4.9], release=asyncio.Event())
    sweep = asyncio.create_task(
        _calibrate(registry, tasks).handle(
            _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload(codes=[0, 255])), capabilities=_capabilities()
        )
    )
    await tasks.entered.wait()

    busy = await _handler(DacWriteHandler, registry).handle(
        _task(DAC_WRITE_TASK_NAME, _json({"device_id": "dac0", "code": 5})), capabilities=_capabilities()
    )

    assert (busy.status, busy.error_code, busy.retryable) == ("error", "CHANNEL_BUSY", True)
    tasks.release.set()
    assert _decode(await sweep, DacCalibrateResponse).restored is True
    assert registry.channel("dac0", 0).value == 99
    assert not registry.is_calibrating("dac0", 0)


@pytest.mark.asyncio
async def test_calibrate_progress_is_monotonic_and_ends_at_98(fake_parts) -> None:
    """Progress covers the sweep's share of the bar and never runs backwards."""
    capabilities, values = _recording_capabilities()

    await _calibrate(_plain_registry(), FakeServiceTaskClient([0.1, 2.5, 4.9])).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload()), capabilities=capabilities
    )

    assert values == [pytest.approx(34.0), pytest.approx(66.0), pytest.approx(98.0)]
    assert all(value > 0 for value in values)
    assert values == sorted(values)
    assert values[-1] == pytest.approx(98.0)


@pytest.mark.asyncio
async def test_calibrate_stream_carries_the_exact_key_fields_and_maxlen(fake_parts) -> None:
    """The live stream is the chart contract: key, field set, and an exact trim."""
    registry = _plain_registry()
    client = RecordingStreamClient()

    await _calibrate(registry, FakeServiceTaskClient([0.019238, 2.1, 4.9]), client=client).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload()), capabilities=_capabilities()
    )

    assert client.keys() == ["scietex:DacService:calibration:run-1"] * 3
    for index, (_, fields, options) in enumerate(client.entries):
        assert [name for name, _ in fields] == [b"seq", b"code", b"nominal_v", b"measured_v", b"ts"]
        assert dict(fields)[b"seq"] == str(index).encode()
        assert dict(fields)[b"code"] == str([0, 128, 255][index]).encode()
        assert dict(fields)[b"nominal_v"] == f"{5.0 * [0, 128, 255][index] / 4095:.6f}".encode()
        assert float(dict(fields)[b"measured_v"]) == pytest.approx([0.019238, 2.1, 4.9][index])
        assert int(dict(fields)[b"ts"]) > 0
        assert options.trim.exact is True
        assert options.trim.threshold == 3 + 16


@pytest.mark.asyncio
async def test_calibrate_stops_before_the_second_point_and_keeps_the_first(fake_parts, caplog) -> None:
    """A stop key read at the loop head ends the sweep without losing a point."""
    registry = _plain_registry()
    channel = _device(registry).channels[0]
    channel.value = 77
    client = _StoppingClient(stop_after=1)
    tasks = FakeServiceTaskClient([0.1, 2.5, 4.9])

    with caplog.at_level(logging.INFO):
        result = await _calibrate(registry, tasks, client=client).handle(
            _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload()), capabilities=_capabilities()
        )

    response = _decode(result, DacCalibrateResponse)
    assert response.stopped is True
    assert [point.code for point in response.points] == [0]
    assert response.restored is True
    assert channel.value == 77
    assert len(tasks.calls) == 1
    assert client.read_keys == ["scietex:DacService:calibration:run-1:stop"] * 2
    assert "run-1 stopped after 1 of 3 points" in caplog.text


@pytest.mark.asyncio
async def test_calibrate_stopped_after_one_point_has_no_fit(fake_parts) -> None:
    """A single point cannot define an affine model, and the run still succeeds."""
    registry = _plain_registry()
    channel = _device(registry).channels[0]
    channel.value = 12

    result = await _calibrate(registry, FakeServiceTaskClient([0.1]), client=_StoppingClient(stop_after=1)).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload(codes=[0, 255])), capabilities=_capabilities()
    )

    response = _decode(result, DacCalibrateResponse)
    assert response.stopped is True
    assert [point.code for point in response.points] == [0]
    assert response.fit is None
    assert channel.value == 12


@pytest.mark.asyncio
async def test_stop_request_is_false_without_a_client(fake_parts) -> None:
    """No Valkey link means no stop channel: the sweep keeps going."""
    handler = _handler(DacCalibrateHandler, _plain_registry(), client_provider=lambda: None, service_name="DacService")

    assert await handler._stop_requested(_calibrate_request()) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [RequestError("valkey is gone"), RuntimeError("driver bug")],
    ids=["glide", "unexpected"],
)
async def test_stop_request_failure_is_not_a_stop(fake_parts, caplog, error) -> None:
    """A broken stop-key read logs a warning and lets the sweep finish."""
    handler = _handler(
        DacCalibrateHandler,
        _plain_registry(),
        client_provider=lambda: _BrokenStopClient(error),
        service_name="DacService",
    )

    with caplog.at_level(logging.WARNING):
        assert await handler._stop_requested(_calibrate_request()) is False
    assert "stop key" in caplog.text


@pytest.mark.asyncio
async def test_calibrate_restores_through_a_rebuilt_channel(fake_parts) -> None:
    """A config apply mid-sweep replaces the channel object; the restore follows it."""
    registry = _plain_registry()
    original = registry.get("dac0")
    original.channels[0].value = 66
    rebuilt = DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", reference=3.3)})

    def _rebuild_on_first_read(call: int) -> None:
        if call == 1:
            registry.rebuild(rebuilt)

    tasks = FakeServiceTaskClient([0.1, 4.9], on_call=_rebuild_on_first_read)

    result = await _calibrate(registry, tasks).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload(codes=[0, 255])), capabilities=_capabilities()
    )

    assert _decode(result, DacCalibrateResponse).restored is True
    live = registry.get("dac0")
    assert live is not original
    assert live.channels[0].value == 66


@pytest.mark.asyncio
async def test_calibrate_rejects_a_code_above_the_part_max(fake_parts) -> None:
    """A code outside the live part's range fails before the first write."""
    registry = _plain_registry()
    channel = _device(registry).channels[0]
    channel.value = 42
    tasks = FakeServiceTaskClient()

    result = await _calibrate(registry, tasks).handle(
        _task(DAC_CALIBRATE_TASK_NAME, _calibrate_payload(codes=[0, 4096])), capabilities=_capabilities()
    )

    assert (result.status, result.error_code, result.retryable) == ("error", "INVALID_REQUEST", False)
    assert tasks.calls == []
    assert channel.value == 42
    assert not registry.is_calibrating("dac0", 0)
