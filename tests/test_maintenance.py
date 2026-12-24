"""Isolated unit tests for container_update_report.py and host_maintenance.py."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import container_update_report as cur  # noqa: E402
import host_maintenance as hm  # noqa: E402
from toolkit.notify import WebhookNotifier  # noqa: E402


class ContainerUpdateReportTests(unittest.TestCase):
    def test_tag_parsing_and_classification(self) -> None:
        self.assertIsNone(cur.parse_stable_tag("latest"))
        self.assertIsNone(cur.parse_stable_tag("1.2.3-beta1"))
        self.assertIsNone(cur.parse_stable_tag("1.2.3-arm64"))
        self.assertEqual(cur.classify_tag_upgrade("1.2.3", "1.2.4"), "patch")
        self.assertEqual(cur.classify_tag_upgrade("1.2.3-ls10", "1.2.3-ls11"), "rebuild")
        self.assertEqual(cur.classify_tag_upgrade("1.2.3", "1.3.0"), "minor")
        self.assertEqual(cur.classify_tag_upgrade("1.2.3", "2.0.0"), "major")
        self.assertEqual(cur.classify_tag_upgrade("1.2.4", "1.2.3"), "downgrade")
        self.assertEqual(cur.classify_tag_upgrade("12.4ubu2604-ls65", "12.4ubu2404-ls66"), "invalid")

    def test_select_best_candidate(self) -> None:
        cand, kind = cur.select_best_candidate("1.2.0", ["1.2.0", "1.2.2", "1.2.5-beta1", "latest"])
        self.assertEqual((cand, kind), ("1.2.2", "patch"))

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
        self.assertTrue(hm.should_reboot_now(reboot_enabled=True, allow_reboot_flag=True, **common)[0])
        self.assertFalse(
            hm.should_reboot_now(
                reboot_enabled=True,
                allow_reboot_flag=True,
                **{**common, "state": {"last_reboot_iso_week": "2026-W52", "reboots_this_week": 1}},
            )[0]
        )

    def test_host_maintenance_refuses_apply_when_policy_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            pol = t / "policy.json"
            pol.write_text('{"host_updates_enabled": false}\n', encoding="utf-8")
            rc = hm.main(["--policy", str(pol), "--apply"])
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
