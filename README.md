# Trading Bot Services (`tradingbot-services`)

Systemd service definitions, market timer configurations, failure alerting units, and operational automation scripts for automated GCP VM operations.

---

## 🛠️ Overview

This repository manages the OS-level orchestration of trading bots running on the GCP Compute Engine VM:
- **Fleet Supervision**: `trading-bot-manager.service` runs the bot manager daemon (source maintained in `tradingbot-bots/services/bot_manager.py`) as unprivileged user `i030983`, supervising child bot processes for all enabled symbols in `bots.json`.
- **Dual Interactive Brokers Gateways**: Enables simultaneous paper and live multi-bot trading via two isolated Docker containers (`ib-gateway` on port 4002, `ib-gateway-live` on port 4001). Paper and Live are each capped at 768 MiB after the VM is resized to at least 4 GiB. JVM heaps are sized at `192` MiB each to leave native-memory headroom.
- **Market Schedule Timers**: Systemd timers automatically start bot processes prior to market open (8:51 AM ET) and execute graceful shutdown procedures after market close (4:39 PM ET).
- **Graceful Shutdown (`stop_bots.sh`)**: Sends orderly SIGTERM signals, providing bots a 25-second window to persist open bucket states and flush logs before hard termination.
- **Bot Control API Unit (`bot-control-api.service`)**: Runs the authenticated REST command server (`:8080`) enabling remote actions from the Cloud Run Dashboard. Configured with dedicated `WorkingDirectory`, `PYTHONPATH`, and drop-in `override.conf` for `BOT_CONTROL_API_KEY`.
- **Trade Log Auditor Unit (`trade-log-auditor.service` / `.timer`)**: Runs the offline post-close trade-log auditor at 4:45 PM ET Mon-Fri with `--date latest`, verifying trade integrity across state files, emergency spool (`/data/spool`), and broker snapshots before nightly learning runs. The unit declares `SuccessExitStatus=0 3 4 5`: exit `5` (completed audit *with* critical/high findings, tools#269) is a successful job whose alerts the auditor already dispatched, so it neither marks the unit failed nor double-pages via `OnFailure`; only exit `1` (execution error/crash) and `2` (usage) fail the unit. Deploy order matters — the tools change (03:45 UTC) must land before this unit (03:55 UTC); the nightly cadence guarantees it.
- **Nightly Learning Analysis Unit (`learning-analysis.service` / `.timer`)**: Runs post-market learning analysis at 11:00 PM ET.
- **Sentinel Audit Unit (`sentinel-audit.service` / `.timer`)**: Triggers the dashboard's token-guarded In-Flight Thesis Sentinel audit at 08:30 AM ET Mon-Fri (bots#214). The sentinel is a **risk monitor for open positions**, not a trade generator: it re-scores holdings against their entry thesis and lets bots tighten stops, block new premium, or raise a human advisory before the open. The token lives in a root-provisioned `/home/i030983/.sentinel_audit` file (`root:root`, `chmod 600`), never in Git. The file is a systemd `EnvironmentFile`, so its single line must be `SENTINEL_AUDIT_TOKEN=<token>` — a bare token is not read and the audit returns 401.
- **24/7 Notification Watchdog (`notification-service.service`)**: Standalone watchdog monitoring Firestore for hung bots, daily loss thresholds, and option assignment risks.
- **Automated Failure Alerting (`service-failure-notifier@.service`)**: Systemd failure hook that alerts operators immediately via email whenever any monitored service, timer, or cron job fails (#25).
- **Operational Watchdog (`ops-watchdog.service` / `.timer`)**: Runs `scripts/ops-watchdog.sh` every 15 minutes to catch the *silent* failure modes a VM audit surfaced (#310): stale lock files (#98), missed scheduled runs, swap saturation, gateway container crashes, data/config ownership drift (#297), and filesystem-hygiene drift. The five-minute health check also alerts when either gateway exceeds 80%/90% of its container memory limit. Alerts flow through the same `notify_alert.py` pipeline, and a compact health snapshot is published to Firestore (`system_health/current`) for the daily digest.
- **Operational Health & Backup Scripts**: Automated VM diagnostics (`scripts/health-check.sh`) with auto-detecting dual-gateway checks, and verified database backup creation with integrity self-testing (`scripts/backup-trading-data.sh`).

---

## 📁 Repository Structure

```
tradingbot-services/
├── docker-compose.gateways.yml            # Compose configuration for isolated paper & live gateways
├── trading-bot-manager.service            # Main systemd service supervising bot fleet
├── trading-bot-manager-start.timer        # Timer auto-starting bots at 8:51 AM ET Mon-Fri
├── trading-bot-manager-stop.timer         # Timer auto-stopping bots at 4:39 PM ET Mon-Fri
├── trading-bot-manager-stop.service       # Service executing stop_bots.sh
├── bot-control-api.service                # Authenticated REST API server for dashboard controls
├── trade-log-auditor.service              # Post-close trade-log audit (oneshot, read-only)
├── trade-log-auditor.timer                # Schedules audit at 4:45 PM ET Mon-Fri
├── learning-analysis.service              # Nightly learning analysis unit
├── learning-analysis.timer                # Schedules learning analysis at 11:00 PM ET
├── sentinel-audit.service                 # One-shot curl trigger for the dashboard sentinel audit
├── sentinel-audit.timer                   # Schedules the sentinel audit at 08:30 AM ET Mon-Fri
├── notification-service.service           # 24/7 background Firestore notification watchdog
├── service-failure-notifier@.service      # Dynamic systemd OnFailure notification unit
├── ops-watchdog.service                   # Operational watchdog (oneshot): locks, missed runs, swap, ownership, hygiene
├── ops-watchdog.timer                     # Schedules the operational watchdog every 15 minutes
├── tradingbots.logrotate                  # Standard daily logrotate policy (14-day retention, compress, copytruncate)
├── stop_bots.sh                           # Orderly shutdown and state preservation script
├── scripts/                               # Operational diagnostics and automation scripts
│   ├── health-check.sh                    # Automated system, socket, memory, and dual-gateway check
│   ├── ops-watchdog.sh                    # Stale-lock / missed-run / swap / gateway / ownership watchdog (#310)
│   ├── manage-gateways.sh                 # Dual IB Gateway lifecycle manager (caps, start/stop, verify)
│   ├── smoke-test-live-gateway.py         # Mandatory zero-size live broker verification gate
│   ├── backup-trading-data.sh             # Operational backup with tar integrity self-test & gated FIFO
│   ├── systemd-failure-notify.sh          # Dispatches alerts when systemd units fail
│   ├── cron-run.sh                        # Wrapper for cron job execution with error capture
│   └── setup-git-hooks.sh                 # Pre-push hook preventing direct push to main
├── tests/                                 # Automated test suite
│   ├── test_gateway_configuration.py      # Validates Compose YAML, memory limits, and script syntax
│   └── test_smoke_test_gateway.py         # Validates TCP socket checks, live/paper accounts, and quotes
└── .github/workflows/
    ├── deploy-services.yml                # Protected deployment workflow (with FIFO backups)
    └── pr-checks.yml                      # Syntax, lint, unit tests, Bandit, and secret scan
```

---

## 🚪 Dual Interactive Brokers Gateways (Paper & Live)

To allow bots to run concurrently in paper mode and live mode, the VM hosts two isolated IB Gateway containers:

| Container | Mode | API Port | Socat Port | VNC Port | Secrets File | Memory Limit | JVM Heap |
|---|---|---|---|---|---|---|---|
| `ib-gateway` | Paper | `127.0.0.1:4002` | `127.0.0.1:4004` | `127.0.0.1:5900` | `/home/i030983/.ibgateway.env` | `768m` (`swap: 768m`) | `JAVA_HEAP_SIZE=192` |
| `ib-gateway-live` | Live | `127.0.0.1:4001` | `127.0.0.1:4003` | `127.0.0.1:5901` | `/home/i030983/.ibgateway-live.env` | `768m` (`swap: 768m`) | `JAVA_HEAP_SIZE=192` |

> [!IMPORTANT]
> **Strict Memory Governance**: The `gnzsnz/ib-gateway` image defaults to a 768 MB JVM heap if unconfigured. Keep the host at 4 GiB or larger before applying the Live cap: both gateways are `768m` with a `192` MiB heap, leaving room for native JVM growth (Paper ran a 384 MiB heap until 2026-12-10, when overnight 81-91% flapping alerts showed G1 expanding into the allowance while Live at 192 MiB had none). Combined gateway footprint is capped at 1.5 GiB. Both gateways take a daily IBC soft restart at 5:05 PM ET (`AUTO_RESTART_TIME`, no re-login). The five-minute health check alerts on either gateway at 90% (critical, immediately) and at 80% (high, only after 3 consecutive samples, so transient heap-expansion spikes do not flap).

### Gateway Management CLI (`manage-gateways.sh`)

Manage gateway containers safely via the unified script:

```bash
# Check status of containers, memory usage, and port security
./scripts/manage-gateways.sh status

# Verify that all gateway ports are strictly loopback-bound (127.0.0.1)
./scripts/manage-gateways.sh verify-ports

# Step 1: Cap existing Paper Gateway (Controlled recreation outside RTH)
./scripts/manage-gateways.sh cap-paper

# Step 2: Provision and start Live Gateway (reuses the existing container when
# present; settings also persist on the ~/.ibgateway-live-settings host volume)
./scripts/manage-gateways.sh start-live

# Apply changed container settings (recreates the container; keeps the host
# settings volume — the first recreate onto an empty volume forces a full
# login + IB Key approval, later recreations reuse the populated volume)
./scripts/manage-gateways.sh recreate-live

# Stop Live Gateway (container is kept, not removed)
./scripts/manage-gateways.sh stop-live
```

### Live Gateway 2FA & restart schedule (#83)

IBKR still requires a human IB Key approval for the weekly full reauthentication;
the settings below do **not** bypass 2FA. They only make restarts predictable and
avoid an unnecessary prompt every morning:

| Setting | Value | Effect |
|---|---|---|
| `TIME_ZONE` / `TZ` | `America/New_York` | IBC reads restart times in ET |
| `AUTO_RESTART_TIME` | `05:05 PM` | Daily Gateway restart after the 16:39 ET fleet shutdown; no 2FA |
| `TWS_COLD_RESTART` | `08:00` | Sunday cold restart (after IBKR's 01:00 ET minimum); requires IB Key approval |
| `TWOFA_TIMEOUT_ACTION` | `restart` | A timed-out 2FA prompt retries instead of exiting |
| `RELOGIN_AFTER_TWOFA_TIMEOUT` | `yes` | IBC re-initiates login after a timeout |
| `TWS_SETTINGS_PATH` + volume (#62) | `/home/ibgateway/tws_settings` ← host `~/.ibgateway-live-settings` | Gateway settings (`jts.ini` + per-user dir) persist on the host across container recreation |

> `AUTO_RESTART_TIME` must be zero-padded (`05:05 PM`): IBC rejects `5:05 PM` at login ("Auto restart time setting must be hh:mm AM or hh:mm PM") and silently never schedules the daily restart — the Gateway then logoff-exits overnight and prompts for IB Key every morning (observed 2026-12-08/09). Readiness checks likewise verify an authenticated session (read-only smoke probe), not just a listening `:4001`, because docker-proxy/socat publishes the port before login completes.

`ib-gateway-live-start.timer` starts the Live Gateway at 08:35 ET on weekdays
before the 08:51 ET fleet start. It is idempotent and only starts the gateway in
the 08:00–09:30 ET pre-open window, so a missed run replayed on a later boot
does not trigger an overnight IB Key prompt. `trading-bot-manager.service` also
gates its start on `:4001`; if the quote feed is missing, the manager fails and
pages instead of letting every paper bot crash-loop.

`start-live` and `stop-live` still reuse the existing container. Since #62 the
settings themselves live on the host volume above (created by
`manage-gateways.sh` group-writable for the container uid/gid 1000, since the
host user is uid 1001), so `recreate-live` — the only path that applies a
changed `docker run` configuration — keeps the settings once the volume is
populated.

**One-time migration to the volume (downtime window, IB Key at hand):** the
new mount only takes effect when the container is recreated; deploying the
scripts alone does not migrate the running container. To carry the current
settings over instead of starting empty:

```bash
./scripts/manage-gateways.sh stop-live
mkdir -p ~/.ibgateway-live-settings
chgrp 1000 ~/.ibgateway-live-settings && chmod 2775 ~/.ibgateway-live-settings
docker cp ib-gateway-live:/home/ibgateway/Jts/. ~/.ibgateway-live-settings/
./scripts/manage-gateways.sh recreate-live   # approves via IB Key if prompted
docker inspect ib-gateway-live --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'
```

Skipping the `docker cp` seed is also fine — the first start on the empty
volume simply does a full login and populates it. (If using
`docker-compose.gateways.yml` directly, pre-create the host directory as
above first; otherwise compose creates it root-owned and the gateway cannot
write its settings.)

**Weekly operator step:** approve the IB Key prompt for the Sunday 08:00 ET cold
restart. If it is not approved, the gateway retries and health-check alerts on
`:4001` from 08:30 ET Monday; the fleet will not start until the feed is back.

### Mandatory Live Smoke Test Gate (`smoke-test-live-gateway.py`)

Before routing live traffic, execute the mandatory verification script:

```bash
# Full broker verification (uses ib_insync in venv311)
/home/i030983/venv311/bin/python3 scripts/smoke-test-live-gateway.py

# Dependency-free socket probing only (standard library, zero packages)
python3 scripts/smoke-test-live-gateway.py --socket-only
```

The smoke test asserts:
1. Port reachability on `:4001` (Live) and `:4002` (Paper).
2. Connected account strictly begins with `U...` (fails closed on `DU...` or any unexpected prefix).
3. Real-time market data quote for SPY resolves within 5 seconds.
4. Paper Gateway isolation cross-check: verifies `:4002` strictly routes to `DU...` and detects any dangerous cross-wiring.

Since #62 the scheduled starter (`start-live-gateway.sh`, 08:35 ET weekdays)
runs this full gate automatically once the gateway is authenticated — on both
the already-running and just-started paths, with retries. A failure exits the
starter non-zero so `service-failure-notifier@` pages the operator before the
08:51 ET fleet start; the fleet's own start gate still re-verifies the
authenticated session.

---

## ⚙️ Service Lifecycle & Commands

### 1. Managing the Bot Fleet
```bash
# Check status of the bot manager and child bots
sudo systemctl status trading-bot-manager

# Follow live multi-bot stdout/stderr logs
sudo journalctl -u trading-bot-manager -f

# Manual start / stop / restart
sudo systemctl start trading-bot-manager
sudo systemctl stop trading-bot-manager
sudo systemctl restart trading-bot-manager
```

### 2. Inspecting Configured Timers
```bash
# List all active market open / close timers and next scheduled trigger
sudo systemctl list-timers trading-bot-manager*

# List all systemd timers across all services
sudo systemctl list-timers
```

### 3. Trade Log Auditor
```bash
# Check audit status and recent runs
sudo systemctl status trade-log-auditor
sudo journalctl -u trade-log-auditor -n 100 --no-pager

# Run an audit manually
cd /home/i030983/tradingbot-tools
python3 -m auditor --date latest \
    --broker-snapshot \
    --spool-dir /home/i030983/tradingbots/data/spool \
    --state-file /home/i030983/tradingbots/data/state/*.json \
    --dry-run
```

### 4. Bot Control API & Authentication
```bash
# Check API server status
sudo systemctl status bot-control-api

# View API logs
sudo journalctl -u bot-control-api -f

# Verify API authentication locally
curl -H "X-API-Key: $BOT_CONTROL_API_KEY" http://localhost:8080/health
```

### 5. Running Health Checks & Backups
```bash
# Run system, socket, and dual-gateway health check
bash scripts/health-check.sh

# Run operational watchdog diagnostics
bash scripts/ops-watchdog.sh

# Run manual trading data backup
bash scripts/backup-trading-data.sh
```

---

## 🖥️ Remote GUI Access via VNC

VNC ports `5900` (Paper) and `5901` (Live) are blocked from public internet ingress. GUI access for manual 2FA or account verification requires authenticated SSH port forwarding:

```bash
# Paper Gateway VNC (port 5900)
gcloud compute ssh trading-bot-vm --zone=us-central1-a -- -L 5900:127.0.0.1:5900

# Live Gateway VNC (port 5901)
gcloud compute ssh trading-bot-vm --zone=us-central1-a -- -L 5901:127.0.0.1:5901

# Connect your VNC viewer to localhost:5900 or localhost:5901
```

---

## 🚢 Service Deployment & Backups

Because service definitions require elevated `sudo` privileges and systemd daemon reloads on the VM, deployment is handled with strict controls:
1. **Protected GitHub Action**: Triggered via `workflow_dispatch` with an explicit `confirm: "deploy"` verification parameter, or scheduled daily sync at 03:55 UTC Mon-Fri.
2. **Automated VM Steps**: Copies `.service` and `.timer` files to `/etc/systemd/system/`, syncs `scripts/` to `~/scripts/`, runs `systemctl daemon-reload`, and validates service active state.
3. **Automated Rollback Backups**: VM backups stored in `~/backups/services` with max 3 FIFO retention.

---

## 🔗 Related Ecosystem Repositories

- [tradingbot-bots](file:///Users/i030983/Library/CloudStorage/GoogleDrive-sudhirmakam@gmail.com/My%20Drive/TradingBots/tradingbot-bots/README.md): Bot application code and `bot_manager.py` runtime source.
- [tradingbot-config](https://github.com/PowerStreamCoder/tradingbot-config) (retired under #594 — canonical registry now lives in `tradingbot-bots/config/bots.json`; VM sync target dir unchanged): Registry (`bots.json`) defining enabled symbols and trading profiles.
- [tradingbot-dashboard](file:///Users/i030983/Library/CloudStorage/GoogleDrive-sudhirmakam@gmail.com/My%20Drive/TradingBots/tradingbot-dashboard/README.md): Cloud Run dashboard and operator mode controls.
- [tradingbot-documentation](file:///Users/i030983/Library/CloudStorage/GoogleDrive-sudhirmakam@gmail.com/My%20Drive/TradingBots/tradingbot-documentation/README.md): Architectural design documents, operational runbooks, and disaster recovery.
