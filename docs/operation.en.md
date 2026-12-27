# Operation and learning

[Guide index](README.en.md) · [한국어](operation.md)

## Modes and presets

| Mode | Behavior |
| --- | --- |
| OFF | Disables automatic control and requests a stop; verify the device actually stops. |
| HEAT | Uses the target, start/stop differentials and minimum ON/OFF times. |
| AUTO | Adds learned predictive starts and stops to basic control. |

**HOME** and **AWAY** change the target temperature. Use HOME for normal learning. AWAY cycles do not count toward the shared model.

## Predictive ON and prediction modes

Enable **Predictive ON** and select a mode under **Dashboard → Operation settings**. Enabling it requires ten qualifying regular heating runtime samples. With Predictive ON enabled in AUTO, the mode adjusts the start differential; HEAT thresholds and stop differentials are unchanged.

| Mode | AUTO start differential | Normal start with target 23°C and configured differential 0.5°C |
| --- | --- | --- |
| Eco | Configured value | At or below 22.5°C |
| Balanced (default) | Configured value minus 0.1°C | At or below 22.6°C |
| Comfort | Configured value minus 0.2°C | At or below 22.7°C |

The differential cannot fall below zero. With Predictive ON disabled, the configured differential applies unchanged. Early starts need sufficient evidence and a temperature above this normal threshold but below target. Mode changes do not bypass minimum OFF time.

## What to expect in AUTO

- **Heating starts early.** The system estimates how much the room will cool before the floor warms up.
- **Heating stops below the target.** The floor continues to release heat after shutdown. Check the recorded peak to see how warm the room got.
- **Heating runs longer than planned.** If the predicted peak is too low, AUTO can extend the run within its limit. It checks during the last five minutes.
- **Predictions are missing.** Keep your usual schedule. Check the learning panel for excluded cycles. Changing the target during heating recalculates the stop prediction. Interrupting a cycle can exclude it from learning.

The maximum run time applies in HEAT and AUTO. Two consecutive missed indoor temperature checks stop heating. A missing optional sensor only affects features that use it.

<details>
<summary>Runtime limits, thermostat commands and sensor outages</summary>

## Runtime limit and heater outages

**Maximum continuous runtime** applies to every HEAT and AUTO run regardless of learning count. The heater stops earlier if it reaches the target or predictive OFF calls for a stop. A run that reaches the limit still enters residual heat observation and can contribute to learning if it passes the existing quality checks. The normal minimum OFF wait applies after a limit-triggered stop.

For Climate control, runtime starts when the connected thermostat reports the configured upper setpoint (for example, 30°C) and ends when it reports the lower setpoint (for example, 18°C). The integration uses this interval for the runtime limit and learning. While the upper setpoint remains in effect, the thermostat can alternate between heating and idle without interrupting AUTO or the runtime record. Existing learning data remains available after updating.

Climate ON/OFF target commands have a configurable confirmation delay, defaulting to one second. If the connected ESPHome Climate briefly reports the previous target after a request, the integration does not resend the command during the wait. At the end, it confirms against the latest reported target. Actual heating starts and stops continue to follow `hvac_action`.

Indoor/outdoor temperatures and the selected weather input are checked at startup and every five minutes. One missed check reuses the last valid value. After two consecutive misses, a missing indoor temperature stops heating and excludes the active cycle from learning. Optional sensors are omitted from learning and correction that depend on them. New overheating readings take effect at the next five-minute check.

When the heater's state is temporarily unknown, the integration holds temperature reports during the configured learning grace period. If the heater returns in the same state within that period, the reports are processed in order. If the grace period expires or the heater returns in a different state, the active cycle is excluded with `HEATER_UNAVAILABLE`. Heating control continues to use its existing 10-second outage detection threshold.

</details>

<details>
<summary>How predictions and early stops work</summary>

## Initial learning and predictive control

