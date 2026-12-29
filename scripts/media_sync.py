#!/usr/bin/env python3
"""Modular, fail-closed media management daemon (dry-run by default).

Capabilities (all integrations optional and disabled when unconfigured):
  - Queue health monitoring, fatal rejection classification, retry circuit breaker
  - Library file/metadata consistency checks and deduplication (read-only)
  - 3-stage storage retention safeguards (proposal-only unless triple opt-in!)
  - Dynamic bandwidth throttle planning (opt-in via SAB_THROTTLE_ENABLED=true)
  - Read-before-write downloader tuning diff preview
  - Neutral event & progress card rendering (generic JSON / opt-in Discord webhook)
  - Heartbeat file, single-instance lock, monotonic cadences, graceful shutdown

Safety guarantees:
  - Defaults strictly to dry-run (MEDIA_SYNC_DRY_RUN=true).
  - Mutating actions require BOTH --apply AND MEDIA_SYNC_DRY_RUN=false.
  - Retention deletion additionally requires MEDIA_SYNC_RETENTION_DELETE_ENABLED=true
    AND passing StorageGuard.jit_write_probe().
  - Secrets are never echoed to stdout, logs, state files, or cards.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import threading
import time
from typing import Any, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit.http_client import HttpClient, ServiceHealth, sanitize_text  # noqa: E402
from toolkit.notify import WebhookNotifier  # noqa: E402
from toolkit.state import JsonStore  # noqa: E402
from toolkit.storage import StorageGuard  # noqa: E402
from toolkit.scan_guard import (  # noqa: E402
    default_scan_guard_state,
    evaluate_scan_guard,
    record_scan_guard_alert_result,
)
from toolkit.sync_first_import_scan import default_first_import_scan_state, run_first_import_scan_task  # noqa: E402
from toolkit.sync_access import run_access_sync_task  # noqa: E402
from toolkit.sync_collections import run_collection_sync_task  # noqa: E402
from toolkit.sync_cards import (  # noqa: E402
    CardTracker,
    build_event_card,
    build_progress_card,
    card_to_webhook_payload,
    extract_quality_label,
)
from toolkit.sync_live_cards import (  # noqa: E402
    DiscordLiveTransport,
    LiveCardManager,
    slots_to_card_items,
)
from toolkit.sync_pipeline_cards import PipelineCardManager  # noqa: E402
from toolkit.sync_clients import (  # noqa: E402
    ArrApiClient,
    DownloaderClient,
    JellyfinApiClient,
    MaintainerrClient,
    RequestClient,
)
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.media_titles import series_aliases  # noqa: E402
from toolkit.sync_media_ops import (  # noqa: E402
    ImportClaimTracker,
    MissingItemTracker,
    RetryCircuitBreaker,
    check_library_consistency,
    classify_queue_record,
    evaluate_failed_requests,
    identity_keys,
    is_delayed_queue_record,
    parse_positive_id_str,
    queue_tracker_key,
    sab_status_map,
)
from toolkit.sync_queue import (  # noqa: E402
    TIER_HEAVY,
    TIER_MODERATE,
    TIER_UNLIMITED,
    audit_user_access,
    classify_jellyfin_sessions,
    compute_cpu_iowait,
    compute_tuning_diff,
    plan_throttle_tier,
    read_proc_stat,
)
from toolkit.sync_auto_retention import expand_stream_keys, run_auto_retention_task  # noqa: E402
from toolkit.sync_retention import compute_storage_stage, plan_retention_actions, plan_season_retention_actions  # noqa: E402
from toolkit.sync_season_quarantine import run_season_quarantine_task  # noqa: E402
from toolkit.sync_tasks import (  # noqa: E402
    collect_all_favorite_keys,
    render_pipeline_summary,
    run_auto_import_task,
    run_backlog_search_task,
    run_deletion_sync_task,
    run_favorite_sync_task,
    run_force_import_task,
    run_maintainerr_guard_task,
    run_orphan_alias_import_task,
    run_queue_healing_task,
    run_request_healing_task,
    run_sab_queue_control_task,
    run_sab_tuning_apply_task,
    run_unfound_movies_task,
    run_usenet_cleanup_task,
)


class _Cadence:
    """Monotonic cadence gate so periodic tasks never drift on wall-clock jumps."""

    def __init__(self, interval_sec: float, *, now: Optional[float] = None) -> None:
        self.interval_sec = max(0.0, float(interval_sec))
        self._last = -1e9 if now is None else float(now)

    def due(self, now_mono: float) -> bool:
        if (now_mono - self._last) >= self.interval_sec:
            self._last = now_mono
            return True
        return False


def _queue_int_ids(records: Any, field: str) -> Optional[set[int]]:
    if not isinstance(records, list):
        return None
    out: set[int] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        raw = rec.get(field)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            out.add(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def _disk_usage(path: str) -> tuple[Optional[int], Optional[int]]:
    try:
        usage = shutil.disk_usage(path)
        return int(usage.total), int(usage.used)
    except OSError:
        return None, None


def _normalize_arr_items(
    raw_items: Optional[list[dict[str, Any]]],
    *,
    media_type: str,
    tag_map: Optional[dict[int, str]] = None,
) -> Optional[list[dict[str, Any]]]:
    if raw_items is None or not isinstance(raw_items, list):
        return None
    tags = tag_map or {}
    out: list[dict[str, Any]] = []
    for rec in raw_items:
        if not isinstance(rec, dict):
            continue
        size_on_disk = int(rec.get("sizeOnDisk") or (rec.get("statistics") or {}).get("sizeOnDisk") or 0)
        tag_labels = [tags.get(int(tid), str(tid)) for tid in (rec.get("tags") or []) if str(tid).isdigit()]
        # Strict import timestamp only (never fall back to ARR request/added date)
        if media_type == "movie":
            mfile = rec.get("movieFile") if isinstance(rec.get("movieFile"), dict) else {}
            import_at = str(mfile.get("dateAdded") or "").strip()
        else:
            import_at = ""
        out.append(
            {
                "id": rec.get("id", ""),
                "media_type": media_type,
                "title": str(rec.get("title") or "Untitled"),
                "path": str(rec.get("path") or ""),
                "tmdbId": rec.get("tmdbId"),
                "tvdbId": rec.get("tvdbId"),
                "imdbId": rec.get("imdbId"),
                "size_bytes": size_on_disk,
                "tag_labels": tag_labels,
                "added_at": import_at,
                "watched": bool(rec.get("watched", False)),
                "is_favorite": bool(rec.get("isFavorite", False)),
                "delete_endpoint": f"/api/v3/{'movie' if media_type == 'movie' else 'series'}/{rec.get('id')}?deleteFiles=true",
            }
        )
    return out


class MediaSyncRuntime:
    """Orchestrates one or more isolated, fail-closed media management cycles."""

    def __init__(self, settings: SyncSettings, *, apply: bool = False, write_heartbeat: bool = True) -> None:
        self.s = settings
        self.apply_mode = bool(apply and not settings.dry_run)
        self._write_heartbeat_enabled = bool(write_heartbeat)
        eff_lang = settings.lang if settings.lang in ("en", "de") else "en"
        self.store = JsonStore(mode=0o600)
        self._pending_health_events: list[dict[str, Any]] = []
        self._pending_health_errors: list[str] = []
        self.health = ServiceHealth(
            ("jellyfin", "radarr", "sonarr", "sabnzbd", "seerr", "maintainerr"),
            alert_threshold=settings.service_alert_fail_threshold,
            on_alert=self._on_service_health_alert,
        )
        self.http = HttpClient(user_agent="media-sync-blueprint/1.0", health=self.health)
        self.jellyfin = JellyfinApiClient(settings.jellyfin_url, settings.jellyfin_key, http=self.http)
        self.radarr = ArrApiClient(settings.radarr_url, settings.radarr_key, service="radarr", http=self.http)
        self.sonarr = ArrApiClient(settings.sonarr_url, settings.sonarr_key, service="sonarr", http=self.http)
        self.sab = DownloaderClient(settings.sabnzbd_url, settings.sabnzbd_key, http=self.http)
        self.seerr = RequestClient(settings.seerr_url, settings.seerr_key, http=self.http)
        self.maintainerr = MaintainerrClient(settings.maintainerr_url, http=self.http)
        self.guard = StorageGuard(
            data_dir=settings.data_dir,
            media_dir=settings.media_dir,
            canary_name=settings.canary_name,
            require_separate_device=settings.require_separate_device,
        )
        self.notifier = WebhookNotifier(
            settings.notify_webhook_url,
            notify_format=settings.notify_format,
            source="media-sync",
            lang=eff_lang,
            card_style=settings.discord_card_style,
        )
        self.cards = CardTracker(dedup_ttl_sec=settings.card_dedup_ttl_sec)
        self.breaker = RetryCircuitBreaker(
            max_retries=settings.retry_max_attempts,
            cooldown_sec=settings.retry_cooldown_sec,
            lockout_sec=settings.retry_lockout_sec,
            long_lockout_sec=settings.retry_long_lockout_sec,
        )
        self.live_cards = LiveCardManager(
            DiscordLiveTransport(settings.notify_webhook_url, source="media-sync"),
            min_edit_sec=settings.live_cards_min_edit_sec,
            max_active=settings.live_cards_max_active,
            max_creates_per_cycle=settings.live_cards_max_creates_per_cycle,
            delete_on_complete=settings.live_cards_delete_on_complete,
            allowed_poster_hosts=settings.live_cards_poster_hosts,
            source="media-sync",
            lang=eff_lang,
            card_style=settings.discord_card_style,
            minimize_data=settings.live_cards_minimize_data,
        )
        self.pipeline_cards = PipelineCardManager(
            DiscordLiveTransport(settings.notify_webhook_url, source="media-sync"),
            jellyfin=self.jellyfin,
            radarr=self.radarr,
            sonarr=self.sonarr,
            sab=self.sab,
            seerr=self.seerr,
            max_creates_per_cycle=settings.live_cards_max_creates_per_cycle,
            allowed_poster_hosts=settings.live_cards_poster_hosts,
            source="media-sync",
            lang=eff_lang,
            card_style=settings.discord_card_style,
            minimize_data=settings.live_cards_minimize_data,
            show_requester=settings.live_cards_show_requester,
            show_storage=settings.live_cards_show_storage,
            public_url=settings.live_cards_public_url,
        )
        self._access_snapshots: list[dict[str, Any]] = []
        self._access_plan_seen: dict[str, float] = {}
        self._collection_snapshots: list[dict[str, Any]] = []
        self._collection_plan_seen: dict[str, float] = {}
        self._season_quarantine_journal: list[dict[str, Any]] = []
        self._season_quarantine_plan_seen: dict[str, float] = {}
        self._guardian_state: dict[str, Any] = {"emergency_stage": 0, "emergency_active": False, "sab_paused_by_guardian": False, "failed_cooldowns": {}}
        self._auto_retention_journal: list[dict[str, Any]] = []
        self._paused_by_daemon: bool = False
        self._recovery_log: list[dict[str, Any]] = []
        self._deletion_plan_seen: dict[str, float] = {}
        self._missing_tracker = MissingItemTracker(
            min_cycles=settings.deletion_missing_min_cycles,
            min_sec=settings.deletion_missing_min_sec,
        )
        self._unfound_alerted: set[str] = set()
        self._unfound_retry_at: dict[str, float] = {}
        self._sab_tuning_backup: dict[str, Any] = {}
        self._sab_tuning_done: bool = False
        self._first_seen_queue: dict[str, float] = {}
        self._import_claims = ImportClaimTracker(ttl_sec=180.0)
        self._force_import_in_flight: dict[str, dict[str, Any]] = {}
        self._force_import_first_seen: dict[str, float] = {}
        self._orphan_recent_imports: dict[str, float] = {}
        self._seen_obfuscated_zombies: set[str] = set()
        self._backlog_fresh_state: dict[str, float] = {}
        self._backlog_discovery: dict[str, Any] = {
            "timestamp": None,
            "retry_after_mono": 0.0,
            "series_episodes": {},
            "series_files": {},
        }
        self._prev_cpu = read_proc_stat()
        self._throttle_tier = TIER_UNLIMITED
        self._throttle_applied_limit: Optional[str] = None
        self._throttle_last_escalated_mono: float = -1e9
        self._throttle_high_load_streak: int = 0
        self._throttle_reconciled: bool = False
        self._storage_stage = 0
        self._scan_guard_state: dict[str, Any] = default_scan_guard_state()
        self._first_import_scan_state: dict[str, Any] = default_first_import_scan_state()
        self._queue_cadence = _Cadence(settings.queue_cadence_sec)
        self._consistency_cadence = _Cadence(settings.consistency_cadence_sec)
        self._retention_cadence = _Cadence(settings.retention_cadence_sec)
        self._backlog_cadence = _Cadence(settings.backlog_cadence_sec)
        self._cleanup_cadence = _Cadence(settings.cleanup_cadence_sec)
        self._load_state()

    def _load_state(self) -> None:
        raw = self.store.load(self.s.state_file, {})
        if not isinstance(raw, dict):
            return
        self.cards.load(raw.get("cards_seen"))
        self.breaker.load(raw.get("retry_state"))
        self.live_cards.load(raw.get("live_cards"))
        self.pipeline_cards.load(raw.get("pipeline_cards"))
        if isinstance(raw.get("access_snapshots"), list):
            self._access_snapshots = [x for x in raw["access_snapshots"] if isinstance(x, dict)]
        if isinstance(raw.get("access_plan_seen"), dict):
            self._access_plan_seen = {str(k): float(v) for k, v in raw["access_plan_seen"].items() if isinstance(v, (int, float))}
        if isinstance(raw.get("collection_snapshots"), list):
            self._collection_snapshots = [x for x in raw["collection_snapshots"] if isinstance(x, dict)]
        if isinstance(raw.get("collection_plan_seen"), dict):
            self._collection_plan_seen = {str(k): float(v) for k, v in raw["collection_plan_seen"].items() if isinstance(v, (int, float))}
        if isinstance(raw.get("season_quarantine_journal"), list):
            self._season_quarantine_journal = [x for x in raw["season_quarantine_journal"] if isinstance(x, dict)]
        if isinstance(raw.get("season_quarantine_plan_seen"), dict):
            self._season_quarantine_plan_seen = {
                str(k): float(v) for k, v in raw["season_quarantine_plan_seen"].items() if isinstance(v, (int, float))
            }
        if isinstance(raw.get("guardian_state"), dict):
            self._guardian_state = dict(raw["guardian_state"])
        if isinstance(raw.get("auto_retention_journal"), list):
            self._auto_retention_journal = [x for x in raw["auto_retention_journal"] if isinstance(x, dict)]
        self._paused_by_daemon = bool(raw.get("paused_by_daemon", False))
        if isinstance(raw.get("recovery_log"), list):
            self._recovery_log = [x for x in raw["recovery_log"] if isinstance(x, dict)]
        if isinstance(raw.get("deletion_plan_seen"), dict):
            self._deletion_plan_seen = {str(k): float(v) for k, v in raw["deletion_plan_seen"].items() if isinstance(v, (int, float))}
        if isinstance(raw.get("missing_items"), dict):
            self._missing_tracker.load(raw["missing_items"])
        if isinstance(raw.get("unfound_alerted"), list):
            self._unfound_alerted = {str(x) for x in raw["unfound_alerted"]}
        if isinstance(raw.get("seen_obfuscated_zombies"), list):
            self._seen_obfuscated_zombies = {str(x).strip() for x in raw["seen_obfuscated_zombies"] if str(x or "").strip()}
        if isinstance(raw.get("backlog_fresh_state"), dict):
            self._backlog_fresh_state = {
                str(k): float(v)
                for k, v in raw["backlog_fresh_state"].items()
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
            }
        if isinstance(raw.get("sab_tuning_backup"), dict):
            self._sab_tuning_backup = dict(raw["sab_tuning_backup"])
        self._storage_stage = int(raw.get("storage_stage", 0) or 0)
        self._throttle_tier = int(raw.get("throttle_tier", TIER_UNLIMITED) or TIER_UNLIMITED)
        if isinstance(raw.get("scan_guard"), dict):
            self._scan_guard_state = dict(raw["scan_guard"])
        if isinstance(raw.get("first_import_scan"), dict):
            self._first_import_scan_state = dict(raw["first_import_scan"])

    def _state_dir_safe_to_write(self) -> bool:
        """Never create directories inside an unmounted/missing DATA_ROOT during a storage outage."""
        try:
            st_path = Path(self.s.state_file).resolve()
            data_root = Path(self.s.data_dir).resolve() if self.s.data_dir else None
            if data_root is not None and (st_path == data_root or data_root in st_path.parents):
                if not os.path.isdir(self.s.data_dir) or not os.path.isfile(self.guard.data_canary_path):
                    return False
        except OSError:
            return False
        return True

    def _redact_log(self, message: str) -> str:
        text = sanitize_text(message)
        for secret in (
            self.s.jellyfin_key,
            self.s.radarr_key,
            self.s.sonarr_key,
            self.s.sabnzbd_key,
            self.s.seerr_key,
            self.s.notify_webhook_url,
        ):
            if secret:
                text = text.replace(secret, "***")
        return text

    def _drain_store_warnings(self, summary: dict[str, Any]) -> None:
        while self._pending_health_events:
            summary["events"].append(self._pending_health_events.pop(0))
        while self._pending_health_errors:
            summary["errors"].append(self._pending_health_errors.pop(0))
        if not self.store.warnings:
            return
        while self.store.warnings:
            warn = self.store.warnings.pop(0)
            summary["errors"].append(f"state_store: {self._redact_log(warn)}")

    def _save_state(self, *, force: bool = False) -> bool:
        if not self.apply_mode:
            return False
        if not self._state_dir_safe_to_write():
            return False
        data = {
            "cards_seen": self.cards.export(),
            "retry_state": self.breaker.export(),
            "live_cards": self.live_cards.export(),
            "pipeline_cards": self.pipeline_cards.export(),
            "access_snapshots": self._access_snapshots,
            "access_plan_seen": self._access_plan_seen,
            "collection_snapshots": self._collection_snapshots,
            "collection_plan_seen": self._collection_plan_seen,
            "season_quarantine_journal": self._season_quarantine_journal,
            "season_quarantine_plan_seen": self._season_quarantine_plan_seen,
            "guardian_state": self._guardian_state,
            "auto_retention_journal": self._auto_retention_journal,
            "paused_by_daemon": self._paused_by_daemon,
            "recovery_log": self._recovery_log,
            "deletion_plan_seen": self._deletion_plan_seen,
            "missing_items": self._missing_tracker.export(),
            "unfound_alerted": sorted(self._unfound_alerted),
            "seen_obfuscated_zombies": sorted(self._seen_obfuscated_zombies),
            "backlog_fresh_state": dict(self._backlog_fresh_state),
            "sab_tuning_backup": self._sab_tuning_backup,
            "storage_stage": self._storage_stage,
            "throttle_tier": self._throttle_tier,
            "scan_guard": self._scan_guard_state,
            "first_import_scan": self._first_import_scan_state,
        }
        return self.store.save(self.s.state_file, data, force=force)

    def _write_heartbeat(self) -> None:
        if not self._write_heartbeat_enabled or not self.s.heartbeat_file:
            return
        tmp_path = ""
        try:
            hb_path = Path(self.s.heartbeat_file)
            hb_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(hb_path.parent),
                prefix=f".{hb_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(f"{time.time():.3f}\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, hb_path)
            tmp_path = ""
        except OSError:
            pass
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _on_service_health_alert(self, service: str, recovered: bool, error_count: int) -> bool:
        """Send opt-in, redacted service-health alerts without recursion or false sent-flags."""
        if self.s.service_alert_fail_threshold <= 0:
            return True
        eff_lang = self.notifier.lang if self.notifier.lang in ("en", "de") else "en"
        svc_clean = self._redact_log(service)
        if recovered:
            title = f"{svc_clean}: wieder erreichbar" if eff_lang == "de" else f"{svc_clean}: recovered"
            lines = (
                [f"Dienst: {svc_clean}", "Status: erreichbar"]
                if eff_lang == "de"
                else [f"Service: {svc_clean}", "Status: reachable"]
            )
            severity = "ok"
            dedup_key = f"service_health:{svc_clean}:recovered"
        else:
            title = f"{svc_clean}: nicht erreichbar" if eff_lang == "de" else f"{svc_clean}: unreachable"
            lines = (
                [f"Dienst: {svc_clean}", f"Fehler in Folge: {int(error_count)}"]
                if eff_lang == "de"
                else [f"Service: {svc_clean}", f"Consecutive errors: {int(error_count)}"]
            )
            severity = "error"
            dedup_key = f"service_health:{svc_clean}:down"
        card = build_event_card("service_health", title, lines, severity=severity)
        emitted, sent_ok = self._emit_card_checked(
            dedup_key,
            card,
            now=time.time(),
            dedup_ttl_override=60.0,
        )
        if emitted is not None:
            self._pending_health_events.append(emitted)
        return sent_ok

    def _emit_card_checked(
        self,
        dedup_key: str,
        card: dict[str, Any],
        *,
        now: float,
        banner_bytes: Optional[bytes] = None,
        banner_alt: str = "",
        dedup_ttl_override: Optional[float] = None,
    ) -> tuple[Optional[dict[str, Any]], bool]:
        should = self.cards.should_emit(dedup_key, now=now, ttl_override=dedup_ttl_override)
        if not should:
            return None, True
        eff_lang = self.notifier.lang if self.notifier.lang in ("en", "de") else "en"
        if self.apply_mode and self.notifier.enabled:
            payload = card_to_webhook_payload(
                card,
                notify_format=self.s.notify_format,
                source="media-sync",
                lang=eff_lang,
                card_style=self.s.discord_card_style,
            )
            eff_banner = banner_bytes
            if eff_banner is None and self.s.notify_format.lower() == "discord" and self.s.discord_card_style == "modern":
                from toolkit.sync_banners import render_status_banner

                lines = card.get("lines", [])
                eff_banner = render_status_banner(
                    eyebrow=str(card.get("event_type") or "STATUS"),
                    title=str(card.get("title") or "Event"),
                    subtitle=str(lines[0]) if lines else "",
                    severity=str(card.get("severity") or "info"),
                    lang=eff_lang,
                )
            ok, reason = self.notifier.send(
                payload.get("title", card["title"]),
                card.get("lines", []),
                severity=card["severity"],
                lang=eff_lang,
                banner_bytes=eff_banner,
                banner_alt=banner_alt or str(card.get("title") or "Status"),
            )
            if not ok:
                self.cards.forget(dedup_key)
                self._pending_health_errors.append(f"notify: {self._redact_log(reason)}")
                return None, False
        return card, True

    def _emit_card(
        self,
        dedup_key: str,
        card: dict[str, Any],
        *,
        now: float,
        banner_bytes: Optional[bytes] = None,
        banner_alt: str = "",
        dedup_ttl_override: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        emitted, _sent_ok = self._emit_card_checked(
            dedup_key,
            card,
            now=now,
            banner_bytes=banner_bytes,
            banner_alt=banner_alt,
            dedup_ttl_override=dedup_ttl_override,
        )
        return emitted

    def run_cycle(self, *, force_all: bool = False, now_epoch: Optional[float] = None) -> dict[str, Any]:
        now = time.time() if now_epoch is None else now_epoch
        now_mono = time.monotonic()
        summary: dict[str, Any] = {
            "dry_run": not self.apply_mode,
            "configured_services": self.s.configured_services(),
            "mount_ok": False,
            "active_work": False,
            "queue_issues": [],
            "progress_cards": [],
            "events": [],
            "throttle": None,
            "tuning_diff": {},
            "request_proposals": [],
            "consistency": None,
            "access_audit": None,
            "retention": None,
            "tasks": {},
            "errors": [],
        }

        m_ok, m_errs = self.guard.verify_integrity()
        sg_blocked = False
        sg_res: Optional[dict[str, Any]] = None
        if self.s.enable_scan_guard:
            extra_sg: dict[str, str] = {}
            if self.s.downloads_dir:
                extra_sg["downloads_dir"] = self.s.downloads_dir
            if self.s.incomplete_dir:
                extra_sg["incomplete_dir"] = self.s.incomplete_dir
            if self.s.season_quarantine_dir:
                extra_sg["season_quarantine_dir"] = self.s.season_quarantine_dir
            sg_res = evaluate_scan_guard(
                guard=self.guard,
                state=self._scan_guard_state,
                extra_paths=extra_sg or None,
                required_stable_cycles=self.s.scan_guard_stable_cycles,
                confirm_identity_hash=self.s.scan_guard_confirm_identity_hash,
                pause_jellyfin_task=self.s.scan_guard_pause_jellyfin_task,
                jellyfin=self.jellyfin,
                apply_actions=self.apply_mode,
                persist_fn=lambda: self._save_state(force=True),
                now=now,
                lang=(self.notifier.lang if self.notifier.lang in ("en", "de") else "en"),
                track_delivery=bool(self.s.scan_guard_alerts_enabled and self.apply_mode),
            )
            m_ok = bool(sg_res["mount_ok"])
            sg_blocked = bool(sg_res["blocked"])
            summary["scan_guard"] = {k: v for k, v in sg_res.items() if k != "cards"}
            if sg_blocked:
                m_errs = list(sg_res["errors"]) or [f"scan_guard:{sg_res['status']}"]
            for dedup_k, sg_card in sg_res["cards"]:
                summary["events"].append(sg_card)
                if self.s.scan_guard_alerts_enabled:
                    _emitted, sent_ok = self._emit_card_checked(dedup_k, sg_card, now=now)
                    if self.apply_mode:
                        record_scan_guard_alert_result(
                            state=self._scan_guard_state,
                            dedup_key=dedup_k,
                            delivered=sent_ok,
                            persist_fn=lambda: self._save_state(force=True),
                        )
        summary["mount_ok"] = m_ok
        storage_blocked = bool(sg_blocked or not m_ok)
        if not m_ok:
            summary["errors"].extend(f"mount_guard: {e}" for e in m_errs)

        # 1. Jellyfin sessions (read-only; isolated errors)
        jf_sessions: Optional[list[dict[str, Any]]] = None
        if self.jellyfin.configured:
            try:
                jf_sessions = self.jellyfin.sessions()
                if jf_sessions is None:
                    summary["errors"].append("jellyfin: sessions unavailable")
            except Exception as exc:
                summary["errors"].append(f"jellyfin: {type(exc).__name__}")

        sess_state = classify_jellyfin_sessions(jf_sessions, extra_local_cidrs=self.s.extra_local_cidrs)
        if sess_state.any_active:
            summary["active_work"] = True

        # 2. Download queue monitoring & dynamic throttle planning (isolated)
        sab_queue: Optional[dict[str, Any]] = None
        sab_misc_cfg: Optional[dict[str, Any]] = None
        if self.sab.configured:
            try:
                sab_queue = self.sab.queue()
                if sab_queue is None:
                    summary["errors"].append("sabnzbd: queue unavailable")
                else:
                    slots = sab_queue.get("slots") or []
                    if slots:
                        summary["active_work"] = True
                    for slot in slots[:10]:
                        if not isinstance(slot, dict):
                            continue
                        pct = float(slot.get("percentage") or 0.0)
                        name = str(slot.get("filename") or "Download")
                        size_mb = float(slot.get("mb") or 0.0)
                        card = build_progress_card(
                            name,
                            stage=str(slot.get("status") or "Downloading"),
                            progress_pct=pct,
                            size_mb=size_mb,
                            quality=extract_quality_label(name),
                        )
                        summary["progress_cards"].append(card)
                sab_misc_cfg = self.sab.get_misc_config()
                summary["tuning_diff"] = compute_tuning_diff(sab_misc_cfg)
            except Exception as exc:
                summary["errors"].append(f"sabnzbd: {type(exc).__name__}")

        curr_cpu = read_proc_stat()
        cpu_pct, io_pct = compute_cpu_iowait(self._prev_cpu, curr_cpu)
        self._prev_cpu = curr_cpu
        if self.s.sab_throttle_enabled:
            if storage_blocked:
                summary["throttle"] = {"tier": self._throttle_tier, "limit": None, "reason": "storage_blocked"}
            elif not self.sab.configured or sab_queue is None or (self.jellyfin.configured and jf_sessions is None):
                summary["throttle"] = {"tier": self._throttle_tier, "limit": None, "reason": "fail_safe_unavailable"}
            else:
                sab_active = bool(sab_queue.get("slots") or [])
                if not sab_active:
                    self._throttle_high_load_streak = 0
                    if not self._throttle_reconciled:
                        if self.sab.is_throttled(sab_queue):
                            if sess_state.video_transcode:
                                self._throttle_tier = TIER_HEAVY
                                self._throttle_applied_limit = self.s.sab_throttle_heavy_limit
                                self._throttle_last_escalated_mono = now_mono
                                self._throttle_reconciled = True
                                summary["throttle"] = {"tier": TIER_HEAVY, "limit": self._throttle_applied_limit, "reason": "startup_reconcile_transcode"}
                            elif sess_state.remote_active:
                                self._throttle_tier = TIER_MODERATE
                                self._throttle_applied_limit = self.s.sab_throttle_moderate_limit
                                self._throttle_last_escalated_mono = now_mono
                                self._throttle_reconciled = True
                                summary["throttle"] = {"tier": TIER_MODERATE, "limit": self._throttle_applied_limit, "reason": "startup_reconcile_remote"}
                            else:
                                summary["throttle"] = {"tier": TIER_UNLIMITED, "limit": "0", "reason": "startup_reconcile_idle"}
                                if self.apply_mode:
                                    if self.sab.set_speedlimit("0"):
                                        self._throttle_tier = TIER_UNLIMITED
                                        self._throttle_applied_limit = "0"
                                        self._throttle_reconciled = True
                                else:
                                    self._throttle_reconciled = True
                        else:
                            self._throttle_tier = TIER_UNLIMITED
                            self._throttle_applied_limit = "0"
                            self._throttle_reconciled = True
                            summary["throttle"] = {"tier": TIER_UNLIMITED, "limit": "0", "reason": "idle"}
                    elif self._throttle_tier > TIER_UNLIMITED:
                        summary["throttle"] = {"tier": TIER_UNLIMITED, "limit": "0", "reason": "idle_restore"}
                        if self.apply_mode:
                            if self.sab.set_speedlimit("0"):
                                self._throttle_tier = TIER_UNLIMITED
                                self._throttle_applied_limit = "0"
                    else:
                        summary["throttle"] = {"tier": TIER_UNLIMITED, "limit": "0", "reason": "idle"}
                else:
                    self._throttle_reconciled = True
                    has_load = cpu_pct is not None or io_pct is not None
                    high_load = has_load and (
                        (cpu_pct is not None and cpu_pct >= self.s.throttle_cpu_high)
                        or (io_pct is not None and io_pct >= self.s.throttle_iowait_high)
                    )
                    self._throttle_high_load_streak = (self._throttle_high_load_streak + 1) if high_load else 0
                    cooldown_elapsed = (now_mono - self._throttle_last_escalated_mono) >= self.s.sab_throttle_cooldown_sec
                    decision = plan_throttle_tier(
                        self._throttle_tier,
                        sess_state,
                        cpu_pct,
                        io_pct,
                        self.s,
                        high_load_streak=self._throttle_high_load_streak,
                        cooldown_elapsed=cooldown_elapsed,
                    )
                    summary["throttle"] = {"tier": decision.tier, "limit": decision.limit, "reason": decision.reason}
                    if self.apply_mode and (self._throttle_tier != decision.tier or self._throttle_applied_limit != decision.limit):
                        if self.sab.set_speedlimit(decision.limit):
                            prev_t = self._throttle_tier
                            self._throttle_tier = decision.tier
                            self._throttle_applied_limit = decision.limit
                            if decision.tier > TIER_UNLIMITED and decision.tier > prev_t:
                                self._throttle_last_escalated_mono = now_mono

        # 3. ARR queue health classification (read-only) & cached queue data
        sab_status_now = (
            sab_status_map(sab_queue.get("slots"))
            if (self.sab.configured and isinstance(sab_queue, dict))
            else None
        )
        arr_queues: dict[str, Optional[list[dict[str, Any]]]] = {}
        for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
            if not client.configured:
                continue
            try:
                need_details = bool(
                    (self.s.live_cards_enabled and self.s.live_cards_mode == "pipeline")
                    or self.s.enable_force_import
                    or self.s.enable_sab_queue_control
                )
                records = client.queue(include_details=True) if need_details else client.queue()
                arr_queues[app_name] = records
                if records is None:
                    summary["errors"].append(f"{app_name}: queue unavailable")
                    continue
                if any(isinstance(r, dict) and not is_delayed_queue_record(r) for r in records):
                    summary["active_work"] = True
                active_tkeys: set[str] = set()
                for rec in records:
                    if not isinstance(rec, dict):
                        continue
                    active_tkeys.add(queue_tracker_key(rec, service=app_name))
                    cls = classify_queue_record(
                        rec,
                        first_seen=self._first_seen_queue,
                        now=now,
                        fatal_grace_sec=self.s.fatal_grace_sec,
                        stuck_deadman_sec=self.s.stuck_deadman_sec,
                        service=app_name,
                        sab_status=sab_status_now,
                    )
                    if cls in ("fatal_reject", "stuck_deadman"):
                        title = str(rec.get("title") or "Queue item")
                        summary["queue_issues"].append({"service": app_name, "classification": cls, "title": title})
                        ev = self._emit_card(
                            f"queue:{app_name}:{cls}:{title}",
                            build_event_card(
                                "queue_issue",
                                f"{app_name.capitalize()} queue issue",
                                [f"Item: {title}", f"Status: {cls}"],
                                severity="warn" if cls == "stuck_deadman" else "error",
                            ),
                            now=now,
                        )
                        if ev:
                            summary["events"].append(ev)
                if not self.s.enable_queue_healing:
                    prefix = f"{app_name}:"
                    for tk in list(self._first_seen_queue):
                        if tk.startswith(prefix) and tk not in active_tkeys:
                            self._first_seen_queue.pop(tk, None)
            except Exception as exc:
                arr_queues[app_name] = None
                summary["errors"].append(f"{app_name}: {type(exc).__name__}")

        # 4. Failed request retry proposals (read-only) & paginated Seerr requests
        seerr_reqs: Optional[list[dict[str, Any]]] = None
        seerr_all_reqs: Optional[list[dict[str, Any]]] = None
        if self.seerr.configured:
            try:
                seerr_reqs = self.seerr.requests()
                if seerr_reqs is None:
                    summary["errors"].append("seerr: requests unavailable")
                else:
                    summary["request_proposals"] = evaluate_failed_requests(seerr_reqs, breaker=self.breaker, now=now)
                if hasattr(self.seerr, "all_requests_cached"):
                    seerr_all_reqs = self.seerr.all_requests_cached(max_pages=20)
                else:
                    seerr_all_reqs = seerr_reqs
            except Exception as exc:
                summary["errors"].append(f"seerr: {type(exc).__name__}")

        # Evaluate monotonic task cadences once per cycle (startup always due).
        # Note: force_all=True bypasses cadence gates only; the 5m Sonarr discovery cache TTL stays active
        # intentionally (matching reference discovery caching).
        queue_due = force_all or self._queue_cadence.due(now_mono)
        consistency_due = force_all or self._consistency_cadence.due(now_mono)
        retention_due = force_all or self._retention_cadence.due(now_mono)
        backlog_due = force_all or self._backlog_cadence.due(now_mono)
        cleanup_due = force_all or self._cleanup_cadence.due(now_mono)

        # 5. Consistency & access audits (periodic, read-only)
        if consistency_due:
            if self.jellyfin.configured:
                try:
                    jf_items = self.jellyfin.items()
                    if jf_items is not None:
                        summary["consistency"] = check_library_consistency(jf_items)
                    users = self.jellyfin.users()
                    if users is not None:
                        summary["access_audit"] = audit_user_access(users, excluded_usernames=self.s.service_usernames)
                except Exception as exc:
                    summary["errors"].append(f"jellyfin_audit: {type(exc).__name__}")

            if self.s.enable_first_import_scan and not sg_blocked and m_ok and self.jellyfin.configured and (self.radarr.configured or self.sonarr.configured):
                try:
                    media_root_norm = self.s.media_dir.rstrip("/")

                    def _local_media_file_ok(container_path: str) -> bool:
                        if not container_path or "\x00" in container_path or "\\" in container_path:
                            return False
                        candidate = ""
                        if media_root_norm and container_path.startswith(media_root_norm + "/"):
                            candidate = container_path
                        elif container_path.startswith("/data/media/") and media_root_norm and os.path.isdir(media_root_norm):
                            candidate = os.path.join(media_root_norm, container_path[len("/data/media/"):])
                        else:
                            return False
                        try:
                            return os.path.isfile(candidate) and not os.path.islink(candidate) and os.path.getsize(candidate) > 0
                        except OSError:
                            return False

                    fis_res = run_first_import_scan_task(
                        jellyfin=self.jellyfin,
                        radarr=self.radarr,
                        sonarr=self.sonarr,
                        state=self._first_import_scan_state,
                        enabled=self.s.enable_first_import_scan,
                        mount_ok=m_ok,
                        scan_guard_blocked=sg_blocked,
                        apply_actions=self.apply_mode,
                        file_exists_fn=_local_media_file_ok,
                        persist_fn=lambda: self._save_state(force=True),
                        now=now,
                    )
                    summary["tasks"]["first_import_scan"] = fis_res
                    fis_status = str(fis_res.get("status") or "")
                    if fis_status == "refresh_failed" or any(
                        isinstance(sk, dict) and sk.get("reason") in ("backoff", "exhausted")
                        for sk in (fis_res.get("skipped") or [])
                    ):
                        for w_msg in fis_res.get("warnings") or []:
                            ev = self._emit_card(
                                f"first_import_scan:{w_msg}",
                                build_event_card(
                                    "first_import_scan",
                                    "Jellyfin first-import scan warning",
                                    [w_msg],
                                    severity="warn",
                                ),
                                now=now,
                            )
                            if ev:
                                summary["events"].append(ev)
                except Exception as exc:
                    summary["errors"].append(f"first_import_scan: {type(exc).__name__}")

        # 6. Storage retention safeguard planner (fail-closed, proposal-only by default!)
        if storage_blocked:
            blk_reason = f"scan_guard:{summary['scan_guard']['status']}" if sg_blocked else "mount_guard_failed"
            summary["retention"] = {
                "stage": self._storage_stage,
                "blocked": True,
                "block_reasons": [blk_reason],
                "applied_deletions": 0,
                "dry_run": not self.apply_mode,
            }
            summary["tasks"]["scan_guard" if sg_blocked else "mount_guard"] = {
                "blocked": True,
                "reason": blk_reason,
            }
        elif retention_due:
            combined_items: Optional[list[dict[str, Any]]] = None
            exclusions: Optional[list[dict[str, Any]]] = None
            if self.radarr.configured or self.sonarr.configured:
                collected: list[dict[str, Any]] = []
                data_ok = True
                if self.radarr.configured:
                    rm = _normalize_arr_items(self.radarr.library("/api/v3/movie"), media_type="movie", tag_map=self.radarr.tags())
                    if rm is None:
                        data_ok = False
                    else:
                        collected.extend(rm)
                if self.sonarr.configured:
                    ss = _normalize_arr_items(self.sonarr.library("/api/v3/series"), media_type="series", tag_map=self.sonarr.tags())
                    if ss is None:
                        data_ok = False
                    else:
                        collected.extend(ss)
                combined_items = collected if data_ok else None
            total_b, used_b = _disk_usage(self.s.media_dir)
            if self.maintainerr.configured:
                if hasattr(self.maintainerr, "rule_groups") and hasattr(self.maintainerr, "rule_exclusions"):
                    rg_list = self.maintainerr.rule_groups()
                    if not isinstance(rg_list, list):
                        exclusions = None
                    elif rg_list:
                        exclusions = self.maintainerr.exclusions()
                    else:
                        # 0 rule groups on Maintainerr 3.34.0: avoid N+1 at Stage 0; at Stage >= 1
                        # verify exclusions via Jellyfin IDs or fail closed (None) if unknown.
                        tentative_stage = 0
                        if total_b is not None and used_b is not None and total_b > 0 and used_b >= 0:
                            used_pct = min(100.0, (used_b / float(total_b)) * 100.0)
                            tentative_stage, _ = compute_storage_stage(used_pct, self._storage_stage, self.s)
                        if tentative_stage <= 0:
                            exclusions = []
                        elif self.jellyfin.configured and hasattr(self.jellyfin, "items"):
                            jf_cat = self.jellyfin.items(item_types="Movie,Series")
                            if not isinstance(jf_cat, list):
                                exclusions = None
                            else:
                                from toolkit.sync_media_ops import identity_keys as _id_keys

                                by_key: dict[str, set[str]] = {}
                                id_to_keys: dict[str, set[str]] = {}
                                for jit in jf_cat:
                                    if isinstance(jit, dict) and jit.get("Id"):
                                        jid = str(jit["Id"]).strip()
                                        jk = _id_keys(jit)
                                        if jid and jk:
                                            id_to_keys.setdefault(jid, set()).update(jk)
                                            for k in jk:
                                                by_key.setdefault(k, set()).add(jid)
                                needed_ids: set[str] = set()
                                lookup_ok = True
                                for cit in (combined_items or []):
                                    ck = _id_keys(cit)
                                    hits = {jid for k in ck for jid in by_key.get(k, ())}
                                    if not hits:
                                        lookup_ok = False
                                        break
                                    needed_ids.update(hits)
                                if not lookup_ok:
                                    exclusions = None
                                else:
                                    raw_excl = self.maintainerr.exclusions(media_server_ids=needed_ids)
                                    if raw_excl is None:
                                        exclusions = None
                                    else:
                                        # Enrich ID-only global exclusions with matching provider/path keys for planner display
                                        enriched: list[dict[str, Any]] = []
                                        for ex in raw_excl:
                                            e_copy = dict(ex)
                                            ms_id = str(ex.get("mediaServerId") or "").strip()
                                            for ek in id_to_keys.get(ms_id, ()):
                                                if ek.startswith("provider:tmdb:") and not e_copy.get("tmdbId"):
                                                    e_copy["tmdbId"] = ek.split(":", 2)[2]
                                                elif ek.startswith("provider:tvdb:") and not e_copy.get("tvdbId"):
                                                    e_copy["tvdbId"] = ek.split(":", 2)[2]
                                                elif ek.startswith("path:") and not e_copy.get("path"):
                                                    e_copy["path"] = ek.split(":", 1)[1]
                                            enriched.append(e_copy)
                                        exclusions = enriched
                        else:
                            exclusions = None
                else:
                    exclusions = self.maintainerr.exclusions()
            elif combined_items is not None:
                exclusions = []

            if self.radarr.configured or self.sonarr.configured or not m_ok:
                # Strictly proposal-only legacy planner: NEVER deletes and NEVER pauses/resumes SABnzbd.
                # All mutating retention deletions and Stage-3 SAB pause/resume live exclusively in
                # run_auto_retention_task() behind explicit opt-in flags, all-user favorites, journal, and JIT guards.
                plan = plan_retention_actions(
                    items=combined_items,
                    active_sessions=jf_sessions,
                    exclusions=exclusions,
                    total_bytes=total_b,
                    used_bytes=used_b,
                    current_stage=self._storage_stage,
                    settings=self.s,
                    guard=self.guard,
                    delete_fn=None,
                    apply=False,
                )
                self._storage_stage = plan.stage
                summary["retention"] = {
                    "stage": plan.stage,
                    "used_pct": plan.used_pct,
                    "target_pct": plan.target_pct,
                    "blocked": plan.blocked,
                    "block_reasons": plan.block_reasons,
                    "protected_count": plan.protected_count,
                    "candidate_count": len(plan.candidates),
                    "pause_downloader": plan.pause_downloader,
                    "applied_deletions": [],
                    "dry_run": True,
                }
                if self.s.retention_season_level and self.sonarr.configured and plan.stage > 0 and not plan.blocked:
                    try:
                        s_raw = self.sonarr.library("/api/v3/series") or []
                        t_map = self.sonarr.tags() or {}
                        s_tags = {
                            str(s["id"]): [t_map.get(int(tid), str(tid)) for tid in (s.get("tags") or []) if str(tid).isdigit()]
                            for s in s_raw
                            if isinstance(s, dict) and s.get("id") is not None
                        }
                        all_eps: list[dict[str, Any]] = []
                        for s_item in s_raw:
                            if isinstance(s_item, dict) and s_item.get("id") is not None:
                                ep_list = self.sonarr.library(f"/api/v3/episode?seriesId={int(s_item['id'])}") or []
                                for ep in ep_list:
                                    if isinstance(ep, dict):
                                        all_eps.append(
                                            {
                                                "id": ep.get("id"),
                                                "seriesId": ep.get("seriesId") or s_item["id"],
                                                "seasonNumber": ep.get("seasonNumber"),
                                                "size_bytes": int((ep.get("episodeFile") or {}).get("size") or ep.get("size") or 0),
                                                "watched": bool(ep.get("watched", False)),
                                                "added_at": (ep.get("episodeFile") or {}).get("dateAdded") or ep.get("airDateUtc") or "",
                                            }
                                        )
                        fav_ep_ids: Optional[set[str]] = set()
                        if self.jellyfin.configured:
                            jf_u = self.jellyfin.users()
                            if not isinstance(jf_u, list):
                                fav_ep_ids = None
                            else:
                                human_u = 0
                                for u in jf_u:
                                    if isinstance(u, dict) and u.get("Id"):
                                        uname = str(u.get("Name") or "").strip().lower()
                                        if uname in self.s.service_usernames:
                                            continue
                                        if bool((u.get("Policy") or {}).get("IsDisabled", False)):
                                            continue
                                        human_u += 1
                                        eps_fav = self.jellyfin.user_episode_favorites(str(u["Id"]))
                                        if eps_fav is None:
                                            fav_ep_ids = None
                                            break
                                        for ef in eps_fav:
                                            if isinstance(ef, dict) and ef.get("Id"):
                                                fav_ep_ids.add(str(ef["Id"]))
                                if fav_ep_ids is not None and human_u == 0:
                                    fav_ep_ids = None
                        summary["retention"]["season_plan"] = plan_season_retention_actions(
                            episodes=all_eps,
                            series_tags_by_id=s_tags,
                            active_sessions=jf_sessions,
                            favorite_episode_ids=fav_ep_ids,
                            settings=self.s,
                            stage=plan.stage,
                        )
                    except Exception as exc:
                        summary["errors"].append(f"season_retention: {type(exc).__name__}")

                if self.s.enable_season_quarantine:
                    try:
                        q_active_terms: Optional[set[str]] = set()
                        q_terms_ok = True
                        if self.sab.configured:
                            if sab_queue is None:
                                q_terms_ok = False
                            else:
                                for slot in sab_queue.get("slots") or []:
                                    if isinstance(slot, dict) and slot.get("filename"):
                                        q_active_terms.add(str(slot["filename"]))
                        for app_n, cli in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                            if not cli.configured:
                                continue
                            q_recs = arr_queues.get(app_n)
                            if q_recs is None:
                                q_terms_ok = False
                            else:
                                for rec in q_recs:
                                    if isinstance(rec, dict) and rec.get("title"):
                                        q_active_terms.add(str(rec["title"]))
                        summary["tasks"]["season_quarantine"] = run_season_quarantine_task(
                            sonarr=self.sonarr,
                            jellyfin=self.jellyfin,
                            guard=self.guard,
                            settings=self.s,
                            quarantine_dir=self.s.season_quarantine_dir,
                            total_bytes=total_b,
                            used_bytes=used_b,
                            current_stage=self._storage_stage,
                            active_terms=q_active_terms if q_terms_ok else None,
                            confirm_hash=self.s.season_quarantine_confirm_hash,
                            apply_actions=self.apply_mode,
                            max_seasons=self.s.season_quarantine_max_seasons,
                            journal=self._season_quarantine_journal,
                            persist_journal_fn=lambda _j: self._save_state(force=True),
                            plan_seen=self._season_quarantine_plan_seen,
                            plan_max_age_sec=self.s.season_quarantine_plan_max_age_sec,
                            now_epoch=now,
                        )
                    except Exception as exc:
                        summary["errors"].append(f"season_quarantine: {type(exc).__name__}")

                if self.s.enable_auto_retention:
                    try:
                        ar_terms: Optional[set[str]] = set()
                        ar_ok = True
                        if self.sab.configured:
                            if sab_queue is None:
                                ar_ok = False
                            else:
                                for slot in sab_queue.get("slots") or []:
                                    if isinstance(slot, dict) and slot.get("filename"):
                                        ar_terms.add(str(slot["filename"]))
                        for app_n, cli in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                            if not cli.configured:
                                continue
                            q_recs = arr_queues.get(app_n)
                            if q_recs is None:
                                ar_ok = False
                            else:
                                for rec in q_recs:
                                    if isinstance(rec, dict) and rec.get("title"):
                                        ar_terms.add(str(rec["title"]))
                        def _refresh_ar_terms() -> Optional[set[str]]:
                            fresh_terms: set[str] = set()
                            try:
                                if self.sab.configured:
                                    q_sab = self.sab.queue()
                                    if q_sab is None:
                                        return None
                                    for slot in q_sab.get("slots") or []:
                                        if isinstance(slot, dict) and slot.get("filename"):
                                            fresh_terms.add(str(slot["filename"]))
                                for _app_n, _cli in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                                    if not _cli.configured:
                                        continue
                                    q_recs = _cli.queue()
                                    if q_recs is None:
                                        return None
                                    for rec in q_recs:
                                        if isinstance(rec, dict) and rec.get("title"):
                                            fresh_terms.add(str(rec["title"]))
                            except Exception:
                                return None
                            return fresh_terms

                        def _refresh_seerr_reqs() -> Optional[list[dict[str, Any]]]:
                            if not self.seerr.configured:
                                return []
                            try:
                                if hasattr(self.seerr, "all_requests_cached"):
                                    return self.seerr.all_requests_cached(ttl=0.0, max_pages=20)
                                return self.seerr.requests()
                            except Exception:
                                return None

                        ar_res = run_auto_retention_task(
                            radarr=self.radarr,
                            sonarr=self.sonarr,
                            jellyfin=self.jellyfin,
                            maintainerr=self.maintainerr,
                            seerr=self.seerr,
                            sab=self.sab,
                            guard=self.guard,
                            settings=self.s,
                            seerr_requests=seerr_all_reqs,
                            total_bytes=total_b,
                            used_bytes=used_b,
                            active_terms=ar_terms if ar_ok else None,
                            guardian_state=self._guardian_state,
                            journal=self._auto_retention_journal,
                            persist_state_fn=lambda: self._save_state(force=True),
                            apply_actions=self.apply_mode,
                            now_ts=now,
                            sab_queue=sab_queue,
                            refresh_active_terms_fn=_refresh_ar_terms,
                            refresh_seerr_requests_fn=_refresh_seerr_reqs,
                        )
                        summary["tasks"]["auto_retention"] = ar_res
                        eff_lang = self.notifier.lang if self.notifier.lang in ("en", "de") else "en"
                        exh = ar_res.get("exhausted_alert")
                        if isinstance(exh, dict):
                            st_n = int(exh["stage"])
                            used_p = float(exh["used_pct"])
                            trig_p = float(exh["trigger_pct"])
                            tgt_p = float(exh["target_pct"])
                            if eff_lang == "de":
                                ex_title = f"Stufe {st_n} · Keine löschbaren Medien verfügbar" if st_n < 3 else "Stufe 3 · Kritischer Speicherstand"
                                ex_lines = [
                                    f"Speicher zu {used_p:.1f} % belegt · Stufe {st_n} ({trig_p:g} % -> {tgt_p:g} %)".replace(".", ","),
                                    (
                                        "Löschversuch fehlgeschlagen oder nur teilweise abgeschlossen — bitte Protokoll prüfen."
                                        if exh.get("delete_failed")
                                        else "Alle verbleibenden Medien sind durch Schutz-Tags, Favoriten, Fristen oder aktive Streams geschützt."
                                    ),
                                ]
                                if exh.get("sab_paused"):
                                    ex_lines.append("SABnzbd wurde automatisch pausiert.")
                                ex_eyebrow = "SPEICHERVERWALTUNG"
                            else:
                                ex_title = f"Stage {st_n} · No eligible media for cleanup" if st_n < 3 else "Stage 3 · Critical storage level"
                                ex_lines = [
                                    f"Storage {used_p:.1f}% used · Stage {st_n} ({trig_p:g}% -> {tgt_p:g}%)",
                                    (
                                        "Deletion failed or completed only partially — check daemon logs."
                                        if exh.get("delete_failed")
                                        else "All remaining items are protected by tags, favorites, grace periods, or active streams."
                                    ),
                                ]
                                if exh.get("sab_paused"):
                                    ex_lines.append("SABnzbd was paused automatically.")
                                ex_eyebrow = "STORAGE"
                            st_banner = None
                            if self.s.notify_format.lower() == "discord" and self.s.discord_card_style == "modern":
                                from toolkit.sync_banners import render_storage_banner

                                st_banner = render_storage_banner(
                                    used_pct=used_p,
                                    stage=st_n,
                                    stage1_trigger_pct=self.s.storage_stage1_trigger_pct,
                                    stage2_trigger_pct=self.s.storage_stage2_trigger_pct,
                                    stage3_trigger_pct=self.s.storage_stage3_trigger_pct,
                                    subtitle=ex_lines[0],
                                    lang=eff_lang,
                                )
                            ev = self._emit_card(
                                f"storage_exhausted:s{st_n}",
                                build_event_card(
                                    ex_eyebrow,
                                    ex_title,
                                    ex_lines,
                                    severity="error" if st_n >= 3 else ("warn" if st_n == 2 else "info"),
                                ),
                                now=now,
                                banner_bytes=st_banner,
                                banner_alt=f"{ex_eyebrow}: {ex_title}",
                            )
                            if ev:
                                summary["events"].append(ev)
                        for del_item in ar_res.get("deleted") or []:
                            if not isinstance(del_item, dict):
                                continue
                            d_key = f"auto_del:{del_item.get('service')}:{del_item.get('kind')}:{del_item.get('id')}:{del_item.get('season_number')}"
                            d_title = str(del_item.get("title") or "Media item")
                            ev_d = self._emit_card(
                                d_key,
                                build_event_card(
                                    "MEDIENLÖSCHUNG" if eff_lang == "de" else "MEDIA CLEANUP",
                                    f"Bereinigt: {d_title}" if eff_lang == "de" else f"Cleaned up: {d_title}",
                                    [
                                        f"Typ: {del_item.get('kind')}",
                                        f"Dienst: {del_item.get('service')}" if eff_lang == "de" else f"Service: {del_item.get('service')}",
                                    ],
                                    severity="info",
                                ),
                                now=now,
                                dedup_ttl_override=60.0,
                            )
                            if ev_d:
                                summary["events"].append(ev_d)
                    except Exception as exc:
                        summary["errors"].append(f"auto_retention: {type(exc).__name__}")

        # 7. Optional opt-in task loops (all disabled by default; triple opt-in for mutations!)
        if storage_blocked:
            self._drain_store_warnings(summary)
            self._write_heartbeat()
            self._save_state()
            self._drain_store_warnings(summary)
            return summary

        if self.s.enable_auto_import and queue_due:
            for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                if not client.configured:
                    continue
                try:
                    summary["tasks"][f"auto_import_{app_name}"] = run_auto_import_task(
                        app_name=app_name,
                        client=client,
                        queue_records=arr_queues.get(app_name),
                        mount_ok=m_ok,
                        apply_actions=self.apply_mode,
                        sab_queue=sab_queue if self.sab.configured else None,
                        require_sab_queue=self.sab.configured,
                    )
                except Exception as exc:
                    summary["errors"].append(f"auto_import_{app_name}: {type(exc).__name__}")

        if self.s.enable_queue_healing:
            for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                if not client.configured:
                    continue
                try:
                    summary["tasks"][f"queue_healing_{app_name}"] = run_queue_healing_task(
                        app_name=app_name,
                        client=client,
                        queue_records=arr_queues.get(app_name),
                        first_seen=self._first_seen_queue,
                        breaker=self.breaker,
                        settings=self.s,
                        now=now,
                        apply_actions=self.apply_mode,
                        sab_queue=sab_queue if self.sab.configured else None,
                        require_sab_queue=self.sab.configured,
                        mount_ok=m_ok,
                        downloads_dir=self.s.downloads_dir,
                    )
                except Exception as exc:
                    summary["errors"].append(f"queue_healing_{app_name}: {type(exc).__name__}")

        if self.s.enable_backlog_search and backlog_due:
            sab_hist_names: list[str] = []
            sab_q_ok = (not self.sab.configured) or isinstance(sab_queue, dict)
            if self.sab.configured and isinstance(sab_queue, dict):
                sab_hist_names.extend(
                    str(s.get("filename") or "") for s in (sab_queue.get("slots") or []) if isinstance(s, dict)
                )
                hist_slots = self.sab.history(limit=30) if hasattr(self.sab, "history") else None
                if isinstance(hist_slots, list):
                    sab_hist_names.extend(str(h.get("name") or "") for h in hist_slots if isinstance(h, dict))
            for app_name, client, ep in (
                ("radarr", self.radarr, "/api/v3/movie"),
                ("sonarr", self.sonarr, "/api/v3/series"),
            ):
                if not client.configured:
                    continue
                try:
                    if app_name == "sonarr" and not sab_q_ok:
                        summary["tasks"]["backlog_search_sonarr"] = {
                            "enabled": True,
                            "dry_run": not self.apply_mode,
                            "proposals": [],
                            "applied": [],
                            "lockout_alerts": [],
                            "blocked": True,
                            "reason": "sabnzbd queue unavailable",
                        }
                        continue
                    q_ep_ids = _queue_int_ids(arr_queues.get("sonarr"), "episodeId") if app_name == "sonarr" else None
                    q_mv_ids = _queue_int_ids(arr_queues.get("radarr"), "movieId") if app_name == "radarr" else None
                    if (app_name == "sonarr" and q_ep_ids is None) or (app_name == "radarr" and q_mv_ids is None):
                        summary["tasks"][f"backlog_search_{app_name}"] = {
                            "enabled": True,
                            "dry_run": not self.apply_mode,
                            "proposals": [],
                            "applied": [],
                            "lockout_alerts": [],
                            "blocked": True,
                            "reason": f"{app_name} queue unavailable",
                        }
                        continue
                    bl_profiles: dict[int, str] = {}
                    if self.s.notify_webhook_url and hasattr(client, "quality_profiles"):
                        bl_profiles = {
                            int(p["id"]): str(p.get("name") or "")
                            for p in (client.quality_profiles() or [])
                            if isinstance(p, dict) and p.get("id") is not None and p.get("name")
                        }
                    bl_res = run_backlog_search_task(
                        app_name=app_name,
                        client=client,
                        items=client.library(ep),
                        breaker=self.breaker,
                        now=now,
                        apply_actions=self.apply_mode,
                        max_per_cycle=4 if app_name == "sonarr" else 5,
                        quality_profiles=bl_profiles or None,
                        episode_level=(app_name == "sonarr"),
                        queued_episode_ids=q_ep_ids,
                        queued_movie_ids=q_mv_ids,
                        sab_filenames=sab_hist_names if app_name == "sonarr" else None,
                        mount_ok=m_ok,
                        fresh_state=self._backlog_fresh_state,
                        prune_resolved=self.apply_mode,
                        require_queue=True,
                        episode_grace_period_sec=self.s.backlog_episode_grace_sec,
                        lockout_sec=self.s.backlog_search_cooldown_sec,
                        discovery_cache=self._backlog_discovery if app_name == "sonarr" else None,
                        now_mono=now_mono,
                        defer_alert_mark=True,
                    )
                    summary["tasks"][f"backlog_search_{app_name}"] = bl_res
                    eff_lang = self.notifier.lang if self.notifier.lang in ("en", "de") else "en"
                    for alert in bl_res.get("lockout_alerts") or []:
                        resume_ts = int(alert["resume_ts"])
                        eyebrow = ("SERIENSUCHE" if app_name == "sonarr" else "FILMSUCHE") if eff_lang == "de" else (
                            "SERIES SEARCH" if app_name == "sonarr" else "MOVIE SEARCH"
                        )
                        lines = [
                            (
                                f"Suche pausiert · Nächste Prüfung frühestens <t:{resume_ts}:R>"
                                if eff_lang == "de"
                                else f"Search paused · next check <t:{resume_ts}:R>"
                            ),
                            (
                                "Kein passendes Release gefunden. Pause schützt vor Indexer-Sperre."
                                if eff_lang == "de"
                                else "No matching release found. Pause avoids indexer lockout."
                            ),
                        ]
                        ep_tags = alert.get("episode_tags") or []
                        if len(ep_tags) > 1:
                            lines.append(
                                f"{'Folgen' if eff_lang == 'de' else 'Episodes'}: {', '.join(str(t) for t in ep_tags[:6])}"
                            )
                        if alert.get("profile_name"):
                            lines.append(f"{'Profil' if eff_lang == 'de' else 'Profile'}: {alert['profile_name']}")
                        ev, sent_ok = self._emit_card_checked(
                            f"backlog_lockout:{app_name}:{alert['id']}",
                            build_event_card(eyebrow, str(alert["title"]), lines, severity="warn"),
                            now=now,
                            dedup_ttl_override=60.0,
                        )
                        bkeys = list(alert.get("breaker_keys") or [])
                        if self.apply_mode:
                            if ev is not None and sent_ok:
                                for bk in bkeys:
                                    self.breaker.mark_lockout_alert_sent(str(bk))
                            elif not sent_ok:
                                for bk in bkeys:
                                    self.breaker.mark_lockout_alert_pending(str(bk), now=now, retry_cooldown_sec=60.0)
                        if ev:
                            summary["events"].append(ev)
                except Exception as exc:
                    summary["errors"].append(f"backlog_search_{app_name}: {type(exc).__name__}")

        if self.s.enable_favorite_sync and retention_due:
            try:
                summary["tasks"]["favorite_sync"] = run_favorite_sync_task(
                    jellyfin=self.jellyfin,
                    radarr=self.radarr,
                    sonarr=self.sonarr,
                    excluded_usernames=self.s.service_usernames,
                    favorite_tag=self.s.favorite_tag_name,
                    apply_actions=self.apply_mode,
                    remove_unfavorited=self.s.favorite_sync_remove_unfavorited,
                    verify_readback=True,
                )
            except Exception as exc:
                summary["errors"].append(f"favorite_sync: {type(exc).__name__}")

        if self.s.enable_maintainerr_guard and retention_due:
            try:
                summary["tasks"]["maintainerr_guard"] = run_maintainerr_guard_task(
                    maintainerr=self.maintainerr,
                    radarr=self.radarr,
                    sonarr=self.sonarr,
                    protected_tags=self.s.protected_tags,
                    apply_actions=self.apply_mode,
                    min_age_days=self.s.maintainerr_min_age_days,
                    jellyfin=self.jellyfin,
                    excluded_usernames=self.s.service_usernames,
                )
            except Exception as exc:
                summary["errors"].append(f"maintainerr_guard: {type(exc).__name__}")

        if self.s.enable_deletion_sync and consistency_due:
            try:
                del_active_terms: Optional[set[str]] = None
                del_active_queue_keys: set[str] = set()
                terms_ok = True
                collected_terms: set[str] = set()
                if self.sab.configured:
                    if sab_queue is None:
                        terms_ok = False
                    else:
                        for slot in sab_queue.get("slots") or []:
                            if isinstance(slot, dict) and slot.get("filename"):
                                collected_terms.add(str(slot["filename"]))
                for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                    if not client.configured:
                        continue
                    q_recs = arr_queues.get(app_name)
                    if q_recs is None:
                        terms_ok = False
                    else:
                        id_field = "movieId" if app_name == "radarr" else "seriesId"
                        for rec in q_recs:
                            if not isinstance(rec, dict):
                                continue
                            if rec.get("title"):
                                collected_terms.add(str(rec["title"]))
                            qid = parse_positive_id_str(rec.get(id_field))
                            if qid:
                                del_active_queue_keys.add(f"arr_queue:{app_name}:{qid}")
                if terms_ok:
                    del_active_terms = collected_terms

                fav_keys, fav_err = collect_all_favorite_keys(self.jellyfin, self.s.service_usernames)
                if fav_err:
                    summary["errors"].append(f"deletion_sync_favorites: {fav_err}")

                def _predelete_verify() -> tuple[bool, set[str], set[str], set[str]]:
                    from toolkit.sync_media_ops import identity_keys as _id_keys
                    pv_active: set[str] = set()
                    if self.jellyfin.configured:
                        live_sess = self.jellyfin.sessions()
                        if not isinstance(live_sess, list):
                            return False, set(), set(), set()
                        s_map: dict[str, set[str]] = {}
                        if hasattr(self.jellyfin, "items"):
                            live_series = self.jellyfin.items(item_types="Series")
                            if live_series is None:
                                return False, set(), set(), set()
                            s_map = {
                                str(s["Id"]): _id_keys(s)
                                for s in live_series
                                if isinstance(s, dict) and s.get("Id")
                            }
                        pv_active, _ = expand_stream_keys(live_sess, s_map)
                    pv_favs, pv_ferr = collect_all_favorite_keys(self.jellyfin, self.s.service_usernames)
                    if pv_ferr or pv_favs is None:
                        return False, set(), set(), set()
                    pv_terms: set[str] = set()
                    if self.sab.configured:
                        live_sq = self.sab.queue()
                        if live_sq is None:
                            return False, set(), set(), set()
                        for sl in live_sq.get("slots") or []:
                            if isinstance(sl, dict) and sl.get("filename"):
                                pv_terms.add(str(sl["filename"]))
                    for _an, _cl in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                        if not _cl.configured:
                            continue
                        live_q = _cl.queue()
                        if live_q is None:
                            return False, set(), set(), set()
                        id_field = "movieId" if _an == "radarr" else "seriesId"
                        for rq in live_q:
                            if not isinstance(rq, dict):
                                continue
                            if rq.get("title"):
                                pv_terms.add(str(rq["title"]))
                            qid = parse_positive_id_str(rq.get(id_field))
                            if qid:
                                pv_active.add(f"arr_queue:{_an}:{qid}")
                    return True, pv_active, pv_favs, pv_terms

                summary["tasks"]["deletion_sync"] = run_deletion_sync_task(
                    radarr=self.radarr,
                    sonarr=self.sonarr,
                    protected_tags=self.s.protected_tags,
                    mount_ok=m_ok,
                    retention_delete_enabled=self.s.retention_delete_enabled,
                    apply_actions=self.apply_mode,
                    seerr=self.seerr,
                    seerr_requests=seerr_all_reqs,
                    sync_seerr_requests=self.s.deletion_sync_seerr_requests,
                    jellyfin_sessions=jf_sessions,
                    require_sessions=self.jellyfin.configured,
                    favorite_keys=fav_keys,
                    require_favorites=self.jellyfin.configured,
                    active_terms=del_active_terms,
                    active_queue_keys=del_active_queue_keys if terms_ok else None,
                    require_active_terms=(self.sab.configured or self.radarr.configured or self.sonarr.configured),
                    media_dir=self.s.media_dir,
                    guard=self.guard,
                    max_deletions=self.s.deletion_max_per_cycle,
                    confirm_hash=self.s.deletion_confirm_hash,
                    require_confirm_hash=True,
                    plan_seen=self._deletion_plan_seen,
                    plan_max_age_sec=self.s.deletion_plan_max_age_sec,
                    recovery_log=self._recovery_log,
                    persist_recovery_fn=lambda _log: self._save_state(force=True),
                    missing_tracker=self._missing_tracker,
                    predelete_verify_fn=_predelete_verify,
                    now=now,
                )
            except Exception as exc:
                summary["errors"].append(f"deletion_sync: {type(exc).__name__}")

        if self.apply_mode and not storage_blocked and consistency_due and self._state_dir_safe_to_write():
            ds_res = summary["tasks"].get("deletion_sync")
            ds_healthy = (not self.s.enable_deletion_sync) or (
                isinstance(ds_res, dict) and not ds_res.get("blocked") and ds_res.get("ok", True)
            )
            if ds_healthy:
                tracker_ttl = max(
                    24 * 3600.0,
                    float(self.s.deletion_missing_min_sec) * 2.0,
                    float(self.s.deletion_plan_max_age_sec) * 2.0,
                    float(self.s.consistency_cadence_sec) * 2.0,
                    float(self.s.cleanup_cadence_sec) * 2.0,
                )
                pruned_missing = self._missing_tracker.prune(tracker_ttl, now=now)
                if pruned_missing > 0:
                    summary["missing_tracker_pruned"] = pruned_missing

        if self.s.enable_request_healing and self.seerr.configured and queue_due:
            try:
                failed_reqs = self.seerr.failed_requests(take=20) if hasattr(self.seerr, "failed_requests") else None
                rh_reqs = failed_reqs if failed_reqs is not None else seerr_reqs
                rh_res = run_request_healing_task(
                    seerr=self.seerr,
                    requests=rh_reqs,
                    breaker=self.breaker,
                    now=now,
                    apply_actions=self.apply_mode,
                    show_requester=self.s.live_cards_show_requester,
                    requests_complete=(failed_reqs is not None and len(failed_reqs) < 20),
                    defer_alert_mark=True,
                )
                summary["tasks"]["request_healing"] = rh_res
                eff_lang = self.notifier.lang if self.notifier.lang in ("en", "de") else "en"
                for alert in rh_res.get("lockout_alerts") or []:
                    lines = [
                        (
                            f"Wiederholungen erschöpft ({alert['retries']} Versuche)"
                            if eff_lang == "de"
                            else f"Retries exhausted ({alert['retries']} attempts)"
                        ),
                        f"{'Anfrage' if eff_lang == 'de' else 'Request'}: #{alert['request_id']} ({alert['media_type']})",
                    ]
                    if self.s.live_cards_show_requester and alert.get("requester_name"):
                        lines.append(
                            f"Angefragt von: {alert['requester_name']}"
                            if eff_lang == "de"
                            else f"Requested by: {alert['requester_name']}"
                        )
                    ev, sent_ok = self._emit_card_checked(
                        f"seerr_lockout:{alert['request_id']}",
                        build_event_card(
                            "ANFRAGE-FEHLER" if eff_lang == "de" else "REQUEST ERROR",
                            (
                                f"Anfrage-Fehler · #{alert['request_id']}"
                                if eff_lang == "de"
                                else f"Request failed · #{alert['request_id']}"
                            ),
                            lines,
                            severity="error",
                        ),
                        now=now,
                        dedup_ttl_override=60.0,
                    )
                    if self.apply_mode:
                        bkeys = list(alert.get("breaker_keys") or [f"seerr_retry:{alert['request_id']}"])
                        if ev is not None and sent_ok:
                            for bk in bkeys:
                                self.breaker.mark_lockout_alert_sent(str(bk))
                        elif not sent_ok:
                            for bk in bkeys:
                                self.breaker.mark_lockout_alert_pending(str(bk), now=now, retry_cooldown_sec=60.0)
                    if ev:
                        summary["events"].append(ev)
            except Exception as exc:
                summary["errors"].append(f"request_healing: {type(exc).__name__}")

        if self.s.enable_usenet_cleanup and cleanup_due:
            try:
                def _collect_cleanup_queues(
                    sab_q: Optional[dict[str, Any]],
                    a_queues: dict[str, Optional[list[dict[str, Any]]]],
                ) -> tuple[bool, set[str], set[str], set[str], set[str], Optional[list[dict[str, Any]]]]:
                    titles: set[str] = set()
                    arr_titles: set[str] = set()
                    paths: set[str] = set()
                    dl_ids: set[str] = set()
                    slots_out: Optional[list[dict[str, Any]]] = None
                    ok = True
                    if self.sab.configured:
                        if not isinstance(sab_q, dict) or not isinstance(sab_q.get("slots"), list):
                            ok = False
                        elif any(not isinstance(s, dict) for s in sab_q["slots"]):
                            ok = False
                        else:
                            slots_out = list(sab_q["slots"])
                            for slot in slots_out:
                                if slot.get("filename"):
                                    titles.add(str(slot["filename"]))
                                if slot.get("storage"):
                                    paths.add(str(slot["storage"]))
                    for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                        if not client.configured:
                            continue
                        recs = a_queues.get(app_name)
                        if not isinstance(recs, list) or any(not isinstance(r, dict) for r in recs):
                            ok = False
                        else:
                            for rec in recs:
                                if rec.get("title"):
                                    t = str(rec["title"])
                                    titles.add(t)
                                    arr_titles.add(t)
                                if rec.get("outputPath"):
                                    paths.add(str(rec["outputPath"]))
                                if rec.get("downloadId"):
                                    dl_ids.add(str(rec["downloadId"]).strip().lower())
                    return ok, titles, arr_titles, paths, dl_ids, slots_out

                def _refresh_cleanup_queues() -> tuple[bool, set[str], set[str], set[str], set[str], Optional[list[dict[str, Any]]]]:
                    f_sab = self.sab.queue() if self.sab.configured else None
                    f_arr: dict[str, Optional[list[dict[str, Any]]]] = {}
                    for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                        if client.configured:
                            f_arr[app_name] = client.queue()
                    return _collect_cleanup_queues(f_sab, f_arr)

                def _refresh_active_refs() -> tuple[Optional[set[str]], Optional[set[str]]]:
                    f_ok, f_titles, _f_arr_titles, f_paths, _f_ids, _f_slots = _refresh_cleanup_queues()
                    return (f_titles, f_paths) if f_ok else (None, None)

                def _refresh_zombie_ctx() -> tuple[Optional[list[dict[str, Any]]], Optional[set[str]], Optional[set[str]]]:
                    f_ok, _f_titles, f_arr_titles, _f_paths, f_ids, f_slots = _refresh_cleanup_queues()
                    return (f_slots, f_ids, f_arr_titles) if (f_ok and f_slots is not None) else (None, None, None)

                queues_ok, active_titles, arr_active_titles, active_paths, active_dl_ids, uc_sab_slots = _collect_cleanup_queues(sab_queue, arr_queues)
                uc_movies = self.radarr.library("/api/v3/movie") if (queues_ok and self.radarr.configured) else None
                uc_series = self.sonarr.library("/api/v3/series") if (queues_ok and self.sonarr.configured) else None
                zombie_ready = bool(
                    queues_ok
                    and self.sab.configured
                    and self.radarr.configured
                    and self.sonarr.configured
                    and isinstance(uc_sab_slots, list)
                    and isinstance(uc_movies, list)
                    and isinstance(uc_series, list)
                )
                raw_global_paused = sab_queue.get("paused") if isinstance(sab_queue, dict) else False
                global_queue_paused = (
                    raw_global_paused is True
                    or (isinstance(raw_global_paused, str) and raw_global_paused.strip().lower() in ("true", "1"))
                )
                uc_res = run_usenet_cleanup_task(
                    downloads_dir=self.s.downloads_dir,
                    active_titles=active_titles if queues_ok else None,
                    mount_ok=m_ok,
                    max_age_hours=self.s.usenet_cleanup_max_age_hours,
                    now=now,
                    apply_actions=self.apply_mode,
                    incomplete_dir=self.s.incomplete_dir,
                    incomplete_max_age_hours=self.s.incomplete_max_age_hours,
                    active_paths=active_paths if queues_ok else None,
                    guard=self.guard,
                    tiered_ages=True,
                    library_movies=uc_movies,
                    library_series=uc_series,
                    episodes_loader=self.sonarr.episodes if self.sonarr.configured else None,
                    sab=self.sab if self.sab.configured else None,
                    sab_slots=uc_sab_slots if zombie_ready else None,
                    active_download_ids=active_dl_ids if zombie_ready else None,
                    zombie_active_titles=arr_active_titles if zombie_ready else None,
                    seen_obfuscated_zombies=self._seen_obfuscated_zombies,
                    cleanup_zombie_slots=zombie_ready,
                    refresh_active_refs_fn=_refresh_active_refs,
                    refresh_zombie_context_fn=_refresh_zombie_ctx if zombie_ready else None,
                    global_queue_paused=global_queue_paused,
                )
                summary["tasks"]["usenet_cleanup"] = uc_res
                eff_lang = self.notifier.lang if self.notifier.lang in ("en", "de") else "en"
                for z_alert in uc_res.get("unmatched_alerts") or []:
                    if z_alert.get("kind") != "sab_unlinked_slot":
                        continue
                    nzo_id = str(z_alert.get("nzo_id") or "")
                    if not nzo_id:
                        continue
                    label = str(z_alert.get("path") or nzo_id) if not self.s.live_cards_minimize_data else "SABnzbd queue slot"
                    reason_code = str(z_alert.get("reason") or "provenance_unavailable")
                    reason_line = (
                        ("Warteschlange global pausiert – Job behalten." if eff_lang == "de" else "Queue globally paused – slot retained.")
                        if reason_code == "global_queue_paused"
                        else (
                            "Herkunft per Read-only-API nicht belegbar – Job behalten."
                            if eff_lang == "de"
                            else "Provenance unverifiable via read-only API – slot retained."
                        )
                    )
                    ev_z = self._emit_card(
                        f"sab_unlinked:{nzo_id}",
                        build_event_card(
                            "QUEUE-PRÜFUNG" if eff_lang == "de" else "QUEUE CHECK",
                            "Unklarer Download behalten" if eff_lang == "de" else "Unlinked download retained",
                            [
                                reason_line,
                                f"{'Eintrag' if eff_lang == 'de' else 'Slot'}: {label}",
                            ],
                            severity="warn",
                        ),
                        now=now,
                    )
                    if ev_z:
                        summary["events"].append(ev_z)
            except Exception as exc:
                summary["errors"].append(f"usenet_cleanup: {type(exc).__name__}")

        if self.s.live_cards_enabled:
            try:
                if self.s.live_cards_mode == "pipeline":
                    p_disk: Optional[dict[str, Any]] = None
                    if self.s.live_cards_show_storage and m_ok:
                        tot_b, used_b = _disk_usage(self.s.media_dir)
                        if tot_b is not None and used_b is not None:
                            p_disk = {"total_bytes": tot_b, "used_bytes": used_b}
                    sq_det = arr_queues.get("sonarr") if self.sonarr.configured else []
                    rq_det = arr_queues.get("radarr") if self.radarr.configured else []
                    summary["tasks"]["live_cards"] = self.pipeline_cards.sync(
                        now_epoch=now,
                        apply_actions=self.apply_mode,
                        mount_ok=m_ok,
                        disk_info=p_disk,
                        retry_state=self.breaker.export(),
                        sab_queue=sab_queue if self.sab.configured else {},
                        sonarr_queue=sq_det,
                        radarr_queue=rq_det,
                    )
                else:
                    sab_q_ok = (sab_queue is not None) if self.sab.configured else True
                    sab_hist = self.sab.history(limit=25) if (self.sab.configured and sab_q_ok and self.live_cards._cards) else None
                    items = slots_to_card_items(
                        sab_queue,
                        max_active=self.s.live_cards_max_active,
                        minimize_data=self.s.live_cards_minimize_data,
                    )
                    summary["tasks"]["live_cards"] = self.live_cards.sync(
                        items,
                        now=now,
                        apply_actions=self.apply_mode,
                        sab_queue_available=sab_q_ok,
                        sab_history=sab_hist,
                        arr_queues=arr_queues if arr_queues else None,
                    )
            except Exception as exc:
                summary["errors"].append(f"live_cards: {type(exc).__name__}")

        if self.s.enable_access_sync and cleanup_due:
            try:
                summary["tasks"]["access_sync"] = run_access_sync_task(
                    jellyfin=self.jellyfin,
                    access_map_file=self.s.access_map_file,
                    confirm_hash=self.s.access_confirm_hash,
                    excluded_usernames=self.s.service_usernames,
                    max_changes=self.s.access_max_changes,
                    apply_actions=self.apply_mode,
                    snapshots=self._access_snapshots,
                    persist_snapshot_fn=lambda _snaps: self._save_state(force=True),
                    plan_seen=self._access_plan_seen,
                    plan_max_age_sec=self.s.access_plan_max_age_sec,
                    now=now,
                )
            except Exception as exc:
                summary["errors"].append(f"access_sync: {type(exc).__name__}")

        if self.s.enable_unfound_movies and self.radarr.configured and backlog_due:
            try:
                q_movie_ids = _queue_int_ids(arr_queues.get("radarr"), "movieId")
                radarr_movies = self.radarr.library("/api/v3/movie") if q_movie_ids is not None else None
                target_alerted = self._unfound_alerted if self.apply_mode else set(self._unfound_alerted)
                unfound_res = run_unfound_movies_task(
                    movies=radarr_movies,
                    alerted_ids=target_alerted,
                    grace_sec=self.s.unfound_grace_sec,
                    now=now,
                    queued_movie_ids=q_movie_ids,
                    require_queue=True,
                    defer_alert_mark=True,
                )
                summary["tasks"]["unfound_movies"] = unfound_res
                unfound_alerts = unfound_res.get("alerts") or []
                radarr_profiles: dict[int, str] = {}
                if unfound_alerts and hasattr(self.radarr, "quality_profiles"):
                    radarr_profiles = {
                        int(p["id"]): str(p.get("name") or "")
                        for p in (self.radarr.quality_profiles() or [])
                        if isinstance(p, dict) and p.get("id") is not None and p.get("name")
                    }
                eff_lang = self.notifier.lang if self.notifier.lang in ("en", "de") else "en"
                for alert in unfound_alerts:
                    mid = str(alert["id"])
                    if now < self._unfound_retry_at.get(mid, 0.0):
                        continue
                    mv_obj = next(
                        (m for m in (radarr_movies or []) if isinstance(m, dict) and m.get("id") == alert["id"]),
                        {},
                    ) if radarr_profiles else {}
                    pid = mv_obj.get("qualityProfileId") if isinstance(mv_obj, dict) else None
                    p_name = radarr_profiles.get(int(pid), "") if isinstance(pid, (int, float)) and not isinstance(pid, bool) else ""
                    lines = [
                        (
                            "Suche läuft weiter (RSS und automatische Nachsuche bleiben aktiv)."
                            if eff_lang == "de"
                            else "Search continues (RSS and automatic backlog search remain active)."
                        ),
                        f"{'Alter' if eff_lang == 'de' else 'Age'}: {alert['age_hours']} h",
                    ]
                    if p_name:
                        lines.append(f"{'Profil' if eff_lang == 'de' else 'Profile'}: {p_name}")
                    if self.s.live_cards_show_requester and self.seerr.configured and hasattr(self.seerr, "requester_and_status"):
                        ri = self.seerr.requester_and_status(alert["title"], tmdb_id=alert.get("tmdb_id"))
                        if ri.get("name"):
                            lines.append(
                                f"Angefragt von: {ri['name']}" if eff_lang == "de" else f"Requested by: {ri['name']}"
                            )
                    ev, sent_ok = self._emit_card_checked(
                        f"unfound:radarr:{mid}",
                        build_event_card(
                            "FILMSUCHE" if eff_lang == "de" else "MOVIE SEARCH",
                            (
                                f"Kein Release verfügbar · {alert['title']}"
                                if eff_lang == "de"
                                else f"No release found: {alert['title']}"
                            ),
                            lines,
                            severity="warn",
                        ),
                        now=now,
                        dedup_ttl_override=60.0,
                    )
                    if self.apply_mode:
                        if ev is not None and sent_ok:
                            self._unfound_alerted.add(mid)
                            self._unfound_retry_at.pop(mid, None)
                        elif not sent_ok:
                            self._unfound_retry_at[mid] = now + 60.0
                    if ev:
                        summary["events"].append(ev)
            except Exception as exc:
                summary["errors"].append(f"unfound_movies: {type(exc).__name__}")

        if self.s.enable_sab_queue_control and self.sab.configured:
            try:
                purge_titles = {
                    str(rec.get("title") or "")
                    for rec in self._recovery_log
                    if rec.get("title")
                }
                libs_ok = False
                live_lib_titles: Optional[set[str]] = None
                if self.s.sab_purge_deleted:
                    r_items = self.radarr.library("/api/v3/movie") if self.radarr.configured else []
                    s_items = self.sonarr.library("/api/v3/series") if self.sonarr.configured else []
                    libs_ok = (r_items is not None) and (s_items is not None)
                    if libs_ok:
                        live_lib_titles = set()
                        for it in ([*(r_items or []), *(s_items or [])]):
                            if not isinstance(it, dict):
                                continue
                            if it.get("title"):
                                live_lib_titles.add(str(it["title"]))
                            for alias in series_aliases(it):
                                if alias:
                                    live_lib_titles.add(str(alias))
                son_q_recs = arr_queues.get("sonarr")
                ep_by_nzo: dict[str, int] = {}
                season_by_nzo: dict[str, int] = {}
                series_title_by_nzo: dict[str, str] = {}
                conflicted_nzos: set[str] = set()
                active_target_nzos: set[str] = set()
                active_ep_sessions: list[tuple[str, int, int]] = []
                for sess in (jf_sessions or []):
                    if not isinstance(sess, dict):
                        continue
                    if bool((sess.get("PlayState") or {}).get("IsPaused")):
                        continue
                    npi = sess.get("NowPlayingItem")
                    if not isinstance(npi, dict) or str(npi.get("Type") or "") != "Episode":
                        continue
                    parent_sid = str(npi.get("SeriesId") or "").strip()
                    p_sn = npi.get("ParentIndexNumber")
                    p_ep = npi.get("IndexNumber")
                    if (
                        not parent_sid
                        or isinstance(p_sn, bool) or not isinstance(p_sn, int) or p_sn < 0
                        or isinstance(p_ep, bool) or not isinstance(p_ep, int) or p_ep <= 0
                    ):
                        continue
                    active_ep_sessions.append((parent_sid, p_sn, p_ep))
                active_ep_targets: list[tuple[set[str], int, int]] = []
                if active_ep_sessions and self.jellyfin.configured and hasattr(self.jellyfin, "items"):
                    jf_series = self.jellyfin.items(item_types="Series")
                    if isinstance(jf_series, list):
                        ser_keys_by_id = {
                            str(item["Id"]).strip(): identity_keys(item)
                            for item in jf_series
                            if isinstance(item, dict) and item.get("Id")
                        }
                        for parent_sid, p_sn, p_ep in active_ep_sessions:
                            # Resolve parent Series strictly via SeriesId (never episode-level ProviderIds).
                            s_keys = ser_keys_by_id.get(parent_sid) or set()
                            if s_keys:
                                active_ep_targets.append((s_keys, p_sn, p_ep))
                if isinstance(son_q_recs, list):
                    for r in son_q_recs:
                        if not isinstance(r, dict) or not r.get("downloadId"):
                            continue
                        nzo_k = str(r["downloadId"])
                        ep_obj = r.get("episode") if isinstance(r.get("episode"), dict) else {}
                        ep_n = ep_obj.get("episodeNumber")
                        sn_n = ep_obj.get("seasonNumber")
                        ser_obj = r.get("series") if isinstance(r.get("series"), dict) else {}
                        valid_ep = isinstance(ep_n, int) and not isinstance(ep_n, bool) and ep_n > 0
                        valid_sn = isinstance(sn_n, int) and not isinstance(sn_n, bool) and sn_n >= 0
                        ser_title = str(ser_obj["title"]).strip() if ser_obj.get("title") else ""
                        if nzo_k in conflicted_nzos:
                            continue
                        # Never mix fields across duplicate downloadIds (e.g. season packs / multi-ep).
                        if (
                            (valid_ep and nzo_k in ep_by_nzo and ep_by_nzo[nzo_k] != ep_n)
                            or (valid_sn and nzo_k in season_by_nzo and season_by_nzo[nzo_k] != sn_n)
                            or (ser_title and nzo_k in series_title_by_nzo and series_title_by_nzo[nzo_k] != ser_title)
                        ):
                            conflicted_nzos.add(nzo_k)
                            ep_by_nzo.pop(nzo_k, None)
                            season_by_nzo.pop(nzo_k, None)
                            series_title_by_nzo.pop(nzo_k, None)
                            active_target_nzos.discard(nzo_k)
                            continue
                        if valid_ep and valid_sn:
                            ep_by_nzo[nzo_k] = ep_n
                            season_by_nzo[nzo_k] = sn_n
                            if ser_title:
                                series_title_by_nzo[nzo_k] = ser_title
                            if active_ep_targets:
                                ser_keys = identity_keys(ser_obj)
                                if ser_keys:
                                    for t_keys, t_sn, t_ep in active_ep_targets:
                                        if (ser_keys & t_keys) and sn_n == t_sn and ep_n in (t_ep, t_ep + 1):
                                            active_target_nzos.add(nzo_k)
                        elif valid_ep:
                            if nzo_k not in season_by_nzo:
                                ep_by_nzo[nzo_k] = ep_n
                summary["tasks"]["sab_queue_control"] = run_sab_queue_control_task(
                    sab=self.sab,
                    sab_queue=sab_queue,
                    purge_titles=purge_titles,
                    live_library_titles=live_lib_titles,
                    enable_purge=self.s.sab_purge_deleted,
                    libraries_ok=libs_ok,
                    apply_actions=self.apply_mode,
                    reorder_mode="switch" if hasattr(self.sab, "switch_slot") else "priority",
                    resume_paused=(not self._paused_by_daemon and not self._guardian_state.get("sab_paused_by_guardian")),
                    episode_by_nzo=ep_by_nzo or None,
                    season_by_nzo=season_by_nzo or None,
                    series_title_by_nzo=series_title_by_nzo or None,
                    active_target_nzos=active_target_nzos or None,
                )
            except Exception as exc:
                summary["errors"].append(f"sab_queue_control: {type(exc).__name__}")

        if self.s.enable_force_import and queue_due:
            for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                if not client.configured:
                    continue
                try:
                    summary["tasks"][f"force_import_{app_name}"] = run_force_import_task(
                        app_name=app_name,
                        client=client,
                        queue_records=arr_queues.get(app_name),
                        downloads_dir=self.s.downloads_dir,
                        mount_ok=m_ok,
                        apply_actions=self.apply_mode,
                        min_size_mb=self.s.force_import_min_size_mb,
                        min_episode_size_mb=min(15.0, float(self.s.force_import_min_size_mb)),
                        claims=self._import_claims,
                        in_flight=self._force_import_in_flight,
                        blocked_first_seen=self._force_import_first_seen,
                        settle_sec=self.s.force_import_settle_sec,
                        now=now,
                        validate_media_files=True,
                        require_ffprobe=self.s.require_ffprobe,
                    )
                except Exception as exc:
                    summary["errors"].append(f"force_import_{app_name}: {type(exc).__name__}")

        if self.s.enable_sab_tuning_apply and self.sab.configured and (force_all or not self._sab_tuning_done):
            try:
                st_res = run_sab_tuning_apply_task(
                    sab=self.sab,
                    misc_cfg=sab_misc_cfg,
                    backup_store=self._sab_tuning_backup,
                    apply_actions=self.apply_mode,
                )
                summary["tasks"]["sab_tuning_apply"] = st_res
                if self.apply_mode and not st_res.get("blocked") and st_res.get("ok", True):
                    self._sab_tuning_done = True
            except Exception as exc:
                summary["errors"].append(f"sab_tuning_apply: {type(exc).__name__}")

        if self.s.enable_collection_sync and cleanup_due:
            try:
                summary["tasks"]["collection_sync"] = run_collection_sync_task(
                    jellyfin=self.jellyfin,
                    policy_file=self.s.collection_policy_file,
                    confirm_hash=self.s.collection_confirm_hash,
                    max_changes=self.s.collection_max_changes,
                    apply_actions=self.apply_mode,
                    snapshots=self._collection_snapshots,
                    persist_snapshot_fn=lambda _snaps: self._save_state(force=True),
                    plan_seen=self._collection_plan_seen,
                    plan_max_age_sec=self.s.collection_plan_max_age_sec,
                    now=now,
                )
            except Exception as exc:
                summary["errors"].append(f"collection_sync: {type(exc).__name__}")

        if self.s.enable_orphan_import and consistency_due:
            orphan_active: Optional[set[str]] = set()
            orphan_active_paths: set[str] = set()
            orphan_active_dl_ids: set[str] = set()
            q_ok = True
            if self.sab.configured:
                if sab_queue is None:
                    q_ok = False
                else:
                    for slot in sab_queue.get("slots") or []:
                        if not isinstance(slot, dict):
                            continue
                        if slot.get("filename"):
                            orphan_active.add(str(slot["filename"]))
                        if slot.get("storage"):
                            orphan_active_paths.add(str(slot["storage"]))
            for app_name, client in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                if not client.configured:
                    continue
                recs = arr_queues.get(app_name)
                if recs is None:
                    q_ok = False
                else:
                    for rec in recs:
                        if not isinstance(rec, dict):
                            continue
                        if rec.get("title"):
                            orphan_active.add(str(rec["title"]))
                        if rec.get("outputPath"):
                            orphan_active_paths.add(str(rec["outputPath"]))
                        if rec.get("downloadId"):
                            orphan_active_dl_ids.add(str(rec["downloadId"]))
            for app_name, client, ep in (
                ("radarr", self.radarr, "/api/v3/movie"),
                ("sonarr", self.sonarr, "/api/v3/series"),
            ):
                if not client.configured:
                    continue
                try:
                    oi_res = run_orphan_alias_import_task(
                        app_name=app_name,
                        client=client,
                        library_items=client.library(ep),
                        active_titles=orphan_active if q_ok else None,
                        downloads_dir=self.s.downloads_dir,
                        mount_ok=m_ok,
                        now=now,
                        settle_sec=self.s.orphan_settle_sec,
                        min_size_mb=self.s.force_import_min_size_mb,
                        min_episode_size_mb=min(15.0, float(self.s.force_import_min_size_mb)),
                        apply_actions=self.apply_mode,
                        active_paths=orphan_active_paths if q_ok else None,
                        active_download_ids=orphan_active_dl_ids if q_ok else None,
                        claims=self._import_claims,
                        recent_imports=self._orphan_recent_imports,
                        validate_media_files=True,
                        require_ffprobe=self.s.require_ffprobe,
                    )
                    summary["tasks"][f"orphan_import_{app_name}"] = oi_res
                    eff_lang = self.notifier.lang if self.notifier.lang in ("en", "de") else "en"
                    for u_alert in oi_res.get("unmatched_alerts") or []:
                        label = str(u_alert["folder"]) if not self.s.live_cards_minimize_data else f"{app_name} orphan download"
                        ev_u = self._emit_card(
                            f"orphan_unmatched:{app_name}:{u_alert['folder']}",
                            build_event_card(
                                "IMPORT-PRÜFUNG" if eff_lang == "de" else "IMPORT CHECK",
                                "Import prüfen" if eff_lang == "de" else "Check import",
                                [
                                    (
                                        "Download abgeschlossen, aber kein eindeutiger Eintrag in der Warteschlange."
                                        if eff_lang == "de"
                                        else "Download completed with no unambiguous queue match."
                                    ),
                                    f"{'Ordner' if eff_lang == 'de' else 'Folder'}: {label}",
                                ],
                                severity="warn",
                            ),
                            now=now,
                        )
                        if ev_u:
                            summary["events"].append(ev_u)
                except Exception as exc:
                    summary["errors"].append(f"orphan_import_{app_name}: {type(exc).__name__}")

        self._write_heartbeat()
        self._save_state()
        self._drain_store_warnings(summary)
        return summary

    def shutdown(self) -> dict[str, bool]:
        """Restore daemon-owned temporary SABnzbd throttle/pause state on graceful stop."""
        actions = {"throttle_restored": False, "downloader_resumed": False}
        if not self.apply_mode or not self.sab.configured:
            return actions
        if self.s.sab_throttle_enabled and self._throttle_tier > TIER_UNLIMITED:
            if self.sab.set_speedlimit("0"):
                self._throttle_tier = TIER_UNLIMITED
                actions["throttle_restored"] = True
        if self._paused_by_daemon and self.s.season_quarantine_auto_resume_sab:
            if self.sab.resume():
                self._paused_by_daemon = False
                actions["downloader_resumed"] = True
        if actions["throttle_restored"] or actions["downloader_resumed"]:
            self._save_state(force=True)
        return actions


def build_mock_demo() -> dict[str, Any]:
    """Return synthetic event and progress cards with zero network or filesystem changes."""
    return {
        "mode": "mock-demo",
        "cards": [
            build_progress_card(
                "Example Documentary (2025)",
                stage="Downloading",
                progress_pct=64.0,
                size_mb=4200.0,
                quality=extract_quality_label("Example.Documentary.2025.1080p.HEVC"),
                detail="Synthetic demo item (no real download active).",
            ),
            build_event_card(
                "retention_proposal",
                "Storage threshold dry-run notice",
                [
                    "Stage: 1 (dry-run proposal only)",
                    "Protected tags respected: keep, favorite, protected",
                    "Deletions executed: 0",
                ],
                severity="info",
            ),
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Modular media management daemon (dry-run by default).")
    parser.add_argument("--once", action="store_true", help="Run a single monitoring cycle and exit.")
    parser.add_argument("--dry-run", action="store_true", help="Force read-only/proposal-only mode (default).")
    parser.add_argument("--apply", action="store_true", help="Opt-in: allow mutating actions (also requires MEDIA_SYNC_DRY_RUN=false).")
    parser.add_argument("--config-check", action="store_true", help="Validate environment settings and exit.")
    parser.add_argument("--mock-demo", action="store_true", help="Print synthetic event/progress cards and exit.")
    parser.add_argument("--pipeline-markdown", action="store_true", help="With --once, output neutral Markdown summary instead of JSON.")
    parser.add_argument("--lock-file", type=Path, default=Path("/tmp/media_sync.lock"))
    args = parser.parse_args(argv)

    if args.mock_demo:
        print(json.dumps(build_mock_demo(), indent=2))
        return 0

    settings = SyncSettings.from_env()
    cfg_errors = settings.validate()
    if args.config_check:
        warnings: list[str] = []
        if os.getenv("SSD_EMERGENCY_FREE_GB", "").strip():
            warnings.append(
                "SSD_EMERGENCY_FREE_GB is deprecated and has no effect; blind emergency SSD wipes are intentionally excluded."
            )
        out = {
            "ok": len(cfg_errors) == 0,
            "errors": cfg_errors,
            "warnings": warnings,
            "configured_services": settings.configured_services(),
            "dry_run": settings.dry_run,
            "retention_delete_enabled": settings.retention_delete_enabled,
        }
        print(json.dumps(out, indent=2))
        return 0 if out["ok"] else 1
    if cfg_errors:
        print(json.dumps({"ok": False, "errors": cfg_errors}, indent=2), file=sys.stderr)
        return 1

    apply_effective = bool(args.apply and not args.dry_run and not settings.dry_run)
    read_only_once = bool(args.once and not apply_effective)
    if read_only_once:
        # Truly read-only diagnostic cycle: never touch lock, heartbeat, or state files.
        runtime = MediaSyncRuntime(settings, apply=False, write_heartbeat=False)
        res = runtime.run_cycle(force_all=True)
        print(render_pipeline_summary(res) if args.pipeline_markdown else json.dumps(res, indent=2))
        return 0

    args.lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(args.lock_file, "w", encoding="utf-8") as lfh:
        try:
            fcntl.flock(lfh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("ERROR: Another media_sync instance holds the lock.", file=sys.stderr)
            return 2

        runtime = MediaSyncRuntime(settings, apply=apply_effective, write_heartbeat=True)
        if args.once:
            res = runtime.run_cycle(force_all=True)
            print(render_pipeline_summary(res) if args.pipeline_markdown else json.dumps(res, indent=2))
            return 0

        stop_ev = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop_ev.set())
        if not logging.getLogger().handlers:
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        log = logging.getLogger("media_sync")

        try:
            while not stop_ev.is_set():
                try:
                    res = runtime.run_cycle()
                except Exception as exc:
                    log.error("%s", runtime._redact_log(f"Cycle failed ({type(exc).__name__}): {exc}"))
                    stop_ev.wait(settings.poll_interval_idle)
                    continue
                for err_msg in res.get("errors") or ():
                    log.warning("%s", runtime._redact_log(str(err_msg)))
                wait_sec = settings.poll_interval_active if res["active_work"] else settings.poll_interval_idle
                stop_ev.wait(wait_sec)
        finally:
            runtime.shutdown()
        return 0


if __name__ == "__main__":
    sys.exit(main())
