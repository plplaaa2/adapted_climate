# Maintenance

[Guide index](README.en.md) · [한국어](maintenance.md)

| Your task | Go to |
| --- | --- |
| Install an update | [Updating](#updating) |
| Back up or check retention | [Backups and retention](#backups-and-retention) |
| Start learning again | [Learning reset](#learning-reset) |

## Routine checks

- Check indoor/outdoor measurements and actual heating activity feedback.
- Compare predicted and measured Peaks over several cycles. Record conditions before changing multiple settings at once.
- Review exclusion reasons in Learning Analysis. Interruptions, AWAY operation and sunrise effects mean total run counts can differ from accepted learning counts.

## Configuration changes

1. Select the room under **Floor heating sidebar → Settings**.
2. Change only what you need and choose **Save**.
3. Review the old/new values, then confirm.

> [!TIP]
> Wait for active learning to finish. Check actual heater feedback after saving.

<details>
<summary>Editable options and configuration reloads</summary>

Integration options let you change temperature differentials, operating and protection times, HOME/AWAY temperatures, the indoor and outdoor temperature sensors, and the weather entity used for sunrise learning. Climate options also let you change the external thermostat's lower and upper setpoints. Review the summary on the final **Confirm settings** screen before saving. Saving options reloads the integration, so wait for active learning to finish. Check actual heater feedback and restored control state afterwards.

</details>

Operation settings include Predictive ON, prediction mode, Sunrise saving and Morning saving. Prediction mode changes the AUTO start threshold; check the [mode table](operation.en.md#predictive-on-and-prediction-modes). Set the peak observation limit (1–12 hours) in **Settings → Run times**.

**Temperature control** uses the regular start and AUTO/HEAT stop offsets. The precision switch and its offsets are retired. Morning saving keeps its previous entity ID.

In **Settings → Sunrise saving**, set the delay after sunrise and the advance before sunset. Both default to 60 minutes.

**Wait for heating to stop before reloading or reinstalling the integration.** Reloading or reinstalling with the heater already confirmed OFF clears the previous minimum OFF wait. If unloading stops a running heater, the restart delay begins at that confirmed stop. For Climate control, the integration confirms OFF when the connected thermostat reports the lower setpoint or its HVAC mode is `off`.

## Updating

- [ ] Check that both heating and the post-OFF residual Peak/cooling observations have finished.
- [ ] Download diagnostic JSON if needed and make a Home Assistant backup.
- [ ] Select OFF and confirm the device actually stops. For Climate control, inspect activity rather than just the requested lower setpoint.
- [ ] Update through HACS or replace the integration files manually, then restart Home Assistant.
- [ ] Check the indoor sensor, actual OFF state, faults and learned records before selecting HEAT/AUTO.

Completed learning is restored from storage. At restart, saved operating state, timers, stop reservations and forecasts are validated before restoration. Observation can resume when the same heating cycle and sensor/heater continuity are confirmed. Gaps or a confirmed stop can close or exclude the previous observation, so continuation is not guaranteed across every update or reload. A routine update does not require a learning reset.

If damage is confined to prediction diagnostics, comparisons or a stop reservation's extension values, the invalid item is discarded while valid mode, target and safety timers remain. Maximum continuous runtime protection still applies. This does not guarantee recovery of corrupt operating settings or an entirely damaged store; check control status and HA logs after restart.

After restart, check the reservation and the previous run's applied target and forecast in Prediction Analysis. Anticipated saving and actual daylight can differ. An ordinary forecast that overlaps the saving window can lead to a saving-target cutoff before daylight. Disabling the feature reevaluates the regular target. If evidence cannot support a new reservation, ordinary temperature control applies.

Read diagnostic peak estimates separately from forecasts used for control. The panel identifies whether an estimate was calculated at the stop decision or at OFF confirmation. Missing forecasts in historical cycles are not reconstructed. Repricing and restart do not reset consumed extension allowance.

Confirmed prediction comparisons retain the original stop decision's target and forecasts, heating start temperature and advance time when saved. Later forecasts do not replace that evidence, and missing historical evidence is not filled using the current model.

## Backups and retention

**Use a Home Assistant backup when you need to restore the integration.**
Downloaded JSON is for analysis; it cannot be imported to restore learning.

<details>
<summary>Storage locations and backup scope</summary>

Runtime intent and basic learning use Home Assistant `.storage`; curve/cycle data uses `.storage/adaptive_floor_heating_<entry_id>_curves.sqlite3`. Check that recovery backups include configuration, `.storage` and the Recorder database when needed. Use a Home Assistant backup or a consistent backup while stopped rather than copying a single live SQLite file.

Confirmed heater states and saved stop and cooling forecasts are retained in the same SQLite database for up to 120 days. The upgrade preserves existing learning and curves and imports the last saved forecasts and available heater history from Recorder once per entry. A successful import is marked complete even when it finds no records. A failed read or write is retried on the next startup. Home Assistant Recorder continues to supply indoor and target temperature history.

JSON downloads are diagnostic exports. The panel currently has no import feature for restoring learning from them; they do not replace a recovery backup.

Learning JSON includes saved before/after curves, per-interval sample counts, diagnostics and long-term curve promotion evidence. The download collects all queryable records even when the screen shows only some cycles. Missing historical fields and expired raw observations are not reconstructed.

</details>

| Data | Retention |
| --- | --- |
| Per-cycle five-minute raw buckets | 120 days |
| Detailed cycle records | 120 days |
| Learning summaries, accumulated forecast comparisons and eligible runtime average | Stored separately from details and restored after restart |
| HA Recorder history | Controlled by HA recording filters and retention policy |

Extending retention does not restore raw data that was already deleted. Expired details do not mean all learning has been reset. Export data before expiration when longer analysis is needed.

## Learning reset

> [!CAUTION]
> **This clears the selected room's learning and its stored prediction comparisons.**
> Routine updates do not need a reset. Make a recovery backup first if you may need the old data.

Consider a reset after a substantial sensor-location or heating-system change that makes the existing model unsuitable. Routine updates or temporary lack of prediction support do not by themselves require one.

1. Export learning and diagnostic JSON.
2. Select OFF and confirm actual heater OFF with no pending commands.
3. Open the toolbar's **More learning actions**, choose **Reset learning** for the selected room and confirm the device.
4. Return to the desired mode and collect qualifying cycles again; runtime-based predictive OFF starts with the three-cycle minimum.

Reset clears that device's learning and its prediction comparisons, while retaining configuration and HA Recorder history. Make a recovery backup first if you may need to restore the previous learning.
