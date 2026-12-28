"""Flow behavior tests with HA boundary doubles; related: config_flow.py.

Run using unittest and real voluptuous. These checks do not replace HA integration
or frontend tests; the doubles model only the flow return values and state APIs.
"""

import importlib
import json
from pathlib import Path
from string import Formatter
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import voluptuous as vol


class FlowBoundary:
    """Model HA's form results and completed/in-progress entry lookups."""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    def async_show_menu(self, **kwargs):
        return {"type": "menu", **kwargs}

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}

    def async_abort(self, **kwargs):
        return {"type": "abort", **kwargs}

    def _async_current_entries(self):
        return self.hass.entries

    def _async_in_progress(self):
        return self.hass.progress


class SelectorBoundary:
    """Retain selector metadata while voluptuous validates required fields."""

    def __init__(self, config):
        self.config = config

    def __call__(self, value):
        return value


def ha_boundaries():
    """Build isolated HA interfaces without installing or starting Home Assistant."""
    modules = {
        name: types.ModuleType(name)
        for name in (
            "homeassistant", "homeassistant.config_entries", "homeassistant.core",
            "homeassistant.const", "homeassistant.helpers", "homeassistant.helpers.selector",
            "homeassistant.helpers.entity_registry",
        )
    }
    modules["homeassistant"].__path__ = []
    modules["homeassistant.helpers"].__path__ = []
    entries = modules["homeassistant.config_entries"]
    entries.ConfigFlow = FlowBoundary
    entries.OptionsFlow = FlowBoundary
    entries.ConfigEntry = SimpleNamespace
    modules["homeassistant.core"].HomeAssistant = SimpleNamespace
    modules["homeassistant.core"].callback = lambda func: func
    const = modules["homeassistant.const"]
    for key, value in {
        "ATTR_DEVICE_CLASS": "device_class", "ATTR_UNIT_OF_MEASUREMENT": "unit_of_measurement",
        "STATE_OFF": "off", "STATE_ON": "on", "STATE_UNAVAILABLE": "unavailable",
        "STATE_UNKNOWN": "unknown",
    }.items():
        setattr(const, key, value)
    const.UnitOfTemperature = SimpleNamespace(CELSIUS="°C", FAHRENHEIT="°F")
    selector = modules["homeassistant.helpers.selector"]
    selector.EntitySelector = selector.NumberSelector = SelectorBoundary
    selector.EntitySelectorConfig = selector.NumberSelectorConfig = dict
    selector.NumberSelectorMode = SimpleNamespace(BOX="box")
    modules["homeassistant.helpers.entity_registry"].async_get = (
        lambda hass: SimpleNamespace(async_get=lambda entity_id: None)
    )
    return modules