**Prediction Analysis** shows the evidence behind predictive starts and stops. A start command can be deferred even when the threshold has been reached. Check **Heater status** for confirmation. The panel distinguishes missing learning data from a failed query and leaves error metrics unavailable until comparisons exist.

The **common heating curve** shows cumulative temperature changes for complete five-minute intervals while the heater was confirmed ON. It pools samples across starting and outdoor temperatures. An existing long-term heating curve can contribute one reference value to the average without increasing the observation count. That reference may include residual heat after shutdown. Retained raw intervals from eligible cycles are imported once, and subsequent eligible cycles are accumulated. Deleted observations cannot be reconstructed.

The **observed mean** excludes the long-term reference. When evaluating an extension, the controller uses two consecutive intervals with at least three observations each. **Current run** shows only completed intervals. The latest difference can differ from the lag recorded when an extension was granted.

Introduced for observation and display in 1.3.0, this curve also supports prediction correction and bounded extension reviews in 1.4.0. Two consecutive intervals each need three real observations and a fresh current report. The difference between current rise and observed mean is saved separately as the **common curve adjustment**, bounded to ±5°C. The initial long-term reference is not measured control evidence.

The **common cooling curve** compares the learned common curve, observed mean, current cooling and previous cooling as cumulative temperature changes over time since the Peak. The common curve uses the current shared cooling model; the observed mean uses contiguous five-minute raw intervals from retained, accepted cycles and shows the sample count per interval. Current cooling appears after Peak confirmation and completed intervals. The panel identifies an excluded previous cycle or missing raw observations. Cycles whose raw observations have expired do not contribute to the observed mean. This chart does not change cooling prediction or heating control.

Regular, Predictive ON and Sunrise Saving heating records and their associated cooling records require a confirmed runtime at least as long as the configured minimum heating time. The required number of completed five-minute heating intervals is `max(2, floor(minimum heating minutes / 5) - 1)`. For example, a 15-minute minimum requires two intervals, while 30 and 32 minutes both require five. Learning Analysis shows the recorded values and thresholds.

After installation or reset, normal operation collects data without a forced training procedure. Runtime-based predictive OFF needs at least **three qualifying heating cycles** with measured runtime and a confirmed residual Peak. Switch operation counts alone do not meet this requirement.

Three cycles do not guarantee support for every outdoor temperature or runtime. Basic control remains available when the current conditions lack evidence. Predictive ON is evaluated separately using cooling and measured heating response delay.

