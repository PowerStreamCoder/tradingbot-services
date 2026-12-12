"""Tick-harvest units: schedule, client-id reservation, deploy enablement.

The harvester is read-only historical-tick capture for offline replay
(tradingbot-tools --ticks-data-file). These assertions pin the invariants
that keep it safe on the VM: after-close timing, a client id that cannot
collide with bots (3-8) / auditor (20/21) / flatness (22), idempotent
output, and conditional enablement in the deploy workflow.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICE = (ROOT / "tick-harvest.service").read_text(encoding="utf-8")
TIMER = (ROOT / "tick-harvest.timer").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github/workflows/deploy-services.yml").read_text(encoding="utf-8")


def test_timer_runs_after_close_and_gateway_restart():
    assert "OnCalendar=Mon..Fri 18:30:00 America/New_York" in TIMER
    assert "Persistent=true" in TIMER
    assert "Unit=tick-harvest.service" in TIMER


def test_service_uses_reserved_client_id_and_tools_path():
    assert "HARVEST_IBKR_CLIENT_ID=24" in SERVICE
    assert "HARVEST_IBKR_PORT=4001" in SERVICE
    assert "HARVEST_OUTPUT_DIR=/home/i030983/tradingbots/data/ticks" in SERVICE
    assert "/home/i030983/tradingbot-tools/scripts/harvest_ibkr_ticks.py" in SERVICE
    # The reserved-id comment documents the allocation contract.
    assert "bots use 3-8" in SERVICE


def test_service_timeout_allows_full_fleet_harvest():
    # Regression (2026-12-10, re-regressed 2026-12-11): the first VM run
    # was SIGTERMed at the old 1800s cap; the bump to 7200s was sized
    # from that run's files, which the 2026-12-11 busy-second fix (#219)
    # proved were silently truncated at >1000-tick seconds. First FULL
    # run (2026-12-11): IWM 225,871 ticks in 9m10s, then NVDA alone
    # 2,511,139 ticks in ~1h51m (through 15:15 ET only) when 7200s
    # SIGTERMed it. Measured throughput ~380 ticks/s (2.6s per 1000-tick
    # chunk), so 7200s budgets ~2.7M ticks fleet-wide. 43200s (12h)
    # budgets ~16M ticks and a latest 18:35 ET start still ends 06:35 ET,
    # before the 08:35 gateway start.
    assert "TimeoutStartSec=43200s" in SERVICE
    # Progress must reach the journal: block-buffered stdout lost every
    # [HARVEST] line when the 2026-12-10 run was killed.
    assert "Environment=PYTHONUNBUFFERED=1" in SERVICE


def test_deploy_workflow_enables_tick_harvest_conditionally():
    # Ships via the *.service/*.timer glob copy...
    assert "SERVICE_FILES=$(ls *.service" in WORKFLOW
    # ...is in the explicitly-owned/verified unit lists...
    assert "tick-harvest.service" in WORKFLOW
    assert "tick-harvest.timer" in WORKFLOW
    # ...and is only enabled once the harvester script is on the VM
    # (tools deploy lands 10 minutes before this workflow runs).
    assert re.search(
        r"if \[ -f /home/i030983/tradingbot-tools/scripts/harvest_ibkr_ticks\.py \]; then\s*\n"
        r"\s*sudo systemctl enable --now tick-harvest\.timer",
        WORKFLOW,
    )
