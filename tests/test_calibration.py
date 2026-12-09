"""Tests for the calibration math, the config block, and the calibrated read path."""

from typing import cast

import msgspec
import pytest

from scietex.dac_service.calibration import (
    CalibrationPoint,
    DacCalibrateRequest,
    fit_affine,
    step_nominal,
)
from scietex.dac_service.config import (
    DacCalibrationSettings,
    DacChannelSettings,
    DacDeviceSettings,
    DacServiceSettings,
    strip_calibration,
)
from scietex.dac_service.devices import (
    ChannelCalibrating,
    DacDeviceRegistry,
    _nominal_output_for_code,
    _output_for_code,
    read_cached_channel,
    read_channel,
)
from scietex.hal.dac import DACChannel, DACReferenceError

#: Bench characterisation of an MCP4251 on a 5 V reference, 17 codes. The
#: residuals are a fixed pattern orthogonal to both the constant and the code,
#: so the fit recovers the generating numbers exactly while the residual
#: statistics reproduce the measurement: max 8.4 mV, rms 4.0 mV.
_GROUND_TRUTH_CODES = (0, 16, 32, 48, 64, 80, 96, 112, 128, 144, 160, 176, 192, 208, 224, 240, 255)
_GROUND_TRUTH_STEP_V = 0.019238
_GROUND_TRUTH_OFFSET_V = 0.01978
_GROUND_TRUTH_RESIDUALS_V = (
    0.003961511,
    -0.002698085,
    -0.008134970,
    0.004101517,
    0.004766756,
    0.000337337,
    0.001809648,
    -0.005668410,
    0.003646919,
    -0.003064904,
    -0.005497289,
    0.004815144,
    -0.000746585,
    0.003209451,
    0.003401909,
    -0.002484766,
    -0.001755185,
)


class _FakeChannel:
    """The HAL channel surface the conversion helpers read."""

    index = 0

    def __init__(self, reference: float | None = 5.0, lower_bound: float = 0.0, max_code: int = 255) -> None:
        self.reference = reference
        self.lower_bound = lower_bound
        self.max_code = max_code


def _fake_channel(*, reference: float | None = 5.0, lower_bound: float = 0.0, max_code: int = 255) -> DACChannel:
    """A channel double typed as the HAL channel the helpers declare."""
    return cast(DACChannel, _FakeChannel(reference=reference, lower_bound=lower_bound, max_code=max_code))


def _nominal(code: int) -> float:
    """MCP4251 nominal volts for one code: 5 V over 255 codes."""
    return 5.0 * code / 255


def _characterisation_points() -> list[CalibrationPoint]:
    return [
        CalibrationPoint(
            code=code,
            nominal_v=_nominal(code),
            measured_v=_GROUND_TRUTH_STEP_V * code + _GROUND_TRUTH_OFFSET_V + residual,
        )
        for code, residual in zip(_GROUND_TRUTH_CODES, _GROUND_TRUTH_RESIDUALS_V, strict=True)
    ]


def test_calibration_fit_matches_hardware_characterisation() -> None:
    """The fit recovers the bench step, offset, slope, and residual spread."""
    fit = fit_affine(_characterisation_points())

    assert fit is not None
    assert fit.n_points == 17
    assert fit.step_v == pytest.approx(_GROUND_TRUTH_STEP_V, rel=0.02)
    assert fit.offset_v == pytest.approx(_GROUND_TRUTH_OFFSET_V, rel=0.02)
    # A swapped x/y (slope ~52) or a sign error (slope ~-0.98) is far outside
    # the band, so it cannot pass the assertions above.
    assert fit.slope == pytest.approx(0.981154, rel=0.02)
    assert fit.max_abs_residual_v == pytest.approx(0.0084, rel=0.20)
    assert fit.rms_residual_v == pytest.approx(0.0040, rel=0.20)
    assert fit.r2 == pytest.approx(1.0, abs=1e-4)


def test_fit_affine_needs_two_distinct_codes() -> None:
    """A single code cannot define a line, however many times it is repeated."""
    assert fit_affine([]) is None
    assert fit_affine([CalibrationPoint(code=42, nominal_v=0.8, measured_v=0.9)]) is None
    assert fit_affine([CalibrationPoint(code=42, nominal_v=0.8, measured_v=0.9)] * 4) is None


