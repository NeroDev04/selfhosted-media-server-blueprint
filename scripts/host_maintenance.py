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
import tempfile
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from container_update_report import find_busy_processes  # noqa: E402
from toolkit.http_client import HttpClient, sanitize_text  # noqa: E402
from toolkit.media_server_checks import count_active_streams, count_sab_active_postproc  # noqa: E402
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

    only_untrusted = (
        full_sim.to_remove == 0
        and bool(full_sim.untrusted_packages)
        and all(r.startswith("Untrusted APT origin(s):") for r in full_sim.reasons)
    )
    if not only_untrusted:
        return False, None, full_sim, []
    if not full_sim.trusted_packages:
        clean_sim = dataclasses.replace(full_sim, ok=True, upgraded=0, newly_installed=0, reasons=[])
        return True, None, clean_sim, full_sim.untrusted_packages

    targeted_sim_cmd = ["apt-get", "-s", "install", "--only-upgrade", "--no-install-recommends", *full_sim.trusted_packages]
    targeted_sim = parse_apt_simulation(run_sim(targeted_sim_cmd), trusted, new_re, allow_removals=allow_rem)
    if not targeted_sim.ok:
        return False, None, targeted_sim, full_sim.untrusted_packages

    targeted_real_cmd = [*real_base, "install", "--only-upgrade", *full_sim.trusted_packages]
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


def _strict_get_json(url: str, headers: dict[str, str] | None, timeout: float) -> Any:
    status, _ctype, body, err = HttpClient(user_agent="mediaserver-host-maintenance/1.0").request_raw(
        "GET",
        url,
        headers=headers,
        timeout=timeout,
        allow_redirects=False,
        disable_proxy=True,
    )
    if err is not None or status != 200:
        raise RuntimeError(err or f"HTTP {status}")
    return json.loads(body)


