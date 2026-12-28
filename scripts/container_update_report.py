#!/usr/bin/env python3
"""Read-only container image update report and optional weekly digest helper.

Strictly read-only with respect to Docker and docker-compose.yml:
  - Never modifies docker-compose.yml, never pulls images, never restarts containers.
  - Supports configurable architecture filtering ('auto', 'amd64', 'arm64', 'any').
  - Optional webhook digest is sent ONLY when --send-digest is explicitly passed
    AND NOTIFY_WEBHOOK_URL is configured locally.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from typing import Any, Callable
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit.http_client import HttpClient  # noqa: E402
from toolkit.media_server_checks import count_active_streams  # noqa: E402
from toolkit.notify import WebhookNotifier  # noqa: E402
from toolkit.storage import StorageGuard, disk_free_bytes  # noqa: E402

BAD_TAG_TOKENS = (
    "nightly",
    "develop",
    "beta",
    "alpha",
    "rc",
    "unstable",
    "edge",
    "pr-",
    "arm64",
    "arm32",
    "amd64-",
    "version-",
    "main",
    "dev",
    "test",
)
UNPINNED_TAGS = frozenset({"latest", "stable", "current", "release"})

TAG_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)(?:\.(?P<patch>\d+))?(?:\.(?P<build>\d+))?"
    r"(?P<variant>[a-z]+\d+)?(?:-ls(?P<ls>\d+))?$"
)


@dataclasses.dataclass(frozen=True)
class ParsedTag:
    raw: str
    major: int
    minor: int
    patch: int
    build: int
    variant: str
    ls: int

    @property
    def app_tuple(self) -> tuple[int, int, int, int, str]:
        return (self.major, self.minor, self.patch, self.build, self.variant)


def parse_stable_tag(tag: str) -> ParsedTag | None:
    """Parse a concrete stable image tag; return None for beta/unpinned/unknown tags."""
    if not tag or "@" in tag:
        return None
    stripped = tag.strip()
    low = stripped.lower()
    if low in UNPINNED_TAGS or any(tok in low for tok in BAD_TAG_TOKENS):
        return None
    m = TAG_RE.match(stripped)
    if not m:
        return None
    return ParsedTag(
        raw=stripped,
        major=int(m.group("major")),
        minor=int(m.group("minor")),
        patch=int(m.group("patch") or 0),
        build=int(m.group("build") or 0),
        variant=m.group("variant") or "",
        ls=int(m.group("ls") or 0),
    )


def classify_tag_upgrade(current_tag: str, candidate_tag: str) -> str:
    """Classify upgrade conservatively: invalid/downgrade/same/rebuild/patch/minor/major."""
    cur = parse_stable_tag(current_tag)
    cand = parse_stable_tag(candidate_tag)
    if cur is None or cand is None or cur.variant != cand.variant:
        return "invalid"
    if cand.raw == cur.raw or (cand.app_tuple == cur.app_tuple and cand.ls == cur.ls):
        return "same"
    if cand.major > cur.major:
        return "major"
    if cand.major < cur.major:
        return "downgrade"
    if cand.minor > cur.minor:
        return "minor"
    if cand.minor < cur.minor:
        return "downgrade"
    if cand.app_tuple == cur.app_tuple:
        return "rebuild" if cand.ls > cur.ls else "downgrade"
    if (cand.patch, cand.build) > (cur.patch, cur.build):
        return "patch"
    return "downgrade"


def select_best_candidate(current_tag: str, available_tags: list[str]) -> tuple[str | None, str]:
    """Select the highest stable candidate matching current variant."""
    cur = parse_stable_tag(current_tag)
    if cur is None:
        return None, "invalid"
    best: ParsedTag | None = None
    best_key = (cur.major, cur.minor, cur.patch, cur.build, cur.ls)
    for tag in available_tags:
        parsed = parse_stable_tag(tag)
        if parsed is None or parsed.variant != cur.variant:
            continue
        key = (parsed.major, parsed.minor, parsed.patch, parsed.build, parsed.ls)
        if key > best_key:
            best_key = key
            best = parsed
    if best is None:
        return None, "same"
    return best.raw, classify_tag_upgrade(current_tag, best.raw)


def resolve_registry_arch(setting: str = "auto") -> str:
    low = (setting or "auto").strip().lower()
    if low != "auto":
        return low
    mach = platform.machine().lower()
    mapping = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    return mapping.get(mach, "any")


def load_env(env_path: Path) -> dict[str, str]:
    """Load simple KEY=VALUE pairs from an env file (never prints values)."""
    env: dict[str, str] = {}
    if not env_path.is_file():
        return env
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip("'\"")
    return env


def in_maintenance_window(now: dt.datetime, window_cfg: dict[str, Any]) -> tuple[bool, str]:
    tz = ZoneInfo(str(window_cfg.get("timezone", "UTC")))
    local = now.astimezone(tz)
    expected_wd = int(window_cfg.get("weekday", 6))
    start_m = int(window_cfg.get("start_hour", 4)) * 60 + int(window_cfg.get("start_minute", 0))
    cutoff_m = int(window_cfg.get("cutoff_hour", 6)) * 60 + int(window_cfg.get("cutoff_minute", 0))
    cur_m = local.hour * 60 + local.minute
    if local.weekday() != expected_wd:
        return False, f"outside maintenance day (weekday={local.weekday()}, expected={expected_wd})"
    if cur_m < start_m:
        return False, f"before maintenance window ({local.strftime('%H:%M %Z')})"
    if cur_m >= cutoff_m:
        return False, f"after maintenance window cutoff ({local.strftime('%H:%M %Z')})"
    return True, f"inside window ({local.strftime('%H:%M %Z')})"


def find_busy_processes(proc_lines: list[str]) -> list[str]:
    """Detect concurrent backup, maintenance, or package-manager processes."""
    busy: list[str] = []
    my_pid = str(os.getpid())
    patterns = (
        "backup_configs.sh",
        "restore_from_backup.sh",
        "docker_maintenance.sh",
        "host_maintenance.py",
        "mediaserver-host-maintenance",
        "update_stack.py",
        "apt-get",
        "/usr/bin/apt ",
        "/usr/bin/dpkg",
        "unattended-upgrade ",
    )
    for raw in proc_lines:
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        pid, cmd = parts[0], parts[1]
        if pid == my_pid or "unattended-upgrade-shutdown" in cmd or "container_update_report.py" in cmd:
            continue
        if any(p in cmd for p in patterns):
            busy.append(cmd[:120])
    return busy


def read_mem_available_mib(meminfo_path: Path = Path("/proc/meminfo")) -> int | None:
    try:
        for line in meminfo_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


@dataclasses.dataclass
class PreflightResult:
    ok: bool
    reasons: list[str]


def run_preflight(
    env: dict[str, str],
    cfg: dict[str, Any],
    *,
    get_json: Callable[[str, dict[str, str] | None, float], Any] | None = None,
    list_procs: Callable[[], list[str]] | None = None,
    mount_check: Callable[[], tuple[bool, list[str]]] | None = None,
    mem_available_mib: Callable[[], int | None] | None = None,
    free_bytes_fn: Callable[[str], int | None] = disk_free_bytes,
) -> PreflightResult:
    """Fail-closed preflight check covering mounts, RAM, disk, busy procs, and optional Jellyfin."""
    reasons: list[str] = []
    pf = cfg.get("preflight", {})
    paths_cfg = cfg.get("paths", {})
    timeout = float(pf.get("api_timeout_seconds", 8))

    if mount_check is None:
        data_dir = str(paths_cfg.get("data_dir") or env.get("DATA_ROOT") or "")
        media_dir = str(paths_cfg.get("media_dir") or env.get("MEDIA_DIR") or "")
        if data_dir and media_dir:
            guard = StorageGuard(
                data_dir=data_dir,
                media_dir=media_dir,
                canary_name=str(paths_cfg.get("canary_name") or ".mount_ok"),
                require_separate_device=bool(paths_cfg.get("require_separate_device", True)),
            )
            mount_check = guard.verify_integrity
    if mount_check is not None:
        ok_m, errs_m = mount_check()
        if not ok_m:
            reasons.extend(f"mount: {e}" for e in errs_m)

    mem = (mem_available_mib or read_mem_available_mib)()
    min_mem = int(pf.get("min_mem_available_mib", 512))
    if mem is None:
        reasons.append("memory: MemAvailable unreadable")
    elif mem < min_mem:
        reasons.append(f"memory: {mem} MiB available (< {min_mem} MiB)")

    root_free = free_bytes_fn("/")
    min_root_b = int(pf.get("min_root_free_gib", 5)) * 1024**3
    if root_free is None:
        reasons.append("disk /: unreadable")
    elif root_free < min_root_b:
        reasons.append(f"disk /: {root_free // (1024**3)} GiB free")

    boot_path = "/boot" if os.path.ismount("/boot") else "/"
    boot_free = free_bytes_fn(boot_path)
    min_boot_b = int(pf.get("min_boot_free_mib", 256)) * 1024**2
    if boot_free is None:
        reasons.append(f"disk {boot_path}: unreadable")
    elif boot_free < min_boot_b:
        reasons.append(f"disk {boot_path}: {boot_free // (1024**2)} MiB free")

    if list_procs is None:
        def _default_ps() -> list[str]:
            out = subprocess.check_output(["ps", "-eo", "pid,args"], text=True, timeout=5)
            return out.splitlines()[1:]
        list_procs = _default_ps
    try:
        busy = find_busy_processes(list_procs())
        if busy:
            reasons.append(f"busy process(es) active ({len(busy)}): {busy[0]}")
    except Exception as exc:
        reasons.append(f"process check failed: {type(exc).__name__}")

    if pf.get("require_jellyfin_idle", False):
        jf_url = str(pf.get("jellyfin_url") or env.get("JELLYFIN_URL") or "http://127.0.0.1:8096").rstrip("/")
        jf_key = env.get("JELLYFIN_API_KEY", "")
        if not jf_key:
            reasons.append("jellyfin: JELLYFIN_API_KEY missing while require_jellyfin_idle=true")
        else:
            def _default_jf_get(url: str, hdrs: dict[str, str] | None, t_sec: float) -> Any:
                st, _ct, raw_b, err = HttpClient().request_raw(
                    "GET",
                    url,
                    headers=hdrs,
                    timeout=t_sec,
                    allow_redirects=False,
                    disable_proxy=True,
                )
                if err is not None or st != 200:
                    raise RuntimeError(err or f"HTTP {st}")
                return json.loads(raw_b)

            fetcher = get_json or _default_jf_get
            try:
                sessions = fetcher(
                    f"{jf_url}/Sessions",
                    {"Authorization": f'MediaBrowser Token="{jf_key}"'},
                    timeout,
                )
                active = count_active_streams(sessions)
                if active > 0:
                    reasons.append(f"jellyfin: {active} active playback session(s)")
            except Exception as exc:
                reasons.append(f"jellyfin API check failed: {type(exc).__name__}")

    return PreflightResult(ok=len(reasons) == 0, reasons=reasons)


def extract_compose_image(compose_text: str, service: str, env_vars: dict[str, str] | None = None) -> str | None:
    """Extract the image string for a service from docker-compose.yml (handles ${VAR:-default})."""
    in_services = False
    in_svc = False
    raw_image: str | None = None
    for line in compose_text.splitlines():
        if re.match(r"^services:\s*$", line):
            in_services = True
            continue
        if in_services and re.match(r"^[A-Za-z0-9_-]+:", line):
            in_services = False
            in_svc = False
            continue
        if not in_services:
            continue
        if re.match(rf"^  {re.escape(service)}:\s*$", line):
            in_svc = True
            continue
        if in_svc and re.match(r"^  [A-Za-z0-9_-]+:", line):
            in_svc = False
            continue
        if in_svc:
            m = re.match(r"^\s+image:\s*(\S+)\s*$", line)
            if m:
                raw_image = m.group(1)
                break
    if raw_image is None:
        return None
    env_lookup = env_vars or {}
    m_var = re.fullmatch(r"\$\{([A-Za-z0-9_]+):-([^}]+)\}", raw_image)
    if m_var:
        key, default = m_var.group(1), m_var.group(2)
        return env_lookup.get(key) or default
    return raw_image


def fetch_dockerhub_stable_tags(hub_repo: str, *, arch: str = "any", timeout: float = 12.0) -> list[str]:
    """Query Docker Hub v2 tags API (read-only) and filter by target architecture."""
    url = f"https://hub.docker.com/v2/repositories/{hub_repo}/tags/?page_size=40&ordering=last_updated"
    data = HttpClient(user_agent="mediaserver-template-report/1.0").get_json(url, timeout=timeout, max_retries=1)
    tags: list[str] = []
    for entry in (data or {}).get("results", []):
        name = str(entry.get("name", ""))
        if parse_stable_tag(name) is None:
            continue
        if arch == "any":
            tags.append(name)
            continue
        imgs = entry.get("images") or []
        if any(i.get("architecture") == arch and i.get("os") == "linux" for i in imgs):
            tags.append(name)
    return tags


def collect_diun_pending(
    pending_path: Path,
    *,
    excluded_tokens: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], int]:
    """Read and deduplicate Diun JSONL entries (fault-tolerant)."""
    if not pending_path.is_file():
        return [], 0
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    bad_lines = 0
    for raw in pending_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if not isinstance(obj, dict) or not obj.get("image"):
                bad_lines += 1
                continue
        except json.JSONDecodeError:
            bad_lines += 1
            continue
        image = str(obj["image"])
        if any(tok and tok in image for tok in excluded_tokens):
            continue
        digest = str(obj.get("digest", ""))
        key = str(obj.get("key") or f"{image}|{digest}")
        if key in seen:
            continue
        seen.add(key)
        entries.append({"key": key, "image": image, "status": str(obj.get("status", "update")), "digest": digest})
    return entries, bad_lines


def run_weekly_digest(
    *,
    pending_path: Path,
    state_path: Path,
    notifier: WebhookNotifier,
    timezone_name: str = "UTC",
    excluded_tokens: tuple[str, ...] = (),
    now: dt.datetime | None = None,
    send_digest: bool = False,
) -> dict[str, Any]:
    """Prepare (and only with send_digest=True send) one deduplicated weekly update digest."""
    tz = ZoneInfo(timezone_name)
    cur_now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
    year, week, _ = cur_now.isocalendar()
    iso_week = f"{year}-W{week:02d}"

    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            state = {}

    entries, bad_lines = collect_diun_pending(pending_path, excluded_tokens=excluded_tokens)
    sent_keys = set(state.get("sent_keys", [])) if state.get("last_sent_iso_week") == iso_week else set()
    new_entries = [e for e in entries if e["key"] not in sent_keys]

    if not new_entries and bad_lines == 0:
        return {
            "action": "suppressed" if entries else "no_updates",
            "iso_week": iso_week,
            "sent": False,
            "pending_count": len(entries),
            "bad_lines": bad_lines,
        }

    lines = [f"Week: {iso_week}", f"Pending updates: {len(new_entries)}"]
    for item in new_entries[:15]:
        lines.append(f"- {item['image']} ({item['status']})")
    if bad_lines > 0:
        lines.append(f"Ignored malformed JSONL lines: {bad_lines}")

    severity = "warn" if bad_lines > 0 else "info"
    if not send_digest or not notifier.enabled:
        return {
            "action": "dry_run",
            "iso_week": iso_week,
            "sent": False,
            "lines": lines,
            "pending_count": len(new_entries),
            "bad_lines": bad_lines,
        }

    ok, reason = notifier.send("Weekly Container Update Digest", lines, severity=severity)
    if not ok:
        return {
            "action": "send_failed",
            "reason": reason,
            "iso_week": iso_week,
            "sent": False,
        }

    new_state = {
        "last_sent_iso_week": iso_week,
        "sent_keys": sorted(sent_keys | {e["key"] for e in new_entries}),
        "last_sent_at": cur_now.isoformat(),
    }
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(new_state, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, state_path)

    return {
        "action": "sent",
        "iso_week": iso_week,
        "sent": True,
        "pending_count": len(new_entries),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only container update report (no auto-updates).")
    parser.add_argument("--project-dir", type=Path, default=SCRIPT_DIR.parent)
    parser.add_argument("--policy", type=Path, default=None)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true", help="Read-only check (always read-only for containers).")
    parser.add_argument("--check-registries", action="store_true", help="Query Docker Hub API for newer tags.")
    parser.add_argument("--weekly-digest", action="store_true", help="Evaluate deduplicated Diun digest.")
    parser.add_argument("--pending-file", type=Path, default=None)
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--send-digest", action="store_true", help="Opt-in: send digest via NOTIFY_WEBHOOK_URL.")
    args = parser.parse_args(argv)

    project_dir = args.project_dir.resolve()
    policy_path = args.policy or (project_dir / "host" / "maintenance" / "container-policy.example.json")
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    env_path = args.env_file or (project_dir / ".env")
    env = {**load_env(env_path), **{k: v for k, v in os.environ.items() if k.startswith(("JELLYFIN_", "NOTIFY_", "DISCORD_CARD_", "DATA_", "MEDIA_"))}}

    tz_name = str(policy.get("timezone") or env.get("TIMEZONE") or "UTC")
    notifier = WebhookNotifier(
        env.get("NOTIFY_WEBHOOK_URL", ""),
        notify_format=env.get("NOTIFY_FORMAT", "generic"),
        source="container_update_report",
        card_style=env.get("DISCORD_CARD_STYLE", "modern"),
    )

    if args.weekly_digest:
        pending = args.pending_file or (project_dir / "runtime" / "config" / "diun" / "pending-updates.jsonl")
        state = args.state_file or (project_dir / "runtime" / "backups" / "digest-state.json")
        excluded = tuple(str(x) for x in policy.get("excluded_update_tokens", []))
        result = run_weekly_digest(
            pending_path=pending,
            state_path=state,
            notifier=notifier,
            timezone_name=tz_name,
            excluded_tokens=excluded,
            send_digest=args.send_digest and not args.dry_run,
        )
        print(json.dumps(result, indent=2))
        return 0 if result["action"] != "send_failed" else 1

    compose_path = project_dir / "docker-compose.yml"
    if not compose_path.is_file():
        print(f"ERROR: docker-compose.yml not found in {project_dir}", file=sys.stderr)
        return 1

    lock_dir = project_dir / "runtime" / "backups"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / ".update-report.lock"
    report: dict[str, Any] = {
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "read_only": True,
        "registry_arch": resolve_registry_arch(str(policy.get("registry_arch", "auto"))),
        "preflight_ok": False,
        "preflight_reasons": [],
        "checked": 0,
        "notify_only": [],
        "errors": [],
    }

    with open(lock_file, "w", encoding="utf-8") as lfh:
        try:
            fcntl.flock(lfh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("ERROR: Another update report run holds the lock.", file=sys.stderr)
            return 2

        pf = run_preflight(env, policy)
        report["preflight_ok"] = pf.ok
        report["preflight_reasons"] = pf.reasons

        compose_text = compose_path.read_text(encoding="utf-8")
        arch = report["registry_arch"]
        for svc, svc_cfg in policy.get("services", {}).items():
            if svc_cfg.get("policy") in ("local_build", "tools_stopped"):
                continue
            cur_image = extract_compose_image(compose_text, svc, env)
            if not cur_image or "@" in cur_image:
                report["notify_only"].append(f"{svc}: digest-pinned or unset (manual review)")
                continue
            if not args.check_registries:
                report["notify_only"].append(f"{svc}: {cur_image} (registry check skipped)")
                continue
            if svc_cfg.get("registry") != "dockerhub":
                report["notify_only"].append(f"{svc}: manual check ({svc_cfg.get('registry')})")
                continue
            prefix = str(svc_cfg.get("compose_prefix", ""))
            if not cur_image.startswith(prefix):
                report["notify_only"].append(f"{svc}: image prefix mismatch ({cur_image})")
                continue
            cur_tag = cur_image[len(prefix):]
            report["checked"] += 1
            try:
                tags = fetch_dockerhub_stable_tags(str(svc_cfg["hub_repo"]), arch=arch)
                cand, kind = select_best_candidate(cur_tag, tags)
            except Exception as exc:
                report["errors"].append(f"{svc}: registry query failed ({type(exc).__name__})")
                continue
            if cand and kind not in ("same", "downgrade"):
                report["notify_only"].append(f"{svc}: {cur_tag} -> {cand} ({kind}, manual)")

    print(json.dumps(report, indent=2))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
