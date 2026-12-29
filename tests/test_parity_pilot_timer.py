"""Parity-pilot units: evening schedule, VM paths, conditional enable.

The nightly pilot replays the rolling window with restored golden
state and posts to Firestore parity_reports (tools#279 gate-1 evidence
accrual). Pins: post-close timing, the deployed-bots PYTHONPATH (there
is no ~/tradingbot-bots checkout on the VM), rolling-window invocation,
and conditional enablement in the deploy workflow.

Synth ticks are pinned deliberately (tools#279, 2026-12-28): real-tick
replay timed out the first nightly run (one NVDA session = 1.88M ticks,
>170s on the VM) while synth sessions take seconds, and the baseline
gate evidence (parity_reports/2026-12-25, replay_tick_rows=0) is
synth-tick. Real-tick mode stays available for targeted manual runs.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICE = (ROOT / "parity-pilot.service").read_text(encoding="utf-8")
TIMER = (ROOT / "parity-pilot.timer").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github/workflows/deploy-services.yml").read_text(encoding="utf-8")


def test_timer_runs_evening_weekdays():
    assert "OnCalendar=Mon..Fri 19:30:00 America/New_York" in TIMER
    assert "Persistent=true" in TIMER
    assert "Unit=parity-pilot.service" in TIMER


def test_service_invocation_and_vm_paths():
    assert "backtest.automation.parity_pilot" in SERVICE
    assert "--days 14" in SERVICE
    assert "--post-firestore" in SERVICE
    assert "--state-dir /home/i030983/tradingbots/data/golden" in SERVICE
    assert "--hourly-dir /home/i030983/tradingbots/data/bars_1h" in SERVICE
    # No --ticks-dir: nightly runs synth ticks (see module docstring).
    assert "--ticks-dir" not in SERVICE
    # No ~/tradingbot-bots checkout exists on the VM; the deployed bots
    # package at ~/tradingbots must be on PYTHONPATH for `trading.*`.
    assert "PYTHONPATH=/home/i030983/tradingbot-tools:/home/i030983/tradingbots" in SERVICE
    assert "ExecStartPre=/usr/bin/test -f /home/i030983/tradingbot-tools/backtest/automation/parity_pilot.py" in SERVICE


def test_service_bounds():
    assert "TimeoutStartSec=3600s" in SERVICE
    assert "MemoryMax=3G" in SERVICE
    assert "CPUQuota=50%" in SERVICE


def test_deploy_workflow_enables_parity_pilot_conditionally():
    assert "parity-pilot.service" in WORKFLOW
    assert "parity-pilot.timer" in WORKFLOW
    assert re.search(
        r"if \[ -f /home/i030983/tradingbot-tools/backtest/automation/parity_pilot\.py \]; then\s*\n"
        r"\s*sudo systemctl enable --now parity-pilot\.timer",
        WORKFLOW,
    )
