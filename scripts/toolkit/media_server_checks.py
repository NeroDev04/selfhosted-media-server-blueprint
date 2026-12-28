"""Read-only Jellyfin helper checks (playability and active session inspection)."""

from __future__ import annotations

from typing import Any, Optional

MIN_RUNTIME_TICKS = 10_000_000          # 1 second
MIN_MEDIA_SIZE_BYTES = 10 * 1024 * 1024  # 10 MiB


def eligible_human_users(
    users: Any,
    *,
    excluded_usernames: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Filter active non-service Jellyfin user accounts."""
    if not isinstance(users, list):
        return []
    excluded_lower = {u.strip().lower() for u in excluded_usernames}
    out: list[dict[str, Any]] = []
    for user in users:
        if not isinstance(user, dict) or not user.get("Id"):
            continue
        if (user.get("Policy") or {}).get("IsDisabled"):
            continue
        name = str(user.get("Name") or "").strip().lower()
        if name in excluded_lower:
            continue
        out.append(user)
    return out


def media_playable(
    item: Optional[dict[str, Any]],
    *,
    min_runtime_ticks: int = MIN_RUNTIME_TICKS,
    min_size_bytes: int = MIN_MEDIA_SIZE_BYTES,
    require_codec: bool = False,
) -> bool:
    """Return True if a Jellyfin item metadata record describes a playable video file."""
    if not isinstance(item, dict):
        return False
    if str(item.get("LocationType", "")).lower() == "virtual":
        return False

    sources = item.get("MediaSources") or []
    if not isinstance(sources, list) or not sources:
        return False
    primary = sources[0] if isinstance(sources[0], dict) else {}
    streams = primary.get("MediaStreams") or item.get("MediaStreams") or []
    if not isinstance(streams, list):
        return False

    runtime_ticks = int(item.get("RunTimeTicks") or primary.get("RunTimeTicks") or 0)
    size_bytes = int(primary.get("Size") or 0)
    if runtime_ticks < min_runtime_ticks or size_bytes < min_size_bytes:
        return False

    return any(
        isinstance(s, dict)
        and str(s.get("Type", "")).lower() == "video"
        and int(s.get("Width") or 0) > 0
        and int(s.get("Height") or 0) > 0
        and (not require_codec or bool(str(s.get("Codec") or "").strip()))
        for s in streams
    )


def count_active_streams(sessions: Any) -> int:
    """Count active playback sessions from Jellyfin /Sessions response."""
    if not isinstance(sessions, list):
        raise ValueError("Expected list from Jellyfin /Sessions")
    return sum(1 for s in sessions if isinstance(s, dict) and s.get("NowPlayingItem"))


SAB_ACTIVE_POSTPROC_STATES: frozenset[str] = frozenset(
    {"extracting", "repairing", "verifying", "moving", "running", "queued", "fetching"}
)


def count_sab_active_postproc(history_payload: Any) -> int:
    """Count active SABnzbd post-processing jobs from mode=history JSON (fail-closed)."""
    if not isinstance(history_payload, dict) or not isinstance(history_payload.get("history"), dict):
        raise ValueError("Expected history object from SABnzbd mode=history")
    slots = history_payload["history"].get("slots")
    if not isinstance(slots, list):
        raise ValueError("Expected history.slots list from SABnzbd mode=history")
    return sum(
        1
        for slot in slots
        if isinstance(slot, dict)
        and str(slot.get("status") or "").strip().lower() in SAB_ACTIVE_POSTPROC_STATES
    )
