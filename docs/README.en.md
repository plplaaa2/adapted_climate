# User guide

[Project overview and installation](../README.en.md) · [한국어](README.md)

## Set up your first room

1. Have an **indoor temperature sensor and a heater** ready. Outdoor temperature and weather sensors are optional.
2. In Home Assistant, go to **Settings → Devices & services → Add integration** and select **Adaptive Floor Heating Climate**.
3. Choose a control type below and connect the indoor sensor. Check for other automations that control the same heater.

| How you control the heat | What to choose |
| --- | --- |
| A separate switch for each room | Add a **single switch** setup for each room. |
| Several switches sharing one temperature | Choose **integrated multi-room** with one sensor and 2–32 switches. |
| An existing thermostat | Choose **Climate** and set the upper temperature to request heat and the lower one to request a stop. |

## Check the first run in three steps

- **OFF** — Check the room temperature and confirm the heater is off.
- **HEAT** — Set a target and check that the heater starts and stops. Minimum run and rest times can delay a change.
- **AUTO** — Use your usual settings. Predictive stopping needs at least three valid heating cycles. Basic temperature control works while the system learns.

**Climate users** — A stop request lowers the thermostat setpoint. If the room is colder than that setting, the heater may keep running. Check the heater itself.

## Explore optional AUTO features

[Predictive ON and modes](operation.en.md#predictive-on-and-prediction-modes) · [Workday/holiday Morning saving](operation.en.md#morning-saving-on-workdays-and-holidays) · [Sunrise saving](operation.en.md#sunrise-saving)

[Operation and learning](operation.en.md) distinguishes common heating curve collection from its control use and explains the display-only cooling comparison. Records now retain 120 days; previously deleted raw data cannot be reconstructed.

## Find an answer

[Settings and defaults](setup.en.md) · [When does heating start or stop?](operation.en.md) · [Unexpected behavior](troubleshooting.en.md) · [Updates and backups](maintenance.en.md)
