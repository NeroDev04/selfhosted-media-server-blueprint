"""Environment-driven configuration for the generic media management daemon.

All defaults are fail-closed and non-destructive:
  - dry_run defaults to True (mutating actions require explicit opt-in).
  - retention_delete_enabled defaults to False (proposal-only mode).
  - stage3_delete_favorites defaults to False.
  - All external service URLs and API keys default to empty (disabled).
"""

from __future__ import annotations

from dataclasses import dataclass
import os


def env_str(key: str, default: str = "") -> str:
    value = os.getenv(key)
    return value.strip() if value and value.strip() else default


def env_bool(key: str, default: bool = False) -> bool:
    raw = env_str(key).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def env_float(key: str, default: float) -> float:
    raw = env_str(key)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def env_int(key: str, default: int, *, min_val: int = 0, max_val: int = 100000) -> int:
    raw = env_str(key)
    if not raw:
        return default
    try:
        return max(min_val, min(max_val, int(raw)))
    except ValueError:
        return default


def env_csv_frozenset(key: str, default: frozenset[str]) -> frozenset[str]:
    raw = env_str(key)
    if not raw:
        return default
    items = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return frozenset(items) if items else default


DEFAULT_PROTECTED_TAGS: frozenset[str] = frozenset(
    {
        "keep",
        "permanent",
        "protected",
        "fav",
        "favorite",
        "favorit",
        "dnd",
        "pinned",
        "save",
        "archive",
        "archiv",
        "important",
        "retain",
    }
)


