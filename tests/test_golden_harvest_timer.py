"""Golden-harvest units: post-close schedule, tools-path script, deploy gate.

The harvester snapshots per-bot trader_state_*.json after the close for
backtest golden sessions (tools#279 parity pilot --initial-state-file
restore). These assertions pin the invariants that keep it safe on the
VM: after-close timing with the fleet stopped, the script arriving via
the tools deploy, and conditional enablement in the deploy workflow.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICE = (ROOT / "golden-harvest.service").read_text(encoding="utf-8")
TIMER = (ROOT / "golden-harvest.timer").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github/workflows/deploy-services.yml").read_text(encoding="utf-8")


def test_timer_runs_after_close_before_tick_harvest():
    assert "OnCalendar=Mon..Fri 17:30:00 America/New_York" in TIMER
    assert "Persistent=true" in TIMER
    assert "Unit=golden-harvest.service" in TIMER


def test_service_uses_tools_path_and_execstartpre_gate():
    assert "/home/i030983/tradingbot-tools/scripts/harvest_golden_snapshots.py" in SERVICE
    assert "ExecStartPre=/usr/bin/test -f /home/i030983/tradingbot-tools/scripts/harvest_golden_snapshots.py" in SERVICE
    assert "SyslogIdentifier=golden-harvest" in SERVICE
    # Fleet must be stopped before state files are copied.
    assert "After=trading-bot-manager-stop.timer" in SERVICE


def test_service_timeout_bounds_a_hung_copy_only():
    # Eight small JSON copies: the cap bounds a hung filesystem, nothing else.
    assert "TimeoutStartSec=600s" in SERVICE
    assert "Environment=PYTHONUNBUFFERED=1" in SERVICE


def test_deploy_workflow_enables_golden_harvest_conditionally():
    # Ships via the *.service/*.timer glob copy...
    assert "SERVICE_FILES=$(ls *.service" in WORKFLOW
    # ...is in the explicitly-owned/verified unit lists...
    assert "golden-harvest.service" in WORKFLOW
    assert "golden-harvest.timer" in WORKFLOW
    # ...and is only enabled once the harvester script is on the VM
    # (tools deploy lands 10 minutes before this workflow runs).
    assert re.search(
        r"if \[ -f /home/i030983/tradingbot-tools/scripts/harvest_golden_snapshots\.py \]; then\s*\n"
        r"\s*sudo systemctl enable --now golden-harvest\.timer",
        WORKFLOW,
    )
