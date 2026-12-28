"""Isolated unit tests for container_update_report.py and host_maintenance.py."""

from __future__ import annotations

import datetime as dt
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import container_update_report as cur  # noqa: E402
import host_maintenance as hm  # noqa: E402
from toolkit.notify import WebhookNotifier  # noqa: E402


class ContainerUpdateReportTests(unittest.TestCase):
    def test_tag_parsing_and_classification(self) -> None:
        # Maps to Ref test_maintenance.py::test_parse_rejects_beta_nightly_rc_unpinned_and_digest
        for bad in (
            "latest",
            "stable",
            "5.2.1RC1-ls389",
            "5.2.1-unstable",
            "nightly-20261224",
            "develop",
            "v1.0.0-beta1",
            "1.2.3-beta1",
            "v1.0.0-alpha2",
            "pr-5920",
            "amd64-5.2.0-ls288",
            "1.2.3-arm64",
            "arm64v8-5.2.0-ls288",
            "version-5.2.0",
            "sha256:a68a939c",
            "repo@sha256:a68a939c",
        ):
            self.assertIsNone(cur.parse_stable_tag(bad), f"Must reject {bad!r}")
        self.assertEqual(cur.classify_tag_upgrade("1.2.3", "1.2.4"), "patch")
        self.assertEqual(cur.classify_tag_upgrade("1.2.3-ls10", "1.2.3-ls11"), "rebuild")
        self.assertEqual(cur.classify_tag_upgrade("1.2.3", "1.3.0"), "minor")
        self.assertEqual(cur.classify_tag_upgrade("1.2.3", "2.0.0"), "major")
        self.assertEqual(cur.classify_tag_upgrade("1.2.4", "1.2.3"), "downgrade")
        self.assertEqual(cur.classify_tag_upgrade("12.4ubu2604-ls65", "12.4ubu2404-ls66"), "invalid")

    def test_select_best_candidate(self) -> None:
        cand, kind = cur.select_best_candidate("1.2.0", ["1.2.0", "1.2.2", "1.2.5-beta1", "latest"])
        self.assertEqual((cand, kind), ("1.2.2", "patch"))
        cand2, kind2 = cur.select_best_candidate(
            "5.2.0-ls288",
            ["5.2.1-unstable", "unstable-5.2.1RC1-ls389", "5.2.0-ls289", "latest"],
        )
        self.assertEqual((cand2, kind2), ("5.2.0-ls289", "rebuild"))

    def test_maintenance_window_timezone_dst_and_cutoff(self) -> None:
        # Maps to Ref test_maintenance.py::test_maintenance_window_europe_berlin
        win = {"weekday": 6, "start_hour": 4, "start_minute": 0, "cutoff_hour": 6, "cutoff_minute": 0, "timezone": "Europe/Berlin"}
        hm_cfg = {"timezone": "Europe/Berlin", "window": win}
        # Winter (CET = UTC+1): 04:10Z -> 05:10 CET (inside), 05:00Z -> 06:00 CET (exact cutoff, outside)
        for fn, arg in ((cur.in_maintenance_window, win), (hm.in_window, hm_cfg)):
            self.assertTrue(fn(dt.datetime(2026, 12, 27, 4, 10, tzinfo=dt.timezone.utc), arg)[0])
            self.assertFalse(fn(dt.datetime(2026, 12, 27, 5, 0, tzinfo=dt.timezone.utc), arg)[0])
            self.assertFalse(fn(dt.datetime(2026, 12, 27, 5, 15, tzinfo=dt.timezone.utc), arg)[0])
            self.assertFalse(fn(dt.datetime(2026, 12, 28, 4, 10, tzinfo=dt.timezone.utc), arg)[0])
            # Summer DST (CEST = UTC+2): 02:30Z -> 04:30 CEST (inside), 01:59Z -> 03:59 CEST (before), 04:00Z -> 06:00 CEST (cutoff)
            self.assertTrue(fn(dt.datetime(2026, 6, 28, 2, 30, tzinfo=dt.timezone.utc), arg)[0])
            self.assertFalse(fn(dt.datetime(2026, 6, 28, 1, 59, tzinfo=dt.timezone.utc), arg)[0])
            self.assertFalse(fn(dt.datetime(2026, 6, 28, 4, 0, tzinfo=dt.timezone.utc), arg)[0])

    def test_preflight_passes_when_idle_and_fails_closed_on_api_error(self) -> None:
        # Maps to Ref test_maintenance.py::test_preflight_fail_closed_on_api_error_mount_low_ram_low_disk
        # (Note: read-only container_update_report checks Jellyfin; SAB/Radarr/Sonarr checks live in host_maintenance & update_stack.)
        jf_secret = "SYNTH_JF_PREFLIGHT_KEY_7788"
        cfg = {
            "preflight": {
                "min_mem_available_mib": 1024,
                "min_root_free_gib": 10,
                "min_boot_free_mib": 256,
                "require_jellyfin_idle": True,
                "jellyfin_url": "http://127.0.0.1:8096",
            }
        }
        ok_res = cur.run_preflight(
            {"JELLYFIN_API_KEY": jf_secret},
            cfg,
            get_json=lambda _u, _h, _t: [],
            mount_check=lambda: (True, []),
            mem_available_mib=lambda: 4096,
            free_bytes_fn=lambda _p: 50 * 1024**3,
            list_procs=lambda: ["1229 /usr/bin/python3 /usr/share/unattended-upgrades/unattended-upgrade-shutdown --wait-for-signal"],
        )
        self.assertTrue(ok_res.ok, ok_res.reasons)

        def _timeout_api(_u, _h, _t):
            raise TimeoutError(f"timed out with {jf_secret}")

        bad_res = cur.run_preflight(
            {"JELLYFIN_API_KEY": jf_secret},
            cfg,
            get_json=_timeout_api,
            mount_check=lambda: (False, ["canary missing"]),
            mem_available_mib=lambda: 512,
            free_bytes_fn=lambda _p: 100 * 1024**2,
            list_procs=lambda: ["999 /bin/bash backup_configs.sh"],
        )
        self.assertFalse(bad_res.ok)
        joined = " | ".join(bad_res.reasons)
        self.assertGreaterEqual(len(bad_res.reasons), 6)
        self.assertIn("jellyfin API check failed: TimeoutError", joined)
        self.assertIn("mount: canary missing", joined)
        self.assertIn("memory:", joined)
        self.assertIn("disk /:", joined)
        self.assertIn("busy process(es) active", joined)
        self.assertNotIn(jf_secret, joined)

    def test_flock_blocks_concurrent_container_report_and_host_maintenance(self) -> None:
        # Maps to Ref test_maintenance.py::test_flock_blocks_concurrent_maintenance
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            (pdir / "runtime" / "backups").mkdir(parents=True)
            (pdir / "docker-compose.yml").write_text("services:\n  jellyfin:\n    image: lscr.io/linuxserver/jellyfin:1.0.0\n", encoding="utf-8")
            c_pol = pdir / "container-policy.json"
            c_pol.write_text('{"container_auto_updates": false, "services": {}}\n', encoding="utf-8")
            c_lock = pdir / "runtime" / "backups" / ".update-report.lock"
            with open(c_lock, "w", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                rc_cur = cur.main(["--project-dir", str(pdir), "--policy", str(c_pol), "--dry-run"])
            self.assertEqual(rc_cur, 2)

            h_pol = pdir / "host-policy.json"
            h_pol.write_text('{"host_updates_enabled": false, "timezone": "UTC"}\n', encoding="utf-8")
            h_lock = pdir / "host.lock"
            with open(h_lock, "w", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                rc_hm = hm.main(["--policy", str(h_pol), "--lock-file", str(h_lock), "--dry-run"])
            self.assertEqual(rc_hm, 2)

    def test_container_policy_example_has_zero_auto_updates_and_covers_compose(self) -> None:
        # Maps to Ref test_maintenance.py::test_policy_has_zero_auto_updates_and_protects_all_services
        policy_path = REPO_ROOT / "host" / "maintenance" / "container-policy.example.json"
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        self.assertIs(policy.get("container_auto_updates"), False)
        svcs = policy["services"]
        for name, cfg in svcs.items():
            self.assertIn(cfg.get("policy"), ("notify_only", "tools_stopped", "local_build"), f"{name} must not auto-update")
        for name in ("code-server", "recyclarr"):
            self.assertEqual(svcs[name]["policy"], "tools_stopped")
        self.assertEqual(svcs["media-sync"]["policy"], "local_build")

        compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        compose_services: set[str] = set()
        in_services = False
        for line in compose_text.splitlines():
            if re.match(r"^services:\s*$", line):
                in_services = True
                continue
            if in_services and re.match(r"^[A-Za-z0-9_-]+:", line):
                break
            if in_services:
                m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
                if m:
                    compose_services.add(m.group(1))
        self.assertTrue(compose_services)
        missing = sorted(compose_services - set(svcs))
        self.assertEqual(missing, [], f"docker-compose.yml services missing from container-policy.example.json: {missing}")

    def test_weekly_digest_lifecycle_dedup_no_updates_send_failed_and_payload_safety(self) -> None:
        # Maps to Ref test_maintenance.py::test_discord_summary_compact_and_no_secrets,
        # test_digest_combines_multiple_updates_and_deduplicates_within_week,
        # test_digest_no_updates_sends_nothing, test_digest_corrupt_line_and_send_failure_keep_state_safe
        wh_secret = "SYNTH_WH_TOKEN_998877"
        mode = {"status": 204}
        received: list[dict] = []

        class _HookHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                received.append(json.loads(raw.decode("utf-8")))
                self.send_response(mode["status"])
                self.end_headers()

            def log_message(self, *_a) -> None:
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _HookHandler)
        url = f"http://127.0.0.1:{srv.server_address[1]}/api/webhooks/1/{wh_secret}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            notifier = WebhookNotifier(url, notify_format="discord", source="container_update_report", card_style="classic")
            now = dt.datetime(2026, 12, 27, 5, 35, tzinfo=dt.timezone.utc)
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                pending = p / "pending.jsonl"
                state = p / "digest-state.json"

                # 1) Empty pending -> no_updates, zero POSTs, no state file
                pending.write_text("", encoding="utf-8")
                r_none = cur.run_weekly_digest(pending_path=pending, state_path=state, notifier=notifier, now=now, send_digest=True)
                self.assertEqual(r_none["action"], "no_updates")
                self.assertFalse(r_none["sent"])
                self.assertFalse(state.exists())
                self.assertEqual(received, [])

                # 2) Corrupt line + send failure (HTTP 500) -> send_failed, state NOT written
                pending.write_text(
                    "{not-valid-json\n" + json.dumps({"key": "img/c:3|d3", "image": "img/c:3", "status": "update", "digest": "d3"}) + "\n",
                    encoding="utf-8",
                )
                r_dry_bad = cur.run_weekly_digest(pending_path=pending, state_path=state, notifier=notifier, now=now, send_digest=False)
                self.assertEqual(r_dry_bad["bad_lines"], 1)
                self.assertTrue(any("malformed JSONL" in ln for ln in r_dry_bad["lines"]))
                mode["status"] = 500
                r_fail = cur.run_weekly_digest(pending_path=pending, state_path=state, notifier=notifier, now=now, send_digest=True)
                self.assertEqual(r_fail["action"], "send_failed")
                self.assertFalse(r_fail["sent"])
                self.assertFalse(state.exists())

                # 3) Multi-entry merge + duplicate key + excluded local token -> sent (0600), payload safe, repeat suppressed
                received.clear()
                mode["status"] = 204
                pending.write_text(
                    "\n".join([
                        json.dumps({"key": "img/a:1|d1", "image": "img/a:1", "status": "update", "digest": "d1"}),
                        json.dumps({"key": "img/a:1|d1", "image": "img/a:1", "status": "update", "digest": "d1"}),
                        json.dumps({"key": "img/b:2|d2", "image": "img/b:2", "status": "new", "digest": "d2"}),
                        json.dumps({"key": "media-sync:11.1.0|d3", "image": "media-sync:11.1.0", "status": "update", "digest": "d3"}),
                    ]) + "\n",
                    encoding="utf-8",
                )
                r1 = cur.run_weekly_digest(
                    pending_path=pending,
                    state_path=state,
                    notifier=notifier,
                    excluded_tokens=("media-sync", "code-server", "recyclarr"),
                    now=now,
                    send_digest=True,
                )
                self.assertEqual(r1["action"], "sent")
                self.assertTrue(r1["sent"])
                self.assertEqual(r1["pending_count"], 2)
                self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0]["allowed_mentions"], {"parse": []})
                payload_text = json.dumps(received[0])
                fields = received[0]["embeds"][0]["fields"]
                self.assertIn({"name": "- img/a", "value": "1 (update)", "inline": False}, fields)
                self.assertIn({"name": "- img/b", "value": "2 (new)", "inline": False}, fields)
                self.assertNotIn("media-sync", payload_text)
                self.assertNotIn(wh_secret, payload_text)
                self.assertNotIn("API_KEY", payload_text)

                r2 = cur.run_weekly_digest(
                    pending_path=pending,
                    state_path=state,
                    notifier=notifier,
                    excluded_tokens=("media-sync", "code-server", "recyclarr"),
                    now=now,
                    send_digest=True,
                )
                self.assertEqual(r2["action"], "suppressed")
                self.assertFalse(r2["sent"])
                self.assertEqual(len(received), 1)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)

    def test_extract_compose_image_with_var_default(self) -> None:
        text = """services:
  jellyfin:
    image: ${JELLYFIN_IMAGE:-lscr.io/linuxserver/jellyfin:1.0.0}
"""
        self.assertEqual(cur.extract_compose_image(text, "jellyfin"), "lscr.io/linuxserver/jellyfin:1.0.0")
        self.assertEqual(
            cur.extract_compose_image(text, "jellyfin", {"JELLYFIN_IMAGE": "example.invalid/jf:2.0.0"}),
            "example.invalid/jf:2.0.0",
        )

    def test_preflight_fail_closed_when_busy_or_low_mem(self) -> None:
        cfg = {
            "preflight": {
                "min_mem_available_mib": 1024,
                "min_root_free_gib": 10,
                "min_boot_free_mib": 256,
                "require_jellyfin_idle": True,
                "jellyfin_url": "http://127.0.0.1:8096",
            }
        }
        res = cur.run_preflight(
            {"JELLYFIN_API_KEY": ""},
            cfg,
            mount_check=lambda: (False, ["canary missing"]),
            mem_available_mib=lambda: 512,
            free_bytes_fn=lambda _p: 1 * 1024**3,
            list_procs=lambda: ["123 /bin/bash backup_configs.sh"],
        )
        self.assertFalse(res.ok)
        self.assertGreaterEqual(len(res.reasons), 4)

    def test_weekly_digest_dry_run_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            pending = t / "pending.jsonl"
            state = t / "state.json"
            pending.write_text(
                '{"key":"img:1.0|sha256:aaa","image":"img:1.0","status":"update"}\nnot-json\n',
                encoding="utf-8",
            )
            notifier = WebhookNotifier("")  # disabled
            out = cur.run_weekly_digest(
                pending_path=pending,
                state_path=state,
                notifier=notifier,
                now=dt.datetime(2026, 12, 27, 5, 0, tzinfo=dt.timezone.utc),
                send_digest=True,
            )
            self.assertEqual(out["action"], "dry_run")
            self.assertFalse(out["sent"])
            self.assertEqual(out["bad_lines"], 1)