@dataclass(frozen=True)
class SyncSettings:
    # Optional service endpoints and credentials (empty = integration disabled)
    jellyfin_url: str = ""
    jellyfin_key: str = ""
    radarr_url: str = ""
    radarr_key: str = ""
    sonarr_url: str = ""
    sonarr_key: str = ""
    sabnzbd_url: str = ""
    sabnzbd_key: str = ""
    seerr_url: str = ""
    seerr_key: str = ""
    maintainerr_url: str = ""
    notify_webhook_url: str = ""
    notify_format: str = "generic"
    lang: str = "en"
    discord_card_style: str = "modern"
    service_alert_fail_threshold: int = 0

    # Storage & runtime paths
    data_dir: str = "./runtime/data"
    media_dir: str = "./runtime/media"
    downloads_dir: str = ""
    canary_name: str = ".mount_ok"
    require_separate_device: bool = True
    heartbeat_file: str = "/tmp/media_sync_heartbeat"
    state_file: str = "./runtime/data/media_sync_state.json"

    # Safety & operational gates (safe defaults!)
    dry_run: bool = True
    retention_delete_enabled: bool = False
    stage3_delete_favorites: bool = False
    require_ffprobe: bool = False

    # Polling & cadence (seconds)
    poll_interval_active: float = 5.0
    poll_interval_idle: float = 15.0
    auto_import_settle_sec: float = 90.0
    force_import_settle_sec: float = 15.0
    fatal_grace_sec: float = 60.0
    stuck_deadman_sec: float = 900.0
    missing_min_cycles: int = 5
    missing_min_sec: float = 300.0
    queue_cadence_sec: float = 15.0
    consistency_cadence_sec: float = 120.0
    retention_cadence_sec: float = 300.0
    backlog_cadence_sec: float = 180.0
    cleanup_cadence_sec: float = 600.0
    card_dedup_ttl_sec: float = 600.0

    # Retry circuit breaker
    retry_max_attempts: int = 3
    retry_cooldown_sec: float = 600.0
    retry_lockout_sec: float = 6 * 3600.0
    retry_long_lockout_sec: float = 24 * 3600.0

    # 3-stage storage thresholds (hysteresis)
    storage_stage1_trigger_pct: float = 80.0
    storage_stage1_target_pct: float = 75.0
    storage_stage2_trigger_pct: float = 90.0
    storage_stage2_target_pct: float = 85.0
    storage_stage2_min_age_hours: float = 24.0
    storage_stage3_trigger_pct: float = 95.0
    storage_stage3_target_pct: float = 92.0
    retention_min_days: int = 60
    inactive_watch_days: int = 60
    ssd_emergency_free_gb: float = 30.0

    # Optional dynamic downloader throttling (disabled by default)
    sab_throttle_enabled: bool = False
    sab_throttle_moderate_limit: str = "25M"
    sab_throttle_heavy_limit: str = "10M"
    throttle_cpu_high: float = 80.0
    throttle_cpu_low: float = 60.0
    throttle_cpu_critical: float = 90.0
    throttle_iowait_low: float = 12.0
    throttle_iowait_high: float = 25.0
    throttle_iowait_critical: float = 40.0
    sab_throttle_cooldown_sec: float = 60.0
    extra_local_cidrs: tuple[str, ...] = ()

    # Protected tags & excluded service usernames (no hardcoded personal names)
    protected_tags: frozenset[str] = DEFAULT_PROTECTED_TAGS
    service_usernames: frozenset[str] = frozenset()

    # Optional active automation task flags (ALL disabled / proposal-only by default!)
    enable_auto_import: bool = False
    enable_queue_healing: bool = False
    enable_backlog_search: bool = False
    enable_favorite_sync: bool = False
    enable_maintainerr_guard: bool = False
    enable_deletion_sync: bool = False
    enable_request_healing: bool = False
    enable_usenet_cleanup: bool = False
    usenet_cleanup_max_age_hours: float = 72.0
    incomplete_dir: str = ""
    incomplete_max_age_hours: float = 24.0
    backlog_search_cooldown_sec: float = 6 * 3600.0
    backlog_episode_grace_sec: float = 1800.0
    favorite_tag_name: str = "favorite"

    # Extended parity modules (ALL disabled / read-only by default!)
    live_cards_enabled: bool = False
    live_cards_mode: str = "simple"
    live_cards_min_edit_sec: float = 30.0
    live_cards_max_active: int = 5
    live_cards_max_creates_per_cycle: int = 2
    live_cards_delete_on_complete: bool = False
    live_cards_minimize_data: bool = True
    live_cards_show_requester: bool = False
    live_cards_show_storage: bool = False
    live_cards_public_url: str = ""
    live_cards_poster_hosts: frozenset[str] = frozenset({"image.tmdb.org", "images.tmdb.org", "artworks.thetvdb.com"})
    enable_access_sync: bool = False
    access_map_file: str = ""
    access_confirm_hash: str = ""
    access_max_changes: int = 5
    access_plan_max_age_sec: float = 3600.0
    deletion_sync_seerr_requests: bool = False
    deletion_max_per_cycle: int = 3
    deletion_confirm_hash: str = ""
    deletion_plan_max_age_sec: float = 3600.0
    deletion_missing_min_cycles: int = 5
    deletion_missing_min_sec: float = 300.0
    maintainerr_min_age_days: int = 60
    enable_unfound_movies: bool = False
    unfound_grace_sec: float = 7200.0
    enable_sab_queue_control: bool = False
    sab_purge_deleted: bool = False
    enable_force_import: bool = False
    force_import_min_size_mb: float = 50.0
    enable_orphan_import: bool = False
    orphan_settle_sec: float = 180.0
    enable_collection_sync: bool = False
    collection_policy_file: str = ""
    collection_confirm_hash: str = ""
    collection_max_changes: int = 5
    collection_plan_max_age_sec: float = 3600.0
    retention_season_level: bool = False
    enable_season_quarantine: bool = False
    season_quarantine_dir: str = ""
    season_quarantine_confirm_hash: str = ""
    season_quarantine_plan_max_age_sec: float = 3600.0
    season_quarantine_max_seasons: int = 1
    season_quarantine_purge_enabled: bool = False
    season_quarantine_auto_resume_sab: bool = False
    enable_auto_retention: bool = False
    auto_retention_confirm_irreversible: bool = False
    auto_retention_allow_delete_last_season: bool = False
    auto_retention_max_per_cycle: int = 1
    auto_retention_failed_cooldown_sec: float = 21600.0
    auto_retention_allowed_roots: tuple[str, ...] = ()
    favorite_sync_remove_unfavorited: bool = False
    enable_sab_tuning_apply: bool = False
    enable_scan_guard: bool = False
    scan_guard_stable_cycles: int = 3
    scan_guard_pause_jellyfin_task: bool = False
    scan_guard_alerts_enabled: bool = False
    scan_guard_confirm_identity_hash: str = ""
    enable_first_import_scan: bool = True

    @classmethod
    def from_env(cls) -> SyncSettings:
        raw_cidrs = env_str("MEDIA_SYNC_LOCAL_CIDRS")
        cidrs = tuple(c.strip() for c in raw_cidrs.split(",") if c.strip())
        return cls(
            jellyfin_url=env_str("JELLYFIN_URL"),
            jellyfin_key=env_str("JELLYFIN_API_KEY"),
            radarr_url=env_str("RADARR_URL"),
            radarr_key=env_str("RADARR_API_KEY"),
            sonarr_url=env_str("SONARR_URL"),
            sonarr_key=env_str("SONARR_API_KEY"),
            sabnzbd_url=env_str("SABNZBD_URL"),
            sabnzbd_key=env_str("SABNZBD_API_KEY"),
            seerr_url=env_str("SEERR_URL"),
            seerr_key=env_str("SEERR_API_KEY"),
            maintainerr_url=env_str("MAINTAINERR_URL"),
            notify_webhook_url=env_str("NOTIFY_WEBHOOK_URL"),
            notify_format=env_str("NOTIFY_FORMAT", "generic").lower(),
            lang=(env_str("MEDIA_SYNC_LANG") or env_str("NOTIFY_LANG") or "en").lower(),
            discord_card_style=(env_str("DISCORD_CARD_STYLE", "modern").lower() or "modern"),
            service_alert_fail_threshold=env_int("SERVICE_ALERT_FAIL_THRESHOLD", 0, min_val=0, max_val=100),
            data_dir=env_str("DATA_ROOT", "./runtime/data"),
            media_dir=env_str("MEDIA_DIR", "./runtime/media"),
            downloads_dir=env_str("MEDIA_SYNC_DOWNLOADS_DIR", ""),
            canary_name=env_str("MOUNT_GUARD_CANARY_NAME", ".mount_ok"),
            require_separate_device=env_bool("MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE", True),
            heartbeat_file=env_str("MEDIA_SYNC_HEARTBEAT_FILE", "/tmp/media_sync_heartbeat"),
            state_file=env_str("MEDIA_SYNC_STATE_FILE", "./runtime/data/media_sync_state.json"),
            dry_run=env_bool("MEDIA_SYNC_DRY_RUN", True),
            retention_delete_enabled=env_bool("MEDIA_SYNC_RETENTION_DELETE_ENABLED", False),
            stage3_delete_favorites=env_bool("MEDIA_SYNC_STAGE3_DELETE_FAVORITES", False),
            require_ffprobe=env_bool("MEDIA_SYNC_REQUIRE_FFPROBE", False),
            poll_interval_active=env_float("POLL_INTERVAL_ACTIVE", 5.0),
            poll_interval_idle=env_float("POLL_INTERVAL_IDLE", 15.0),
            auto_import_settle_sec=env_float("AUTO_IMPORT_SETTLE_SEC", 90.0),
            force_import_settle_sec=env_float("FORCE_IMPORT_SETTLE_SEC", 15.0),
            fatal_grace_sec=env_float("MEDIA_SYNC_FATAL_GRACE_SEC", 60.0),
            stuck_deadman_sec=env_float("MEDIA_SYNC_STUCK_DEADMAN_SEC", 900.0),
            missing_min_cycles=env_int("MEDIA_SYNC_MISSING_MIN_CYCLES", 5, min_val=1, max_val=100),
            missing_min_sec=env_float("MEDIA_SYNC_MISSING_MIN_SEC", 300.0),
            queue_cadence_sec=env_float("MEDIA_SYNC_QUEUE_CADENCE_SEC", 15.0),
            consistency_cadence_sec=env_float("MEDIA_SYNC_CONSISTENCY_CADENCE_SEC", 120.0),
            retention_cadence_sec=env_float("MEDIA_SYNC_RETENTION_CADENCE_SEC", 300.0),
            backlog_cadence_sec=env_float("MEDIA_SYNC_BACKLOG_CADENCE_SEC", 180.0),
            cleanup_cadence_sec=env_float("MEDIA_SYNC_CLEANUP_CADENCE_SEC", 600.0),
            card_dedup_ttl_sec=env_float("MEDIA_SYNC_CARD_DEDUP_TTL_SEC", 600.0),
            retry_max_attempts=env_int("MEDIA_SYNC_RETRY_MAX_ATTEMPTS", 3, min_val=1, max_val=20),
            retry_cooldown_sec=env_float("MEDIA_SYNC_RETRY_COOLDOWN_SEC", 600.0),
            retry_lockout_sec=env_float("MEDIA_SYNC_RETRY_LOCKOUT_SEC", 6 * 3600.0),
            retry_long_lockout_sec=env_float("MEDIA_SYNC_RETRY_LONG_LOCKOUT_SEC", 24 * 3600.0),
            storage_stage1_trigger_pct=env_float("STORAGE_STAGE1_TRIGGER_PCT", 80.0),
            storage_stage1_target_pct=env_float("STORAGE_STAGE1_TARGET_PCT", 75.0),
            storage_stage2_trigger_pct=env_float("STORAGE_STAGE2_TRIGGER_PCT", 90.0),
            storage_stage2_target_pct=env_float("STORAGE_STAGE2_TARGET_PCT", 85.0),
            storage_stage2_min_age_hours=env_float("STORAGE_STAGE2_MIN_AGE_HOURS", 24.0),
            storage_stage3_trigger_pct=env_float("STORAGE_STAGE3_TRIGGER_PCT", 95.0),
            storage_stage3_target_pct=env_float("STORAGE_STAGE3_TARGET_PCT", 92.0),
            retention_min_days=env_int("RETENTION_MIN_DAYS", 60, min_val=0, max_val=3650),
            inactive_watch_days=env_int("RETENTION_INACTIVE_WATCH_DAYS", 60, min_val=0, max_val=3650),
            ssd_emergency_free_gb=env_float("SSD_EMERGENCY_FREE_GB", 30.0),
            sab_throttle_enabled=env_bool("SAB_THROTTLE_ENABLED", False),
            sab_throttle_moderate_limit=env_str("SAB_THROTTLE_MODERATE_LIMIT", "25M"),
            sab_throttle_heavy_limit=env_str("SAB_THROTTLE_HEAVY_LIMIT", "10M"),
            throttle_cpu_high=env_float("THROTTLE_CPU_HIGH", 80.0),
            throttle_cpu_low=env_float("THROTTLE_CPU_LOW", 60.0),
            throttle_cpu_critical=env_float("THROTTLE_CPU_CRITICAL", 90.0),
            throttle_iowait_low=env_float("THROTTLE_IOWAIT_LOW", 12.0),
            throttle_iowait_high=env_float("THROTTLE_IOWAIT_HIGH", 25.0),
            throttle_iowait_critical=env_float("THROTTLE_IOWAIT_CRITICAL", 40.0),
            sab_throttle_cooldown_sec=env_float("SAB_THROTTLE_COOLDOWN_SEC", 60.0),
            extra_local_cidrs=cidrs,
            protected_tags=env_csv_frozenset("MEDIA_SYNC_PROTECTED_TAGS", DEFAULT_PROTECTED_TAGS),
            service_usernames=env_csv_frozenset("MEDIA_SYNC_SERVICE_USERS", frozenset()),
            enable_auto_import=env_bool("MEDIA_SYNC_ENABLE_AUTO_IMPORT", False),
            enable_queue_healing=env_bool("MEDIA_SYNC_ENABLE_QUEUE_HEALING", False),
            enable_backlog_search=env_bool("MEDIA_SYNC_ENABLE_BACKLOG_SEARCH", False),
            enable_favorite_sync=env_bool("MEDIA_SYNC_ENABLE_FAVORITE_SYNC", False),
            enable_maintainerr_guard=env_bool("MEDIA_SYNC_ENABLE_MAINTAINERR_GUARD", False),
            enable_deletion_sync=env_bool("MEDIA_SYNC_ENABLE_DELETION_SYNC", False),
            enable_request_healing=env_bool("MEDIA_SYNC_ENABLE_REQUEST_HEALING", False),
            enable_usenet_cleanup=env_bool("MEDIA_SYNC_ENABLE_USENET_CLEANUP", False),
            usenet_cleanup_max_age_hours=env_float("MEDIA_SYNC_USENET_CLEANUP_MAX_AGE_HOURS", 72.0),
            incomplete_dir=env_str("MEDIA_SYNC_INCOMPLETE_DIR", ""),
            incomplete_max_age_hours=env_float("MEDIA_SYNC_INCOMPLETE_MAX_AGE_HOURS", 24.0),
            backlog_search_cooldown_sec=env_float("MEDIA_SYNC_BACKLOG_SEARCH_COOLDOWN_SEC", 6 * 3600.0),
            backlog_episode_grace_sec=env_float("MEDIA_SYNC_BACKLOG_EPISODE_GRACE_SEC", 1800.0),
            favorite_tag_name=env_str("MEDIA_SYNC_FAVORITE_TAG", "favorite").lower(),
            live_cards_enabled=env_bool("MEDIA_SYNC_LIVE_CARDS_ENABLED", False),
            live_cards_mode=(env_str("MEDIA_SYNC_LIVE_CARDS_MODE", "simple").lower() or "simple"),
            live_cards_min_edit_sec=env_float("MEDIA_SYNC_LIVE_CARDS_MIN_EDIT_SEC", 30.0),
            live_cards_max_active=env_int("MEDIA_SYNC_LIVE_CARDS_MAX_ACTIVE", 5, min_val=1, max_val=20),
            live_cards_max_creates_per_cycle=env_int("MEDIA_SYNC_LIVE_CARDS_MAX_CREATES_PER_CYCLE", 2, min_val=1, max_val=10),
            live_cards_delete_on_complete=env_bool("MEDIA_SYNC_LIVE_CARDS_DELETE_ON_COMPLETE", False),
            live_cards_minimize_data=env_bool("MEDIA_SYNC_LIVE_CARDS_MINIMIZE_DATA", True),
            live_cards_show_requester=env_bool("MEDIA_SYNC_LIVE_CARDS_SHOW_REQUESTER", False),
            live_cards_show_storage=env_bool("MEDIA_SYNC_LIVE_CARDS_SHOW_STORAGE", False),
            live_cards_public_url=env_str("MEDIA_SYNC_LIVE_CARDS_PUBLIC_URL", "").rstrip("/"),
            live_cards_poster_hosts=env_csv_frozenset(
                "MEDIA_SYNC_LIVE_CARDS_POSTER_HOSTS",
                frozenset({"image.tmdb.org", "images.tmdb.org", "artworks.thetvdb.com"}),
            ),
            enable_access_sync=env_bool("MEDIA_SYNC_ENABLE_ACCESS_SYNC", False),
            access_map_file=env_str("MEDIA_SYNC_ACCESS_MAP_FILE", ""),
            access_confirm_hash=env_str("MEDIA_SYNC_ACCESS_CONFIRM_HASH", ""),
            access_max_changes=env_int("MEDIA_SYNC_ACCESS_MAX_CHANGES", 5, min_val=1, max_val=50),
            access_plan_max_age_sec=env_float("MEDIA_SYNC_ACCESS_PLAN_MAX_AGE_SEC", 3600.0),
            deletion_sync_seerr_requests=env_bool("MEDIA_SYNC_DELETION_SYNC_SEERR_REQUESTS", False),
            deletion_max_per_cycle=env_int("MEDIA_SYNC_DELETION_MAX_PER_CYCLE", 3, min_val=1, max_val=50),
            deletion_confirm_hash=env_str("MEDIA_SYNC_DELETION_CONFIRM_HASH", ""),
            deletion_plan_max_age_sec=env_float("MEDIA_SYNC_DELETION_PLAN_MAX_AGE_SEC", 3600.0),
            deletion_missing_min_cycles=env_int("MEDIA_SYNC_DELETION_MISSING_MIN_CYCLES", 5, min_val=1, max_val=100),
            deletion_missing_min_sec=env_float("MEDIA_SYNC_DELETION_MISSING_MIN_SEC", 300.0),
            maintainerr_min_age_days=env_int("MEDIA_SYNC_MAINTAINERR_MIN_AGE_DAYS", 60, min_val=0, max_val=3650),
            enable_unfound_movies=env_bool("MEDIA_SYNC_ENABLE_UNFOUND_MOVIES", False),
            unfound_grace_sec=env_float("MEDIA_SYNC_UNFOUND_GRACE_SEC", 7200.0),
            enable_sab_queue_control=env_bool("MEDIA_SYNC_ENABLE_SAB_QUEUE_CONTROL", False),
            sab_purge_deleted=env_bool("MEDIA_SYNC_SAB_PURGE_DELETED", False),
            enable_force_import=env_bool("MEDIA_SYNC_ENABLE_FORCE_IMPORT", False),
            force_import_min_size_mb=env_float("MEDIA_SYNC_FORCE_IMPORT_MIN_SIZE_MB", 50.0),
            enable_orphan_import=env_bool("MEDIA_SYNC_ENABLE_ORPHAN_IMPORT", False),
            orphan_settle_sec=env_float("MEDIA_SYNC_ORPHAN_SETTLE_SEC", 180.0),
            enable_collection_sync=env_bool("MEDIA_SYNC_ENABLE_COLLECTION_SYNC", False),
            collection_policy_file=env_str("MEDIA_SYNC_COLLECTION_POLICY_FILE", ""),
            collection_confirm_hash=env_str("MEDIA_SYNC_COLLECTION_CONFIRM_HASH", ""),
            collection_max_changes=env_int("MEDIA_SYNC_COLLECTION_MAX_CHANGES", 5, min_val=1, max_val=50),
            collection_plan_max_age_sec=env_float("MEDIA_SYNC_COLLECTION_PLAN_MAX_AGE_SEC", 3600.0),
            retention_season_level=env_bool("MEDIA_SYNC_RETENTION_SEASON_LEVEL", False),
            enable_season_quarantine=env_bool("MEDIA_SYNC_ENABLE_SEASON_QUARANTINE", False),
            season_quarantine_dir=env_str("MEDIA_SYNC_SEASON_QUARANTINE_DIR", ""),
            season_quarantine_confirm_hash=env_str("MEDIA_SYNC_SEASON_QUARANTINE_CONFIRM_HASH", ""),
            season_quarantine_plan_max_age_sec=env_float("MEDIA_SYNC_SEASON_QUARANTINE_PLAN_MAX_AGE_SEC", 3600.0),
            season_quarantine_max_seasons=env_int("MEDIA_SYNC_SEASON_QUARANTINE_MAX_SEASONS", 1, min_val=1, max_val=20),
            season_quarantine_purge_enabled=env_bool("MEDIA_SYNC_SEASON_QUARANTINE_PURGE_ENABLED", False),
            season_quarantine_auto_resume_sab=env_bool("MEDIA_SYNC_SEASON_QUARANTINE_AUTO_RESUME_SAB", False),
            enable_auto_retention=env_bool("MEDIA_SYNC_ENABLE_AUTO_RETENTION", False),
            auto_retention_confirm_irreversible=env_bool("MEDIA_SYNC_AUTO_RETENTION_CONFIRM_IRREVERSIBLE", False),
            auto_retention_allow_delete_last_season=env_bool("MEDIA_SYNC_AUTO_RETENTION_ALLOW_DELETE_LAST_SEASON", False),
            auto_retention_max_per_cycle=env_int("MEDIA_SYNC_AUTO_RETENTION_MAX_PER_CYCLE", 1, min_val=1, max_val=5),
            auto_retention_failed_cooldown_sec=env_float("MEDIA_SYNC_AUTO_RETENTION_FAILED_COOLDOWN_SEC", 21600.0),
            auto_retention_allowed_roots=tuple(p.strip() for p in env_str("MEDIA_SYNC_AUTO_RETENTION_ALLOWED_ROOTS", "").split(",") if p.strip()),
            favorite_sync_remove_unfavorited=env_bool("MEDIA_SYNC_FAVORITE_SYNC_REMOVE_UNFAVORITED", False),
            enable_sab_tuning_apply=env_bool("MEDIA_SYNC_ENABLE_SAB_TUNING_APPLY", False),
            enable_scan_guard=env_bool("MEDIA_SYNC_ENABLE_SCAN_GUARD", False),
            scan_guard_stable_cycles=env_int("MEDIA_SYNC_SCAN_GUARD_STABLE_CYCLES", 3, min_val=1, max_val=100),
            scan_guard_pause_jellyfin_task=env_bool("MEDIA_SYNC_SCAN_GUARD_PAUSE_JELLYFIN_TASK", False),
            scan_guard_alerts_enabled=env_bool("MEDIA_SYNC_SCAN_GUARD_ALERTS_ENABLED", False),
            scan_guard_confirm_identity_hash=env_str("MEDIA_SYNC_SCAN_GUARD_CONFIRM_IDENTITY_HASH", ""),
            enable_first_import_scan=env_bool("MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN", True),
        )

    def validate(self) -> list[str]:
        """Validate configuration invariants; return list of human-readable errors."""
        errors: list[str] = []
        if self.poll_interval_active <= 0 or self.poll_interval_idle < self.poll_interval_active:
            errors.append("Polling intervals must satisfy 0 < POLL_INTERVAL_ACTIVE <= POLL_INTERVAL_IDLE.")
        if self.notify_format not in ("generic", "discord"):
            errors.append("NOTIFY_FORMAT must be 'generic' or 'discord'.")
        if self.lang not in ("en", "de"):
            errors.append("MEDIA_SYNC_LANG (or NOTIFY_LANG) must be 'en' or 'de'.")
        if self.discord_card_style not in ("modern", "classic"):
            errors.append("DISCORD_CARD_STYLE must be 'modern' or 'classic'.")

        stages = [
            ("stage1", self.storage_stage1_target_pct, self.storage_stage1_trigger_pct),
            ("stage2", self.storage_stage2_target_pct, self.storage_stage2_trigger_pct),
            ("stage3", self.storage_stage3_target_pct, self.storage_stage3_trigger_pct),
        ]
        for name, target, trigger in stages:
            if not (0.0 < target < trigger <= 100.0):
                errors.append(f"Invalid storage hysteresis for {name}: require 0 < target ({target}) < trigger ({trigger}) <= 100.")
        if not (self.storage_stage1_trigger_pct < self.storage_stage2_trigger_pct < self.storage_stage3_trigger_pct):
            errors.append("Storage trigger percentages must strictly increase across stages 1, 2, and 3.")
        if not (self.throttle_cpu_low < self.throttle_cpu_high <= self.throttle_cpu_critical <= 100.0):
            errors.append("CPU throttle thresholds must satisfy low < high <= critical <= 100.")
        if not (0.0 <= self.throttle_iowait_low <= self.throttle_iowait_high <= self.throttle_iowait_critical <= 100.0):
            errors.append("I/O wait throttle thresholds must satisfy 0 <= low <= high <= critical <= 100.")
        if self.sab_throttle_cooldown_sec < 0.0:
            errors.append("SAB_THROTTLE_COOLDOWN_SEC must be >= 0.0.")
        if self.usenet_cleanup_max_age_hours < 1.0:
            errors.append("MEDIA_SYNC_USENET_CLEANUP_MAX_AGE_HOURS must be >= 1.0.")
        if self.incomplete_max_age_hours < 1.0:
            errors.append("MEDIA_SYNC_INCOMPLETE_MAX_AGE_HOURS must be >= 1.0.")
        import math

        if not math.isfinite(self.backlog_search_cooldown_sec) or self.backlog_search_cooldown_sec < 60.0:
            errors.append("MEDIA_SYNC_BACKLOG_SEARCH_COOLDOWN_SEC must be a finite number >= 60.0.")

        for env_name, val in (
            ("MEDIA_SYNC_QUEUE_CADENCE_SEC", self.queue_cadence_sec),
            ("MEDIA_SYNC_CONSISTENCY_CADENCE_SEC", self.consistency_cadence_sec),
            ("MEDIA_SYNC_RETENTION_CADENCE_SEC", self.retention_cadence_sec),
            ("MEDIA_SYNC_BACKLOG_CADENCE_SEC", self.backlog_cadence_sec),
            ("MEDIA_SYNC_CLEANUP_CADENCE_SEC", self.cleanup_cadence_sec),
            ("MEDIA_SYNC_BACKLOG_EPISODE_GRACE_SEC", self.backlog_episode_grace_sec),
        ):
            if not math.isfinite(val) or val < 0.0:
                errors.append(f"{env_name} must be a finite number >= 0.0.")
        if self.live_cards_mode not in ("simple", "pipeline"):
            errors.append("MEDIA_SYNC_LIVE_CARDS_MODE must be 'simple' or 'pipeline'.")
        if self.live_cards_public_url:
            import urllib.parse

            parsed_pub = urllib.parse.urlparse(self.live_cards_public_url)
            if (
                parsed_pub.scheme != "https"
                or not parsed_pub.hostname
                or parsed_pub.username
                or parsed_pub.password
                or any(ch.isspace() for ch in self.live_cards_public_url)
            ):
                errors.append("MEDIA_SYNC_LIVE_CARDS_PUBLIC_URL must be empty or a valid https:// URL without credentials.")
        if self.live_cards_min_edit_sec < 1.0:
            errors.append("MEDIA_SYNC_LIVE_CARDS_MIN_EDIT_SEC must be >= 1.0.")
        if self.unfound_grace_sec < 60.0:
            errors.append("MEDIA_SYNC_UNFOUND_GRACE_SEC must be >= 60.0.")
        if self.force_import_min_size_mb < 1.0:
            errors.append("MEDIA_SYNC_FORCE_IMPORT_MIN_SIZE_MB must be >= 1.0.")
        if not (1 <= self.auto_retention_max_per_cycle <= 5):
            errors.append("MEDIA_SYNC_AUTO_RETENTION_MAX_PER_CYCLE must be between 1 and 5.")
        if self.auto_retention_failed_cooldown_sec < 60.0:
            errors.append("MEDIA_SYNC_AUTO_RETENTION_FAILED_COOLDOWN_SEC must be >= 60.0.")
        if not (1 <= self.scan_guard_stable_cycles <= 100):
            errors.append("MEDIA_SYNC_SCAN_GUARD_STABLE_CYCLES must be between 1 and 100.")
        return errors

    def configured_services(self) -> list[str]:
        """Return names of services with sufficient URL/key configuration."""
        out: list[str] = []
        if self.jellyfin_url and self.jellyfin_key:
            out.append("jellyfin")
        if self.radarr_url and self.radarr_key:
            out.append("radarr")
        if self.sonarr_url and self.sonarr_key:
            out.append("sonarr")
        if self.sabnzbd_url and self.sabnzbd_key:
            out.append("sabnzbd")
        if self.seerr_url and self.seerr_key:
            out.append("seerr")
        if self.maintainerr_url:
            out.append("maintainerr")
        return out
