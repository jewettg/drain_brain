"""Human-readable text for the raw, underscore-separated values the device and the alert/event system
use internally (event types, alert types, and single-word status fields like power/float/motor)."""

# Event types (device-pushed) and alert types (hub-derived) share most of their names, so one table
# covers the "Type" column in both the Events tab and the Alerts tab.
EVENT_LABELS = {
    "float_alarm": "Float switch alarm (possible flood)",
    "float_cleared": "Float alarm cleared",
    "power_lost": "No 24 VAC power detected -- running on battery",
    "power_restored": "24 VAC power restored",
    "battery_low": "Battery low",
    "battery_critical": "Battery critical",
    "bottle_low": "Bottle getting low",
    "bottle_empty": "Bottle empty",
    "bottle_removed": "Bottle removed",
    "bottle_inserted": "Bottle inserted",
    "bottle_reset": "Bottle marked full",
    "dispense_started": "Dispense started",
    "dispense_done": "Dispense finished",
    "dispense_skipped": "Scheduled dose skipped",
    "missed_dose": "Missed scheduled dose",
    "missed_dose_cleared": "Missed-dose alert cleared",
    "schedule_changed": "Schedule updated",
    "diag_enabled": "Diagnostic mode turned on",
    "diag_disabled": "Diagnostic mode turned off",
    "backup_restored": "Backup restored",
    "offline": "Stopped reporting in",
}

# Single-word status enum values shown in the fleet cards and the device panel.
STATUS_LABELS = {
    "adapter": "24 VAC adapter",
    "battery": "Battery",
    "ok": "Dry",
    "alarm": "Alarm (wet)",
    "idle": "Idle",
    "running": "Running",
    "normal": "Normal",
}


def label(value) -> str:
    """A friendly label for a raw event/alert type or status value; unknown values fall back to a
    humanized version (underscores -> spaces, capitalized) rather than showing the raw code."""
    if value is None:
        return "-"
    s = str(value)
    if s in EVENT_LABELS:
        return EVENT_LABELS[s]
    if s in STATUS_LABELS:
        return STATUS_LABELS[s]
    return s.replace("_", " ").capitalize()
