"""Optional, safe, idempotent first-run service presets for bootstrap_stack.py.

Reused identically by CLI (`scripts/bootstrap_stack.py --preset conservative`)
and the local Web Control Panel (`/api/bootstrap/preview` & `/api/bootstrap/apply`).

Guarantees:
  - Strictly opt-in (`preset_profile="none"` default; zero changes unless chosen).
  - Read-only dry-run default (`apply=False` executes 0 mutating requests and writes 0 backup files).
  - Only fills fresh/default upstream settings — NEVER overwrites user-customized values.
  - Fail-closed on unknown/unsupported upstream major versions (Radarr 7.x, Sonarr 4.x, SABnzbd 5.x).
  - Saves an atomic `0600` non-secret pre-write backup snapshot before mutating any setting;
    aborts fail-closed if the backup snapshot cannot be written.
  - Never disables auth, never creates fixed accounts/keys, never configures Usenet servers,
    indexers, forced quality upgrades, or automatic deletions.
  - Strict non-secret allowlist for SABnzbd `set_config` and additive-only `host_whitelist`
    (adds `'sabnzbd'` only, preserves existing container ID, never adds `'*'`).
  - No HTTP redirects (`allow_redirects=False`), no proxies (`disable_proxy=True`).
"""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any
import urllib.parse

from toolkit import installer_core as ic
from toolkit.http_client import HttpClient, sanitize_text

PRESET_PROFILES: tuple[str, ...] = ("none", "conservative")
PRESET_LANGS: tuple[str, ...] = ("en", "de")

SUPPORTED_RADARR_MAJOR = 7
SUPPORTED_SONARR_MAJOR = 4
SUPPORTED_SABNZBD_MAJOR = 5
SUPPORTED_BAZARR_MAJOR = 1

# Verified upstream defaults on pinned images:
#   - lscr.io/linuxserver/radarr:7.1.2.11103-ls332
#   - lscr.io/linuxserver/sonarr:4.0.20.3014-ls10
#   - lscr.io/linuxserver/sabnzbd:5.2.0-ls288
MIN_DELAY_MINUTES = 15
MAX_DELAY_MINUTES = 1440
MIN_DELAY_BYPASS_CF_SCORE = 1
MAX_DELAY_BYPASS_CF_SCORE = 100000

RADARR_NAMING_DEFAULTS = {
    "standardMovieFormat": "{Movie Title} ({Release Year}) {Quality Full}",
    "movieFolderFormat": "{Movie Title} ({Release Year})",
}
RADARR_NAMING_PRESET = {
    "renameMovies": True,
    "replaceIllegalCharacters": True,
    "colonReplacementFormat": "smart",
    "standardMovieFormat": "{Movie CleanTitle} ({Release Year}) [{Quality Full}]",
    "movieFolderFormat": "{Movie CleanTitle} ({Release Year})",
}
RADARR_NAMING_JELLYFIN_ID_PRESET = {
    "renameMovies": True,
    "replaceIllegalCharacters": True,
    "colonReplacementFormat": "smart",
    "standardMovieFormat": "{Movie CleanTitle} ({Release Year}) [imdbid-{ImdbId}] [{Quality Full}]",
    "movieFolderFormat": "{Movie CleanTitle} ({Release Year}) [imdbid-{ImdbId}]",
}

SONARR_NAMING_DEFAULTS = {
    "standardEpisodeFormat": "{Series Title} - S{season:00}E{episode:00} - {Episode Title} {Quality Full}",
    "seriesFolderFormat": "{Series Title}",
    "seasonFolderFormat": "Season {season}",
    "specialsFolderFormat": "Specials",
}
SONARR_NAMING_PRESET = {
    "renameEpisodes": True,
    "replaceIllegalCharacters": True,
    "multiEpisodeStyle": 5,
    "standardEpisodeFormat": "{Series CleanTitle} ({Series Year}) - S{season:00}E{episode:00} - {Episode CleanTitle} [{Quality Full}]",
    "seriesFolderFormat": "{Series CleanTitle} ({Series Year})",
    "seasonFolderFormat": "Season {season:00}",
    "specialsFolderFormat": "Specials",
}
SONARR_NAMING_JELLYFIN_ID_PRESET = {
    "renameEpisodes": True,
    "replaceIllegalCharacters": True,
    "multiEpisodeStyle": 5,
    "standardEpisodeFormat": "{Series CleanTitle} ({Series Year}) - S{season:00}E{episode:00} - {Episode CleanTitle} [{Quality Full}]",
    "seriesFolderFormat": "{Series CleanTitle} ({Series Year}) [tvdbid-{TvdbId}]",
    "seasonFolderFormat": "Season {season:00}",
    "specialsFolderFormat": "Specials",
}

ARR_MEDIAMGMT_CHANGES: dict[str, tuple[Any, Any]] = {
    # field: (upstream_default, conservative_preset_value)
    "downloadPropersAndRepacks": ("preferAndUpgrade", "doNotPrefer"),
    "minimumFreeSpaceWhenImporting": (100, 2048),
    "importExtraFiles": (False, True),
}

# Explicitly separate opt-in media-management flags (NEVER enabled by conservative alone).
ARR_AUTO_UNMONITOR_FIELD: dict[str, str] = {
    "radarr": "autoUnmonitorPreviouslyDownloadedMovies",
    "sonarr": "autoUnmonitorPreviouslyDownloadedEpisodes",
}
ARR_DELETE_EMPTY_FOLDERS_FIELD = "deleteEmptyFolders"

ARR_UI_DE_CHANGES: dict[str, tuple[Any, Any]] = {
    "firstDayOfWeek": (0, 1),
    "timeFormat": ("h(:mm)a", "HH:mm"),
    "shortDateFormat": ("MMM D YYYY", "YYYY-MM-DD"),
    # Verified live on radarr:7.1.2.11103-ls332 & sonarr:4.0.20.3014-ls10:
    # GET /api/v3/language maps 1=English, 4=German; PUT /api/v3/config/ui/1 -> HTTP 202, readback=4.
    "uiLanguage": (1, 4),
}

SAB_MISC_ALLOWLIST: frozenset[str] = frozenset({
    "download_dir",
    "complete_dir",
    "auto_browser",
    "check_new_rel",
    "language",
    "host_whitelist",
    # Opt-in low-impact / safety allowlist (verified live on sabnzbd:5.2.0-ls288).
    # Excludes deprecated `no_series_dupes` (auto-migrated to `no_smart_dupes` on startup),
    # nonexistent `empty_postproc` (returns null / rejected set_config on 5.2.0-ls288),
    # and host-sized `direct_unpack_threads` / `par2_threads` / `cache_limit` (sync_queue.py / manual).
    "ignore_samples",
    "no_dupes",
    "no_smart_dupes",
    "pause_on_post_processing",
    "nice",
    "ionice",
    "safe_postproc",
    "sfv_check",
    "fail_hopeless_jobs",
    "deobfuscate_final_filenames",
    "enable_recursive",
    "enable_par_cleanup",
    "flat_unpack",
    "folder_rename",
    "direct_unpack",
})