def host_preflight(
    env: dict[str, str],
    policy: dict[str, Any],
    *,
    get_json: Callable[[str, dict[str, str] | None, float], Any] | None = None,
    list_procs: Callable[[], list[str]] | None = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    pf = policy.get("preflight", {})
    paths_cfg = policy.get("paths", {})
    timeout = float(pf.get("api_timeout_seconds", 8))

    # Concurrent backup / maintenance / apt / dpkg / update_stack processes (fail-closed)
    if list_procs is None:
        def _default_ps() -> list[str]:
            out = subprocess.check_output(["ps", "-eo", "pid,args"], text=True, timeout=5)
            return out.splitlines()[1:]
        list_procs = _default_ps
    try:
        busy = find_busy_processes(list_procs())
        if busy:
            reasons.append(f"concurrent maintenance/package process active: {sanitize_text(busy[0])[:80]}")
    except Exception as exc:
        reasons.append(f"process check failed: {type(exc).__name__}")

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
    try:
        if shutil.disk_usage("/").free < min_root:
            reasons.append("insufficient free space on /")
    except OSError as exc:
        reasons.append(f"disk check failed on /: {type(exc).__name__}")
    boot_p = "/boot" if os.path.ismount("/boot") else "/"
    try:
        if shutil.disk_usage(boot_p).free < min_boot:
            reasons.append(f"insufficient free space on {boot_p}")
    except OSError as exc:
        reasons.append(f"disk check failed on {boot_p}: {type(exc).__name__}")

    if shutil.which("dpkg"):
        try:
            dp = subprocess.run(["dpkg", "--audit"], text=True, capture_output=True, timeout=15)
            if dp.returncode != 0 or dp.stdout.strip():
                reasons.append("dpkg --audit reported pending/broken packages")
        except (OSError, subprocess.SubprocessError) as exc:
            reasons.append(f"dpkg --audit failed: {type(exc).__name__}")

    for unit in pf.get("forbidden_systemd_units", []):
        unit_s = str(unit).strip()
        if not unit_s:
            continue
        try:
            en = subprocess.run(["systemctl", "is-enabled", unit_s], text=True, capture_output=True, timeout=10)
            ac = subprocess.run(["systemctl", "is-active", unit_s], text=True, capture_output=True, timeout=10)
            if en.stdout.strip() == "enabled" or ac.stdout.strip() == "active":
                reasons.append(f"forbidden systemd unit active/enabled: {unit_s}")
        except (OSError, subprocess.SubprocessError) as exc:
            reasons.append(f"systemd unit check failed for {unit_s}: {type(exc).__name__}")

    fetcher = get_json or _strict_get_json

    if pf.get("require_jellyfin_idle", False):
        jf_url = str(pf.get("jellyfin_url") or env.get("JELLYFIN_URL") or "").rstrip("/")
        jf_key = env.get("JELLYFIN_API_KEY", "").strip()
        if not jf_url or not jf_key:
            reasons.append("jellyfin preflight enabled but jellyfin_url/JELLYFIN_API_KEY missing")
        else:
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

    if pf.get("require_sabnzbd_idle", False):
        sab_url = str(pf.get("sabnzbd_url") or env.get("SABNZBD_URL") or "").rstrip("/")
        sab_key = env.get("SABNZBD_API_KEY", "").strip()
        if not sab_url or not sab_key:
            reasons.append("sabnzbd preflight enabled but sabnzbd_url/SABNZBD_API_KEY missing")
        else:
            try:
                q = fetcher(f"{sab_url}/api?mode=queue&output=json&apikey={sab_key}", None, timeout)
                q_obj = q.get("queue") if isinstance(q, dict) else None
                if not isinstance(q_obj, dict) or not isinstance(q_obj.get("slots"), list):
                    reasons.append("sabnzbd queue response invalid")
                else:
                    q_status = str(q_obj.get("status") or "").strip().lower()
                    if len(q_obj["slots"]) > 0 or (q_status and q_status not in ("idle", "paused")):
                        reasons.append("sabnzbd queue active")
                hist = fetcher(f"{sab_url}/api?mode=history&limit=10&output=json&apikey={sab_key}", None, timeout)
                if count_sab_active_postproc(hist) > 0:
                    reasons.append("sabnzbd post-processing active")
            except Exception as exc:
                reasons.append(f"sabnzbd API check failed: {type(exc).__name__}")

    for svc_label, cfg_flag, url_key, env_url_key, api_env_key in (
        ("radarr", "require_radarr_idle", "radarr_url", "RADARR_URL", "RADARR_API_KEY"),
        ("sonarr", "require_sonarr_idle", "sonarr_url", "SONARR_URL", "SONARR_API_KEY"),
    ):
        if not pf.get(cfg_flag, False):
            continue
        svc_url = str(pf.get(url_key) or env.get(env_url_key) or "").rstrip("/")
        svc_key = env.get(api_env_key, "").strip()
        if not svc_url or not svc_key:
            reasons.append(f"{svc_label} preflight enabled but {url_key}/{api_env_key} missing")
            continue
        try:
            q = fetcher(f"{svc_url}/api/v3/queue?pageSize=20", {"X-Api-Key": svc_key}, timeout)
            total = q.get("totalRecords") if isinstance(q, dict) else None
            if not isinstance(total, int) or isinstance(total, bool) or total < 0:
                reasons.append(f"{svc_label} queue response invalid")
            elif total > 0:
                reasons.append(f"{svc_label} queue/import active")
        except Exception as exc:
            reasons.append(f"{svc_label} API check failed: {type(exc).__name__}")

    return len(reasons) == 0, reasons


def save_json_atomic(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to overwrite symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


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


def cmd_postboot_verify(
    policy: dict[str, Any],
    state_dir: Path,
    *,
    env: dict[str, str] | None = None,
    boot_id_fn: Callable[[], str] = read_boot_id,
    http_client: HttpClient | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    sentinel = state_dir / "postboot-pending"
    if sentinel.is_symlink():
        print(json.dumps({"postboot_ok": False, "failures": ["postboot-pending sentinel is a symlink (refused)"]}, indent=2))
        return 1
    if not sentinel.is_file():
        return 0
    try:
        meta = json.loads(sentinel.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            raise ValueError("sentinel is not a JSON object")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"postboot_ok": False, "failures": [f"postboot-pending unreadable: {type(exc).__name__}"]}, indent=2))
        return 1

    pre_boot_id = str(meta.get("pre_boot_id") or "").strip()
    cur_boot_id = str(boot_id_fn() or "").strip()
    if pre_boot_id and cur_boot_id and cur_boot_id == pre_boot_id:
        print(json.dumps({"postboot_ok": False, "failures": ["boot_id unchanged — no reboot detected"]}, indent=2))
        return 1

    pb = policy.get("postboot", {})
    paths_cfg = policy.get("paths", {})
    checks = pb.get("health_checks", [])
    expected_n = int(pb.get("expected_running_containers", 0))
    forbidden = {str(x).strip() for x in (pb.get("forbidden_running_containers") or []) if str(x).strip()}
    timeout = int(pb.get("wait_timeout_seconds", 180))
    client = http_client or HttpClient(user_agent="mediaserver-postboot/1.0")
    deadline = time.monotonic() + max(0, timeout)

    failures: list[str] = []
    while True:
        failures = []
        if expected_n > 0 or forbidden:
            if not shutil.which("docker"):
                failures.append("docker CLI unavailable for container check")
            else:
                try:
                    ps_out = subprocess.check_output(["docker", "ps", "--format", "{{.Names}}"], text=True, timeout=10)
                    running = {ln.strip() for ln in ps_out.splitlines() if ln.strip()}
                    if expected_n > 0 and len(running) < expected_n:
                        failures.append(f"running containers {len(running)} < expected {expected_n}")
                    bad_running = sorted(running & forbidden)
                    if bad_running:
                        failures.append(f"forbidden running container(s): {', '.join(bad_running)}")
                except (OSError, subprocess.SubprocessError) as exc:
                    failures.append(f"docker ps failed: {type(exc).__name__}")
        for check in checks:
            url = str(check.get("url", ""))
            expected = set(int(c) for c in check.get("expected_codes", [200]))
            status, _ctype, _body, err = client.request_raw(
                "GET",
                url,
                timeout=5.0,
                allow_redirects=False,
                disable_proxy=True,
            )
            if err is not None or status not in expected:
                failures.append(f"{url}: status={status}")
        if not failures or time.monotonic() >= deadline:
            break
        sleep_fn(5)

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
            failures.extend(errs_m)

    if shutil.which("dpkg"):
        try:
            dp = subprocess.run(["dpkg", "--audit"], text=True, capture_output=True, timeout=15)
            if dp.returncode != 0 or dp.stdout.strip():
                failures.append("dpkg --audit reported pending/broken packages")
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(f"dpkg --audit failed: {type(exc).__name__}")

    if shutil.which("systemctl"):
        try:
            sf = subprocess.run(["systemctl", "--failed", "--no-legend", "--plain"], text=True, capture_output=True, timeout=10)
            if sf.returncode != 0:
                failures.append(f"systemctl --failed exit {sf.returncode}")
            elif sf.stdout.strip():
                failures.append(f"failed systemd unit(s): {sf.stdout.strip().splitlines()[0][:80]}")
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(f"systemctl --failed error: {type(exc).__name__}")

    result = {
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "postboot_ok": len(failures) == 0,
        "boot_id": cur_boot_id,
        "failures": failures,
    }
    try:
        save_json_atomic(state_dir / "last-postboot-result.json", result, 0o600)
        sentinel.unlink(missing_ok=True)
    except OSError as exc:
        result["postboot_ok"] = False
        result["failures"].append(f"result persistence failed: {type(exc).__name__}")

    if env:
        notifier = WebhookNotifier(
            env.get("NOTIFY_WEBHOOK_URL", ""),
            notify_format=env.get("NOTIFY_FORMAT", "generic"),
            source="host_maintenance",
            card_style=env.get("DISCORD_CARD_STYLE", "modern"),
        )
        if notifier.enabled:
            notifier.send(
                "Host Post-Boot Verification OK" if result["postboot_ok"] else "Host Post-Boot Verification Failed",
                result["failures"][:5] or ["All configured post-boot checks passed."],
                severity="info" if result["postboot_ok"] else "error",
            )

    print(json.dumps(result, indent=2))
    return 0 if result["postboot_ok"] else 1


def _emit_host_alert(env: dict[str, str], title: str, lines: list[str], *, severity: str) -> None:
    notifier = WebhookNotifier(
        env.get("NOTIFY_WEBHOOK_URL", ""),
        notify_format=env.get("NOTIFY_FORMAT", "generic"),
        source="host_maintenance",
        card_style=env.get("DISCORD_CARD_STYLE", "modern"),
    )
    if notifier.enabled:
        notifier.send(title, lines[:6], severity=severity)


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

    if args.policy.is_symlink() or not args.policy.is_file():
        print(f"ERROR: Policy file missing or symlink: {args.policy}", file=sys.stderr)
        return 1
    try:
        policy = json.loads(args.policy.read_text(encoding="utf-8"))
        if not isinstance(policy, dict):
            raise ValueError("policy must be a JSON object")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: Policy file unreadable ({type(exc).__name__}): {args.policy}", file=sys.stderr)
        return 1
    env = load_env(args.env_file)

    if args.postboot_verify:
        return cmd_postboot_verify(policy, args.state_dir, env=env)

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

        def _finish(code: int, *, alert_title: str = "", alert_severity: str = "error") -> int:
            if not dry_run:
                try:
                    save_json_atomic(args.status_file, result, 0o600)
                except OSError as exc:
                    result["notes"].append(f"status write failed: {type(exc).__name__}")
                if alert_title:
                    _emit_host_alert(env, alert_title, result["notes"] or [result["status"]], severity=alert_severity)
            print(json.dumps(result, indent=2))
            return code

        ok_win, msg_win = in_window(dt.datetime.now(dt.timezone.utc), policy)
        if not dry_run and not ok_win:
            result["status"] = "deferred"
            result["notes"].append(msg_win)
            return _finish(0)

        pf_ok, pf_reasons = host_preflight(env, policy)
        if not pf_ok:
            result["status"] = "deferred"
            result["notes"].extend(pf_reasons)
            return _finish(0 if dry_run else 1)

        if not shutil.which("apt-get"):
            result["status"] = "unsupported"
            result["notes"].append("apt-get not available on this OS")
            return _finish(0 if dry_run else 1)

        if not dry_run:
            try:
                subprocess.run(["apt-get", "update", "-qq"], check=True, timeout=180)
            except (OSError, subprocess.SubprocessError) as exc:
                result["status"] = "failed"
                result["notes"].append(f"apt-get update failed: {type(exc).__name__}")
                return _finish(1, alert_title="Host Maintenance Failed")

        try:
            plan_ok, inst_cmd, sim, skipped = plan_safe_apt_upgrade(
                policy,
                run_sim=lambda cmd: subprocess.check_output(cmd, text=True, timeout=60),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            result["status"] = "failed"
            result["notes"].append(f"apt-get simulation failed: {type(exc).__name__}")
            return _finish(1, alert_title="Host Maintenance Failed")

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
            return _finish(1 if not dry_run else 0, alert_title="Host Maintenance Blocked" if not dry_run else "")

        if not dry_run and inst_cmd is not None:
            # Re-verify idle state immediately before installing packages (TOCTOU guard)
            pf_ok2, pf_r2 = host_preflight(env, policy)
            if not pf_ok2:
                result["status"] = "deferred"
                result["notes"].extend(pf_r2)
                return _finish(0)
            run_env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
            try:
                subprocess.run(inst_cmd, env=run_env, check=True, timeout=1200)
            except (OSError, subprocess.SubprocessError) as exc:
                result["status"] = "failed"
                result["notes"].append(f"apt-get install failed: {type(exc).__name__}")
                return _finish(1, alert_title="Host Maintenance Failed")

        state_path = args.state_dir / "state.json"
        if state_path.is_symlink():
            result["status"] = "failed"
            result["notes"].append(f"state file is a symlink: {state_path}")
            return _finish(1, alert_title="Host Maintenance Failed")
        try:
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
            if not isinstance(state, dict):
                raise ValueError("state must be a JSON object")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            result["status"] = "failed"
            result["notes"].append(f"state file unreadable: {type(exc).__name__}")
            return _finish(1, alert_title="Host Maintenance Failed")

        tz_name = str(policy.get("timezone", "UTC"))
        week = current_iso_week(dt.datetime.now(dt.timezone.utc), tz_name)
        ok_win_now, msg_win_now = in_window(dt.datetime.now(dt.timezone.utc), policy)
        try:
            kernels = count_bootable_kernels()
        except (OSError, subprocess.SubprocessError) as exc:
            kernels = 0
            result["notes"].append(f"kernel count check failed: {type(exc).__name__}")
        can_rb, rb_reason = should_reboot_now(
            reboot_required=Path("/var/run/reboot-required").is_file(),
            reboot_enabled=bool(policy.get("reboot", {}).get("enabled", False)),
            allow_reboot_flag=bool(args.allow_reboot),
            inside_window=ok_win_now,
            postboot_pending_exists=(args.state_dir / "postboot-pending").is_file(),
            state=state,
            now_week=week,
            max_per_week=int(policy.get("reboot", {}).get("max_reboots_per_iso_week", 1)),
            bootable_kernels=kernels,
            min_kernels=int(policy.get("preflight", {}).get("min_bootable_kernels", 2)),
        )
        result["notes"].append(f"reboot: {rb_reason}" if ok_win_now else f"reboot: {msg_win_now}")

        if can_rb and not dry_run:
            # Re-verify idle state immediately before triggering reboot (TOCTOU guard)
            pf_rb, pf_rb_r = host_preflight(env, policy)
            if not pf_rb:
                result["notes"].append(f"reboot deferred: {'; '.join(pf_rb_r)}")
                return _finish(0)
            prev_week = state.get("last_reboot_iso_week")
            state["reboots_this_week"] = (int(state.get("reboots_this_week", 0)) + 1) if prev_week == week else 1
            state["last_reboot_iso_week"] = week
            try:
                save_json_atomic(state_path, state, 0o600)
                save_json_atomic(
                    args.state_dir / "postboot-pending",
                    {"pre_boot_id": read_boot_id(), "timestamp": result["timestamp"]},
                    0o600,
                )
            except OSError as exc:
                result["status"] = "failed"
                result["notes"].append(f"reboot state persistence failed: {type(exc).__name__}")
                return _finish(1, alert_title="Host Maintenance Failed")
            result["reboot_triggered"] = True
            try:
                save_json_atomic(args.status_file, result, 0o600)
            except OSError:
                pass
            _emit_host_alert(env, "Host Maintenance Reboot Triggered", result["notes"], severity="warn")
            try:
                subprocess.run(["systemctl", "reboot"], check=True, timeout=30)
            except (OSError, subprocess.SubprocessError) as exc:
                result["reboot_triggered"] = False
                result["status"] = "failed"
                result["notes"].append(f"systemctl reboot failed: {type(exc).__name__}")
                return _finish(1, alert_title="Host Maintenance Reboot Failed")
            return 0

        return _finish(0)


if __name__ == "__main__":
    sys.exit(main())
