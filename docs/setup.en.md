# Setup

[Guide index](README.en.md) · [한국어](setup.md) · Next: [Operation and learning](operation.en.md)

> [!TIP]
> **Start with the required devices and check operation using the defaults.**
> Outdoor/weather/workday inputs and extra saving features are optional.

[Devices](#1-prepare-the-entities) · [Control type](#2-choose-a-control-type) · [Settings](#3-enter-heating-settings) · [First run](#4-check-the-first-run)

## 1. Prepare the entities

Check that the following entities work in Home Assistant before adding this integration. Developer tools → States shows entity IDs and attributes.

| Entity | Requirements |
| --- | --- |
| Indoor temperature sensor | A numeric measurement for the controlled room, with `device_class: temperature` and unit `°C` or `°F`. Unknown or unavailable entities cannot be selected. |
| Heater switch | For Switch control: reports `on`/`off` and operates the actual heating request. |
| Existing thermostat | For Climate control: supports heat mode and setting and reporting a single target temperature. |
| Outdoor temperature sensor | Optional; uses the same temperature format and supports outdoor-conditioned learning and prediction correction. |
| Weather for solar learning | An optional `weather.*` supplies sunny conditions; solar learning and holiday saving also use outdoor temperature and sunrise evidence. |
| Today/tomorrow workday sensors | Optional `binary_sensor.*` inputs. Today's state selects workday/holiday behavior; tomorrow's supports decisions before midnight. |

A heating device cannot be registered in multiple rooms or integration entries. Check other automations and thermostat schedules that operate the same device; conflicting external changes can cause fault locks or exclude learning cycles.

Use a sensor location representative of the room and keep it consistent during learning. Moving the sensor or changing the heating arrangement can change the response learned by the integration.

## 2. Choose a control type

Add **Adaptive Floor Heating Climate**, then choose:

| Type | Configuration |
| --- | --- |
| Switch → Standalone | One heater switch and one indoor sensor. Add a separate entry for each independently controlled room. |
| Switch → Integrated multi-room | Select 2–32 rooms, one shared indoor sensor and a switch for each room. One Climate and learning model operate the group together. |
| Climate | Select one existing thermostat and an indoor sensor, then configure the OFF lower setpoint and ON upper setpoint. Add an entry per independently controlled room. |

Integrated groups require all switches to confirm the same state. Mixed or unavailable states lead to group shutdown and fault handling.

### Climate lower and upper setpoints

The integration **requests heat with a higher target and a stop with a lower target** on your existing thermostat.

| Request | Default sent to the thermostat |
| --- | --- |
| Heat on | 30°C |
| Heat off | 18°C |

> [!IMPORTANT]
> These are separate from your room target.
> The thermostat may still heat after receiving the lower value. Check actual activity.

<details>
<summary>How are thermostat responses and runtime checked?</summary>

Defaults are **18°C lower** and **30°C upper**. These are requests sent to the existing thermostat, separate from this integration's room target. The values must be within the thermostat's supported range.

For a room target of 23°C, the existing thermostat may display 30°C when heat is requested and 18°C when a stop is requested. The integration records and learns from the interval between reported upper and lower setpoints. If the thermostat's own measured temperature is below the lower setpoint, it may continue heating after applying that setpoint.

The Climate **command confirmation delay** defaults to 1 second and accepts 1–300 seconds. After either an ON or OFF request, the integration confirms the command against the latest reported target when the delay ends. A temporary return to the previous target during the wait does not trigger another request. Actual heating activity follows the thermostat's `hvac_action`.

</details>

## 3. Enter heating settings

Enter minimum ON/OFF times, maximum continuous runtime and external override auto recovery in **minutes**. Command confirmation, outage grace and report interval limits use **seconds**. Check each field's displayed unit.

| Setting | Default | Meaning |
| --- | --- | --- |
| Start differential | 0.5°C | Basic heating starts when the indoor temperature reaches the target minus this value. |
| AUTO stop differential | 0.5°C | Upper tolerance for the AUTO basic stop threshold and predictive stop target. |
| HEAT stop differential | 0.0°C | HEAT stops at the target plus this value. |
| Minimum ON time | 15 min | Minimum normal heating duration. The allowed range is 0–60 minutes. |
| Maximum continuous runtime | 60 min | Limits each run from the time the heater confirms ON. The allowed range is 30–180 minutes. |
| Base minimum OFF time | 60 min | Default for new installations. The setup form allows 30–60 minutes, and existing saved values are preserved. |

<details>
<summary>Other settings and defaults</summary>

| Setting | Default | Meaning |
| --- | --- | --- |
| Heater outage grace period for learning | 60 s | Delays the decision to exclude an active learning cycle for a heater outage. The allowed range is 0–300 seconds. Set it to 0 to exclude the cycle immediately. |
| Climate command confirmation delay | 1 s | For Climate control, wait this long after an ON or OFF request before checking the latest target temperature. The allowed range is 1–300 seconds. |
| Minimum off time multiplier | 2.0× | Choose 0–3 in steps of 0.1. Set it to 0 to disable the extra runtime-based wait. |
| External override auto recovery | 0 min (off) | After an external operation stops control, return to the previous HEAT/AUTO mode once the configured delay passes. The allowed range is 0–720 minutes; 0 shows a Home Assistant notification and keeps manual reset. |
| Temperature report interval limit | 900 s / 15 min | An observation-related timing setting, also used for outdoor-value validity. An unchanged indoor number does not by itself define a heating shutdown timer. |
| HOME temperature | 23°C | Target applied by the HOME preset. |
| AWAY temperature | 18°C | Target applied by the AWAY preset. |

</details>

### If heating does not start immediately

A minimum OFF wait may still apply. With a 60-minute base and multiplier 2:

| Previous run | Minimum wait after stopping |
| --- | --- |
| 30 minutes | 60 minutes |
| 60 minutes | 120 minutes |
| 180 minutes | 360 minutes |

<details>
<summary>Waiting calculations, setup flow and sensor checks</summary>

The minimum OFF interval is the longer of **the base minimum** and **the previous continuous runtime × multiplier**. With a 60-minute base and a 180-minute run, the wait is 360 minutes at 2×, 180 minutes at 1× and 60 minutes at 0×. Changes take effect the next time heating stops.

A learned response delay can extend the wait after a Sunrise Saving predictive stop. Safety stops and explicit OFF commands take priority over a normal minimum ON wait.

With a 23°C target and default differentials, the basic start threshold is 22.5°C, the HEAT stop threshold is 23°C, and the AUTO basic stop threshold is 23.5°C. Qualified AUTO predictions can stop earlier to account for residual heat.

Set heating temperature offsets and operating times on separate screens, then enter HOME/AWAY temperatures. The optional sensors screen accepts an outdoor temperature sensor for outdoor correction and a `weather.*` entity for sunrise learning. Review the heating settings and optional sensors on the final **Confirm settings** screen before completing setup.

Indoor and outdoor temperature sensors and the selected weather entity are checked at startup and every five minutes. One unavailable or unknown check reuses the last valid value once. After two consecutive misses, an unavailable indoor sensor stops heating and excludes the learning cycle. Optional sensors are omitted from the features that depend on them. New overheating readings take effect at the next check.

</details>

### Edit settings after setup

Administrators can select a room in the floor heating sidebar's **Settings** tab and edit its operating options and sensors. Choose **Save** to review the room name and each change. Confirming reloads the room's configuration and may briefly interrupt heating. Choose **Cancel** to restore saved values.

Hidden but enabled setting entities remain usable. Disabled entities and settings outside your permissions do not.

<details>
<summary>Add later: Predictive ON, Morning saving and Sunrise saving</summary>

### Configure optional AUTO features

Use **Dashboard → Operation settings** for Predictive ON, prediction mode, Morning saving and Sunrise saving. Check basic control before enabling additional features.

- **Prediction mode:** Adjusts the AUTO start differential while Predictive ON is enabled. See the [Eco/Balanced/Comfort table](operation.en.md#predictive-on-and-prediction-modes).
- **Morning saving:** Select today's workday sensor under Settings → Sensor connections and save a local departure time under operation settings. Midnight disables it. Holiday behavior also needs sunny weather, outdoor temperature and learned solar rise.
- **Sunrise saving:** Choose separate delays after sunrise and before sunset under Settings, 0–180 minutes each and 60 by default. Previous fixed clock schedules are retired.

External override auto recovery also requires a valid sensor, confirmed heater OFF, no pending command and no other protective fault after its timer expires. Minimum OFF time still applies.

</details>

## 4. Check the first run

1. Verify that the new Climate starts in OFF and shows the connected indoor temperature.
2. Select HEAT to check basic control and activity feedback. Consider the target, current temperature and minimum OFF wait together.
3. Check the physical switch state or the existing thermostat's reported upper and lower setpoints as heat requests change.
4. Open the **바닥난방** sidebar panel, select the room and check control status, faults and heating information.
5. Select AUTO after confirming basic operation. It may initially use basic control while evidence is insufficient.

Normal operation collects learning data. Repeatedly changing the target or forcing the heater on and off is unnecessary. Allow time after shutdown for the residual Peak and cooling observations; see [Operation and learning](operation.en.md).