SAB_MISC_DEFAULTS_AND_TARGETS: dict[str, tuple[Any, Any]] = {
    "download_dir": ("Downloads/incomplete", "/data/usenet/incomplete"),
    "complete_dir": ("Downloads/complete", "/data/usenet/complete"),
    "auto_browser": (1, 0),
    "check_new_rel": (1, 0),
}

# Verified live on lscr.io/linuxserver/sabnzbd:5.2.0-ls288:
# - no_dupes=2 / no_smart_dupes=2 mean `nodupes-pause` (pause duplicates, never delete)
# - ignore_samples=1 & pause_on_post_processing=1 read back as bool True
# - /bin/nice and /bin/ionice are installed and execute cleanly inside container
SAB_LOW_IMPACT_DEFAULTS_AND_TARGETS: dict[str, tuple[Any, Any]] = {
    "ignore_samples": (0, 1),
    "no_dupes": (0, 2),
    "no_smart_dupes": (0, 2),
    "pause_on_post_processing": (0, 1),
    "nice": ("", "-n 19"),
    "ionice": ("", "-c3"),
}

# Portable non-surprising safety/integrity defaults verified live on sabnzbd:5.2.0-ls288.
# Shared keys (`pause_on_post_processing=1`, `direct_unpack=0`) match sync_queue.DEFAULT_SAB_MISC_BASE.
# Policy/host-sized keys (`unwanted_extensions`, `action_on_unwanted_extensions`, `cleanup_list`,
# `history_retention`, `queue_limit`, `enable_season_sorting`, `auto_disconnect`, `req_completion_rate`,
# `direct_unpack_threads`, `cache_limit`, `par2_threads`) stay intentionally manual / documented.
SAB_SAFETY_DEFAULTS_AND_TARGETS: dict[str, tuple[Any, Any]] = {
    "safe_postproc": (1, 1),
    "sfv_check": (1, 1),
    "fail_hopeless_jobs": (1, 1),
    "deobfuscate_final_filenames": (1, 1),
    "enable_recursive": (1, 1),
    "enable_par_cleanup": (1, 1),
    "flat_unpack": (0, 0),
    "folder_rename": (1, 1),
    "direct_unpack": (0, 0),
}

# Verified live on lscr.io/linuxserver/bazarr:v1.6.3-ls378 (GET /api/system/settings -> general).
# Strictly provider-free, profile-free, and auth-free. Policy keys (minimum_score*, upgrade_*,
# wanted_search_frequency*, ignore_*_subs, serie/movie_default_enabled, single_language, etc.) stay manual.
BAZARR_SAFE_GENERAL_DEFAULTS: dict[str, tuple[Any, Any]] = {
    "auto_update": (True, False),  # Never self-update inside pinned Docker container image
    "utf8_encode": (True, True),
    "use_embedded_subs": (True, True),
    "embedded_subs_show_desired": (True, True),
    "use_scenename": (True, True),
    "adaptive_searching": (True, True),
    "subfolder": ("current", "current"),
    "skip_hashing": (False, False),
}


def validate_preset_options(preset_profile: str, preset_lang: str) -> tuple[str, str]:
    """Validate preset selector values strictly against closed allowlists."""
    prof = str(preset_profile or "none").strip().lower()
    lang = str(preset_lang or "en").strip().lower()
    if prof not in PRESET_PROFILES:
        raise ValueError(f"Unsupported preset profile (allowed: {', '.join(PRESET_PROFILES)}).")
    if lang not in PRESET_LANGS:
        raise ValueError(f"Unsupported preset language (allowed: {', '.join(PRESET_LANGS)}).")
    return prof, lang


def validate_preset_extras(
    *,
    jellyfin_id_naming: Any = False,
    delay_minutes: Any = 0,
    delay_bypass_cf_score: Any = 0,
    arr_auto_unmonitor: Any = False,
    arr_delete_empty_folders: Any = False,
    arr_remove_completed: Any = False,
    arr_remove_failed: Any = False,
    prowlarr_anime_categories: Any = False,
    sab_low_impact: Any = False,
    sab_safety: Any = False,
    sab_allow_internal_host: Any = False,
    bazarr_link: Any = False,
    bazarr_defaults: Any = False,
) -> dict[str, Any]:
    """Validate separate opt-in Block B/C/WP-3 preset options strictly (reject bool-as-int)."""
    for name, val in (
        ("jellyfin_id_naming", jellyfin_id_naming),
        ("arr_auto_unmonitor", arr_auto_unmonitor),
        ("arr_delete_empty_folders", arr_delete_empty_folders),
        ("arr_remove_completed", arr_remove_completed),
        ("arr_remove_failed", arr_remove_failed),
        ("prowlarr_anime_categories", prowlarr_anime_categories),
        ("sab_low_impact", sab_low_impact),
        ("sab_safety", sab_safety),
        ("sab_allow_internal_host", sab_allow_internal_host),
        ("bazarr_link", bazarr_link),
        ("bazarr_defaults", bazarr_defaults),
    ):
        if not isinstance(val, bool):
            raise ValueError(f"{name} must be a boolean.")
    if isinstance(delay_minutes, bool) or not isinstance(delay_minutes, int):
        raise ValueError("delay_minutes must be an integer (0 to disable, or 15..1440).")
    if delay_minutes != 0 and not (MIN_DELAY_MINUTES <= delay_minutes <= MAX_DELAY_MINUTES):
        raise ValueError(
            f"delay_minutes must be 0 (disabled) or between {MIN_DELAY_MINUTES} and {MAX_DELAY_MINUTES}."
        )
    if isinstance(delay_bypass_cf_score, bool) or not isinstance(delay_bypass_cf_score, int):
        raise ValueError("delay_bypass_cf_score must be an integer (0 to disable, or 1..100000).")
    if delay_bypass_cf_score != 0:
        if delay_minutes <= 0:
            raise ValueError("delay_bypass_cf_score requires delay_minutes > 0.")
        if not (MIN_DELAY_BYPASS_CF_SCORE <= delay_bypass_cf_score <= MAX_DELAY_BYPASS_CF_SCORE):
            raise ValueError(
                f"delay_bypass_cf_score must be 0 (disabled) or between {MIN_DELAY_BYPASS_CF_SCORE} and {MAX_DELAY_BYPASS_CF_SCORE}."
            )
    return {
        "jellyfin_id_naming": jellyfin_id_naming,
        "delay_minutes": delay_minutes,
        "delay_bypass_cf_score": delay_bypass_cf_score,
        "arr_auto_unmonitor": arr_auto_unmonitor,
        "arr_delete_empty_folders": arr_delete_empty_folders,
        "arr_remove_completed": arr_remove_completed,
        "arr_remove_failed": arr_remove_failed,
        "prowlarr_anime_categories": prowlarr_anime_categories,
        "sab_low_impact": sab_low_impact,
        "sab_safety": sab_safety,
        "sab_allow_internal_host": sab_allow_internal_host,
        "bazarr_link": bazarr_link,
        "bazarr_defaults": bazarr_defaults,
    }


