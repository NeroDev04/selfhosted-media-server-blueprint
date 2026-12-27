#!/usr/bin/env python3
"""Guided English setup wizard for Self-Hosted Media Server Blueprint.

Safety guarantees:
  - Defaults strictly to dry-run (no files written, no directories created).
  - Never prompts for, accepts, or logs real API keys, passwords, or tokens.
  - Never calls sudo, never installs system files, never launches containers.
  - Writes .env (mode 0600) only when --write-env is passed AND confirmed
    (or --yes is explicitly supplied for automated runs).
  - Refuses to overwrite an existing .env without --force-overwrite.
"""

from __future__ import annotations

import argparse
import grp
import os
from pathlib import Path
import platform
import shutil
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

OPTIONAL_PROFILES: tuple[tuple[str, str], ...] = (
    ("media-management", "Radarr, Sonarr, Bazarr (empty configs, loopback only)"),
    ("usenet", "SABnzbd, Prowlarr (authorized Usenet sources configured locally)"),
    ("requests", "Seerr request frontend (unpatched upstream image)"),
    ("retention", "Maintainerr retention rules engine (read-only media mount)"),
    ("quality-profiles", "Recyclarr v9 server/sync container (requires local RECYCLARR_API_KEY)"),
    ("automation", "media-sync daemon (dry-run & proposal-only by default)"),
    ("monitoring", "socket-proxy (GET-only), Beszel, Beszel Agent, Dozzle"),
    ("updates", "socket-proxy + Diun read-only update collector"),
    ("autoheal", "Label opt-in autoheal (mounts Docker socket RW - review SECURITY.md)"),
    ("remote-cloudflare", "Cloudflare Tunnel outbound connector (token required)"),
    ("remote-tailscale", "Tailscale userspace node (no default tailnet values)"),
    ("proxy", "Caddy reverse proxy (loopback default; adapts to own domain/TLS)"),
    ("tools", "code-server browser IDE (loopback only, password mandatory)"),
)

GPU_OVERLAYS: dict[str, str] = {
    "none": "",
    "intel": "compose/gpu-intel.yml",
    "vaapi": "compose/gpu-vaapi-generic.yml",
    "nvidia": "compose/gpu-nvidia.yml",
}


