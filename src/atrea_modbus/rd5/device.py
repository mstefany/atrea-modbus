"""The top-level object: one Atrea DUPLEX unit with RD5 control."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from modbus_connection.model import Device, Raw, UpdateReport, read_optional

from .alarms import Alarms
from .control import Control
from .enums import (
    ControlSource,
    FanRegulation,
    HeaterInputFunction,
    OperatingMode,
    R5Power,
    Season,
)
from .identity import Firmware, Identity
from .outputs import DigitalInputs, Outputs
from .sensors import (
    RG_BOARD_INPUTS,
    TZ_BOARD_INPUTS,
    BoardInputs,
    ModeLimits,
    Sensors,
)
from .settings import (
    RESET_ALARMS_COIL,
    RESET_FILTER_INTERVAL_COIL,
    BmsTemperatures,
    Configuration,
    HeaterInputs,
    HeatStorage,
    R5Flows,
    Settings,
)

if TYPE_CHECKING:
    from modbus_connection import ModbusUnit

# Attribute names of the sub-systems each update method reads.
READINGS = (
    "control",
    "sensors",
    "outputs",
    "digital_inputs",
    "alarms",
    "rg_inputs",
    "tz_inputs",
)
SETTINGS = ("settings", "heat_storage", "mode_limits")
# The identity is left out of a raw dump: it holds the production number.
ALL = (
    "firmware",
    "configuration",
    "r5_flows",
    "heater_inputs",
    *READINGS,
    *SETTINGS,
)

_VENTILATION = (
    R5Power.VENTILATION_MIN,
    R5Power.VENTILATION_NORM,
    R5Power.VENTILATION_MAX,
)
_CIRCULATION = (
    R5Power.CIRCULATION_MIN,
    R5Power.CIRCULATION_NORM,
    R5Power.CIRCULATION_MAX,
)
_COMBINED = tuple(level for level in R5Power if level >= R5Power.MIN_MIN)

# The power levels an R_5 unit with two-zone operation takes in each mode. The
# web interface of the unit offers exactly these. Measured on a DUPLEX RB5:
# given a level of another family, the unit does not refuse it but runs the
# matching level of the family below (see ``r5_power_for_mode``).
R5_POWER_LEVELS: dict[OperatingMode, tuple[R5Power, ...]] = {
    OperatingMode.OFF: (),
    OperatingMode.AUTOMATIC: _COMBINED,
    OperatingMode.VENTILATION: _VENTILATION,
    OperatingMode.CIRCULATION_WITH_VENTILATION: _COMBINED,
    OperatingMode.CIRCULATION: _CIRCULATION,
    OperatingMode.NIGHT_PRECOOLING: _VENTILATION,
    OperatingMode.UNBALANCED: _VENTILATION,
    OperatingMode.OVERPRESSURE: _VENTILATION,
}


def r5_power_for_mode(power: R5Power, mode: OperatingMode) -> R5Power | None:
    """The level of the family a mode takes that matches a level of another.

    This is the translation the unit does itself: the ventilation part and the
    circulation part of a level carry over, and a part the level does not have
    becomes Min. ``None`` for a mode that takes no power (off).
    """
    levels = R5_POWER_LEVELS[mode]
    if not levels or power in levels:
        return power if levels else None
    code = int(power)
    # Min, Norm, Max as 0, 1, 2; None where the level has no such part.
    ventilation = code - 10 if code < 20 else (code - 30) % 3 if code >= 30 else None
    circulation = (
        code - 20 if 20 <= code < 30 else (code - 30) // 3 if code >= 30 else None
    )
    if levels is _VENTILATION:
        return R5Power(10 + (ventilation or 0))
    if levels is _CIRCULATION:
        return R5Power(20 + (circulation or 0))
    return R5Power(30 + 3 * (circulation or 0) + (ventilation or 0))


class AtreaRD5(Device):
    """An Atrea DUPLEX ventilation unit reached through a ``ModbusUnit``."""

    def __init__(self, unit: ModbusUnit) -> None:
        super().__init__(unit)
        # The source document asks for unhurried communication.
        unit.require_timeout(5.0)

        self.configuration = Configuration(unit)
        self.control = Control(unit)
        self.sensors = Sensors(unit)
        self.outputs = Outputs(unit)
        self.digital_inputs = DigitalInputs(unit)
        self.alarms = Alarms(unit)
        self.settings = Settings(unit)
        self.bms_temperatures = BmsTemperatures(unit)

        # Optional: filled in by setup if the unit serves them.
        self.identity: Identity | None = None
        self.firmware: Firmware | None = None
        self.r5_flows: R5Flows | None = None
        self.mode_limits: ModeLimits | None = None
        self.rg_inputs: BoardInputs | None = None
        self.tz_inputs: BoardInputs | None = None
        self.heat_storage: HeatStorage | None = None
        self.heater_inputs: HeaterInputs | None = None

    async def _async_setup(self) -> None:
        """Read what never changes, and settle which sub-systems this unit has."""
        unit = self.modbus_unit
        self.identity = await read_optional(Identity(unit))
        self.firmware = await read_optional(Firmware(unit))
        self.mode_limits = await read_optional(ModeLimits(unit))
        await self.configuration.async_update()
        await self.digital_inputs.async_update()
        if self.is_r5:
            self.r5_flows = await read_optional(R5Flows(unit))
        if self.digital_inputs.rg_board:
            self.rg_inputs = BoardInputs(unit, base_offset=RG_BOARD_INPUTS)
        if self.digital_inputs.tz_board:
            self.tz_inputs = BoardInputs(unit, base_offset=TZ_BOARD_INPUTS)
        # The heat storage tank is wired to one of the extension boards.
        if self.rg_inputs or self.tz_inputs:
            self.heat_storage = HeatStorage(unit)
            self.heater_inputs = await read_optional(HeaterInputs(unit))

    async def async_update_readings(self) -> UpdateReport:
        """Refresh what the unit measures and does."""
        return await self.async_poll(READINGS)

    async def async_update_settings(self) -> UpdateReport:
        """Refresh what the unit has been set to."""
        return await self.async_poll(SETTINGS)

    async def async_update(self) -> UpdateReport:
        """Refresh every sub-system."""
        report = await self.async_poll(READINGS)
        return await self.async_poll(SETTINGS, report)

    async def async_read_raw(self, names: Iterable[str] = ALL) -> Raw:
        """Every register this device reads, undecoded, for diagnostics."""
        return await super().async_read_raw(names)

    @property
    def is_r5(self) -> bool:
        """Whether this is an R_5 unit, with circulation and levelled power."""
        return self.configuration.fan_regulation is FanRegulation.R5_CONSTANT_FLOW

    @property
    def has_power_levels(self) -> bool:
        """Whether the power is one of the ``R5Power`` levels.

        That holds for an R_5 unit set up for two-zone operation. The web
        interface of the unit gives any other R_5 unit the values 1 to 9
        (Min/Min to Max/Max) in the automatic mode and 1 to 3 (Min, Norm, Max)
        in the other modes; that is untested.
        """
        return self.is_r5 and bool(self.configuration.circulation_with_ventilation)

    @property
    def model(self) -> str:
        """The most this register map tells about the unit type."""
        return "DUPLEX R_5" if self.is_r5 else "DUPLEX"

    @property
    def serial_number(self) -> str | None:
        """The production number, where the unit serves it."""
        return self.identity.serial_number if self.identity else None

    @property
    def firmware_version(self) -> str | None:
        """The control software version, where the unit serves it."""
        return self.firmware.version if self.firmware else None

    @property
    def storage_inputs(self) -> BoardInputs | None:
        """The board whose T1 and T2 measure the heat storage tank."""
        return self.tz_inputs or self.rg_inputs

    def heater_takes_requests(self, number: int) -> bool | None:
        """Whether the unit acts on a request for heating rod 1 or 2.

        It does when the input of the rod is set up for photovoltaic power.
        With another function the unit keeps the request and ignores it.
        ``None`` when the unit does not tell. Read once at setup.
        """
        if number not in (1, 2):
            raise ValueError(f"there is no heating rod {number}")
        if self.heater_inputs is None:
            return None
        inputs = self.heater_inputs
        function = inputs.heater_1 if number == 1 else inputs.heater_2
        if function is None:
            return None
        return function in (
            HeaterInputFunction.PHOTOVOLTAIC,
            HeaterInputFunction.PHOTOVOLTAIC_INDEPENDENT,
        )

    @property
    def available_modes(self) -> tuple[OperatingMode, ...]:
        """The operating modes this unit accepts now.

        These are the conditions of table 3 of the source document, less the
        modes the unit itself says it does not take (``ModeLimits``).
        """
        config = self.configuration
        modes = [OperatingMode.VENTILATION]
        if not config.vav_box_mode:
            modes.insert(0, OperatingMode.AUTOMATIC)
            # The web interface of the unit asks for the damper for both
            # circulation modes.
            if config.circulation_damper:
                if config.circulation_with_ventilation:
                    modes.append(OperatingMode.CIRCULATION_WITH_VENTILATION)
                modes.append(OperatingMode.CIRCULATION)
            if self.sensors.season is Season.NON_HEATING:
                modes.append(OperatingMode.NIGHT_PRECOOLING)
            modes += [OperatingMode.UNBALANCED, OperatingMode.OVERPRESSURE]
        mask = self.mode_limits.writable_modes if self.mode_limits else None
        if mask is not None:
            modes = [mode for mode in modes if mask >> int(mode) & 1]
        return (OperatingMode.OFF, *modes)

    @property
    def r5_power(self) -> R5Power | None:
        """The power level requested now, on an R_5 unit."""
        power = self.control.requested_power
        if not self.has_power_levels or power is None:
            return None
        try:
            return R5Power(power)
        except ValueError:
            return None

    async def async_set_mode(self, mode: OperatingMode) -> None:
        """Request an operating mode the unit accepts now.

        On an R_5 unit the requested power moves to the matching level of the
        family the new mode takes, so the request says what the unit will do.
        The order of the two writes keeps night precooling from ever seeing a
        level of another family, even for the moment between them: with a
        combined level the unit stops its fans in that mode.
        """
        mode = OperatingMode(mode)
        if mode not in self.available_modes:
            raise ValueError(f"the unit does not accept {mode.name.lower()} now")
        # The control panel or the weekly program may have changed the request
        # since the last poll.
        await self.control.async_update()
        level = None
        if (current := self.r5_power) is not None:
            level = r5_power_for_mode(current, mode)
            if level is current:
                level = None
        if level is not None and mode is OperatingMode.NIGHT_PRECOOLING:
            await self.control.async_set_power(level)
            level = None
        if not self._is_set_by_hand("mode_source", "requested_mode", mode):
            await self.control.async_set_mode(mode)
        if level is not None:
            await self.control.async_set_power(level)

    def _is_set_by_hand(self, source: str, field: str, value: int) -> bool:
        """Whether the unit already has this value, set by hand.

        Writing it again would change nothing. Under the weekly program a
        write is still needed, to make the value a temporary override.
        """
        control = self.control
        return (
            getattr(control, source) is ControlSource.MANUAL
            and getattr(control, field) == value
        )

    def _check_power(self, power: int) -> None:
        """Refuse a power value this type of fan regulation does not take."""
        regulation = self.configuration.fan_regulation
        if self.has_power_levels:
            valid = power in tuple(R5Power)
        elif regulation is FanRegulation.R5_CONSTANT_FLOW:
            automatic = self.control.requested_mode is OperatingMode.AUTOMATIC
            valid = 1 <= power <= (9 if automatic else 3)
        elif regulation is FanRegulation.CONSTANT_PRESSURE:
            valid = power in (1, 2)
        elif regulation is FanRegulation.CONSTANT_FLOW:
            valid = 1 <= power <= 100
        elif regulation in (FanRegulation.DIRECT, FanRegulation.ANALOG_INPUTS):
            valid = 12 <= power <= 100
        else:
            # Unknown regulation: the meaning of a value is unknown too.
            valid = False
        if not valid:
            raise ValueError(f"power {power} is not valid for this unit")

    async def async_set_power(self, power: int) -> None:
        """Request a power this unit takes; see ``FanRegulation``.

        On an R_5 unit a level of another family is moved to the matching
        level of the family the requested mode takes.
        """
        power = int(power)
        # Read the requested mode fresh: it decides what a power means.
        await self.control.async_update()
        self._check_power(power)
        mode = self.control.requested_mode
        if self.has_power_levels and mode is not None:
            power = r5_power_for_mode(R5Power(power), mode) or power
        if not self._is_set_by_hand("power_source", "requested_power", power):
            await self.control.async_set_power(power)

    async def async_reset_alarms(self) -> None:
        """Clear the alarms that allow a reset."""
        await self.modbus_unit.write_coil(RESET_ALARMS_COIL, True)

    async def async_reset_filter_interval(self) -> None:
        """Start a new filter change interval, after the filters were changed."""
        await self.modbus_unit.write_coil(RESET_FILTER_INTERVAL_COIL, True)
