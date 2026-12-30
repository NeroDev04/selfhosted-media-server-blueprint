"""Validate docker-compose.yml, all 13 profiles, 5 overlays, and .env.example safety defaults."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]

ALL_PROFILES = (
    "media-management",
    "usenet",
    "requests",
    "retention",
    "quality-profiles",
    "automation",
    "monitoring",
    "updates",
    "autoheal",
    "remote-cloudflare",
    "remote-tailscale",
    "proxy",
    "tools",
)


def _parse_env_example(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


class ComposeAndEnvTests(unittest.TestCase):
    def test_env_example_has_safe_defaults(self) -> None:
        env = _parse_env_example(REPO_ROOT / ".env.example")
        self.assertEqual(env["BIND_ADDRESS"], "127.0.0.1")
        self.assertEqual(env["MOUNT_GUARD_ENABLED"], "true")
        self.assertEqual(env["MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE"], "true")
        self.assertEqual(env["BACKUP_INCLUDE_ENV"], "false")
        self.assertEqual(env["BACKUP_PRUNE_ENABLED"], "false")
        self.assertEqual(env["THERMAL_APPLY"], "false")
        self.assertEqual(env["MEDIA_SYNC_DRY_RUN"], "true")
        self.assertEqual(env["MEDIA_SYNC_RETENTION_DELETE_ENABLED"], "false")
        self.assertEqual(env["MEDIA_SYNC_STAGE3_DELETE_FAVORITES"], "false")
        self.assertEqual(env["MEDIA_SYNC_INSTALL_FFMPEG"], "false")
        self.assertEqual(env["SAB_THROTTLE_ENABLED"], "false")
        for flag in (
            "MEDIA_SYNC_ENABLE_AUTO_IMPORT",
            "MEDIA_SYNC_ENABLE_QUEUE_HEALING",
            "MEDIA_SYNC_ENABLE_BACKLOG_SEARCH",
            "MEDIA_SYNC_ENABLE_FAVORITE_SYNC",
            "MEDIA_SYNC_ENABLE_MAINTAINERR_GUARD",
            "MEDIA_SYNC_ENABLE_DELETION_SYNC",
            "MEDIA_SYNC_ENABLE_REQUEST_HEALING",
            "MEDIA_SYNC_ENABLE_USENET_CLEANUP",
        ):
            self.assertEqual(env[flag], "false", f"{flag} must default to false")
        self.assertEqual(env["PROXY_DOMAIN"], "media.example.invalid")
        self.assertEqual(env["RECYCLARR_MEM_LIMIT"], "384m")
        self.assertEqual(env["RECYCLARR_MEM_RESERVATION"], "32m")
        for secret_key in (
            "JELLYFIN_URL",
            "JELLYFIN_API_KEY",
            "RADARR_URL",
            "RADARR_API_KEY",
            "SONARR_URL",
            "SONARR_API_KEY",
            "SABNZBD_URL",
            "SABNZBD_API_KEY",
            "SEERR_URL",
            "SEERR_API_KEY",
            "MAINTAINERR_URL",
            "NOTIFY_WEBHOOK_URL",
            "BESZEL_AGENT_KEY",
            "BESZEL_AGENT_TOKEN",
            "CLOUDFLARE_TUNNEL_TOKEN",
            "CODE_SERVER_PASSWORD",
            "RECYCLARR_API_KEY",
            "RECYCLARR_API_KEY_FILE",
            "DOCKER_GID",
        ):
            self.assertEqual(env[secret_key], "", f"{secret_key} must be empty in .env.example")
        self.assertEqual(env["JELLYFIN_PUBLIC_URL"], "https://media.example.invalid")

    @unittest.skipUnless(shutil.which("docker"), "docker CLI not available")
    def test_compose_config_base_and_profiles_loopback_only(self) -> None:
        # Compose files use uniform deploy.resources (no legacy mem_limit/mem_reservation/cpus keys)
        for cf in (REPO_ROOT / "docker-compose.yml", REPO_ROOT / "compose" / "thermal-linux-example.yml"):
            text = cf.read_text(encoding="utf-8")
            self.assertNotIn("mem_limit:", text, f"Legacy mem_limit found in {cf.name}")
            self.assertNotIn("mem_reservation:", text, f"Legacy mem_reservation found in {cf.name}")

        # Base config must work with no secrets and run ONLY Jellyfin on loopback
        cp = subprocess.run(
            ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "config", "--format", "json"],
            env={**os.environ, "PATH": os.environ.get("PATH", "")},
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
        base = json.loads(cp.stdout)
        self.assertEqual(list(base["services"].keys()), ["jellyfin"])
        for p in base["services"]["jellyfin"].get("ports", []):
            self.assertEqual(p.get("host_ip"), "127.0.0.1")

        # Validate all 13 profiles together with synthetic placeholder env vars
        synth_env = {
            **os.environ,
            "DOCKER_GID": "999",
            "BESZEL_AGENT_KEY": "synthetic-key",
            "CLOUDFLARE_TUNNEL_TOKEN": "synthetic-token",
            "CODE_SERVER_PASSWORD": "synthetic-password",
        }
        profile_args: list[str] = []
        for prof in ALL_PROFILES:
            profile_args.extend(["--profile", prof])
        cp_all = subprocess.run(
            ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), *profile_args, "config", "--format", "json"],
            env=synth_env,
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_all.returncode, 0, cp_all.stderr + cp_all.stdout)
        full = json.loads(cp_all.stdout)
        self.assertEqual(len(full["services"]), 20)
        for svc_name, svc in full["services"].items():
            for p in svc.get("ports", []):
                self.assertEqual(p.get("host_ip"), "127.0.0.1", f"{svc_name} exposed non-loopback port")

        # Verify read-only media mounts & media-sync dry-run defaults
        for ro_svc in ("jellyfin", "maintainerr", "media-sync"):
            media_mounts = [v for v in full["services"][ro_svc].get("volumes", []) if v.get("target") == "/data/media"]
            self.assertTrue(media_mounts, f"{ro_svc} missing /data/media mount")
            self.assertTrue(media_mounts[0].get("read_only"), f"{ro_svc} /data/media must be read-only")
        ms_env = full["services"]["media-sync"]["environment"]
        self.assertEqual(ms_env["MEDIA_SYNC_DRY_RUN"], "true")
        self.assertEqual(ms_env["MEDIA_SYNC_RETENTION_DELETE_ENABLED"], "false")
        self.assertEqual(ms_env["MEDIA_SYNC_STAGE3_DELETE_FAVORITES"], "false")

        # Every optional overlay must validate syntactically
        for overlay in (
            "gpu-intel.yml",
            "gpu-vaapi-generic.yml",
            "gpu-nvidia.yml",
            "thermal-linux-example.yml",
            "integrity-hooks.yml",
        ):
            cp_ov = subprocess.run(
                [
                    "docker", "compose",
                    "-f", str(REPO_ROOT / "docker-compose.yml"),
                    "-f", str(REPO_ROOT / "compose" / overlay),
                    "config", "--quiet",
                ],
                env=synth_env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_ov.returncode, 0, f"{overlay}: {cp_ov.stderr + cp_ov.stdout}")

        # Base stack must NOT mount integrity hooks unless the opt-in overlay is included
        for svc_name in ("sabnzbd", "radarr", "sonarr"):
            targets = {v.get("target") for v in full["services"][svc_name].get("volumes", [])}
            self.assertNotIn("/scripts/sab_integrity_hook.py", targets)
            self.assertNotIn("/scripts/arr_post_import_hook.sh", targets)
            self.assertNotIn("/usr/local/lib/integrity/media_integrity_guard.py", targets)

        # Opt-in integrity-hooks overlay mounts all hooks read-only
        cp_hooks = subprocess.run(
            [
                "docker", "compose",
                "-f", str(REPO_ROOT / "docker-compose.yml"),
                "-f", str(REPO_ROOT / "compose" / "integrity-hooks.yml"),
                "--profile", "usenet",
                "--profile", "media-management",
                "config", "--format", "json",
            ],
            env=synth_env,
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_hooks.returncode, 0, cp_hooks.stderr + cp_hooks.stdout)
        hooks_cfg = json.loads(cp_hooks.stdout)
        sab_vols = {v.get("target"): v for v in hooks_cfg["services"]["sabnzbd"].get("volumes", [])}
        self.assertTrue(sab_vols["/scripts/sab_integrity_hook.py"].get("read_only"))
        self.assertTrue(sab_vols["/usr/local/lib/integrity/media_integrity_guard.py"].get("read_only"))
        for arr_svc in ("radarr", "sonarr"):
            arr_vols = {v.get("target"): v for v in hooks_cfg["services"][arr_svc].get("volumes", [])}
            self.assertTrue(arr_vols["/scripts/arr_post_import_hook.sh"].get("read_only"))

        # tools profile keeps fail-closed entrypoint check when PASSWORD is empty
        cp_no_pw = subprocess.run(
            ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "--profile", "tools", "config", "--format", "json"],
            env={k: v for k, v in os.environ.items() if k != "CODE_SERVER_PASSWORD"},
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_no_pw.returncode, 0, cp_no_pw.stderr + cp_no_pw.stdout)
        tools_cfg = json.loads(cp_no_pw.stdout)
        cs_entry = " ".join(tools_cfg["services"]["code-server"].get("entrypoint", []))
        self.assertIn("CODE_SERVER_PASSWORD", cs_entry)
        self.assertEqual(tools_cfg["services"]["code-server"]["environment"]["PASSWORD"], "")

        # socket-proxy does not inherit a hardcoded host Docker GID
        cp_mon = subprocess.run(
            ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "--profile", "monitoring", "config", "--format", "json"],
            env={k: v for k, v in os.environ.items() if k != "DOCKER_GID"},
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_mon.returncode, 0, cp_mon.stderr + cp_mon.stdout)
        mon_cfg = json.loads(cp_mon.stdout)
        self.assertEqual(mon_cfg["services"]["socket-proxy"]["user"], "65534:65534")
        # socket-proxy must NEVER publish host ports (internal socket-proxy-net only)
        self.assertEqual(mon_cfg["services"]["socket-proxy"].get("ports", []), [])
        # beszel-agent runs on internal bridge networks (no host network, no raw docker.sock)
        bz_agent = mon_cfg["services"]["beszel-agent"]
        self.assertNotEqual(bz_agent.get("network_mode"), "host")
        self.assertEqual(set(bz_agent.get("networks", {}).keys()), {"default", "socket-proxy-net"})
        self.assertEqual(bz_agent["environment"]["HUB_URL"], "http://beszel:8090")
        self.assertEqual(bz_agent["environment"]["DOCKER_HOST"], "tcp://socket-proxy:2375")
        self.assertFalse(any("docker.sock" in str(v.get("source", "")) for v in bz_agent.get("volumes", [])))

        # autoheal runs non-root 65534:${DOCKER_GID:-65534} (fails closed without DOCKER_GID)
        # and overrides the upstream `pgrep -f autoheal` false-positive healthcheck
        cp_ah_unset = subprocess.run(
            ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "--profile", "autoheal", "config", "--format", "json"],
            env={k: v for k, v in os.environ.items() if k != "DOCKER_GID"},
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_ah_unset.returncode, 0, cp_ah_unset.stderr + cp_ah_unset.stdout)
        ah_svc = json.loads(cp_ah_unset.stdout)["services"]["autoheal"]
        self.assertEqual(ah_svc["user"], "65534:65534")
        self.assertEqual(full["services"]["autoheal"]["user"], "65534:999")
        ah_hc = " ".join(ah_svc.get("healthcheck", {}).get("test", []))
        self.assertIn("/proc/1/cmdline", ah_hc)
        self.assertIn("test -w", ah_hc)
        self.assertNotIn("pgrep", ah_hc)

        # dozzle runs configurable non-root ${PUID}:${PGID} with read_only + cap_drop: [ALL]
        doz_svc = mon_cfg["services"]["dozzle"]
        self.assertEqual(doz_svc["user"], "1000:1000")
        self.assertTrue(doz_svc.get("read_only"))
        self.assertEqual(doz_svc.get("cap_drop"), ["ALL"])

        # Custom PUID/PGID propagates to both dozzle and caddy
        cp_uid = subprocess.run(
            ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "--profile", "monitoring", "--profile", "proxy", "config", "--format", "json"],
            env={**os.environ, "PUID": "1234", "PGID": "5678", "DOCKER_GID": "999"},
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_uid.returncode, 0, cp_uid.stderr + cp_uid.stdout)
        uid_cfg = json.loads(cp_uid.stdout)["services"]
        self.assertEqual(uid_cfg["dozzle"]["user"], "1234:5678")
        self.assertEqual(uid_cfg["caddy"]["user"], "1234:5678")

        # caddy runs non-root, read_only, cap_drop: [ALL], loopback admin healthcheck, no host cap_add
        cad_svc = full["services"]["caddy"]
        self.assertEqual(cad_svc["user"], "1000:1000")
        self.assertTrue(cad_svc.get("read_only"))
        self.assertEqual(cad_svc.get("cap_drop"), ["ALL"])
        self.assertFalse(cad_svc.get("cap_add"))
        self.assertIn("127.0.0.1:2019/config/", " ".join(cad_svc.get("healthcheck", {}).get("test", [])))
        self.assertTrue(any(str(t).startswith("/tmp") for t in (cad_svc.get("tmpfs") or [])))
        cad_vols = {v.get("target"): v for v in cad_svc.get("volumes", [])}
        self.assertTrue(cad_vols["/etc/caddy/Caddyfile"].get("read_only"))
        self.assertFalse(cad_vols["/data"].get("read_only", False))
        self.assertFalse(cad_vols["/config"].get("read_only", False))

        # Portable neutral oom_score_adj=0 defaults: Compose omits 0 (works on rootless/unprivileged hosts
        # with zero extra capabilities), while explicit <SVC>_OOM_SCORE_ADJ env overrides propagate as integers.
        env_ex = _parse_env_example(REPO_ROOT / ".env.example")
        dc_raw = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        th_raw = (REPO_ROOT / "compose" / "thermal-linux-example.yml").read_text(encoding="utf-8")
        for svc_name in full["services"]:
            env_key = f"{svc_name.upper().replace('-', '_')}_OOM_SCORE_ADJ"
            self.assertEqual(env_ex.get(env_key), "0", f"{env_key} must default to neutral 0 in .env.example")
            self.assertIn(f"oom_score_adj: ${{{env_key}:-0}}", dc_raw, f"{svc_name} missing neutral oom_score_adj template")
            self.assertIn(full["services"][svc_name].get("oom_score_adj"), (None, 0), f"{svc_name} must default to neutral oom_score_adj")
        self.assertEqual(env_ex.get("THERMAL_OOM_SCORE_ADJ"), "0")
        self.assertIn("oom_score_adj: ${THERMAL_OOM_SCORE_ADJ:-0}", th_raw)

        cp_oom = subprocess.run(
            [
                "docker", "compose",
                "-f", str(REPO_ROOT / "docker-compose.yml"),
                "-f", str(REPO_ROOT / "compose" / "thermal-linux-example.yml"),
                "--profile", "monitoring",
                "config", "--format", "json",
            ],
            env={
                **os.environ,
                "DOCKER_GID": "999",
                "JELLYFIN_OOM_SCORE_ADJ": "-300",
                "DOZZLE_OOM_SCORE_ADJ": "800",
                "THERMAL_OOM_SCORE_ADJ": "500",
            },
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_oom.returncode, 0, cp_oom.stderr + cp_oom.stdout)
        oom_svcs = json.loads(cp_oom.stdout)["services"]
        self.assertEqual(oom_svcs["jellyfin"]["oom_score_adj"], -300)
        self.assertEqual(oom_svcs["dozzle"]["oom_score_adj"], 800)
        self.assertEqual(oom_svcs["cpu-temperature"]["oom_score_adj"], 500)

        # recyclarr exposes empty RECYCLARR_API_KEY / _FILE placeholders, publishes NO host port,
        # defaults to 384m memory limit, and preserves explicit overrides verbatim.
        cp_rec = subprocess.run(
            ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "--profile", "quality-profiles", "config", "--format", "json"],
            env={k: v for k, v in os.environ.items() if k not in ("RECYCLARR_API_KEY", "RECYCLARR_API_KEY_FILE", "RECYCLARR_MEM_LIMIT")},
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(cp_rec.returncode, 0, cp_rec.stderr + cp_rec.stdout)
        rec_svc = json.loads(cp_rec.stdout)["services"]["recyclarr"]
        self.assertEqual(rec_svc["environment"]["RECYCLARR_API_KEY"], "")
        self.assertEqual(rec_svc["environment"]["RECYCLARR_API_KEY_FILE"], "")
        self.assertFalse(rec_svc.get("ports"), "recyclarr must NOT publish any host port")
        self.assertEqual(rec_svc["deploy"]["resources"]["limits"]["memory"], str(384 * 1024 * 1024))
        self.assertEqual(rec_svc["deploy"]["resources"]["reservations"]["memory"], str(32 * 1024 * 1024))
        for override, expected_bytes in (("256m", 256 * 1024 * 1024), ("512m", 512 * 1024 * 1024)):
            cp_rec_ov = subprocess.run(
                ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "--profile", "quality-profiles", "config", "--format", "json"],
                env={**os.environ, "RECYCLARR_MEM_LIMIT": override},
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(cp_rec_ov.returncode, 0, cp_rec_ov.stderr + cp_rec_ov.stdout)
            rec_ov = json.loads(cp_rec_ov.stdout)["services"]["recyclarr"]
            self.assertEqual(rec_ov["deploy"]["resources"]["limits"]["memory"], str(expected_bytes))

        # Hardware tiers must not override or downgrade RECYCLARR_MEM_LIMIT
        import sys as _sys
        _scripts = str(REPO_ROOT / "scripts")
        if _scripts not in _sys.path:
            _sys.path.insert(0, _scripts)
        import setup_wizard
        for tier in ("compact", "balanced", "performance"):
            self.assertNotIn("RECYCLARR_MEM_LIMIT", setup_wizard.recommend_service_limits(tier, 4))

        # diun needs outbound internet access (default) alongside internal socket-proxy-net
        cp_upd = subprocess.run(
            ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "--profile", "updates", "config", "--format", "json"],
            env={k: v for k, v in os.environ.items() if k != "DOCKER_GID"},
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(cp_upd.returncode, 0, cp_upd.stderr + cp_upd.stdout)
        upd_cfg = json.loads(cp_upd.stdout)
        self.assertEqual(
            set(upd_cfg["services"]["diun"].get("networks", {}).keys()),
            {"default", "socket-proxy-net"},
        )
        # diun must use built-in gRPC/scheduler liveness healthcheck (not binary-only `diun --version`)
        self.assertEqual(
            upd_cfg["services"]["diun"].get("healthcheck", {}).get("test"),
            ["CMD", "diun", "healthcheck"],
        )

    def test_python_alpine_pinned_with_multiarch_digest(self) -> None:
        import re

        pin_re = re.compile(r"python:3\.12\.[0-9]+-alpine@sha256:[0-9a-f]{64}")
        dockerfile = (REPO_ROOT / "compose" / "media-sync.Dockerfile").read_text(encoding="utf-8")
        thermal = (REPO_ROOT / "compose" / "thermal-linux-example.yml").read_text(encoding="utf-8")
        env_example = _parse_env_example(REPO_ROOT / ".env.example")
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

        m_df = pin_re.search(dockerfile)
        m_th = pin_re.search(thermal)
        m_ci = pin_re.search(ci_yml)
        self.assertIsNotNone(m_df, "compose/media-sync.Dockerfile must pin python:3.12.<PATCH>-alpine@sha256:<64hex>")
        self.assertIsNotNone(m_th, "compose/thermal-linux-example.yml must pin PYTHON_ALPINE_IMAGE default")
        self.assertIsNotNone(m_ci, "ci.yml --manifest-dual must check pinned python:3.12.<PATCH>-alpine@sha256:<64hex>")
        expected_pin = m_df.group(0)
        self.assertEqual(m_th.group(0), expected_pin)
        self.assertEqual(m_ci.group(0), expected_pin)
        self.assertEqual(env_example["PYTHON_ALPINE_IMAGE"], expected_pin)
        for name, txt in (("media-sync.Dockerfile", dockerfile), ("thermal-linux-example.yml", thermal), ("ci.yml", ci_yml)):
            self.assertNotIn("python:3.12-alpine", txt, f"Floating python:3.12-alpine found in {name}")


if __name__ == "__main__":
    unittest.main()