def _sab_val_matches(cur: Any, expected: Any) -> bool:
    """Compare SABnzbd config values normalizing bool/int flags (e.g. False == 0, True == 1)."""
    if isinstance(cur, bool):
        return (1 if cur else 0) == (1 if expected in (True, 1, "1") else 0) if expected in (True, False, 0, 1, "0", "1") else False
    if isinstance(expected, bool):
        return (1 if cur in (True, 1, "1") else 0) == (1 if expected else 0) if cur in (True, False, 0, 1, "0", "1") else False
    return cur == expected or str(cur) == str(expected)


def _parse_major_version(raw_version: Any) -> int | None:
    text = str(raw_version or "").strip()
    if not text:
        return None
    head = text.split(".", 1)[0].lstrip("vV")
    if head.isdigit():
        return int(head)
    return None


def _save_backup_snapshot(
    backup_file: Path,
    snapshot_entry: dict[str, Any],
) -> None:
    """Persist non-secret allowlisted pre-write snapshot atomically with mode 0600."""
    if backup_file.is_symlink():
        raise ValueError(f"Refusing symlink preset backup path: {backup_file}")
    existing: list[dict[str, Any]] = []
    if backup_file.is_file():
        try:
            loaded = json.loads(backup_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("snapshots"), list):
                existing = [item for item in loaded["snapshots"] if isinstance(item, dict)]
        except (OSError, json.JSONDecodeError, ValueError):
            existing = []
    existing.append(snapshot_entry)
    payload = {
        "schema_version": 1,
        "scope": "non_secret_first_run_presets_only",
        "snapshots": existing[-20:],
    }
    ic._atomic_write_private(backup_file, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _arr_put_section(
    *,
    client: HttpClient,
    base: str,
    headers: dict[str, str],
    endpoint: str,
    payload: dict[str, Any],
    timeout: float,
    service: str,
) -> tuple[bool, str]:
    obj_id = payload.get("id")
    url = f"{base}{endpoint}/{obj_id}" if isinstance(obj_id, int) else f"{base}{endpoint}"
    st, _, err = client.request(
        "PUT",
        url,
        headers=headers,
        data=payload,
        timeout=timeout,
        service=service,
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    if err is not None or st is None or st >= 400:
        return False, sanitize_text(err or f"HTTP {st}")
    return True, ""


def plan_and_apply_arr_presets(
    *,
    app: str,
    base_url: str,
    api_key: str,
    preset_lang: str,
    apply: bool,
    client: HttpClient,
    timeout: float,
    backup_file: Path | None,
    include_conservative: bool = True,
    jellyfin_id_naming: bool = False,
    delay_minutes: int = 0,
    delay_bypass_cf_score: int = 0,
    arr_auto_unmonitor: bool = False,
    arr_delete_empty_folders: bool = False,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """Inspect and optionally apply safe default-only presets for Radarr (7.x) or Sonarr (4.x)."""
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    backup_sections: dict[str, Any] = {}
    base = base_url.rstrip("/")
    headers = {"X-Api-Key": api_key, "Accept": "application/json"}
    expected_major = SUPPORTED_RADARR_MAJOR if app == "radarr" else SUPPORTED_SONARR_MAJOR

    def _rec(target: str, status: str, detail: str = "") -> None:
        entry: dict[str, Any] = {"service": app, "kind": "preset", "target": target, "status": status}
        entry["detail"] = sanitize_text(detail) if detail else ""
        actions.append(entry)

    want_naming = include_conservative or jellyfin_id_naming
    want_mm = include_conservative or arr_auto_unmonitor or arr_delete_empty_folders
    want_ui = include_conservative and preset_lang == "de"
    want_delay = delay_minutes > 0
    if not (want_naming or want_mm or want_ui or want_delay):
        return actions, errors, backup_sections

    # 1. Fail-closed upstream version check
    st_v, sys_status, err_v = client.request(
        "GET",
        f"{base}/api/v3/system/status",
        headers=headers,
        timeout=timeout,
        service=app,
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    if err_v is not None or st_v != 200 or not isinstance(sys_status, dict):
        msg = sanitize_text(err_v or f"HTTP {st_v}")
        errors.append(f"{app}: failed reading system/status ({msg})")
        _rec("version_check", "error", msg)
        return actions, errors, backup_sections

    raw_ver = str(sys_status.get("version") or "").strip()
    major = _parse_major_version(raw_ver)
    if major != expected_major:
        _rec("version_check", "skipped_unsupported_version", f"expected major {expected_major}.x, found {raw_ver or 'unknown'}")
        return actions, errors, backup_sections

    pending_puts: list[tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]]] = []

    # 2. Neutral Jellyfin-friendly (or opt-in [imdbid-]/[tvdbid-]) naming preset
    #    Only applies when rename=false and formats match upstream defaults (never renames existing library files).
    if want_naming:
        st_n, naming, err_n = client.request(
            "GET",
            f"{base}/api/v3/config/naming",
            headers=headers,
            timeout=timeout,
            service=app,
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )
        if err_n is not None or st_n != 200 or not isinstance(naming, dict):
            msg = sanitize_text(err_n or f"HTTP {st_n}")
            errors.append(f"{app}: failed reading config/naming ({msg})")
            _rec("naming", "error", msg)
        else:
            rename_key = "renameMovies" if app == "radarr" else "renameEpisodes"
            defaults = RADARR_NAMING_DEFAULTS if app == "radarr" else SONARR_NAMING_DEFAULTS
            if app == "radarr":
                target_vals = RADARR_NAMING_JELLYFIN_ID_PRESET if jellyfin_id_naming else RADARR_NAMING_PRESET
            else:
                target_vals = SONARR_NAMING_JELLYFIN_ID_PRESET if jellyfin_id_naming else SONARR_NAMING_PRESET
            target_label = "naming_jellyfin_id" if jellyfin_id_naming else "naming"
            already_match = all(naming.get(k) == v for k, v in target_vals.items())
            is_fresh_default = (naming.get(rename_key) is False) and all(
                naming.get(k) == v for k, v in defaults.items()
            )
            if already_match:
                _rec(target_label, "exists")
            elif not is_fresh_default:
                _rec(target_label, "skipped_customized", "existing naming settings preserved")
            else:
                prev_fields = {k: naming.get(k) for k in target_vals}
                updated = dict(naming)
                updated.update(target_vals)
                pending_puts.append((target_label, "/api/v3/config/naming", prev_fields, updated, dict(target_vals)))

    # 3. Media-management defaults (conservative + separate explicit opt-in flags)
    if want_mm:
        st_m, mm, err_m = client.request(
            "GET",
            f"{base}/api/v3/config/mediamanagement",
            headers=headers,
            timeout=timeout,
            service=app,
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )
        if err_m is not None or st_m != 200 or not isinstance(mm, dict):
            msg = sanitize_text(err_m or f"HTTP {st_m}")
            errors.append(f"{app}: failed reading config/mediamanagement ({msg})")
            _rec("mediamanagement", "error", msg)
        else:
            mm_changes: dict[str, tuple[Any, Any]] = {}
            if include_conservative:
                mm_changes.update(ARR_MEDIAMGMT_CHANGES)
            if arr_auto_unmonitor:
                mm_changes[ARR_AUTO_UNMONITOR_FIELD[app]] = (False, True)
            if arr_delete_empty_folders:
                mm_changes[ARR_DELETE_EMPTY_FOLDERS_FIELD] = (False, True)
            mm_updates: dict[str, Any] = {}
            mm_prev: dict[str, Any] = {}
            customized: list[str] = []
            for field, (def_val, target_val) in mm_changes.items():
                cur = mm.get(field)
                if cur == target_val:
                    continue
                if cur == def_val:
                    mm_prev[field] = cur
                    mm_updates[field] = target_val
                else:
                    customized.append(field)
            if mm_updates:
                updated = dict(mm)
                updated.update(mm_updates)
                pending_puts.append(("mediamanagement", "/api/v3/config/mediamanagement", mm_prev, updated, dict(mm_updates)))
            elif customized:
                _rec("mediamanagement", "skipped_customized", f"preserved: {', '.join(sorted(customized))}")
            else:
                _rec("mediamanagement", "exists")

    # 4. Optional German date/time UI locale defaults (only when conservative + preset_lang == "de")
    if want_ui:
        st_u, ui, err_u = client.request(
            "GET",
            f"{base}/api/v3/config/ui",
            headers=headers,
            timeout=timeout,
            service=app,
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )
        if err_u is not None or st_u != 200 or not isinstance(ui, dict):
            msg = sanitize_text(err_u or f"HTTP {st_u}")
            errors.append(f"{app}: failed reading config/ui ({msg})")
            _rec("ui_locale", "error", msg)
        else:
            ui_updates: dict[str, Any] = {}
            ui_prev: dict[str, Any] = {}
            ui_custom: list[str] = []
            for field, (def_val, target_val) in ARR_UI_DE_CHANGES.items():
                cur = ui.get(field)
                if cur == target_val:
                    continue
                if cur == def_val:
                    ui_prev[field] = cur
                    ui_updates[field] = target_val
                else:
                    ui_custom.append(field)
            if ui_updates:
                updated = dict(ui)
                updated.update(ui_updates)
                pending_puts.append(("ui_locale", "/api/v3/config/ui", ui_prev, updated, dict(ui_updates)))
            elif ui_custom:
                _rec("ui_locale", "skipped_customized", f"preserved: {', '.join(sorted(ui_custom))}")
            else:
                _rec("ui_locale", "exists")

    # 5. Optional DE Usenet delay profile (preserves enableTorrent / torrentDelay / preferredProtocol verbatim!)
    if want_delay:
        st_d, dps, err_d = client.request(
            "GET",
            f"{base}/api/v3/delayprofile",
            headers=headers,
            timeout=timeout,
            service=app,
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )
        if err_d is not None or st_d != 200 or not isinstance(dps, list):
            msg = sanitize_text(err_d or f"HTTP {st_d}")
            errors.append(f"{app}: failed reading delayprofile ({msg})")
            _rec("delay_profile", "error", msg)
        else:
            default_dps = [d for d in dps if isinstance(d, dict) and not (d.get("tags") or [])]
            if len(default_dps) != 1 or isinstance(default_dps[0].get("id"), bool) or not isinstance(default_dps[0].get("id"), int):
                _rec("delay_profile", "skipped_customized", "ambiguous or missing default delay profile")
            else:
                dp = default_dps[0]
                want_bypass = delay_bypass_cf_score > 0
                base_matches = dp.get("usenetDelay") == delay_minutes and dp.get("bypassIfHighestQuality") is False
                bypass_matches = (not want_bypass) or (
                    dp.get("bypassIfAboveCustomFormatScore") is True
                    and dp.get("minimumCustomFormatScore") == delay_bypass_cf_score
                )
                fresh_upstream = (
                    dp.get("enableUsenet") is True
                    and dp.get("usenetDelay") == 0
                    and dp.get("bypassIfHighestQuality") is True
                    and ((not want_bypass) or (
                        dp.get("bypassIfAboveCustomFormatScore") is False
                        and dp.get("minimumCustomFormatScore") == 0
                    ))
                )
                preset_upgrade_for_bypass = (
                    want_bypass
                    and dp.get("enableUsenet") is True
                    and base_matches
                    and dp.get("bypassIfAboveCustomFormatScore") is False
                    and dp.get("minimumCustomFormatScore") == 0
                )
                if base_matches and bypass_matches:
                    d_note = f"usenetDelay={delay_minutes}m"
                    if want_bypass:
                        d_note += f", bypassCF>={delay_bypass_cf_score}"
                    _rec("delay_profile", "exists", d_note)
                elif not (fresh_upstream or preset_upgrade_for_bypass):
                    _rec("delay_profile", "skipped_customized", "existing delay profile preserved")
                else:
                    prev_dp: dict[str, Any] = {
                        "usenetDelay": dp.get("usenetDelay"),
                        "bypassIfHighestQuality": dp.get("bypassIfHighestQuality"),
                    }
                    updated_dp = dict(dp)
                    updated_dp["usenetDelay"] = delay_minutes
                    updated_dp["bypassIfHighestQuality"] = False
                    expected_dp: dict[str, Any] = {
                        "usenetDelay": delay_minutes,
                        "bypassIfHighestQuality": False,
                    }
                    if want_bypass:
                        prev_dp["bypassIfAboveCustomFormatScore"] = dp.get("bypassIfAboveCustomFormatScore")
                        prev_dp["minimumCustomFormatScore"] = dp.get("minimumCustomFormatScore")
                        updated_dp["bypassIfAboveCustomFormatScore"] = True
                        updated_dp["minimumCustomFormatScore"] = delay_bypass_cf_score
                        expected_dp["bypassIfAboveCustomFormatScore"] = True
                        expected_dp["minimumCustomFormatScore"] = delay_bypass_cf_score
                    # Intentionally preserves enableTorrent, torrentDelay, preferredProtocol, tags, order verbatim!
                    pending_puts.append(
                        (
                            "delay_profile",
                            "/api/v3/delayprofile",
                            prev_dp,
                            updated_dp,
                            expected_dp,
                        )
                    )

    if not pending_puts:
        return actions, errors, backup_sections

    if not apply:
        for target_name, _ep, _prev, _upd, expected in pending_puts:
            if target_name == "delay_profile":
                cf_note = (
                    f", bypassCF>={expected['minimumCustomFormatScore']}"
                    if "minimumCustomFormatScore" in expected
                    else ""
                )
                detail = f"usenetDelay={expected['usenetDelay']}m{cf_note} (torrent setting preserved)"
            else:
                detail = ""
            _rec(target_name, "planned", detail)
        return actions, errors, backup_sections

    # Save non-secret pre-write backup BEFORE any mutation (fail-closed!)
    for target_name, _ep, prev_fields, _upd, _exp in pending_puts:
        backup_sections[target_name] = prev_fields
    if backup_file is not None:
        try:
            _save_backup_snapshot(
                backup_file,
                {
                    "timestamp": int(time.time()),
                    "service": app,
                    "version": raw_ver,
                    "previous": backup_sections,
                },
            )
        except (OSError, ValueError) as exc:
            msg = f"preset backup failed ({sanitize_text(type(exc).__name__)}); refusing mutations"
            errors.append(f"{app}: {msg}")
            for target_name, _ep, _prev, _upd, _exp in pending_puts:
                _rec(target_name, "error", msg)
            return actions, errors, {}

    for target_name, endpoint, _prev, payload, expected in pending_puts:
        ok, put_err = _arr_put_section(
            client=client,
            base=base,
            headers=headers,
            endpoint=endpoint,
            payload=payload,
            timeout=timeout,
            service=app,
        )
        if not ok:
            errors.append(f"{app}: failed updating preset '{target_name}' ({put_err})")
            _rec(target_name, "error", put_err)
            continue
        # Readback verification: confirm persisted state matches target values
        obj_id = payload.get("id")
        rb_url = f"{base}{endpoint}/{obj_id}" if endpoint == "/api/v3/delayprofile" and isinstance(obj_id, int) else f"{base}{endpoint}"
        st_rb, rb_obj, err_rb = client.request(
            "GET",
            rb_url,
            headers=headers,
            timeout=timeout,
            service=app,
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )
        if err_rb is not None or st_rb != 200 or not isinstance(rb_obj, dict):
            msg = f"readback failed ({sanitize_text(err_rb or f'HTTP {st_rb}')})"
            errors.append(f"{app}: preset '{target_name}' {msg}")
            _rec(target_name, "error", msg)
        elif any(rb_obj.get(k) != v for k, v in expected.items()):
            bad_keys = sorted(k for k, v in expected.items() if rb_obj.get(k) != v)
            msg = f"readback mismatch on {', '.join(bad_keys)}"
            errors.append(f"{app}: preset '{target_name}' {msg}")
            _rec(target_name, "error", msg)
        else:
            _rec(target_name, "updated")

    return actions, errors, backup_sections


def plan_and_apply_sabnzbd_presets(
    *,
    base_url: str,
    api_key: str,
    preset_lang: str,
    movies_category: str,
    tv_category: str,
    apply: bool,
    client: HttpClient,
    timeout: float,
    backup_file: Path | None,
    include_conservative: bool = True,
    sab_low_impact: bool = False,
    sab_safety: bool = False,
    sab_allow_internal_host: bool = False,
    sab_internal_host: str = "sabnzbd",
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """Inspect and optionally apply safe non-secret defaults for SABnzbd (5.x).

    Never touches Usenet servers, credentials, API keys, or auth settings.
    Adds exact internal hostname (default `'sabnzbd'`) additively to `host_whitelist`
    while keeping host checking ON (never adds `'*'`).
    """
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    backup_sections: dict[str, Any] = {}
    base = base_url.rstrip("/")

    def _rec(target: str, status: str, detail: str = "") -> None:
        entry: dict[str, Any] = {"service": "sabnzbd", "kind": "preset", "target": target, "status": status}
        entry["detail"] = sanitize_text(detail) if detail else ""
        actions.append(entry)

    want_whitelist = include_conservative or sab_allow_internal_host
    if not (include_conservative or sab_low_impact or sab_safety or want_whitelist):
        return actions, errors, backup_sections

    clean_wl_host = str(sab_internal_host or "").strip().lower()
    if want_whitelist and (not clean_wl_host or "*" in clean_wl_host or not all(c.isalnum() or c == "-" for c in clean_wl_host)):
        errors.append("sabnzbd: rejected invalid internal hostname for host_whitelist")
        _rec("misc.host_whitelist", "error", "invalid internal hostname")
        return actions, errors, backup_sections

    def _sab_get(params: dict[str, Any]) -> tuple[int | None, Any, str | None]:
        q = urllib.parse.urlencode({**params, "output": "json", "apikey": api_key})
        return client.request(
            "GET",
            f"{base}/api?{q}",
            timeout=timeout,
            service="sabnzbd",
            max_retries=0,
            allow_redirects=False,
            disable_proxy=True,
        )

    # 1. Fail-closed version check
    st_v, ver_obj, err_v = _sab_get({"mode": "version"})
    if err_v is not None or st_v != 200 or not isinstance(ver_obj, dict):
        msg = sanitize_text(err_v or f"HTTP {st_v}")
        errors.append(f"sabnzbd: failed reading version ({msg})")
        _rec("version_check", "error", msg)
        return actions, errors, backup_sections

    raw_ver = str(ver_obj.get("version") or "").strip()
    if _parse_major_version(raw_ver) != SUPPORTED_SABNZBD_MAJOR:
        _rec("version_check", "skipped_unsupported_version", f"expected major {SUPPORTED_SABNZBD_MAJOR}.x, found {raw_ver or 'unknown'}")
        return actions, errors, backup_sections

    # 2. Read current misc & categories (only read categories if conservative mode enabled)
    st_m, misc_obj, err_m = _sab_get({"mode": "get_config", "section": "misc"})
    if err_m is not None or st_m != 200 or not isinstance(misc_obj, dict):
        msg = sanitize_text(err_m or f"HTTP {st_m}")
        errors.append(f"sabnzbd: failed reading misc config ({msg})")
        _rec("misc", "error", msg)
        return actions, errors, backup_sections
    misc = misc_obj.get("config", {}).get("misc", {})
    if not isinstance(misc, dict):
        errors.append("sabnzbd: unexpected misc config response")
        _rec("misc", "error", "unexpected misc config response")
        return actions, errors, backup_sections

    targets: dict[str, tuple[Any, Any]] = {}
    if include_conservative:
        targets.update(SAB_MISC_DEFAULTS_AND_TARGETS)
    if sab_low_impact:
        targets.update(SAB_LOW_IMPACT_DEFAULTS_AND_TARGETS)
    if sab_safety:
        targets.update(SAB_SAFETY_DEFAULTS_AND_TARGETS)

    pending_misc: dict[str, tuple[Any, str]] = {}
    customized: list[str] = []
    for key, (def_val, target_val) in targets.items():
        if key not in SAB_MISC_ALLOWLIST:
            continue
        cur = misc.get(key)
        if _sab_val_matches(cur, target_val):
            continue
        if _sab_val_matches(cur, def_val):
            pending_misc[key] = (cur, str(target_val))
        else:
            customized.append(key)

    if include_conservative and preset_lang == "de":
        cur_lang = str(misc.get("language") or "").strip().lower()
        if cur_lang == "en":
            pending_misc["language"] = (cur_lang, "de")
        elif cur_lang != "de":
            customized.append("language")

    # Additive-only host_whitelist: append exact internal hostname without removing container ID or adding '*'
    if want_whitelist:
        raw_wl = misc.get("host_whitelist")
        wl_list = [str(x).strip() for x in raw_wl if str(x).strip()] if isinstance(raw_wl, list) else [
            p.strip() for p in str(raw_wl or "").split(",") if p.strip()
        ]
        if clean_wl_host not in [x.lower() for x in wl_list]:
            if "*" in wl_list:
                customized.append("host_whitelist")
            else:
                new_wl = [*wl_list, clean_wl_host]
                pending_misc["host_whitelist"] = (list(wl_list), ",".join(new_wl))

    # 3. Ensure movies/tv categories exist (conservative mode only; never modifies existing categories)
    missing_cats: list[str] = []
    if include_conservative:
        st_c, cat_obj, err_c = _sab_get({"mode": "get_config", "section": "categories"})
        existing_cats: set[str] = set()
        if err_c is not None or st_c != 200 or not isinstance(cat_obj, dict):
            msg = sanitize_text(err_c or f"HTTP {st_c}")
            errors.append(f"sabnzbd: failed reading categories ({msg})")
            _rec("categories", "error", msg)
        else:
            cat_rows = cat_obj.get("config", {}).get("categories", [])
            if isinstance(cat_rows, list):
                existing_cats = {str(r.get("name") or "").strip().lower() for r in cat_rows if isinstance(r, dict)}
            missing_cats = [c for c in (movies_category, tv_category) if c and c.strip().lower() not in existing_cats]

    if not pending_misc:
        if customized:
            _rec("misc", "skipped_customized", f"preserved: {', '.join(sorted(customized))}")
        else:
            _rec("misc", "exists")
    elif not apply:
        for k in sorted(pending_misc):
            _rec(f"misc.{k}", "planned")

    if include_conservative:
        if not missing_cats and not any(a["target"] == "categories" and a["status"] == "error" for a in actions):
            _rec("categories", "exists")
        elif missing_cats and not apply:
            for c in missing_cats:
                _rec(f"category.{c}", "planned")

    if not apply or (not pending_misc and not missing_cats):
        return actions, errors, backup_sections

    # Save non-secret pre-write backup BEFORE any mutation (fail-closed!)
    if pending_misc:
        backup_sections["misc"] = {k: prev for k, (prev, _new) in pending_misc.items()}
    if missing_cats:
        backup_sections["created_categories"] = list(missing_cats)
    if backup_file is not None:
        try:
            _save_backup_snapshot(
                backup_file,
                {
                    "timestamp": int(time.time()),
                    "service": "sabnzbd",
                    "version": raw_ver,
                    "previous": backup_sections,
                },
            )
        except (OSError, ValueError) as exc:
            msg = f"preset backup failed ({sanitize_text(type(exc).__name__)}); refusing mutations"
            errors.append(f"sabnzbd: {msg}")
            for k in sorted(pending_misc):
                _rec(f"misc.{k}", "error", msg)
            for c in missing_cats:
                _rec(f"category.{c}", "error", msg)
            return actions, errors, {}

    updated_misc_keys: dict[str, str] = {}
    for key in sorted(pending_misc):
        if key not in SAB_MISC_ALLOWLIST:
            continue
        _prev, new_val = pending_misc[key]
        st_s, res_s, err_s = _sab_get({"mode": "set_config", "section": "misc", "keyword": key, "value": new_val})
        ok_s = err_s is None and st_s == 200 and isinstance(res_s, dict) and "config" in res_s
        if not ok_s:
            msg = sanitize_text(err_s or f"HTTP {st_s}")
            errors.append(f"sabnzbd: failed updating misc.{key} ({msg})")
            _rec(f"misc.{key}", "error", msg)
        else:
            updated_misc_keys[key] = new_val

    # Readback verification for updated SABnzbd misc keys (normalizes bool/int & host_whitelist lists)
    if updated_misc_keys:
        st_rb, rb_obj, err_rb = _sab_get({"mode": "get_config", "section": "misc"})
        rb_misc = rb_obj.get("config", {}).get("misc", {}) if (err_rb is None and st_rb == 200 and isinstance(rb_obj, dict)) else None
        if not isinstance(rb_misc, dict):
            msg = f"readback failed ({sanitize_text(err_rb or f'HTTP {st_rb}')})"
            errors.append(f"sabnzbd: {msg}")
            for key in sorted(updated_misc_keys):
                _rec(f"misc.{key}", "error", msg)
        else:
            for key in sorted(updated_misc_keys):
                exp = updated_misc_keys[key]
                cur_rb = rb_misc.get(key)
                if key == "host_whitelist":
                    rb_items = [str(x).strip().lower() for x in cur_rb] if isinstance(cur_rb, list) else [
                        p.strip().lower() for p in str(cur_rb or "").split(",") if p.strip()
                    ]
                    exp_items = [p.strip().lower() for p in exp.split(",") if p.strip()]
                    matched = rb_items == exp_items
                else:
                    matched = _sab_val_matches(cur_rb, exp)
                if matched:
                    _rec(f"misc.{key}", "updated")
                else:
                    msg = f"readback mismatch for misc.{key}"
                    errors.append(f"sabnzbd: {msg}")
                    _rec(f"misc.{key}", "error", msg)

    for cat in missing_cats:
        st_sc, res_sc, err_sc = _sab_get({"mode": "set_config", "section": "categories", "name": cat, "dir": cat, "priority": -100})
        ok_sc = err_sc is None and st_sc == 200 and isinstance(res_sc, dict) and "config" in res_sc
        if not ok_sc:
            msg = sanitize_text(err_sc or f"HTTP {st_sc}")
            errors.append(f"sabnzbd: failed creating category '{cat}' ({msg})")
            _rec(f"category.{cat}", "error", msg)
        else:
            _rec(f"category.{cat}", "created")

    return actions, errors, backup_sections


def plan_and_apply_bazarr_defaults(
    *,
    base_url: str,
    api_key: str,
    apply: bool,
    client: HttpClient,
    timeout: float,
    backup_file: Path | None,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """Inspect and optionally apply safe provider-free general defaults for Bazarr (1.x).

    Strictly zero subtitle providers, language profiles, or auth settings touched.
    Never overwrites user-customized values; saves atomic 0600 backup before POST
    and verifies persisted values via GET readback.
    """
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    backup_sections: dict[str, Any] = {}
    base = base_url.rstrip("/")
    headers = {"X-API-KEY": api_key, "Accept": "application/json"}

    def _rec(target: str, status: str, detail: str = "") -> None:
        entry: dict[str, Any] = {"service": "bazarr", "kind": "preset", "target": target, "status": status}
        entry["detail"] = sanitize_text(detail) if detail else ""
        actions.append(entry)

    st_v, status_obj, err_v = client.request(
        "GET",
        f"{base}/api/system/status",
        headers=headers,
        timeout=timeout,
        service="bazarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    data_obj = status_obj.get("data") if isinstance(status_obj, dict) else None
    if err_v is not None or st_v != 200 or not isinstance(data_obj, dict):
        msg = sanitize_text(err_v or f"HTTP {st_v}")
        errors.append(f"bazarr: failed reading system/status ({msg})")
        _rec("version_check", "error", msg)
        return actions, errors, backup_sections

    raw_ver = str(data_obj.get("bazarr_version") or "").strip()
    if _parse_major_version(raw_ver) != SUPPORTED_BAZARR_MAJOR:
        _rec("version_check", "skipped_unsupported_version", f"expected major {SUPPORTED_BAZARR_MAJOR}.x, found {raw_ver or 'unknown'}")
        return actions, errors, backup_sections

    st_s, settings_obj, err_s = client.request(
        "GET",
        f"{base}/api/system/settings",
        headers=headers,
        timeout=timeout,
        service="bazarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    general = settings_obj.get("general") if (err_s is None and st_s == 200 and isinstance(settings_obj, dict)) else None
    if not isinstance(general, dict):
        msg = sanitize_text((err_s or f"HTTP {st_s}") if (err_s or st_s != 200) else "unexpected system/settings response")
        errors.append(f"bazarr: failed reading system/settings ({msg})")
        _rec("general_defaults", "error", msg)
        return actions, errors, backup_sections

    pending_form: dict[str, str] = {}
    pending_expected: dict[str, Any] = {}
    prev_fields: dict[str, Any] = {}
    customized: list[str] = []

    for key, (def_val, target_val) in BAZARR_SAFE_GENERAL_DEFAULTS.items():
        if key not in general:
            customized.append(f"{key}(missing)")
            continue
        cur = general.get(key)
        if cur == target_val and type(cur) is type(target_val):
            continue
        if cur == def_val and type(cur) is type(def_val):
            prev_fields[key] = cur
            pending_expected[key] = target_val
            pending_form[f"settings-general-{key}"] = (
                ("true" if target_val else "false") if isinstance(target_val, bool) else str(target_val)
            )
        else:
            customized.append(key)

    if not pending_expected:
        if customized:
            _rec("general_defaults", "skipped_customized", f"preserved: {', '.join(sorted(customized))}")
        else:
            _rec("general_defaults", "exists", "0 subtitle providers")
        return actions, errors, backup_sections

    if not apply:
        detail = f"keys={','.join(sorted(pending_expected))} (0 subtitle providers)"
        if customized:
            detail += f"; preserved: {', '.join(sorted(customized))}"
        _rec("general_defaults", "planned", detail)
        return actions, errors, backup_sections

    backup_sections["general"] = prev_fields
    if backup_file is not None:
        try:
            _save_backup_snapshot(
                backup_file,
                {
                    "timestamp": int(time.time()),
                    "service": "bazarr",
                    "version": raw_ver,
                    "previous": backup_sections,
                },
            )
        except (OSError, ValueError) as exc:
            msg = f"preset backup failed ({sanitize_text(type(exc).__name__)}); refusing mutations"
            errors.append(f"bazarr: {msg}")
            _rec("general_defaults", "error", msg)
            return actions, errors, {}

    st_p, _body_p, err_p = client.request(
        "POST",
        f"{base}/api/system/settings",
        headers=headers,
        form_data=pending_form,
        timeout=timeout,
        service="bazarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    if err_p is not None or st_p is None or not (200 <= st_p < 300):
        msg = sanitize_text(err_p or f"HTTP {st_p}")
        errors.append(f"bazarr: failed updating general defaults ({msg})")
        _rec("general_defaults", "error", msg)
        return actions, errors, backup_sections

    st_rb, rb_obj, err_rb = client.request(
        "GET",
        f"{base}/api/system/settings",
        headers=headers,
        timeout=timeout,
        service="bazarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    rb_gen = rb_obj.get("general") if (err_rb is None and st_rb == 200 and isinstance(rb_obj, dict)) else None
    if not isinstance(rb_gen, dict):
        msg = f"readback failed ({sanitize_text(err_rb or f'HTTP {st_rb}')})"
        errors.append(f"bazarr: {msg}")
        _rec("general_defaults", "error", msg)
        return actions, errors, backup_sections

    bad_keys = sorted(k for k, v in pending_expected.items() if rb_gen.get(k) != v or type(rb_gen.get(k)) is not type(v))
    if bad_keys:
        msg = f"readback mismatch on {', '.join(bad_keys)}"
        errors.append(f"bazarr: {msg}")
        _rec("general_defaults", "error", msg)
    else:
        _rec("general_defaults", "updated", f"keys={','.join(sorted(pending_expected))} (0 subtitle providers)")

    return actions, errors, backup_sections


def plan_and_apply_bazarr_links(
    *,
    base_url: str,
    api_key: str,
    targets: list[tuple[str, str, str]],
    apply: bool,
    client: HttpClient,
    timeout: float,
    backup_file: Path | None,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """Inspect and optionally link Bazarr (1.x) to Radarr/Sonarr internal URLs only.

    Verified live against lscr.io/linuxserver/bazarr:v1.6.3-ls378:
      - GET /api/system/status (X-API-KEY) returns data.bazarr_version
      - GET /api/system/settings returns general/radarr/sonarr dicts
      - POST /api/system/settings (application/x-www-form-urlencoded) returns HTTP 204
        and normalizes base_url '/' -> '' immediately without restart.

    Strictly zero subtitle providers, language profiles, or auth settings touched.
    Pre-write 0600 backup snapshot stores non-secret fields + apikey_was_set bool ONLY.
    """
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    backup_sections: dict[str, Any] = {}
    base = base_url.rstrip("/")
    headers = {"X-API-KEY": api_key, "Accept": "application/json"}

    def _rec(target: str, status: str, detail: str = "") -> None:
        entry: dict[str, Any] = {"service": "bazarr", "kind": "integration", "target": target, "status": status}
        entry["detail"] = sanitize_text(detail) if detail else ""
        actions.append(entry)

    st_v, status_obj, err_v = client.request(
        "GET",
        f"{base}/api/system/status",
        headers=headers,
        timeout=timeout,
        service="bazarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    data_obj = status_obj.get("data") if isinstance(status_obj, dict) else None
    if err_v is not None or st_v != 200 or not isinstance(data_obj, dict):
        msg = sanitize_text(err_v or f"HTTP {st_v}")
        errors.append(f"bazarr: failed reading system/status ({msg})")
        _rec("version_check", "error", msg)
        return actions, errors, backup_sections

    raw_ver = str(data_obj.get("bazarr_version") or "").strip()
    if _parse_major_version(raw_ver) != SUPPORTED_BAZARR_MAJOR:
        _rec("version_check", "skipped_unsupported_version", f"expected major {SUPPORTED_BAZARR_MAJOR}.x, found {raw_ver or 'unknown'}")
        return actions, errors, backup_sections

    st_s, settings_obj, err_s = client.request(
        "GET",
        f"{base}/api/system/settings",
        headers=headers,
        timeout=timeout,
        service="bazarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    if err_s is not None or st_s != 200 or not isinstance(settings_obj, dict):
        msg = sanitize_text(err_s or f"HTTP {st_s}")
        errors.append(f"bazarr: failed reading system/settings ({msg})")
        _rec("settings", "error", msg)
        return actions, errors, backup_sections

    general = settings_obj.get("general")
    if not isinstance(general, dict):
        errors.append("bazarr: unexpected system/settings response")
        _rec("settings", "error", "unexpected system/settings response")
        return actions, errors, backup_sections

    pending_form: dict[str, str] = {}
    pending_checks: list[tuple[str, str, int, bool, str]] = []
    for app, app_url, app_key in targets:
        if app not in ("radarr", "sonarr"):
            continue
        display = "Radarr" if app == "radarr" else "Sonarr"
        def_port = 7878 if app == "radarr" else 8989
        if not app_key:
            _rec(display, "skipped", f"{app.upper()}_API_KEY not set")
            continue
        sec = settings_obj.get(app)
        if not isinstance(sec, dict):
            _rec(display, "error", "unexpected settings section")
            errors.append(f"bazarr: unexpected {app} settings section")
            continue
        parsed = urllib.parse.urlparse(app_url)
        host = (parsed.hostname or app).strip()
        use_ssl = parsed.scheme.lower() == "https"
        port_val = int(parsed.port or (443 if use_ssl else def_port))
        use_flag = general.get(f"use_{app}") is True
        cur_ip = str(sec.get("ip") or "").strip()
        try:
            cur_port = int(sec.get("port")) if sec.get("port") is not None else -1
        except (TypeError, ValueError):
            cur_port = -1
        cur_base = str(sec.get("base_url") or "").strip().rstrip("/")
        cur_ssl = bool(sec.get("ssl") is True)
        cur_has_key = bool(str(sec.get("apikey") or "").strip())

        already_linked = (
            use_flag
            and cur_ip.lower() == host.lower()
            and cur_port == port_val
            and cur_base == ""
            and cur_ssl == use_ssl
            and cur_has_key
        )
        if already_linked:
            _rec(display, "exists")
            continue

        is_fresh_default = (
            (general.get(f"use_{app}") is False)
            and cur_ip in ("127.0.0.1", "localhost", "")
            and cur_port == def_port
            and cur_base == ""
            and cur_ssl is False
            and not cur_has_key
        )
        if not is_fresh_default:
            _rec(display, "skipped_customized", f"existing {display} settings preserved")
            continue

        backup_sections[app] = {
            f"use_{app}": general.get(f"use_{app}"),
            "ip": cur_ip,
            "port": cur_port,
            "base_url": str(sec.get("base_url") or ""),
            "ssl": cur_ssl,
            "apikey_was_set": cur_has_key,
        }
        pending_form[f"settings-general-use_{app}"] = "true"
        pending_form[f"settings-{app}-ip"] = host
        pending_form[f"settings-{app}-port"] = str(port_val)
        pending_form[f"settings-{app}-base_url"] = "/"
        pending_form[f"settings-{app}-ssl"] = "true" if use_ssl else "false"
        pending_form[f"settings-{app}-apikey"] = app_key
        pending_checks.append((app, host, port_val, use_ssl, app_key))

    if not pending_checks:
        return actions, errors, backup_sections

    if not apply:
        for app, host, port_val, _use_ssl, _key in pending_checks:
            display = "Radarr" if app == "radarr" else "Sonarr"
            _rec(display, "planned", f"{host}:{port_val} (0 subtitle providers)")
        return actions, errors, backup_sections

    if backup_file is not None:
        try:
            _save_backup_snapshot(
                backup_file,
                {
                    "timestamp": int(time.time()),
                    "service": "bazarr",
                    "version": raw_ver,
                    "previous": backup_sections,
                },
            )
        except (OSError, ValueError) as exc:
            msg = f"preset backup failed ({sanitize_text(type(exc).__name__)}); refusing mutations"
            errors.append(f"bazarr: {msg}")
            for app, _host, _port_val, _use_ssl, _key in pending_checks:
                _rec("Radarr" if app == "radarr" else "Sonarr", "error", msg)
            return actions, errors, {}

    st_p, _body_p, err_p = client.request(
        "POST",
        f"{base}/api/system/settings",
        headers=headers,
        form_data=pending_form,
        timeout=timeout,
        service="bazarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    if err_p is not None or st_p is None or not (200 <= st_p < 300):
        msg = sanitize_text(err_p or f"HTTP {st_p}")
        errors.append(f"bazarr: failed updating system/settings ({msg})")
        for app, _host, _port_val, _use_ssl, _key in pending_checks:
            _rec("Radarr" if app == "radarr" else "Sonarr", "error", msg)
        return actions, errors, backup_sections

    # Readback verification (Bazarr normalizes base_url '/' -> '')
    st_rb, rb_obj, err_rb = client.request(
        "GET",
        f"{base}/api/system/settings",
        headers=headers,
        timeout=timeout,
        service="bazarr",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    )
    rb_gen = rb_obj.get("general") if (err_rb is None and st_rb == 200 and isinstance(rb_obj, dict)) else None
    if not isinstance(rb_gen, dict) or not isinstance(rb_obj, dict):
        msg = f"readback failed ({sanitize_text(err_rb or f'HTTP {st_rb}')})"
        errors.append(f"bazarr: {msg}")
        for app, _host, _port_val, _use_ssl, _key in pending_checks:
            _rec("Radarr" if app == "radarr" else "Sonarr", "error", msg)
        return actions, errors, backup_sections

    for app, host, port_val, use_ssl, app_key in pending_checks:
        display = "Radarr" if app == "radarr" else "Sonarr"
        sec = rb_obj.get(app) if isinstance(rb_obj.get(app), dict) else {}
        try:
            rb_port = int(sec.get("port")) if sec.get("port") is not None else -1
        except (TypeError, ValueError):
            rb_port = -1
        matched = (
            rb_gen.get(f"use_{app}") is True
            and str(sec.get("ip") or "").strip().lower() == host.lower()
            and rb_port == port_val
            and str(sec.get("base_url") or "").strip().rstrip("/") == ""
            and bool(sec.get("ssl") is True) == use_ssl
            and str(sec.get("apikey") or "") == app_key
        )
        if matched:
            _rec(display, "updated", f"{host}:{port_val} (0 subtitle providers)")
        else:
            msg = f"readback mismatch for {app}"
            errors.append(f"bazarr: {msg}")
            _rec(display, "error", msg)

    return actions, errors, backup_sections