- **Predictive ON** requires ten usable runtime samples and a response delay. Continuous five-minute measurements from confirmed ON through peak locate the first minimum. Three consecutive readings at least 0.1°C above that minimum confirm a rebound, including after OFF. With three eligible timings, recent cycles carry more weight and the minimum horizon is five minutes. Otherwise the existing rise delay applies. Predictive OFF retains its own model.
- After crossing the target downwards, cooling is measured from that crossing. If any interval lacks three observations, the controller tries the confirmed peak of the same OFF period, then the recent 45-minute slope. The slope requires three five-minute checks spanning at least ten minutes. Minimum OFF time and safety gates still apply.
- Each interval searches for five outdoor observations within ±1, ±1.5 or ±2.5°C, then three within ±5°C. Full coverage is required to adjust the common minimum by up to ±0.3°C over the whole horizon. Older peak-based groups are eligible only when their entire range lies within ±5°C.
- Prediction analysis shows the last paired minimum and mean absolute error. Retained raw cycles can supply timing evidence. Missing historical predictions are never reconstructed. Errors are diagnostic only.
- **Predictive ON readiness** reports learned coverage and checks whether a measured slope is available. The `available_models` attribute lists evidence sources. The current assessment uses `active_basis` and `active_source`. A satisfied threshold may still have a deferred command or pending heater confirmation.
- The **blue dashed line** is the common cooling curve saved when the peak was confirmed. The chart summary reports the live predicted minimum separately. Below-target cooling, outdoor adjustments and recent slope estimates can produce a different minimum.
- A temperature **at or below target minus the active start differential** takes normal-heating priority. Use the mode table above for that differential. Predictive ON is blocked at or above target and can advance an idle start only above the normal threshold and below target. This also applies to AWAY-to-HOME and target changes.
- **Predictive OFF** schedules a stop from measured runtimes. A supported residual forecast at or above the target can advance the stop. When residual evidence is insufficient, AUTO follows the scheduled stop. If no valid schedule is available, basic temperature control continues collecting observations.
- **Earliest predictive stop** shows when a hybrid forecast can first advance the scheduled stop. Up to half the increase due to previous shortfall can be recovered. If a 37-minute estimate became a 42-minute reservation, the earliest stop is 39 minutes 30 seconds unless another floor applies. Minimum ON time and protective controls still apply.
- **Hybrid prediction** estimates the peak if heating stops now. It adds the shared residual rise for the elapsed runtime to the current room temperature. Outdoor temperature and heating response can each adjust the estimate by up to ±0.3°C. Hybrid errors contribute only to accuracy statistics. Historical records may still show the correction applied at the time. The outdoor/response adjustment is capped at ±0.5°C and the base residual rise at 0–5°C. The measured common curve adjustment is applied separately; check its own term in the displayed forecast. Each adjustment is optional, so prediction can work without an outdoor sensor. If the shared curve cannot interpolate the elapsed runtime, the hybrid prediction is withheld.
- **Runtime extension** is evaluated in AUTO during the final five minutes of a scheduled run. If stopping now would leave the predicted peak below the current goal, heating can continue for up to five additional minutes per evaluation. An unavailable regular residual forecast leaves the deadline unchanged unless the separate common curve lag review below qualifies at cutoff. Normal early stops remain available during an extension.
- The cumulative limit for regular residual shortfall is based on the original scheduled duration. It is 20% before ten accepted cycles and 10% thereafter, with one additional percentage point per full 0.1°C of predicted peak shortfall, up to five extra points. An unknown cycle count uses 10%. A 33-minute plan with a 15% allowance can gain at most 4 minutes 57 seconds. Previous shortfall adjustments apply only once. Maximum runtime and protective stops take priority.
- **Common curve lag extensions** are reviewed at the reserved cutoff. While below target, two consecutive intervals must lag the measured means by at least 0.2°C each and the latest rise must have stalled. Each fresh observation can support up to 20% of the current plan, capped at five minutes. The same report or interval cannot grant time twice.
- With untrained outdoor conditions, **additional common curve extensions** need sufficient nearby runtime evidence and a shared runtime curve that supports the required rise within measured coverage. Each grant is capped at five minutes and remains subject to maximum runtime and departure limits. Read this separate support alongside the regular percentage allowance.
- A smaller allowance does not retract time already granted. Model changes and temporary forecast gaps preserve the reservation. After restart, early stops and extensions resume once the same run, sensor, heater and learning evidence are confirmed. User changes to the target or HOME/AWAY trigger recalculation.
- Prediction analysis shows initial and extended plans, used and remaining extension time, and the selected outdoor range and sample count. The stop request may precede confirmed heater shutdown.
- **Outdoor adjustment** looks for five eligible cycles within ±1°C, ±1.5°C and ±2.5°C in order, then three within ±5°C. Cycles more than 5°C away are excluded from the adjustment. If outdoor readings are missing or the selected cycles cannot support a prediction, the model uses shared history across outdoor temperatures.
- Runtime, residual heat and cooling estimates give greater weight to closer temperatures. Prediction analysis shows the selected runtime radius and sample count. The cooling table retains historical band averages. Seasonal summaries without exact readings remain shared.
- Shortfall protection retains individual misses within ±5°C. A held miss requires two independent stops. Morning savings use the same neighborhood search and retain the longest rise delay or largest cooling loss among selected records.
- **Residual observation** continues after shutdown while the room may still warm. It is needed to confirm the Peak and compare the original forecast with the result.

### Early-stop limits

