"""Isolated unit & integration tests for optional first-run presets (bootstrap_presets.py)."""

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
from toolkit import bootstrap_presets as bp  # noqa: E402


class _FakeHttpClient:
    """In-memory fake matching HttpClient.request() for Radarr 7.x, Sonarr 4.x, SABnzbd 5.x."""

    def __init__(self, *, radarr_ver: str = "7.1.2.11103", sonarr_ver: str = "4.0.20.3014", sab_ver: str = "5.2.0") -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.fail_put_substring: str | None = None
        self.fail_marker: str | None = None
        self.require_sab_whitelist_for_client: bool = False
        self.fail_sab_set_keyword: str | None = None
        self.radarr_ver = radarr_ver
        self.sonarr_ver = sonarr_ver
        self.sab_ver = sab_ver

        self.radarr_naming: dict[str, object] = {
            "id": 1,
            "renameMovies": False,
            "replaceIllegalCharacters": True,
            "colonReplacementFormat": "smart",
            "standardMovieFormat": "{Movie Title} ({Release Year}) {Quality Full}",
            "movieFolderFormat": "{Movie Title} ({Release Year})",
        }
        self.radarr_mm: dict[str, object] = {
            "id": 1,
            "downloadPropersAndRepacks": "preferAndUpgrade",
            "minimumFreeSpaceWhenImporting": 100,
            "importExtraFiles": False,
            "autoUnmonitorPreviouslyDownloadedMovies": False,
            "deleteEmptyFolders": False,
        }
        self.radarr_delay: list[dict[str, object]] = [
            {
                "id": 1,
                "enableUsenet": True,
                "enableTorrent": False,
                "preferredProtocol": "usenet",
                "usenetDelay": 0,
                "torrentDelay": 0,
                "bypassIfHighestQuality": True,
                "bypassIfAboveCustomFormatScore": False,
                "minimumCustomFormatScore": 0,
                "order": 2147483647,
                "tags": [],
            }
        ]
        self.radarr_ui: dict[str, object] = {
            "id": 1,
            "firstDayOfWeek": 0,
            "timeFormat": "h(:mm)a",
            "shortDateFormat": "MMM D YYYY",
        }
        self.sonarr_naming: dict[str, object] = {
            "id": 1,
            "renameEpisodes": False,
            "replaceIllegalCharacters": True,
            "multiEpisodeStyle": 5,
            "standardEpisodeFormat": "{Series Title} - S{season:00}E{episode:00} - {Episode Title} {Quality Full}",
            "seriesFolderFormat": "{Series Title}",
            "seasonFolderFormat": "Season {season}",
            "specialsFolderFormat": "Specials",
        }
        self.sonarr_mm: dict[str, object] = {
            "id": 1,
            "downloadPropersAndRepacks": "preferAndUpgrade",
            "minimumFreeSpaceWhenImporting": 100,
            "importExtraFiles": False,
            "autoUnmonitorPreviouslyDownloadedEpisodes": False,
            "deleteEmptyFolders": False,
        }
        self.sonarr_delay: list[dict[str, object]] = [
            {
                "id": 1,
                "enableUsenet": True,
                "enableTorrent": False,
                "preferredProtocol": "usenet",
                "usenetDelay": 0,
                "torrentDelay": 0,
                "bypassIfHighestQuality": True,
                "bypassIfAboveCustomFormatScore": False,
                "minimumCustomFormatScore": 0,
                "order": 2147483647,
                "tags": [],
            }
        ]
        self.sonarr_ui: dict[str, object] = {
            "id": 1,
            "firstDayOfWeek": 0,
            "timeFormat": "h(:mm)a",
            "shortDateFormat": "MMM D YYYY",
        }
        self.sab_misc: dict[str, object] = {
            "download_dir": "Downloads/incomplete",
            "complete_dir": "Downloads/complete",
            "auto_browser": 1,
            "check_new_rel": 1,
            "language": "en",
            "host_whitelist": ["abc123def456"],
            "ignore_samples": 0,
            "no_dupes": 0,
            "no_smart_dupes": 0,
            "no_series_dupes": 0,
            "pause_on_post_processing": 0,
            "nice": "",
            "ionice": "",
        }
        self.corrupt_arr_readback_field: str | None = None
        self.corrupt_sab_readback_key: str | None = None
        self.sab_cats: list[dict[str, object]] = [
            {"name": "*", "dir": ""},
            {"name": "movies", "dir": "movies"},
        ]
        self.sab_servers: list[dict[str, object]] = []
        self.arr_roots: dict[str, list[dict[str, object]]] = {"radarr": [{"path": "/data/media/movies"}], "sonarr": [{"path": "/data/media/tv"}]}
        self.arr_tags: dict[str, list[dict[str, object]]] = {"radarr": [], "sonarr": []}
        self.arr_clients: dict[str, list[dict[str, object]]] = {"radarr": [], "sonarr": []}
        self.arr_notifs: dict[str, list[dict[str, object]]] = {"radarr": [], "sonarr": []}

    def mutations(self) -> list[tuple[str, str, object]]:
        out = []
        for method, url, data in self.calls:
            if method in ("PUT", "POST", "DELETE"):
                out.append((method, url, data))
            elif "mode=set_config" in url:
                out.append((method, url, data))
        return out

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: object = None,
        timeout: float = 8.0,
        service: str | None = None,
        max_retries: int = 0,
        allow_redirects: bool = False,
        disable_proxy: bool = True,
    ) -> tuple[int | None, object, str | None]:
        assert allow_redirects is False
        assert disable_proxy is True
        self.calls.append((method, url, data))
        if self.fail_put_substring and method == "PUT" and self.fail_put_substring in url:
            err = f"HTTP 500 apikey={self.fail_marker or 'SECRET'}"
            return 500, None, err

        parsed = urllib.parse.urlparse(url)
        port = parsed.port
        path = parsed.path

        if port in (7878, 8989):
            app = "radarr" if port == 7878 else "sonarr"
            if method == "GET":
                if path == "/api/v3/rootfolder":
                    return 200, self.arr_roots[app], None
                if path == "/api/v3/tag":
                    return 200, self.arr_tags[app], None
                if path == "/api/v3/downloadclient":
                    return 200, self.arr_clients[app], None
                if path == "/api/v3/notification":
                    return 200, self.arr_notifs[app], None
                if path == "/api/v3/system/status":
                    return 200, {"version": self.radarr_ver if app == "radarr" else self.sonarr_ver}, None
                if path == "/api/v3/config/naming":
                    return 200, dict(self.radarr_naming if app == "radarr" else self.sonarr_naming), None
                if path == "/api/v3/config/mediamanagement":
                    mm_out = dict(self.radarr_mm if app == "radarr" else self.sonarr_mm)
                    if self.corrupt_arr_readback_field and self.corrupt_arr_readback_field in mm_out:
                        mm_out[self.corrupt_arr_readback_field] = False
                    return 200, mm_out, None
                if path == "/api/v3/config/ui":
                    return 200, dict(self.radarr_ui if app == "radarr" else self.sonarr_ui), None
                if path == "/api/v3/delayprofile":
                    return 200, [dict(d) for d in (self.radarr_delay if app == "radarr" else self.sonarr_delay)], None
                if path.startswith("/api/v3/delayprofile/"):
                    dp_id = int(path.rsplit("/", 1)[-1])
                    for d in (self.radarr_delay if app == "radarr" else self.sonarr_delay):
                        if d.get("id") == dp_id:
                            out_d = dict(d)
                            if self.corrupt_arr_readback_field == "usenetDelay":
                                out_d["usenetDelay"] = 0
                            return 200, out_d, None
                    return 404, None, "HTTP 404"
            if method == "POST":
                assert isinstance(data, dict)
                if path == "/api/v3/tag":
                    self.arr_tags[app].append(data)
                elif path == "/api/v3/downloadclient":
                    if self.require_sab_whitelist_for_client:
                        wl = [str(x).lower() for x in self.sab_misc.get("host_whitelist", [])]  # type: ignore[union-attr]
                        if "sabnzbd" not in wl:
                            return 400, None, "HTTP 400 SABnzbd host_whitelist rejected hostname 'sabnzbd'"
                    self.arr_clients[app].append(data)
                elif path == "/api/v3/notification":
                    self.arr_notifs[app].append(data)
                return 201, data, None
            if method == "PUT":
                assert isinstance(data, dict)
                if path.startswith("/api/v3/config/naming"):
                    if app == "radarr":
                        self.radarr_naming = dict(data)
                    else:
                        self.sonarr_naming = dict(data)
                    return 202, data, None
                if path.startswith("/api/v3/config/mediamanagement"):
                    if app == "radarr":
                        self.radarr_mm = dict(data)
                    else:
                        self.sonarr_mm = dict(data)
                    return 202, data, None
                if path.startswith("/api/v3/config/ui"):
                    if app == "radarr":
                        self.radarr_ui = dict(data)
                    else:
                        self.sonarr_ui = dict(data)
                    return 202, data, None
                if path.startswith("/api/v3/delayprofile"):
                    dp_id = data.get("id")
                    store = self.radarr_delay if app == "radarr" else self.sonarr_delay
                    for idx, item in enumerate(store):
                        if item.get("id") == dp_id:
                            store[idx] = dict(data)
                            return 202, data, None
                    return 404, None, "HTTP 404"

        if port == 8080 and path == "/api":
            qs = urllib.parse.parse_qs(parsed.query)
            mode = qs.get("mode", [""])[0]
            if mode == "version":
                return 200, {"version": self.sab_ver}, None
            if mode == "get_config":
                sec = qs.get("section", [""])[0]
                if sec == "misc":
                    m_out = dict(self.sab_misc)
                    if self.corrupt_sab_readback_key and self.corrupt_sab_readback_key in m_out:
                        m_out[self.corrupt_sab_readback_key] = 0
                    return 200, {"config": {"misc": m_out}}, None
                if sec == "categories":
                    return 200, {"config": {"categories": list(self.sab_cats)}}, None
            if mode == "set_config":
                sec = qs.get("section", [""])[0]
                if sec == "misc":
                    kw = qs["keyword"][0]
                    val = qs["value"][0]
                    if self.fail_sab_set_keyword == kw:
                        return 500, None, "HTTP 500 simulated SABnzbd preset failure"
                    if kw == "host_whitelist":
                        self.sab_misc["host_whitelist"] = [p.strip() for p in val.split(",") if p.strip()]
                    elif kw in ("auto_browser", "check_new_rel", "no_dupes", "no_smart_dupes"):
                        self.sab_misc[kw] = int(val)
                    elif kw in ("ignore_samples", "pause_on_post_processing"):
                        # Match real SABnzbd 5.2.0 returning JSON bool True/False on readback
                        self.sab_misc[kw] = (val == "1")
                    else:
                        self.sab_misc[kw] = val
                    return 200, {"config": {"misc": {kw: self.sab_misc[kw]}}}, None
                if sec == "categories":
                    name = qs["name"][0]
                    self.sab_cats.append({"name": name, "dir": qs.get("dir", [name])[0]})
                    return 200, {"config": {"categories": list(self.sab_cats)}}, None

        return 404, None, f"unhandled {method} {url}"


class BootstrapPresetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rad_key = "SYNTH_RAD_KEY_PRESET_1111"
        self.son_key = "SYNTH_SON_KEY_PRESET_2222"
        self.sab_key = "SYNTH_SAB_KEY_PRESET_3333"
        self.env = {
            "RADARR_API_KEY": self.rad_key,
            "SONARR_API_KEY": self.son_key,
            "SABNZBD_API_KEY": self.sab_key,
        }
        self.all_secrets = [self.rad_key, self.son_key, self.sab_key]

    def test_validate_preset_options_closed_allowlist(self) -> None:
        self.assertEqual(bp.validate_preset_options("none", "en"), ("none", "en"))
        self.assertEqual(bp.validate_preset_options("conservative", "de"), ("conservative", "de"))
        with self.assertRaises(ValueError):
            bp.validate_preset_options("aggressive", "en")
        with self.assertRaises(ValueError):
            bp.validate_preset_options("conservative", "fr")

    def test_dry_run_makes_zero_mutations_and_no_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backup = Path(td) / "presets-backup.json"
            fake = _FakeHttpClient()
            report = bootstrap_stack.run_bootstrap(
                self.env,
                apply=False,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=backup,
            )
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["dry_run"])
            self.assertFalse(report["preset_backup_saved"])
            self.assertFalse(backup.exists())
            self.assertEqual(fake.mutations(), [])
            summary = bootstrap_stack.summarize_bootstrap_actions(report)
            self.assertGreater(summary["planned"], 5)
            for sec in self.all_secrets:
                self.assertNotIn(sec, json.dumps(report))

    def test_apply_idempotent_backup_0600_and_zero_servers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backup = Path(td) / "presets-backup.json"
            fake = _FakeHttpClient()
            rep1 = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=backup,
            )
            self.assertTrue(rep1["ok"], rep1)
            self.assertTrue(rep1["preset_backup_saved"])
            self.assertTrue(backup.is_file())
            mode = stat.S_IMODE(os.stat(backup).st_mode)
            self.assertEqual(mode, 0o600)
            bk_text = backup.read_text(encoding="utf-8")
            for sec in self.all_secrets:
                self.assertNotIn(sec, bk_text)
                self.assertNotIn(sec, json.dumps(rep1))

            # Verify expected conservative & DE settings applied
            self.assertTrue(fake.radarr_naming["renameMovies"])
            self.assertEqual(fake.radarr_mm["downloadPropersAndRepacks"], "doNotPrefer")
            self.assertEqual(fake.radarr_mm["minimumFreeSpaceWhenImporting"], 2048)
            self.assertTrue(fake.radarr_mm["importExtraFiles"])
            self.assertEqual(fake.radarr_ui["timeFormat"], "HH:mm")
            self.assertTrue(fake.sonarr_naming["renameEpisodes"])
            self.assertEqual(fake.sonarr_ui["firstDayOfWeek"], 1)
            self.assertEqual(fake.sab_misc["download_dir"], "/data/usenet/incomplete")
            self.assertEqual(fake.sab_misc["complete_dir"], "/data/usenet/complete")
            self.assertEqual(fake.sab_misc["auto_browser"], 0)
            self.assertEqual(fake.sab_misc["check_new_rel"], 0)
            self.assertEqual(fake.sab_misc["language"], "de")
            self.assertEqual(fake.sab_misc["host_whitelist"], ["abc123def456", "sabnzbd"])
            self.assertNotIn("*", fake.sab_misc["host_whitelist"])
            self.assertEqual(fake.sab_servers, [])
            self.assertIn("tv", [c["name"] for c in fake.sab_cats])

            # Second apply MUST be fully idempotent (zero extra mutations)
            mut_before = len(fake.mutations())
            rep2 = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=backup,
            )
            self.assertTrue(rep2["ok"], rep2)
            self.assertEqual(len(fake.mutations()), mut_before)
            sum2 = bootstrap_stack.summarize_bootstrap_actions(rep2)
            self.assertEqual(sum2["updated"], 0)
            self.assertEqual(sum2["created"], 0)
            self.assertEqual(sum2["planned"], 0)

    def test_preserves_customized_values_and_wildcard_whitelist(self) -> None:
        fake = _FakeHttpClient()
        fake.radarr_naming["standardMovieFormat"] = "{Movie Title} - CUSTOM"
        fake.radarr_mm["minimumFreeSpaceWhenImporting"] = 4096
        fake.sonarr_ui["timeFormat"] = "custom-fmt"
        fake.sab_misc["download_dir"] = "/custom/inc"
        fake.sab_misc["host_whitelist"] = ["*"]

        with tempfile.TemporaryDirectory() as td:
            backup = Path(td) / "bk.json"
            rep = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=backup,
            )
            self.assertTrue(rep["ok"], rep)
            self.assertEqual(fake.radarr_naming["standardMovieFormat"], "{Movie Title} - CUSTOM")
            self.assertFalse(fake.radarr_naming["renameMovies"])
            self.assertEqual(fake.radarr_mm["minimumFreeSpaceWhenImporting"], 4096)
            # Untouched sibling fields still filled safely
            self.assertEqual(fake.radarr_mm["downloadPropersAndRepacks"], "doNotPrefer")
            self.assertEqual(fake.sonarr_ui["timeFormat"], "custom-fmt")
            self.assertEqual(fake.sab_misc["download_dir"], "/custom/inc")
            self.assertEqual(fake.sab_misc["host_whitelist"], ["*"])
            statuses = {(a["service"], a["target"]): a["status"] for a in rep["actions"] if a["kind"] == "preset"}
            self.assertEqual(statuses[("radarr", "naming")], "skipped_customized")

    def test_unsupported_major_versions_fail_closed(self) -> None:
        fake = _FakeHttpClient(radarr_ver="6.9.0", sonarr_ver="3.0.10", sab_ver="4.5.5")
        rep = bootstrap_stack.run_bootstrap(
            self.env,
            apply=True,
            use_loopback=True,
            use_os_env=False,
            http_client=fake,
            profiles={"media-management", "usenet"},
            preset_profile="conservative",
            preset_lang="en",
            preset_backup_file=None,
        )
        self.assertTrue(rep["ok"], rep)
        preset_acts = [a for a in rep["actions"] if a["kind"] == "preset"]
        self.assertEqual(len(preset_acts), 3)
        self.assertTrue(all(a["status"] == "skipped_unsupported_version" for a in preset_acts), preset_acts)
        # Only tags/clients/notifs may have been POSTed — zero config PUTs or SAB set_config!
        self.assertFalse(any(m == "PUT" or "mode=set_config" in u for m, u, _ in fake.mutations()))

    def test_symlink_backup_refuses_mutations_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "real.json"
            target.write_text("{}", encoding="utf-8")
            link = Path(td) / "link.json"
            link.symlink_to(target)
            fake = _FakeHttpClient()
            rep = bootstrap_stack.run_bootstrap(
                {"RADARR_API_KEY": self.rad_key},
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management"},
                preset_profile="conservative",
                preset_lang="en",
                preset_backup_file=link,
            )
            self.assertFalse(rep["ok"])
            self.assertFalse(rep["preset_backup_saved"])
            self.assertFalse(any(m == "PUT" for m, _u, _d in fake.mutations()))
            self.assertFalse(fake.radarr_naming["renameMovies"])

    def test_error_marker_secret_never_leaks_and_plan_sha_binds_preset(self) -> None:
        marker = "SYNTH_PUT_ERROR_MARKER_99999"
        fake = _FakeHttpClient()
        fake.fail_put_substring = "/api/v3/config/naming"
        fake.fail_marker = marker
        rep_none = bootstrap_stack.run_bootstrap(
            {"RADARR_API_KEY": self.rad_key},
            apply=False,
            use_loopback=True,
            use_os_env=False,
            http_client=fake,
            profiles={"media-management"},
            preset_profile="none",
        )
        rep_en = bootstrap_stack.run_bootstrap(
            {"RADARR_API_KEY": self.rad_key},
            apply=False,
            use_loopback=True,
            use_os_env=False,
            http_client=fake,
            profiles={"media-management"},
            preset_profile="conservative",
            preset_lang="en",
        )
        rep_de = bootstrap_stack.run_bootstrap(
            {"RADARR_API_KEY": self.rad_key},
            apply=False,
            use_loopback=True,
            use_os_env=False,
            http_client=fake,
            profiles={"media-management"},
            preset_profile="conservative",
            preset_lang="de",
        )
        sha_none = bootstrap_stack.compute_bootstrap_plan_sha256(rep_none, preset_profile="none", preset_lang="en")
        sha_en = bootstrap_stack.compute_bootstrap_plan_sha256(rep_en, preset_profile="conservative", preset_lang="en")
        sha_de = bootstrap_stack.compute_bootstrap_plan_sha256(rep_de, preset_profile="conservative", preset_lang="de")
        self.assertEqual(len({sha_none, sha_en, sha_de}), 3)

        rep_err = bootstrap_stack.run_bootstrap(
            {"RADARR_API_KEY": self.rad_key},
            apply=True,
            use_loopback=True,
            use_os_env=False,
            http_client=fake,
            profiles={"media-management"},
            preset_profile="conservative",
            preset_lang="en",
        )
        self.assertFalse(rep_err["ok"])
        blob = json.dumps(rep_err)
        self.assertNotIn(marker, blob)
        self.assertNotIn(self.rad_key, blob)
        self.assertIn("beibehalten", bootstrap_stack._localize_note("preserved: timeFormat", "de"))

    def test_sabnzbd_boolean_flag_idempotency(self) -> None:
        fake = _FakeHttpClient()
        fake.sab_misc["auto_browser"] = True
        fake.sab_misc["check_new_rel"] = True
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            rep1 = bootstrap_stack.run_bootstrap(
                {"SABNZBD_API_KEY": self.sab_key},
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"usenet"},
                preset_profile="conservative",
                preset_lang="en",
                preset_backup_file=bk,
            )
            self.assertTrue(rep1["ok"], rep1)
            # Simulate SABnzbd 5.2.0 returning JSON booleans (False instead of 0)
            fake.sab_misc["auto_browser"] = False
            fake.sab_misc["check_new_rel"] = False
            muts = len(fake.mutations())
            rep2 = bootstrap_stack.run_bootstrap(
                {"SABNZBD_API_KEY": self.sab_key},
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"usenet"},
                preset_profile="conservative",
                preset_lang="en",
                preset_backup_file=bk,
            )
            self.assertTrue(rep2["ok"], rep2)
            self.assertEqual(len(fake.mutations()), muts)
            statuses = {(a["service"], a["target"]): a["status"] for a in rep2["actions"] if a["kind"] == "preset"}
            self.assertEqual(statuses[("sabnzbd", "misc")], "exists")

    def test_sab_whitelist_and_categories_applied_before_arr_download_clients(self) -> None:
        fake = _FakeHttpClient()
        fake.require_sab_whitelist_for_client = True
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            # Dry-run remains strictly read-only (0 mutations, 0 backup)
            rep_dry = bootstrap_stack.run_bootstrap(
                self.env,
                apply=False,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=bk,
            )
            self.assertTrue(rep_dry["ok"], rep_dry)
            self.assertEqual(fake.mutations(), [])
            self.assertFalse(bk.exists())

            # FIRST apply MUST succeed for both Radarr & Sonarr SABnzbd download clients
            rep1 = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=bk,
            )
            self.assertTrue(rep1["ok"], rep1)
            self.assertEqual(len(fake.arr_clients["radarr"]), 1)
            self.assertEqual(len(fake.arr_clients["sonarr"]), 1)
            self.assertIn("sabnzbd", fake.sab_misc["host_whitelist"])
            self.assertEqual(fake.sab_servers, [])

            # Second apply MUST make 0 mutations
            mut_before = len(fake.mutations())
            rep2 = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=bk,
            )
            self.assertTrue(rep2["ok"], rep2)
            self.assertEqual(len(fake.mutations()), mut_before)

    def test_failed_sab_preset_blocks_dependent_download_client_posts(self) -> None:
        fake = _FakeHttpClient()
        fake.require_sab_whitelist_for_client = True
        fake.fail_sab_set_keyword = "host_whitelist"
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            rep = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=bk,
            )
            self.assertFalse(rep["ok"])
            self.assertEqual(fake.arr_clients["radarr"], [])
            self.assertEqual(fake.arr_clients["sonarr"], [])
            self.assertFalse(any(m == "POST" and "/api/v3/downloadclient" in u for m, u, _ in fake.mutations()))
            dc_acts = [a for a in rep["actions"] if a["kind"] == "download_client" and a["target"] == "SABnzbd"]
            self.assertEqual(len(dc_acts), 2)
            self.assertTrue(all(a["status"] == "skipped" and "blocked by failed SABnzbd preset prerequisite" in a["detail"] for a in dc_acts), dc_acts)
            self.assertIn("blockiert wegen fehlgeschlagener SABnzbd-Preset-Voraussetzung", bootstrap_stack._localize_note(dc_acts[0]["detail"], "de"))

    def test_block_b_validate_extras_rejects_bad_types_and_bounds(self) -> None:
        self.assertEqual(
            bp.validate_preset_extras(delay_minutes=180, jellyfin_id_naming=True, sab_low_impact=True),
            {
                "jellyfin_id_naming": True,
                "delay_minutes": 180,
                "delay_bypass_cf_score": 0,
                "arr_auto_unmonitor": False,
                "arr_delete_empty_folders": False,
                "arr_remove_completed": False,
                "arr_remove_failed": False,
                "prowlarr_anime_categories": False,
                "sab_low_impact": True,
                "sab_safety": False,
                "sab_allow_internal_host": False,
                "bazarr_link": False,
                "bazarr_defaults": False,
            },
        )
        for bad_delay in (True, False, -1, 14, 1441, "180"):
            with self.assertRaises(ValueError):
                bp.validate_preset_extras(delay_minutes=bad_delay)
        for field in (
            "jellyfin_id_naming",
            "arr_auto_unmonitor",
            "arr_delete_empty_folders",
            "arr_remove_completed",
            "arr_remove_failed",
            "prowlarr_anime_categories",
            "sab_low_impact",
            "sab_safety",
            "bazarr_defaults",
        ):
            with self.assertRaises(ValueError):
                bp.validate_preset_extras(**{field: 1})

    def test_block_b_defaults_never_enabled_by_conservative_alone(self) -> None:
        fake = _FakeHttpClient()
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            rep = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="conservative",
                preset_lang="de",
                preset_backup_file=bk,
            )
            self.assertTrue(rep["ok"], rep)
            self.assertNotIn("[imdbid-", str(fake.radarr_naming["movieFolderFormat"]))
            self.assertNotIn("[tvdbid-", str(fake.sonarr_naming["seriesFolderFormat"]))
            self.assertEqual(fake.radarr_delay[0]["usenetDelay"], 0)
            self.assertFalse(fake.radarr_mm["autoUnmonitorPreviouslyDownloadedMovies"])
            self.assertFalse(fake.radarr_mm["deleteEmptyFolders"])
            self.assertFalse(fake.sonarr_mm["autoUnmonitorPreviouslyDownloadedEpisodes"])
            self.assertFalse(fake.sonarr_mm["deleteEmptyFolders"])
            self.assertEqual(fake.sab_misc["ignore_samples"], 0)
            self.assertEqual(fake.sab_misc["no_dupes"], 0)
            self.assertEqual(fake.sab_misc["no_smart_dupes"], 0)
            self.assertEqual(fake.sab_misc["pause_on_post_processing"], 0)
            self.assertEqual(fake.sab_misc["nice"], "")
            self.assertEqual(fake.sab_misc["ionice"], "")

    def test_block_b_separate_opt_ins_readback_idempotency_and_torrent_preserved(self) -> None:
        fake = _FakeHttpClient()
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            rep_dry = bootstrap_stack.run_bootstrap(
                self.env,
                apply=False,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="none",
                jellyfin_id_naming=True,
                delay_minutes=180,
                arr_auto_unmonitor=True,
                arr_delete_empty_folders=True,
                sab_low_impact=True,
                preset_backup_file=bk,
            )
            self.assertTrue(rep_dry["ok"], rep_dry)
            self.assertEqual(fake.mutations(), [])
            self.assertFalse(bk.exists())

            sha_plain = bootstrap_stack.compute_bootstrap_plan_sha256(rep_dry, preset_profile="none")
            sha_b = bootstrap_stack.compute_bootstrap_plan_sha256(
                rep_dry,
                preset_profile="none",
                jellyfin_id_naming=True,
                delay_minutes=180,
                arr_auto_unmonitor=True,
                arr_delete_empty_folders=True,
                sab_low_impact=True,
            )
            self.assertNotEqual(sha_plain, sha_b)
            # Pre-seed exact internal host so Block B preset=none test isolates Block B flags from bp82r guard
            fake.sab_misc["host_whitelist"].append("sabnzbd")

            rep1 = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="none",
                jellyfin_id_naming=True,
                delay_minutes=180,
                arr_auto_unmonitor=True,
                arr_delete_empty_folders=True,
                sab_low_impact=True,
                preset_backup_file=bk,
            )
            self.assertTrue(rep1["ok"], rep1)
            self.assertEqual(stat.S_IMODE(os.stat(bk).st_mode), 0o600)
            self.assertIn("[imdbid-{ImdbId}]", str(fake.radarr_naming["movieFolderFormat"]))
            self.assertIn("[tvdbid-{TvdbId}]", str(fake.sonarr_naming["seriesFolderFormat"]))
            self.assertEqual(fake.radarr_delay[0]["usenetDelay"], 180)
            self.assertFalse(fake.radarr_delay[0]["bypassIfHighestQuality"])
            self.assertFalse(fake.radarr_delay[0]["enableTorrent"])
            self.assertEqual(fake.sonarr_delay[0]["usenetDelay"], 180)
            self.assertFalse(fake.sonarr_delay[0]["enableTorrent"])
            self.assertTrue(fake.radarr_mm["autoUnmonitorPreviouslyDownloadedMovies"])
            self.assertTrue(fake.radarr_mm["deleteEmptyFolders"])
            self.assertTrue(fake.sonarr_mm["autoUnmonitorPreviouslyDownloadedEpisodes"])
            self.assertTrue(fake.sonarr_mm["deleteEmptyFolders"])
            # SAB low-impact/safety verified fields applied (bool readback True normalized!)
            self.assertTrue(fake.sab_misc["ignore_samples"])
            self.assertEqual(fake.sab_misc["no_dupes"], 2)
            self.assertEqual(fake.sab_misc["no_smart_dupes"], 2)
            self.assertEqual(fake.sab_misc["no_series_dupes"], 0)
            self.assertTrue(fake.sab_misc["pause_on_post_processing"])
            self.assertEqual(fake.sab_misc["nice"], "-n 19")
            self.assertEqual(fake.sab_misc["ionice"], "-c3")
            # Standalone sab_low_impact must NOT alter host_whitelist or categories
            self.assertEqual(fake.sab_misc["host_whitelist"], ["abc123def456", "sabnzbd"])
            self.assertNotIn("tv", [c["name"] for c in fake.sab_cats])

            # Second apply MUST be idempotent (0 extra mutations)
            mut_before = len(fake.mutations())
            rep2 = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="none",
                jellyfin_id_naming=True,
                delay_minutes=180,
                arr_auto_unmonitor=True,
                arr_delete_empty_folders=True,
                sab_low_impact=True,
                preset_backup_file=bk,
            )
            self.assertTrue(rep2["ok"], rep2)
            self.assertEqual(len(fake.mutations()), mut_before)

    def test_block_b_skips_custom_and_fails_on_readback_mismatch(self) -> None:
        fake = _FakeHttpClient()
        fake.radarr_delay[0]["usenetDelay"] = 60
        fake.sonarr_delay.append({"id": 2, "tags": [], "usenetDelay": 0, "enableUsenet": True, "bypassIfHighestQuality": True})
        fake.corrupt_sab_readback_key = "no_dupes"
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk.json"
            rep = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake,
                profiles={"media-management", "usenet"},
                preset_profile="none",
                delay_minutes=180,
                sab_low_impact=True,
                preset_backup_file=bk,
            )
            self.assertFalse(rep["ok"])
            self.assertEqual(fake.radarr_delay[0]["usenetDelay"], 60)
            self.assertEqual(fake.sonarr_delay[0]["usenetDelay"], 0)
            statuses = {(a["service"], a["target"]): a["status"] for a in rep["actions"] if a["kind"] == "preset"}
            self.assertEqual(statuses[("radarr", "delay_profile")], "skipped_customized")
            self.assertEqual(statuses[("sonarr", "delay_profile")], "skipped_customized")
            self.assertEqual(statuses[("sabnzbd", "misc.no_dupes")], "error")
            self.assertTrue(any("readback mismatch" in e for e in rep["errors"]), rep["errors"])

        fake2 = _FakeHttpClient()
        fake2.corrupt_arr_readback_field = "usenetDelay"
        with tempfile.TemporaryDirectory() as td:
            rep_rb = bootstrap_stack.run_bootstrap(
                {"RADARR_API_KEY": self.rad_key},
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake2,
                profiles={"media-management"},
                preset_profile="none",
                delay_minutes=180,
                preset_backup_file=Path(td) / "bk2.json",
            )
            self.assertFalse(rep_rb["ok"])
            self.assertTrue(any("readback mismatch on usenetDelay" in e for e in rep_rb["errors"]), rep_rb["errors"])

    def test_block_c_sab_host_whitelist_guard_and_opt_in(self) -> None:
        # 1. preset=none + fresh SAB without 'sabnzbd' blocks cleanly without blind POST /downloadclient
        fake_blk = _FakeHttpClient()
        fake_blk.require_sab_whitelist_for_client = True
        dry = bootstrap_stack.run_bootstrap(
            self.env,
            apply=False,
            use_loopback=True,
            use_os_env=False,
            http_client=fake_blk,
            profiles={"media-management", "usenet"},
            preset_profile="none",
        )
        self.assertTrue(dry["ok"], dry)
        dl_dry = [a for a in dry["actions"] if a["kind"] == "download_client"]
        self.assertEqual({a["status"] for a in dl_dry}, {"skipped"})
        self.assertTrue(any("host_whitelist" in s for s in dry["next_steps"]))
        self.assertEqual(fake_blk.mutations(), [])

        app_blk = bootstrap_stack.run_bootstrap(
            self.env,
            apply=True,
            use_loopback=True,
            use_os_env=False,
            http_client=fake_blk,
            profiles={"media-management", "usenet"},
            preset_profile="none",
        )
        self.assertFalse(app_blk["ok"])
        dl_app = [a for a in app_blk["actions"] if a["kind"] == "download_client"]
        self.assertEqual({a["status"] for a in dl_app}, {"error"})
        self.assertFalse(any(p.endswith("/downloadclient") for _m, p, _b in fake_blk.mutations()))
        self.assertNotIn("sabnzbd", [str(x).lower() for x in fake_blk.sab_misc["host_whitelist"]])

        # 2. preset=none + sab_allow_internal_host=True adds 'sabnzbd' additively, keeps container ID, 0600 backup, idempotent
        fake_ok = _FakeHttpClient()
        fake_ok.require_sab_whitelist_for_client = True
        init_cats = list(fake_ok.sab_cats)
        with tempfile.TemporaryDirectory() as td:
            bk = Path(td) / "bk-sab-wl.json"
            rep1 = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake_ok,
                profiles={"media-management", "usenet"},
                preset_profile="none",
                sab_allow_internal_host=True,
                preset_backup_file=bk,
            )
            self.assertTrue(rep1["ok"], rep1)
            self.assertTrue(rep1["preset_backup_saved"])
            self.assertEqual(stat.S_IMODE(bk.stat().st_mode), 0o600)
            self.assertEqual(fake_ok.sab_misc["host_whitelist"], ["abc123def456", "sabnzbd"])
            self.assertNotIn("*", fake_ok.sab_misc["host_whitelist"])
            # Other conservative settings and categories must remain untouched!
            self.assertEqual(fake_ok.sab_misc["auto_browser"], 1)
            self.assertEqual(fake_ok.sab_cats, init_cats)
            mut_cnt = len(fake_ok.mutations())
            rep2 = bootstrap_stack.run_bootstrap(
                self.env,
                apply=True,
                use_loopback=True,
                use_os_env=False,
                http_client=fake_ok,
                profiles={"media-management", "usenet"},
                preset_profile="none",
                sab_allow_internal_host=True,
                preset_backup_file=bk,
            )
            self.assertTrue(rep2["ok"], rep2)
            self.assertEqual(len(fake_ok.mutations()), mut_cnt)

        # 3. Existing wildcard '*' is preserved (never rewritten) and triggers advisory warning
        fake_wc = _FakeHttpClient()
        fake_wc.sab_misc["host_whitelist"] = ["*"]
        rep_wc = bootstrap_stack.run_bootstrap(
            self.env,
            apply=False,
            use_loopback=True,
            use_os_env=False,
            http_client=fake_wc,
            profiles={"media-management", "usenet"},
            preset_profile="none",
        )
        self.assertTrue(rep_wc["ok"])
        self.assertTrue(any("'*'" in w for w in rep_wc["warnings"]))
        self.assertEqual(fake_wc.sab_misc["host_whitelist"], ["*"])

        # 4. Bool validation rejects non-bools for new Block C flags
        for field in ("sab_allow_internal_host", "bazarr_link"):
            with self.assertRaises(ValueError):
                bp.validate_preset_extras(**{field: 1})

    def test_block_c_bazarr_opt_in_links_backup_readback_and_idempotency(self) -> None:
        class _FakeBazarrClient:
            def __init__(self, *, version: str = "1.6.3", custom_radarr: bool = False, bad_readback: bool = False) -> None:
                self.version = version
                self.bad_readback = bad_readback
                self.posts: list[dict[str, str]] = []
                self.settings: dict[str, object] = {
                    "general": {"use_radarr": custom_radarr, "use_sonarr": False},
                    "radarr": {
                        "ip": "custom-radarr" if custom_radarr else "127.0.0.1",
                        "port": 17878 if custom_radarr else 7878,
                        "base_url": "/radarr" if custom_radarr else "/",
                        "ssl": False,
                        "apikey": "customkey123456" if custom_radarr else "",
                    },
                    "sonarr": {"ip": "127.0.0.1", "port": 8989, "base_url": "/", "ssl": False, "apikey": ""},
                }

            def request(self, method: str, url: str, headers=None, data=None, *, form_data=None, **_kw):
                if method == "GET" and url.endswith("/api/system/status"):
                    return 200, {"data": {"bazarr_version": self.version}}, None
                if method == "GET" and url.endswith("/api/system/settings"):
                    return 200, json.loads(json.dumps(self.settings)), None
                if method == "POST" and url.endswith("/api/system/settings"):
                    assert form_data is not None and data is None
                    self.posts.append(dict(form_data))
                    gen = self.settings["general"]
                    for app in ("radarr", "sonarr"):
                        if f"settings-general-use_{app}" in form_data:
                            gen[f"use_{app}"] = form_data[f"settings-general-use_{app}"] == "true"
                            sec = self.settings[app]
                            sec["ip"] = "wrong-host" if self.bad_readback else form_data[f"settings-{app}-ip"]
                            sec["port"] = int(form_data[f"settings-{app}-port"])
                            # Match Bazarr v1.6.3 live normalization: '/' -> ''
                            sec["base_url"] = "" if form_data[f"settings-{app}-base_url"] == "/" else form_data[f"settings-{app}-base_url"]
                            sec["ssl"] = form_data[f"settings-{app}-ssl"] == "true"
                            sec["apikey"] = form_data[f"settings-{app}-apikey"]
                    return 204, None, None
                return 404, None, f"HTTP 404 for {url}"

        rk = "radarr_secret_baz_test_123456"
        sk = "sonarr_secret_baz_test_123456"
        bk_key = "bazarr_secret_baz_test_123456"
        # Default off: 0 requests to Bazarr
        fc_off = _FakeBazarrClient()
        a_off, e_off, b_off = bp.plan_and_apply_bazarr_links(
            base_url="http://127.0.0.1:6767", api_key=bk_key, targets=[], apply=False, client=fc_off, timeout=5.0, backup_file=None
        )
        self.assertEqual((a_off, e_off, b_off), ([], [], {}))
        self.assertEqual(fc_off.posts, [])

        # Dry-run plans both links with 0 POSTs and 0 backup file
        fc = _FakeBazarrClient()
        with tempfile.TemporaryDirectory() as td:
            bk_file = Path(td) / "baz-bk.json"
            da, de, _db = bp.plan_and_apply_bazarr_links(
                base_url="http://127.0.0.1:6767",
                api_key=bk_key,
                targets=[("radarr", "http://radarr:7878", rk), ("sonarr", "http://sonarr:8989", sk)],
                apply=False,
                client=fc,
                timeout=5.0,
                backup_file=None,
            )
            self.assertEqual(de, [])
            self.assertEqual([a["status"] for a in da], ["planned", "planned"])
            self.assertEqual(fc.posts, [])
            self.assertFalse(bk_file.exists())

            # Apply saves non-secret 0600 backup, posts form data, verifies normalized readback, leaks zero secrets
            aa, ae, ab = bp.plan_and_apply_bazarr_links(
                base_url="http://127.0.0.1:6767",
                api_key=bk_key,
                targets=[("radarr", "http://radarr:7878", rk), ("sonarr", "http://sonarr:8989", sk)],
                apply=True,
                client=fc,
                timeout=5.0,
                backup_file=bk_file,
            )
            self.assertEqual(ae, [])
            self.assertEqual([a["status"] for a in aa], ["updated", "updated"])
            self.assertTrue(ab)
            self.assertEqual(stat.S_IMODE(bk_file.stat().st_mode), 0o600)
            bk_txt = bk_file.read_text(encoding="utf-8")
            for sec in (rk, sk, bk_key):
                self.assertNotIn(sec, bk_txt)
                self.assertNotIn(sec, json.dumps(aa))
            self.assertEqual(len(fc.posts), 1)

            # Second apply is idempotent (0 new POSTs)
            ia, ie, _ib = bp.plan_and_apply_bazarr_links(
                base_url="http://127.0.0.1:6767",
                api_key=bk_key,
                targets=[("radarr", "http://radarr:7878", rk), ("sonarr", "http://sonarr:8989", sk)],
                apply=True,
                client=fc,
                timeout=5.0,
                backup_file=bk_file,
            )
            self.assertEqual(ie, [])
            self.assertEqual([a["status"] for a in ia], ["exists", "exists"])
            self.assertEqual(len(fc.posts), 1)

            # Custom Radarr preserved, wrong major version skipped, readback mismatch fails closed
            fc_cust = _FakeBazarrClient(custom_radarr=True)
            ca, ce, _ = bp.plan_and_apply_bazarr_links(
                base_url="http://127.0.0.1:6767",
                api_key=bk_key,
                targets=[("radarr", "http://radarr:7878", rk), ("sonarr", "http://sonarr:8989", sk)],
                apply=True,
                client=fc_cust,
                timeout=5.0,
                backup_file=bk_file,
            )
            self.assertEqual(ce, [])
            self.assertEqual({a["target"]: a["status"] for a in ca}, {"Radarr": "skipped_customized", "Sonarr": "updated"})
            self.assertEqual(fc_cust.settings["radarr"]["ip"], "custom-radarr")

            fc_ver = _FakeBazarrClient(version="2.0.0")
            va, ve, _ = bp.plan_and_apply_bazarr_links(
                base_url="http://127.0.0.1:6767", api_key=bk_key, targets=[("radarr", "http://radarr:7878", rk)],
                apply=True, client=fc_ver, timeout=5.0, backup_file=bk_file,
            )
            self.assertEqual(ve, [])
            self.assertEqual(va[0]["status"], "skipped_unsupported_version")
            self.assertEqual(fc_ver.posts, [])

            fc_bad = _FakeBazarrClient(bad_readback=True)
            ba_res, be_res, _ = bp.plan_and_apply_bazarr_links(
                base_url="http://127.0.0.1:6767", api_key=bk_key, targets=[("radarr", "http://radarr:7878", rk)],
                apply=True, client=fc_bad, timeout=5.0, backup_file=bk_file,
            )
            self.assertTrue(be_res and any("readback mismatch" in e for e in be_res))
            self.assertEqual(ba_res[0]["status"], "error")

            # Symlinked backup path fails closed with 0 POSTs
            fc_sym = _FakeBazarrClient()
            sym_bk = Path(td) / "sym-bk.json"
            sym_target = Path(td) / "real.json"
            sym_target.write_text("{}", encoding="utf-8")
            os.symlink(sym_target, sym_bk)
            sa_res, se_res, _ = bp.plan_and_apply_bazarr_links(
                base_url="http://127.0.0.1:6767", api_key=bk_key, targets=[("radarr", "http://radarr:7878", rk)],
                apply=True, client=fc_sym, timeout=5.0, backup_file=sym_bk,
            )
            self.assertTrue(se_res)
            self.assertEqual(sa_res[0]["status"], "error")
            self.assertEqual(fc_sym.posts, [])

        # Plan hash binds both new Block C flags
        base_rep = {"configured_services": [], "discovered_key_names": [], "actions": [], "warnings": [], "errors": [], "next_steps": []}
        h0 = bootstrap_stack.compute_bootstrap_plan_sha256(base_rep)
        h_wl = bootstrap_stack.compute_bootstrap_plan_sha256(base_rep, sab_allow_internal_host=True)
        h_bz = bootstrap_stack.compute_bootstrap_plan_sha256(base_rep, bazarr_link=True)
        self.assertNotEqual(h0, h_wl)
        self.assertNotEqual(h0, h_bz)
        self.assertNotEqual(h_wl, h_bz)


if __name__ == "__main__":
    unittest.main()
