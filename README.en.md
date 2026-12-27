# Adaptive Floor Heating Climate

[한국어](README.md)

A custom Home Assistant climate integration for adaptive underfloor heating. Connect an indoor temperature sensor and either a heater switch or an existing thermostat. In AUTO mode, the integration learns from past heating cycles to help decide when to start and stop heating.

> [!IMPORTANT]
> **Experimental.** This integration has been tested only with individual boilers. Reliable operation with other systems is not guaranteed. You are responsible for installation and use.

## Key features

- **Learning-based predictive control:** Uses heating runtime and residual heat to help determine when heating starts and stops in AUTO mode.
- **Flexible heating configurations:** Supports a single heater switch, integrated control of multiple switches, or an existing thermostat.
- **HOME and AWAY presets:** Switch between configured target temperatures for occupancy and absence.
- **Operation and learning analysis:** Compare heater status, common heating/cooling curves, history and measured prediction outcomes in the sidebar.
- **Saving options:** Choose a prediction mode, workday/holiday Morning saving and sunrise/sunset-based Sunrise saving when their evidence requirements are met.
- **Optional sensor inputs:** Use outdoor temperature and weather entities for outdoor adjustments and sunrise learning.
- **Operating safeguards:** Includes minimum ON/OFF times, a maximum continuous runtime, and sensor and heater state protections.

## Installation

1. Add the [GitHub repository](https://github.com/plplaaa2/adapted_climate) to HACS as a custom repository of type **Integration**, then install it. For manual installation, copy `custom_components/adaptive_floor_heating/` into the `custom_components/` directory in your Home Assistant configuration.
2. Restart Home Assistant.

## Setup

1. Select **Adaptive Floor Heating Climate** under **Settings → Devices & services → Add integration**.
2. Choose **Switch** or **Climate**. Switch setup offers standalone and integrated multi-room control. Climate setup uses one thermostat and asks for an upper and lower setpoint. Connect an indoor temperature sensor.
3. Set the start and stop temperature differentials, minimum ON and OFF times, and HOME and AWAY temperatures. Outdoor temperature and weather entities for sunrise learning are optional.

See the [setup guide](docs/setup.en.md) for sensor and device requirements.

## First run

Check the indoor temperature and confirm the heater is off in **OFF**. Test a full start and stop in **HEAT**, then switch to **AUTO**. Basic control works while AUTO learns. Predictive stopping needs at least three valid cycles.

Minimum run and rest times can delay switching. In Climate mode, a stop request lowers the thermostat setpoint. Check that heating actually stops.

## User guide

[Quick start](docs/README.en.md) · [Setup](docs/setup.en.md) · [Operation and learning](docs/operation.en.md) · [Troubleshooting](docs/troubleshooting.en.md) · [Maintenance](docs/maintenance.en.md)

## Development tests

Hassfest also runs on private repositories. HACS validation runs on the public repository and skips the `license` check because the repository has no license file.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests/components/adaptive_floor_heating -p "test_*.py" -v
```
