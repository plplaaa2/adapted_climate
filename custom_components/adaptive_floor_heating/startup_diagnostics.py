"""Describe startup readiness; related: runtime.py, climate.py, diagnostics.py."""


def startup_waiting(settling: bool, sensor_ready: bool, heater_ready: bool) -> bool:
    """Report whether either required input is pending during startup."""
    return settling and (not sensor_ready or not heater_ready)


def startup_waiting_entities(settling: bool, sensor_ready: bool, heater_ready: bool,
                             sensor: str, heaters, heater_states) -> list[str]:
    """List unresolved entities only while startup is settling."""
    if not settling:
        return []
    waiting: list[str] = []
    if not sensor_ready:
        waiting.append(sensor)
    if not heater_ready:
        waiting.extend(entity for entity in heaters if heater_states.get(entity) is None)
    return waiting


def startup_status(settling: bool, sensor_ready: bool, heater_ready: bool) -> str | None:
    """Describe the active startup grace state for climate diagnostics."""
    if not settling:
        return None
    if not sensor_ready and not heater_ready:
        return "waiting_for_sensor_and_heater"
    if not sensor_ready:
        return "waiting_for_sensor"
    if not heater_ready:
        return "waiting_for_heater"
    return "settling"