class ConfigFlowTests(unittest.IsolatedAsyncioTestCase):
    """Exercise branches, invalid input, reservation conflicts, and final data."""

    @classmethod
    def setUpClass(cls):
        cls.module_patch = patch.dict(sys.modules, ha_boundaries())
        cls.module_patch.start()
        cls.flow_module = importlib.import_module(
            "custom_components.adaptive_floor_heating.config_flow"
        )

    @classmethod
    def tearDownClass(cls):
        cls.module_patch.stop()

    def setUp(self):
        self.states = {}
        self.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.states.get), entries=[], progress=[],
            services=SimpleNamespace(async_call=AsyncMock()),
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°C")),
        )
        for i in range(1, 34):
            self.states[f"switch.room_{i}"] = SimpleNamespace(state="off", attributes={})
            self.states[f"sensor.room_{i}"] = SimpleNamespace(
                state="21.5", attributes={"device_class": "temperature", "unit_of_measurement": "°C"}
            )
        self.flow = self.new_flow("first")

    def tearDown(self):
        self.hass.services.async_call.assert_not_called()

    # Verify option boundaries without operating a heater. Related: config_flow.py, curve_api.py.
    def test_panel_options(self):
        entry = SimpleNamespace(data=self.pair(1), options={"other": 7})
        self.hass.config_entries = SimpleNamespace(
            async_update_entry=lambda target, options: setattr(target, "options", options))
        edit = self.flow_module.panel_options
        before = edit(self.hass, entry)["values"]
        for key, value in (("heater", "switch.room_2"), ("climate_low", 20),
                           ("temperature_sensor", None), ("minimum_on_time", 61),
                           ("tomorrow_workday_sensor", "binary_sensor.missing")):
            self.assertIn("error", edit(self.hass, entry, {key: value}, before))
        self.assertEqual(entry.options, {"other": 7})
        result = edit(self.hass, entry, {"minimum_on_time": 7.5, "temperature_sensor": "sensor.room_2"}, before)
        self.assertEqual(result["values"]["temperature_sensor"], "sensor.room_2")
        self.assertEqual(entry.options["minimum_on_time"], 450)
        self.assertEqual(entry.options["other"], 7)
        self.assertEqual(edit(self.hass, entry, {"minimum_on_time": 4}, before), {"error": "stale"})
        # Verify retired settings. Related: config_flow.py.
        offsets = {"sunrise_delay_minutes": 20, "sunset_advance_minutes": 35}
        for key in offsets:
            self.assertEqual(result["values"][key], 60)
            for invalid in (-1, 181, 1.5, True):
                self.assertIn("error", edit(self.hass, entry, {key: invalid}, result["values"]))
        saved = edit(self.hass, entry, {**offsets, "peak_observation_hours": 8}, result["values"])
        for key, value in offsets.items():
            self.assertEqual(saved["values"][key], value)
        self.assertEqual(saved["values"]["peak_observation_hours"], 8)
        for key in ("hold_cold_tolerance", "hold_hot_tolerance"):
            self.assertNotIn(key, saved["values"])
            self.assertIn("error", edit(self.hass, entry, {key: .15}, saved["values"]))

    # Verify the manual-override auto-recovery option default and bounds. Related: runtime.py, controller.py.
    def test_external_override_auto_recovery_option(self):
        entry = SimpleNamespace(data=self.pair(1), options={})
        self.hass.config_entries = SimpleNamespace(
            async_update_entry=lambda target, options: setattr(target, "options", options))
        edit = self.flow_module.panel_options
        before = edit(self.hass, entry)["values"]
        self.assertEqual(before["external_override_auto_recovery_minutes"], 0)
        for invalid in (-1, 721, 1.5, True):
            self.assertIn("error", edit(self.hass, entry, {"external_override_auto_recovery_minutes": invalid}, before))
        saved = edit(self.hass, entry, {"external_override_auto_recovery_minutes": 30}, before)
        self.assertEqual(saved["values"]["external_override_auto_recovery_minutes"], 30)
        self.assertEqual(entry.options["external_override_auto_recovery_minutes"], 30)

    # The options form and panel share storage-only collection limits. Related: natural_cooling.py.
    def test_natural_cooling_collection_option(self):
        entry = SimpleNamespace(data=self.pair(1), options={})
        self.hass.config_entries = SimpleNamespace(
            async_update_entry=lambda target, options: setattr(target, "options", options))
        edit = self.flow_module.panel_options
        before = edit(self.hass, entry)["values"]
        self.assertEqual(before["natural_cooling_start_hour"],15)
        for invalid in (11,19,15.5,True):
            self.assertIn("error",edit(self.hass,entry,{"natural_cooling_start_hour":invalid},before))
        saved=edit(self.hass,entry,{"natural_cooling_start_hour":18},before)
        self.assertEqual(saved["values"]["natural_cooling_start_hour"],18)

    def new_flow(self, flow_id):
        flow = self.flow_module.ConfigFlow()
        flow.hass, flow.flow_id, flow.context = self.hass, flow_id, {}
        self.hass.progress.append({"flow_id": flow_id, "context": flow.context})
        return flow

    @staticmethod
    def pair(i):
        return {"heater": f"switch.room_{i}", "temperature_sensor": f"sensor.room_{i}"}

    # Match the flow's values to both translations; related: config_flow.py, translations/*.json.
    def assert_confirmation_placeholders(self, category, form):
        translations = Path(self.flow_module.__file__).with_name("translations")
        for language in ("en", "ko"):
            with self.subTest(category=category, language=language):
                messages = json.loads((translations / f"{language}.json").read_text(encoding="utf-8"))
                description = messages[category]["step"]["confirm"]["description"]
                fields = {name for _, name, _, _ in Formatter().parse(description) if name is not None}
                self.assertEqual(fields, set(form["description_placeholders"]))

    async def finish_setup(self, flow, **name_input):
        """Complete the ordered heating, preset, sensor, and confirmation pages."""
        heating = await flow.async_step_heating_settings({
            "cold_tolerance": 0.5, "hot_tolerance": 0.5,
            "heat_hot_tolerance": 0.0,
            **name_input,
        })
        self.assertEqual(heating["step_id"], "operating_times")
        self.assertNotIn("cold_tolerance", {str(key) for key in heating["data_schema"].schema})
        self.assertEqual(heating["data_schema"]({})["minimum_off_time"], 60)
        self.assertEqual(heating["data_schema"]({})["minimum_off_multiplier"], 2.0)
        self.assertEqual(heating["data_schema"]({})["external_override_auto_recovery_minutes"], 0)
        self.assertEqual(heating["data_schema"]({})["minimum_on_time"], 15)
        times = await flow.async_step_operating_times({
            "minimum_on_time": 15, "minimum_off_time": 60, "sensor_timeout": 900,
            "minimum_off_multiplier": 0.5,
        })
        self.assertEqual(times["step_id"], "preset_temperatures")
        sensors = await flow.async_step_preset_temperatures({
            "home_temperature": 23.0, "away_temperature": 18.0,
        })
        self.assertEqual(sensors["step_id"], "optional_sensors")
        confirm = await flow.async_step_optional_sensors({})
        self.assertEqual(confirm["step_id"], "confirm")
        self.assert_confirmation_placeholders("config", confirm)
        return await flow.async_step_confirm({"confirm": True})

    async def test_menu_and_standalone_data(self):
        menu = await self.flow.async_step_user()
        self.assertEqual(menu["menu_options"], ["switch_type", "climate_type"])
        menu = await self.flow.async_step_switch_type()
        self.assertEqual(menu["menu_options"], ["standalone", "multi_zone_integrated"])
        form = await self.flow.async_step_standalone()
        with self.assertRaises(vol.Invalid):
            form["data_schema"]({"heater": "switch.room_1"})
        result = await self.flow.async_step_standalone(self.pair(1))
        self.assertEqual(result["step_id"], "heating_settings")
        result = await self.finish_setup(self.flow)
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["title"], "Adaptive Heating Climate")
        self.assertEqual(result["data"], {
            "mode": "standalone", "device_name": "Adaptive Heating Climate", **self.pair(1),
        })
        self.assertEqual(result["options"]["home_temperature"], 23.0)
        self.assertIsNone(result["options"]["outdoor_temperature_sensor"])

    async def test_climate_targets_default_validate_and_are_editable(self):
        self.states["climate.boiler"] = SimpleNamespace(state="heat", attributes={
            "hvac_modes": ["heat", "off"], "supported_features": 1,
            "min_temp": 10, "max_temp": 32, "temperature": 21,
        })
        form = await self.flow.async_step_climate_type()
        inputs = form["data_schema"]({"heater": "climate.boiler", "temperature_sensor": "sensor.room_1"})
        self.assertEqual((inputs["climate_low"], inputs["climate_high"]), (18, 30))
        invalid = await self.flow.async_step_climate_type({**inputs, "climate_high": 35})
        self.assertEqual(invalid["errors"], {"climate_high": "invalid_climate_target"})
        invalid = await self.flow.async_step_climate_type({**inputs, "climate_high": 17})
        self.assertEqual(invalid["errors"], {"climate_high": "invalid_climate_order"})
        result = await self.flow.async_step_climate_type(inputs)
        self.assertEqual(result["step_id"], "heating_settings")
        entry = await self.finish_setup(self.flow)
        flow = self.flow_module.ControlOptionsFlow()
        flow.hass = self.hass
        flow.config_entry = SimpleNamespace(data=entry["data"], options=entry["options"])
        result = await flow.async_step_init()
        self.assertEqual(result["step_id"], "climate_targets")
        targets = {"climate_low": 16, "climate_high": 29}
        self.assertEqual(result["data_schema"](targets)["climate_command_wait"], 1)
        invalid = await flow.async_step_climate_targets({**targets, "climate_command_wait": 0})
        self.assertEqual(invalid["errors"], {"climate_command_wait": "invalid_setting"})
        result = await flow.async_step_climate_targets({**targets, "climate_command_wait": 45})
        self.assertEqual(result["step_id"], "heating_settings")
        self.assertEqual(flow._options_draft["climate_low"], 16)
        self.assertEqual(flow._options_draft["climate_command_wait"], 45)

    async def test_integrated_multi_room_uses_one_sensor_and_unique_switches(self):
        result = await self.flow.async_step_multi_zone_integrated({"room_count": 2})
        self.assertEqual(result["type"], "form")
        result = await self.flow.async_step_integrated_sensor({"temperature_sensor": "sensor.room_10"})
        self.assertEqual(result["type"], "form")
        result = await self.flow.async_step_integrated_room({"heater": "switch.room_1"})
        self.assertEqual(result["description_placeholders"]["room_number"], "2")
        result = await self.flow.async_step_integrated_room({"heater": "switch.room_2"})
        self.assertEqual(result["step_id"], "heating_settings")
        result = await self.finish_setup(self.flow)
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"], {
            "mode": "multi_zone_integrated", "room_count": 2,
            "device_name": "Adaptive Heating Climate",
            "zones": [{"zone_id": "1", "heater": "switch.room_1"},
                      {"zone_id": "2", "heater": "switch.room_2"}],
            "temperature_sensor": "sensor.room_10",
        })

    async def test_integrated_flow_rejects_too_few_rooms_and_duplicates(self):
        result = await self.flow.async_step_multi_zone_integrated({"room_count": 1})
        self.assertEqual(result["errors"], {"room_count": "invalid_integrated_room_count"})
        await self.flow.async_step_multi_zone_integrated({"room_count": 2})
        await self.flow.async_step_integrated_sensor({"temperature_sensor": "sensor.room_1"})
        await self.flow.async_step_integrated_room({"heater": "switch.room_1"})
        result = await self.flow.async_step_integrated_room({"heater": "switch.room_1"})
        self.assertEqual(result["errors"], {"heater": "duplicate_heater"})
        result = await self.flow.async_step_integrated_room({"heater": "switch.room_2"})
        result = await self.finish_setup(self.flow)
        self.assertEqual(result["type"], "create_entry")

    async def test_integrated_flow_rechecks_shared_sensor_before_saving(self):
        await self.flow.async_step_multi_zone_integrated({"room_count": 2})
        await self.flow.async_step_integrated_sensor({"temperature_sensor": "sensor.room_1"})
        await self.flow.async_step_integrated_room({"heater": "switch.room_1"})
        self.states["sensor.room_1"].state = "unavailable"
        result = await self.flow.async_step_integrated_room({"heater": "switch.room_2"})
        self.assertEqual(result, {"type": "abort", "reason": "entities_changed"})

    async def test_optional_sensors_require_temperature_class_and_remain_optional(self):
        await self.flow.async_step_standalone(self.pair(1))
        await self.flow.async_step_heating_settings({
            "cold_tolerance": 0.5, "hot_tolerance": 0.5,
            "heat_hot_tolerance": 0.0, "minimum_on_time": 900,
            "minimum_off_time": 1800, "sensor_timeout": 900,
        })
        await self.flow.async_step_preset_temperatures({
            "home_temperature": 23.0, "away_temperature": 18.0,
        })
        form = await self.flow.async_step_optional_sensors()
        self.assertEqual(form["data_schema"]({}), {})
        fields = {str(key): field.config for key, field in form["data_schema"].schema.items()}
        self.assertEqual(fields, {
            "outdoor_temperature_sensor": {"domain": "sensor", "device_class": "temperature"},
            "sunrise_weather_entity": {"domain": "weather"},
            "workday_sensor": {"domain": "binary_sensor"},
            "tomorrow_workday_sensor": {"domain": "binary_sensor"},
        })
        invalid = await self.flow.async_step_optional_sensors({"workday_sensor": "sensor.room_3"})
        self.assertEqual(invalid["errors"], {"workday_sensor": "invalid_entity"})
        wrong_domain = await self.flow.async_step_optional_sensors({"sunrise_weather_entity": "sensor.room_3"})
        self.assertEqual(wrong_domain["errors"], {"sunrise_weather_entity": "invalid_entity"})
        self.states["sensor.room_3"].attributes["device_class"] = "humidity"
        result = await self.flow.async_step_optional_sensors({
            "outdoor_temperature_sensor": "sensor.room_3",
        })
        self.assertEqual(result["errors"], {"outdoor_temperature_sensor": "invalid_temperature"})

    async def test_setup_requires_explicit_final_confirmation(self):
        await self.flow.async_step_standalone(self.pair(1))
        result = await self.finish_setup(self.flow)
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["options"]["minimum_off_time"], 3600)
        self.assertEqual(result["options"]["minimum_off_multiplier"], 0.5)

    async def test_options_save_only_after_final_confirmation(self):
        flow = self.flow_module.ConfigFlow.async_get_options_flow(None)
        flow.config_entry = SimpleNamespace(data={}, options={
            "minimum_off_time": 1801,
            "supply_temperature_sensor": "sensor.removed_supply",
            "return_temperature_sensor": "sensor.removed_return",
        })
        flow.hass = self.hass
        result = await flow.async_step_init({})
        self.assertEqual(result["step_id"], "operating_times")
        result = await flow.async_step_operating_times({"minimum_off_time": 29})
        self.assertEqual(result["errors"], {"minimum_off_time": "invalid_setting"})
        defaults = result["data_schema"]({})
        self.assertEqual(defaults["minimum_off_time"], 30.02)
        self.assertEqual(defaults["minimum_off_multiplier"], 2.0)
        defaults["minimum_off_multiplier"] = 0
        result = await flow.async_step_operating_times(defaults)
        self.assertEqual(result["step_id"], "preset_temperatures")
        result = await flow.async_step_preset_temperatures({"home_temperature": 24, "away_temperature": 19})
        self.assertEqual(result["step_id"], "optional_sensors")
        self.states["weather.home"] = SimpleNamespace(state="sunny")
        result = await flow.async_step_optional_sensors({
            "outdoor_temperature_sensor": "sensor.room_3", "sunrise_weather_entity": "weather.home",
        })
        self.assertEqual(result["step_id"], "confirm")
        self.assert_confirmation_placeholders("options", result)
        self.assertEqual(result["description_placeholders"]["sunrise_weather_entity"], "weather.home")
        self.assertEqual(result["description_placeholders"]["outdoor_temperature_sensor"], "sensor.room_3")
        self.assertNotIn("supply_temperature_sensor", result["description_placeholders"])
        self.assertNotIn("return_temperature_sensor", result["description_placeholders"])
        result = await flow.async_step_confirm({"confirm": True})
        self.assertEqual(result["data"]["minimum_off_time"], 1801)
        self.assertEqual(result["data"]["minimum_off_multiplier"], 0)
        self.assertEqual(result["data"]["minimum_on_time"], 900)
        self.assertEqual(result["data"]["cold_tolerance"], 0.5)
        self.assertEqual(result["data"]["hot_tolerance"], 0.5)
        self.assertEqual(result["data"]["heat_hot_tolerance"], 0.0)
        self.assertEqual(result["data"]["home_temperature"], 24.0)
        self.assertEqual(result["data"]["away_temperature"], 19.0)
        self.assertEqual(result["data"]["outdoor_temperature_sensor"], "sensor.room_3")
        self.assertEqual(result["data"]["sunrise_weather_entity"], "weather.home")
        self.assertNotIn("supply_temperature_sensor", result["data"])
        self.assertNotIn("return_temperature_sensor", result["data"])

        edit = self.flow_module.ConfigFlow.async_get_options_flow(None)
        edit.config_entry = SimpleNamespace(data={}, options=result["data"])
        edit.hass = self.hass
        await edit.async_step_init()
        await edit.async_step_optional_sensors({"outdoor_temperature_sensor": "sensor.room_3"})
        cleared = await edit.async_step_confirm({"confirm": True})
        self.assertIsNone(cleared["data"]["sunrise_weather_entity"])
        self.assertEqual(cleared["data"]["outdoor_temperature_sensor"], "sensor.room_3")

    # Validate and persist a replacement indoor sensor; related: config_flow.py, runtime.py.
    async def test_options_change_indoor_sensor(self):
        flow = self.flow_module.ControlOptionsFlow()
        flow.config_entry = SimpleNamespace(data=self.pair(1), options={})
        flow.hass = self.hass
        await flow.async_step_init()
        form = await flow.async_step_optional_sensors({"temperature_sensor": "sensor.missing"})
        self.assertEqual(form["errors"]["temperature_sensor"], "invalid_entity")
        form = await flow.async_step_optional_sensors({"temperature_sensor": "sensor.room_2"})
        self.assertEqual(form["step_id"], "confirm")
        saved = await flow.async_step_confirm({"confirm": True})
        self.assertEqual(saved["data"]["temperature_sensor"], "sensor.room_2")

    async def test_three_rooms_preserve_matching_and_count(self):
        result = await self.flow.async_step_multi_zone_integrated({"room_count": 3.0})
        result = await self.flow.async_step_integrated_sensor({"temperature_sensor": "sensor.room_10"})
        for i in range(1, 4):
            self.assertEqual(result["description_placeholders"]["room_number"], str(i))
            result = await self.flow.async_step_integrated_room({"heater": f"switch.room_{i}"})
            if i < 3:
                self.assertEqual(result["type"], "form")
        result = await self.finish_setup(self.flow, device_name="  거실 난방  ")
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["title"], "거실 난방")
        self.assertEqual(result["data"], {
            "mode": "multi_zone_integrated", "room_count": 3, "device_name": "거실 난방",
            "zones": [{"zone_id": str(i), "heater": f"switch.room_{i}"} for i in range(1, 4)],
            "temperature_sensor": "sensor.room_10",
        })

    async def test_invalid_integrated_room_counts_do_not_advance(self):
        for value in (None, True, False, 1, 0, -1, 33, 1.5, float("nan"), float("inf"), "2"):
            with self.subTest(value=value):
                result = await self.flow.async_step_multi_zone_integrated({"room_count": value})
                self.assertEqual(result["errors"], {"room_count": "invalid_integrated_room_count"})
                self.assertEqual(self.flow._room_count, 0)

    async def test_integrated_room_count_boundaries(self):
        for count in (2, 32):
            flow = self.new_flow(f"count_{count}")
            await flow.async_step_multi_zone_integrated({"room_count": count})
            await flow.async_step_integrated_sensor({"temperature_sensor": "sensor.room_33"})
            for i in range(1, count + 1):
                result = await flow.async_step_integrated_room({"heater": f"switch.room_{i}"})
            result = await self.finish_setup(flow)
            self.assertEqual(len(result["data"]["zones"]), count)
            self.hass.progress = [p for p in self.hass.progress if p["flow_id"] != flow.flow_id]

    async def test_duplicate_integrated_room_switch_preserves_progress(self):
        await self.flow.async_step_multi_zone_integrated({"room_count": 2})
        await self.flow.async_step_integrated_sensor({"temperature_sensor": "sensor.room_1"})
        await self.flow.async_step_integrated_room({"heater": "switch.room_1"})
        result = await self.flow.async_step_integrated_room({"heater": "switch.room_1"})
        self.assertEqual(result["errors"]["heater"], "duplicate_heater")
        self.assertEqual(len(self.flow._zones), 1)
        result = await self.flow.async_step_integrated_room({"heater": "switch.room_2"})
        result = await self.finish_setup(self.flow)
        self.assertEqual(result["type"], "create_entry")

    async def test_completed_entry_switches_cannot_be_reused(self):
        for data in ({"mode": "standalone", **self.pair(1)}, {"zones": [self.pair(1)]}):
            with self.subTest(data=data):
                self.hass.entries = [SimpleNamespace(data=data)]
                result = await self.flow.async_step_standalone(self.pair(1))
                self.assertEqual(result["errors"]["heater"], "duplicate_heater")

    async def test_in_progress_reservation_and_cancel_release(self):
        await self.flow.async_step_multi_zone_integrated({"room_count": 2})
        await self.flow.async_step_integrated_sensor({"temperature_sensor": "sensor.room_10"})
        await self.flow.async_step_integrated_room({"heater": "switch.room_1"})
        other = self.new_flow("second")
        result = await other.async_step_standalone(self.pair(1))
        self.assertEqual(result["errors"]["heater"], "duplicate_heater")
        self.hass.progress = [p for p in self.hass.progress if p["flow_id"] != "first"]
        result = await other.async_step_standalone(self.pair(1))
        result = await self.finish_setup(other)
        self.assertEqual(result["type"], "create_entry")

    async def test_invalid_entities_and_sensor_values(self):
        for field, value in (("heater", "sensor.room_1"), ("heater", "switch.missing"),
                             ("temperature_sensor", "switch.room_1"), ("temperature_sensor", None)):
            result = await self.flow.async_step_standalone({**self.pair(1), field: value})
            self.assertEqual(result["errors"][field], "invalid_entity")
        for value in ("unknown", "unavailable", "NaN", "inf", "-inf", "bad"):
            self.states["sensor.room_1"].state = value
            result = await self.flow.async_step_standalone(self.pair(1))
            self.assertIn("temperature_sensor", result["errors"])

    async def test_sensor_unit_class_and_switch_state(self):
        sensor = self.states["sensor.room_1"]
        sensor.attributes["unit_of_measurement"] = "K"
        result = await self.flow.async_step_standalone(self.pair(1))
        self.assertEqual(result["errors"]["temperature_sensor"], "invalid_unit")
        sensor.attributes["unit_of_measurement"] = "°F"
        sensor.attributes["device_class"] = "humidity"
        result = await self.flow.async_step_standalone(self.pair(1))
        self.assertEqual(result["errors"]["temperature_sensor"], "invalid_temperature")
        sensor.attributes["device_class"] = "temperature"
        self.states["switch.room_1"].state = "opening"
        result = await self.flow.async_step_standalone(self.pair(1))
        self.assertEqual(result["errors"]["heater"], "invalid_switch")
        self.states["switch.room_1"].state = "on"
        result = await self.flow.async_step_standalone(self.pair(1))
        result = await self.finish_setup(self.flow)
        self.assertEqual(result["type"], "create_entry")

    async def test_integrated_sensor_and_room_steps_require_room_count(self):
        invalid = {"type": "abort", "reason": "invalid_step"}
        self.assertEqual(await self.flow.async_step_integrated_sensor(), invalid)
        self.assertEqual(await self.flow.async_step_integrated_room(), invalid)

    async def test_control_options_validate_and_save(self):
        """Retain validation and ordered navigation in the first options page."""
        flow = self.flow_module.ConfigFlow.async_get_options_flow(None)
        flow.config_entry = SimpleNamespace(data={}, options={"supply_temperature_sensor": "sensor.room_1"})
        flow.hass = self.hass
        result = await flow.async_step_init({"cold_tolerance": -1})
        self.assertEqual(result["errors"], {"cold_tolerance": "invalid_setting"})
        result = await flow.async_step_heating_settings({"cold_tolerance": 0.5})
        self.assertEqual(result["step_id"], "operating_times")
        result = await flow.async_step_operating_times({"minimum_on_time": -1})
        self.assertEqual(result["errors"], {"minimum_on_time": "invalid_setting"})
        result = await flow.async_step_operating_times({"minimum_off_time": 30})
        self.assertEqual(result["step_id"], "preset_temperatures")


if __name__ == "__main__":
    unittest.main()