def detect_host_environment(
    *,
    meminfo_path: Path = Path("/proc/meminfo"),
    dri_path: Path = Path("/dev/dri"),
    docker_sock: Path = Path("/var/run/docker.sock"),
    nvidia_path: Path = Path("/dev/nvidia0"),
) -> dict[str, Any]:
    """Read-only detection of hardware, OS, IDs, storage headroom, and optional GPU paths."""
    mem_mib: int | None = None
    try:
        for line in meminfo_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                mem_mib = int(line.split()[1]) // 1024
                break
    except (OSError, ValueError, IndexError):
        mem_mib = None

    free_gib: float | None = None
    try:
        free_gib = round(shutil.disk_usage("/").free / (1024 ** 3), 1)
    except OSError:
        free_gib = None

    docker_gid = ""
    try:
        if docker_sock.exists():
            docker_gid = str(os.stat(docker_sock).st_gid)
    except OSError:
        pass

    video_gid = ""
    render_gid = ""
    try:
        video_gid = str(grp.getgrnam("video").gr_gid)
    except KeyError:
        pass
    try:
        render_gid = str(grp.getgrnam("render").gr_gid)
    except KeyError:
        pass

    dri_devices: list[str] = []
    if dri_path.is_dir():
        try:
            dri_devices = sorted(p.name for p in dri_path.iterdir())
        except OSError:
            dri_devices = []

    return {
        "os": platform.system(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
        "mem_total_mib": mem_mib,
        "root_free_gib": free_gib,
        "puid": os.getuid(),
        "pgid": os.getgid(),
        "docker_gid": docker_gid,
        "video_gid": video_gid,
        "render_gid": render_gid,
        "dri_devices": dri_devices,
        "nvidia_device": nvidia_path.exists(),
        "docker_available": bool(shutil.which("docker")),
        "ffprobe_available": bool(shutil.which("ffprobe")),
    }


def _nearest_existing_parent(raw_path: str) -> Path | None:
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = (Path.cwd() / p)
    cur = p
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent
    return cur


def detect_storage_separation(data_root: str, media_dir: str) -> tuple[bool | None, str]:
    """Compare filesystem device IDs for DATA_ROOT and MEDIA_DIR (read-only)."""
    d_par = _nearest_existing_parent(data_root)
    m_par = _nearest_existing_parent(media_dir)
    if d_par is None or m_par is None:
        return None, "unable to resolve parent paths"
    try:
        d_dev = os.stat(d_par).st_dev
        m_dev = os.stat(m_par).st_dev
    except OSError as exc:
        return None, f"stat failed ({type(exc).__name__})"
    if d_dev != m_dev:
        return True, f"distinct devices ({d_par} dev={d_dev} vs {m_par} dev={m_dev})"
    return False, f"same device ({d_par} and {m_par} share dev={d_dev})"


def recommend_hardware_tier(mem_total_mib: int | None) -> str:
    """Choose a conservative resource tier from total host RAM."""
    if mem_total_mib is None or mem_total_mib < 8192:
        return "compact"
    if mem_total_mib < 24576:
        return "balanced"
    return "performance"


def recommend_gpu_overlay(dri_devices: list[str], nvidia_device: bool = False) -> str:
    """Suggest an optional GPU overlay based on visible device nodes."""
    if nvidia_device:
        return "nvidia"
    if any(d.startswith("renderD") for d in dri_devices):
        return "intel"
    return "none"


def recommend_service_limits(tier: str, cpu_count: int) -> dict[str, str]:
    """Return balanced per-service Compose memory/CPU overrides for a host tier."""
    c_half = f"{max(1.0, min(4.0, round(cpu_count * 0.5, 1))):.1f}"
    c_mod = f"{max(0.5, min(2.0, round(cpu_count * 0.25, 1))):.1f}"
    presets: dict[str, dict[str, str]] = {
        "compact": {
            "JELLYFIN_MEM_LIMIT": "1536m", "JELLYFIN_MEM_RESERVATION": "256m", "JELLYFIN_CPUS": c_half,
            "SABNZBD_MEM_LIMIT": "768m", "SABNZBD_MEM_RESERVATION": "128m", "SABNZBD_CPUS": c_mod,
            "RADARR_MEM_LIMIT": "768m", "RADARR_MEM_RESERVATION": "128m", "RADARR_CPUS": c_mod,
            "SONARR_MEM_LIMIT": "512m", "SONARR_MEM_RESERVATION": "96m", "SONARR_CPUS": c_mod,
            "PROWLARR_MEM_LIMIT": "256m", "PROWLARR_MEM_RESERVATION": "64m", "PROWLARR_CPUS": "0.5",
            "BAZARR_MEM_LIMIT": "256m", "BAZARR_MEM_RESERVATION": "64m", "BAZARR_CPUS": "0.5",
            "SEERR_MEM_LIMIT": "384m", "SEERR_MEM_RESERVATION": "96m", "SEERR_CPUS": "1.0",
            "MAINTAINERR_MEM_LIMIT": "384m", "MAINTAINERR_MEM_RESERVATION": "96m", "MAINTAINERR_CPUS": "0.5",
            "MEDIA_SYNC_MEM_LIMIT": "128m", "MEDIA_SYNC_MEM_RESERVATION": "32m", "MEDIA_SYNC_CPUS": "0.5",
            "CADDY_MEM_LIMIT": "128m", "CADDY_MEM_RESERVATION": "32m", "CADDY_CPUS": "0.5",
        },
        "balanced": {
            "JELLYFIN_MEM_LIMIT": "2048m", "JELLYFIN_MEM_RESERVATION": "256m", "JELLYFIN_CPUS": c_half,
            "SABNZBD_MEM_LIMIT": "1024m", "SABNZBD_MEM_RESERVATION": "128m", "SABNZBD_CPUS": "1.5",
            "RADARR_MEM_LIMIT": "1024m", "RADARR_MEM_RESERVATION": "128m", "RADARR_CPUS": "1.5",
            "SONARR_MEM_LIMIT": "768m", "SONARR_MEM_RESERVATION": "128m", "SONARR_CPUS": "1.5",
            "PROWLARR_MEM_LIMIT": "320m", "PROWLARR_MEM_RESERVATION": "64m", "PROWLARR_CPUS": "1.0",
            "BAZARR_MEM_LIMIT": "384m", "BAZARR_MEM_RESERVATION": "128m", "BAZARR_CPUS": "1.0",
            "SEERR_MEM_LIMIT": "384m", "SEERR_MEM_RESERVATION": "128m", "SEERR_CPUS": "1.5",
            "MAINTAINERR_MEM_LIMIT": "512m", "MAINTAINERR_MEM_RESERVATION": "96m", "MAINTAINERR_CPUS": "1.0",
            "MEDIA_SYNC_MEM_LIMIT": "128m", "MEDIA_SYNC_MEM_RESERVATION": "32m", "MEDIA_SYNC_CPUS": "0.5",
            "CADDY_MEM_LIMIT": "192m", "CADDY_MEM_RESERVATION": "48m", "CADDY_CPUS": "0.5",
        },
        "performance": {
            "JELLYFIN_MEM_LIMIT": "4096m", "JELLYFIN_MEM_RESERVATION": "512m", "JELLYFIN_CPUS": c_half,
            "SABNZBD_MEM_LIMIT": "2048m", "SABNZBD_MEM_RESERVATION": "256m", "SABNZBD_CPUS": "2.0",
            "RADARR_MEM_LIMIT": "1536m", "RADARR_MEM_RESERVATION": "256m", "RADARR_CPUS": "2.0",
            "SONARR_MEM_LIMIT": "1024m", "SONARR_MEM_RESERVATION": "192m", "SONARR_CPUS": "2.0",
            "PROWLARR_MEM_LIMIT": "512m", "PROWLARR_MEM_RESERVATION": "96m", "PROWLARR_CPUS": "1.0",
            "BAZARR_MEM_LIMIT": "512m", "BAZARR_MEM_RESERVATION": "128m", "BAZARR_CPUS": "1.0",
            "SEERR_MEM_LIMIT": "768m", "SEERR_MEM_RESERVATION": "192m", "SEERR_CPUS": "2.0",
            "MAINTAINERR_MEM_LIMIT": "768m", "MAINTAINERR_MEM_RESERVATION": "128m", "MAINTAINERR_CPUS": "1.0",
            "MEDIA_SYNC_MEM_LIMIT": "256m", "MEDIA_SYNC_MEM_RESERVATION": "64m", "MEDIA_SYNC_CPUS": "1.0",
            "CADDY_MEM_LIMIT": "256m", "CADDY_MEM_RESERVATION": "64m", "CADDY_CPUS": "1.0",
        },
    }
    return dict(presets.get(tier, presets["compact"]))


def render_env_content(template_text: str, overrides: dict[str, str]) -> str:
    """Apply key=value overrides onto .env.example while preserving comments and empty secrets."""
    out_lines: list[str] = []
    applied: set[str] = set()
    for line in template_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            out_lines.append(line)
            continue
        key, _val = line.split("=", 1)
        clean_key = key.strip()
        if clean_key in overrides:
            out_lines.append(f"{clean_key}={overrides[clean_key]}")
            applied.add(clean_key)
        else:
            out_lines.append(line)
    for key, val in overrides.items():
        if key not in applied:
            out_lines.append(f"{key}={val}")
    return "\n".join(out_lines) + "\n"


def build_internal_url_overrides(profiles: list[str]) -> dict[str, str]:
    """Return non-secret internal Docker service URLs matching selected profiles."""
    prof_set = set(profiles)
    urls: dict[str, str] = {}
    if "automation" in prof_set or "requests" in prof_set:
        urls["JELLYFIN_URL"] = "http://jellyfin:8096"
    if "media-management" in prof_set and "automation" in prof_set:
        urls["RADARR_URL"] = "http://radarr:7878"
        urls["SONARR_URL"] = "http://sonarr:8989"
    if "usenet" in prof_set and "automation" in prof_set:
        urls["SABNZBD_URL"] = "http://sabnzbd:8080"
    if "requests" in prof_set and "automation" in prof_set:
        urls["SEERR_URL"] = "http://seerr:5055"
    if "retention" in prof_set and "automation" in prof_set:
        urls["MAINTAINERR_URL"] = "http://maintainerr:6246"
    return urls


def build_compose_command(profiles: list[str], gpu_overlay: str) -> str:
    parts = ["docker compose", "-f docker-compose.yml"]
    if gpu_overlay and gpu_overlay in GPU_OVERLAYS and GPU_OVERLAYS[gpu_overlay]:
        parts.append(f"-f {GPU_OVERLAYS[gpu_overlay]}")
    for prof in profiles:
        parts.append(f"--profile {prof}")
    parts.append("up -d")
    return " ".join(parts)


def recommend_jellyfin_limits(mem_total_mib: int | None, cpu_count: int) -> tuple[str, str, str]:
    if mem_total_mib is None or mem_total_mib < 4096:
        mem_limit, mem_res = "1536m", "256m"
    elif mem_total_mib < 12288:
        mem_limit, mem_res = "2048m", "256m"
    else:
        mem_limit, mem_res = "4096m", "512m"
    cpus = f"{max(1.0, min(4.0, round(cpu_count * 0.5, 1))):.1f}"
    return mem_limit, mem_res, cpus


def _prompt(label: str, default: str) -> str:
    raw = input(f"{label} [{default}]: ").strip()
    return raw if raw else default


def _confirm(prompt: str) -> bool:
    raw = input(f"{prompt} [y/N]: ").strip().lower()
    return raw in ("y", "yes")


def run_wizard(args: argparse.Namespace) -> int:
    env_example = args.env_example.resolve()
    env_output = args.env_output.resolve()
    if not env_example.is_file():
        print(f"ERROR: .env.example not found at {env_example}", file=sys.stderr)
        return 1

    info = detect_host_environment()
    tier = recommend_hardware_tier(info["mem_total_mib"]) if args.tier == "auto" else args.tier
    limit_overrides = recommend_service_limits(tier, info["cpu_count"])
    mem_limit = limit_overrides["JELLYFIN_MEM_LIMIT"]
    mem_res = limit_overrides["JELLYFIN_MEM_RESERVATION"]
    cpus = limit_overrides["JELLYFIN_CPUS"]
    suggested_gpu = recommend_gpu_overlay(info["dri_devices"], bool(info.get("nvidia_device")))

    print("=== Self-Hosted Media Server Blueprint - Guided Setup Wizard ===")
    print(f"Detected host: {info['os']} / {info['machine']} | Python {info['python']}")
    print(f"CPU cores: {info['cpu_count']} | RAM: {info['mem_total_mib'] or 'unknown'} MiB | Free /: {info['root_free_gib'] or 'unknown'} GiB | Tier: {tier}")
    print(f"IDs: PUID={info['puid']} PGID={info['pgid']} DOCKER_GID={info['docker_gid'] or 'not-found'} video={info['video_gid'] or 'n/a'} render={info['render_gid'] or 'n/a'}")
    print(f"Docker CLI: {'yes' if info['docker_available'] else 'no'} | ffprobe: {'yes' if info['ffprobe_available'] else 'no'} | /dev/dri: {', '.join(info['dri_devices']) or 'none'} | Suggested GPU: {suggested_gpu}")
    print("NOTE: This wizard NEVER prompts for API keys, passwords, or tokens.")
    print("")

    timezone = args.timezone
    data_root = args.data_root
    media_dir = args.media_dir
    config_dir = args.config_dir
    transcode_dir = args.transcode_dir
    backup_dir = args.backup_dir
    detected_sep, sep_reason = detect_storage_separation(data_root, media_dir)
    if args.separate_device is None:
        separate_dev = "true" if (detected_sep is True or detected_sep is None) else "false"
        sep_note = f"auto ({sep_reason})"
    else:
        separate_dev = "true" if args.separate_device else "false"
        sep_note = "explicit flag"
    gpu_choice = args.gpu
    selected_profiles = [p.strip() for p in args.profiles.split(",") if p.strip()] if args.profiles else []

    if not args.non_interactive:
        timezone = _prompt("IANA timezone", timezone)
        config_dir = _prompt("CONFIG_DIR (persistent app data)", config_dir)
        data_root = _prompt("DATA_ROOT (canary & daemon state)", data_root)
        media_dir = _prompt("MEDIA_DIR (own/authorized media)", media_dir)
        transcode_dir = _prompt("TRANSCODE_DIR (temporary transcode cache)", transcode_dir)
        backup_dir = _prompt("BACKUP_DIR (local config backups)", backup_dir)
        detected_sep, sep_reason = detect_storage_separation(data_root, media_dir)
        default_sep = "true" if (detected_sep is True or detected_sep is None) else "false"
        sep_ans = _prompt(f"Require MEDIA_DIR to be a separate mounted device? ({sep_reason})", default_sep).lower()
        separate_dev = "true" if sep_ans in ("true", "yes", "1", "y") else "false"
        sep_note = "confirmed"
        print(f"\nGPU overlays: none, intel, vaapi, nvidia (suggested: {suggested_gpu})")
        gpu_choice = _prompt("Select GPU overlay", suggested_gpu if gpu_choice == "none" else gpu_choice).lower()
        if gpu_choice not in GPU_OVERLAYS:
            gpu_choice = "none"
        print("\nOptional Compose profiles (core Jellyfin is always enabled):")
        for name, desc in OPTIONAL_PROFILES:
            print(f"  - {name:18s} {desc}")
        raw_profs = _prompt("Comma-separated profiles to enable (blank for Jellyfin only)", ",".join(selected_profiles))
        valid_names = {p[0] for p in OPTIONAL_PROFILES}
        selected_profiles = [p.strip() for p in raw_profs.split(",") if p.strip() in valid_names]

    overrides: dict[str, str] = {
        "PUID": str(info["puid"]),
        "PGID": str(info["pgid"]),
        "TIMEZONE": timezone,
        "CONFIG_DIR": config_dir,
        "DATA_ROOT": data_root,
        "MEDIA_DIR": media_dir,
        "TRANSCODE_DIR": transcode_dir,
        "BACKUP_DIR": backup_dir,
        "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": separate_dev,
        **limit_overrides,
        "BIND_ADDRESS": "127.0.0.1",
        "MEDIA_SYNC_DRY_RUN": "true",
        "MEDIA_SYNC_RETENTION_DELETE_ENABLED": "false",
    }
    if info["video_gid"]:
        overrides["VIDEO_GID"] = info["video_gid"]
    if info["render_gid"]:
        overrides["RENDER_GID"] = info["render_gid"]
    if info["docker_gid"] and any(p in selected_profiles for p in ("monitoring", "updates")):
        overrides["DOCKER_GID"] = info["docker_gid"]
    overrides.update(build_internal_url_overrides(selected_profiles))

    rendered = render_env_content(env_example.read_text(encoding="utf-8"), overrides)
    compose_cmd = build_compose_command(selected_profiles, gpu_choice)

    print("\n=== Planned Safe Configuration ===")
    print(f"Target env file: {env_output}")
    print(f"Bind address:    127.0.0.1 (loopback only)")
    print(f"GPU overlay:     {gpu_choice} ({GPU_OVERLAYS[gpu_choice] or 'software transcoding'})")
    print(f"Profiles:        {', '.join(selected_profiles) if selected_profiles else 'none (Jellyfin core only)'}")
    print(f"Resource tier:   {tier} (Jellyfin mem={mem_limit}, res={mem_res}, cpus={cpus})")
    print(f"Separate device: {separate_dev} [{sep_note}]")
    print("Secrets:         ALL kept empty (enter locally in .env only!)")

    if not args.write_env:
        print("\n[DRY-RUN] No files were written or modified.")
        print("[DRY-RUN] Re-run with --write-env to save .env (chmod 600).")
    else:
        if env_output.exists() and not args.force_overwrite:
            print(f"ERROR: {env_output} already exists. Refusing to overwrite without --force-overwrite.", file=sys.stderr)
            return 1
        if not args.yes:
            if not sys.stdin.isatty():
                print("ERROR: Non-interactive stdin without --yes; refusing to write .env.", file=sys.stderr)
                return 1
            if not _confirm(f"Write configuration (empty secrets only) to {env_output} with mode 0600?"):
                print("Aborted.")
                return 0
        env_output.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(env_output), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        os.chmod(env_output, 0o600)
        print(f"Wrote {env_output} with permissions 0600.")

    print("\n=== Recommended Next Steps (Run Manually After Review) ===")
    print("  1. Review .env and add any needed API keys/tokens LOCALLY (never share .env).")
    prof_flag = f" --profiles {','.join(selected_profiles)}" if selected_profiles else ""
    print("  2. Preview directory setup: ./scripts/setup_host.sh --dry-run" + prof_flag)
    print("  3. Create directories & verify mount canaries (.mount_ok on mounted media disk).")
    print("  4. Run isolated checks:     ./scripts/run_tests.sh && docker compose config >/dev/null")
    print(f"  5. Start selected stack:    {compose_cmd}")
    print("  6. Wire services locally:   python3 scripts/bootstrap_stack.py --dry-run (or see FIRST_RUN.md)")
    print("  7. Check health (read-only): python3 scripts/healthcheck.py --data-dir " + data_root + " --media-dir " + media_dir)
    print("  8. Preview backup:          ./scripts/backup_configs.sh --dry-run")
    if "automation" in selected_profiles:
        print("  9. Preview media-sync:      python3 scripts/media_sync.py --mock-demo")
        print("     Optional opt-in modules (all default OFF; see .env.example):")
        print("       - Live Discord progress cards (MEDIA_SYNC_LIVE_CARDS_ENABLED=false)")
        print("       - Explicit access sync (copy templates/media-sync/access-map.example.json)")
        print("       - Collection/BoxSet policy (copy templates/media-sync/collections-policy.example.json)")
        print("       - Deletion/Seerr sync, unfound alerts, SAB queue control, force/orphan import, season quarantine/restore (scripts/season_quarantine.py), opt-in auto-retention (MEDIA_SYNC_ENABLE_AUTO_RETENTION=false), tuning apply")
    print("  10. Optional Jellyfin branding/CSS & dashboard settings (dry-run default):")
    print("      Copy templates/jellyfin/branding-profile.example.json, then run:")
    print("      python3 scripts/jellyfin_config.py --profile <LOCAL_PROFILE.json>")
    if "quality-profiles" in selected_profiles:
        print("  11. Recyclarr v9 (profile quality-profiles): set RECYCLARR_API_KEY (>=32 chars, openssl rand -hex 32) or RECYCLARR_API_KEY_FILE in 0600 .env; generate recyclarr.yml references via scripts/recyclarr_presets.py (restart recyclarr after YAML edits).")
    print("  12. Optional bare-metal Linux thermal unit template: host/systemd/cpu-thermal-limit.service.example")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Guided English setup wizard (dry-run by default).")
    parser.add_argument("--env-example", type=Path, default=REPO_ROOT / ".env.example")
    parser.add_argument("--env-output", type=Path, default=REPO_ROOT / ".env")
    parser.add_argument("--write-env", action="store_true", help="Write generated .env (chmod 600).")
    parser.add_argument("--force-overwrite", action="store_true", help="Allow overwriting an existing .env.")
    parser.add_argument("--non-interactive", action="store_true", help="Use defaults/flags without prompting.")
    parser.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt when using --write-env.")
    parser.add_argument("--timezone", default="UTC")
    parser.add_argument("--config-dir", default="./runtime/config")
    parser.add_argument("--data-root", default="./runtime/data")
    parser.add_argument("--media-dir", default="./runtime/media")
    parser.add_argument("--transcode-dir", default="./runtime/transcode")
    parser.add_argument("--backup-dir", default="./runtime/backups")
    parser.add_argument("--separate-device", action=argparse.BooleanOptionalAction, default=None, help="Auto-detect DATA_ROOT vs MEDIA_DIR device IDs when omitted.")
    parser.add_argument("--tier", choices=("auto", "compact", "balanced", "performance"), default="auto", help="Resource limit preset scaled to host RAM/CPU.")
    parser.add_argument("--gpu", choices=tuple(GPU_OVERLAYS.keys()), default="none")
    parser.add_argument("--profiles", default="", help="Comma-separated optional Compose profile names.")
    args = parser.parse_args(argv)
    return run_wizard(args)


if __name__ == "__main__":
    sys.exit(main())
