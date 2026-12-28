#!/usr/bin/env python3
"""Optional fail-closed Linux host OS maintenance helper (dry-run by default).

Security guarantees:
  - Defaults strictly to --dry-run (no apt-get update/install, no reboot).
  - Applying updates requires BOTH --apply AND policy host_updates_enabled=true.
  - Rebooting requires BOTH policy reboot.enabled=true AND explicit --allow-reboot.
  - Empty apt.trusted_origin_substrings fails closed (never trusts unknown repos).
  - Never executes user-writable scripts when installed as root:root 0750.
  - No distribution, domain, VPN, or media-downloader assumptions are hardcoded.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit.http_client import HttpClient  # noqa: E402
from toolkit.media_server_checks import count_active_streams  # noqa: E402
from toolkit.notify import WebhookNotifier  # noqa: E402
from toolkit.storage import StorageGuard  # noqa: E402

POLICY_DEFAULT = Path("/etc/mediaserver-maintenance/policy.json")
ENV_DEFAULT = Path("/etc/mediaserver-maintenance/preflight.env")
STATE_DIR_DEFAULT = Path("/var/lib/mediaserver-maintenance")
STATUS_FILE_DEFAULT = Path("/var/lib/mediaserver-maintenance-status/last-host-result.json")
LOCK_DEFAULT = Path("/run/lock/mediaserver-host-maintenance.lock")

INST_RE = re.compile(r"^Inst\s+(?P<pkg>\S+)\s+(?:\[(?P<old>[^\]]+)\]\s+)?\((?P<new>\S+)\s+(?P<origin>.+)\)$")
COUNTS_RE = re.compile(
    r"^(?P<upgraded>\d+)\s+upgraded,\s+(?P<new>\d+)\s+newly installed,\s+(?P<removed>\d+)\s+to remove\s+and\s+(?P<kept>\d+)\s+not upgraded\."
)


@dataclasses.dataclass
class AptSimReport:
    ok: bool
    upgraded: int
    newly_installed: int
    to_remove: int
    kept_back: int
    new_packages: list[str]
    trusted_packages: list[str]
    untrusted_packages: list[str]
    untrusted_origins: list[str]
    reasons: list[str]


def parse_apt_simulation(
    sim_output: str,
    trusted_substrings: list[str],
    allowed_new_regex: str,
    *,
    allow_removals: bool = False,
) -> AptSimReport:
    """Parse `apt-get -s` output strictly fail-closed."""
    upgraded = newly = removed = kept = 0
    found_counts = False
    new_pkgs: list[str] = []
    trusted_pkgs: list[str] = []
    untrusted_pkgs: list[str] = []
    untrusted: list[str] = []
    reasons: list[str] = []
    new_re = re.compile(allowed_new_regex)

    if not trusted_substrings:
        reasons.append("apt.trusted_origin_substrings is empty (fail-closed)")

    in_new_block = False
    for raw_line in sim_output.splitlines():
        line = raw_line.strip()
        if line.startswith("The following NEW packages will be installed:"):
            in_new_block = True
            continue
        if in_new_block:
            if line and not line.startswith("The following") and not COUNTS_RE.match(line):
                new_pkgs.extend(line.split())
                continue
            in_new_block = False

        cm = COUNTS_RE.match(line)
        if cm:
            found_counts = True
            upgraded = int(cm.group("upgraded"))
            newly = int(cm.group("new"))
            removed = int(cm.group("removed"))
            kept = int(cm.group("kept"))
            continue

        im = INST_RE.match(line)
        if im:
            pkg_name = im.group("pkg")
            origin = im.group("origin")
            if trusted_substrings and any(sub in origin for sub in trusted_substrings):
                if pkg_name not in trusted_pkgs:
                    trusted_pkgs.append(pkg_name)
            else:
                if pkg_name not in untrusted_pkgs:
                    untrusted_pkgs.append(pkg_name)
                untrusted.append(f"{pkg_name} ({origin[:80]})")

    if not found_counts:
        reasons.append("APT simulation output could not be parsed (summary missing)")
    if removed > 0 and not allow_removals:
        reasons.append(f"APT simulation includes {removed} removal(s) (aborted)")
    if untrusted:
        reasons.append(f"Untrusted APT origin(s): {', '.join(untrusted[:3])}")
    for pkg in new_pkgs:
        if not new_re.match(pkg):
            reasons.append(f"Disallowed new package: {pkg}")

    return AptSimReport(
        ok=len(reasons) == 0,
        upgraded=upgraded,
        newly_installed=newly,
        to_remove=removed,
        kept_back=kept,
        new_packages=new_pkgs,
        trusted_packages=trusted_pkgs,
        untrusted_packages=untrusted_pkgs,
        untrusted_origins=untrusted,
        reasons=reasons,
    )


def plan_safe_apt_upgrade(
    policy: dict[str, Any],
    *,
    run_sim: Callable[[list[str]], str],
) -> tuple[bool, list[str] | None, AptSimReport, list[str]]:
    """Plan a safe APT upgrade excluding untrusted origins while staying fail-closed."""
    apt_cfg = policy.get("apt", {})
    trusted = [str(s) for s in apt_cfg.get("trusted_origin_substrings", []) if str(s).strip()]
    new_re = str(apt_cfg.get("allowed_new_package_regex", "^$"))
    allow_rem = bool(apt_cfg.get("allow_removals", False))
    allow_kernel = bool(apt_cfg.get("allow_kernel_dist_upgrade", False))

    sim_cmd = ["apt-get", "-s", "dist-upgrade" if allow_kernel else "upgrade"]
    real_base = ["apt-get", "-y", "--no-install-recommends", "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]

    if not trusted:
        empty_report = AptSimReport(
            ok=False, upgraded=0, newly_installed=0, to_remove=0, kept_back=0,
            new_packages=[], trusted_packages=[], untrusted_packages=[], untrusted_origins=[],
            reasons=["apt.trusted_origin_substrings is empty (fail-closed)"],
        )
        return False, None, empty_report, []

    full_sim = parse_apt_simulation(run_sim(sim_cmd), trusted, new_re, allow_removals=allow_rem)
    if full_sim.ok:
        real_cmd = [*real_base, "dist-upgrade" if allow_kernel else "upgrade"]
        return True, (real_cmd if (full_sim.upgraded > 0 or full_sim.newly_installed > 0) else None), full_sim, []

    if full_sim.to_remove > 0 and not allow_rem:
        return False, None, full_sim, []
    if not full_sim.untrusted_packages or not full_sim.trusted_packages:
        return False, None, full_sim, []

    targeted_sim_cmd = ["apt-get", "-s", "install", "--no-install-recommends", *full_sim.trusted_packages]
    targeted_sim = parse_apt_simulation(run_sim(targeted_sim_cmd), trusted, new_re, allow_removals=allow_rem)
    if not targeted_sim.ok:
        return False, None, targeted_sim, full_sim.untrusted_packages

    targeted_real_cmd = [*real_base, "install", *full_sim.trusted_packages]
    return True, (targeted_real_cmd if (targeted_sim.upgraded > 0 or targeted_sim.newly_installed > 0) else None), targeted_sim, full_sim.untrusted_packages


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip("'\"")
    return env


def current_iso_week(now: dt.datetime, tz_name: str = "UTC") -> str:
    local = now.astimezone(ZoneInfo(tz_name))
    y, w, _ = local.isocalendar()
    return f"{y}-W{w:02d}"


def in_window(now: dt.datetime, cfg: dict[str, Any]) -> tuple[bool, str]:
    tz = ZoneInfo(str(cfg.get("timezone", "UTC")))
    w = cfg.get("window", {})
    local = now.astimezone(tz)
    start_m = int(w.get("start_hour", 4)) * 60 + int(w.get("start_minute", 0))
    cutoff_m = int(w.get("cutoff_hour", 6)) * 60 + int(w.get("cutoff_minute", 0))
    cur_m = local.hour * 60 + local.minute
    if local.weekday() != int(w.get("weekday", 6)):
        return False, f"outside maintenance day ({local.strftime('%a')})"
    if not (start_m <= cur_m < cutoff_m):
        return False, f"outside maintenance window ({local.strftime('%H:%M %Z')})"
    return True, f"inside window ({local.strftime('%H:%M %Z')})"


def should_reboot_now(
    *,
    reboot_required: bool,
    reboot_enabled: bool,
    allow_reboot_flag: bool,
    inside_window: bool,
    postboot_pending_exists: bool,
    state: dict[str, Any],
    now_week: str,
    max_per_week: int,
    bootable_kernels: int,
    min_kernels: int,
) -> tuple[bool, str]:
    """Fail-closed reboot loop guard."""
    if not reboot_enabled:
        return False, "reboot disabled in policy"
    if not allow_reboot_flag:
        return False, "--allow-reboot flag not supplied"
    if not reboot_required:
        return False, "no reboot required"
    if not inside_window:
        return False, "outside maintenance window"
    if postboot_pending_exists:
        return False, "previous postboot verification still pending"
    last_week = state.get("last_reboot_iso_week")
    count = int(state.get("reboots_this_week", 0)) if last_week == now_week else 0
    if count >= max_per_week:
        return False, f"weekly reboot cap reached ({count}/{max_per_week})"
    if bootable_kernels < min_kernels:
        return False, f"insufficient bootable kernels ({bootable_kernels}<{min_kernels})"
    return True, "reboot approved by policy and safety guards"


def host_preflight(
    env: dict[str, str],
    policy: dict[str, Any],
    *,
    get_json: Callable[[str, dict[str, str] | None, float], Any] | None = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    pf = policy.get("preflight", {})
    paths_cfg = policy.get("paths", {})
    timeout = float(pf.get("api_timeout_seconds", 8))

    # Optional mount guard when paths are explicitly configured
    data_dir = str(paths_cfg.get("data_dir") or "")
    media_dir = str(paths_cfg.get("media_dir") or "")
    if data_dir and media_dir:
        guard = StorageGuard(
            data_dir=data_dir,
            media_dir=media_dir,
            canary_name=str(paths_cfg.get("canary_name") or ".mount_ok"),
            require_separate_device=bool(paths_cfg.get("require_separate_device", True)),
        )
        ok_m, errs_m = guard.verify_integrity()
        if not ok_m:
            reasons.extend(errs_m)

    min_root = int(pf.get("min_root_free_gib", 10)) * 1024**3
    min_boot = int(pf.get("min_boot_free_mib", 512)) * 1024**2
    if shutil.disk_usage("/").free < min_root:
        reasons.append("insufficient free space on /")
    boot_p = "/boot" if os.path.ismount("/boot") else "/"
    if shutil.disk_usage(boot_p).free < min_boot:
        reasons.append(f"insufficient free space on {boot_p}")

    for unit in pf.get("forbidden_systemd_units", []):
        unit_s = str(unit).strip()
        if not unit_s:
            continue
        en = subprocess.run(["systemctl", "is-enabled", unit_s], text=True, capture_output=True)
        ac = subprocess.run(["systemctl", "is-active", unit_s], text=True, capture_output=True)
        if en.stdout.strip() == "enabled" or ac.stdout.strip() == "active":
            reasons.append(f"forbidden systemd unit active/enabled: {unit_s}")

    if pf.get("require_jellyfin_idle", False):
        jf_url = str(pf.get("jellyfin_url") or env.get("JELLYFIN_URL") or "").rstrip("/")
        jf_key = env.get("JELLYFIN_API_KEY", "")
        if not jf_url or not jf_key:
            reasons.append("jellyfin preflight enabled but jellyfin_url/JELLYFIN_API_KEY missing")
        else:
            fetcher = get_json or (lambda u, h, t: HttpClient().get_json(u, headers=h, timeout=t, max_retries=0))
            try:
                sessions = fetcher(
                    f"{jf_url}/Sessions",
                    {"Authorization": f'MediaBrowser Token="{jf_key}"'},
                    timeout,
                )
                if count_active_streams(sessions) > 0:
                    reasons.append("jellyfin playback active")
            except Exception as exc:
                reasons.append(f"jellyfin API check failed: {type(exc).__name__}")

    return len(reasons) == 0, reasons


def save_json_atomic(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def count_bootable_kernels() -> int:
    if not shutil.which("dpkg-query"):
        return 0
    out = subprocess.check_output(
        ["dpkg-query", "-W", "-f=${Status} ${Package}\n", "linux-image-[0-9]*"],
        text=True,
        timeout=10,
    )
    return sum(1 for ln in out.splitlines() if ln.startswith("install ok installed "))


def cmd_postboot_verify(policy: dict[str, Any], state_dir: Path) -> int:
    sentinel = state_dir / "postboot-pending"
    if not sentinel.is_file():
        return 0
    pb = policy.get("postboot", {})
    checks = pb.get("health_checks", [])
    failures: list[str] = []
    timeout = int(pb.get("wait_timeout_seconds", 180))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        failures = []
        for check in checks:
            url = str(check.get("url", ""))
            expected = set(int(c) for c in check.get("expected_codes", [200]))
            status, _, _ = HttpClient().request("GET", url, timeout=5.0, max_retries=0)
            if status not in expected:
                failures.append(f"{url}: status={status}")
        if not failures:
            break
        time.sleep(5)
    sentinel.unlink(missing_ok=True)
    print(json.dumps({"postboot_ok": len(failures) == 0, "failures": failures}, indent=2))
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Optional host OS maintenance helper (dry-run by default).")
    parser.add_argument("--policy", type=Path, default=POLICY_DEFAULT)
    parser.add_argument("--env-file", type=Path, default=ENV_DEFAULT)
    parser.add_argument("--state-dir", type=Path, default=STATE_DIR_DEFAULT)
    parser.add_argument("--status-file", type=Path, default=STATUS_FILE_DEFAULT)
    parser.add_argument("--lock-file", type=Path, default=LOCK_DEFAULT)
    parser.add_argument("--dry-run", action="store_true", help="Read-only plan only (default).")
    parser.add_argument("--apply", action="store_true", help="Opt-in: apply updates if policy enables them.")
    parser.add_argument("--allow-reboot", action="store_true", help="Opt-in: allow reboot if policy enables it.")
    parser.add_argument("--postboot-verify", action="store_true")
    args = parser.parse_args(argv)

    if not args.policy.is_file():
        print(f"ERROR: Policy file not found: {args.policy}", file=sys.stderr)
        return 1
    policy = json.loads(args.policy.read_text(encoding="utf-8"))
    env = load_env(args.env_file)

    if args.postboot_verify:
        return cmd_postboot_verify(policy, args.state_dir)

    dry_run = (not args.apply) or args.dry_run
    if not dry_run and not bool(policy.get("host_updates_enabled", False)):
        print("ERROR: Policy has host_updates_enabled=false; refusing --apply (fail-closed).", file=sys.stderr)
        return 1

    args.lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(args.lock_file, "w", encoding="utf-8") as lfh:
        try:
            fcntl.flock(lfh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("ERROR: Another host maintenance run holds the lock.", file=sys.stderr)
            return 2

        result: dict[str, Any] = {
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "dry_run": dry_run,
            "status": "ok",
            "apt": {},
            "reboot_triggered": False,
            "notes": [],
        }

        ok_win, msg_win = in_window(dt.datetime.now(dt.timezone.utc), policy)
        if not dry_run and not ok_win:
            result["status"] = "deferred"
            result["notes"].append(msg_win)
            print(json.dumps(result, indent=2))
            return 0

        pf_ok, pf_reasons = host_preflight(env, policy)
        if not pf_ok:
            result["status"] = "deferred"
            result["notes"].extend(pf_reasons)
            print(json.dumps(result, indent=2))
            return 0 if dry_run else 1

        if not shutil.which("apt-get"):
            result["status"] = "unsupported"
            result["notes"].append("apt-get not available on this OS")
            print(json.dumps(result, indent=2))
            return 0 if dry_run else 1

        if not dry_run:
            subprocess.run(["apt-get", "update", "-qq"], check=True, timeout=180)

        plan_ok, inst_cmd, sim, skipped = plan_safe_apt_upgrade(
            policy,
            run_sim=lambda cmd: subprocess.check_output(cmd, text=True, timeout=60),
        )
        result["apt"] = {
            "ok": sim.ok,
            "upgraded": sim.upgraded,
            "new": sim.newly_installed,
            "removed": sim.to_remove,
            "skipped_third_party": skipped,
            "reasons": sim.reasons,
        }
        if not plan_ok:
            result["status"] = "blocked"
            result["notes"].extend(sim.reasons)
            print(json.dumps(result, indent=2))
            return 1 if not dry_run else 0

        if not dry_run and inst_cmd is not None:
            run_env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
            subprocess.run(inst_cmd, env=run_env, check=True, timeout=1200)

        state_path = args.state_dir / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
        tz_name = str(policy.get("timezone", "UTC"))
        week = current_iso_week(dt.datetime.now(dt.timezone.utc), tz_name)
        can_rb, rb_reason = should_reboot_now(
            reboot_required=Path("/var/run/reboot-required").is_file(),
            reboot_enabled=bool(policy.get("reboot", {}).get("enabled", False)),
            allow_reboot_flag=bool(args.allow_reboot),
            inside_window=ok_win,
            postboot_pending_exists=(args.state_dir / "postboot-pending").is_file(),
            state=state,
            now_week=week,
            max_per_week=int(policy.get("reboot", {}).get("max_reboots_per_iso_week", 1)),
            bootable_kernels=count_bootable_kernels(),
            min_kernels=int(policy.get("preflight", {}).get("min_bootable_kernels", 2)),
        )
        result["notes"].append(f"reboot: {rb_reason}")

        if can_rb and not dry_run:
            prev_week = state.get("last_reboot_iso_week")
            state["reboots_this_week"] = (int(state.get("reboots_this_week", 0)) + 1) if prev_week == week else 1
            state["last_reboot_iso_week"] = week
            save_json_atomic(state_path, state, 0o600)
            save_json_atomic(
                args.state_dir / "postboot-pending",
                {"pre_boot_id": read_boot_id(), "timestamp": result["timestamp"]},
                0o600,
            )
            result["reboot_triggered"] = True
            save_json_atomic(args.status_file, result, 0o600)
            notifier = WebhookNotifier(
                env.get("NOTIFY_WEBHOOK_URL", ""),
                notify_format=env.get("NOTIFY_FORMAT", "generic"),
                source="host_maintenance",
                card_style=env.get("DISCORD_CARD_STYLE", "modern"),
            )
            if notifier.enabled:
                notifier.send("Host Maintenance Reboot Triggered", result["notes"], severity="warn")
            subprocess.run(["systemctl", "reboot"], check=True, timeout=30)
            return 0

        if not dry_run:
            save_json_atomic(args.status_file, result, 0o600)
        print(json.dumps(result, indent=2))
        return 0


if __name__ == "__main__":
    sys.exit(main())