The measured runtime floor may be relaxed by up to 20% before ten accepted heating cycles, then by a base allowance of up to 10%. If outdoor weighting reduces predicted runtime, it can earn up to 5% of additional allowance on the measured floor.

For regular heating, the final runtime respects the configured minimum ON time, 60% of the latest ten eligible runtimes, and the existing shortfall floor. Only accepted cycles without a control-learning hold enter the average. A runtime below 60% of the average available when heating starts is excluded from the average. Eligibility for prediction learning is assessed independently. The average is shared across outdoor bands and survives restarts and detail cleanup.

A floor set by a single shortfall can be reduced by up to two minutes after two successive confirmed overshoots under similar conditions. At least one of those cycles must have stopped on a schedule extended by the shortfall. Both cycles must have been confirmed before the current heating run started.

In **Prediction Analysis**, the stop error is the measured peak minus the stop target saved for that cycle. Errors within ±0.1°C are within range. Larger positive or negative errors are overshoots or undershoots. Retained cycles count when both the stop target and confirmed peak are available.

</details>

<details>
<summary>Predictive ON diagnostics and peak/cooling observations</summary>

### Predictive ON decision diagnostics

Prediction JSON links waiting decisions, issued and confirmed requests, and observed minima in `operation_history.events` as `on_decision`, `on_prediction` and `on_result`. Match `trace_id` and `cycle_id` to the learning cycle's `analysis.start_trace` and `analysis.start_result`.

Context-matched delay, hybrid minimum and bounded feedback alternatives are **shadow comparisons**; they do not themselves issue heating commands. Read coverage, exclusions and paired errors. Missing historical values remain unknown, and regular threshold starts are distinguished from predictive requests. Confirmed saving decisions are recorded separately from observation-only forecasts.

## Peak confirmation and observation termination

A real sensor report must fall **at least 0.1°C below the maximum**, followed by another real report falling **at least 0.1°C from the previous report**. For `23.9 → 23.8 → 23.7°C`, 23.9°C becomes the confirmed Peak. Repeated low values or elapsed time alone do not confirm it. An actual heating response must also have been observed.

Confirmation time differs from Peak time: Peak time is the last real report of that maximum temperature.

An unusually early, small peak relative to measured neighboring runtimes can defer confirmation beyond the two falling reports. Original observations remain available, while unsupported early peaks or reliable post-sunrise excess may be withheld from control learning. Check the cycle's exclusion or hold evidence alongside its measurements.

| Evidence at actual OFF | Observation policy |
| --- | --- |
| MAE over up to ten recent comparisons is greater than 0.5°C, or required evidence is missing | Apply the observation limit: six hours by default, adjustable from 1–12 hours in Settings → Run times. |
| MAE is at most 0.5°C and the original forecast and sunrise information exist | Do not apply that time limit. After sunrise, more than 0.5°C above the frozen predicted Peak ends observation and excludes learning. |

The policy is selected from evidence at OFF. Manual interruptions, invalid sensors and other termination rules also remain active.

When the next heating run starts after Peak confirmation, cooling observation ends. The completed cooling samples can still be learned if they satisfy the runtime, interval-count and other quality checks. A restart before Peak confirmation is handled separately. Past records excluded as `NEXT_ON` are not automatically relearned.

## Sustained cooling observations

When a new cooling cycle qualifies for learning, the integration checks its five-minute readings from the confirmed peak. It records the start of the first continuous 15-minute window in which the temperature never rises and drops by at least **0.1°C** in total.

Each subsequent complete 15-minute window records the **cooling rate (°C/h)** and **cooling acceleration (°C/h²)**. Positive acceleration indicates faster cooling than in the previous window. The first window has no acceleration value because there is no preceding window to compare. A gap in the readings ends the calculation.

Find the summary under **Learning Analysis → Cooling cycle → Sustained cooling observations** or in the cycle's `analysis.cooling_decline` field in the learning JSON export. For older cycles whose raw data expired under an earlier retention policy, the summary remains available while the detailed cycle is retained. These diagnostics are collected for analysis. Cooling forecasts and heating control continue to use their existing calculations.