def test_fit_affine_rejects_a_non_physical_transfer_function() -> None:
    """A flat or inverted curve cannot be inverted back into a code."""
    assert (
        fit_affine(
            [
                CalibrationPoint(code=0, nominal_v=0.0, measured_v=1.0),
                CalibrationPoint(code=255, nominal_v=5.0, measured_v=1.0),
            ]
        )
        is None
    )
    assert (
        fit_affine(
            [
                CalibrationPoint(code=0, nominal_v=0.0, measured_v=5.0),
                CalibrationPoint(code=255, nominal_v=5.0, measured_v=0.0),
            ]
        )
        is None
    )


def test_step_nominal_is_the_plain_span() -> None:
    """The nominal step is the full span over the code range."""
    assert step_nominal(_fake_channel()) == pytest.approx(5.0 / 255)
    assert step_nominal(_fake_channel(reference=3.3, lower_bound=1.0, max_code=4095)) == pytest.approx(2.3 / 4095)


def test_step_nominal_requires_a_reference() -> None:
    """A channel with no full scale cannot define volts per code."""
    with pytest.raises(DACReferenceError):
        step_nominal(_fake_channel(reference=None))
    with pytest.raises(ValueError):
        step_nominal(_fake_channel(max_code=0))


def test_calibrate_request_validates_the_code_list() -> None:
    """An empty, duplicated, oversized, or out-of-range sweep is rejected."""
    base = {
        "device_id": "dac0",
        "adc_service": "adc",
        "adc_device": "adc0",
        "adc_channel": 0,
        "run_id": "run-1",
    }

    assert msgspec.convert({**base, "codes": [0, 128, 255]}, DacCalibrateRequest).codes == [0, 128, 255]
    for codes in ([], [1, 1], [-1], list(range(257))):
        with pytest.raises(msgspec.ValidationError):
            msgspec.convert({**base, "codes": codes}, DacCalibrateRequest)
    for field, value in (
        ("samples_per_point", 0),
        ("samples_per_point", 257),
        ("settle_ms", -1),
        ("settle_ms", 5001),
    ):
        with pytest.raises(msgspec.ValidationError):
            msgspec.convert({**base, "codes": [0, 1], field: value}, DacCalibrateRequest)


def test_calibration_nominal_v_ignores_active_calibration() -> None:
    """The calibrate handler's conversion must not see the model it measures."""
    channel = _fake_channel()
    calibration = DacCalibrationSettings(slope=0.98, step_v=0.019238, offset_v=0.01978)

    for code in (0, 1, 128, 255):
        nominal = _nominal_output_for_code(channel, code)
        assert nominal == pytest.approx(_nominal(code))
        volts, source = _output_for_code(channel, code, calibration)
        assert (volts, source) == (pytest.approx(0.019238 * code + 0.01978), "calibrated")
        if code:
            assert volts != pytest.approx(nominal)


def test_calibration_block_decodes_and_rejects_unknown_fields() -> None:
    """A fit decodes as a nested struct; an unknown key inside it is rejected."""
    raw = {
        "type": "MCP4822",
        "channels": [
            {
                "channel": 0,
                "calibration": {
                    "slope": 0.98,
                    "step_v": 0.019238,
                    "offset_v": 0.01978,
                    "calibration_id": "run-1",
                },
            }
        ],
    }

    [row] = msgspec.convert(raw, DacDeviceSettings).channels
    assert row.calibration == DacCalibrationSettings(slope=0.98, step_v=0.019238, offset_v=0.01978, calibration_id="run-1")
    raw["channels"][0]["calibration"]["gain"] = 2.0
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert(raw, DacDeviceSettings)


def test_absent_calibration_decodes_to_none() -> None:
    """An existing ``dac.yml`` with no calibration key keeps decoding unchanged."""
    [row] = msgspec.convert({"type": "MCP4822", "channels": [{"channel": 0}]}, DacDeviceSettings).channels

    assert row.calibration is None


