# Troubleshooting

[Guide index](README.en.md) · [한국어](troubleshooting.md)

## Setup and first run

| Symptom | Checks |
| --- | --- |
| Sensor cannot be selected | Entity exists, state is numeric, device class is temperature and unit is °C/°F. |
| Thermostat cannot be selected | Check that it supports heat mode, can set and report a single setpoint, and accepts the requested lower and upper values. |
| Duplicate device error | The heater is not already owned by another room/entry. |
| New configuration is missing from the panel | Confirm setup/entity creation, refresh the page, then check HA logs for setup errors. |

## Log messages after an update

| Log message | What it means |
| --- | --- |
| `_attr_temperature_unit` deprecation warning | The installed integration uses the older temperature unit API. Home Assistant plans to remove that API in 2027.11. |
| `Validation of translation placeholders` error | The names of the values inserted into the confirmation text differ between languages. Home Assistant may display the English text in place of the Korean description. |

If either message names this integration, install a version that includes the fixes and check the new logs after restarting Home Assistant. Follow the [update steps](maintenance.en.md#updating).

## Unexpected heating behavior

| Symptom | Checks |
| --- | --- |
| Room is below target but heat has not started | Mode, start differential, minimum OFF wait, faults and residual waiting. The OFF wait is the larger of the configured base and the previous continuous runtime multiplied by the [minimum off time multiplier](setup.en.md). |
| Heat does not stop immediately at target | HEAT/AUTO stop differential, minimum ON time and actual device feedback. AUTO uses basic thresholds when predictive evidence is insufficient. |
| Climate continues heating after a stop request | The thermostat's own temperature may be below the requested lower setpoint. Sending a lower setpoint does not prove actual heating stopped. |
| Climate control switches from AUTO to OFF or reports a fault lock | Check the connected thermostat's history and the integration log at the time of the event. Internal heating and idle changes leave AUTO active while the upper setpoint holds. Look for `external_override` if the thermostat unexpectedly changed its HVAC mode to `off`, or check the connection if it remained `unavailable`. |
| Integrated multi-room group stops or faults | All switches must report the same valid state. |
| Heating stops before schedule | Compare original/final plans, residual evidence and Morning/Sunrise saving targets. Supported residual and cooling evidence can advance the stop. |
| Start threshold is higher than before | Check prediction mode in AUTO with Predictive ON enabled. A configured 0.5°C differential becomes 0.4°C for Balanced and 0.3°C for Comfort. HEAT and disabled Predictive ON retain the configured value. |
| Heating exceeds the regular extension percentage | Check separate common curve lag/additional grants and consumed time. New measured evidence is required; maximum runtime and departure limits remain. |
| Morning saving does not apply | Check its switch, AUTO/HOME/Predictive ON, workday sensors, non-midnight departure time and cooling support. Holidays also require sunny conditions, outdoor temperature and solar rise evidence. |
| Hidden settings cannot be operated | Hidden enabled entities remain usable; disabled entities and settings outside your permissions do not. |

Resolve the fault cause first. Confirm a valid sensor, actual heater OFF and the minimum OFF wait before selecting HEAT/AUTO again to release a fault lock. Check other automations and schedules controlling the same device.

If an `external_override` switched AUTO to OFF, you can select AUTO again as soon as the sensor is valid and heater OFF is confirmed. If heat is needed, it starts after the remaining minimum OFF wait. If external override auto recovery is configured, the previous mode returns after the chosen delay and keeps its remaining time across restarts. A temporary mismatch while a connection recovers is excluded from learning and re-synced to the current target after the grace period.

Even after its deadline, automatic recovery requires a valid indoor sensor, confirmed OFF, no pending command and no other fault. It rechecks when blocked and retains minimum OFF time; it does not clear newer actuation faults or force heating. OFF retries may be rearmed after recovery, but actual device feedback still matters.

## Learning and prediction

| Symptom | Checks |
| --- | --- |
| Initial learning is incomplete after several starts | Check qualifying cycles. Missing Peaks, manual changes, AWAY, sunrise effects and invalid observations can exclude a cycle from the minimum three. |
| Peak observation takes a long time | Real falling reports are required. Repeating a low value or waiting alone cannot confirm a Peak. MAE and sunrise evidence also determine whether the time limit applies. |
| Basic control remains after three accepted cycles | Current outdoor/runtime conditions may lack applicable evidence. Three cycles do not guarantee every prediction. |
| Migration button is absent or old timeouts remain | Manual learning-history migration and its dedicated recovery paths were removed in 1.3.0. Automatic schema upgrades do not automatically relearn old cycles. Held bins cannot replace actual reports or approve exclusions. |
| Older raw charts are absent | Raw intervals, detailed cycles and operation history now retain 120 days. Data deleted by earlier policies cannot be reconstructed; learned summaries are separate. |

## Collecting diagnostics

1. Select the affected room in the **바닥난방** sidebar panel.
2. Use **Learning Analysis → Learning data JSON download** for cycles and learning evidence.
3. Use **Prediction Analysis → Prediction diagnostic JSON download** for current state and the latest 24 hours of related Recorder history. Filters, retention and permissions can limit the contents.
4. Record the event time/timezone, target/current temperature, mode, preset, expected behavior and actual behavior.
5. Check HA logs for warnings/errors from `custom_components.adaptive_floor_heating`. Collect data soon after the event, before detailed history expires.

If the peak exceeds the target after a predictive stop, find the heating cycle's `analysis.prediction_comparison` in the learning JSON. Under `off_control.runtime_shutdown_limits`, check the runtime before limits were applied (`model_minutes`), the applied minimum (`applied_minimum`), and what set the planned runtime (`planned_by`). The values used when the stop was first scheduled appear under `off_control.reserved_runtime_shutdown_limits`. Compare `actual_peak` with the cycle's `target_peak_temperature`, and check `heating_duration_minutes` for actual runtime. These fields appear on cycles with saved prediction evidence.

See [Maintenance](maintenance.en.md) for backups and historical recovery.
