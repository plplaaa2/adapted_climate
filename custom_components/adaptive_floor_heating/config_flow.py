"""Collect thermostat inputs; related: const.py, __init__.py and translations/*.json."""

from math import isfinite
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.helpers import entity_registry, selector

from .const import (
    CONF_NATURAL_COOLING_START_HOUR,
    CONF_AWAY_TEMPERATURE,
    CONF_COLD_TOLERANCE,
    CONF_PEAK_OBSERVATION_HOURS,
    MIN_PEAK_OBSERVATION_HOURS, MAX_PEAK_OBSERVATION_HOURS,
    CONF_DEVICE_NAME,
    CONF_CLIMATE_HIGH,
    CONF_CLIMATE_COMMAND_WAIT,
    DEFAULT_CLIMATE_COMMAND_WAIT,
    MAX_CLIMATE_COMMAND_WAIT,
    CONF_CLIMATE_LOW,
    CONF_HEAT_HOT_TOLERANCE,
    CONF_HOME_TEMPERATURE,
    CONF_HOT_TOLERANCE,
    CONF_HEATER,
    CONF_MODE,
    CONF_MIN_OFF,
    CONF_MIN_OFF_MULTIPLIER, MAX_MIN_OFF_MULTIPLIER,
    CONF_MIN_ON,
    CONF_OUTDOOR_TEMPERATURE_SENSOR,
    CONF_SUNRISE_WEATHER_ENTITY,
    CONF_WORKDAY, CONF_TOMORROW,
    CONF_SENSOR_TIMEOUT,
    CONF_HEATER_UNAVAILABLE_GRACE, MAX_HEATER_UNAVAILABLE_GRACE,
    CONF_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES, MAX_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES,
    CONF_INITIAL_MAX_ON_MINUTES, MIN_INITIAL_MAX_ON_MINUTES, MAX_INITIAL_MAX_ON_MINUTES,
    CONF_ROOM_COUNT,
    CONF_TEMPERATURE_SENSOR,
    CONF_ZONE_ID,
    CONF_ZONES,
    CONTEXT_HEATERS,
    DEFAULT_CLIMATE_HIGH,
    DEFAULT_CLIMATE_LOW,
    DEFAULT_DEVICE_NAME,
    DOMAIN,
    MAX_ROOMS,
    MIN_CONFIG_MIN_OFF,
    MODE_MULTI_ZONE_INTEGRATED,
    MIN_INTEGRATED_ROOMS,
    MODE_STANDALONE,
)
from .controller import Settings


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure one thermostat and its optional learning inputs."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Edit control settings; related: controller.Settings and runtime reload."""
        return ControlOptionsFlow()

    def __init__(self) -> None:
        """Keep incomplete room selections inside this flow until completion."""
        self._room_count = 0
        self._zones: list[dict[str, str]] = []
        self._shared_sensor: str | None = None
        self._entry_data: dict[str, Any] = {}
        self._options_draft = {**vars(Settings()), CONF_MIN_OFF: 60 * 60}

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Choose the heater device type. See runtime.py and translations/*.json."""
        return self.async_show_menu(step_id="user", menu_options=["switch_type", "climate_type"])

    async def async_step_switch_type(self, user_input=None):
        """Choose the topology before collecting its entities."""
        return self.async_show_menu(
            step_id="switch_type", menu_options=[MODE_STANDALONE, MODE_MULTI_ZONE_INTEGRATED]
        )

    async def async_step_climate_type(self, user_input=None):
        """Collect a thermostat and setpoints. See runtime.py and translations/*.json."""
        errors = {}
        if user_input is not None:
            heater = user_input.get(CONF_HEATER)
            errors = _validate_climate(self.hass, heater, user_input)
            errors.update(self._validate_temperature_sensor(user_input.get(CONF_TEMPERATURE_SENSOR)))
            if isinstance(heater, str) and heater in self._used_heaters():
                errors[CONF_HEATER] = "duplicate_heater"
            if not errors:
                self.context[CONTEXT_HEATERS] = [heater]
                self._entry_data = {CONF_MODE: MODE_STANDALONE, **self._pair_data(user_input)}
                self._options_draft.update({key: user_input[key] for key in _CLIMATE_TARGETS})
                return await self.async_step_heating_settings()
        return self.async_show_form(
            step_id="climate_type",
            data_schema=self._pair_schema(user_input, domain="climate").extend(
                _climate_target_schema(user_input).schema
            ),
            errors=errors,
        )

    async def async_step_standalone(
        self, user_input: dict[str, Any] | None = None
    ):
        """Collect a single heater and its room temperature sensor."""
        errors = {}
        if user_input is not None:
            errors = self._validate_pair(user_input)
            if not errors:
                pair = self._pair_data(user_input)
                self.context[CONTEXT_HEATERS] = [pair[CONF_HEATER]]
                self._entry_data = {CONF_MODE: MODE_STANDALONE, **pair}
                return await self.async_step_heating_settings()
        return self.async_show_form(
            step_id=MODE_STANDALONE,
            data_schema=self._pair_schema(user_input),
            errors=errors,
        )

    async def async_step_multi_zone_integrated(
        self, user_input: dict[str, Any] | None = None
    ):
        """Choose a room count for one shared climate and temperature sensor."""
        errors = {}
        if user_input is not None:
            count = user_input.get(CONF_ROOM_COUNT)
            if (isinstance(count, bool) or not isinstance(count, (int, float))
                    or not isfinite(count) or count != int(count)
                    or not MIN_INTEGRATED_ROOMS <= count <= MAX_ROOMS):
                errors[CONF_ROOM_COUNT] = "invalid_integrated_room_count"
            else:
                self._room_count = int(count)
                self._zones = []
                self._shared_sensor = None
                self.context[CONTEXT_HEATERS] = []
                return await self.async_step_integrated_sensor()
        return self.async_show_form(
            step_id=MODE_MULTI_ZONE_INTEGRATED,
            data_schema=vol.Schema({
                vol.Required(CONF_ROOM_COUNT, default=2): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_INTEGRATED_ROOMS, max=MAX_ROOMS, step=1,
                        mode=selector.NumberSelectorMode.BOX,
                    )
                )
            }),
            errors=errors,
            description_placeholders={
                "min_rooms": str(MIN_INTEGRATED_ROOMS),
                "max_rooms": str(MAX_ROOMS),
            },
        )

    async def async_step_integrated_sensor(
        self, user_input: dict[str, Any] | None = None
    ):
        """Select one shared indoor sensor before collecting the room switches."""
        if not self._room_count:
            return self.async_abort(reason="invalid_step")
        errors = {}
        if user_input is not None:
            errors = self._validate_temperature_sensor(user_input.get(CONF_TEMPERATURE_SENSOR))
            if not errors:
                self._shared_sensor = user_input[CONF_TEMPERATURE_SENSOR]
                return await self.async_step_integrated_room()
        return self.async_show_form(
            step_id="integrated_sensor",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_TEMPERATURE_SENSOR,
                    description={
                        "suggested_value": (user_input or {}).get(CONF_TEMPERATURE_SENSOR)
                    },
                ): selector.EntitySelector(selector.EntitySelectorConfig(
                    domain="sensor", device_class="temperature"
                ))
            }),
            errors=errors,
        )

    async def async_step_integrated_room(
        self, user_input: dict[str, Any] | None = None
    ):
        """Collect one switch per room and save a single shared sensor."""
        if not self._room_count or self._shared_sensor is None:
            return self.async_abort(reason="invalid_step")
        errors = {}
        if user_input is not None:
            heater = user_input.get(CONF_HEATER)
            errors = self._validate_heater(heater)
            if any(zone[CONF_HEATER] == heater for zone in self._zones):
                errors[CONF_HEATER] = "duplicate_heater"
            if not errors:
                self._zones.append({CONF_ZONE_ID: str(len(self._zones) + 1), CONF_HEATER: heater})
                if len(self._zones) == self._room_count:
                    invalid_sensor = self._validate_temperature_sensor(self._shared_sensor)
                    invalid_heater = any(
                        self._validate_heater(zone[CONF_HEATER]) for zone in self._zones
                    )
                    if invalid_sensor or invalid_heater:
                        return self.async_abort(reason="entities_changed")
                    heaters = [zone[CONF_HEATER] for zone in self._zones]
                    self.context[CONTEXT_HEATERS] = heaters
                    self._entry_data = {
                        CONF_MODE: MODE_MULTI_ZONE_INTEGRATED, CONF_ROOM_COUNT: self._room_count,
                        CONF_ZONES: self._zones, CONF_TEMPERATURE_SENSOR: self._shared_sensor,
                    }
                    return await self.async_step_heating_settings()
                self.context[CONTEXT_HEATERS] = [zone[CONF_HEATER] for zone in self._zones]
                user_input = None
        return self.async_show_form(
            step_id="integrated_room",
            data_schema=vol.Schema({vol.Required(
                CONF_HEATER,
                description={"suggested_value": (user_input or {}).get(CONF_HEATER)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="switch"))}),
            errors=errors,
            description_placeholders={
                "room_number": str(len(self._zones) + 1),
                "room_count": str(self._room_count),
            },
        )

    async def async_step_heating_settings(self, user_input=None):
        # Validate offsets before collecting durations; related: controller.py, translations/*.json.
        # Collect the initial device name only during setup. Related: const.py, entity_naming.py.
        errors = {}
        if user_input is not None:
            candidate = dict(user_input)
            name = candidate.pop(CONF_DEVICE_NAME, DEFAULT_DEVICE_NAME)
            if not isinstance(name, str) or not name.strip():
                errors[CONF_DEVICE_NAME] = "invalid_device_name"
            candidate = {**self._options_draft, **candidate}
            try:
                settings = Settings.from_options(candidate)
            except ValueError as err:
                errors[str(err)] = "invalid_setting"
            else:
                if not errors:
                    self._entry_data[CONF_DEVICE_NAME] = name.strip()
                    self._options_draft = {**candidate, **vars(settings)}
                    return await self.async_step_operating_times()
        return self.async_show_form(
            step_id="heating_settings",
            data_schema=_settings_schema(self._options_draft, _HEATING_SETTING_FIELDS).extend({
                vol.Required(
                    CONF_DEVICE_NAME, default=DEFAULT_DEVICE_NAME,
                    description={"suggested_value": (user_input or {}).get(CONF_DEVICE_NAME)},
                ): str,
            }),
            errors=errors,
        )

    async def async_step_operating_times(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                candidate = {**self._options_draft, **_operating_time_options(user_input)}
                settings = Settings.from_options(candidate)
            except ValueError as err:
                errors[str(err)] = "invalid_setting"
            else:
                if settings.minimum_off_time < MIN_CONFIG_MIN_OFF:
                    errors[CONF_MIN_OFF] = "invalid_setting"
                else:
                    self._options_draft = {**candidate, **vars(settings)}
                    return await self.async_step_preset_temperatures()
        return self.async_show_form(
            step_id="operating_times",
            data_schema=_operating_times_schema(self._options_draft),
            errors=errors,
        )

    async def async_step_preset_temperatures(self, user_input=None):
        """Collect occupancy temperatures after the heating control settings."""
        errors = {}
        if user_input is not None:
            candidate = {**self._options_draft, **user_input}
            try:
                settings = Settings.from_options(candidate)
            except ValueError as err:
                errors[str(err)] = "invalid_setting"
            else:
                self._options_draft = {**candidate, **vars(settings)}
                return await self.async_step_optional_sensors()
        return self.async_show_form(
            step_id="preset_temperatures",
            data_schema=_settings_schema(self._options_draft, _PRESET_FIELDS),
            errors=errors,
        )

    async def async_step_optional_sensors(self, user_input=None):
        """Collect optional learning inputs; related: const.py, translations/*.json."""
        candidate = user_input or {}
        errors = (
            _validate_optional_sensors(self.hass, candidate)
            if user_input is not None else {}
        )
        if user_input is not None and not errors:
            self._options_draft.update({
                key: candidate.get(key) or None for key in _OPTIONAL_SENSOR_FIELDS
            })
            return await self.async_step_confirm()
        return self.async_show_form(
            step_id="optional_sensors",
            data_schema=_optional_sensor_schema(self._options_draft),
            errors=errors,
        )

    async def async_step_confirm(self, user_input=None):
        """Review all setup selections before creating the config entry."""
        if user_input is not None:
            return self.async_create_entry(
                title=self._entry_data[CONF_DEVICE_NAME],
                data=self._entry_data,
                options=self._options_draft,
            )
        return self.async_show_form(
            step_id="confirm",
            description_placeholders=_summary_placeholders(self._options_draft),
        )

    def _used_heaters(self) -> set[str]:
        """Include completed entries and reservations held by other live flows."""
        used: set[str] = set()
        for entry in self._async_current_entries():
            if heater := entry.data.get(CONF_HEATER):
                used.add(heater)
            used.update(
                zone[CONF_HEATER] for zone in entry.data.get(CONF_ZONES, [])
            )
        for flow in self._async_in_progress():
            if flow["flow_id"] != self.flow_id:
                used.update(flow["context"].get(CONTEXT_HEATERS, []))
        return used

    def _validate_pair(self, data: dict[str, Any]) -> dict[str, str]:
        """Validate live states without sending any switch service calls."""
        errors = {}
        for field, domain in (
            (CONF_HEATER, "switch"), (CONF_TEMPERATURE_SENSOR, "sensor")
        ):
            entity_id = data.get(field)
            if not isinstance(entity_id, str) or not entity_id.startswith(f"{domain}."):
                errors[field] = "invalid_entity"
                continue
            state = self.hass.states.get(entity_id)
            if state is None:
                errors[field] = "invalid_entity"
                continue
            if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                errors[field] = "entity_unavailable"
                continue
            if field == CONF_HEATER:
                if state.state not in (STATE_ON, STATE_OFF):
                    errors[field] = "invalid_switch"
                elif entity_id in self._used_heaters():
                    errors[field] = "duplicate_heater"
            elif state.attributes.get(ATTR_DEVICE_CLASS) != "temperature":
                errors[field] = "invalid_temperature"
            elif state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) not in (
                UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT
            ):
                errors[field] = "invalid_unit"
            else:
                try:
                    valid = isfinite(float(state.state))
                except (ValueError, TypeError, OverflowError):
                    valid = False
                if not valid:
                    errors[field] = "invalid_temperature"
        return errors

    def _validate_heater(self, entity_id: Any) -> dict[str, str]:
        errors = {}
        if not isinstance(entity_id, str) or not entity_id.startswith("switch."):
            return {CONF_HEATER: "invalid_entity"}
        state = self.hass.states.get(entity_id)
        if state is None:
            return {CONF_HEATER: "invalid_entity"}
        if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return {CONF_HEATER: "entity_unavailable"}
        if state.state not in (STATE_ON, STATE_OFF):
            return {CONF_HEATER: "invalid_switch"}
        if entity_id in self._used_heaters():
            return {CONF_HEATER: "duplicate_heater"}
        return errors

    def _validate_temperature_sensor(self, entity_id: Any) -> dict[str, str]:
        return _validate_temperature_entity(
            self.hass, entity_id, CONF_TEMPERATURE_SENSOR
        )

    @staticmethod
    def _pair_data(data: dict[str, Any]) -> dict[str, str]:
        """Save only the two entity references accepted by the form."""
        return {key: data[key] for key in (CONF_HEATER, CONF_TEMPERATURE_SENSOR)}

    @staticmethod
    def _pair_schema(data: dict[str, Any] | None, *, domain: str = "switch") -> vol.Schema:
        """Provide filtered entity pickers and preserve inputs after errors."""
        data = data or {}
        return vol.Schema(
            {
                vol.Required(
                    CONF_HEATER, description={"suggested_value": data.get(CONF_HEATER)}
                ): selector.EntitySelector(selector.EntitySelectorConfig(domain=domain)),
                vol.Required(
                    CONF_TEMPERATURE_SENSOR,
                    description={"suggested_value": data.get(CONF_TEMPERATURE_SENSOR)},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
                ),
            }
        )


class ControlOptionsFlow(config_entries.OptionsFlow):
    """Edit control, preset, and optional temperature sensors in ordered steps."""

    def __init__(self) -> None:
        self._options_draft: dict[str, Any] | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        """Start the options flow at heating control settings."""
        if self._options_draft is None:
            self._options_draft = {
                **vars(Settings()), **self.config_entry.options,
            }
            # Drop retired pipe settings when saving options; related: runtime.py, translations/*.json.
            for key in ("supply_temperature_sensor", "return_temperature_sensor"):
                self._options_draft.pop(key, None)
            for key in _OPTIONAL_SENSOR_FIELDS:
                self._options_draft.setdefault(key, None)
            # Preserve the original indoor sensor until the user selects another; related: runtime.py, __init__.py.
            self._options_draft.setdefault(CONF_TEMPERATURE_SENSOR, self.config_entry.data.get(CONF_TEMPERATURE_SENSOR))
        heater = self.config_entry.data.get(CONF_HEATER, "")
        if heater.startswith("climate."):
            return await self.async_step_climate_targets(user_input)
        return await self.async_step_heating_settings(user_input)

    async def async_step_climate_targets(self, user_input=None):
        """Edit the thermostat setpoints. See runtime.py and translations/*.json."""
        errors = {}
        if user_input is not None:
            errors = _validate_climate(self.hass, self.config_entry.data[CONF_HEATER], user_input)
            # Validate the options-only confirmation delay. Related: controller.py, translations/*.json.
            wait = user_input.get(CONF_CLIMATE_COMMAND_WAIT, self._options_draft[CONF_CLIMATE_COMMAND_WAIT])
            try:
                wait = Settings.from_options({CONF_CLIMATE_COMMAND_WAIT: wait}).climate_command_wait
            except ValueError:
                errors[CONF_CLIMATE_COMMAND_WAIT] = "invalid_setting"
            if not errors:
                self._options_draft.update({key: user_input[key] for key in _CLIMATE_TARGETS})
                self._options_draft[CONF_CLIMATE_COMMAND_WAIT] = wait
                return await self.async_step_heating_settings()
        return self.async_show_form(
            step_id="climate_targets",
            data_schema=_climate_target_schema({**self._options_draft, **(user_input or {})}).extend({
                vol.Optional(CONF_CLIMATE_COMMAND_WAIT, default=self._options_draft.get(
                    CONF_CLIMATE_COMMAND_WAIT, DEFAULT_CLIMATE_COMMAND_WAIT
                )): selector.NumberSelector(selector.NumberSelectorConfig(
                    min=1, max=MAX_CLIMATE_COMMAND_WAIT, step=1, unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )),
            }),
            errors={"base" if key == CONF_HEATER else key: error for key, error in errors.items()},
        )

    async def async_step_heating_settings(self, user_input=None):
        # Validate offsets before collecting durations; related: controller.py, translations/*.json.
        errors = {}
        if user_input is not None:
            candidate = {**self._options_draft, **user_input}
            try:
                settings = Settings.from_options(candidate)
            except ValueError as err:
                errors[str(err)] = "invalid_setting"
            else:
                self._options_draft = {**candidate, **vars(settings)}
                return await self.async_step_operating_times()
        return self.async_show_form(
            step_id="heating_settings",
            data_schema=_settings_schema(self._options_draft, _HEATING_SETTING_FIELDS),
            errors=errors,
        )

    async def async_step_operating_times(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                candidate = {**self._options_draft, **_operating_time_options(user_input)}
                settings = Settings.from_options(candidate)
            except ValueError as err:
                errors[str(err)] = "invalid_setting"
            else:
                if (settings.minimum_off_time < MIN_CONFIG_MIN_OFF
                        and settings.minimum_off_time != self._options_draft[CONF_MIN_OFF]):
                    errors[CONF_MIN_OFF] = "invalid_setting"
                else:
                    self._options_draft = {**candidate, **vars(settings)}
                    return await self.async_step_preset_temperatures()
        return self.async_show_form(
            step_id="operating_times",
            data_schema=_operating_times_schema(self._options_draft),
            errors=errors,
        )

    async def async_step_preset_temperatures(self, user_input=None):
        errors = {}
        if user_input is not None:
            candidate = {**self._options_draft, **user_input}
            try:
                settings = Settings.from_options(candidate)
            except ValueError as err:
                errors[str(err)] = "invalid_setting"
            else:
                self._options_draft = {**candidate, **vars(settings)}
                return await self.async_step_optional_sensors()
        return self.async_show_form(
            step_id="preset_temperatures",
            data_schema=_settings_schema(self._options_draft, _PRESET_FIELDS),
            errors=errors,
        )

    async def async_step_optional_sensors(self, user_input=None):
        candidate = user_input or {}
        errors = (
            _validate_optional_sensors(self.hass, candidate)
            if user_input is not None else {}
        )
        if user_input is not None and CONF_TEMPERATURE_SENSOR in candidate:
            errors.update(_validate_temperature_entity(self.hass, candidate[CONF_TEMPERATURE_SENSOR], CONF_TEMPERATURE_SENSOR))
        if user_input is not None and not errors:
            self._options_draft.update({
                key: candidate.get(key) or None for key in _OPTIONAL_SENSOR_FIELDS
            })
            if CONF_TEMPERATURE_SENSOR in candidate:
                self._options_draft[CONF_TEMPERATURE_SENSOR] = candidate[CONF_TEMPERATURE_SENSOR]
            return await self.async_step_confirm()
        return self.async_show_form(
            step_id="optional_sensors",
            data_schema=_optional_sensor_schema(self._options_draft).extend({
                vol.Required(CONF_TEMPERATURE_SENSOR, description={
                    "suggested_value": candidate.get(CONF_TEMPERATURE_SENSOR, self._options_draft.get(CONF_TEMPERATURE_SENSOR))
                }): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="temperature")),
            }),
            errors=errors,
        )

    async def async_step_confirm(self, user_input=None):
        """Review all option changes before saving and reloading the entry."""
        if user_input is not None:
            return self.async_create_entry(title="", data=self._options_draft)
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={**_summary_placeholders(self._options_draft),
                                      CONF_TEMPERATURE_SENSOR: self._options_draft.get(CONF_TEMPERATURE_SENSOR) or "—"},
        )


# Climate options are entered in °C and compared to the device's HA-exposed range.
# Related: runtime.py and translations/*.json.
_CLIMATE_TARGETS = {CONF_CLIMATE_LOW: DEFAULT_CLIMATE_LOW, CONF_CLIMATE_HIGH: DEFAULT_CLIMATE_HIGH}


def _climate_target_schema(data):
    defaults = {**_CLIMATE_TARGETS, **(data or {})}
    return vol.Schema({
        vol.Required(key, default=defaults[key]): selector.NumberSelector(
            selector.NumberSelectorConfig(step="any", unit_of_measurement="°C",
                                          mode=selector.NumberSelectorMode.BOX)
        )
        for key in _CLIMATE_TARGETS
    })


def _validate_climate(hass, heater, data):
    if not isinstance(heater, str) or not heater.startswith("climate."):
        return {CONF_HEATER: "invalid_entity"}
    state = hass.states.get(heater)
    if state is None:
        return {CONF_HEATER: "invalid_entity"}
    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return {CONF_HEATER: "entity_unavailable"}
    registered = entity_registry.async_get(hass).async_get(heater)
    attrs = state.attributes
    # Climate actuation is confirmed by setpoint reports; related: runtime.py.
    if ((registered is not None and registered.platform == DOMAIN)
            or state.state not in ("off", "heat")
            or "heat" not in attrs.get("hvac_modes", ())
            or not attrs.get("supported_features", 0) & 1):  # ClimateEntityFeature.TARGET_TEMPERATURE
        return {CONF_HEATER: "invalid_climate"}
    errors = {}
    fahrenheit = hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT
    native_targets = {}
    for key in _CLIMATE_TARGETS:
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
            errors[key] = "invalid_climate_target"
            continue
        native = value * 9 / 5 + 32 if fahrenheit else value
        native_targets[key] = native
        if not attrs.get("min_temp", float("inf")) <= native <= attrs.get("max_temp", -float("inf")):
            errors[key] = "invalid_climate_target"
    # Confirmation windows must not overlap after HA rounds displayed temperatures.
    if not errors and native_targets[CONF_CLIMATE_HIGH] - native_targets[CONF_CLIMATE_LOW] <= (
        1.0 if fahrenheit else 0.1
    ) + 1e-6:
        errors[CONF_CLIMATE_HIGH] = "invalid_climate_order"
    return errors


_HEATING_SETTING_FIELDS = (
    (CONF_COLD_TOLERANCE, 0.1, 2.0, 0.1, "°C"),
    (CONF_HOT_TOLERANCE, 0.1, 2.0, 0.1, "°C"),
    (CONF_HEAT_HOT_TOLERANCE, 0.0, 2.0, 0.1, "°C"),
)
_OPERATING_TIME_FIELDS = (
    # Save pre-ON evidence after this local hour; related: natural_cooling.py, frontend/panel.js.
    (CONF_NATURAL_COOLING_START_HOUR, 12, 18, 1, "h"),
    (CONF_MIN_ON, 0, 60, 0.01, "min"),
    (CONF_INITIAL_MAX_ON_MINUTES, MIN_INITIAL_MAX_ON_MINUTES, MAX_INITIAL_MAX_ON_MINUTES, 1, "min"),
    (CONF_MIN_OFF, MIN_CONFIG_MIN_OFF // 60, 60, 0.01, "min"),
    # Share the runtime factor across setup and options. Related: controller.py, translations/*.json.
    (CONF_MIN_OFF_MULTIPLIER, 0, MAX_MIN_OFF_MULTIPLIER, 0.1, "×"),
    (CONF_SENSOR_TIMEOUT, 60, 3600, 1, "s"),
    (CONF_HEATER_UNAVAILABLE_GRACE, 0, MAX_HEATER_UNAVAILABLE_GRACE, 1, "s"),
    # Return to the previous mode after a deliberate manual override; related: runtime.py.
    (CONF_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES, 0,
     MAX_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES, 1, "min"),
)
_PRESET_FIELDS = (
    (CONF_HOME_TEMPERATURE, 18, 30, 0.1, "°C"),
    (CONF_AWAY_TEMPERATURE, 18, 30, 0.1, "°C"),
)
_OPTIONAL_SENSOR_FIELDS = {
    CONF_OUTDOOR_TEMPERATURE_SENSOR: {"domain": "sensor", "device_class": "temperature"},
    CONF_SUNRISE_WEATHER_ENTITY: {"domain": "weather"},
    CONF_WORKDAY: {"domain": "binary_sensor"},
    CONF_TOMORROW: {"domain": "binary_sensor"},
}


# Expose only editable options, using the same units and checks as ControlOptionsFlow.
# Related: curve_api.py, controller.py, frontend/panel.js.
def panel_options(hass, entry, changes=None, previous=None):
    heater = entry.data.get(CONF_HEATER, "")
    # Active bands only. Related: controller.py, frontend/panel.js.
    numbers = [*_HEATING_SETTING_FIELDS, *_OPERATING_TIME_FIELDS,
               ("sunrise_delay_minutes", 0, 180, 1, "min"),
               ("sunset_advance_minutes", 0, 180, 1, "min"),
               (CONF_PEAK_OBSERVATION_HOURS, MIN_PEAK_OBSERVATION_HOURS, MAX_PEAK_OBSERVATION_HOURS, 1, "h"),
               *_PRESET_FIELDS]
    sensors = {CONF_TEMPERATURE_SENSOR: {"domain": "sensor", "device_class": "temperature"},
               **_OPTIONAL_SENSOR_FIELDS}
    options = {**vars(Settings()), CONF_TEMPERATURE_SENSOR: entry.data.get(CONF_TEMPERATURE_SENSOR),
               **entry.options}
    if heater.startswith("climate."):
        numbers.extend((key, None, None, 0.1, "°C") for key in _CLIMATE_TARGETS)
        numbers.append((CONF_CLIMATE_COMMAND_WAIT, 1, MAX_CLIMATE_COMMAND_WAIT, 1, "s"))
        options = {**_CLIMATE_TARGETS, **options}
    values = {key: options.get(key) for key in sensors}
    for key, *_ in numbers:
        values[key] = _minutes(options[key]) if key in (CONF_MIN_ON, CONF_MIN_OFF) else options[key]
    if changes is None:
        return {"values": values, "numbers": numbers, "sensors": sensors}
    if previous != values:
        return {"error": "stale"}
    if not changes or changes.keys() - values.keys():
        return {"error": "invalid"}
    for key, value in changes.items():
        if key in sensors:
            if value is not None and not isinstance(value, str):
                return {"error": key}
        elif type(value) not in (int, float):
            return {"error": key}
        else:
            try:
                if not isfinite(value):
                    return {"error": key}
            except OverflowError:
                return {"error": key}
    try:
        candidate = {**options, **_operating_time_options(changes)}
        settings = Settings.from_options(candidate)
    except ValueError as err:
        return {"error": str(err)}
    if settings.minimum_off_time < MIN_CONFIG_MIN_OFF and settings.minimum_off_time != options[CONF_MIN_OFF]:
        return {"error": CONF_MIN_OFF}
    errors = _validate_optional_sensors(hass, candidate)
    errors.update(_validate_temperature_entity(hass, candidate[CONF_TEMPERATURE_SENSOR], CONF_TEMPERATURE_SENSOR))
    if heater.startswith("climate."):
        errors.update(_validate_climate(hass, heater, candidate))
    if errors:
        return {"error": next(iter(errors))}
    for key in ("supply_temperature_sensor", "return_temperature_sensor", "hold_cold_tolerance", "hold_hot_tolerance"):
        candidate.pop(key, None)
    hass.config_entries.async_update_entry(entry, options={**candidate, **vars(settings)})
    return panel_options(hass, entry)


# Convert only the form values, keeping saved timers in seconds. Related: controller.py, translations/*.json.
def _minutes(seconds):
    return round(seconds / 60, 2)


def _operating_times_schema(options):
    defaults = {**options, **{key: _minutes(options[key]) for key in (CONF_MIN_ON, CONF_MIN_OFF)}}
    fields = [
        (key, min(lower, defaults[key]) if key == CONF_MIN_OFF else lower, upper, step, unit)
        for key, lower, upper, step, unit in _OPERATING_TIME_FIELDS
    ]
    return _settings_schema(defaults, fields)


def _operating_time_options(user_input):
    options = dict(user_input)
    for key in (CONF_MIN_ON, CONF_MIN_OFF):
        if key in options:
            value = options[key]
            if type(value) not in (int, float) or not 0 <= value <= 60:
                raise ValueError(key)
            options[key] = round(value * 60)
    return options


def _settings_schema(defaults, fields):
    """Build a short number form for the selected control or preset fields."""
    schema = {}
    for key, lower, upper, step, unit in fields:
        schema[vol.Required(key, default=defaults[key])] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=lower, max=upper, step=step, unit_of_measurement=unit,
                mode=selector.NumberSelectorMode.BOX,
            )
        )
    return vol.Schema(schema)


def _optional_sensor_schema(defaults):
    """Build optional entity selectors by domain; related: translations/*.json."""
    return vol.Schema({vol.Optional(
        key,
        description={"suggested_value": defaults.get(key)},
    ): selector.EntitySelector(selector.EntitySelectorConfig(**config))
        for key, config in _OPTIONAL_SENSOR_FIELDS.items()})


def _summary_placeholders(options):
    """Format the draft so the final setup step can display a clear summary."""
    return {
        **{key: options.get(key) or "—" for key in _OPTIONAL_SENSOR_FIELDS},
        **{
            CONF_HOME_TEMPERATURE: str(options[CONF_HOME_TEMPERATURE]),
            CONF_AWAY_TEMPERATURE: str(options[CONF_AWAY_TEMPERATURE]),
            CONF_COLD_TOLERANCE: str(options[CONF_COLD_TOLERANCE]),
            CONF_HOT_TOLERANCE: str(options[CONF_HOT_TOLERANCE]),
            CONF_HEAT_HOT_TOLERANCE: str(options[CONF_HEAT_HOT_TOLERANCE]),
            CONF_MIN_ON: f"{_minutes(options[CONF_MIN_ON]):g}",
            CONF_INITIAL_MAX_ON_MINUTES: str(options[CONF_INITIAL_MAX_ON_MINUTES]),
            CONF_MIN_OFF: f"{_minutes(options[CONF_MIN_OFF]):g}",
            CONF_MIN_OFF_MULTIPLIER: f"{options[CONF_MIN_OFF_MULTIPLIER]:.1f}",
            CONF_SENSOR_TIMEOUT: str(options[CONF_SENSOR_TIMEOUT]),
            CONF_HEATER_UNAVAILABLE_GRACE: str(options[CONF_HEATER_UNAVAILABLE_GRACE]),
            CONF_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES: str(options[CONF_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES]),
        },
    }


def _validate_optional_sensors(hass, data):
    """Validate the selected entity domains; related: const.py."""
    outdoor = data.get(CONF_OUTDOOR_TEMPERATURE_SENSOR)
    errors = (_validate_temperature_entity(hass, outdoor, CONF_OUTDOOR_TEMPERATURE_SENSOR)
              if outdoor not in (None, "") else {})
    weather = data.get(CONF_SUNRISE_WEATHER_ENTITY)
    if weather not in (None, "") and (
        not isinstance(weather, str) or not weather.startswith("weather.") or hass.states.get(weather) is None
    ):
        errors[CONF_SUNRISE_WEATHER_ENTITY] = "invalid_entity"
    # Never reuse today's flag for a different local date. Related: runtime.py.
    for key in (CONF_WORKDAY, CONF_TOMORROW):
        entity = data.get(key)
        if entity and (not isinstance(entity, str) or not entity.startswith("binary_sensor.")
                       or hass.states.get(entity) is None):
            errors[key] = "invalid_entity"
    if data.get(CONF_TOMORROW) and (not data.get(CONF_WORKDAY)
                                   or data[CONF_TOMORROW] == data[CONF_WORKDAY]):
        errors[CONF_TOMORROW] = "invalid_entity"
    return errors


def _validate_temperature_entity(hass, entity_id, field):
    """Validate one existing finite °C/°F sensor with temperature device class."""
    if not isinstance(entity_id, str) or not entity_id.startswith("sensor."):
        return {field: "invalid_entity"}
    state = hass.states.get(entity_id)
    if state is None:
        return {field: "invalid_entity"}
    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return {field: "entity_unavailable"}
    if state.attributes.get(ATTR_DEVICE_CLASS) != "temperature":
        return {field: "invalid_temperature"}
    if state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) not in (
        UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT
    ):
        return {field: "invalid_unit"}
    try:
        valid = isfinite(float(state.state))
    except (ValueError, TypeError, OverflowError):
        valid = False
    return {} if valid else {field: "invalid_temperature"}