def test_strip_calibration_clears_only_the_fit() -> None:
    """Stripping leaves the settings tree otherwise identical and the input intact."""
    calibration = DacCalibrationSettings(slope=0.98, step_v=0.02, offset_v=0.01)
    settings = DacServiceSettings(
        devices={
            "dac0": DacDeviceSettings(
                type="FAKE",
                reference=5.0,
                channels=[DacChannelSettings(channel=0, label="setpoint", calibration=calibration)],
            )
        }
    )

    stripped = strip_calibration(settings)

    assert stripped.devices["dac0"].channels[0].calibration is None
    assert stripped.devices["dac0"].channels[0].label == "setpoint"
    assert settings.devices["dac0"].channels[0].calibration == calibration
    assert strip_calibration(stripped) == stripped


@pytest.mark.asyncio
async def test_telemetry_reports_calibrated_output(registry: DacDeviceRegistry, fake_parts: None) -> None:
    """Both a bus read and a cached read report the active fit's volts."""
    calibration = DacCalibrationSettings(slope=0.98, step_v=0.02, offset_v=0.01)
    registry.rebuild(
        DacServiceSettings(
            devices={
                "dac0": DacDeviceSettings(
                    type="FAKE",
                    reference=5.0,
                    channels=[DacChannelSettings(channel=0, calibration=calibration)],
                )
            }
        )
    )
    registry.channel("dac0", 0).value = 100

    read = await read_channel(registry, "dac0", 0)
    assert read.code == 100
    assert read.output == pytest.approx(2.01)
    assert read.source == "calibrated"

    registry.record_write("dac0", 0, 100, 2.01)
    cached = await read_cached_channel(registry, "dac0", 0)
    assert cached is not None
    assert (cached.code, cached.output) == (100, pytest.approx(2.01))
    assert cached.source == "calibrated"

    # The uncalibrated channel of the same device keeps the nominal span.
    registry.channel("dac0", 1).value = 100
    uncalibrated = await read_channel(registry, "dac0", 1)
    assert uncalibrated.output == pytest.approx(100 * 5.0 / 4095)
    assert uncalibrated.source == "nominal"


def test_calibration_accessor_returns_the_configured_fit(registry: DacDeviceRegistry, fake_parts: None) -> None:
    """Only the row that names a channel supplies its fit."""
    calibration = DacCalibrationSettings(slope=0.98, step_v=0.02, offset_v=0.01, calibration_id="run-1")
    registry.rebuild(
        DacServiceSettings(
            devices={
                "dac0": DacDeviceSettings(
                    type="FAKE",
                    channels=[DacChannelSettings(channel=1, calibration=calibration)],
                )
            }
        )
    )

    assert registry.calibration("dac0", 1) == calibration
    assert registry.calibration("dac0", 0) is None
    assert registry.calibration("missing", 1) is None


def test_calibration_only_apply_keeps_same_device_objects(registry: DacDeviceRegistry, fake_parts: None) -> None:
    """A calibration-only rebuild adopts the fit without churning the hardware."""
    registry.rebuild(
        DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE", channels=[DacChannelSettings(channel=0)])})
    )
    device = registry.get("dac0")
    applied_channel = device.channel(0)
    generation = registry.generation
    calibration = DacCalibrationSettings(slope=0.98, step_v=0.02, offset_v=0.01)

    registry.rebuild(
        DacServiceSettings(
            devices={"dac0": DacDeviceSettings(type="FAKE", channels=[DacChannelSettings(channel=0, calibration=calibration)])}
        )
    )

    assert registry.get("dac0") is device
    assert registry.channel("dac0", 0) is applied_channel
    assert registry.generation == generation
    assert registry.calibration("dac0", 0) == calibration


@pytest.mark.asyncio
async def test_calibration_guard_rejects_a_second_sweep(registry: DacDeviceRegistry, fake_parts: None) -> None:
    """One channel is owned by one sweep; an unrelated channel stays free."""
    registry.rebuild(DacServiceSettings(devices={"dac0": DacDeviceSettings(type="FAKE")}))

    async with registry.calibration_guard("dac0", 0):
        assert registry.is_calibrating("dac0", 0)
        assert not registry.is_calibrating("dac0", 1)
        with pytest.raises(ChannelCalibrating):
            async with registry.calibration_guard("dac0", 0):
                raise AssertionError("a second guard must not be entered")

    assert not registry.is_calibrating("dac0", 0)
