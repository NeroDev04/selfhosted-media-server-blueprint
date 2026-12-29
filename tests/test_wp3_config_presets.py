"""Targeted positive, negative, backup, readback, and contract tests for WP-3 presets (PR-CFG-01..10)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import bootstrap_stack  # noqa: E402
import jellyfin_config as jc  # noqa: E402
from toolkit import bootstrap_presets as bp  # noqa: E402
from toolkit import sync_queue  # noqa: E402


class _FakeWP3Client:
    """In-memory HttpClient fake covering Radarr 7.x, Sonarr 4.x, Prowlarr 3.x, SAB 5.x, Bazarr 1.x."""

    def __init__(self, *, bad_readback_key: str | None = None, fail_status: int | None = None) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.bad_readback_key = bad_readback_key
        self.fail_status = fail_status

        self.arr_version = {"radarr": "7.1.2.11103", "sonarr": "4.0.20.3014"}
        self.arr_naming: dict[str, dict] = {
            "radarr": {"id": 1, "renameMovies": False, "replaceIllegalCharacters": True, "colonReplacementFormat": "smart", "standardMovieFormat": "{Movie Title} ({Release Year}) {Quality Full}", "movieFolderFormat": "{Movie Title} ({Release Year})"},
            "sonarr": {"id": 1, "renameEpisodes": False, "replaceIllegalCharacters": True, "multiEpisodeStyle": 5, "standardEpisodeFormat": "{Series Title} - S{season:00}E{episode:00} - {Episode Title} {Quality Full}", "seriesFolderFormat": "{Series Title}", "seasonFolderFormat": "Season {season}", "specialsFolderFormat": "Specials"},
        }
        self.arr_mm: dict[str, dict] = {
            "radarr": {"id": 1, "downloadPropersAndRepacks": "preferAndUpgrade", "minimumFreeSpaceWhenImporting": 100, "importExtraFiles": False, "autoUnmonitorPreviouslyDownloadedMovies": False, "deleteEmptyFolders": False},
            "sonarr": {"id": 1, "downloadPropersAndRepacks": "preferAndUpgrade", "minimumFreeSpaceWhenImporting": 100, "importExtraFiles": False, "autoUnmonitorPreviouslyDownloadedEpisodes": False, "deleteEmptyFolders": False},
        }
        self.arr_roots: dict[str, list[dict]] = {"radarr": [], "sonarr": []}
        self.arr_tags: dict[str, list[dict]] = {"radarr": [], "sonarr": []}
        self.arr_clients: dict[str, list[dict]] = {"radarr": [], "sonarr": []}
        self.arr_notifs: dict[str, list[dict]] = {"radarr": [], "sonarr": []}
        self.arr_ui: dict[str, dict] = {
            "radarr": {"id": 1, "firstDayOfWeek": 0, "timeFormat": "h(:mm)a", "shortDateFormat": "MMM D YYYY", "uiLanguage": 1},
            "sonarr": {"id": 1, "firstDayOfWeek": 0, "timeFormat": "h(:mm)a", "shortDateFormat": "MMM D YYYY", "uiLanguage": 1},
        }
        self.arr_delay: dict[str, list[dict]] = {
            "radarr": [{
                "id": 1, "enableUsenet": True, "enableTorrent": True, "preferredProtocol": "usenet",
                "usenetDelay": 0, "torrentDelay": 30, "bypassIfHighestQuality": True,
                "bypassIfAboveCustomFormatScore": False, "minimumCustomFormatScore": 0,
                "order": 2147483647, "tags": [],
            }],
            "sonarr": [{
                "id": 1, "enableUsenet": True, "enableTorrent": False, "preferredProtocol": "usenet",
                "usenetDelay": 0, "torrentDelay": 0, "bypassIfHighestQuality": True,
                "bypassIfAboveCustomFormatScore": False, "minimumCustomFormatScore": 0,
                "order": 2147483647, "tags": [],
            }],
        }
        self.prowlarr_apps: list[dict] = []
        self.prowlarr_profiles: list[dict] = [{"id": 1, "name": "Standard"}]
        self.sab_misc: dict[str, object] = {
            "safe_postproc": 1,
            "sfv_check": 1,
            "fail_hopeless_jobs": 1,
            "deobfuscate_final_filenames": 1,
            "enable_recursive": 1,
            "enable_par_cleanup": 1,
            "flat_unpack": 0,
            "folder_rename": 1,
            "direct_unpack": 0,
            "host_whitelist": ["abc123def456", "sabnzbd"],
        }
        self.bazarr_ver = "1.6.3"
        self.bazarr_settings: dict[str, dict] = {
            "general": {
                "auto_update": True,
                "utf8_encode": True,
                "use_embedded_subs": True,
                "embedded_subs_show_desired": True,
                "use_scenename": True,
                "adaptive_searching": True,
                "subfolder": "current",
                "skip_hashing": False,
            },
            "radarr": {"ip": "127.0.0.1", "port": 7878, "base_url": "", "ssl": False, "apikey": ""},
            "sonarr": {"ip": "127.0.0.1", "port": 8989, "base_url": "", "ssl": False, "apikey": ""},
            "opensubtitlescom": {"username": "untouched-user"},
        }

    def request(
        self,
        method: str,
        url: str,
        *,
        headers=None,
        data=None,
        form_data=None,
        timeout=8.0,
        service="",
        max_retries=0,
        allow_redirects=False,
        disable_proxy=True,
    ):
        self.calls.append((method, url, data if data is not None else form_data))
        if self.fail_status is not None and method in ("POST", "PUT"):
            return self.fail_status, {}, f"HTTP {self.fail_status}"

        if service in ("radarr", "sonarr"):
            if url.endswith("/api/v3/system/status"):
                return 200, {"version": self.arr_version[service]}, None
            if url.endswith("/api/v3/config/naming") or "/api/v3/config/naming/" in url:
                if method == "GET":
                    return 200, dict(self.arr_naming[service]), None
                self.arr_naming[service] = dict(data)
                return 202, dict(data), None
            if url.endswith("/api/v3/config/mediamanagement") or "/api/v3/config/mediamanagement/" in url:
                if method == "GET":
                    return 200, dict(self.arr_mm[service]), None
                self.arr_mm[service] = dict(data)
                return 202, dict(data), None
            if url.endswith("/api/v3/rootfolder"):
                if method == "GET":
                    return 200, list(self.arr_roots[service]), None
                self.arr_roots[service].append(dict(data))
                return 201, dict(data), None
            if url.endswith("/api/v3/tag"):
                if method == "GET":
                    return 200, list(self.arr_tags[service]), None
                rec = {"id": len(self.arr_tags[service]) + 1, **data}
                self.arr_tags[service].append(rec)
                return 201, rec, None
            if "/api/v3/downloadclient" in url:
                if method == "GET":
                    if url.endswith("/api/v3/downloadclient"):
                        return 200, list(self.arr_clients[service]), None
                    cid = int(url.rsplit("/", 1)[1])
                    found = next((dict(c) for c in self.arr_clients[service] if c["id"] == cid), None)
                    if found and self.bad_readback_key:
                        found[self.bad_readback_key] = False
                    return (200, found, None) if found else (404, {}, "HTTP 404")
                if method == "POST":
                    rec = {"id": len(self.arr_clients[service]) + 1, **data}
                    self.arr_clients[service].append(rec)
                    return 201, rec, None
                if method == "PUT":
                    cid = int(url.rsplit("/", 1)[1])
                    for idx, c in enumerate(self.arr_clients[service]):
                        if c["id"] == cid:
                            self.arr_clients[service][idx] = dict(data)
                            return 202, dict(data), None
                    return 404, {}, "HTTP 404"
            if url.endswith("/api/v3/notification"):
                if method == "GET":
                    return 200, list(self.arr_notifs[service]), None
                self.arr_notifs[service].append(dict(data))
                return 201, dict(data), None
            if "/api/v3/config/ui" in url:
                if method == "GET":
                    out = dict(self.arr_ui[service])
                    if self.bad_readback_key == "uiLanguage":
                        out["uiLanguage"] = 1
                    return 200, out, None
                self.arr_ui[service] = dict(data)
                return 202, dict(data), None
            if "/api/v3/delayprofile" in url:
                if method == "GET":
                    if url.endswith("/api/v3/delayprofile"):
                        return 200, [dict(x) for x in self.arr_delay[service]], None
                    did = int(url.rsplit("/", 1)[1])
                    out = next(dict(x) for x in self.arr_delay[service] if x["id"] == did)
                    if self.bad_readback_key == "minimumCustomFormatScore":
                        out["minimumCustomFormatScore"] = 0
                    return 200, out, None
                did = int(url.rsplit("/", 1)[1])
                for idx, d in enumerate(self.arr_delay[service]):
                    if d["id"] == did:
                        self.arr_delay[service][idx] = dict(data)
                        return 202, dict(data), None

        if service == "prowlarr":
            if url.endswith("/api/v1/appprofile"):
                return 200, list(self.prowlarr_profiles), None
            if "/api/v1/applications" in url:
                if method == "GET":
                    if url.endswith("/api/v1/applications"):
                        return 200, [dict(a) for a in self.prowlarr_apps], None
                    aid = int(url.rsplit("/", 1)[1])
                    out = next((dict(a) for a in self.prowlarr_apps if a["id"] == aid), None)
                    if out and self.bad_readback_key == "animeSyncCategories":
                        out = {
                            **out,
                            "fields": [
                                {**f, "value": []} if f.get("name") == "animeSyncCategories" else f
                                for f in out.get("fields", [])
                            ],
                        }
                    return (200, out, None) if out else (404, {}, "HTTP 404")
                if method == "POST":
                    rec = {"id": len(self.prowlarr_apps) + 1, **data}
                    self.prowlarr_apps.append(rec)
                    return 201, rec, None
                if method == "PUT":
                    aid = int(url.rsplit("/", 1)[1])
                    for idx, a in enumerate(self.prowlarr_apps):
                        if a["id"] == aid:
                            self.prowlarr_apps[idx] = dict(data)
                            return 202, dict(data), None

        if service == "sabnzbd":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            mode = q.get("mode", [""])[0]
            if mode == "version":
                return 200, {"version": "5.2.0"}, None
            if mode == "get_config":
                sec = q.get("section", [""])[0]
                if sec == "misc":
                    return 200, {"config": {"misc": dict(self.sab_misc)}}, None
                if sec == "categories":
                    return 200, {"config": {"categories": [{"name": "movies"}, {"name": "tv"}]}}, None
            if mode == "set_config":
                kw = q.get("keyword", [""])[0]
                val = q.get("value", [""])[0]
                self.sab_misc[kw] = val
                return 200, {"config": {"misc": {kw: val}}}, None

        if service == "bazarr":
            if url.endswith("/api/system/status"):
                return 200, {"data": {"bazarr_version": self.bazarr_ver}}, None
            if url.endswith("/api/system/settings"):
                if method == "GET":
                    out = {k: dict(v) for k, v in self.bazarr_settings.items()}
                    if self.bad_readback_key == "auto_update":
                        out["general"]["auto_update"] = True
                    return 200, out, None
                if method == "POST" and isinstance(form_data, dict):
                    for fk, fv in form_data.items():
                        parts = fk.split("-", 2)
                        if len(parts) == 3 and parts[0] == "settings" and parts[1] in self.bazarr_settings:
                            self.bazarr_settings[parts[1]][parts[2]] = True if fv == "true" else (False if fv == "false" else fv)
                    return 204, None, None

        return 404, {}, "HTTP 404"


class _FakeJellyfinCfgClient:
    configured = True

    def __init__(self, *, mismatch: bool = False) -> None:
        self.mismatch = mismatch
        self.branding = {"LoginDisclaimer": "", "CustomCss": "", "SplashscreenEnabled": False}
        self.system = {
            "ServerName": "Test",
            "UICulture": "en-US",
            "MinResumePct": 5,
            "MaxResumePct": 90,
            "MinResumeDurationSeconds": 300,
            "EnableMetrics": False,
        }
        self.posts = 0

    def system_info(self):
        return {"Id": "srv-wp3-1"}

    def branding_configuration(self):
        return dict(self.branding)

    def system_configuration(self):
        out = dict(self.system)
        if self.mismatch and self.posts > 0:
            out["MinResumePct"] = 5
        return out

    def update_branding_configuration(self, cfg):
        self.posts += 1
        self.branding = dict(cfg)
        return True

    def update_system_configuration(self, cfg):
        self.posts += 1
        self.system = dict(cfg)
        return True


class TestWP3ConfigPresets(unittest.TestCase):
    def test_pr_cfg_01_arr_download_client_cleanup_opt_in_and_backup(self) -> None:
        # 1) Defaults stay strictly False on fresh client creation
        p_def = bootstrap_stack._build_sab_payload(
            app="radarr", name="SABnzbd", host="sabnzbd", port=8080, use_ssl=False, api_key="k", category="movies",
        )
        self.assertIs(p_def["removeCompletedDownloads"], False)
        self.assertIs(p_def["removeFailedDownloads"], False)

        # 2) Separate opt-in flags set only the chosen boolean, dry-run writes 0 mutations
        client = _FakeWP3Client()
        env = {
            "RADARR_URL": "http://127.0.0.1:7878",
            "RADARR_API_KEY": "synth-rad-key-1234",
            "SABNZBD_URL": "http://sabnzbd:8080",
            "SABNZBD_API_KEY": "synth-sab-key-5678",
        }
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "presets-bk.json"
            rep_dry = bootstrap_stack.run_bootstrap(
                env, apply=False, use_loopback=True, http_client=client,
                profiles={"media-management", "usenet"}, arr_remove_completed=True, preset_backup_file=bk,
            )
            self.assertTrue(rep_dry["ok"])
            self.assertEqual(client.arr_clients["radarr"], [])
            self.assertFalse(bk.exists())

            # First apply creates client with removeCompleted=True, removeFailed=False
            rep_app = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=client,
                profiles={"media-management", "usenet"}, arr_remove_completed=True, preset_backup_file=bk,
            )
            self.assertTrue(rep_app["ok"])
            c0 = client.arr_clients["radarr"][0]
            self.assertIs(c0["removeCompletedDownloads"], True)
            self.assertIs(c0["removeFailedDownloads"], False)

            # Second apply enabling removeFailed updates ONLY false->true, keeps removeCompleted=True, writes 0600 secret-free backup
            rep_up = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=client,
                profiles={"media-management", "usenet"}, arr_remove_failed=True, preset_backup_file=bk,
            )
            self.assertTrue(rep_up["ok"])
            self.assertTrue(rep_up["preset_backup_saved"])
            self.assertEqual(stat.S_IMODE(bk.stat().st_mode), 0o600)
            bk_text = bk.read_text(encoding="utf-8")
            self.assertNotIn("synth-sab-key-5678", bk_text)
            self.assertNotIn("synth-rad-key-1234", bk_text)
            self.assertIs(client.arr_clients["radarr"][0]["removeCompletedDownloads"], True)
            self.assertIs(client.arr_clients["radarr"][0]["removeFailedDownloads"], True)

            # Third apply is idempotent (0 PUTs)
            puts_before = sum(1 for m, _u, _d in client.calls if m == "PUT")
            rep_id = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=client,
                profiles={"media-management", "usenet"}, arr_remove_completed=True, arr_remove_failed=True, preset_backup_file=bk,
            )
            self.assertTrue(rep_id["ok"])
            self.assertEqual(sum(1 for m, _u, _d in client.calls if m == "PUT"), puts_before)

        # Readback mismatch fails closed
        bad_client = _FakeWP3Client(bad_readback_key="removeFailedDownloads")
        bad_client.arr_clients["radarr"] = [{"id": 1, "name": "SABnzbd", "implementation": "Sabnzbd", "removeCompletedDownloads": True, "removeFailedDownloads": False}]
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            rep_bad = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=bad_client,
                profiles={"media-management", "usenet"}, arr_remove_failed=True, preset_backup_file=bk,
            )
            self.assertFalse(rep_bad["ok"])
            self.assertTrue(any("readback mismatch" in e for e in rep_bad["errors"]))

    def test_pr_cfg_02_03_delay_bypass_cf_and_ui_language_de(self) -> None:
        # Strict validation rejects bool, standalone bypass without delay, and out-of-range scores
        with self.assertRaises(ValueError):
            bp.validate_preset_extras(delay_minutes=0, delay_bypass_cf_score=10000)
        with self.assertRaises(ValueError):
            bp.validate_preset_extras(delay_minutes=180, delay_bypass_cf_score=True)
        with self.assertRaises(ValueError):
            bp.validate_preset_extras(delay_minutes=180, delay_bypass_cf_score=100001)

        client = _FakeWP3Client()
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            # Dry-run: 0 PUTs
            da, de, _ = bp.plan_and_apply_arr_presets(
                app="radarr", base_url="http://127.0.0.1:7878", api_key="k",
                preset_lang="de", apply=False, client=client, timeout=5.0, backup_file=bk,
                include_conservative=True, delay_minutes=180, delay_bypass_cf_score=10000,
            )
            self.assertEqual(de, [])
            self.assertFalse(bk.exists())
            self.assertEqual(sum(1 for m, _u, _d in client.calls if m == "PUT"), 0)
            self.assertIn("bypassCF>=10000", next(a["detail"] for a in da if a["target"] == "delay_profile"))

            # Apply sets uiLanguage=4 AND delay bypass, preserves enableTorrent=True / torrentDelay=30
            aa, ae, _ = bp.plan_and_apply_arr_presets(
                app="radarr", base_url="http://127.0.0.1:7878", api_key="k",
                preset_lang="de", apply=True, client=client, timeout=5.0, backup_file=bk,
                include_conservative=True, delay_minutes=180, delay_bypass_cf_score=10000,
            )
            self.assertEqual(ae, [])
            self.assertEqual(client.arr_ui["radarr"]["uiLanguage"], 4)
            dp = client.arr_delay["radarr"][0]
            self.assertEqual(dp["usenetDelay"], 180)
            self.assertIs(dp["bypassIfHighestQuality"], False)
            self.assertIs(dp["bypassIfAboveCustomFormatScore"], True)
            self.assertEqual(dp["minimumCustomFormatScore"], 10000)
            self.assertIs(dp["enableTorrent"], True)
            self.assertEqual(dp["torrentDelay"], 30)

            # Second run idempotent: 0 PUTs
            puts_before = sum(1 for m, _u, _d in client.calls if m == "PUT")
            ia, ie, _ = bp.plan_and_apply_arr_presets(
                app="radarr", base_url="http://127.0.0.1:7878", api_key="k",
                preset_lang="de", apply=True, client=client, timeout=5.0, backup_file=bk,
                include_conservative=True, delay_minutes=180, delay_bypass_cf_score=10000,
            )
            self.assertEqual(ie, [])
            self.assertEqual(sum(1 for m, _u, _d in client.calls if m == "PUT"), puts_before)
            self.assertEqual(next(a["status"] for a in ia if a["target"] == "delay_profile"), "exists")
            self.assertEqual(next(a["status"] for a in ia if a["target"] == "ui_locale"), "exists")

            # User-customized score (e.g. 5000) and custom uiLanguage (e.g. 2) are NEVER overwritten
            client.arr_delay["sonarr"][0].update({"usenetDelay": 120, "bypassIfHighestQuality": False, "bypassIfAboveCustomFormatScore": True, "minimumCustomFormatScore": 5000})
            client.arr_ui["sonarr"]["uiLanguage"] = 2
            sa, se, _ = bp.plan_and_apply_arr_presets(
                app="sonarr", base_url="http://127.0.0.1:8989", api_key="k",
                preset_lang="de", apply=True, client=client, timeout=5.0, backup_file=bk,
                include_conservative=True, delay_minutes=180, delay_bypass_cf_score=10000,
            )
            self.assertEqual(se, [])
            self.assertEqual(client.arr_delay["sonarr"][0]["minimumCustomFormatScore"], 5000)
            self.assertEqual(client.arr_ui["sonarr"]["uiLanguage"], 2)
            self.assertEqual(next(a["status"] for a in sa if a["target"] == "delay_profile"), "skipped_customized")

            # Upgrade from blueprint delay-only (180m, bypass=False, min=0) to add bypass CF score works cleanly
            client.arr_delay["sonarr"][0].update({"usenetDelay": 180, "bypassIfHighestQuality": False, "bypassIfAboveCustomFormatScore": False, "minimumCustomFormatScore": 0})
            ua, ue, _ = bp.plan_and_apply_arr_presets(
                app="sonarr", base_url="http://127.0.0.1:8989", api_key="k",
                preset_lang="en", apply=True, client=client, timeout=5.0, backup_file=bk,
                include_conservative=False, delay_minutes=180, delay_bypass_cf_score=10000,
            )
            self.assertEqual(ue, [])
            self.assertIs(client.arr_delay["sonarr"][0]["bypassIfAboveCustomFormatScore"], True)
            self.assertEqual(client.arr_delay["sonarr"][0]["minimumCustomFormatScore"], 10000)

            # Absent uiLanguage is preserved (no crash, no blind write)
            del client.arr_ui["radarr"]["uiLanguage"]
            client.arr_ui["radarr"].update({"firstDayOfWeek": 1, "timeFormat": "HH:mm", "shortDateFormat": "YYYY-MM-DD"})
            aa_nolang, ae_nolang, _ = bp.plan_and_apply_arr_presets(
                app="radarr", base_url="http://127.0.0.1:7878", api_key="k",
                preset_lang="de", apply=True, client=client, timeout=5.0, backup_file=bk,
                include_conservative=True,
            )
            self.assertEqual(ae_nolang, [])
            self.assertNotIn("uiLanguage", client.arr_ui["radarr"])
            self.assertEqual(next(a["status"] for a in aa_nolang if a["target"] == "ui_locale"), "skipped_customized")

            # Readback mismatch fails closed for uiLanguage and minimumCustomFormatScore
            bad_ui = _FakeWP3Client(bad_readback_key="uiLanguage")
            _, err_ui, _ = bp.plan_and_apply_arr_presets(
                app="radarr", base_url="http://127.0.0.1:7878", api_key="k",
                preset_lang="de", apply=True, client=bad_ui, timeout=5.0, backup_file=bk,
                include_conservative=True,
            )
            self.assertTrue(any("ui_locale" in e and "readback mismatch" in e for e in err_ui))
            bad_cf = _FakeWP3Client(bad_readback_key="minimumCustomFormatScore")
            _, err_cf, _ = bp.plan_and_apply_arr_presets(
                app="radarr", base_url="http://127.0.0.1:7878", api_key="k",
                preset_lang="en", apply=True, client=bad_cf, timeout=5.0, backup_file=bk,
                include_conservative=False, delay_minutes=180, delay_bypass_cf_score=10000,
            )
            self.assertTrue(any("delay_profile" in e and "readback mismatch" in e for e in err_cf))

    def test_pr_cfg_04_prowlarr_anime_categories_opt_in(self) -> None:
        # Default stays 8/8 with no animeSyncCategories field
        p_def_s = bootstrap_stack._build_prowlarr_app_payload(
            target_app="sonarr", prowlarr_internal_url="http://prowlarr:9696",
            target_internal_url="http://sonarr:8989", target_api_key="k", app_profile_id=1,
        )
        fmap_def = {f["name"]: f["value"] for f in p_def_s["fields"]}
        self.assertEqual(len(fmap_def["syncCategories"]), 8)
        self.assertNotIn("animeSyncCategories", fmap_def)

        client = _FakeWP3Client()
        env = {
            "PROWLARR_URL": "http://127.0.0.1:9696",
            "PROWLARR_API_KEY": "synth-prw-key-1111",
            "RADARR_URL": "http://127.0.0.1:7878",
            "RADARR_API_KEY": "synth-rad-key-2222",
            "SONARR_URL": "http://127.0.0.1:8989",
            "SONARR_API_KEY": "synth-son-key-3333",
        }
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            rep = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=client,
                profiles={"media-management", "usenet"}, prowlarr_anime_categories=True, preset_backup_file=bk,
            )
            self.assertTrue(rep["ok"])
            son_app = next(a for a in client.prowlarr_apps if a["implementation"] == "Sonarr")
            af = next(f for f in son_app["fields"] if f["name"] == "animeSyncCategories")
            self.assertEqual(af["value"], [5070])
            # Zero indexers created
            self.assertFalse(any("/indexer" in u for _m, u, _d in client.calls))

            # Repeat is idempotent (0 PUTs)
            puts_before = sum(1 for m, _u, _d in client.calls if m == "PUT")
            rep2 = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=client,
                profiles={"media-management", "usenet"}, prowlarr_anime_categories=True, preset_backup_file=bk,
            )
            self.assertTrue(rep2["ok"])
            self.assertEqual(sum(1 for m, _u, _d in client.calls if m == "PUT"), puts_before)

            # Existing customized anime categories are preserved untouched
            af["value"] = [5080]
            rep3 = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=client,
                profiles={"media-management", "usenet"}, prowlarr_anime_categories=True, preset_backup_file=bk,
            )
            self.assertTrue(rep3["ok"])
            self.assertEqual(af["value"], [5080])
            self.assertTrue(any(a["service"] == "prowlarr" and a["target"] == "Sonarr" and a["status"] == "skipped_customized" for a in rep3["actions"]))

        # Existing Sonarr app PUT path: dry-run planned, 0600 backup (no apiKey), PUT + readback,
        # readback mismatch (still sets preset_backup_saved=True!), malformed & ambiguous skips.
        with tempfile.TemporaryDirectory() as td:
            bk_put = Path(td) / "prw-bk.json"
            c_put = _FakeWP3Client()
            c_put.prowlarr_apps = [{
                "id": 7, "name": "Sonarr", "implementation": "Sonarr", "syncLevel": "fullSync",
                "enable": True, "appProfileId": 1, "tags": [],
                "fields": [
                    {"name": "apiKey", "value": "synth-son-key-3333"},
                    {"name": "syncCategories", "value": list(bootstrap_stack.DEFAULT_SONARR_CATEGORIES)},
                    {"name": "animeSyncCategories", "value": []},
                ],
            }]
            r_dry = bootstrap_stack.run_bootstrap(
                env, apply=False, use_loopback=True, http_client=c_put,
                profiles={"media-management", "usenet"}, prowlarr_anime_categories=True, preset_backup_file=bk_put,
            )
            self.assertTrue(r_dry["ok"])
            self.assertFalse(bk_put.exists())
            self.assertTrue(any(a["service"] == "prowlarr" and a["target"] == "Sonarr" and a["status"] == "planned" for a in r_dry["actions"]))

            r_put = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=c_put,
                profiles={"media-management", "usenet"}, prowlarr_anime_categories=True, preset_backup_file=bk_put,
            )
            self.assertTrue(r_put["ok"])
            self.assertTrue(r_put["preset_backup_saved"])
            self.assertEqual(stat.S_IMODE(bk_put.stat().st_mode), 0o600)
            self.assertNotIn("synth-son-key-3333", bk_put.read_text(encoding="utf-8"))
            self.assertEqual(next(f["value"] for f in c_put.prowlarr_apps[0]["fields"] if f["name"] == "animeSyncCategories"), [5070])

            # Readback mismatch MUST report preset_backup_saved=True since backup succeeded pre-PUT
            bk_mm = Path(td) / "prw-mm-bk.json"
            c_mm = _FakeWP3Client(bad_readback_key="animeSyncCategories")
            c_mm.prowlarr_apps = [{
                "id": 7, "name": "Sonarr", "implementation": "Sonarr", "syncLevel": "fullSync",
                "enable": True, "appProfileId": 1, "tags": [],
                "fields": [{"name": "animeSyncCategories", "value": []}],
            }]
            r_mm = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=c_mm,
                profiles={"media-management", "usenet"}, prowlarr_anime_categories=True, preset_backup_file=bk_mm,
            )
            self.assertFalse(r_mm["ok"])
            self.assertTrue(r_mm["preset_backup_saved"])
            self.assertTrue(any("readback mismatch" in e for e in r_mm["errors"]))

            # Malformed non-int animeSyncCategories entry skipped safely
            c_mal = _FakeWP3Client()
            c_mal.prowlarr_apps = [{
                "id": 7, "name": "Sonarr", "implementation": "Sonarr",
                "fields": [{"name": "animeSyncCategories", "value": ["bad"]}],
            }]
            r_mal = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=c_mal,
                profiles={"media-management", "usenet"}, prowlarr_anime_categories=True, preset_backup_file=bk_put,
            )
            self.assertTrue(r_mal["ok"])
            self.assertTrue(any(a["service"] == "prowlarr" and a["target"] == "Sonarr" and a["status"] == "skipped_customized" for a in r_mal["actions"]))

            # Ambiguous multiple Sonarr apps skipped safely
            c_amb = _FakeWP3Client()
            c_amb.prowlarr_apps = [
                {"id": 1, "name": "Sonarr", "implementation": "Sonarr", "fields": []},
                {"id": 2, "name": "Sonarr-2", "implementation": "Sonarr", "fields": []},
            ]
            r_amb = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=c_amb,
                profiles={"media-management", "usenet"}, prowlarr_anime_categories=True, preset_backup_file=bk_put,
            )
            self.assertTrue(r_amb["ok"])
            self.assertTrue(any(a["service"] == "prowlarr" and a["target"] == "Sonarr" and a["status"] == "skipped_customized" for a in r_amb["actions"]))

    def test_pr_cfg_05_sab_safety_and_sync_queue_no_contradiction(self) -> None:
        # Ensure empty_postproc (unsupported on 5.2.0-ls288) and host-sized keys are excluded from allowlist
        self.assertNotIn("empty_postproc", bp.SAB_MISC_ALLOWLIST)
        self.assertNotIn("cache_limit", bp.SAB_MISC_ALLOWLIST)
        self.assertNotIn("par2_threads", bp.SAB_MISC_ALLOWLIST)
        self.assertNotIn("direct_unpack_threads", bp.SAB_MISC_ALLOWLIST)

        # Shared keys between bootstrap_presets and sync_queue.desired_sab_misc_config() MUST agree
        preset_targets = {}
        preset_targets.update(bp.SAB_LOW_IMPACT_DEFAULTS_AND_TARGETS)
        preset_targets.update(bp.SAB_SAFETY_DEFAULTS_AND_TARGETS)
        for k, v in sync_queue.desired_sab_misc_config({"par2_threads": 0}):
            if k in preset_targets:
                self.assertTrue(bp._sab_val_matches(preset_targets[k][1], v), f"Conflict on {k}: {preset_targets[k][1]} vs {v}")

        # Customized value is preserved; untouched default is idempotent
        client = _FakeWP3Client()
        client.sab_misc["folder_rename"] = 0
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            sa, se, _ = bp.plan_and_apply_sabnzbd_presets(
                base_url="http://127.0.0.1:8080", api_key="k", preset_lang="en",
                movies_category="movies", tv_category="tv", apply=True, client=client,
                timeout=5.0, backup_file=bk, include_conservative=False, sab_safety=True,
            )
            self.assertEqual(se, [])
            self.assertEqual(client.sab_misc["folder_rename"], 0)
            self.assertTrue(any(a["status"] == "skipped_customized" and "folder_rename" in a["detail"] for a in sa))
            self.assertFalse(any(m == "GET" and "set_config" in u for m, u, _d in client.calls))

    def test_pr_cfg_06_jellyfin_resume_metrics_validation_and_readback(self) -> None:
        jf = _FakeJellyfinCfgClient()
        # Reject bool, inverted pct range, out-of-range duration
        for bad_sys in (
            {"MinResumePct": True},
            {"MinResumePct": 95},  # >= existing MaxResumePct=90
            {"MinResumePct": 50, "MaxResumePct": 50},
            {"MinResumeDurationSeconds": -1},
            {"EnableMetrics": "false"},
        ):
            r = jc.plan_jellyfin_config(client=jf, profile={"system": bad_sys}, apply_actions=False)
            self.assertTrue(r["blocked"], f"Expected blocked for {bad_sys}")
        self.assertEqual(jf.posts, 0)

        with tempfile.TemporaryDirectory() as td:
            snap = Path(td) / "jf-snap.json"
            prof = {"system": {"MinResumePct": 7, "MaxResumePct": 85, "MinResumeDurationSeconds": 180, "EnableMetrics": False}}
            prev = jc.plan_jellyfin_config(client=jf, profile=prof, apply_actions=False)
            self.assertTrue(prev["ok"] and prev["plan_sha256"])
            app = jc.plan_jellyfin_config(client=jf, profile=prof, snapshot_file=snap, confirm_hash=prev["plan_sha256"], apply_actions=True)
            self.assertTrue(app["ok"])
            self.assertEqual(app["applied"], ["system"])
            self.assertEqual(stat.S_IMODE(snap.stat().st_mode), 0o600)

        # Readback mismatch fails closed
        jf_bad = _FakeJellyfinCfgClient(mismatch=True)
        with tempfile.TemporaryDirectory() as td:
            snap = Path(td) / "jf-snap.json"
            prof = {"system": {"MinResumePct": 7}}
            prev = jc.plan_jellyfin_config(client=jf_bad, profile=prof, apply_actions=False)
            app = jc.plan_jellyfin_config(client=jf_bad, profile=prof, snapshot_file=snap, confirm_hash=prev["plan_sha256"], apply_actions=True)
            self.assertFalse(app["ok"])
            self.assertIn("system_readback_mismatch", app["errors"])

    def test_pr_cfg_07_bazarr_defaults_provider_free_backup_readback_and_custom(self) -> None:
        client = _FakeWP3Client()
        env = {"BAZARR_URL": "http://127.0.0.1:6767", "BAZARR_API_KEY": "synth-bz-secret-9999"}
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bz-bk.json"
            rep_dry = bootstrap_stack.run_bootstrap(
                env, apply=False, use_loopback=True, http_client=client,
                profiles={"media-management"}, bazarr_defaults=True, preset_backup_file=bk,
            )
            self.assertTrue(rep_dry["ok"])
            self.assertIs(client.bazarr_settings["general"]["auto_update"], True)
            self.assertFalse(bk.exists())

            rep_app = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=client,
                profiles={"media-management"}, bazarr_defaults=True, preset_backup_file=bk,
            )
            self.assertTrue(rep_app["ok"])
            self.assertTrue(rep_app["preset_backup_saved"])
            self.assertEqual(stat.S_IMODE(bk.stat().st_mode), 0o600)
            self.assertNotIn("synth-bz-secret-9999", bk.read_text(encoding="utf-8"))
            self.assertIs(client.bazarr_settings["general"]["auto_update"], False)
            # Provider config strictly untouched
            self.assertEqual(client.bazarr_settings["opensubtitlescom"]["username"], "untouched-user")

            # Idempotent second run (0 POSTs)
            posts_before = sum(1 for m, _u, _d in client.calls if m == "POST")
            rep_id = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=client,
                profiles={"media-management"}, bazarr_defaults=True, preset_backup_file=bk,
            )
            self.assertTrue(rep_id["ok"])
            self.assertEqual(sum(1 for m, _u, _d in client.calls if m == "POST"), posts_before)

        # Readback mismatch fails closed
        bad_bz = _FakeWP3Client(bad_readback_key="auto_update")
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bz-bk.json"
            rep_bad = bootstrap_stack.run_bootstrap(
                env, apply=True, use_loopback=True, http_client=bad_bz,
                profiles={"media-management"}, bazarr_defaults=True, preset_backup_file=bk,
            )
            self.assertFalse(rep_bad["ok"])
            self.assertTrue(any("readback mismatch" in e for e in rep_bad["errors"]))

    def test_wp3_plan_hash_binds_all_new_flags_and_templates_safe(self) -> None:
        base_rep = {"configured_services": [], "discovered_key_names": [], "actions": [], "warnings": [], "errors": [], "next_steps": []}
        h0 = bootstrap_stack.compute_bootstrap_plan_sha256(base_rep)
        for kw in (
            {"arr_remove_completed": True},
            {"arr_remove_failed": True},
            {"delay_minutes": 180, "delay_bypass_cf_score": 10000},
            {"prowlarr_anime_categories": True},
            {"sab_safety": True},
            {"bazarr_defaults": True},
        ):
            self.assertNotEqual(h0, bootstrap_stack.compute_bootstrap_plan_sha256(base_rep, **kw), f"Plan hash ignored {kw}")

        # Maintainerr reference template is valid JSON, strictly non-imported, and uses generic tags only
        m_ref = json.loads((REPO_ROOT / "templates/maintainerr/conservative-rule-reference.example.json").read_text(encoding="utf-8"))
        self.assertIs(m_ref["auto_imported"], False)
        self.assertEqual(m_ref["media_mount_mode"], "ro,rslave")
        self.assertEqual(m_ref["recommended_global_defaults"]["visibleOnHome"], 0)
        self.assertEqual(m_ref["recommended_global_defaults"]["visibleOnRecommended"], 0)
        self.assertEqual(m_ref["example_rule_profiles"]["movie_conservative"]["forceSeerr"], False)


if __name__ == "__main__":
    unittest.main()
