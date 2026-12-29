#!/usr/bin/env python3
"""Optional Recyclarr v9 config generator referencing official TRaSH Guides profile IDs.

License & safety posture:
  - Contains ZERO bundled third-party YAML dumps, custom-format regexes, or JSON definitions.
  - References ONLY official TRaSH Guides quality profile `trash_id` values (verified against
    `ghcr.io/recyclarr/recyclarr:9.1.0`) and official docs (`https://trash-guides.info/`,
    `https://recyclarr.dev/`).
  - Preconfigures ZERO indexers, Usenet providers, download clients, or API keys.
    API keys are referenced strictly via `!env_var RADARR_API_KEY` / `!env_var SONARR_API_KEY`.
  - Safe defaults: `upgrade.allowed: false` (no forced upgrades), `reset_unmatched_scores.enabled: false`,
    `delete_old_custom_formats: false` (no automatic deletions).
  - Dry-run by default; `--apply` requires matching `--confirm-plan <plan_sha256>`.
  - Never silently overwrites an existing customized `recyclarr.yml` (requires `--allow-overwrite`
    and writes an atomic `0600` backup first; aborts fail-closed if backup fails or path is a symlink).
  - Fail-closed on unsupported Recyclarr major versions (only v9 supported).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from toolkit import installer_core as ic  # noqa: E402
from toolkit.http_client import sanitize_text  # noqa: E402

SUPPORTED_RECYCLARR_MAJOR = 9
RECYCLARR_SCHEMA_URL = "https://schemas.recyclarr.dev/v9/config-schema.json"
RESOLUTIONS: tuple[str, ...] = ("1080p", "4k")
PROFILE_VARIANTS: tuple[str, ...] = ("standard", "alternative")
STORAGE_TIERS: tuple[str, ...] = ("compact", "balanced", "performance")
AUDIO_TIERS: tuple[str, ...] = ("default", "compatible", "hq")
CODEC_PREFS: tuple[str, ...] = ("default", "allow-x265")
NAMING_PRESETS: tuple[str, ...] = ("none", "jellyfin-id")
PROFILE_LANGS: tuple[str, ...] = ("en", "de")
SUPPORTED_SERVICES: tuple[str, ...] = ("radarr", "sonarr")

# Official TRaSH Guides custom-format-group `trash_id`s verified live via
# `ghcr.io/recyclarr/recyclarr:9.1.0 list custom-format-groups <service> --details`.
# Reference IDs only — zero bundled third-party YAML bodies or CF regexes.
CF_GROUP_IDS: dict[str, dict[str, str]] = {
    "radarr": {
        "audio_formats": "9d5acd8f1da78dfbae788182f7605200",        # [Audio] Audio Formats
        "golden_rule_hd": "f8bf8eab4617f12dfdbd16303d8da245",       # [Optional] Golden Rule HD (x265 HD)
        "golden_rule_uhd": "ff204bbcecdd487d1cefcefdbf0c278d",      # [Optional] Golden Rule UHD (x265 no HDR/DV)
        "dv_no_hdr_fallback": "7fc2751eef7e6bdc70b74136e5e35c76",   # [HDR Formats] DV (w/o HDR fallback)
    },
    "sonarr": {
        "audio_formats": "e9a1944a254e6f8a9da63083f7ae15cb",        # [Audio] Audio Formats
        "golden_rule_hd": "158188097a58d7687dee647e04af0da3",       # [Optional] Golden Rule HD (x265 HD)
        "golden_rule_uhd": "e3f37512790f00d0e89e54fe5e790d1c",      # [Optional] Golden Rule UHD (x265 no HDR/DV)
        "dv_no_hdr_fallback": "d776a1ea912a117d66d83b880ff2055d",   # [HDR Formats] DV (w/o HDR fallback)
    },
}

# Verified attachment mode of `[Audio] Audio Formats` per profile instance in `recyclarr:9.1.0`.
AUDIO_FORMATS_DEFAULT_INSTANCES: frozenset[str] = frozenset(
    {
        "uhd-bluray-web",
        "radarr-german-uhd-bluray-web",
        "radarr-german-uhd-bluray-web-alternative",
    }
)
AUDIO_FORMATS_OPTIONAL_INSTANCES: frozenset[str] = frozenset(
    {
        "sonarr-web-1080p-alternative",
        "sonarr-web-2160p-alternative",
    }
)

# Official TRaSH Guides quality profile `trash_id`s verified live via `recyclarr:9.1.0 list quality-profiles`.
# Reference only — no third-party YAML bodies or custom-format rules are bundled.
TRASH_PROFILES: dict[tuple[str, str, str], dict[str, str]] = {
    # (service, profile_lang, resolution_variant) -> metadata
    ("radarr", "en", "1080p"): {
        "trash_id": "d1d67249d3890e49bc12e275d989a7e9",
        "name": "HD Bluray + WEB",
        "instance": "hd-bluray-web",
        "url": "https://trash-guides.info/Radarr/radarr-setup-quality-profiles/#hd-bluray-web",
    },
    ("radarr", "en", "1080p-compact"): {
        "trash_id": "e8c5acb741363a0dbda67d3978f4912f",
        "name": "WEB 1080p",
        "instance": "radarr-web-1080p",
        "url": "https://trash-guides.info/Radarr/radarr-setup-quality-profiles/#web-1080p",
    },
    ("radarr", "en", "4k"): {
        "trash_id": "64fb5f9858489bdac2af690e27c8f42f",
        "name": "UHD Bluray + WEB",
        "instance": "uhd-bluray-web",
        "url": "https://trash-guides.info/Radarr/radarr-setup-quality-profiles/#uhd-bluray-web",
    },
    ("radarr", "en", "4k-compact"): {
        "trash_id": "0537bd27bcf8da604f30a862343b1742",
        "name": "WEB 2160p",
        "instance": "radarr-web-2160p",
        "url": "https://trash-guides.info/Radarr/radarr-setup-quality-profiles/#web-2160p",
    },
    ("radarr", "de", "1080p"): {
        "trash_id": "2b90e905c99490edc7c7a5787443748b",
        "name": "[German] HD Bluray + WEB",
        "instance": "radarr-german-hd-bluray-web",
        "url": "https://trash-guides.info/Radarr/radarr-setup-quality-profiles/#german-hd-bluray-web",
    },
    ("radarr", "de", "4k"): {
        "trash_id": "27cc3d153c0a799fd139ef1ff4c4cc42",
        "name": "[German] UHD Bluray + WEB",
        "instance": "radarr-german-uhd-bluray-web",
        "url": "https://trash-guides.info/Radarr/radarr-setup-quality-profiles/#german-uhd-bluray-web",
    },
    ("radarr", "de", "4k-alt"): {
        "trash_id": "425da1ba30711b55d2eb371437ec98d7",
        "name": "[German] UHD Bluray + WEB (Alternative)",
        "instance": "radarr-german-uhd-bluray-web-alternative",
        "url": "https://trash-guides.info/Radarr/radarr-setup-quality-profiles/#german-uhd-bluray-web",
    },
    ("sonarr", "en", "1080p"): {
        "trash_id": "72dae194fc92bf828f32cde7744e51a1",
        "name": "WEB-1080p",
        "instance": "sonarr-web-1080p",
        "url": "https://trash-guides.info/Sonarr/sonarr-setup-quality-profiles/#web-1080p",
    },
    ("sonarr", "en", "1080p-alt"): {
        "trash_id": "9d142234e45d6143785ac55f5a9e8dc9",
        "name": "WEB-1080p (Alternative)",
        "instance": "sonarr-web-1080p-alternative",
        "url": "https://trash-guides.info/Sonarr/sonarr-setup-quality-profiles/#web-1080p-alternative",
    },
    ("sonarr", "en", "4k"): {
        "trash_id": "d1498e7d189fbe6c7110ceaabb7473e6",
        "name": "WEB-2160p",
        "instance": "sonarr-web-2160p",
        "url": "https://trash-guides.info/Sonarr/sonarr-setup-quality-profiles/#web-2160p",
    },
    ("sonarr", "en", "4k-alt"): {
        "trash_id": "dfa5eaae7894077ad6449169b6eb03e0",
        "name": "WEB-2160p (Alternative)",
        "instance": "sonarr-web-2160p-alternative",
        "url": "https://trash-guides.info/Sonarr/sonarr-setup-quality-profiles/#web-2160p-alternative",
    },
    ("sonarr", "de", "1080p"): {
        "trash_id": "dca7e5e9e99c703bcbdaaa471dd40e98",
        "name": "[German] HD Bluray + WEB",
        "instance": "sonarr-german-hd-bluray-web",
        "url": "https://trash-guides.info/Sonarr/sonarr-setup-quality-profiles/#german-hd-bluray-web",
    },
    ("sonarr", "de", "4k"): {
        "trash_id": "3b0fa37fddaaefc931b75f2889d4b4f5",
        "name": "[German] UHD Bluray + WEB",
        "instance": "sonarr-german-uhd-bluray-web",
        "url": "https://trash-guides.info/Sonarr/sonarr-setup-quality-profiles/#german-uhd-bluray-web",
    },
    ("sonarr", "de", "4k-alt"): {
        "trash_id": "7324309a7d1e10dc0dc2cea6c70ed852",
        "name": "[German] UHD Bluray + WEB (Alternative)",
        "instance": "sonarr-german-uhd-bluray-web-alternative",
        "url": "https://trash-guides.info/Sonarr/sonarr-setup-quality-profiles/#german-uhd-bluray-web",
    },
}

_MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "title": "=== Blueprint Recyclarr v9 TRaSH Profile Generator ===",
        "mode_dry": "Mode:        DRY-RUN (no files written)",
        "mode_apply": "Mode:        APPLY",
        "status": "Status:      {status}",
        "plan_hash": "Plan SHA256: {sha}",
        "output": "Target YAML: {path}",
        "backup": "Backup:      {note}",
        "profiles": "\nSelected official TRaSH Guides references (zero bundled YAML dumps):",
        "warnings": "\nWarnings:",
        "next_steps": "\nNext Steps (preview before syncing!):",
        "step_apply": "To write this exact YAML: add --apply --confirm-plan {sha}",
        "step_overwrite": "Existing recyclarr.yml differs; review diff and pass --allow-overwrite to back up (0600) and replace it.",
        "step_preview": "Start Recyclarr v9 via Compose (`RECYCLARR_API_KEY` >=32 chars or `RECYCLARR_API_KEY_FILE` in 0600 .env), run `docker compose --profile quality-profiles exec recyclarr recyclarr sync --preview`, and run `restart recyclarr` after editing recyclarr.yml.",
        "step_sources": "Zero indexers, Usenet providers, or API keys are embedded; keys are read from !env_var RADARR_API_KEY / SONARR_API_KEY.",
        "err_major": "Unsupported Recyclarr major version ({ver}). Only Recyclarr {expected}.x is supported (fail-closed).",
        "err_symlink": "Refusing symlink path: {path}",
        "err_confirm": "Refusing --apply without exact matching --confirm-plan <plan_sha256> from --dry-run.",
        "err_exists": "Refusing to overwrite existing recyclarr.yml without --allow-overwrite.",
        "warn_missing_key": "{env_key} is empty/missing in the inspected .env (value withheld). Set it locally before running Recyclarr.",
        "warn_de_compact": "German TRaSH profiles do not publish WEB-only variants; selected Bluray + WEB profile for storage tier 'compact'.",
        "warn_no_alternative": "No official TRaSH '(Alternative)' profile exists for {service}/{profile_lang}/{resolution}; kept standard profile '{name}'.",
        "warn_audio_compat_noop": "[Audio] Audio Formats is not enabled by default on '{name}'; compatible audio tier requires no extra skip.",
        "warn_audio_hq_already_default": "[Audio] Audio Formats is already enabled by default on '{name}'; no extra add needed.",
        "warn_audio_hq_unsupported": "TRaSH Guides does not attach '[Audio] Audio Formats' to '{name}' in Recyclarr 9.x; leaving audio scoring unchanged.",
        "warn_dv_hd_noop": "--exclude-dv-no-hdr only applies to 4K/UHD profiles; skipped for 1080p profile '{name}'.",
        "tuning_line": "Tuning:      variant={variant}  audio={audio}  codec={codec}  exclude_dv_no_hdr={dv}  naming={naming}",
    },
    "de": {
        "title": "=== Blueprint Recyclarr-v9-TRaSH-Profil-Generator ===",
        "mode_dry": "Modus:       DRY-RUN (keine Dateien geschrieben)",
        "mode_apply": "Modus:       APPLY",
        "status": "Status:      {status}",
        "plan_hash": "Plan-SHA256: {sha}",
        "output": "Ziel-YAML:   {path}",
        "backup": "Backup:      {note}",
        "profiles": "\nGewählte offizielle TRaSH-Guides-Referenzen (keine gebündelten YAML-Dumps):",
        "warnings": "\nWarnungen:",
        "next_steps": "\nNächste Schritte (vor dem Sync immer Vorschau prüfen!):",
        "step_apply": "Um genau diese YAML zu schreiben: --apply --confirm-plan {sha} ergänzen",
        "step_overwrite": "Bestehende recyclarr.yml weicht ab; Diff prüfen und --allow-overwrite angeben, um vorher ein 0600-Backup anzulegen.",
        "step_preview": "Recyclarr v9 per Compose starten (`RECYCLARR_API_KEY` >=32 Zeichen oder `RECYCLARR_API_KEY_FILE` in 0600-.env), `docker compose --profile quality-profiles exec recyclarr recyclarr sync --preview` ausführen und nach YAML-Änderungen `restart recyclarr` aufrufen.",
        "step_sources": "Es werden keine Indexer, Usenet-Provider oder API-Keys eingebettet; Keys stammen aus !env_var RADARR_API_KEY / SONARR_API_KEY.",
        "err_major": "Nicht unterstützte Recyclarr-Hauptversion ({ver}). Nur Recyclarr {expected}.x wird unterstützt (fail-closed).",
        "err_symlink": "Symlink-Pfad verweigert: {path}",
        "err_confirm": "--apply ohne exakt passenden --confirm-plan <plan_sha256> aus --dry-run verweigert.",
        "err_exists": "Überschreiben einer bestehenden recyclarr.yml ohne --allow-overwrite verweigert.",
        "warn_missing_key": "{env_key} fehlt oder ist leer in der geprüften .env (Wert verborgen). Lokal vor Recyclarr-Start setzen.",
        "warn_de_compact": "Für deutsche TRaSH-Profile existiert keine WEB-only-Variante; bei Speicherstufe 'compact' wurde Bluray + WEB gewählt.",
        "warn_no_alternative": "Für {service}/{profile_lang}/{resolution} existiert kein offizielles TRaSH-'(Alternative)'-Profil; Standardprofil '{name}' beibehalten.",
        "warn_audio_compat_noop": "[Audio] Audio Formats ist in '{name}' standardmäßig nicht aktiv; kompatible Audiostufe erfordert keinen zusätzlichen Skip.",
        "warn_audio_hq_already_default": "[Audio] Audio Formats ist in '{name}' bereits standardmäßig aktiv; kein zusätzliches Add nötig.",
        "warn_audio_hq_unsupported": "TRaSH Guides verknüpft '[Audio] Audio Formats' in Recyclarr 9.x nicht mit '{name}'; Audio-Scoring bleibt unverändert.",
        "warn_dv_hd_noop": "--exclude-dv-no-hdr gilt nur für 4K-/UHD-Profile; für 1080p-Profil '{name}' übersprungen.",
        "tuning_line": "Feintuning:  Variante={variant}  Audio={audio}  Codec={codec}  ohne_DV_Fallback={dv}  Benennung={naming}",
    },
}


def _msg(key: str, lang: str = "en", **kwargs: Any) -> str:
    table = _MESSAGES.get(lang, _MESSAGES["en"])
    tpl = table.get(key, _MESSAGES["en"].get(key, key))
    return tpl.format(**kwargs) if kwargs else tpl


def select_profiles(
    *,
    services: list[str],
    profile_lang: str,
    resolution: str,
    storage_tier: str,
    profile_variant: str = "standard",
) -> tuple[list[dict[str, str]], list[str]]:
    """Resolve official TRaSH Guides profile references for the requested options."""
    if profile_lang not in PROFILE_LANGS:
        raise ValueError(f"Unsupported profile language (allowed: {', '.join(PROFILE_LANGS)}).")
    if resolution not in RESOLUTIONS:
        raise ValueError(f"Unsupported resolution (allowed: {', '.join(RESOLUTIONS)}).")
    if storage_tier not in STORAGE_TIERS:
        raise ValueError(f"Unsupported storage tier (allowed: {', '.join(STORAGE_TIERS)}).")
    if profile_variant not in PROFILE_VARIANTS:
        raise ValueError(f"Unsupported profile variant (allowed: {', '.join(PROFILE_VARIANTS)}).")
    clean_svcs: list[str] = []
    for raw in services:
        s = raw.strip().lower()
        if not s:
            continue
        if s not in SUPPORTED_SERVICES:
            raise ValueError(f"Unsupported service {s!r} (allowed: {', '.join(SUPPORTED_SERVICES)}).")
        if s not in clean_svcs:
            clean_svcs.append(s)
    if not clean_svcs:
        raise ValueError("Select at least one service (radarr, sonarr).")

    selected: list[dict[str, str]] = []
    warnings: list[str] = []
    if profile_lang == "de" and storage_tier == "compact" and "radarr" in clean_svcs:
        warnings.append(_msg("warn_de_compact", "en"))

    for svc in clean_svcs:
        base_variant = f"{resolution}-compact" if (svc == "radarr" and profile_lang == "en" and storage_tier == "compact") else resolution
        chosen_variant = base_variant
        if profile_variant == "alternative":
            alt_key = (svc, profile_lang, f"{resolution}-alt")
            if alt_key in TRASH_PROFILES:
                chosen_variant = f"{resolution}-alt"
            else:
                fallback_meta = TRASH_PROFILES[(svc, profile_lang, base_variant)]
                warnings.append(
                    _msg(
                        "warn_no_alternative",
                        "en",
                        service=svc,
                        profile_lang=profile_lang,
                        resolution=resolution,
                        name=fallback_meta["name"],
                    )
                )
        meta = TRASH_PROFILES[(svc, profile_lang, chosen_variant)]
        effective_variant = "alternative" if chosen_variant.endswith("-alt") else "standard"
        selected.append(
            {
                "service": svc,
                "profile_lang": profile_lang,
                "resolution": resolution,
                "storage_tier": storage_tier,
                "profile_variant": effective_variant,
                **meta,
            }
        )
    return selected, warnings


def resolve_cf_group_tuning(
    item: dict[str, str],
    *,
    audio_tier: str = "default",
    codec_pref: str = "default",
    exclude_dv_no_hdr: bool = False,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[str]]:
    """Return ``(add_groups, skip_groups, warnings)`` using verified Recyclarr v9 group IDs."""
    if audio_tier not in AUDIO_TIERS:
        raise ValueError(f"Unsupported audio tier (allowed: {', '.join(AUDIO_TIERS)}).")
    if codec_pref not in CODEC_PREFS:
        raise ValueError(f"Unsupported codec preference (allowed: {', '.join(CODEC_PREFS)}).")

    svc = item["service"]
    inst = item["instance"]
    res = item["resolution"]
    name = item["name"]
    groups = CF_GROUP_IDS[svc]
    add_groups: list[tuple[str, str]] = []
    skip_groups: list[tuple[str, str]] = []
    warnings: list[str] = []

    if audio_tier == "compatible":
        if inst in AUDIO_FORMATS_DEFAULT_INSTANCES:
            skip_groups.append((groups["audio_formats"], "[Audio] Audio Formats"))
        else:
            warnings.append(_msg("warn_audio_compat_noop", "en", name=name))
    elif audio_tier == "hq":
        if inst in AUDIO_FORMATS_OPTIONAL_INSTANCES:
            add_groups.append((groups["audio_formats"], "[Audio] Audio Formats"))
        elif inst in AUDIO_FORMATS_DEFAULT_INSTANCES:
            warnings.append(_msg("warn_audio_hq_already_default", "en", name=name))
        else:
            warnings.append(_msg("warn_audio_hq_unsupported", "en", name=name))

    if codec_pref == "allow-x265":
        if res == "4k":
            skip_groups.append((groups["golden_rule_uhd"], "[Optional] Golden Rule UHD"))
        else:
            skip_groups.append((groups["golden_rule_hd"], "[Optional] Golden Rule HD"))

    if exclude_dv_no_hdr:
        if res == "4k":
            add_groups.append((groups["dv_no_hdr_fallback"], "[HDR Formats] DV (w/o HDR fallback)"))
        else:
            warnings.append(_msg("warn_dv_hd_noop", "en", name=name))

    return add_groups, skip_groups, warnings


def render_recyclarr_yaml(
    selected: list[dict[str, str]],
    *,
    allow_upgrades: bool = False,
    allow_reset_scores: bool = False,
    audio_tier: str = "default",
    codec_pref: str = "default",
    exclude_dv_no_hdr: bool = False,
    naming: str = "none",
) -> str:
    """Render minimal Recyclarr v9 YAML referencing official TRaSH `trash_id`s only."""
    if naming not in NAMING_PRESETS:
        raise ValueError(f"Unsupported naming preset (allowed: {', '.join(NAMING_PRESETS)}).")
    lines: list[str] = [
        f"# yaml-language-server: $schema={RECYCLARR_SCHEMA_URL}",
        "# Generated by scripts/recyclarr_presets.py (official TRaSH Guides references only).",
        "# Lawfully obtained/authorized media only. Zero indexers, providers, or secrets embedded.",
        "# Docs: https://recyclarr.dev/  |  https://trash-guides.info/",
        "",
    ]
    for svc in ("radarr", "sonarr"):
        items = [s for s in selected if s["service"] == svc]
        if not items:
            continue
        api_env = "RADARR_API_KEY" if svc == "radarr" else "SONARR_API_KEY"
        base_url = "http://radarr:7878" if svc == "radarr" else "http://sonarr:8989"
        q_type = "movie" if svc == "radarr" else "series"
        lines.append(f"{svc}:")
        for item in items:
            add_groups, skip_groups, _ = resolve_cf_group_tuning(
                item,
                audio_tier=audio_tier,
                codec_pref=codec_pref,
                exclude_dv_no_hdr=exclude_dv_no_hdr,
            )
            lines.extend(
                [
                    f"  {item['instance']}:",
                    f"    # Official guide: {item['url']}",
                    f"    base_url: {base_url}",
                    f"    api_key: !env_var {api_env}",
                    "    delete_old_custom_formats: false",
                ]
            )
            if naming == "jellyfin-id":
                if svc == "radarr":
                    # Verified live via `ghcr.io/recyclarr/recyclarr:9.1.0 list naming radarr`.
                    lines.extend(
                        [
                            "    media_naming:",
                            "      folder: jellyfin-imdb",
                            "      movie:",
                            "        rename: true",
                            "        standard: jellyfin-imdb",
                        ]
                    )
                else:
                    # Verified live via `ghcr.io/recyclarr/recyclarr:9.1.0 list naming sonarr`.
                    lines.extend(
                        [
                            "    media_naming:",
                            "      season: default",
                            "      series: jellyfin-tvdb",
                            "      episodes:",
                            "        rename: true",
                            "        standard: default",
                            "        daily: default",
                            "        anime: default",
                        ]
                    )
            lines.extend(
                [
                    "    quality_definition:",
                    f"      type: {q_type}",
                    "    quality_profiles:",
                    f"      - trash_id: {item['trash_id']}  # {item['name']}",
                    "        upgrade:",
                    f"          allowed: {'true' if allow_upgrades else 'false'}",
                    "        reset_unmatched_scores:",
                    f"          enabled: {'true' if allow_reset_scores else 'false'}",
                ]
            )
            if add_groups or skip_groups:
                lines.append("    custom_format_groups:")
                if add_groups:
                    lines.append("      add:")
                    for gid, label in add_groups:
                        lines.append(f"        - trash_id: {gid}  # {label}")
                if skip_groups:
                    lines.append("      skip:")
                    for gid, label in skip_groups:
                        lines.append(f"        - {gid}  # {label}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _read_env_key_presence(env_file: Path | None) -> dict[str, bool]:
    present = {"RADARR_API_KEY": bool(os.getenv("RADARR_API_KEY", "").strip()), "SONARR_API_KEY": bool(os.getenv("SONARR_API_KEY", "").strip())}
    if env_file is None or env_file.is_symlink() or not env_file.is_file():
        return present
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        ck = k.strip()
        if ck in present and v.strip().strip('"').strip("'"):
            present[ck] = True
    return present


def compute_plan_sha256(
    *,
    yaml_text: str,
    target_exists: bool,
    target_sha256: str,
    services: list[str],
    profile_lang: str,
    resolution: str,
    storage_tier: str,
    allow_upgrades: bool,
    allow_reset_scores: bool,
    recyclarr_major: int,
    profile_variant: str = "standard",
    audio_tier: str = "default",
    codec_pref: str = "default",
    exclude_dv_no_hdr: bool = False,
    naming: str = "none",
) -> str:
    canonical = {
        "schema_version": 1,
        "recyclarr_major": recyclarr_major,
        "services": sorted(services),
        "profile_lang": profile_lang,
        "resolution": resolution,
        "storage_tier": storage_tier,
        "profile_variant": profile_variant,
        "audio_tier": audio_tier,
        "codec_pref": codec_pref,
        "exclude_dv_no_hdr": bool(exclude_dv_no_hdr),
        "naming": naming,
        "allow_upgrades": bool(allow_upgrades),
        "allow_reset_scores": bool(allow_reset_scores),
        "target_exists": bool(target_exists),
        "target_sha256": target_sha256,
        "yaml_sha256": hashlib.sha256(yaml_text.encode("utf-8")).hexdigest(),
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def run_generator(
    *,
    services: list[str],
    profile_lang: str = "en",
    resolution: str = "1080p",
    storage_tier: str = "balanced",
    profile_variant: str = "standard",
    audio_tier: str = "default",
    codec_pref: str = "default",
    exclude_dv_no_hdr: bool = False,
    naming: str = "none",
    output_path: Path,
    backup_path: Path | None = None,
    env_file: Path | None = None,
    allow_upgrades: bool = False,
    allow_reset_scores: bool = False,
    allow_overwrite: bool = False,
    recyclarr_major: int = SUPPORTED_RECYCLARR_MAJOR,
    apply: bool = False,
    confirm_plan: str = "",
) -> dict[str, Any]:
    if recyclarr_major != SUPPORTED_RECYCLARR_MAJOR:
        return {
            "ok": False,
            "dry_run": not apply,
            "status": "unsupported_version",
            "error": _msg("err_major", "en", ver=recyclarr_major, expected=SUPPORTED_RECYCLARR_MAJOR),
            "warnings": [],
            "profiles": [],
            "plan_sha256": "",
            "backup_saved": False,
        }

    if output_path.is_symlink():
        return {
            "ok": False,
            "dry_run": not apply,
            "status": "refused_symlink",
            "error": _msg("err_symlink", "en", path=str(output_path)),
            "warnings": [],
            "profiles": [],
            "plan_sha256": "",
            "backup_saved": False,
        }

    eff_backup = backup_path if backup_path is not None else output_path.with_name(f"{output_path.name}.bak")
    if eff_backup.is_symlink():
        return {
            "ok": False,
            "dry_run": not apply,
            "status": "refused_symlink",
            "error": _msg("err_symlink", "en", path=str(eff_backup)),
            "warnings": [],
            "profiles": [],
            "plan_sha256": "",
            "backup_saved": False,
        }

    selected, warnings = select_profiles(
        services=services,
        profile_lang=profile_lang,
        resolution=resolution,
        storage_tier=storage_tier,
        profile_variant=profile_variant,
    )
    for item in selected:
        _, _, tune_warnings = resolve_cf_group_tuning(
            item,
            audio_tier=audio_tier,
            codec_pref=codec_pref,
            exclude_dv_no_hdr=exclude_dv_no_hdr,
        )
        warnings.extend(tune_warnings)
    yaml_text = render_recyclarr_yaml(
        selected,
        allow_upgrades=allow_upgrades,
        allow_reset_scores=allow_reset_scores,
        audio_tier=audio_tier,
        codec_pref=codec_pref,
        exclude_dv_no_hdr=exclude_dv_no_hdr,
        naming=naming,
    )

    presence = _read_env_key_presence(env_file)
    for svc in sorted({s["service"] for s in selected}):
        ek = "RADARR_API_KEY" if svc == "radarr" else "SONARR_API_KEY"
        if env_file is not None and not presence.get(ek, False):
            warnings.append(_msg("warn_missing_key", "en", env_key=ek))

    target_exists = output_path.is_file()
    existing_text = output_path.read_text(encoding="utf-8") if target_exists else ""
    target_sha = hashlib.sha256(existing_text.encode("utf-8")).hexdigest() if target_exists else ""
    plan_sha = compute_plan_sha256(
        yaml_text=yaml_text,
        target_exists=target_exists,
        target_sha256=target_sha,
        services=[s["service"] for s in selected],
        profile_lang=profile_lang,
        resolution=resolution,
        storage_tier=storage_tier,
        profile_variant=profile_variant,
        audio_tier=audio_tier,
        codec_pref=codec_pref,
        exclude_dv_no_hdr=exclude_dv_no_hdr,
        naming=naming,
        allow_upgrades=allow_upgrades,
        allow_reset_scores=allow_reset_scores,
        recyclarr_major=recyclarr_major,
    )

    if target_exists and existing_text == yaml_text:
        status = "unchanged"
    elif target_exists:
        status = "would_overwrite" if not apply else "overwrite"
    else:
        status = "would_create" if not apply else "create"

    base_report: dict[str, Any] = {
        "ok": True,
        "dry_run": not apply,
        "status": status,
        "recyclarr_major": recyclarr_major,
        "schema_url": RECYCLARR_SCHEMA_URL,
        "output_path": str(output_path),
        "plan_sha256": plan_sha,
        "profile_variant": profile_variant,
        "audio_tier": audio_tier,
        "codec_pref": codec_pref,
        "exclude_dv_no_hdr": bool(exclude_dv_no_hdr),
        "naming": naming,
        "allow_upgrades": bool(allow_upgrades),
        "allow_reset_scores": bool(allow_reset_scores),
        "delete_old_custom_formats": False,
        "target_exists": target_exists,
        "backup_saved": False,
        "profiles": selected,
        "warnings": warnings,
        "yaml_preview": yaml_text,
        "indexers_configured": 0,
        "providers_configured": 0,
    }

    if not apply:
        return base_report

    if status == "unchanged":
        base_report["ok"] = True
        return base_report

    if not confirm_plan or confirm_plan.strip() != plan_sha:
        base_report["ok"] = False
        base_report["status"] = "confirm_hash_mismatch"
        base_report["error"] = _msg("err_confirm", "en")
        return base_report

    if target_exists and not allow_overwrite:
        base_report["ok"] = False
        base_report["status"] = "refused_overwrite"
        base_report["error"] = _msg("err_exists", "en")
        return base_report

    if target_exists:
        try:
            ic._atomic_write_private(eff_backup, existing_text)
            base_report["backup_saved"] = True
        except (OSError, ValueError) as exc:
            base_report["ok"] = False
            base_report["status"] = "backup_failed"
            base_report["error"] = f"Backup failed ({sanitize_text(type(exc).__name__)}); refusing overwrite."
            return base_report

    try:
        ic._atomic_write_private(output_path, yaml_text)
        base_report["status"] = "updated" if target_exists else "created"
    except (OSError, ValueError) as exc:
        base_report["ok"] = False
        base_report["status"] = "write_failed"
        base_report["error"] = f"Write failed ({sanitize_text(type(exc).__name__)})."
        return base_report

    return base_report


def _print_human(report: dict[str, Any], *, lang: str) -> None:
    print(_msg("title", lang))
    print(_msg("mode_dry" if report.get("dry_run") else "mode_apply", lang))
    print(_msg("status", lang, status=report.get("status", "unknown")))
    if report.get("plan_sha256"):
        print(_msg("plan_hash", lang, sha=report["plan_sha256"]))
    if report.get("profile_variant"):
        print(
            _msg(
                "tuning_line",
                lang,
                variant=report.get("profile_variant", "standard"),
                audio=report.get("audio_tier", "default"),
                codec=report.get("codec_pref", "default"),
                dv="true" if report.get("exclude_dv_no_hdr") else "false",
                naming=report.get("naming", "none"),
            )
        )
    if report.get("output_path"):
        print(_msg("output", lang, path=report["output_path"]))
    if report.get("backup_saved"):
        print(_msg("backup", lang, note="0600 backup written before overwrite"))
    if report.get("error"):
        print(f"ERROR: {report['error']}", file=sys.stderr)
    if report.get("profiles"):
        print(_msg("profiles", lang))
        for p in report["profiles"]:
            print(f"  - {p['service']}: {p['name']} (trash_id={p['trash_id']}) -> {p['url']}")
    if report.get("warnings"):
        print(_msg("warnings", lang))
        for w in report["warnings"]:
            print(f"  [WARN] {w}")
    print(_msg("next_steps", lang))
    if report.get("dry_run") and report.get("plan_sha256"):
        print(f"  1. {_msg('step_apply', lang, sha=report['plan_sha256'])}")
        if report.get("status") == "would_overwrite":
            print(f"     {_msg('step_overwrite', lang)}")
        print(f"  2. {_msg('step_preview', lang)}")
        print(f"  3. {_msg('step_sources', lang)}")
    else:
        print(f"  1. {_msg('step_preview', lang)}")
        print(f"  2. {_msg('step_sources', lang)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Optional Recyclarr v9 config generator referencing official TRaSH Guides profile IDs (dry-run default).")
    parser.add_argument("--services", default="radarr,sonarr", help="Comma-separated services (radarr,sonarr).")
    parser.add_argument("--profile-lang", choices=PROFILE_LANGS, default="en", help="TRaSH profile language (en or de).")
    parser.add_argument("--resolution", choices=RESOLUTIONS, default="1080p", help="Target resolution (1080p or 4k).")
    parser.add_argument("--profile-variant", choices=PROFILE_VARIANTS, default="standard", help="Profile variant (standard or official TRaSH alternative where published).")
    parser.add_argument("--storage-tier", choices=STORAGE_TIERS, default="balanced", help="Storage preference (compact prefers WEB-only on EN Radarr).")
    parser.add_argument("--audio-tier", choices=AUDIO_TIERS, default="default", help="Hardware-neutral audio scoring: default (TRaSH profile default), compatible (skip lossless/Atmos group where default), or hq (add Audio Formats where optional).")
    parser.add_argument("--codec-pref", choices=CODEC_PREFS, default="default", help="Codec preference: default (keep TRaSH Golden Rule) or allow-x265 (skip Golden Rule x265 penalty group).")
    parser.add_argument("--exclude-dv-no-hdr", action="store_true", help="Opt-in (4K only): add '[HDR Formats] DV (w/o HDR fallback)' group.")
    parser.add_argument("--naming", choices=NAMING_PRESETS, default="none", help="Opt-in media_naming preset: none (default, omitted) or jellyfin-id (Radarr jellyfin-imdb / Sonarr jellyfin-tvdb).")
    parser.add_argument("--output", type=Path, default=Path("runtime/config/recyclarr/recyclarr.yml"), help="Target recyclarr.yml path.")
    parser.add_argument("--backup-file", type=Path, default=None, help="Pre-overwrite 0600 backup path (default: <output>.bak).")
    parser.add_argument("--env-file", type=Path, default=None, help="Optional .env file to check API key presence only (never reads/prints values).")
    parser.add_argument("--allow-upgrades", action="store_true", help="Opt-in: set upgrade.allowed=true (default false).")
    parser.add_argument("--allow-reset-scores", action="store_true", help="Opt-in: set reset_unmatched_scores.enabled=true (default false).")
    parser.add_argument("--allow-overwrite", action="store_true", help="Allow backing up (0600) and replacing an existing different recyclarr.yml.")
    parser.add_argument("--recyclarr-major", type=int, default=SUPPORTED_RECYCLARR_MAJOR, help="Expected Recyclarr major version (only 9 supported).")
    parser.add_argument("--dry-run", action="store_true", help="Preview only (default).")
    parser.add_argument("--apply", action="store_true", help="Write recyclarr.yml (requires --confirm-plan <plan_sha256>).")
    parser.add_argument("--confirm-plan", default="", help="Exact plan_sha256 printed by --dry-run.")
    parser.add_argument("--lang", choices=("en", "de"), default="en", help="Human summary language (JSON stays canonical English).")
    parser.add_argument("--human", action="store_true", help="Render human summary instead of JSON.")
    parser.add_argument("--json", action="store_true", help="Render canonical English JSON (default).")
    args = parser.parse_args(argv)

    apply_mode = bool(args.apply and not args.dry_run)
    services = [s.strip() for s in args.services.split(",") if s.strip()]
    try:
        report = run_generator(
            services=services,
            profile_lang=args.profile_lang,
            resolution=args.resolution,
            storage_tier=args.storage_tier,
            profile_variant=args.profile_variant,
            audio_tier=args.audio_tier,
            codec_pref=args.codec_pref,
            exclude_dv_no_hdr=bool(args.exclude_dv_no_hdr),
            naming=args.naming,
            output_path=args.output,
            backup_path=args.backup_file,
            env_file=args.env_file,
            allow_upgrades=bool(args.allow_upgrades),
            allow_reset_scores=bool(args.allow_reset_scores),
            allow_overwrite=bool(args.allow_overwrite),
            recyclarr_major=args.recyclarr_major,
            apply=apply_mode,
            confirm_plan=args.confirm_plan,
        )
    except ValueError as exc:
        err = sanitize_text(str(exc))
        if args.human and not args.json:
            print(f"ERROR: {err}", file=sys.stderr)
        else:
            print(json.dumps({"ok": False, "dry_run": not apply_mode, "error": err}, indent=2))
        return 2

    if args.human and not args.json:
        _print_human(report, lang=args.lang)
    else:
        print(json.dumps(report, indent=2))
    if report["ok"]:
        return 0
    return 2 if report.get("status") in ("unsupported_version", "refused_symlink", "confirm_hash_mismatch", "refused_overwrite") else 1


if __name__ == "__main__":
    sys.exit(main())
