"""
Unit tests for gateway configurations and scripts (Phase 1).
"""

import os
import unittest
import yaml
import subprocess


class TestGatewayConfiguration(unittest.TestCase):

    def setUp(self):
        self.repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        self.compose_file = os.path.join(self.repo_root, "docker-compose.gateways.yml")
        self.manage_script = os.path.join(self.repo_root, "scripts", "manage-gateways.sh")
        self.health_script = os.path.join(self.repo_root, "scripts", "health-check.sh")
        self.watchdog_script = os.path.join(self.repo_root, "scripts", "ops-watchdog.sh")
        self.backup_data_script = os.path.join(self.repo_root, "scripts", "backup-trading-data.sh")
        self.gitignore_file = os.path.join(self.repo_root, ".gitignore")

    def test_docker_compose_valid_and_constrained(self):
        """Verify docker-compose.gateways.yml has valid syntax, memory caps, and loopback ports."""
        self.assertTrue(os.path.exists(self.compose_file), "docker-compose.gateways.yml must exist")

        with open(self.compose_file, "r") as f:
            data = yaml.safe_load(f)

        self.assertIn("services", data)
        services = data["services"]

        self.assertIn("ib-gateway-paper", services)
        self.assertIn("ib-gateway-live", services)

        for svc_name in ["ib-gateway-paper", "ib-gateway-live"]:
            svc = services[svc_name]
            # Verify memory and swap limits
            expected_limit = "768m"
            self.assertEqual(svc.get("mem_limit"), expected_limit)
            self.assertEqual(svc.get("memswap_limit"), expected_limit)

            # Keep each JVM heap below its container cap for native headroom.
            # Paper matched Live at 192 MiB on 2026-12-10: at 384 MiB its G1
            # heap expanded into the allowance and flapped 81-91% overnight,
            # while Live (same image, heavier market-data load) at 192 MiB
            # never alerted.
            env = svc.get("environment", [])
            expected_heap = "JAVA_HEAP_SIZE=192"
            self.assertIn(
                expected_heap, env,
                f"Service '{svc_name}' must configure {expected_heap} for gnzsnz/ib-gateway"
            )
            self.assertIn(
                "TWS_ACCEPT_INCOMING=accept", env,
                f"Service '{svc_name}' must auto-accept loopback API clients"
            )

            if svc_name == "ib-gateway-live":
                self.assertEqual(svc.get("restart"), "no")
                self.assertIn("127.0.0.1:4001:4003", svc.get("ports", []))
                # #83: predictable 2FA/restart behaviour without bypassing IBKR.
                for setting in (
                    "TIME_ZONE=America/New_York",
                    "TZ=America/New_York",
                    "AUTO_RESTART_TIME=05:05 PM",
                    "TWS_COLD_RESTART=08:00",
                    "TWOFA_TIMEOUT_ACTION=restart",
                    "RELOGIN_AFTER_TWOFA_TIMEOUT=yes",
                ):
                    self.assertIn(setting, env, f"Live Gateway must set {setting}")
            else:
                # The gateway API listens on container loopback; the image's
                # socat bridge is 4004, so host 4002 must target it.
                self.assertIn("127.0.0.1:4002:4004", svc.get("ports", []))
                # Daily IBC soft restart (no re-login, no cold restart) after
                # the 16:39 ET fleet stop, mirroring Live.
                for setting in (
                    "TIME_ZONE=America/New_York",
                    "TZ=America/New_York",
                    "AUTO_RESTART_TIME=05:05 PM",
                ):
                    self.assertIn(setting, env, f"Paper Gateway must set {setting}")
                self.assertFalse(
                    any(s.startswith("TWS_COLD_RESTART") for s in env),
                    "Paper must not cold-restart (would need an unattended login)",
                )

            # Verify loopback-only port bindings
            ports = svc.get("ports", [])
            for p in ports:
                self.assertTrue(
                    p.startswith("127.0.0.1:"),
                    f"Port binding '{p}' in service '{svc_name}' must be loopback only (127.0.0.1)"
                )

    def test_manage_gateways_invalid_command(self):
        """Edge case: manage-gateways.sh exits with code 1 and usage on invalid command."""
        res = subprocess.run([self.manage_script, "invalid-cmd"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 1)
        self.assertIn("Usage:", res.stdout + res.stderr)

    def test_manage_gateways_verify_ports(self):
        """Edge case: manage-gateways.sh verify-ports runs without syntax error."""
        res = subprocess.run([self.manage_script, "verify-ports"], capture_output=True, text=True)
        # Exits cleanly and produces output for the 6 ports
        for p in ["4001", "4002", "4003", "4004", "5900", "5901"]:
            self.assertIn(f"Port {p}:", res.stdout)

    def test_manage_gateways_bash_syntax(self):
        """Verify manage-gateways.sh passes bash syntax check."""
        res = subprocess.run(["bash", "-n", self.manage_script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Syntax error in manage-gateways.sh: {res.stderr}")

    def test_health_check_bash_syntax(self):
        """Verify health-check.sh passes bash syntax check."""
        res = subprocess.run(["bash", "-n", self.health_script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Syntax error in health-check.sh: {res.stderr}")

    def test_paper_gateway_cap_paper_matches_compose_heap_and_restart(self):
        """cap-paper must recreate Paper with the compose heap/restart settings."""
        with open(self.manage_script, "r") as f:
            content = f.read()
        self.assertIn('JAVA_HEAP_SIZE="192"', content)
        self.assertIn('PAPER_AUTO_RESTART_TIME="05:05 PM"', content)
        cap_body = content.split("cap_paper() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('-e AUTO_RESTART_TIME="${PAPER_AUTO_RESTART_TIME}"', cap_body)
        self.assertIn('-e TIME_ZONE="${PAPER_TIME_ZONE}"', cap_body)

    def test_auto_restart_times_zero_padded_for_ibc(self):
        """IBC rejects non-zero-padded restart times and silently skips the restart.

        Regression (2026-12-09): AUTO_RESTART_TIME="5:05 PM" logged "Auto
        restart time setting must be hh:mm AM or hh:mm PM" at every login, the
        17:05 ET restart never fired, the Gateway exited at its nightly
        logoff, and a full IB Key 2FA prompt fired every weekday morning.
        """
        import re

        pattern = re.compile(r"^\d{2}:\d{2} (AM|PM)$")

        with open(self.manage_script, "r") as f:
            content = f.read()
        for var in ("PAPER_AUTO_RESTART_TIME", "LIVE_AUTO_RESTART_TIME"):
            m = re.search(rf'^{var}="([^"]+)"', content, re.MULTILINE)
            self.assertIsNotNone(m, f"{var} not found in manage-gateways.sh")
            self.assertRegex(
                m.group(1), pattern,
                f"{var} must be zero-padded HH:MM AM/PM for IBC",
            )

        with open(self.compose_file, "r") as f:
            services = yaml.safe_load(f)["services"]
        for svc_name in ("ib-gateway-paper", "ib-gateway-live"):
            values = [
                e.split("=", 1)[1]
                for e in services[svc_name].get("environment", [])
                if e.startswith("AUTO_RESTART_TIME=")
            ]
            self.assertEqual(len(values), 1, f"{svc_name} must set AUTO_RESTART_TIME once")
            self.assertRegex(
                values[0], pattern,
                f"{svc_name} AUTO_RESTART_TIME must be zero-padded HH:MM AM/PM for IBC",
            )

    def test_health_check_gateway_memory_warn_requires_sustained_samples(self):
        """Warn fires only after 3 consecutive samples; critical fires at once.

        Reproduces the 2026-12-10 overnight flap (81% -> 91% -> 87%) against
        check_gateway_memory with a mocked docker CLI.
        """
        import shlex
        import tempfile

        with open(self.health_script, "r") as f:
            content = f.read()

        def extract(name):
            start = content.index(f"{name}() {{")
            end = content.index("\n}", start) + 2
            return content[start:end]

        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "health-state")
            os.makedirs(state_dir)
            calls_file = os.path.join(td, "notify-calls.txt")
            counts_file = os.path.join(td, "stage-counts.txt")
            script = f"""
            set -u
            STATE_DIR={shlex.quote(state_dir)}
            ALERT_FILE={shlex.quote(os.path.join(td, "health-alerts.log"))}
            LOG_FILE={shlex.quote(os.path.join(td, "health-check.log"))}
            ALERTS=0
            GATEWAY_MEM_WARN_PCT=80
            GATEWAY_MEM_CRIT_PCT=90
            GATEWAY_MEM_WARN_SAMPLES=3
            now() {{ printf 'test-time\\n'; }}
            date() {{ printf '%s\\n' 100; }}
            email_alert() {{ printf '%s|%s|%s\\n' "$1" "$3" "$4" >> {shlex.quote(calls_file)}; }}
            docker() {{
                case "$*" in
                    *MemPerc*) printf '%s\\n' "$MOCK_PCT" ;;
                    *MemUsage*) printf '650MiB / 768MiB\\n' ;;
                    *inspect*) printf 'started=2026-12-09T23:45:08Z OOMKilled=false restarts=2\\n' ;;
                esac
            }}
            {extract("report")}
            {extract("container_memory_pct")}
            {extract("container_memory_usage")}
            {extract("container_memory_info")}
            {extract("check_gateway_memory")}
            stage() {{ local n=0; [ -f {shlex.quote(calls_file)} ] && n=$(wc -l < {shlex.quote(calls_file)}); printf '%s\\n' "$n" >> {shlex.quote(counts_file)}; }}
            MOCK_PCT="81.16%" check_gateway_memory ib-gateway Paper ib-gateway-paper
            stage
            MOCK_PCT="81.59%" check_gateway_memory ib-gateway Paper ib-gateway-paper
            stage
            MOCK_PCT="86.70%" check_gateway_memory ib-gateway Paper ib-gateway-paper
            stage
            MOCK_PCT="91.01%" check_gateway_memory ib-gateway Paper ib-gateway-paper
            stage
            MOCK_PCT="50.00%" check_gateway_memory ib-gateway Paper ib-gateway-paper
            stage
            """
            result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

            with open(counts_file) as f:
                stages = [int(line.strip()) for line in f if line.strip()]
            # s1: suppressed, s2: suppressed, s3: warning email (1),
            # crit sample: warning-recovered + critical (3), drop: critical-recovered (4)
            self.assertEqual(stages, [0, 0, 1, 3, 4])

            with open(calls_file) as f:
                calls = f.read()
            self.assertIn("650MiB / 768MiB", calls)
            self.assertIn("started=2026-12-09T23:45:08Z OOMKilled=false restarts=2", calls)
            self.assertIn("sustained 3 samples", calls)

    def test_gateway_launcher_requires_four_gib_host_for_live_limit(self):
        """The 768 MiB live limit must not be launched below the host-memory guard."""
        with open(self.manage_script, "r") as f:
            content = f.read()
        self.assertIn('LIVE_MEM_LIMIT="768m"', content)
        self.assertIn('MIN_LIVE_HOST_MEM_MB="3800"', content)
        self.assertIn('--memory="${LIVE_MEM_LIMIT}"', content)
        self.assertIn("Refusing to start the ${LIVE_MEM_LIMIT} Live Gateway", content)

    def test_live_gateway_start_preserves_reauth_state(self):
        """start-live must reuse the container; only recreate-live removes it.

        Removing the container discards the IBC reauthentication state, which
        forces a full login + IB Key prompt on every start (#83).
        """
        with open(self.manage_script, "r") as f:
            content = f.read()
        start_body = content.split("start_live() {", 1)[1].split("\n}\n", 1)[0]
        recreate_body = content.split("recreate_live() {", 1)[1].split("\n}\n", 1)[0]

        self.assertIn("docker start ib-gateway-live", start_body)
        self.assertNotIn("docker rm", start_body)
        self.assertIn("docker rm -f ib-gateway-live", recreate_body)

        for setting in (
            "AUTO_RESTART_TIME",
            "TWS_COLD_RESTART",
            "TIME_ZONE",
            "TWOFA_TIMEOUT_ACTION=restart",
            "RELOGIN_AFTER_TWOFA_TIMEOUT=yes",
        ):
            self.assertIn(setting, content)

    def test_live_gateway_stop_keeps_container(self):
        """stop-live must stop without removing so reauth state survives."""
        with open(self.manage_script, "r") as f:
            content = f.read()
        stop_body = content.split("stop_live() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("docker stop ib-gateway-live", stop_body)
        self.assertNotIn("docker rm", stop_body)

    def test_live_gateway_preopen_timer_and_fleet_gate(self):
        """The gateway starts before the fleet and the fleet is gated on :4001."""
        timer = open(os.path.join(self.repo_root, "ib-gateway-live-start.timer")).read()
        service = open(os.path.join(self.repo_root, "ib-gateway-live-start.service")).read()
        manager = open(os.path.join(self.repo_root, "trading-bot-manager.service")).read()

        self.assertIn("OnCalendar=Mon-Fri 08:35:00 America/New_York", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("Unit=ib-gateway-live-start.service", timer)
        self.assertIn("ExecStart=/home/i030983/scripts/start-live-gateway.sh", service)
        self.assertIn("OnFailure=service-failure-notifier@%n.service", service)
        self.assertIn(
            "ExecStartPre=/home/i030983/scripts/wait-for-live-gateway.sh", manager
        )
        self.assertIn("TimeoutStartSec=420", manager)

    def test_preopen_starter_is_idempotent_and_window_guarded(self):
        """A missed timer replayed overnight must not trigger an IB Key prompt."""
        starter = os.path.join(self.repo_root, "scripts", "start-live-gateway.sh")
        gate = os.path.join(self.repo_root, "scripts", "wait-for-live-gateway.sh")
        for script in (starter, gate):
            res = subprocess.run(["bash", "-n", script], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Syntax error in {script}: {res.stderr}")

        with open(starter, "r") as f:
            content = f.read()
        self.assertIn("already listening; nothing to do", content)
        self.assertIn("10#$hour_min >= 800 && 10#$hour_min <= 930", content)
        self.assertIn("LIVE_GATEWAY_START_FORCE", content)

        with open(gate, "r") as f:
            gate_content = f.read()
        self.assertIn("Paper bots would crash-loop", gate_content)
        self.assertIn("exit 1", gate_content)

        # Host :4001 (docker-proxy/socat) listens before Gateway login
        # completes, so readiness must verify an authenticated session via
        # the smoke probe, not just a listening TCP port.
        for script_content in (content, gate_content):
            self.assertIn("live_gateway_authenticated", script_content)
            self.assertIn("smoke-test-live-gateway.py", script_content)

    def test_live_gateway_settings_persist_on_host_volume(self):
        """Live settings persist on the host across recreation (#62).

        The gnzsnz image stores jts.ini + per-user settings under
        TWS_SETTINGS_PATH; both the compose file and the script's creation
        path must point it at the bind-mounted host directory, and the host
        directory must be made writable for the container uid/gid 1000.
        Paper (no 2FA) stays unmounted, as before.
        """
        with open(self.compose_file, "r") as f:
            services = yaml.safe_load(f)["services"]
        live = services["ib-gateway-live"]
        self.assertIn(
            "TWS_SETTINGS_PATH=/home/ibgateway/tws_settings",
            live.get("environment", []),
        )
        self.assertIn(
            "/home/i030983/.ibgateway-live-settings:/home/ibgateway/tws_settings",
            live.get("volumes", []),
        )
        paper = services["ib-gateway-paper"]
        self.assertFalse(
            any(e.startswith("TWS_SETTINGS_PATH") for e in paper.get("environment", [])),
            "Paper must not set TWS_SETTINGS_PATH (#62 is a Live-only concern)",
        )
        self.assertFalse(paper.get("volumes"), "Paper must not mount a settings volume")

        with open(self.manage_script, "r") as f:
            content = f.read()
        self.assertIn('LIVE_SETTINGS_HOST_DIR="/home/i030983/.ibgateway-live-settings"', content)
        self.assertIn('LIVE_SETTINGS_CONTAINER_DIR="/home/ibgateway/tws_settings"', content)
        self.assertIn("ensure_live_settings_dir() {", content)
        self.assertIn('mkdir -p "$LIVE_SETTINGS_HOST_DIR"', content)
        self.assertIn('chgrp "$LIVE_SETTINGS_GID"', content)
        self.assertIn("chmod 2775", content)

        start_body = content.split("start_live() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("ensure_live_settings_dir || return 1", start_body)
        self.assertIn('-v "${LIVE_SETTINGS_HOST_DIR}:${LIVE_SETTINGS_CONTAINER_DIR}"', start_body)
        self.assertIn('-e TWS_SETTINGS_PATH="${LIVE_SETTINGS_CONTAINER_DIR}"', start_body)

    def test_live_gateway_start_runs_full_smoke_gate(self):
        """Scheduled start chains the full (non-skipped) smoke gate (#62).

        Readiness polling keeps the cheap --skip-market-data probe (client
        94); after readiness the starter must run the full probe (client 95:
        live U... account + SPY quote) on both the already-running and the
        just-started paths, failing loudly so OnFailure pages the operator.
        """
        starter = os.path.join(self.repo_root, "scripts", "start-live-gateway.sh")
        res = subprocess.run(["bash", "-n", starter], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Syntax error in {starter}: {res.stderr}")

        with open(starter, "r") as f:
            content = f.read()
        self.assertIn("verify_full_smoke() {", content)
        self.assertIn("FULL_SMOKE_ATTEMPTS=3", content)
        self.assertIn(
            '"$VENV_PYTHON" "$SMOKE_TEST" --timeout 10 --client-id "$FULL_SMOKE_CLIENT_ID"',
            content,
        )
        self.assertNotIn(
            '"$SMOKE_TEST" --skip-market-data --timeout 10 --client-id "$FULL_SMOKE_CLIENT_ID"',
            content,
        )
        # Both readiness paths gate on the full smoke result.
        self.assertEqual(content.count("if ! verify_full_smoke"), 2)

    def test_live_gateway_starter_skips_smoke_gate_on_us_holiday(self):
        """Regression (2026-12-25): on Christmas Day (Friday, US market
        holiday) the 08:35 starter fired anyway, no SPY tick could ever
        arrive from a closed exchange, and the full smoke gate paged as a
        false alarm. The starter must consult the canonical bots calendar
        (trading.market_hours.is_us_holiday) and skip silently on holidays,
        while failing OPEN (gate still runs) if the calendar is missing.
        """
        import sys
        import tempfile

        starter = os.path.join(self.repo_root, "scripts", "start-live-gateway.sh")
        res = subprocess.run(["bash", "-n", starter], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Syntax error in {starter}: {res.stderr}")

        with open(starter, "r") as f:
            content = f.read()
        self.assertIn("is_us_market_holiday() {", content)
        # Direct file load, not package import (review 2026-12-25: importing
        # the trading package pulls .config/.base into the starter path).
        self.assertIn("spec_from_file_location", content)
        self.assertIn('"$BOTS_DIR/trading/market_hours.py"', content)
        self.assertNotIn("\nfrom trading.market_hours import", content)
        self.assertIn('BOTS_DIR="${BOTS_DIR:-/home/i030983/tradingbots}"', content)
        guard = 'if [ "${LIVE_GATEWAY_START_FORCE:-0}" != "1" ] && is_us_market_holiday; then'
        self.assertIn(guard, content)
        self.assertIn("US market holiday today", content)
        # The guard must precede both gateway_ready paths (already-running
        # and just-started) so neither reaches the SPY-quote gate.
        self.assertLess(content.index(guard), content.index("if gateway_ready; then"))

        # Behavioural: extract the function and drive it with a stub
        # canonical calendar (loaded directly by path, no package needed).
        with tempfile.TemporaryDirectory() as td:
            pkg = os.path.join(td, "trading")
            os.makedirs(pkg)
            calendar = os.path.join(pkg, "market_hours.py")
            with open(calendar, "w") as f:
                f.write(
                    "import os\n"
                    "def is_us_holiday(ts):\n"
                    "    return os.environ.get('MOCK_HOLIDAY') == '1'\n"
                )
            script = f"""
            export VENV_PYTHON="{sys.executable}"
            export BOTS_DIR="{td}"
            eval "$(sed -n '/^is_us_market_holiday()/,/^}}/p' '{starter}')"
            export MOCK_HOLIDAY=1
            is_us_market_holiday || exit 10
            export MOCK_HOLIDAY=0
            is_us_market_holiday && exit 11
            export BOTS_DIR="/nonexistent-bots-dir"
            is_us_market_holiday && exit 12
            export BOTS_DIR="{td}"
            printf 'raise RuntimeError("broken calendar")\\n' > "{calendar}"
            is_us_market_holiday && exit 13
            exit 0
            """
            res = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            self.assertEqual(
                res.returncode, 0,
                f"Holiday-guard behaviour failed (code {res.returncode}): {res.stderr}",
            )

    def test_gateway_wait_loops_use_wall_clock_deadline(self):
        """Wait budgets must be wall-clock, or probe time outlives TimeoutStartSec.

        Regression (2026-12-14): both loops counted only slept seconds
        (``waited=$((waited + POLL_SECONDS))``) while each readiness probe
        costs ~10s against an unauthenticated gateway, so the 300s gate
        budget stretched past systemd's TimeoutStartSec=420 and the unit
        died with Result=timeout before the script could exit 1 cleanly.
        """
        for name in ("start-live-gateway.sh", "wait-for-live-gateway.sh"):
            path = os.path.join(self.repo_root, "scripts", name)
            with open(path, "r") as f:
                content = f.read()
            self.assertIn("deadline_seconds", content, name)
            self.assertIn("date +%s", content, name)
            self.assertNotIn("waited=$((waited +", content, name)

    def test_health_check_live_window_opens_before_fleet_start(self):
        """A dead :4001 must alert before 08:51 ET, not at 09:00 ET."""
        with open(self.health_script, "r") as f:
            content = f.read()
        self.assertIn("10#$hour_min >= 830 && 10#$hour_min <= 1700", content)
        self.assertIn("08:30-17:00 ET", content)

    def test_health_check_parses_docker_memory_percent(self):
        """Gateway memory monitoring reads container memory, not host RAM."""
        with open(self.health_script, "r") as f:
            content = f.read()
        start = content.index("container_memory_pct() {")
        end = content.index("\n}", start) + 2
        function = content[start:end]
        script = (
            'docker() { printf "%s\\n" "$MOCK_DOCKER_MEM"; }\n'
            + function
            + "\ncontainer_memory_pct ib-gateway-live\n"
        )
        env = os.environ.copy()
        env["MOCK_DOCKER_MEM"] = "81.25%"
        result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "81.25")

    def test_alert_dedup_key_is_new_after_recovery(self):
        """A recurrence after recovery must not reuse the previous 24-hour throttle key."""
        import shlex
        import tempfile

        for script_path, source_name in (
            (self.health_script, "vm-health"),
            (self.watchdog_script, "vm-ops"),
        ):
            with self.subTest(source=source_name), tempfile.TemporaryDirectory() as td:
                with open(script_path, "r") as f:
                    content = f.read()
                start = content.index("report() {")
                end = content.index("\n}", start) + 2
                report_function = content[start:end]
                state_dir = os.path.join(td, "health-state")
                os.makedirs(state_dir)
                calls_file = os.path.join(td, "notify-calls.txt")
                script = f"""
                set -u
                STATE_DIR={shlex.quote(state_dir)}
                ALERT_FILE={shlex.quote(os.path.join(td, "health-alerts.log"))}
                NOTIFY_CALLS={shlex.quote(calls_file)}
                ALERTS=0
                TEST_EPOCH=100
                now() {{ printf 'test-time\\n'; }}
                date() {{ printf '%s\\n' "$TEST_EPOCH"; }}
                email_alert() {{ printf '%s\\n' "$2" >> "$NOTIFY_CALLS"; }}
                {report_function}
                report 1 gateway critical "Gateway down" "test"
                report 1 gateway critical "Gateway down" "test"
                report 0 gateway critical "Gateway down" ""
                TEST_EPOCH=101
                report 1 gateway critical "Gateway down" "test"
                """
                result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                with open(calls_file, "r") as f:
                    calls = [line.strip() for line in f]
                self.assertEqual(len(calls), 4)
                self.assertEqual(calls[0], calls[1], "repeats in one incident should share a throttle key")
                self.assertIn(f"{source_name}:recovered:gateway", calls[2])
                self.assertNotEqual(calls[0], calls[3], "a new incident must get a fresh throttle key")

    def test_ops_watchdog_bash_syntax(self):
        """Verify ops-watchdog.sh passes bash syntax check."""
        res = subprocess.run(["bash", "-n", self.watchdog_script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Syntax error in ops-watchdog.sh: {res.stderr}")

    def test_all_operational_scripts_syntax(self):
        """Verify all scripts/*.sh pass bash syntax check."""
        scripts_dir = os.path.join(self.repo_root, "scripts")
        for fname in os.listdir(scripts_dir):
            if fname.endswith(".sh"):
                fpath = os.path.join(scripts_dir, fname)
                res = subprocess.run(["bash", "-n", fpath], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"Syntax error in {fname}: {res.stderr}")

    def test_gitignore_contains_secrets_rules(self):
        """Verify .gitignore includes gateway secret rules."""
        with open(self.gitignore_file, "r") as f:
            content = f.read()
        self.assertIn("*.ibgateway*.env", content)
        self.assertIn("*.env", content)

    def test_trade_log_auditor_service_dual_gateway_env(self):
        """Verify trade-log-auditor.service configures dual gateway ports, client IDs, and auto probe."""
        service_file = os.path.join(self.repo_root, "trade-log-auditor.service")
        self.assertTrue(os.path.exists(service_file), "trade-log-auditor.service must exist")

        with open(service_file, "r") as f:
            content = f.read()

        # Phase 4 Mandatory 3 expectations
        self.assertIn("Environment=AUDITOR_BROKER_PORT=4002", content)
        self.assertIn("Environment=AUDITOR_BROKER_PORT_PAPER=4002", content)
        self.assertIn("Environment=AUDITOR_CLIENT_ID_PAPER=20", content)
        self.assertIn("Environment=AUDITOR_BROKER_PORT_LIVE=4001", content)
        self.assertIn("Environment=AUDITOR_CLIENT_ID_LIVE=21", content)
        self.assertIn("Environment=CHECK_LIVE_GATEWAY=auto", content)

        # Verification of no client ID collision with bots (3-8) or flatness gate (22)
        bot_ids = {"3", "4", "5", "6", "7", "8"}
        flatness_id = "22"
        self.assertNotIn("AUDITOR_CLIENT_ID_PAPER=" + flatness_id, content)
        self.assertNotIn("AUDITOR_CLIENT_ID_LIVE=" + flatness_id, content)
        for bid in bot_ids:
            self.assertNotIn("AUDITOR_CLIENT_ID_PAPER=" + bid, content)
            self.assertNotIn("AUDITOR_CLIENT_ID_LIVE=" + bid, content)

    def test_trade_log_auditor_exit_semantics(self):
        """#155 AUD-005 + 2026-12-20: findings exit 5 (success); inconclusive/busy do not fail."""
        service_file = os.path.join(self.repo_root, "trade-log-auditor.service")
        with open(service_file, "r") as f:
            content = f.read()

        self.assertIn("SuccessExitStatus=0 3 4 5", content)
        self.assertIn("critical/high findings", content)
        self.assertIn("LOCK_BUSY", content)

    def test_live_gateway_market_hours_gating_in_watchdog_and_health_scripts(self):
        """Verify ops-watchdog.sh and health-check.sh gate live gateway checks to market hours."""
        import tempfile
        for script_path in [self.watchdog_script, self.health_script]:
            script_name = os.path.basename(script_path)
            with open(script_path, "r") as f:
                content = f.read()

            self.assertIn("LIVE_GATEWAY_MARKET_HOURS_ONLY", content, f"{script_name} must configure LIVE_GATEWAY_MARKET_HOURS_ONLY")
            self.assertIn("is_live_trading_window", content, f"{script_name} must define is_live_trading_window")

            with tempfile.TemporaryDirectory() as td:
                mock_date = os.path.join(td, "date")
                with open(mock_date, "w") as f:
                    f.write("""#!/bin/bash
if [ "$1" = "+%u" ]; then
    echo "${MOCK_DOW:-1}"
elif [ "$1" = "+%H%M" ]; then
    echo "${MOCK_HM:-1200}"
else
    /bin/date "$@"
fi
""")
                os.chmod(mock_date, 0o755)

                test_cmd = f"""
                export PATH="{td}:$PATH"
                eval "$(sed -n '/^is_live_trading_window()/,/^}}/p' '{script_path}')"

                # 1. Unconstrained when LIVE_GATEWAY_MARKET_HOURS_ONLY=0
                LIVE_GATEWAY_MARKET_HOURS_ONLY=0 MOCK_DOW=6 MOCK_HM=0100 is_live_trading_window || exit 1

                # 2. Weekends -> out of window (exit code 1 from function)
                MOCK_DOW=6 MOCK_HM=1200 is_live_trading_window && exit 2 # Saturday
                MOCK_DOW=7 MOCK_HM=1200 is_live_trading_window && exit 3 # Sunday

                # 3. Off-hours weekdays -> out of window
                MOCK_DOW=4 MOCK_HM=0829 is_live_trading_window && exit 4 # 08:29 ET
                MOCK_DOW=4 MOCK_HM=1701 is_live_trading_window && exit 5 # 17:01 ET
                MOCK_DOW=4 MOCK_HM=2000 is_live_trading_window && exit 6 # 20:00 ET (01:00 UTC overnight)

                # 4. In-window weekdays -> in window (exit code 0 from function)
                MOCK_DOW=1 MOCK_HM=0830 is_live_trading_window || exit 7 # Mon 08:30 ET
                MOCK_DOW=3 MOCK_HM=1430 is_live_trading_window || exit 8 # Wed 14:30 ET
                MOCK_DOW=5 MOCK_HM=1700 is_live_trading_window || exit 9 # Fri 17:00 ET

                exit 0
                """
                res = subprocess.run(["bash", "-c", test_cmd], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"Market hours gating test failed for {script_name} (code {res.returncode}): {res.stderr}")

    def test_watchdog_backup_hygiene_split_alerts(self):
        """Verify ops-watchdog synchronizes alerts with FIFO, TTL, size, integrity, and freshness."""
        import tempfile
        import shutil
        import tarfile

        td = tempfile.mkdtemp(prefix="watchdog_test_")
        try:
            logs_dir = os.path.join(td, "logs")
            state_dir = os.path.join(logs_dir, "health-state")
            backups_dir = os.path.join(td, "backups")
            os.makedirs(state_dir, exist_ok=True)
            os.makedirs(backups_dir, exist_ok=True)

            legacy_marker = os.path.join(state_dir, "hygiene-backups")
            legacy_age_marker = os.path.join(state_dir, "hygiene-backups-age")
            size_marker = os.path.join(state_dir, "hygiene-backups-size")
            fifo_marker = os.path.join(state_dir, "hygiene-backups-fifo")
            dumps_marker = os.path.join(state_dir, "hygiene-backups-dumps")
            integrity_marker = os.path.join(state_dir, "hygiene-backups-integrity")
            freshness_marker = os.path.join(state_dir, "hygiene-backups-freshness")

            # Seed legacy markers to verify they are automatically cleared
            with open(legacy_marker, "w") as f:
                f.write("old")
            with open(legacy_age_marker, "w") as f:
                f.write("old")

            trading_data_dir = os.path.join(backups_dir, "trading-data")
            services_dir = os.path.join(backups_dir, "services")
            os.makedirs(trading_data_dir, exist_ok=True)
            os.makedirs(services_dir, exist_ok=True)

            dummy_src = os.path.join(td, "dummy.txt")
            with open(dummy_src, "w") as f:
                f.write("data")

            # 1. Healthy state: 3 valid archives, latest is fresh (<50h)
            for i in range(3):
                fpath = os.path.join(trading_data_dir, f"trading-state-2026100{i}.tar.gz")
                with tarfile.open(fpath, "w:gz") as tar:
                    tar.add(dummy_src, arcname="dummy.txt")

                sdir = os.path.join(services_dir, f"backup-2026100{i}-120000")
                os.makedirs(sdir, exist_ok=True)

            # Fresh operational profile dump (< 30 days old)
            fresh_profile = os.path.join(backups_dir, "trading_profile_backup_fresh.txt")
            with open(fresh_profile, "w") as f:
                f.write("paper")

            env = os.environ.copy()
            env["OPS_WATCHDOG_LOG_DIR"] = logs_dir
            env["BACKUP_DIR"] = backups_dir
            env["OPS_WATCHDOG_DRY_RUN"] = "1"
            env["BACKUP_MAX_GB"] = "1"
            env["BACKUP_MAX_AGE_DAYS"] = "30"
            env["BACKUP_MAX_HOURS"] = "50"

            res = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertFalse(os.path.exists(legacy_marker), "Legacy marker must be cleared on healthy run")
            self.assertFalse(os.path.exists(legacy_age_marker), "Legacy age marker must be cleared")
            self.assertFalse(os.path.exists(size_marker), "Size marker must not trigger for small backup")
            self.assertFalse(os.path.exists(fifo_marker), "FIFO marker must not trigger when count <= 3")
            self.assertFalse(os.path.exists(dumps_marker), "Dumps marker must not trigger for fresh dumps")
            self.assertFalse(os.path.exists(integrity_marker), "Integrity marker must not trigger for valid tarball")
            self.assertFalse(os.path.exists(freshness_marker), "Freshness marker must not trigger for fresh tarball")

            # 2. FIFO Violation: Add a 4th backup to trading-data (exceeds FIFO limit of 3)
            date_marker = os.path.join(state_dir, "hygiene-last-run-date")
            if os.path.exists(date_marker):
                os.remove(date_marker)
            fourth_backup = os.path.join(trading_data_dir, "trading-state-extra.tar.gz")
            with tarfile.open(fourth_backup, "w:gz") as tar:
                tar.add(dummy_src, arcname="dummy.txt")

            res = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertTrue(os.path.exists(fifo_marker), "FIFO marker must be created when count > 3")

            # 3. Operational Dump TTL Violation: Add a profile switch dump > 30 days old
            if os.path.exists(date_marker):
                os.remove(date_marker)
            old_time = 1000000000
            stale_profile = os.path.join(backups_dir, "trading_profile_backup_old.txt")
            with open(stale_profile, "w") as f:
                f.write("live")
            os.utime(stale_profile, (old_time, old_time))

            res = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertTrue(os.path.exists(dumps_marker), "Dumps marker must trigger for operational dumps > 30 days")

            # 4. Integrity Violation: Corrupt the latest archive (write garbage)
            if os.path.exists(date_marker):
                os.remove(date_marker)
            corrupt_backup = os.path.join(trading_data_dir, "trading-state-latest-corrupt.tar.gz")
            with open(corrupt_backup, "wb") as f:
                f.write(b"this is corrupt not gzip")

            res = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertTrue(os.path.exists(integrity_marker), "Integrity marker must trigger for corrupt tarball")

            # Verify alert text in log
            alerts_log = os.path.join(logs_dir, "health-alerts.log")
            with open(alerts_log, "r") as f:
                content = f.read()
            self.assertIn("FIFO backup retention limit exceeded", content)
            self.assertIn("Latest trading data backup is corrupted", content)
            self.assertIn("Stale operational backup dumps found", content)

        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_watchdog_source_hygiene_ignores_runtime_state_backups(self):
        """Verify ops-watchdog ignores runtime trader_state_*.json.bak in data/ but flags source tree cruft."""
        import tempfile
        import shutil

        td = tempfile.mkdtemp(prefix="watchdog_cruft_test_")
        try:
            logs_dir = os.path.join(td, "logs")
            state_dir = os.path.join(logs_dir, "health-state")
            src_dir = os.path.join(td, "tradingbots")
            os.makedirs(state_dir, exist_ok=True)
            os.makedirs(os.path.join(src_dir, "data", "afrm"), exist_ok=True)
            os.makedirs(os.path.join(src_dir, ".git"), exist_ok=True)
            os.makedirs(os.path.join(src_dir, ".venv"), exist_ok=True)

            # Legitimate runtime state backups and ignored trees
            with open(os.path.join(src_dir, "data", "afrm", "trader_state_afrm.json.bak"), "w") as f:
                f.write('{"status": "ok"}')
            with open(os.path.join(src_dir, ".git", "hook.bak"), "w") as f:
                f.write("git hook backup")
            with open(os.path.join(src_dir, ".venv", "pip.bak"), "w") as f:
                f.write("venv backup")

            env = os.environ.copy()
            env["OPS_WATCHDOG_LOG_DIR"] = logs_dir
            env["HYGIENE_DIRS"] = src_dir
            env["OPS_WATCHDOG_DRY_RUN"] = "1"
            backups_dir = os.path.join(td, "backups")
            os.makedirs(backups_dir, exist_ok=True)
            env["BACKUP_DIR"] = backups_dir

            cruft_marker = os.path.join(state_dir, "hygiene-cruft")

            # 1. Run watchdog: state backups in data/ should NOT trigger hygiene-cruft
            res = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertFalse(os.path.exists(cruft_marker), "hygiene-cruft must not trigger for state backups in data/")

            # 2. Add real cruft in source tree: should trigger hygiene-cruft
            date_marker = os.path.join(state_dir, "hygiene-last-run-date")
            if os.path.exists(date_marker):
                os.remove(date_marker)
            stray_bak = os.path.join(src_dir, "bot.py.bak")
            with open(stray_bak, "w") as f:
                f.write("stray edit")

            res = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertTrue(os.path.exists(cruft_marker), "hygiene-cruft must trigger for stray .bak in source tree")

            # 3. Clean up the stray cruft: should recover and clear marker
            if os.path.exists(date_marker):
                os.remove(date_marker)
            os.remove(stray_bak)

            res = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertFalse(os.path.exists(cruft_marker), "hygiene-cruft marker must be cleared on recovery")

        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_backup_trading_data_script_verification_and_gated_pruning(self):
        """Verify backup-trading-data.sh creates verified archives, enforces FIFO, and gates pruning."""
        import tempfile
        import shutil
        import tarfile

        td = tempfile.mkdtemp(prefix="backup_script_test_")
        try:
            fake_home = os.path.join(td, "home")
            backup_dir = os.path.join(td, "backups")
            data_dir = os.path.join(fake_home, "tradingbots", "data")
            config_dir = os.path.join(fake_home, "tradingbot-config")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(config_dir, exist_ok=True)

            with open(os.path.join(data_dir, "state.json"), "w") as f:
                f.write('{"status": "ok"}')
            with open(os.path.join(config_dir, "bots.json"), "w") as f:
                f.write('{"bots": []}')

            env = os.environ.copy()
            env["HOME"] = fake_home
            env["BACKUP_DIR"] = backup_dir

            # 1. Run backup script
            res = subprocess.run(["bash", self.backup_data_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Backup script failed: {res.stderr}")
            self.assertIn("Backup created and verified:", res.stdout)

            # Check created file
            backups = [f for f in os.listdir(backup_dir) if f.startswith("trading-state-") and f.endswith(".tar.gz")]
            self.assertEqual(len(backups), 1)

            # Verify contents of archive
            archive_path = os.path.join(backup_dir, backups[0])
            with tarfile.open(archive_path, "r:gz") as tar:
                names = tar.getnames()
                self.assertIn("tradingbots/data", names)
                self.assertIn("tradingbot-config", names)

            # 2. Run 3 more times to verify FIFO (keep max 3)
            for _ in range(3):
                import time
                time.sleep(1.05)  # Ensure unique second timestamp
                res = subprocess.run(["bash", self.backup_data_script], env=env, capture_output=True, text=True)
                self.assertEqual(res.returncode, 0)

            backups = [f for f in os.listdir(backup_dir) if f.startswith("trading-state-") and f.endswith(".tar.gz")]
            self.assertEqual(len(backups), 3, "FIFO must prune oldest backups and keep strictly 3")

            # 3. Verify failure behavior: empty directory should exit 1 and not create corrupt archive
            empty_home = os.path.join(td, "empty_home")
            os.makedirs(empty_home, exist_ok=True)
            env["HOME"] = empty_home
            res = subprocess.run(["bash", self.backup_data_script], env=env, capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0, "Script must fail when no data exists to back up")

            # 4. Verify operational dump pruning in parent backup directory (>30 days)
            env["HOME"] = fake_home
            parent_dir = os.path.dirname(backup_dir)
            old_time = 1000000000
            stale_dump = os.path.join(parent_dir, "trading_profile_backup_old.txt")
            fresh_dump = os.path.join(parent_dir, "trading_profile_backup_fresh.txt")
            with open(stale_dump, "w") as f:
                f.write("paper")
            with open(fresh_dump, "w") as f:
                f.write("paper")
            os.utime(stale_dump, (old_time, old_time))

            res = subprocess.run(["bash", self.backup_data_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertFalse(os.path.exists(stale_dump), "Stale operational dumps (>30 days) must be pruned")
            self.assertTrue(os.path.exists(fresh_dump), "Fresh operational dumps must be retained")

        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_ops_watchdog_weekend_tolerance_uses_eastern_timezone(self):
        """Verify ops-watchdog evaluates day-of-week in America/New_York for weekend tolerance."""
        with open(self.watchdog_script, "r") as f:
            content = f.read()

        # The global dow calculation for weekend tolerance must evaluate in America/New_York
        self.assertIn('dow=$(TZ="America/New_York" date +%u 2>/dev/null || date +%u)', content,
                      "Weekend tolerance DOW calculation must use America/New_York timezone to prevent false alerts on Monday evening (Tuesday UTC)")

    def test_ops_watchdog_detects_tick_harvest_stall(self):
        """A hung reqHistoricalTicks must page within one watchdog cycle,
        not at systemd's 43200s TimeoutStartSec. The harvester streams to a
        flushed-per-chunk .partial, so a frozen .partial mtime while
        tick-harvest.service is active is the stall signal."""
        with open(self.watchdog_script, "r") as f:
            content = f.read()

        self.assertIn('TICK_HARVEST_STALL_MIN="${TICK_HARVEST_STALL_MIN:-10}"', content)
        self.assertIn('TICKS_DIR="${TICKS_DIR:-$HOME/tradingbots/data/ticks}"', content)
        self.assertIn("systemctl is-active --quiet tick-harvest.service", content)
        self.assertIn('"$TICKS_DIR"/*/*.csv.partial', content)
        self.assertIn('report 1 "tick-harvest-stall:$partial_name" high', content)
        # Recovery: standing faults clear when the service stops or the
        # .partial is renamed away on completion.
        self.assertIn('report 0 "tick-harvest-stall:$partial_name" high', content)

    def test_ops_watchdog_alerts_on_skipped_source_checks(self):
        """Silently skipped source-present checks (exit 0) must page via the
        watchdog: extreme_trade_sizing stayed skipped for weeks on
        capital<=0 while every run reported success."""
        with open(self.watchdog_script, "r") as f:
            content = f.read()

        self.assertIn('"extreme_trade_sizing", "failed_trade_unreplayed", "state_drift"', content)
        self.assertIn('print("SKIPPED\\t"', content)
        self.assertIn('report 1 audit-checks-skipped high', content)
        self.assertIn('report 0 audit-checks-skipped high', content)

    def test_health_check_2fa_limit_stops_after_ten_unapproved_attempts(self):
        """health-check.sh stops ib-gateway-live after 10 consecutive unapproved 2FA prompts."""
        import shlex
        import tempfile

        with open(self.health_script, "r") as f:
            content = f.read()

        self.assertIn("LIVE_GATEWAY_2FA_MAX_ATTEMPTS", content)
        # Must run outside is_live_trading_window so Sunday cold-restart retries are capped.
        self.assertGreater(
            content.index("check_live_gateway_2fa_limit ib-gateway-live"),
            content.index("skipping live gateway checks"),
        )

        def extract(name):
            start = content.index(f"{name}() {{")
            end = content.index("\n}", start) + 2
            return content[start:end]

        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "health-state")
            os.makedirs(state_dir)
            calls_file = os.path.join(td, "notify-calls.txt")
            stop_calls = os.path.join(td, "stop-calls.txt")
            mock_logs = os.path.join(td, "docker-logs.txt")
            fake_manage = os.path.join(td, "manage-gateways.sh")
            with open(fake_manage, "w") as f:
                f.write(
                    f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {shlex.quote(stop_calls)}\n"
                )
            os.chmod(fake_manage, 0o755)

            script = f"""
            set -uo pipefail
            STATE_DIR={shlex.quote(state_dir)}
            ALERT_FILE={shlex.quote(os.path.join(td, "health-alerts.log"))}
            LOG_FILE={shlex.quote(os.path.join(td, "health-check.log"))}
            MANAGE_GATEWAYS={shlex.quote(fake_manage)}
            LIVE_GATEWAY_2FA_MAX_ATTEMPTS=10
            ALERTS=0
            now() {{ printf 'test-time\\n'; }}
            log() {{ printf '%s\\n' "$*" >> "$LOG_FILE"; }}
            date() {{ printf '%s\\n' 100; }}
            email_alert() {{ printf '%s|%s|%s\\n' "$1" "$3" "$4" >> {shlex.quote(calls_file)}; }}
            docker() {{
                case "$1" in
                    ps) printf 'ib-gateway-live\\n' ;;
                    inspect) printf '2026-12-20T13:00:00Z\\n' ;;
                    logs) cat {shlex.quote(mock_logs)} ;;
                esac
            }}
            {extract("report")}
            {extract("live_gateway_unapproved_2fa_attempts")}
            {extract("check_live_gateway_2fa_limit")}
            check_live_gateway_2fa_limit ib-gateway-live
            """

            def run_case(log_lines, dry_run="0"):
                with open(mock_logs, "w") as f:
                    f.write("\n".join(log_lines) + "\n")
                env = os.environ.copy()
                env["HEALTH_CHECK_DRY_RUN"] = dry_run
                res = subprocess.run(
                    ["bash", "-c", script], env=env, capture_output=True, text=True
                )
                self.assertEqual(res.returncode, 0, res.stderr)

            # Case 1: 10 old prompts BEFORE Login has completed, then 9 new -> count=9 (<10), no stop.
            run_case(
                ["2026-12-19 08:00:00 IBC: Second Factor Authentication initiated"] * 10
                + ["2026-12-19 09:00:00 IBC: Login has completed"]
                + ["2026-12-20 08:00:00 IBC: Second Factor Authentication initiated"] * 9
            )
            self.assertFalse(os.path.exists(stop_calls))
            self.assertFalse(os.path.exists(calls_file))

            # Case 2: Dry-run at 10 consecutive prompts -> alerts, does NOT stop container.
            run_case(
                ["2026-12-20 08:00:00 IBC: Second Factor Authentication initiated"] * 10,
                dry_run="1",
            )
            self.assertFalse(os.path.exists(stop_calls))
            self.assertTrue(os.path.exists(calls_file))
            os.remove(calls_file)
            os.remove(os.path.join(state_dir, "ib-gateway-live-2fa-limit"))

            # Case 3: Live run at 10 consecutive prompts -> stops container and alerts.
            run_case(
                ["2026-12-20 08:00:00 IBC: Second Factor Authentication initiated"] * 10,
                dry_run="0",
            )
            with open(stop_calls) as f:
                self.assertEqual(f.read().strip(), "stop-live")
            with open(calls_file) as f:
                self.assertIn("stopped after 10 unapproved 2FA attempts", f.read())

            # Case 4: Subsequent login completion clears the marker.
            run_case(
                ["2026-12-20 08:00:00 IBC: Second Factor Authentication initiated"] * 10
                + ["2026-12-20 10:15:00 IBC: Login has completed"]
            )
            self.assertFalse(
                os.path.exists(os.path.join(state_dir, "ib-gateway-live-2fa-limit"))
            )


class TestWatchdogAuditVerdict(unittest.TestCase):
    """#155 AUD-014: silent audit verdicts must page within one watchdog cycle."""

    def setUp(self):
        self.repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        self.watchdog_script = os.path.join(self.repo_root, "scripts", "ops-watchdog.sh")

    @staticmethod
    def _write_run(reports_dir, name, created_at, status="success",
                   dispatch=None, errors=None, reasons=None):
        import json
        payload = {
            "run_id": name,
            "created_at": created_at,
            "status": status,
            "dispatch": dispatch if dispatch is not None else {"errors": []},
            "errors": errors or [],
            "inconclusive_reasons": reasons or [],
        }
        with open(os.path.join(reports_dir, f"2026-11-18_ALL_{name}.json"), "w") as f:
            json.dump(payload, f)

    def _run_watchdog(self, tmp, reports_dir):
        import shutil
        logs_dir = os.path.join(tmp, "logs")
        state_dir = os.path.join(logs_dir, "health-state")
        os.makedirs(state_dir, exist_ok=True)
        env = os.environ.copy()
        env.update({
            "OPS_WATCHDOG_LOG_DIR": logs_dir,
            "AUDITOR_REPORTS_DIR": reports_dir,
            "OPS_WATCHDOG_DRY_RUN": "1",
            "PYTHON_BIN": "python3",
        })
        res = subprocess.run(["bash", self.watchdog_script], env=env,
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        return state_dir, os.path.join(logs_dir, "health-alerts.log"), shutil

    def test_two_inconclusive_runs_page(self):
        import tempfile
        import shutil

        td = tempfile.mkdtemp(prefix="watchdog_audit_inc_")
        try:
            reports = os.path.join(td, "reports")
            os.makedirs(reports, exist_ok=True)
            reasons = ["Firestore init failed", "required source empty"]
            self._write_run(reports, "r1", "2026-11-17T00:00:00", status="inconclusive",
                            reasons=reasons)
            self._write_run(reports, "r2", "2026-11-18T00:00:00", status="inconclusive",
                            reasons=reasons)
            state_dir, alert_log, _ = self._run_watchdog(td, reports)

            self.assertTrue(os.path.exists(os.path.join(state_dir, "audit-inconclusive")))
            with open(alert_log) as f:
                content = f.read()
            self.assertIn("Two consecutive inconclusive audit runs", content)
            self.assertIn("Firestore init failed", content)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_single_inconclusive_run_does_not_page(self):
        import tempfile
        import shutil

        td = tempfile.mkdtemp(prefix="watchdog_audit_single_")
        try:
            reports = os.path.join(td, "reports")
            os.makedirs(reports, exist_ok=True)
            self._write_run(reports, "r1", "2026-11-17T00:00:00", status="inconclusive",
                            reasons=["one-off source blip"])
            self._write_run(reports, "r2", "2026-11-18T00:00:00")
            state_dir, _, _ = self._run_watchdog(td, reports)
            self.assertFalse(os.path.exists(os.path.join(state_dir, "audit-inconclusive")))
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_dispatch_error_pages(self):
        import tempfile
        import shutil

        td = tempfile.mkdtemp(prefix="watchdog_audit_dispatch_")
        try:
            reports = os.path.join(td, "reports")
            os.makedirs(reports, exist_ok=True)
            self._write_run(reports, "r1", "2026-11-17T00:00:00")
            self._write_run(reports, "r2", "2026-11-18T00:00:00",
                            dispatch={"errors": ["critical_alert: SMTP 535 auth failure"]})
            state_dir, alert_log, _ = self._run_watchdog(td, reports)

            self.assertTrue(os.path.exists(os.path.join(state_dir, "audit-dispatch-error")))
            with open(alert_log) as f:
                content = f.read()
            self.assertIn("Audit alert dispatch failed", content)
            self.assertIn("SMTP 535 auth failure", content)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_persistent_portfolio_ipc_lock_not_cleaned_or_paged(self):
        """#562: empty flock IPC lock tradingbot_portfolio_state.json.lock must be ignored."""
        import tempfile
        import shutil
        import time as time_mod

        td = tempfile.mkdtemp(prefix="watchdog_ipc_lock_")
        try:
            logs_dir = os.path.join(td, "logs")
            lock_dir = os.path.join(td, "locks")
            reports_dir = os.path.join(td, "reports")
            os.makedirs(os.path.join(logs_dir, "health-state"), exist_ok=True)
            os.makedirs(lock_dir, exist_ok=True)
            os.makedirs(reports_dir, exist_ok=True)

            ipc_lock = os.path.join(lock_dir, "tradingbot_portfolio_state.json.lock")
            job_lock = os.path.join(lock_dir, "trade_log_auditor.lock")
            open(ipc_lock, "w").close()
            open(job_lock, "w").close()
            old_ts = time_mod.time() - 7200  # 2h old
            os.utime(ipc_lock, (old_ts, old_ts))
            os.utime(job_lock, (old_ts, old_ts))

            env = os.environ.copy()
            env.update({
                "OPS_WATCHDOG_LOG_DIR": logs_dir,
                "LOCK_SCAN_DIR": lock_dir,
                "AUDITOR_REPORTS_DIR": reports_dir,
                "OPS_WATCHDOG_DRY_RUN": "1",
                "PYTHON_BIN": "python3",
            })
            res = subprocess.run(["bash", self.watchdog_script], env=env,
                                 capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            # Persistent IPC lock is preserved and unflagged
            self.assertTrue(os.path.exists(ipc_lock))
            self.assertFalse(os.path.exists(os.path.join(
                logs_dir, "health-state", "stale-lock:tradingbot_portfolio_state.json.lock"
            )))
            # One-shot job lock without PID is still flagged/handled
            self.assertTrue(os.path.exists(os.path.join(
                logs_dir, "health-state", "stale-lock:trade_log_auditor.lock"
            )))
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_learning_flock_locks_not_cleaned_or_paged(self):
        """bots#702: learning_analysis.lock / async_backtests.lock are flock
        pidfiles whose scripts intentionally do not unlink on exit, so a
        >60m-old file with a dead PID is the residue of a successful run. It
        must be preserved and never paged as a stale lock (2026-12-12 incident:
        nightly run exited 0 in 5s, watchdog still paged critical at +73m).
        """
        import tempfile
        import shutil
        import time as time_mod

        td = tempfile.mkdtemp(prefix="watchdog_learning_lock_")
        try:
            logs_dir = os.path.join(td, "logs")
            lock_dir = os.path.join(td, "locks")
            reports_dir = os.path.join(td, "reports")
            os.makedirs(os.path.join(logs_dir, "health-state"), exist_ok=True)
            os.makedirs(lock_dir, exist_ok=True)
            os.makedirs(reports_dir, exist_ok=True)

            learning_locks = []
            for name in ("learning_analysis.lock", "async_backtests.lock"):
                path = os.path.join(lock_dir, name)
                with open(path, "w") as f:
                    # Dead PID + start timestamp, exactly as a finished run leaves it
                    f.write("999999\n2026-12-12T04:03:22+00:00\n")
                learning_locks.append(path)
            job_lock = os.path.join(lock_dir, "trade_log_auditor.lock")
            open(job_lock, "w").close()
            old_ts = time_mod.time() - 7200  # 2h old, past LOCK_MAX_AGE_MIN=60
            for path in learning_locks + [job_lock]:
                os.utime(path, (old_ts, old_ts))

            env = os.environ.copy()
            env.update({
                "OPS_WATCHDOG_LOG_DIR": logs_dir,
                "LOCK_SCAN_DIR": lock_dir,
                "AUDITOR_REPORTS_DIR": reports_dir,
                "OPS_WATCHDOG_DRY_RUN": "1",
                "PYTHON_BIN": "python3",
            })
            res = subprocess.run(["bash", self.watchdog_script], env=env,
                                 capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            # Learning flock locks are preserved and unflagged
            for path in learning_locks:
                self.assertTrue(os.path.exists(path), path)
                self.assertFalse(os.path.exists(os.path.join(
                    logs_dir, "health-state",
                    "stale-lock:" + os.path.basename(path),
                )))
            # One-shot job lock without PID is still flagged/handled
            self.assertTrue(os.path.exists(os.path.join(
                logs_dir, "health-state", "stale-lock:trade_log_auditor.lock"
            )))
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_sentinel_timer_deploy_check_requires_environment_file_format(self):
        """A bare token silently 401s; gate timer enablement on KEY=VALUE."""
        workflow = os.path.join(
            self.repo_root, ".github", "workflows", "deploy-services.yml"
        )
        with open(workflow, "r") as f:
            content = f.read()
        self.assertIn(
            "sudo grep -Eq '^SENTINEL_AUDIT_TOKEN=.+$' /home/i030983/.sentinel_audit",
            content,
        )
        self.assertIn("sudo systemctl enable --now sentinel-audit.timer", content)

    def test_learning_analysis_reads_optional_gemini_key_from_vm_env_file(self):
        """Macro synthesis is opt-in via a VM-provisioned key file, never Git.

        The leading '-' keeps the nightly job running (with blank
        macro_context) when the key file has not been provisioned yet.
        """
        unit = os.path.join(self.repo_root, "learning-analysis.service")
        with open(unit, "r") as f:
            content = f.read()
        self.assertIn("EnvironmentFile=-/home/i030983/.gemini_api_key", content)
        # The key value itself must never be an inline Environment= in Git.
        self.assertNotIn('Environment="GEMINI_API_KEY=', content)
        self.assertNotIn("Environment=GEMINI_API_KEY=", content)

        workflow = os.path.join(
            self.repo_root, ".github", "workflows", "deploy-services.yml"
        )
        with open(workflow, "r") as f:
            content = f.read()
        self.assertIn(
            "sudo grep -Eq '^GEMINI_API_KEY=.+$' /home/i030983/.gemini_api_key",
            content,
        )

    def test_watchdog_medium_alerts_write_issue_json_without_individual_emails(self):
        """Medium VM ops issues persist *.issue.json for the daily digest and skip notify_alert.py."""
        import json
        import shutil
        import tempfile

        td = tempfile.mkdtemp(prefix="watchdog_medium_digest_")
        try:
            logs_dir = os.path.join(td, "logs")
            state_dir = os.path.join(logs_dir, "health-state")
            src_dir = os.path.join(td, "tradingbots")
            reports_dir = os.path.join(td, "reports")
            os.makedirs(state_dir, exist_ok=True)
            os.makedirs(src_dir, exist_ok=True)
            os.makedirs(reports_dir, exist_ok=True)

            cruft = os.path.join(src_dir, "stray.bak")
            with open(cruft, "w") as f:
                f.write("old")

            notify_calls = os.path.join(td, "notify_calls.log")
            fake_notify = os.path.join(td, "fake_notify.py")
            with open(fake_notify, "w") as f:
                f.write(
                    "import sys\n"
                    f"with open({notify_calls!r}, 'a') as fh:\n"
                    "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
                )

            env = os.environ.copy()
            env.update({
                "OPS_WATCHDOG_LOG_DIR": logs_dir,
                "HYGIENE_DIRS": src_dir,
                "AUDITOR_REPORTS_DIR": reports_dir,
                "NOTIFY_CLI": fake_notify,
                "PYTHON_BIN": "python3",
                "SNAPSHOT_CLI": os.path.join(td, "missing_snapshot.py"),
            })
            res = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)

            issue_path = os.path.join(state_dir, "hygiene-cruft.issue.json")
            self.assertTrue(os.path.exists(issue_path))
            payload = json.loads(open(issue_path).read())
            self.assertEqual(payload["key"], "hygiene-cruft")
            self.assertEqual(payload["priority"], "medium")
            self.assertEqual(payload["source"], "vm-ops")
            self.assertFalse(os.path.exists(notify_calls), "medium fault must not invoke notify_alert.py")

            # Clear the cruft WITHOUT resetting hygiene-last-run-date: open hygiene issue
            # must trigger a re-check and clear both marker and *.issue.json promptly.
            os.remove(cruft)
            res2 = subprocess.run(["bash", self.watchdog_script], env=env, capture_output=True, text=True)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertFalse(os.path.exists(issue_path))
            self.assertFalse(os.path.exists(os.path.join(state_dir, "hygiene-cruft")))
            self.assertFalse(os.path.exists(notify_calls), "medium recovery must not invoke notify_alert.py")
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
