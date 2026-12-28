"""Opt-in Storage-Outage Scan Guard (Roadmap #6).

Reuses ``StorageGuard`` (no duplicate mount logic) to add:
  - Baseline mount/canary identity verification (``st_dev``, ``st_ino``,
    ``is_mount``, canary content SHA-256 prefix) catching silent fallback
    filesystems even when a stray canary file exists.
  - Partial-outage coverage across ``data_dir``, ``media_dir``, and any
    configured extra paths (``downloads_dir``, ``incomplete_dir``,
    ``season_quarantine_dir``).
  - Fail-closed state machine persisted atomically via ``JsonStore(0600)``:
      * ``healthy`` -> immediate ``outage`` on any error / I/O error
      * ``healthy`` -> ``manual_confirm_required`` on unexpected identity change
      * ``outage`` / ``stabilizing`` -> stays blocked until ``N`` consecutive
        stable healthy checks with re-verified matching identity
  - Exactly-once deduplicated outage / recovery / identity-change event cards
    per outage window (opt-in webhook emission controlled by caller).
  - Optional reversible pausing of ONLY Jellyfin 12's scheduled
    ``RefreshLibrary`` task triggers (live-verified round-trip via
    ``GET /ScheduledTasks`` + ``POST /ScheduledTasks/{id}/Triggers``).
    Original triggers are saved atomically (0600) BEFORE clearing to ``[]``
    and restored identically ONLY after full stabilization. Never stops
    global schedulers, services, or active playback streams.

Honest scope limitation (cannot be paused via this guard):
  - Jellyfin real-time ``LibraryMonitor`` (inotify) filesystem watches
  - Manual UI-initiated library scans
  - ``*arr`` internal scheduled disk rescans (Radarr/Sonarr expose no safe
    per-task trigger-pause API equivalent to Jellyfin)
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Callable, Optional

from .http_client import sanitize_text
from .storage import StorageGuard
from .sync_cards import build_event_card

STATUS_HEALTHY = "healthy"
STATUS_OUTAGE = "outage"
STATUS_STABILIZING = "stabilizing"
STATUS_MANUAL_CONFIRM = "manual_confirm_required"

ALERT_RETRY_BASE_SEC = 60.0
ALERT_RETRY_MAX_BACKOFF_SEC = 480.0
MAX_ALERT_RETRIES = 5
MAX_SENT_ALERT_KEYS = 16

_SCAN_GUARD_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "outage_title": "Storage Outage — Scan Guard Active",
        "outage_paused": "All Blueprint scans, refreshes, imports, and deletions are paused (fail-closed).",
        "reason_prefix": "Reason",
        "outage_recovery": "Recovery requires {cycles} consecutive healthy checks with verified mount identity.",
        "mismatch_title": "Mount Identity Changed — Manual Confirmation Required",
        "mismatch_desc": "Mount canary is readable, but device/inode/canary identity changed (possible fallback FS).",
        "diffs_prefix": "Diffs",
        "mismatch_confirm": "After verifying the real mount, confirm with MEDIA_SYNC_SCAN_GUARD_CONFIRM_IDENTITY_HASH={identity_hash}",
        "recovered_title": "Storage Recovered — Scan Guard Cleared",
        "recovered_verified": "Verified {cycles}/{cycles} consecutive healthy checks with matching mount identity.",
        "recovered_resumed": "Blueprint-triggered tasks resumed normally.",
        "recovered_triggers": " Restored Jellyfin RefreshLibrary task triggers.",
    },
    "de": {
        "outage_title": "Speicherausfall — Scan-Schutz aktiv",
        "outage_paused": "Alle Blueprint-Scans, Refreshes, Importe und Löschungen sind pausiert (Fail-closed).",
        "reason_prefix": "Ursache",
        "outage_recovery": "Die Wiederherstellung erfordert {cycles} aufeinanderfolgende erfolgreiche Prüfungen mit verifizierter Mount-Identität.",
        "mismatch_title": "Mount-Identität geändert — Manuelle Bestätigung erforderlich",
        "mismatch_desc": "Die Mount-Canary-Datei ist lesbar, aber Geräte-/Inode-/Canary-Identität hat sich geändert (mögliches Fallback-Dateisystem).",
        "diffs_prefix": "Abweichungen",
        "mismatch_confirm": "Nach Prüfung des echten Mounts bestätigen mit MEDIA_SYNC_SCAN_GUARD_CONFIRM_IDENTITY_HASH={identity_hash}",
        "recovered_title": "Speicher wiederhergestellt — Scan-Schutz aufgehoben",
        "recovered_verified": "{cycles}/{cycles} aufeinanderfolgende erfolgreiche Prüfungen mit übereinstimmender Mount-Identität bestätigt.",
        "recovered_resumed": "Durch Blueprint ausgelöste Aufgaben laufen regulär weiter.",
        "recovered_triggers": " Jellyfin-Trigger für RefreshLibrary wurden wiederhergestellt.",
    },
}


def _sg_texts(lang: str) -> dict[str, str]:
    return _SCAN_GUARD_STRINGS["de" if lang == "de" else "en"]


def default_scan_guard_state() -> dict[str, Any]:
    return {
        "status": STATUS_HEALTHY,
        "baseline_identity": None,
        "last_identity": None,
        "last_errors": [],
        "consecutive_stable": 0,
        "required_stable_cycles": 3,
        "outage_since": 0.0,
        "last_transition_at": 0.0,
        "alerted_outage_key": "",
        "alert_exhausted_key": "",
        "pending_alert": None,
        "sent_alert_keys": [],
        "pending_identity_confirm_hash": "",
        "jellyfin_refresh_backup": None,
    }


def _retry_backoff_sec(attempts: int) -> float:
    return min(ALERT_RETRY_MAX_BACKOFF_SEC, ALERT_RETRY_BASE_SEC * (2 ** min(3, max(0, attempts - 1))))


def _normalize_pending_alert(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    key = sanitize_text(str(raw.get("key") or "")).strip()[:128]
    ev_type = sanitize_text(str(raw.get("event_type") or "")).strip()[:48]
    card = raw.get("card")
    if not key or not ev_type or not isinstance(card, dict):
        return None
    raw_attempts = raw.get("attempts")
    if isinstance(raw_attempts, bool):
        attempts = 0
    else:
        try:
            attempts = max(0, min(MAX_ALERT_RETRIES, int(raw_attempts or 0)))
        except (TypeError, ValueError):
            attempts = 0
    raw_next = raw.get("next_retry_at")
    raw_created = raw.get("created_at")
    try:
        next_retry_at = float(raw_next) if (raw_next is not None and not isinstance(raw_next, bool)) else 0.0
    except (TypeError, ValueError):
        next_retry_at = 0.0
    try:
        created_at = float(raw_created) if (raw_created is not None and not isinstance(raw_created, bool)) else 0.0
    except (TypeError, ValueError):
        created_at = 0.0
    if not math.isfinite(next_retry_at):
        next_retry_at = 0.0
    if not math.isfinite(created_at):
        created_at = 0.0
    clean_card = {
        "kind": "event",
        "event_type": ev_type,
        "severity": sanitize_text(str(card.get("severity") or "info")).lower()[:16],
        "title": sanitize_text(str(card.get("title") or "Storage status"))[:256],
        "lines": [sanitize_text(str(line))[:512] for line in (card.get("lines") or [])[:8]],
    }
    return {
        "key": key,
        "event_type": ev_type,
        "card": clean_card,
        "attempts": attempts,
        "next_retry_at": next_retry_at,
        "created_at": created_at,
    }


def _normalize_state(raw: Optional[dict[str, Any]], required_stable: int) -> dict[str, Any]:
    base = default_scan_guard_state()
    if isinstance(raw, dict):
        for k in base:
            if k in raw:
                base[k] = raw[k]
    if base["status"] not in (STATUS_HEALTHY, STATUS_OUTAGE, STATUS_STABILIZING, STATUS_MANUAL_CONFIRM):
        base["status"] = STATUS_OUTAGE
    base["required_stable_cycles"] = max(1, int(required_stable))
    if not isinstance(base["last_errors"], list):
        base["last_errors"] = []
    try:
        base["consecutive_stable"] = max(0, int(base["consecutive_stable"] or 0))
    except (TypeError, ValueError):
        base["consecutive_stable"] = 0
    if not isinstance(base["alerted_outage_key"], str):
        base["alerted_outage_key"] = ""
    if not isinstance(base["alert_exhausted_key"], str):
        base["alert_exhausted_key"] = ""
    base["pending_alert"] = _normalize_pending_alert(base["pending_alert"])
    raw_sent = base["sent_alert_keys"]
    if isinstance(raw_sent, list):
        deduped: list[str] = []
        for item in raw_sent:
            if isinstance(item, str) and item and item not in deduped:
                deduped.append(item[:128])
        base["sent_alert_keys"] = deduped[-MAX_SENT_ALERT_KEYS:]
    else:
        base["sent_alert_keys"] = []
    return base


def _pop_due_pending_alert(state: dict[str, Any], now: float) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    """Return due pending alert while reserving its retry slot (zero flood on crash/restart).

    Delivery guarantee is intentionally at-least-once if the process crashes after
    an external webhook returns HTTP 2xx and before the atomic state file write completes.
    """
    pending = _normalize_pending_alert(state.get("pending_alert"))
    state["pending_alert"] = pending
    if pending is None:
        return [], False
    if pending["attempts"] >= MAX_ALERT_RETRIES:
        state["alert_exhausted_key"] = pending["key"]
        state["pending_alert"] = None
        return [], True
    if float(now) < pending["next_retry_at"]:
        return [], False
    pending["attempts"] += 1
    pending["next_retry_at"] = float(now) + _retry_backoff_sec(pending["attempts"])
    state["pending_alert"] = pending
    return [(pending["key"], dict(pending["card"]))], True


def _queue_transition_alert(
    state: dict[str, Any],
    key: str,
    card: dict[str, Any],
    now: float,
    *,
    track_delivery: bool,
) -> list[tuple[str, dict[str, Any]]]:
    """Queue a transition alert (replacing any stale pending alert) until delivery is confirmed."""
    ev_type = str(card.get("event_type") or "")
    if not track_delivery:
        state["pending_alert"] = None
        state["alert_exhausted_key"] = ""
        if ev_type in ("storage_outage", "storage_identity_mismatch"):
            if state.get("alerted_outage_key") == key:
                return []
            state["alerted_outage_key"] = key
        return [(key, card)]
    if (
        state.get("alerted_outage_key") == key
        or state.get("alert_exhausted_key") == key
        or key in (state.get("sent_alert_keys") or [])
    ):
        if isinstance(state.get("pending_alert"), dict) and state["pending_alert"].get("key") != key:
            state["pending_alert"] = None
        return []
    pending = _normalize_pending_alert(state.get("pending_alert"))
    if pending is None or pending["key"] != key:
        state["pending_alert"] = {
            "key": key[:128],
            "event_type": ev_type[:48],
            "card": dict(card),
            "attempts": 0,
            "next_retry_at": float(now),
            "created_at": float(now),
        }
        state["alert_exhausted_key"] = ""
    else:
        state["pending_alert"] = pending
    emitted, _dirty = _pop_due_pending_alert(state, now)
    return emitted


def record_scan_guard_alert_result(
    *,
    state: dict[str, Any],
    dedup_key: str,
    delivered: bool,
    persist_fn: Optional[Callable[[], Any]] = None,
) -> None:
    """Acknowledge or keep pending a Scan Guard alert based strictly on confirmed delivery.

    Stale acknowledgements for already-superseded keys are safely ignored.
    Never modifies protection status, recovery counters, or Jellyfin task backups.
    """
    pending = _normalize_pending_alert(state.get("pending_alert"))
    if pending is None or pending["key"] != dedup_key:
        return
    if delivered:
        ev_type = pending["event_type"]
        if ev_type in ("storage_outage", "storage_identity_mismatch"):
            state["alerted_outage_key"] = dedup_key
        elif ev_type == "storage_recovered":
            sent = list(state.get("sent_alert_keys") or [])
            if dedup_key not in sent:
                sent.append(dedup_key)
            state["sent_alert_keys"] = sent[-MAX_SENT_ALERT_KEYS:]
        state["pending_alert"] = None
        state["alert_exhausted_key"] = ""
    elif pending["attempts"] >= MAX_ALERT_RETRIES:
        state["alert_exhausted_key"] = dedup_key
        state["pending_alert"] = None
    else:
        state["pending_alert"] = pending
    if persist_fn is not None:
        persist_fn()


def compute_identity_hash(identity: dict[str, Any]) -> str:
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _identities_match(baseline: Optional[dict[str, Any]], current: dict[str, Any]) -> tuple[bool, list[str]]:
    if not isinstance(baseline, dict):
        return True, []
    diffs: list[str] = []
    for key in ("data_dir", "media_dir", "data_canary", "media_canary"):
        b_val = baseline.get(key)
        c_val = current.get(key)
        if b_val is None and c_val is None:
            continue
        if b_val != c_val:
            diffs.append(f"identity_mismatch:{key}")
    b_extra = baseline.get("extra_paths") if isinstance(baseline.get("extra_paths"), dict) else {}
    c_extra = current.get("extra_paths") if isinstance(current.get("extra_paths"), dict) else {}
    for k in sorted(set(b_extra) | set(c_extra)):
        if k in b_extra and k in c_extra and b_extra[k] != c_extra[k]:
            diffs.append(f"identity_mismatch:extra:{k}")
    return len(diffs) == 0, diffs


def _pause_jellyfin_refresh_task(
    *,
    jellyfin: Any,
    state: dict[str, Any],
    persist_fn: Optional[Callable[[], Any]],
    now: float,
) -> tuple[bool, str]:
    """Save exact original RefreshLibrary triggers atomically BEFORE clearing to []."""
    if state.get("jellyfin_refresh_backup") is not None:
        return True, "already_paused"
    if not getattr(jellyfin, "configured", False) or not hasattr(jellyfin, "scheduled_tasks"):
        return False, "jellyfin_unavailable"
    tasks = jellyfin.scheduled_tasks()
    if not isinstance(tasks, list):
        return False, "scheduled_tasks_unavailable"
    target = next(
        (t for t in tasks if isinstance(t, dict) and str(t.get("Key") or "") == "RefreshLibrary"),
        None,
    )
    if target is None or not target.get("Id"):
        return False, "refresh_task_not_found"
    orig_triggers = target.get("Triggers")
    if not isinstance(orig_triggers, list):
        return False, "invalid_triggers_payload"
    task_id = str(target["Id"])
    backup = {
        "task_id": task_id,
        "task_key": "RefreshLibrary",
        "triggers": list(orig_triggers),
        "paused_at": float(now),
    }
    # Persist exact backup BEFORE mutating upstream Jellyfin task triggers!
    state["jellyfin_refresh_backup"] = backup
    if persist_fn is not None:
        persist_fn()
    ok = bool(jellyfin.update_task_triggers(task_id, []))
    if not ok:
        state["jellyfin_refresh_backup"] = None
        if persist_fn is not None:
            persist_fn()
        return False, "trigger_clear_failed"
    return True, "paused"


def _restore_jellyfin_refresh_task(
    *,
    jellyfin: Any,
    state: dict[str, Any],
    persist_fn: Optional[Callable[[], Any]],
) -> tuple[bool, str]:
    backup = state.get("jellyfin_refresh_backup")
    if not isinstance(backup, dict) or not backup.get("task_id"):
        return True, "not_paused"
    if not getattr(jellyfin, "configured", False) or not hasattr(jellyfin, "update_task_triggers"):
        return False, "jellyfin_unavailable"
    orig_triggers = backup.get("triggers")
    if not isinstance(orig_triggers, list):
        return False, "corrupt_trigger_backup"
    ok = bool(jellyfin.update_task_triggers(str(backup["task_id"]), orig_triggers))
    if not ok:
        return False, "trigger_restore_failed"
    state["jellyfin_refresh_backup"] = None
    if persist_fn is not None:
        persist_fn()
    return True, "restored"


def evaluate_scan_guard(
    *,
    guard: StorageGuard,
    state: dict[str, Any],
    extra_paths: Optional[dict[str, str]] = None,
    required_stable_cycles: int = 3,
    confirm_identity_hash: str = "",
    pause_jellyfin_task: bool = False,
    jellyfin: Any = None,
    apply_actions: bool = False,
    persist_fn: Optional[Callable[[], Any]] = None,
    now: float = 0.0,
    lang: str = "en",
    track_delivery: bool = True,
) -> dict[str, Any]:
    """Run one fail-closed Storage-outage Scan Guard evaluation cycle.

    Never creates canary files, never deletes data, never stops services or
    active playback streams. Mutates state dict in-place (caller persists via
    ``JsonStore(mode=0o600)``).

    When ``track_delivery=True`` (default), transition alerts remain in the
    bounded ``pending_alert`` slot until confirmed via
    ``record_scan_guard_alert_result(..., delivered=True)`` (exponential retry
    backoff ``60s..480s``, max ``MAX_ALERT_RETRIES`` attempts). A crash after
    HTTP 2xx and before the state write yields honest at-least-once delivery.
    """
    texts = _sg_texts(lang)
    norm = _normalize_state(state, required_stable_cycles)
    state.clear()
    state.update(norm)

    prev_status = str(state["status"])
    req_cycles = int(state["required_stable_cycles"])
    cards_to_emit: list[tuple[str, dict[str, Any]]] = []
    task_action = "none"

    m_ok, m_errs = guard.verify_integrity()
    identity, id_errs = guard.snapshot_identity(extra_paths=extra_paths)
    all_errs = [sanitize_text(e) for e in [*m_errs, *id_errs]]
    state["last_identity"] = identity

    # 1. Fail-closed on ANY missing mount, canary error, symlink, I/O error, or partial extra-path outage
    if not m_ok or id_errs:
        if prev_status == STATUS_HEALTHY:
            state["outage_since"] = float(now)
            state["last_transition_at"] = float(now)
            state["alerted_outage_key"] = ""
        state["status"] = STATUS_OUTAGE
        state["consecutive_stable"] = 0
        state["pending_identity_confirm_hash"] = ""
        state["last_errors"] = all_errs[:10]

        outage_key = f"scan_guard:outage:{int(state['outage_since'] or now)}"
        outage_card = build_event_card(
            "storage_outage",
            texts["outage_title"],
            [
                texts["outage_paused"],
                *[f"{texts['reason_prefix']}: {e}" for e in state["last_errors"][:3]],
                texts["outage_recovery"].format(cycles=req_cycles),
            ],
            severity="error",
        )
        cards_to_emit.extend(
            _queue_transition_alert(state, outage_key, outage_card, now, track_delivery=track_delivery)
        )
        if pause_jellyfin_task and apply_actions and jellyfin is not None:
            _ok_p, task_action = _pause_jellyfin_refresh_task(
                jellyfin=jellyfin,
                state=state,
                persist_fn=persist_fn,
                now=now,
            )
        if persist_fn is not None:
            persist_fn()
        return {
            "status": state["status"],
            "blocked": True,
            "mount_ok": False,
            "consecutive_stable": 0,
            "required_stable_cycles": req_cycles,
            "errors": list(state["last_errors"]),
            "identity_mismatch": False,
            "pending_identity_confirm_hash": "",
            "jellyfin_refresh_paused": state.get("jellyfin_refresh_backup") is not None,
            "jellyfin_task_action": task_action,
            "cards": cards_to_emit,
        }

    # 2. Verify mount identity against persisted baseline (detects fallback filesystems or swapped disks!)
    new_hash = compute_identity_hash(identity)
    if state["baseline_identity"] is None:
        state["baseline_identity"] = identity
        state["status"] = STATUS_HEALTHY
        state["last_errors"] = []
        state["consecutive_stable"] = req_cycles
        state["last_transition_at"] = float(now)
        if persist_fn is not None:
            persist_fn()
        return {
            "status": STATUS_HEALTHY,
            "blocked": False,
            "mount_ok": True,
            "consecutive_stable": req_cycles,
            "required_stable_cycles": req_cycles,
            "errors": [],
            "identity_mismatch": False,
            "pending_identity_confirm_hash": "",
            "jellyfin_refresh_paused": state.get("jellyfin_refresh_backup") is not None,
            "jellyfin_task_action": "none",
            "cards": [],
        }

    id_match, id_diffs = _identities_match(state["baseline_identity"], identity)
    if not id_match:
        provided = (confirm_identity_hash or "").strip().lower()
        if apply_actions and provided and provided == new_hash.lower():
            # Operator explicitly confirmed the new mount identity after manual inspection
            state["baseline_identity"] = identity
            state["pending_identity_confirm_hash"] = ""
            state["last_errors"] = []
            state["consecutive_stable"] = 0
            state["status"] = STATUS_STABILIZING
            state["last_transition_at"] = float(now)
            # Operator confirmed this mount identity; drop any stale mismatch alert.
            if isinstance(state.get("pending_alert"), dict) and state["pending_alert"].get("event_type") == "storage_identity_mismatch":
                state["pending_alert"] = None
            if persist_fn is not None:
                persist_fn()
        else:
            if prev_status != STATUS_MANUAL_CONFIRM:
                state["last_transition_at"] = float(now)
                if not state["outage_since"]:
                    state["outage_since"] = float(now)
                state["alerted_outage_key"] = ""
            state["status"] = STATUS_MANUAL_CONFIRM
            state["consecutive_stable"] = 0
            state["pending_identity_confirm_hash"] = new_hash
            state["last_errors"] = id_diffs
            mm_key = f"scan_guard:identity_mismatch:{new_hash[:12]}"
            mm_card = build_event_card(
                "storage_identity_mismatch",
                texts["mismatch_title"],
                [
                    texts["mismatch_desc"],
                    f"{texts['diffs_prefix']}: {', '.join(id_diffs[:4])}",
                    texts["mismatch_confirm"].format(identity_hash=new_hash),
                ],
                severity="error",
            )
            cards_to_emit.extend(
                _queue_transition_alert(state, mm_key, mm_card, now, track_delivery=track_delivery)
            )
            if pause_jellyfin_task and apply_actions and jellyfin is not None:
                _ok_p, task_action = _pause_jellyfin_refresh_task(
                    jellyfin=jellyfin,
                    state=state,
                    persist_fn=persist_fn,
                    now=now,
                )
            if persist_fn is not None:
                persist_fn()
            return {
                "status": STATUS_MANUAL_CONFIRM,
                "blocked": True,
                "mount_ok": False,
                "consecutive_stable": 0,
                "required_stable_cycles": req_cycles,
                "errors": list(id_diffs),
                "identity_mismatch": True,
                "pending_identity_confirm_hash": new_hash,
                "jellyfin_refresh_paused": state.get("jellyfin_refresh_backup") is not None,
                "jellyfin_task_action": task_action,
                "cards": cards_to_emit,
            }

    # 3. Healthy check with matching baseline identity
    state["pending_identity_confirm_hash"] = ""
    if prev_status == STATUS_HEALTHY and state.get("jellyfin_refresh_backup") is None:
        state["last_errors"] = []
        state["consecutive_stable"] = req_cycles
        if track_delivery:
            due_alerts, dirty = _pop_due_pending_alert(state, now)
            cards_to_emit.extend(due_alerts)
            if dirty and persist_fn is not None:
                persist_fn()
        return {
            "status": STATUS_HEALTHY,
            "blocked": False,
            "mount_ok": True,
            "consecutive_stable": req_cycles,
            "required_stable_cycles": req_cycles,
            "errors": [],
            "identity_mismatch": False,
            "pending_identity_confirm_hash": "",
            "jellyfin_refresh_paused": False,
            "jellyfin_task_action": "none",
            "cards": cards_to_emit,
        }

    # In outage / stabilizing / pending-restore -> advance stabilization counter
    state["status"] = STATUS_STABILIZING
    state["consecutive_stable"] = min(req_cycles, int(state["consecutive_stable"]) + 1)
    state["last_errors"] = []

    if state["consecutive_stable"] < req_cycles:
        if track_delivery:
            due_alerts, _dirty = _pop_due_pending_alert(state, now)
            cards_to_emit.extend(due_alerts)
        if persist_fn is not None:
            persist_fn()
        return {
            "status": STATUS_STABILIZING,
            "blocked": True,
            "mount_ok": True,
            "consecutive_stable": state["consecutive_stable"],
            "required_stable_cycles": req_cycles,
            "errors": [],
            "identity_mismatch": False,
            "pending_identity_confirm_hash": "",
            "jellyfin_refresh_paused": state.get("jellyfin_refresh_backup") is not None,
            "jellyfin_task_action": "none",
            "cards": cards_to_emit,
        }

    # Re-verify integrity & identity immediately before declaring full recovery
    re_ok, re_errs = guard.verify_integrity()
    re_id, re_id_errs = guard.snapshot_identity(extra_paths=extra_paths)
    re_match, re_diffs = _identities_match(state["baseline_identity"], re_id)
    if not re_ok or re_id_errs or not re_match:
        state["status"] = STATUS_OUTAGE if (not re_ok or re_id_errs) else STATUS_MANUAL_CONFIRM
        state["consecutive_stable"] = 0
        state["last_errors"] = [sanitize_text(e) for e in [*re_errs, *re_id_errs, *re_diffs]][:10]
        if persist_fn is not None:
            persist_fn()
        return {
            "status": state["status"],
            "blocked": True,
            "mount_ok": False,
            "consecutive_stable": 0,
            "required_stable_cycles": req_cycles,
            "errors": list(state["last_errors"]),
            "identity_mismatch": not re_match,
            "pending_identity_confirm_hash": compute_identity_hash(re_id) if not re_match else "",
            "jellyfin_refresh_paused": state.get("jellyfin_refresh_backup") is not None,
            "jellyfin_task_action": "none",
            "cards": [],
        }

    # Restore saved Jellyfin RefreshLibrary triggers before clearing backup / declaring healthy!
    if state.get("jellyfin_refresh_backup") is not None:
        if not apply_actions:
            if persist_fn is not None:
                persist_fn()
            return {
                "status": STATUS_STABILIZING,
                "blocked": True,
                "mount_ok": True,
                "consecutive_stable": state["consecutive_stable"],
                "required_stable_cycles": req_cycles,
                "errors": ["jellyfin_refresh_restore_pending_apply_mode"],
                "identity_mismatch": False,
                "pending_identity_confirm_hash": "",
                "jellyfin_refresh_paused": True,
                "jellyfin_task_action": "pending_restore",
                "cards": [],
            }
        restored, task_action = _restore_jellyfin_refresh_task(
            jellyfin=jellyfin,
            state=state,
            persist_fn=persist_fn,
        )
        if not restored:
            state["last_errors"] = [f"jellyfin_restore_failed:{task_action}"]
            if persist_fn is not None:
                persist_fn()
            return {
                "status": STATUS_STABILIZING,
                "blocked": True,
                "mount_ok": True,
                "consecutive_stable": state["consecutive_stable"],
                "required_stable_cycles": req_cycles,
                "errors": list(state["last_errors"]),
                "identity_mismatch": False,
                "pending_identity_confirm_hash": "",
                "jellyfin_refresh_paused": True,
                "jellyfin_task_action": task_action,
                "cards": [],
            }

    outage_ts = int(state.get("outage_since") or now)
    state["status"] = STATUS_HEALTHY
    state["outage_since"] = 0.0
    state["alerted_outage_key"] = ""
    state["alert_exhausted_key"] = ""
    state["last_transition_at"] = float(now)
    state["last_errors"] = []
    rec_key = f"scan_guard:recovered:{outage_ts}"
    rec_card = build_event_card(
        "storage_recovered",
        texts["recovered_title"],
        [
            texts["recovered_verified"].format(cycles=req_cycles),
            texts["recovered_resumed"] + (texts["recovered_triggers"] if task_action == "restored" else ""),
        ],
        severity="ok",
    )
    cards_to_emit.extend(
        _queue_transition_alert(state, rec_key, rec_card, now, track_delivery=track_delivery)
    )
    if persist_fn is not None:
        persist_fn()
    return {
        "status": STATUS_HEALTHY,
        "blocked": False,
        "mount_ok": True,
        "consecutive_stable": state["consecutive_stable"],
        "required_stable_cycles": req_cycles,
        "errors": [],
        "identity_mismatch": False,
        "pending_identity_confirm_hash": "",
        "jellyfin_refresh_paused": False,
        "jellyfin_task_action": task_action,
        "cards": cards_to_emit,
    }


def summarize_scan_guard_for_doctor(raw_state: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Read-only, secret-free summary of persisted scan_guard state for doctor."""
    if not isinstance(raw_state, dict):
        return {
            "active": False,
            "status": "inactive",
            "consecutive_stable": 0,
            "required_stable_cycles": 0,
            "jellyfin_refresh_paused": False,
            "manual_confirm_required": False,
            "last_errors": [],
        }
    st = str(raw_state.get("status") or STATUS_HEALTHY)
    return {
        "active": True,
        "status": st,
        "consecutive_stable": int(raw_state.get("consecutive_stable") or 0),
        "required_stable_cycles": int(raw_state.get("required_stable_cycles") or 3),
        "jellyfin_refresh_paused": raw_state.get("jellyfin_refresh_backup") is not None,
        "manual_confirm_required": st == STATUS_MANUAL_CONFIRM,
        "last_errors": [sanitize_text(str(e)) for e in (raw_state.get("last_errors") or [])[:5]],
    }