class HostMaintenanceTests(unittest.TestCase):
    def test_empty_trusted_origins_fails_closed(self) -> None:
        sim = "Inst curl [8.5] (8.6 Example:stable)\n1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        rep = hm.parse_apt_simulation(sim, [], "^$")
        self.assertFalse(rep.ok)
        self.assertIn("empty", rep.reasons[0].lower())

    def test_plan_skips_untrusted_only_when_safe(self) -> None:
        full = (
            "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
            "Inst thirdparty [1.0] (1.1 External:repo [amd64])\n"
            "2 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        )
        targeted = (
            "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
            "1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        )

        def fake_sim(cmd: list[str]) -> str:
            return targeted if "install" in cmd else full

        policy = {
            "apt": {
                "trusted_origin_substrings": ["Official:stable"],
                "allowed_new_package_regex": "^$",
                "allow_removals": False,
            }
        }
        ok, cmd, rep, skipped = hm.plan_safe_apt_upgrade(policy, run_sim=fake_sim)
        self.assertTrue(ok)
        self.assertIsNotNone(cmd)
        self.assertEqual(skipped, ["thirdparty"])
        self.assertEqual(rep.trusted_packages, ["openssl"])

    def test_reboot_guard_requires_both_policy_and_flag(self) -> None:
        # Maps to Ref test_maintenance.py::test_reboot_guard_prevents_loops_and_outside_window
        common = dict(
            reboot_required=True,
            inside_window=True,
            postboot_pending_exists=False,
            state={},
            now_week="2026-W52",
            max_per_week=1,
            bootable_kernels=2,
            min_kernels=2,
        )
        self.assertFalse(hm.should_reboot_now(reboot_enabled=False, allow_reboot_flag=True, **common)[0])
        self.assertFalse(hm.should_reboot_now(reboot_enabled=True, allow_reboot_flag=False, **common)[0])
        self.assertFalse(hm.should_reboot_now(reboot_enabled=True, allow_reboot_flag=True, **{**common, "reboot_required": False})[0])
        self.assertFalse(hm.should_reboot_now(reboot_enabled=True, allow_reboot_flag=True, **{**common, "inside_window": False})[0])
        self.assertFalse(hm.should_reboot_now(reboot_enabled=True, allow_reboot_flag=True, **{**common, "postboot_pending_exists": True})[0])
        self.assertFalse(hm.should_reboot_now(reboot_enabled=True, allow_reboot_flag=True, **{**common, "bootable_kernels": 1})[0])
        self.assertTrue(hm.should_reboot_now(reboot_enabled=True, allow_reboot_flag=True, **common)[0])
        self.assertFalse(
            hm.should_reboot_now(
                reboot_enabled=True,
                allow_reboot_flag=True,
                **{**common, "state": {"last_reboot_iso_week": "2026-W52", "reboots_this_week": 1}},
            )[0]
        )

    def test_apt_sim_accepts_trusted_kernel_and_rejects_removal_untrusted_and_new(self) -> None:
        # Maps to Ref test_maintenance.py::test_apt_sim_accepts_trusted_kernel_upgrade
        # and test_apt_sim_rejects_removals_untrusted_origin_and_unexpected_new_pkg
        host_pol = json.loads((REPO_ROOT / "host" / "maintenance" / "host-policy.example.json").read_text(encoding="utf-8"))
        allowed_re = host_pol["apt"]["allowed_new_package_regex"]
        kernel_sim = (
            "The following NEW packages will be installed:\n"
            "  linux-image-7.0.0-57-generic linux-modules-7.0.0-57-generic\n"
            "2 upgraded, 2 newly installed, 0 to remove and 0 not upgraded.\n"
            "Inst libc6 [2.39-0ubuntu8.14] (2.39-0ubuntu8.15 Official:stable [amd64])\n"
            "Inst base-files [13ubuntu10] (13ubuntu10.1 Official:stable [amd64])\n"
        )
        ok_rep = hm.parse_apt_simulation(kernel_sim, ["Official:stable"], allowed_re)
        self.assertTrue(ok_rep.ok, ok_rep.reasons)
        self.assertEqual((ok_rep.upgraded, ok_rep.newly_installed, ok_rep.to_remove), (2, 2, 0))

        bad_sim = (
            "The following NEW packages will be installed:\n"
            "  unexpected-extra-pkg\n"
            "The following packages will be REMOVED:\n"
            "  docker.io\n"
            "1 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.\n"
            "Inst foo [1.0] (1.1 UnknownRepo:stable [amd64])\n"
        )
        bad_rep = hm.parse_apt_simulation(bad_sim, ["Official:stable"], allowed_re, allow_removals=False)
        self.assertFalse(bad_rep.ok)
        self.assertEqual(bad_rep.to_remove, 1)
        self.assertGreaterEqual(len(bad_rep.reasons), 3)
        joined = " | ".join(bad_rep.reasons)
        self.assertIn("1 removal(s)", joined)
        self.assertIn("Untrusted APT origin(s)", joined)
        self.assertIn("Disallowed new package: unexpected-extra-pkg", joined)

    def test_apt_two_pass_fails_closed_when_subset_pulls_removal_or_untrusted(self) -> None:
        # Maps to Ref test_maintenance.py::test_apt_two_pass_fails_closed_when_subset_pulls_removal_or_untrusted
        policy = {
            "apt": {
                "trusted_origin_substrings": ["Official:stable"],
                "allowed_new_package_regex": "^$",
                "allow_removals": False,
            }
        }
        full = (
            "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
            "Inst thirdparty [1.0] (1.1 External:repo [amd64])\n"
            "2 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        )
        subset_removal = (
            "The following packages will be REMOVED:\n"
            "  docker.io\n"
            "1 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.\n"
            "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
        )
        seq_rem = iter([full, subset_removal])
        ok_r, cmd_r, rep_r, skipped_r = hm.plan_safe_apt_upgrade(policy, run_sim=lambda _c: next(seq_rem))
        self.assertFalse(ok_r)
        self.assertIsNone(cmd_r)
        self.assertEqual(rep_r.to_remove, 1)
        self.assertEqual(skipped_r, ["thirdparty"])

        subset_untrusted = (
            "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
            "Inst dep-ext [1.0] (1.1 External:dep [amd64])\n"
            "2 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        )
        seq_ut = iter([full, subset_untrusted])
        ok_u, cmd_u, rep_u, skipped_u = hm.plan_safe_apt_upgrade(policy, run_sim=lambda _c: next(seq_ut))
        self.assertFalse(ok_u)
        self.assertIsNone(cmd_u)
        self.assertEqual(rep_u.untrusted_packages, ["dep-ext"])
        self.assertEqual(skipped_u, ["thirdparty"])

    def test_host_preflight_fail_closed_on_missing_keys_api_error_canary_and_forbidden_unit(self) -> None:
        # Maps to Ref test_maintenance.py host preflight check (missing keys, API errors, canary, forbidden systemd unit)
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            data_d = t / "data"
            media_d = t / "media"
            data_d.mkdir()
            media_d.mkdir()
            policy = {
                "paths": {"data_dir": str(data_d), "media_dir": str(media_d), "require_separate_device": False},
                "preflight": {
                    "min_root_free_gib": 0,
                    "min_boot_free_mib": 0,
                    "require_jellyfin_idle": True,
                    "jellyfin_url": "http://127.0.0.1:8096",
                    "require_sabnzbd_idle": True,
                    "sabnzbd_url": "http://127.0.0.1:8080",
                    "require_radarr_idle": True,
                    "radarr_url": "http://127.0.0.1:7878",
                    "require_sonarr_idle": True,
                    "sonarr_url": "http://127.0.0.1:8989",
                    "forbidden_systemd_units": ["example-blocked.service"],
                },
            }

            def _fake_run(cmd, **_kw):
                if "is-enabled" in cmd:
                    return mock.Mock(returncode=0, stdout="enabled\n", stderr="")
                if "is-active" in cmd:
                    return mock.Mock(returncode=0, stdout="active\n", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(hm.shutil, "which", return_value=None), mock.patch.object(
                hm.subprocess, "run", side_effect=_fake_run
            ):
                ok_miss, r_miss = hm.host_preflight({}, policy, list_procs=lambda: [])
            self.assertFalse(ok_miss)
            j_miss = " | ".join(r_miss)
            self.assertIn("JELLYFIN_API_KEY", j_miss)
            self.assertIn("SABNZBD_API_KEY", j_miss)
            self.assertIn("RADARR_API_KEY", j_miss)
            self.assertIn("SONARR_API_KEY", j_miss)
            self.assertIn(".mount_ok", j_miss)
            self.assertIn("forbidden systemd unit active/enabled: example-blocked.service", j_miss)

            secret_env = {
                "JELLYFIN_API_KEY": "SYNTH_JF_KEY_111",
                "SABNZBD_API_KEY": "SYNTH_SAB_KEY_222",
                "RADARR_API_KEY": "SYNTH_RAD_KEY_333",
                "SONARR_API_KEY": "SYNTH_SON_KEY_444",
            }

            def _conn_err(_u, _h, _t):
                raise ConnectionError("refused")

            with mock.patch.object(hm.shutil, "which", return_value=None), mock.patch.object(
                hm.subprocess, "run", side_effect=_fake_run
            ):
                ok_err, r_err = hm.host_preflight(secret_env, policy, get_json=_conn_err, list_procs=lambda: [])
            self.assertFalse(ok_err)
            j_err = " | ".join(r_err)
            for label in ("jellyfin", "sabnzbd", "radarr", "sonarr"):
                self.assertIn(f"{label} API check failed: ConnectionError", j_err)
            for val in secret_env.values():
                self.assertNotIn(val, j_err)

    def test_host_maintenance_refuses_apply_when_policy_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            pol = t / "policy.json"
            pol.write_text('{"host_updates_enabled": false}\n', encoding="utf-8")
            rc = hm.main(["--policy", str(pol), "--apply"])
            self.assertEqual(rc, 1)

    def test_find_busy_processes_catches_host_maintenance_and_update_stack(self) -> None:
        lines = [
            "101 /usr/bin/python3 /opt/stack/scripts/host_maintenance.py --apply",
            "102 /usr/bin/python3 /usr/local/sbin/mediaserver-host-maintenance --apply",
            "103 /usr/bin/python3 /opt/stack/scripts/update_stack.py --services radarr --apply",
            "104 /usr/bin/python3 /opt/stack/scripts/container_update_report.py --dry-run",
            "105 /usr/bin/python3 /usr/share/unattended-upgrades/unattended-upgrade-shutdown",
        ]
        busy = cur.find_busy_processes(lines)
        self.assertEqual(len(busy), 3)
        self.assertTrue(any("host_maintenance.py" in b for b in busy))
        self.assertTrue(any("mediaserver-host-maintenance" in b for b in busy))
        self.assertTrue(any("update_stack.py" in b for b in busy))

        # Verify container_update_report Jellyfin probe disables redirects and proxy.
        seen: list[tuple[bool, bool]] = []

        def fake_request_raw(self_obj, method, url, headers=None, timeout=6.0, allow_redirects=False, disable_proxy=True, **_kw):
            seen.append((allow_redirects, disable_proxy))
            return 200, "application/json", "[]", None

        with mock.patch.object(cur.HttpClient, "request_raw", new=fake_request_raw):
            res = cur.run_preflight(
                {"JELLYFIN_API_KEY": "synth_jf"},
                {"preflight": {"require_jellyfin_idle": True, "min_mem_available_mib": 1, "min_root_free_gib": 0, "min_boot_free_mib": 0}},
                mount_check=lambda: (True, []),
                mem_available_mib=lambda: 4096,
                free_bytes_fn=lambda _p: 50 * 1024**3,
                list_procs=lambda: [],
            )
        self.assertTrue(res.ok, res.reasons)
        self.assertEqual(seen, [(False, True)])

    def test_plan_safe_apt_upgrade_only_upgrade_and_strict_only_untrusted(self) -> None:
        full = (
            "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
            "Inst thirdparty [1.0] (1.1 External:repo [amd64])\n"
            "2 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        )
        targeted = (
            "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
            "1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        )
        seen_cmds: list[list[str]] = []

        def fake_sim(cmd: list[str]) -> str:
            seen_cmds.append(list(cmd))
            return targeted if "install" in cmd else full

        policy = {
            "apt": {
                "trusted_origin_substrings": ["Official:stable"],
                "allowed_new_package_regex": "^$",
                "allow_removals": False,
            }
        }
        ok, cmd, _rep, skipped = hm.plan_safe_apt_upgrade(policy, run_sim=fake_sim)
        self.assertTrue(ok)
        self.assertIsNotNone(cmd)
        assert cmd is not None
        self.assertIn("--only-upgrade", seen_cmds[1])
        self.assertIn("--only-upgrade", cmd)
        self.assertEqual(skipped, ["thirdparty"])

        # Untrusted origin + disallowed new package MUST fail closed (never drop to subset install!)
        mixed_bad = (
            "The following NEW packages will be installed:\n"
            "  unexpected-pkg\n"
            "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
            "Inst thirdparty [1.0] (1.1 External:repo [amd64])\n"
            "2 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\n"
        )
        ok_bad, cmd_bad, _rep_bad, _sk_bad = hm.plan_safe_apt_upgrade(policy, run_sim=lambda _c: mixed_bad)
        self.assertFalse(ok_bad)
        self.assertIsNone(cmd_bad)

        # Only third-party packages -> no-op ok=True, cmd=None, skipped reported
        only_3p = (
            "Inst thirdparty [1.0] (1.1 External:repo [amd64])\n"
            "1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        )
        ok_3p, cmd_3p, _rep_3p, sk_3p = hm.plan_safe_apt_upgrade(policy, run_sim=lambda _c: only_3p)
        self.assertTrue(ok_3p)
        self.assertIsNone(cmd_3p)
        self.assertEqual(sk_3p, ["thirdparty"])

    def test_host_preflight_busy_procs_dpkg_and_media_queues(self) -> None:
        sab_secret = "SYNTH_SAB_KEY_12345"
        policy = {
            "preflight": {
                "min_root_free_gib": 0,
                "min_boot_free_mib": 0,
                "require_sabnzbd_idle": True,
                "sabnzbd_url": "http://127.0.0.1:8080",
                "require_radarr_idle": True,
                "radarr_url": "http://127.0.0.1:7878",
                "require_sonarr_idle": True,
                "sonarr_url": "http://127.0.0.1:8989",
            }
        }
        env = {
            "SABNZBD_API_KEY": sab_secret,
            "RADARR_API_KEY": "SYNTH_RAD_KEY",
            "SONARR_API_KEY": "SYNTH_SON_KEY",
        }

        def fake_get_json(url: str, _hdrs, _t):
            if "mode=queue" in url:
                return {"queue": {"status": "Idle", "slots": []}}
            if "mode=history" in url:
                return {"history": {"slots": [{"status": "Extracting"}]}}
            if "7878" in url:
                return {"totalRecords": 1}
            if "8989" in url:
                return {"totalRecords": 0}
            raise RuntimeError(f"unexpected {url}")

        with mock.patch.object(hm.shutil, "which", return_value="/usr/bin/dpkg"), mock.patch.object(
            hm.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="half-configured pkg\n", stderr="")
        ):
            ok, reasons = hm.host_preflight(
                env,
                policy,
                get_json=fake_get_json,
                list_procs=lambda: ["999 python3 /opt/stack/scripts/update_stack.py --apply"],
            )
        self.assertFalse(ok)
        joined = " | ".join(reasons)
        self.assertIn("concurrent maintenance/package process active", joined)
        self.assertIn("dpkg --audit", joined)
        self.assertIn("sabnzbd post-processing active", joined)
        self.assertIn("radarr queue/import active", joined)
        self.assertNotIn(sab_secret, joined)

        # Clean idle state succeeds
        def fake_get_idle(url: str, _hdrs, _t):
            if "mode=queue" in url:
                return {"queue": {"status": "Idle", "slots": []}}
            if "mode=history" in url:
                return {"history": {"slots": [{"status": "Completed"}]}}
            return {"totalRecords": 0}

        with mock.patch.object(hm.shutil, "which", return_value="/usr/bin/dpkg"), mock.patch.object(
            hm.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
        ):
            ok_idle, reasons_idle = hm.host_preflight(env, policy, get_json=fake_get_idle, list_procs=lambda: [])
        self.assertTrue(ok_idle, reasons_idle)

    def test_host_maintenance_toctou_recheck_and_failure_status_and_symlink_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            pol = t / "policy.json"
            pol.write_text(
                json.dumps(
                    {
                        "host_updates_enabled": True,
                        "timezone": "UTC",
                        "window": {"weekday": 6, "start_hour": 0, "start_minute": 0, "cutoff_hour": 23, "cutoff_minute": 59},
                        "apt": {"trusted_origin_substrings": ["Official:stable"], "allowed_new_package_regex": "^$"},
                        "reboot": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            state_dir = t / "state"
            status_file = t / "status" / "last.json"
            lock_file = t / "maint.lock"
            sim_out = (
                "Inst openssl [3.0] (3.1 Official:stable [amd64])\n"
                "1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
            )

            # Symlinked policy refused
            sym_pol = t / "sym-policy.json"
            sym_pol.symlink_to(pol)
            self.assertEqual(hm.main(["--policy", str(sym_pol), "--apply"]), 1)

            # Symlink target refused by save_json_atomic
            real_t = t / "real.json"
            real_t.write_text("{}", encoding="utf-8")
            sym_t = t / "sym.json"
            sym_t.symlink_to(real_t)
            with self.assertRaises(OSError):
                hm.save_json_atomic(sym_t, {"x": 1}, 0o600)

            # TOCTOU: 1st preflight ok, 2nd preflight (before apt-get install) busy -> deferred, NO install!
            calls: list[list[str]] = []

            def fake_sub_run(cmd, **_kw):
                calls.append(list(cmd))
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(hm, "in_window", return_value=(True, "inside")), mock.patch.object(
                hm, "host_preflight", side_effect=[(True, []), (False, ["jellyfin playback active"])]
            ), mock.patch.object(hm.shutil, "which", return_value="/usr/bin/apt-get"), mock.patch.object(
                hm.subprocess, "run", side_effect=fake_sub_run
            ), mock.patch.object(hm.subprocess, "check_output", return_value=sim_out), mock.patch("sys.stdout"):
                rc = hm.main([
                    "--policy", str(pol),
                    "--state-dir", str(state_dir),
                    "--status-file", str(status_file),
                    "--lock-file", str(lock_file),
                    "--apply",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)  # only apt-get update, NOT install!
            st_obj = json.loads(status_file.read_text(encoding="utf-8"))
            self.assertEqual(st_obj["status"], "deferred")
            self.assertEqual(stat.S_IMODE(status_file.stat().st_mode), 0o600)

            # apt-get install timeout -> clean failed status (0600), exit 1
            def fake_timeout_run(cmd, **_kw):
                if "install" in cmd or "upgrade" in cmd:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=1200)
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(hm, "in_window", return_value=(True, "inside")), mock.patch.object(
                hm, "host_preflight", return_value=(True, [])
            ), mock.patch.object(hm.shutil, "which", return_value="/usr/bin/apt-get"), mock.patch.object(
                hm.subprocess, "run", side_effect=fake_timeout_run
            ), mock.patch.object(hm.subprocess, "check_output", return_value=sim_out), mock.patch("sys.stdout"):
                rc_to = hm.main([
                    "--policy", str(pol),
                    "--state-dir", str(state_dir),
                    "--status-file", str(status_file),
                    "--lock-file", str(lock_file),
                    "--apply",
                ])
            self.assertEqual(rc_to, 1)
            st_fail = json.loads(status_file.read_text(encoding="utf-8"))
            self.assertEqual(st_fail["status"], "failed")
            self.assertIn("TimeoutExpired", st_fail["notes"][0])
            self.assertEqual(stat.S_IMODE(status_file.stat().st_mode), 0o600)

    def test_postboot_verify_boot_id_and_checks_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            data_d = t / "data"
            media_d = t / "media"
            data_d.mkdir()
            media_d.mkdir()
            (data_d / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media_d / ".mount_ok").write_text("ok\n", encoding="utf-8")
            state_d = t / "state"
            state_d.mkdir()
            sentinel = state_d / "postboot-pending"
            policy = {
                "paths": {"data_dir": str(data_d), "media_dir": str(media_d), "require_separate_device": False},
                "postboot": {
                    "wait_timeout_seconds": 0,
                    "expected_running_containers": 1,
                    "forbidden_running_containers": ["code-server"],
                    "health_checks": [{"url": "http://127.0.0.1:8096/health", "expected_codes": [200]}],
                },
            }

            # Same boot_id -> fail-closed, sentinel preserved
            sentinel.write_text(json.dumps({"pre_boot_id": "boot-aaa"}), encoding="utf-8")
            with mock.patch("sys.stdout"):
                rc_same = hm.cmd_postboot_verify(policy, state_d, boot_id_fn=lambda: "boot-aaa")
            self.assertEqual(rc_same, 1)
            self.assertTrue(sentinel.exists())

            # Corrupt sentinel -> fail-closed, sentinel preserved
            sentinel.write_text("{corrupt", encoding="utf-8")
            with mock.patch("sys.stdout"):
                rc_cor = hm.cmd_postboot_verify(policy, state_d, boot_id_fn=lambda: "boot-bbb")
            self.assertEqual(rc_cor, 1)
            self.assertTrue(sentinel.exists())

            # Changed boot_id + healthy checks -> 0, result persisted 0600, sentinel removed
            sentinel.write_text(json.dumps({"pre_boot_id": "boot-aaa"}), encoding="utf-8")
            fake_http = mock.Mock()
            fake_http.request_raw.return_value = (200, "text/plain", "Healthy", None)
            with mock.patch.object(hm.shutil, "which", return_value="/usr/bin/true"), mock.patch.object(
                hm.subprocess, "check_output", return_value="jellyfin\n"
            ), mock.patch.object(
                hm.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
            ), mock.patch("sys.stdout"):
                rc_ok = hm.cmd_postboot_verify(
                    policy, state_d, boot_id_fn=lambda: "boot-bbb", http_client=fake_http, sleep_fn=lambda _s: None
                )
            self.assertEqual(rc_ok, 0)
            self.assertFalse(sentinel.exists())
            res_file = state_d / "last-postboot-result.json"
            self.assertTrue(json.loads(res_file.read_text(encoding="utf-8"))["postboot_ok"])
            self.assertEqual(stat.S_IMODE(res_file.stat().st_mode), 0o600)

            # Changed boot_id + forbidden running container -> 1, postboot_ok=False
            sentinel.write_text(json.dumps({"pre_boot_id": "boot-aaa"}), encoding="utf-8")
            with mock.patch.object(hm.shutil, "which", return_value="/usr/bin/true"), mock.patch.object(
                hm.subprocess, "check_output", return_value="jellyfin\ncode-server\n"
            ), mock.patch.object(
                hm.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
            ), mock.patch("sys.stdout"):
                rc_bad = hm.cmd_postboot_verify(
                    policy, state_d, boot_id_fn=lambda: "boot-ccc", http_client=fake_http, sleep_fn=lambda _s: None
                )
            self.assertEqual(rc_bad, 1)
            res_bad = json.loads(res_file.read_text(encoding="utf-8"))
            self.assertFalse(res_bad["postboot_ok"])
            self.assertTrue(any("code-server" in f for f in res_bad["failures"]))


if __name__ == "__main__":
    unittest.main()