</details>

<details>
<summary>Workday/holiday morning saving and sunrise saving</summary>

## Morning saving on workdays and holidays

Enable Morning saving in operation settings, select a workday sensor and save a local departure time. Midnight disables Morning saving.

On workdays (on), the deadline is departure. On holidays (off), sunny weather, outdoor temperature and local sunrise are required. The latest rise delay among sunny days selected by the outdoor search above from the last 30 accepted records within 90 days determines the deadline. Missing evidence or a detected rise restores normal control.

Only predictive ON in AUTO at HOME can be deferred. The deadline must be closer than the response delay. The projected minimum must clear both the normal start threshold and setpoint minus 0.5°C by at least 0.05°C. Regular starts and HOME/AWAY selection remain unchanged.

Under **Settings → Sensor connections**, select today's workday sensor and optionally a different entity for tomorrow's sensor to support decisions before midnight. Extension reviews recalculate the required peak against the remaining departure horizon and cannot reserve beyond departure. Stops still require residual/cooling evidence and safety checks; departure is not a forced-stop timer.

### Overlap with sunrise saving

At heating start, the controller subtracts each candidate's remaining runtime from the time to departure or the expected holiday solar rise. It checks comparable runtimes, five-minute steps and the bounds of the measured range. At least three comparable regular runs must cover a candidate. The required peak is the floor plus 0.05°C plus the largest observed cooling loss, rounded up to 0.1°C.

The panel shows the shortest supported candidate meeting that requirement and its required peak. At that runtime the controller checks live temperature and residual heat again. Insufficient live evidence leaves ordinary control in charge. The original cutoff and protection limits remain in effect.

Sunrise saving takes priority during its active window. The holiday solar forecast continues to use actual sunrise.

### Final heating run

The same settings enable evaluation of stopping now, waiting up to five minutes, or keeping the scheduled cutoff. The panel shows supported total runtimes, projected minima and sample counts. Future options are reassessed on the next evaluation.

At least three comparable cycles must cover the candidate runtime. Regular and sunrise-saving runs are matched separately. The lower of the residual and runtime peak estimates must cover the largest observed cooling loss plus a 0.05°C margin above the floor. The integration can then stop early or skip an extension. Existing minimum runtimes and protection rules still apply. Falling indoor temperature or insufficient evidence leaves the original OFF logic in charge.

In AUTO at HOME, observation starts after the room cools below the setpoint with heating off, including during sunrise saving. The first forecast requires at least five minutes remaining and three observations per five-minute interval through departure. The panel distinguishes the predicted minimum from the predicted departure temperature.

The first reading within 150 seconds of departure is compared with the forecast. Heating, gaps and restarts interrupt observation. The mean absolute error covers up to 30 completed comparisons and clears on learning reset.

## Sunrise saving

When the ordinary runtime forecast overlaps the sunrise saving window, the reservation is recalculated using the saving target. The recalculated cutoff may occur before the actual window begins. Anticipated saving and actual daylight are recorded separately. Minimum and maximum runtime limits still apply.

Reservations and their forecasts survive restart. Repricing subtracts previously consumed extension minutes from the available allowance. Thermostat stops retain their applied target and saving classification for learning. Diagnostic peak estimates are displayed separately and do not enter control-forecast error correction.

Disabling sunrise saving reevaluates extended reservations and restored saving reservations against the regular target. If evidence cannot support a new reservation, ordinary temperature control applies. Consumed extension minutes survive periods without a reservation and restarts, and reduce the next reservation's extension allowance. When a failed reprice retains the existing reservation, its forecast and displayed diagnostics are restored together.

Thermostat stops do not reuse an old reservation forecast as their control prediction. Prediction Analysis distinguishes diagnostics calculated at the stop decision from those calculated at OFF confirmation. Missing evidence leaves the peak estimate unavailable. Forecasts that earlier versions never saved cannot be recovered.

