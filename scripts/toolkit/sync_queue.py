"""Queue monitoring, dynamic bandwidth throttle planning, tuning diff, and access audit."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
from typing import Any, Optional

from .sync_config import SyncSettings

TIER_UNLIMITED = 0
TIER_MODERATE = 1
TIER_HEAVY = 2

DEFAULT_SAB_MISC_BASE: tuple[tuple[str, str], ...] = (
    ("pause_on_post_processing", "1"),
    ("direct_unpack", "0"),
    ("direct_unpack_threads", "1"),
    ("cache_limit", "128M"),
)


@dataclass(frozen=True)
class SessionState:
    any_active: bool = False
    remote_active: bool = False
    video_transcode: bool = False


@dataclass(frozen=True)
class ThrottleDecision:
    tier: int
    limit: str
    reason: str


def read_proc_stat(path: str = "/proc/stat") -> Optional[tuple[int, ...]]:
    """Read cumulative CPU counters from Linux /proc/stat (None if unavailable)."""
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("cpu "):
                    parts = line.split()[1:]
                    if len(parts) >= 5:
                        return tuple(int(p) for p in parts)
                    return None
    except (OSError, ValueError):
        return None
    return None


def compute_cpu_iowait(prev: Optional[tuple[int, ...]], curr: Optional[tuple[int, ...]]) -> tuple[Optional[float], Optional[float]]:
    """Compute (cpu_busy_pct, iowait_pct) between two /proc/stat snapshots."""
    if not prev or not curr or len(prev) < 5 or len(curr) < 5:
        return None, None
    deltas = [c - p for p, c in zip(prev, curr)]
    total = sum(deltas)
    if total <= 0 or any(d < 0 for d in deltas):
        return None, None
    idle = deltas[3]
    iowait = deltas[4]
    busy_pct = max(0.0, min(100.0, ((total - idle - iowait) / total) * 100.0))
    iowait_pct = max(0.0, min(100.0, (iowait / total) * 100.0))
    return round(busy_pct, 1), round(iowait_pct, 1)


_RFC1918_AND_ULA = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_local_ip(raw_endpoint: Any, extra_local_cidrs: tuple[str, ...] = ()) -> bool:
    text = str(raw_endpoint or "").strip()
    if not text:
        return True
    if text.startswith("["):
        end = text.find("]")
        if end != -1:
            text = text[1:end]
    elif text.count(":") == 1:
        text = text.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    if addr.is_loopback or addr.is_link_local:
        return True
    if any(addr in net for net in _RFC1918_AND_ULA if addr.version == net.version):
        return True
    for raw_net in extra_local_cidrs:
        try:
            net = ipaddress.ip_network(raw_net, strict=False)
            if addr.version == net.version and addr in net:
                return True
        except ValueError:
            continue
    return False


def classify_jellyfin_sessions(
    sessions: Optional[list[dict[str, Any]]],
    *,
    extra_local_cidrs: tuple[str, ...] = (),
) -> SessionState:
    """Classify active, remote, and video-transcoding playback sessions."""
    if not isinstance(sessions, list):
        return SessionState()
    any_active = False
    remote_active = False
    video_transcode = False
    for sess in sessions:
        if not isinstance(sess, dict) or not sess.get("NowPlayingItem"):
            continue
        any_active = True
        if not _is_local_ip(sess.get("RemoteEndPoint"), extra_local_cidrs):
            remote_active = True
        trans = sess.get("TranscodingInfo") or {}
        if isinstance(trans, dict) and trans.get("IsVideoDirect") is False:
            video_transcode = True
    return SessionState(any_active=any_active, remote_active=remote_active, video_transcode=video_transcode)


def plan_throttle_tier(
    current_tier: int,
    sessions: SessionState,
    cpu_pct: Optional[float],
    iowait_pct: Optional[float],
    settings: SyncSettings,
) -> ThrottleDecision:
    """Determine downloader bandwidth tier with hysteresis (never mutates API itself)."""
    cpu_val = cpu_pct if cpu_pct is not None else 0.0
    io_val = iowait_pct if iowait_pct is not None else 0.0

    if sessions.video_transcode:
        return ThrottleDecision(TIER_HEAVY, settings.sab_throttle_heavy_limit, "active_video_transcode")
    if cpu_val >= settings.throttle_cpu_critical or io_val >= settings.throttle_iowait_critical:
        return ThrottleDecision(TIER_HEAVY, settings.sab_throttle_heavy_limit, "critical_host_load")
    if sessions.remote_active:
        return ThrottleDecision(TIER_MODERATE, settings.sab_throttle_moderate_limit, "active_remote_stream")
    if cpu_val >= settings.throttle_cpu_high or io_val >= settings.throttle_iowait_high:
        return ThrottleDecision(TIER_MODERATE, settings.sab_throttle_moderate_limit, "elevated_host_load")

    # Release hysteresis to prevent oscillation
    if current_tier > TIER_UNLIMITED and cpu_val > settings.throttle_cpu_low:
        return ThrottleDecision(TIER_MODERATE, settings.sab_throttle_moderate_limit, "cooldown_hysteresis")
    return ThrottleDecision(TIER_UNLIMITED, "", "idle")


def desired_sab_misc_config(current: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Return version-aware safe SABnzbd misc parameters (read-before-write target)."""
    if "par2_threads" in current and "par_option" not in current:
        return DEFAULT_SAB_MISC_BASE + (("par2_threads", "2"),)
    return DEFAULT_SAB_MISC_BASE + (("par_option", "-m128 -t2"),)


def _matches_value(live_val: Any, target_val: str) -> bool:
    if live_val is None:
        return False
    if target_val in ("0", "1"):
        norm = "1" if str(live_val).strip().lower() in ("1", "true", "yes") else "0"
        return norm == target_val
    return str(live_val).strip() == target_val.strip()


def compute_tuning_diff(current: Optional[dict[str, Any]]) -> dict[str, str]:
    """Return minimal key->value changes needed for SABnzbd tuning (empty if synchronized)."""
    if not isinstance(current, dict):
        return {}
    targets = desired_sab_misc_config(current)
    return {
        key: value
        for key, value in targets
        if not _matches_value(current.get(key), value)
    }


def audit_user_access(
    users: Optional[list[dict[str, Any]]],
    *,
    excluded_usernames: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Read-only audit flagging non-service accounts with EnableAllFolders or IsAdministrator."""
    if not isinstance(users, list):
        return {"ok": False, "error": "users_data_missing", "findings": []}
    excluded_l = {u.strip().lower() for u in excluded_usernames}
    findings: list[str] = []
    for user in users:
        if not isinstance(user, dict):
            continue
        name = str(user.get("Name") or "unknown")
        if name.strip().lower() in excluded_l:
            continue
        policy = user.get("Policy") or {}
        if policy.get("IsDisabled"):
            continue
        if policy.get("EnableAllFolders"):
            findings.append(f"user '{name}' has EnableAllFolders=true (review least-privilege access)")
        if policy.get("IsAdministrator"):
            findings.append(f"user '{name}' has IsAdministrator=true (confirm intentional)")
    return {"ok": True, "checked": len(users), "findings": findings}
