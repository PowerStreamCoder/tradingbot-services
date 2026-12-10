"""#155 AUD-021: the services deploy cron and VM log must state UTC and ET."""

import re
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

WF = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "deploy-services.yml"
ET = ZoneInfo("America/New_York")


def test_cron_and_annotations_are_explicit():
    text = WF.read_text(encoding="utf-8")
    cron = re.search(r"^\s*-\s*cron:\s*'([^']+)'", text, re.MULTILINE)
    assert cron and cron.group(1) == "55 3 * * 2-6"
    for expected in (
        "03:55 UTC", "23:55 EDT", "22:55 EST", "DST", "one day ahead",
        "America/New_York", "Assert deploy schedule",
    ):
        assert expected in text, expected


def test_vm_log_prints_both_clocks():
    text = WF.read_text(encoding="utf-8")
    assert "date -u '+Now on VM:" in text
    assert "TZ=America/New_York date '+Now on VM:" in text


def test_utc_cron_converts_to_both_et_times():
    summer = datetime(2026, 7, 7, 3, 55, tzinfo=timezone.utc).astimezone(ET)
    winter = datetime(2026, 1, 6, 3, 55, tzinfo=timezone.utc).astimezone(ET)
    assert summer.strftime("%Y-%m-%d %H:%M %Z") == "2026-07-06 23:55 EDT"
    assert winter.strftime("%Y-%m-%d %H:%M %Z") == "2026-01-05 22:55 EST"


def test_fleet_window_guard_present():
    # Dec 2026: the 03:55 UTC slot was repeatedly delivered 11-14h late,
    # landing in the trading session. The guard must abort a schedule event
    # that lands in the fleet window before any VM contact.
    text = WF.read_text(encoding="utf-8")
    for expected in (
        "Guard scheduled run against fleet window", "EVENT_NAME",
        "github.event_name", "'schedule'", "weekday() < 5",
        "time(8, 45)", "time(16, 45)", "raise SystemExit(1)",
    ):
        assert expected in text, expected


def _blocked(instant_utc, event="schedule"):
    local = instant_utc.astimezone(ET)
    return event == "schedule" and local.weekday() < 5 and time(8, 45) <= local.time() < time(16, 45)


def test_fleet_window_predicate_catches_late_delivery():
    assert _blocked(datetime(2026, 12, 10, 17, 53, tzinfo=timezone.utc))  # Thu 12:53 EST, the incident
    assert not _blocked(datetime(2026, 12, 11, 3, 55, tzinfo=timezone.utc))  # Thu 22:55 EST, on time
    assert not _blocked(datetime(2026, 12, 12, 17, 53, tzinfo=timezone.utc))  # Saturday, fleet stopped
    assert not _blocked(datetime(2026, 12, 10, 17, 53, tzinfo=timezone.utc), event="workflow_dispatch")
