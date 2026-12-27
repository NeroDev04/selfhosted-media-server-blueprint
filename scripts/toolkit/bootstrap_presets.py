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

# Verified upstream defaults on pinned images:
#   - lscr.io/linuxserver/radarr:7.1.2.11103-ls332
#   - lscr.io/linuxserver/sonarr:4.0.20.3014-ls10
#   - lscr.io/linuxserver/sabnzbd:5.2.0-ls288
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

ARR_MEDIAMGMT_CHANGES: dict[str, tuple[Any, Any]] = {
    # field: (upstream_default, conservative_preset_value)
    "downloadPropersAndRepacks": ("preferAndUpgrade", "doNotPrefer"),
    "minimumFreeSpaceWhenImporting": (100, 2048),
    "importExtraFiles": (False, True),
}

ARR_UI_DE_CHANGES: dict[str, tuple[Any, Any]] = {
    "firstDayOfWeek": (0, 1),
    "timeFormat": ("h(:mm)a", "HH:mm"),
    "shortDateFormat": ("MMM D YYYY", "YYYY-MM-DD"),
}

SAB_MISC_ALLOWLIST: frozenset[str] = frozenset({
    "download_dir",
    "complete_dir",
    "auto_browser",
    "check_new_rel",
    "language",
    "host_whitelist",
})

SAB_MISC_DEFAULTS_AND_TARGETS: dict[str, tuple[Any, Any]] = {
    "download_dir": ("Downloads/incomplete", "/data/usenet/incomplete"),
    "complete_dir": ("Downloads/complete", "/data/usenet/complete"),
    "auto_browser": (1, 0),
    "check_new_rel": (1, 0),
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
        if detail:
            entry["detail"] = sanitize_text(detail)
        else:
            entry["detail"] = ""
        actions.append(entry)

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

    pending_puts: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []

    # 2. Neutral Jellyfin-friendly naming preset (only when rename=false and formats equal upstream defaults)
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
        target_vals = RADARR_NAMING_PRESET if app == "radarr" else SONARR_NAMING_PRESET
        already_match = all(naming.get(k) == v for k, v in target_vals.items())
        is_fresh_default = (naming.get(rename_key) is False) and all(
            naming.get(k) == v for k, v in defaults.items()
        )
        if already_match:
            _rec("naming", "exists")
        elif not is_fresh_default:
            _rec("naming", "skipped_customized", "existing naming settings preserved")
        else:
            prev_fields = {k: naming.get(k) for k in target_vals}
            updated = dict(naming)
            updated.update(target_vals)
            pending_puts.append(("naming", "/api/v3/config/naming", prev_fields, updated))

    # 3. Conservative media-management defaults (per-field; never overwrites customized fields)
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
        mm_updates: dict[str, Any] = {}
        mm_prev: dict[str, Any] = {}
        customized: list[str] = []
        for field, (def_val, target_val) in ARR_MEDIAMGMT_CHANGES.items():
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
            pending_puts.append(("mediamanagement", "/api/v3/config/mediamanagement", mm_prev, updated))
        elif customized:
            _rec("mediamanagement", "skipped_customized", f"preserved: {', '.join(sorted(customized))}")
        else:
            _rec("mediamanagement", "exists")

    # 4. Optional German date/time UI locale defaults (only when preset_lang == "de")
    if preset_lang == "de":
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
                pending_puts.append(("ui_locale", "/api/v3/config/ui", ui_prev, updated))
            elif ui_custom:
                _rec("ui_locale", "skipped_customized", f"preserved: {', '.join(sorted(ui_custom))}")
            else:
                _rec("ui_locale", "exists")

    if not pending_puts:
        return actions, errors, backup_sections

    if not apply:
        for target_name, _ep, _prev, _upd in pending_puts:
            _rec(target_name, "planned")
        return actions, errors, backup_sections

    # Save non-secret pre-write backup BEFORE any mutation (fail-closed!)
    for target_name, _ep, prev_fields, _upd in pending_puts:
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
            for target_name, _ep, _prev, _upd in pending_puts:
                _rec(target_name, "error", msg)
            return actions, errors, {}

    for target_name, endpoint, _prev, payload in pending_puts:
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
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """Inspect and optionally apply safe non-secret defaults for SABnzbd (5.x).

    Never touches Usenet servers, credentials, API keys, or auth settings.
    Adds `'sabnzbd'` additively to `host_whitelist` while keeping host checking ON.
    """
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    backup_sections: dict[str, Any] = {}
    base = base_url.rstrip("/")

    def _rec(target: str, status: str, detail: str = "") -> None:
        entry: dict[str, Any] = {"service": "sabnzbd", "kind": "preset", "target": target, "status": status}
        if detail:
            entry["detail"] = sanitize_text(detail)
        else:
            entry["detail"] = ""
        actions.append(entry)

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

    # 2. Read current misc & categories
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

    pending_misc: dict[str, tuple[Any, str]] = {}
    customized: list[str] = []
    for key, (def_val, target_val) in SAB_MISC_DEFAULTS_AND_TARGETS.items():
        if key not in SAB_MISC_ALLOWLIST:
            continue
        cur = misc.get(key)
        if _sab_val_matches(cur, target_val):
            continue
        if _sab_val_matches(cur, def_val):
            pending_misc[key] = (cur, str(target_val))
        else:
            customized.append(key)

    if preset_lang == "de":
        cur_lang = str(misc.get("language") or "").strip().lower()
        if cur_lang == "en":
            pending_misc["language"] = (cur_lang, "de")
        elif cur_lang != "de":
            customized.append("language")

    # Additive-only host_whitelist: append 'sabnzbd' without removing container ID or adding '*'
    raw_wl = misc.get("host_whitelist")
    wl_list = [str(x).strip() for x in raw_wl if str(x).strip()] if isinstance(raw_wl, list) else [
        p.strip() for p in str(raw_wl or "").split(",") if p.strip()
    ]
    if "sabnzbd" not in [x.lower() for x in wl_list]:
        if "*" in wl_list:
            customized.append("host_whitelist")
        else:
            new_wl = [*wl_list, "sabnzbd"]
            pending_misc["host_whitelist"] = (list(wl_list), ",".join(new_wl))

    # 3. Ensure movies/tv categories exist (never modifies existing categories)
    st_c, cat_obj, err_c = _sab_get({"mode": "get_config", "section": "categories"})
    existing_cats: set[str] = set()
    if err_c is not None or st_c != 200 or not isinstance(cat_obj, dict):
        msg = sanitize_text(err_c or f"HTTP {st_c}")
        errors.append(f"sabnzbd: failed reading categories ({msg})")
        _rec("categories", "error", msg)
        missing_cats: list[str] = []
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
            _rec(f"misc.{key}", "updated")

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
