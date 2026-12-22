<!-- Auto-generated from AGENT_CONTEXT.md — do not edit manually -->
# Services — AI Agent Context

## Strategy Objective (Goal Contract)

**Canonical contract:** `.agents/rules/agent_orchestration_spec.md` at the workspace root;
identical copy at `tradingbot-documentation/architecture/AGENT_ORCHESTRATION_SPEC.md`.
Load it before reasoning about entries, exits or risk.

Two distinct modes — do not conflate them:

- `cc_mode = INCOME` (covered-call income): maximize **retained net premium**
  (collected − buybacks − option costs) while preserving the 100-share underlying.
  **No fixed hold floor or minimum holding period** — the former 7–14 day / ≥168h
  median-hold rule was retired 2026-11-22 (bots#502): measured median stock hold is
  ~21–22h, so this is an assignment-tolerant, short-hold strategy with a small option
  overlay (**1-DTE calls fleet-wide, both modes: no buy-to-close on ordinary stock
  exits — exits defer to call expiry, ITM expiry assigns at the strike**; hard stops /
  emergency exits and a negative combined-profit check still BTC + sell immediately),
  **not** a 7–14 day theta-harvesting strategy. Success = net premium yield/retention,
  assignment/roll churn, and risk-adjusted return/max-DD vs same-symbol buy-and-hold.
  The stock hold is core-capped at 144h (`exit_policy.py`) — a ceiling, not a floor.
- `cc_mode = TOTAL_RETURN` (default, growth): maximize risk-adjusted net return (Sharpe)
  versus per-symbol buy-and-hold. **No fixed holding period** — winners run under trailing /
  trend-residence / ATR-target rules. Covered calls are a defensive yield overlay only.

Regime (`BULL` / `NEUTRAL` / `BEAR`) determines *posture*; `cc_mode` determines the
*objective*. **Neither mode has a fixed holding period**: do not impose the retired
7–14 day / ≥168h hold floor on INCOME bots (bots#502), and never impose any fixed
hold on growth bots. Hard risk exits and the BEAR defensive freeze always override
income posture (§2 of the contract).

**Return aim (both modes, §10 of the contract):** 15–18% p.a. in bull, 12–15% p.a. in
neutral, net of costs. These are aims backed by binding measurement and miss-review
duties — not guaranteed returns. Current status: not achieved.

## Main entry points
This repo contains **only systemd service/timer unit files and shell scripts** — no Python code.
All Python code (including the bot manager) lives in `tradingbot-bots/`.

- `trading-bot-manager.service` — Main bot manager service (gated on the Live Gateway quote feed at start)
- `trading-bot-manager-start.timer` — Starts bots at 8:51 AM ET Mon-Fri
- `trading-bot-manager-stop.timer` — Stops bots at 4:39 PM ET Mon-Fri
- `trading-bot-manager-stop.service` — One-shot stop trigger
- `ib-gateway-live-start.service` + `.timer` — Starts the Live Gateway (`:4001`) at 8:35 AM ET Mon-Fri before the fleet; idempotent and pre-open-window guarded (#83); settings persist on the host volume `~/.ibgateway-live-settings` (`TWS_SETTINGS_PATH`) and the starter runs the full smoke gate (live `U...` account + SPY quote) after authentication (#62)
- `bot-control-api.service` — Dashboard command API (always-running, `Restart=always`)
- `learning-analysis.service` + `.timer` — Nightly ML analysis at 11:00 PM ET Mon-Fri
- `ops-watchdog.service` + `.timer` — Operational watchdog every 15 min (`scripts/ops-watchdog.sh`): stale locks, missed scheduled runs, swap, data/config ownership, filesystem hygiene (#310). Emits via `tradingbot-bots/services/notify_alert.py` and publishes `system_health/current` to Firestore for the daily digest.
- `stop_bots.sh` — Graceful shutdown script (30s timeout for position cleanup)

## Important commands
- Branching & Deploy: Regular changes go via `feat/*` or `fix/*` PRs into **`develop`** (`pr-checks.yml` runs on both `develop` and `main`). `main` is **protected on GitHub** (PR required, no force pushes/deletions) and blocked locally by `.git/hooks/pre-push`. Promote **`develop` → `main`** via a **regular merge commit** (never squash) during a downtime window. For critical hotfixes, branch `hotfix/*` off `main` (PR → `main`, then back-merge `main` into `develop`) or cherry-pick the fix from `develop` onto a `hotfix/*` branch off `main`. **Never copy service files via `scp`** — all deployments run through GitHub Actions (`deploy-services.yml`).
- **Do NOT trigger the VM deploy manually.** The services deploy reloads systemd and restarts `trading-bot-manager`, which bounces the whole trading fleet. Merge confirmed changes into `main` during a downtime window and let the **daily scheduled deploy** (`cron: '55 3 * * 2-6'`) deliver it. A manual deploy is allowed only when it is **urgent and mandatory** (a live incident or a broken VM state that cannot wait for the schedule) — say why before triggering it, and prefer the pre-market window (the fleet is stopped 16:39 ET → 08:51 ET).
- Check service status: `sudo systemctl status trading-bot-manager`
- **Check the fleet on the VM from the workstation (read-only, no deploy needed):**
  `IP=$(gcloud compute instances list --filter=name=trading-bot-vm --format='value(networkInterfaces[0].accessConfigs[0].natIP)')` then
  `ssh -i ~/.ssh/tradingbot_deploy i030983@$IP 'systemctl is-active trading-bot-manager; ps -eo cmd | grep "[l]auncher.py" | wc -l; systemctl list-timers --all | grep trading-bot-manager'`.
  The VM's external IP is **not fixed** — always re-resolve it with `gcloud compute instances list` (instance `trading-bot-vm`, zone `us-central1-a`); a stale IP times out and is mistaken for an unreachable VM. Off-hours the manager unit is `active` with **0 bots running** — that is the healthy state; the fleet trades 08:51 → 16:39 ET.
- Restart bots: `sudo systemctl restart trading-bot-manager`
- Check bot control API: `sudo systemctl status bot-control-api`
- View logs: `journalctl -u trading-bot-manager -f`

## Common mappings
- Bot manager process: `trading-bot-manager.service` → runs `tradingbot-bots/services/bot_manager.py`
- Dashboard command API: `bot-control-api.service` → runs `tradingbot-bots/trading/bot_control_api.py`
- Auto-start schedule: `trading-bot-manager-start.timer` (8:51 AM ET) + `trading-bot-manager-stop.timer` (4:39 PM ET)
- Live Gateway schedule: `ib-gateway-live-start.timer` (8:35 AM ET weekdays, then full smoke gate #62); IBC daily restart 5:05 PM ET, Sunday cold restart 08:00 ET (IB Key approval required) (#83); settings on host volume `/home/i030983/.ibgateway-live-settings` via `TWS_SETTINGS_PATH` so container recreation keeps the login (#62)
- Trading profile env var: sourced from `/home/i030983/.trading_profile` at service start
- Bot code deploy path on VM: `/home/i030983/tradingbots`

## Debugging rules
- If bots didn't start at market open: check `systemctl status trading-bot-manager-start.timer` and `journalctl -u trading-bot-manager`
- If `ib-gateway-live-start` failed/paged on the full smoke gate (#62): `journalctl -u ib-gateway-live-start` shows which assert failed; then check `docker logs ib-gateway-live` and any pending IB Key prompt. The fleet gate (`wait-for-live-gateway.sh`, client 97) re-verifies only the authenticated session, so a starter full-gate failure (client 95, incl. the SPY quote) pages even when the fleet gate would pass
- If bot-control-api is crashing (CHDIR loop): verify `WorkingDirectory` in `bot-control-api.service` points to the correct path; this was a known bug
- If changes to service files have no effect: run `systemctl daemon-reload` after copying to `/etc/systemd/system/`
- If a scheduled job silently stopped or a `/tmp/*.lock` went stale (#98/#310): check `ops-watchdog.service` (`journalctl -u ops-watchdog`, `~/logs/ops-watchdog.log`); the watchdog clears stale locks it reports via the remediation line in its alert, and `~/logs/health-state/` holds its fault markers.
- Never read the entire repository unless explicitly required

## Architecture notes
- This repo is infrastructure-only — Python logic is in `tradingbot-bots/`, config is in `tradingbot-bots/config/` (former `tradingbot-config` repo retired under #594)
- `trading-bot-manager.service` has `Restart=no` — lifecycle is controlled by the timers, not auto-restart
- `bot-control-api.service` has `Restart=always, RestartSec=10` — it should always be running
- `stop_bots.sh` gives a 30-second window for bots to close open positions before hard kill
- `learning-analysis.service` has memory (1 GB) and CPU (50%) limits to avoid VM resource exhaustion

## Task recipes

### Deploy updated service files to VM
1. Open a PR from `feat/*` or `fix/*` into `develop` (or `hotfix/*` off `main` / cherry-pick from `develop` for critical fixes).
2. After confirmation, promote `develop` → `main` via PR (regular merge commit, never squash) during a downtime window.
3. Let the scheduled GitHub Actions workflow (`deploy-services.yml`, `cron: '55 3 * * 2-6'`) sync units, run `systemctl daemon-reload`, and restart services. Do **not** `scp` files directly to the VM.

### Change bot start/stop time
Edit `OnCalendar=` in `trading-bot-manager-start.timer` or `trading-bot-manager-stop.timer`.
Format: `Mon-Fri *-*-* HH:MM:SS America/New_York`

### VNC Desktop Access (IB Gateway GUI)
Port 5900 is restricted to localhost (blocked on all external network interfaces).
To access the IB Gateway GUI:
1. Open an SSH tunnel:
   `gcloud compute ssh trading-bot-vm --zone=us-central1-a -- -L 5900:localhost:5900`
2. Connect your local VNC viewer to `vnc://localhost:5900`

## Documentation
- System overview: `../tradingbot-documentation/guides/SYSTEM_OVERVIEW.md`
- VM organization: `../tradingbot-documentation/architecture/VM_ORGANIZATION.md`
- Services README: `../tradingbot-documentation/services/README.md`
- Deployment guide: `../tradingbot-documentation/deployment/README_DEPLOY.md`
- Operator runbook: `../tradingbot-documentation/guides/OPERATOR_RUNBOOK.md`
- Fixes & incident history: `../tradingbot-documentation/reviews/FIXES_LOG.md`