> **Important:** Starting with 1.4.0, Sunrise Saving no longer schedules heating between fixed clock times. It adjusts the AUTO stop target during a daylight window based on sunrise and sunset. Previous start and end clock settings no longer apply. Check the new window under **Settings → Sunrise saving**.

Heating and residual rise retain their separate models. Valid post-peak and below-target intervals contribute to shared cooling until the first rebound. A later solar confirmation trims active observations to the original rise onset. Holds already flagged for possible solar gain remain excluded.

Sunrise Saving becomes active after at least ten valid regular heating runtime samples and a supported predictive stop model are available. When a Sunrise Saving cycle stops predictively, ten usable regular heating response delays allow the integration to wait from the last confirmed start until their 75th percentile (the eighth value in ascending order). The configured minimum OFF time and the last confirmed runtime multiplied by the configured factor (default 2) still apply.

Enable Sunrise saving in operation settings to lower the AUTO stop target to the setpoint during the active window. Under **Settings → Sunrise saving**, choose how many minutes after sunrise to start and before sunset to stop (0–180 each, default 60). With sunrise at 07:00 and sunset at 18:00, saving applies from 08:00 until 17:00. Set both values to zero for full daylight. This feature does not schedule heating to start or stop at a fixed clock time.

Fixed start and end times are retired. Sunrise-saving cycles contribute to the dedicated Sunrise saving heating curve in Learning Analysis.

Sunrise saving calculates its predictive stop runtime floor from dedicated samples. While those samples are limited, it scales the regular heating average to the temperature rise needed for Sunrise saving. The configured minimum ON time applies to both modes.

If heating stops briefly and starts again during Sunrise Saving, the first run may have been too short to leave enough residual heat to bring the room to its target. In that case, initially set **Minimum heating time** to about 30 minutes and check whether the indoor temperature actually rises from residual heat after the heater stops. Then adjust the minimum heating time for the system based on the observed rise and whether the room reaches its target. This minimum also applies to regular heating, so check temperature changes in both modes after adjusting it.

The **Solar gain** curve starts observing 60 minutes after Home Assistant's sunrise time. While the heater is off, it records indoor and outdoor temperatures, solar elevation, sunny conditions, and recent heater OFF and Peak context every five minutes. A rise is confirmed once a reading is at least 0.1°C above the lowest reading and ten minutes have elapsed. The first rising reading anchors the one-hour temperature window; collection does not wait for a physical Peak or decline. If no rise is detected, the configured observation limit ends the attempt. Once a rise is detected, the full hour is collected even if that extends beyond the no-rise limit. Heater activity or a sampling gap also ends it. These samples support Issue #31's analysis of solar rise amount and onset by outdoor temperature and weather, while retaining heater history to separate sunlight from residual heat.

</details>

<details>
<summary>When learning is ready</summary>

## Learning readiness

The Predictive ON and Sunrise Saving switches start off in new installations and can be enabled once ten qualifying regular heating runtime samples are available. Below ten, the dashboard shows the current sample count. Previously enabled settings persist and can still be turned off.

The integration's device page in Home Assistant includes three diagnostic binary sensors named **Predictive OFF Ready**, **Predictive ON Ready**, and **Sunrise Saving Ready**. A sensor turns on when the corresponding feature has enough learned evidence to make a prediction. Feature enablement and current operation are reported separately. Sensor attributes show available models and why readiness conditions have yet to be met.

</details>

## Reading the panel

| View | What to check |
| --- | --- |
| Dashboard | Selected room, temperature, control state, heating information and recent results |
| Prediction Analysis | Original/final cutoff, decisions and command confirmation, common heating/cooling curves, control/diagnostic Peaks and errors |
| Learning Analysis | Acceptance/exclusion reasons, Current/Long-term evidence and observations |

Heating and Cooling are separate records even within one run. Active cycles appear after completion. Sample count and internal model confidence do not equal measured accuracy; check stored forecast-to-outcome comparisons as well.
