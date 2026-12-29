#!/usr/bin/env python3
"""Live E2E harness for bootstrap_stack.py and media-sync against real isolated containers.

Runs strictly against ephemeral loopback-bound test containers (never production!).
Reads/generates disposable API keys strictly in memory and asserts zero secret echo
across every subprocess stdout/stderr and JSON output.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from toolkit.sync_access import run_access_sync_task  # noqa: E402
from toolkit.sync_clients import ArrApiClient, DownloaderClient, JellyfinApiClient  # noqa: E402
from toolkit.sync_tasks import run_sab_tuning_apply_task, run_unfound_movies_task  # noqa: E402


def _http_req(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: object = None,
    timeout: float = 8.0,
) -> tuple[int, str]:
    req_headers = {"User-Agent": "bp-live-e2e/1.0"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        req_headers.setdefault("Content-Type", "application/json")
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


TRANSIENT_READY_CODES = frozenset({502, 503, 504})


def _wait_endpoint_ready(
    url: str,
    *,
    http_fn=None,
    attempts: int = 30,
    initial_delay: float = 1.0,
    max_delay: float = 5.0,
    max_total_sec: float = 90.0,
    sleep_fn=None,
    monotonic_fn=None,
) -> tuple[int, str]:
    """Poll an endpoint until HTTP 200 on transient errors only; fail fast on 4xx/500."""
    req_fn = http_fn or _http_req
    slp = sleep_fn or time.sleep
    mono = monotonic_fn or time.monotonic
    deadline = mono() + max(0.1, float(max_total_sec))
    delay = max(0.05, float(initial_delay))
    last_code = 0
    last_err = ""
    for attempt in range(max(1, int(attempts))):
        try:
            code, body = req_fn("GET", url, timeout=4.0)
            last_code = int(code)
            last_err = ""
            if last_code == 200:
                return last_code, body
            if last_code not in TRANSIENT_READY_CODES:
                raise RuntimeError(f"Endpoint returned non-transient HTTP {last_code}: {url}")
        except RuntimeError:
            raise
        except Exception as exc:
            last_code = 0
            last_err = type(exc).__name__
        if attempt + 1 >= attempts or mono() >= deadline:
            break
        remaining = max(0.0, deadline - mono())
        slp(min(delay, remaining))
        delay = min(max_delay, delay * 1.5)
    raise RuntimeError(
        f"Endpoint did not reach HTTP 200 within timeout: {url} (last={last_code}, err={last_err or 'none'})"
    )


def _wait_http_200(url: str, *, attempts: int = 30, delay: float = 2.0) -> None:
    _wait_endpoint_ready(url, attempts=attempts, initial_delay=delay, max_delay=max(delay, 5.0), max_total_sec=90.0)


def _read_xml_apikey(path: Path) -> str:
    root = ET.parse(path).getroot()
    node = root.find("ApiKey")
    if node is None or not (node.text or "").strip():
        raise RuntimeError(f"Missing ApiKey in {path.name}")
    return node.text.strip()


def _read_sab_apikey(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    m = re.search(r"^\s*api_key\s*=\s*([^\s]+)\s*$", text, re.MULTILINE)
    if not m:
        raise RuntimeError(f"Missing api_key in {path.name}")
    return m.group(1).strip()


def _provision_jellyfin_apikey(base_url: str, *, http_fn=None, sleep_fn=None, monotonic_fn=None) -> str:
    """Complete Jellyfin first-run wizard over loopback and create a disposable API key."""
    req_fn = http_fn or _http_req
    _wait_endpoint_ready(
        f"{base_url}/health",
        http_fn=req_fn,
        attempts=30,
        initial_delay=2.0,
        max_delay=5.0,
        max_total_sec=90.0,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
    )
    # Jellyfin 12 can return HTTP 200 from /health briefly before /Startup/Configuration
    # finishes initializing (transient HTTP 503). Poll it explicitly with bounded backoff.
    st, body = _wait_endpoint_ready(
        f"{base_url}/Startup/Configuration",
        http_fn=req_fn,
        attempts=20,
        initial_delay=1.0,
        max_delay=4.0,
        max_total_sec=60.0,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
    )
    jf_user = "e2e_admin"
    jf_pass = secrets.token_hex(16)
    auth_hdr = {
        "Authorization": 'MediaBrowser Client="bp-e2e", Device="ci-vm", DeviceId="ci-e2e-1", Version="1.0"',
        "X-Emby-Authorization": 'MediaBrowser Client="bp-e2e", Device="ci-vm", DeviceId="ci-e2e-1", Version="1.0"',
    }

    st, _ = req_fn(
        "POST",
        f"{base_url}/Startup/Configuration",
        payload={"UICulture": "en-US", "MetadataCountryCode": "US", "PreferredMetadataLanguage": "en"},
    )
    if st not in (200, 204):
        raise RuntimeError(f"Jellyfin POST /Startup/Configuration -> HTTP {st}")

    # Trigger /Startup/User init if required by Jellyfin version
    req_fn("GET", f"{base_url}/Startup/User")
    st, _ = req_fn("POST", f"{base_url}/Startup/User", payload={"Name": jf_user, "Password": jf_pass})
    if st not in (200, 204):
        raise RuntimeError(f"Jellyfin POST /Startup/User -> HTTP {st}")

    st, _ = req_fn(
        "POST",
        f"{base_url}/Startup/RemoteAccess",
        payload={"EnableRemoteAccess": False, "EnableAutomaticPortMapping": False},
    )
    if st not in (200, 204):
        raise RuntimeError(f"Jellyfin POST /Startup/RemoteAccess -> HTTP {st}")

    st, _ = req_fn("POST", f"{base_url}/Startup/Complete")
    if st not in (200, 204):
        raise RuntimeError(f"Jellyfin POST /Startup/Complete -> HTTP {st}")

    st, auth_body = req_fn(
        "POST",
        f"{base_url}/Users/AuthenticateByName",
        headers=auth_hdr,
        payload={"Username": jf_user, "Pw": jf_pass},
    )
    if st != 200:
        raise RuntimeError(f"Jellyfin authenticate -> HTTP {st}")
    token = json.loads(auth_body).get("AccessToken", "")
    if not token:
        raise RuntimeError("Jellyfin authenticate returned empty token")

    token_hdr = {
        "Authorization": f'MediaBrowser Client="bp-e2e", Device="ci-vm", DeviceId="ci-e2e-1", Version="1.0", Token="{token}"',
        "X-Emby-Token": token,
    }
    st, _ = req_fn(
        "POST",
        f"{base_url}/Auth/Keys?app=blueprint-e2e",
        headers=token_hdr,
    )
    if st not in (200, 204):
        raise RuntimeError(f"Jellyfin POST /Auth/Keys -> HTTP {st}")

    st, keys_body = req_fn(
        "GET",
        f"{base_url}/Auth/Keys",
        headers=token_hdr,
    )
    if st != 200:
        raise RuntimeError(f"Jellyfin GET /Auth/Keys -> HTTP {st}")
    items = json.loads(keys_body).get("Items") or []
    for item in items:
        if item.get("AppName") == "blueprint-e2e" and item.get("AccessToken"):
            return str(item["AccessToken"])
    raise RuntimeError("Jellyfin disposable API key not found after creation")


def _assert_no_secrets(text: str, secrets_list: list[str], label: str) -> None:
    for secret in secrets_list:
        if secret and secret in text:
            raise AssertionError(f"SECRET LEAK detected in {label}!")


def _arr_get(base_url: str, api_key: str, path: str) -> object:
    st, body = _http_req("GET", f"{base_url}{path}", headers={"X-Api-Key": api_key})
    if st != 200:
        raise RuntimeError(f"GET {base_url}{path} -> HTTP {st}")
    return json.loads(body)


def _snapshot_arr_state(base_url: str, api_key: str) -> dict[str, object]:
    roots = sorted(r.get("path", "") for r in _arr_get(base_url, api_key, "/api/v3/rootfolder"))  # type: ignore[union-attr]
    tags = sorted(t.get("label", "") for t in _arr_get(base_url, api_key, "/api/v3/tag"))  # type: ignore[union-attr]
    clients = sorted(
        (c.get("name", ""), c.get("implementation", ""))
        for c in _arr_get(base_url, api_key, "/api/v3/downloadclient")  # type: ignore[union-attr]
    )
    notifs = sorted(
        (n.get("name", ""), n.get("implementation", ""))
        for n in _arr_get(base_url, api_key, "/api/v3/notification")  # type: ignore[union-attr]
    )
    indexers = _arr_get(base_url, api_key, "/api/v3/indexer")
    return {"roots": roots, "tags": tags, "clients": clients, "notifs": notifs, "indexers": indexers}


def main() -> int:
    e2e_root = Path(os.environ["E2E_ROOT"])
    cfg_dir = e2e_root / "config"
    data_dir = e2e_root / "data"
    media_dir = e2e_root / "media"

    # Wait for loopback endpoints strictly before touching APIs
    _wait_http_200("http://127.0.0.1:8096/health", attempts=30, delay=3.0)
    _wait_http_200("http://127.0.0.1:7878/ping")
    _wait_http_200("http://127.0.0.1:8989/ping")
    _wait_http_200("http://127.0.0.1:9696/ping")
    _wait_http_200("http://127.0.0.1:8080/api?mode=version")

    # Gather disposable local keys strictly in memory (never print!)
    radarr_key = _read_xml_apikey(cfg_dir / "radarr" / "config.xml")
    sonarr_key = _read_xml_apikey(cfg_dir / "sonarr" / "config.xml")
    prowlarr_key = _read_xml_apikey(cfg_dir / "prowlarr" / "config.xml")
    sab_key = _read_sab_apikey(cfg_dir / "sabnzbd" / "sabnzbd.ini")
    jf_key = _provision_jellyfin_apikey("http://127.0.0.1:8096")
    all_secrets = [radarr_key, sonarr_key, prowlarr_key, sab_key, jf_key]
    print("DISPOSABLE_KEYS_READY (5 services, values withheld)")

    # Do NOT pre-seed SABnzbd host_whitelist or categories: bootstrap_stack.py --preset conservative
    # must configure SABnzbd prerequisites BEFORE dependent Radarr/Sonarr download-client POSTs
    # so a truly fresh stack succeeds on the VERY FIRST apply!
    sab_init_misc = json.loads(
        _http_req("GET", f"http://127.0.0.1:8080/api?mode=get_config&section=misc&output=json&apikey={sab_key}")[1]
    )["config"]["misc"]
    init_wl = [str(x).lower() for x in sab_init_misc.get("host_whitelist", [])]
    assert "sabnzbd" not in init_wl, f"Expected fresh SABnzbd host_whitelist without 'sabnzbd', got {init_wl}"
    print("SABNZBD_CONFIRMED_FRESH (no 'sabnzbd' in host_whitelist yet)")

    # Write temporary env file strictly inside runner temp dir (mode 0600)
    with tempfile.TemporaryDirectory() as td:
        env_path = Path(td) / "live.env"
        fd = os.open(str(env_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(
                "\n".join(
                    [
                        "RADARR_URL=http://radarr:7878",
                        f"RADARR_API_KEY={radarr_key}",
                        "SONARR_URL=http://sonarr:8989",
                        f"SONARR_API_KEY={sonarr_key}",
                        "SABNZBD_URL=http://sabnzbd:8080",
                        f"SABNZBD_API_KEY={sab_key}",
                        "JELLYFIN_URL=http://jellyfin:8096",
                        f"JELLYFIN_API_KEY={jf_key}",
                    ]
                )
                + "\n"
            )

        # ---- PART A: Fresh stack bootstrap_stack.py + conservative/de preset dry-run, FIRST apply, idempotency ----
        fresh_bk = Path(td) / "fresh-presets-backup.json"
        dry_cp = subprocess.run(
            [
                "python3", str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                "--env-file", str(env_path), "--loopback", "--dry-run",
                "--preset", "conservative", "--preset-lang", "de",
                "--preset-backup-file", str(fresh_bk),
            ],
            text=True, capture_output=True, check=True,
        )
        _assert_no_secrets(dry_cp.stdout + dry_cp.stderr, all_secrets, "bootstrap fresh preset dry-run")
        dry_json = json.loads(dry_cp.stdout)
        assert dry_json["ok"] and dry_json["dry_run"] and not dry_json["preset_backup_saved"], dry_json
        assert not fresh_bk.exists(), "Dry-run must NOT write preset backup!"
        planned = [a for a in dry_json["actions"] if a["status"] == "planned"]
        assert len(planned) >= 18, f"Expected links + conservative/de presets planned, got {len(planned)}: {dry_json}"

        # Confirm dry-run mutated NOTHING on live fresh services
        assert _snapshot_arr_state("http://127.0.0.1:7878", radarr_key)["roots"] == []
        assert _snapshot_arr_state("http://127.0.0.1:8989", sonarr_key)["roots"] == []
        assert json.loads(_http_req("GET", "http://127.0.0.1:7878/api/v3/config/naming", headers={"X-Api-Key": radarr_key})[1])["renameMovies"] is False
        sab_chk_misc = json.loads(_http_req("GET", f"http://127.0.0.1:8080/api?mode=get_config&section=misc&output=json&apikey={sab_key}")[1])["config"]["misc"]
        assert "sabnzbd" not in [str(x).lower() for x in sab_chk_misc.get("host_whitelist", [])]
        print("BOOTSTRAP_DRY_RUN_OK (fresh links + presets planned, 0 mutated, 0 backup)")

        # FIRST apply MUST succeed for BOTH Radarr and Sonarr SABnzbd download clients without any pre-seeding!
        app1_cp = subprocess.run(
            [
                "python3", str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                "--env-file", str(env_path), "--loopback", "--apply", "--yes",
                "--preset", "conservative", "--preset-lang", "de",
                "--preset-backup-file", str(fresh_bk),
            ],
            text=True, capture_output=True, check=False,
        )
        _assert_no_secrets(app1_cp.stdout + app1_cp.stderr, all_secrets, "bootstrap fresh preset apply #1")
        assert app1_cp.returncode == 0, f"First fresh apply failed: {app1_cp.stdout} {app1_cp.stderr}"
        app1_json = json.loads(app1_cp.stdout)
        assert app1_json["ok"] and not app1_json["dry_run"] and app1_json["preset_backup_saved"], app1_json
        assert fresh_bk.is_file() and (os.stat(fresh_bk).st_mode & 0o777) == 0o600
        _assert_no_secrets(fresh_bk.read_text(encoding="utf-8"), all_secrets, "fresh preset backup")
        created_links = [a for a in app1_json["actions"] if a["kind"] != "preset" and a["status"] == "created"]
        assert len(created_links) == 12, f"Expected 12 created link actions on FIRST apply, got {len(created_links)}: {app1_json}"
        assert {a["service"] for a in app1_json["actions"] if a["kind"] == "download_client" and a["status"] == "created"} == {"radarr", "sonarr"}, app1_json

        r_state1 = _snapshot_arr_state("http://127.0.0.1:7878", radarr_key)
        s_state1 = _snapshot_arr_state("http://127.0.0.1:8989", sonarr_key)
        assert r_state1["roots"] == ["/data/media/movies"], r_state1
        assert s_state1["roots"] == ["/data/media/tv"], s_state1
        assert r_state1["tags"] == ["favorite", "keep", "protected"], r_state1
        assert s_state1["tags"] == ["favorite", "keep", "protected"], s_state1
        assert ("SABnzbd", "Sabnzbd") in r_state1["clients"], r_state1
        assert ("SABnzbd", "Sabnzbd") in s_state1["clients"], s_state1
        assert ("Jellyfin", "MediaBrowser") in r_state1["notifs"], r_state1
        assert ("Jellyfin", "MediaBrowser") in s_state1["notifs"], s_state1
        assert r_state1["indexers"] == [] and s_state1["indexers"] == [], "External indexers must remain empty!"
        print("BOOTSTRAP_APPLY_1_OK (FRESH stack: SAB presets -> both download clients created on FIRST apply; 0600 backup; 0 indexers)")

        # Second run MUST be fully idempotent (0 created, 0 updated, 0 planned)
        app2_cp = subprocess.run(
            [
                "python3", str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                "--env-file", str(env_path), "--loopback", "--apply", "--yes",
                "--preset", "conservative", "--preset-lang", "de",
                "--preset-backup-file", str(fresh_bk),
            ],
            text=True, capture_output=True, check=True,
        )
        _assert_no_secrets(app2_cp.stdout + app2_cp.stderr, all_secrets, "bootstrap apply #2")
        app2_json = json.loads(app2_cp.stdout)
        assert app2_json["ok"]
        # On a fresh Jellyfin instance with 0 libraries created yet, read-only library_monitor
        # inspection reports manual_step_required for missing movies/tvshows libraries; all
        # wired links and presets must be strictly idempotent ("exists").
        non_jf_statuses = {a["status"] for a in app2_json["actions"] if a["kind"] != "library_monitor"}
        jf_manual = {a["target"] for a in app2_json["actions"] if a["kind"] == "library_monitor" and a["status"] == "manual_step_required"}
        assert non_jf_statuses == {"exists"}, f"Expected idempotent exists-only statuses, got {app2_json['actions']}"
        assert jf_manual == {"movies", "tvshows"}, f"Expected missing-library manual steps for movies/tvshows, got {app2_json['actions']}"
        assert _snapshot_arr_state("http://127.0.0.1:7878", radarr_key) == r_state1
        assert _snapshot_arr_state("http://127.0.0.1:8989", sonarr_key) == s_state1
        print("BOOTSTRAP_IDEMPOTENCY_OK (0 changes on 2nd apply)")

        # ---- PART A1.5: Web Control Panel (#4) bootstrap preview -> confirmed apply -> idempotent re-check (Prowlarr -> Radarr/Sonarr, 0 indexers!) ----
        import http.client
        import threading
        import web_panel as wp_mod
        from toolkit import installer_core as ic_mod

        wp_dir = Path(td) / "web_panel_iso"
        wp_dir.mkdir()
        wp_env = wp_dir / ".env"
        wp_state = wp_dir / "installer-state.json"
        wp_env_text = f"CONFIG_DIR={cfg_dir}\nMOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false\n"
        fd_wp = os.open(str(wp_env), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd_wp, "w", encoding="utf-8") as fh:
            fh.write(wp_env_text)
        wp_env_orig = wp_env.read_bytes()
        wp_cfg = ic_mod.default_config(ic_mod.load_schema())
        wp_cfg["base"].update({
            "config_dir": str(cfg_dir),
            "data_root": str(data_dir),
            "media_dir": str(media_dir),
            "transcode_dir": str(e2e_root / "transcode"),
            "backup_dir": str(e2e_root / "backups"),
            "mount_guard_require_separate_device": False,
        })
        wp_cfg["profiles"] = ["media-management", "usenet"]
        wp_state.write_text(json.dumps(wp_cfg), encoding="utf-8")
        os.chmod(wp_state, 0o600)

        wp_tok = secrets.token_urlsafe(24)
        all_secrets_wp = [*all_secrets, wp_tok]
        wp_pstate = wp_mod.PanelState(
            auth_token=wp_tok,
            repo_root=REPO_ROOT,
            static_dir=REPO_ROOT / "scripts" / "web_panel_static",
            env_status_path=wp_env,
            state_output_path=wp_state,
            authorized_data_root=e2e_root,
            enable_apply=True,
        )
        wp_srv = wp_mod.create_server("127.0.0.1", 0, wp_pstate)
        wp_port = int(wp_srv.server_address[1])
        wp_thr = threading.Thread(target=wp_srv.serve_forever, daemon=True)
        wp_thr.start()

        def _wp_req(method: str, path: str, body: object, hdrs: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
            c = http.client.HTTPConnection("127.0.0.1", wp_port, timeout=30)
            h = {"Host": f"127.0.0.1:{wp_port}", "Content-Type": "application/json", "Origin": f"http://127.0.0.1:{wp_port}", "Sec-Fetch-Site": "same-origin"}
            if hdrs:
                h.update(hdrs)
            raw_b = json.dumps(body).encode("utf-8")
            h["Content-Length"] = str(len(raw_b))
            c.request(method, path, body=raw_b, headers=h)
            r = c.getresponse()
            txt = r.read().decode("utf-8", errors="replace")
            rh = {k.lower(): v for k, v in r.getheaders()}
            c.close()
            return r.status, rh, txt

        try:
            st_l, rh_l, raw_l = _wp_req("POST", "/api/auth/login", {"token": wp_tok})
            assert st_l == 200, (st_l, raw_l)
            _assert_no_secrets(raw_l, all_secrets_wp, "web-panel login")
            wp_auth = {"Cookie": rh_l["set-cookie"].split(";", 1)[0], "X-CSRF-Token": json.loads(raw_l)["csrf_token"]}

            st_bp1, _, raw_bp1 = _wp_req("POST", "/api/bootstrap/preview", {"config": wp_cfg, "discover_keys": True, "lang": "en"}, wp_auth)
            _assert_no_secrets(raw_bp1, all_secrets_wp, "web-panel bootstrap preview #1")
            assert st_bp1 == 200, raw_bp1
            bp1 = json.loads(raw_bp1)
            assert bp1["ok"] and bp1["dry_run"] and bp1["indexers_configured"] == 0 and not bp1["env_modified"], bp1
            assert bp1["summary"]["planned"] == 2, f"Expected 2 planned Prowlarr links in Web preview, got {bp1}"
            st_apps_pre, body_apps_pre = _http_req("GET", "http://127.0.0.1:9696/api/v1/applications", headers={"X-Api-Key": prowlarr_key})
            assert st_apps_pre == 200 and json.loads(body_apps_pre) == [], "Web preview must NOT mutate Prowlarr!"

            st_ba1, _, raw_ba1 = _wp_req("POST", "/api/bootstrap/apply", {"config": wp_cfg, "discover_keys": True, "nonce": bp1["nonce"], "plan_sha256": bp1["plan_sha256"], "confirm_bootstrap": True, "lang": "en"}, wp_auth)
            _assert_no_secrets(raw_ba1, all_secrets_wp, "web-panel bootstrap apply #1")
            assert st_ba1 == 200, raw_ba1
            ba1 = json.loads(raw_ba1)
            assert ba1["ok"] and ba1["applied"] and not ba1["env_modified"] and ba1["summary"]["created"] == 2, ba1
            assert wp_env.read_bytes() == wp_env_orig, "Web bootstrap apply must NOT modify .env!"

            # Re-preview & re-apply MUST be fully idempotent with 0 extra changes and 0 indexers
            st_bp2, _, raw_bp2 = _wp_req("POST", "/api/bootstrap/preview", {"config": wp_cfg, "discover_keys": True, "lang": "en"}, wp_auth)
            _assert_no_secrets(raw_bp2, all_secrets_wp, "web-panel bootstrap preview #2")
            assert st_bp2 == 200, raw_bp2
            bp2 = json.loads(raw_bp2)
            assert bp2["summary"]["planned"] == 0 and bp2["summary"]["exists"] >= 14, bp2

            st_ba2, _, raw_ba2 = _wp_req("POST", "/api/bootstrap/apply", {"config": wp_cfg, "discover_keys": True, "nonce": bp2["nonce"], "plan_sha256": bp2["plan_sha256"], "confirm_bootstrap": True, "lang": "en"}, wp_auth)
            _assert_no_secrets(raw_ba2, all_secrets_wp, "web-panel bootstrap apply #2")
            assert st_ba2 == 200, raw_ba2
            ba2 = json.loads(raw_ba2)
            assert ba2["ok"] and ba2["summary"]["created"] == 0 and ba2["summary"]["planned"] == 0, ba2
            assert wp_env.read_bytes() == wp_env_orig, "2nd web bootstrap apply must NOT modify .env!"
            print("WEB_PANEL_BOOTSTRAP_E2E_OK (preview 2 planned -> apply 2 created -> re-preview/apply 0 changes, .env untouched, 0 secrets)")

            # ---- PART A1.6: Web Panel confirms conservative/de preset state & preserves custom field ----
            preset_bk = wp_dir / "bootstrap-presets-backup.json"
            assert not preset_bk.exists()
            st_prp1, _, raw_prp1 = _wp_req(
                "POST",
                "/api/bootstrap/preview",
                {"config": wp_cfg, "discover_keys": True, "preset_profile": "conservative", "preset_lang": "de", "lang": "de"},
                wp_auth,
            )
            _assert_no_secrets(raw_prp1, all_secrets_wp, "web-panel preset preview #1")
            assert st_prp1 == 200, raw_prp1
            prp1 = json.loads(raw_prp1)
            assert prp1["ok"] and prp1["dry_run"] and not prp1["preset_backup_saved"], prp1
            assert prp1["summary"]["planned"] == 0 and prp1["summary"]["error"] == 0, prp1
            assert not preset_bk.exists(), "Preset preview must NOT write backup file!"
            assert wp_env.read_bytes() == wp_env_orig, "Preset preview must NOT modify .env!"

            # Verify real upstream state on pinned Radarr 7.x, Sonarr 4.x, SABnzbd 5.x
            r_nm = json.loads(_http_req("GET", "http://127.0.0.1:7878/api/v3/config/naming", headers={"X-Api-Key": radarr_key})[1])
            r_mm = json.loads(_http_req("GET", "http://127.0.0.1:7878/api/v3/config/mediamanagement", headers={"X-Api-Key": radarr_key})[1])
            s_nm = json.loads(_http_req("GET", "http://127.0.0.1:8989/api/v3/config/naming", headers={"X-Api-Key": sonarr_key})[1])
            s_ui = json.loads(_http_req("GET", "http://127.0.0.1:8989/api/v3/config/ui", headers={"X-Api-Key": sonarr_key})[1])
            sab_misc = json.loads(_http_req("GET", f"http://127.0.0.1:8080/api?mode=get_config&section=misc&output=json&apikey={sab_key}")[1])["config"]["misc"]
            sab_srv = json.loads(_http_req("GET", f"http://127.0.0.1:8080/api?mode=get_config&section=servers&output=json&apikey={sab_key}")[1])["config"].get("servers", [])
            sab_misc_safe = {
                k: sab_misc.get(k)
                for k in ("download_dir", "complete_dir", "auto_browser", "check_new_rel", "language", "host_whitelist")
            }
            assert r_nm["renameMovies"] is True and r_nm["standardMovieFormat"] == "{Movie CleanTitle} ({Release Year}) [{Quality Full}]", r_nm
            assert r_mm["downloadPropersAndRepacks"] == "doNotPrefer" and r_mm["minimumFreeSpaceWhenImporting"] == 2048 and r_mm["importExtraFiles"] is True, r_mm
            assert s_nm["renameEpisodes"] is True and s_nm["seasonFolderFormat"] == "Season {season:00}", s_nm
            assert s_ui["timeFormat"] == "HH:mm" and s_ui["firstDayOfWeek"] == 1, s_ui
            assert sab_misc_safe["download_dir"] == "/data/usenet/incomplete" and sab_misc_safe["complete_dir"] == "/data/usenet/complete", sab_misc_safe
            assert sab_misc_safe["auto_browser"] in (0, False, "0") and sab_misc_safe["check_new_rel"] in (0, False, "0") and sab_misc_safe["language"] == "de", sab_misc_safe
            assert "sabnzbd" in sab_misc_safe["host_whitelist"] and "*" not in sab_misc_safe["host_whitelist"], sab_misc_safe
            assert sab_srv == [], f"SABnzbd servers must stay empty, got count={len(sab_srv)}"

            # Live customization preservation: bump Radarr minimumFreeSpaceWhenImporting -> 4096, preset MUST preserve it
            r_mm_custom = dict(r_mm)
            r_mm_custom["minimumFreeSpaceWhenImporting"] = 4096
            st_cust, _ = _http_req(
                "PUT",
                f"http://127.0.0.1:7878/api/v3/config/mediamanagement/{r_mm_custom['id']}",
                headers={"X-Api-Key": radarr_key},
                payload=r_mm_custom,
            )
            assert st_cust in (200, 202), st_cust
            st_prp3, _, raw_prp3 = _wp_req(
                "POST",
                "/api/bootstrap/preview",
                {"config": wp_cfg, "discover_keys": True, "preset_profile": "conservative", "preset_lang": "de", "lang": "de"},
                wp_auth,
            )
            assert st_prp3 == 200, raw_prp3
            prp3 = json.loads(raw_prp3)
            r_mm_act = next(a for a in prp3["actions"] if a["service"] == "radarr" and a["kind"] == "preset" and a["target"] == "mediamanagement")
            assert r_mm_act["status"] == "skipped_customized", r_mm_act
            print("WEB_PANEL_PRESETS_LIVE_E2E_OK (0 planned idempotent + custom preserved, 0 servers/indexers)")
        finally:
            wp_srv.shutdown()
            wp_srv.server_close()
            wp_thr.join(timeout=5)

        # ---- PART A2: bootstrap_stack.py v2 CLI interop & idempotency (Prowlarr -> Radarr/Sonarr, 0 indexers!) ----
        empty_env = Path(td) / "empty.env"
        empty_env.write_text("", encoding="utf-8")
        p_dry_cp = subprocess.run(
            [
                "python3", str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                "--env-file", str(empty_env),
                "--config-dir", str(cfg_dir),
                "--discover-keys",
                "--profiles", "media-management,usenet",
                "--loopback", "--dry-run",
            ],
            text=True, capture_output=True, check=True,
        )
        _assert_no_secrets(p_dry_cp.stdout + p_dry_cp.stderr, all_secrets, "bootstrap v2 discover dry-run")
        p_dry = json.loads(p_dry_cp.stdout)
        assert p_dry["ok"] and p_dry["dry_run"], p_dry
        assert set(p_dry["discovered_key_names"]) >= {"RADARR_API_KEY", "SONARR_API_KEY", "PROWLARR_API_KEY", "SABNZBD_API_KEY"}, p_dry
        p_dry_statuses = {a["status"] for a in p_dry["actions"] if a["service"] == "prowlarr"}
        assert p_dry_statuses == {"exists"}, f"Expected Prowlarr links already created by Web Panel, got {p_dry}"

        p_app1_cp = subprocess.run(
            [
                "python3", str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                "--env-file", str(empty_env),
                "--config-dir", str(cfg_dir),
                "--discover-keys",
                "--profiles", "media-management,usenet",
                "--loopback", "--apply", "--yes",
            ],
            text=True, capture_output=True, check=False,
        )
        _assert_no_secrets(p_app1_cp.stdout + p_app1_cp.stderr, all_secrets, "bootstrap v2 prowlarr apply #1")
        assert p_app1_cp.returncode == 0, f"Prowlarr bootstrap failed: {p_app1_cp.stdout} {p_app1_cp.stderr}"
        p_app1 = json.loads(p_app1_cp.stdout)
        p_statuses_1 = {a["status"] for a in p_app1["actions"] if a["service"] == "prowlarr"}
        assert p_statuses_1 == {"exists"}, p_app1
        st_idx, body_idx = _http_req("GET", "http://127.0.0.1:9696/api/v1/indexer", headers={"X-Api-Key": prowlarr_key})
        assert st_idx == 200 and json.loads(body_idx) == [], f"Expected 0 Prowlarr indexers, got HTTP {st_idx}"

        p_app2_cp = subprocess.run(
            [
                "python3", str(REPO_ROOT / "scripts" / "bootstrap_stack.py"),
                "--env-file", str(empty_env),
                "--config-dir", str(cfg_dir),
                "--discover-keys",
                "--profiles", "media-management,usenet",
                "--loopback", "--apply", "--yes",
            ],
            text=True, capture_output=True, check=True,
        )
        _assert_no_secrets(p_app2_cp.stdout + p_app2_cp.stderr, all_secrets, "bootstrap v2 prowlarr apply #2")
        p_app2 = json.loads(p_app2_cp.stdout)
        p_statuses = {a["status"] for a in p_app2["actions"] if a["service"] == "prowlarr"}
        assert p_statuses == {"exists"}, p_app2
        print("BOOTSTRAP_V2_PROWLARR_LIVE_OK (discover-keys, 2 apps linked, 0 indexers, idempotent)")

        # ---- PART B: media-sync live API read, negative cases & live SAB speedlimit mutation ----
        base_ms_env = {
            **os.environ,
            "DATA_ROOT": str(data_dir),
            "MEDIA_DIR": str(media_dir),
            "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false",
            "MEDIA_SYNC_STATE_FILE": str(Path(td) / "ms_state.json"),
            "MEDIA_SYNC_HEARTBEAT_FILE": str(Path(td) / "ms_hb"),
            "JELLYFIN_URL": "http://127.0.0.1:8096",
            "JELLYFIN_API_KEY": jf_key,
            "RADARR_URL": "http://127.0.0.1:7878",
            "RADARR_API_KEY": radarr_key,
            "SONARR_URL": "http://127.0.0.1:8989",
            "SONARR_API_KEY": sonarr_key,
            "SABNZBD_URL": "http://127.0.0.1:8080",
            "SABNZBD_API_KEY": sab_key,
            "MEDIA_SYNC_DRY_RUN": "true",
            "MEDIA_SYNC_RETENTION_DELETE_ENABLED": "false",
            "MEDIA_SYNC_ENABLE_AUTO_IMPORT": "true",
            "MEDIA_SYNC_ENABLE_QUEUE_HEALING": "true",
            "MEDIA_SYNC_ENABLE_BACKLOG_SEARCH": "true",
            "MEDIA_SYNC_ENABLE_FAVORITE_SYNC": "true",
            "MEDIA_SYNC_ENABLE_DELETION_SYNC": "true",
        }
        lock_file = str(Path(td) / "ms.lock")

        # 1. Positive live read cycle against all 4 real containers
        ms_ok = subprocess.run(
            ["python3", str(REPO_ROOT / "scripts" / "media_sync.py"), "--once", "--dry-run", "--lock-file", lock_file],
            env=base_ms_env, text=True, capture_output=True, check=True,
        )
        _assert_no_secrets(ms_ok.stdout + ms_ok.stderr, all_secrets, "media-sync live read")
        ms_json = json.loads(ms_ok.stdout)
        assert ms_json["mount_ok"] is True and ms_json["dry_run"] is True, ms_json
        assert ms_json["errors"] == [], f"Unexpected live read errors: {ms_json['errors']}"
        assert set(ms_json["configured_services"]) == {"jellyfin", "radarr", "sonarr", "sabnzbd"}
        assert not Path(base_ms_env["MEDIA_SYNC_HEARTBEAT_FILE"]).exists(), (
            "--once --dry-run must be strictly read-only and not write heartbeat"
        )
        assert not Path(lock_file).exists(), (
            "--once --dry-run must not create or acquire the daemon lock file"
        )
        print("MEDIA_SYNC_LIVE_READ_OK (4 live APIs, 0 errors, strictly read-only)")

        # 2. Negative case: wrong Radarr API key -> isolated error, zero crash, zero secret echo
        bad_key = "wrong-disposable-radarr-key-xyz"
        bad_env = {**base_ms_env, "RADARR_API_KEY": bad_key}
        ms_bad = subprocess.run(
            ["python3", str(REPO_ROOT / "scripts" / "media_sync.py"), "--once", "--dry-run", "--lock-file", lock_file],
            env=bad_env, text=True, capture_output=True, check=True,
        )
        _assert_no_secrets(ms_bad.stdout + ms_bad.stderr, [*all_secrets, bad_key], "media-sync bad key")
        bad_json = json.loads(ms_bad.stdout)
        assert any("radarr" in e for e in bad_json["errors"]), bad_json["errors"]
        assert not any("jellyfin" in e or "sonarr" in e or "sabnzbd" in e for e in bad_json["errors"]), bad_json["errors"]
        print("MEDIA_SYNC_AUTH_ISOLATION_OK (radarr error isolated, 0 secret echo)")

        # 3. Negative case: missing mount canary -> fail-closed
        missing_env = {**base_ms_env, "MEDIA_DIR": str(Path(td) / "no_mount")}
        ms_miss = subprocess.run(
            ["python3", str(REPO_ROOT / "scripts" / "media_sync.py"), "--once", "--dry-run", "--lock-file", lock_file],
            env=missing_env, text=True, capture_output=True, check=True,
        )
        miss_json = json.loads(ms_miss.stdout)
        assert miss_json["mount_ok"] is False
        assert miss_json["retention"]["blocked"] is True
        assert miss_json["tasks"]["mount_guard"]["blocked"] is True
        assert "auto_import_radarr" not in miss_json["tasks"]
        assert "deletion_sync" not in miss_json["tasks"]
        print("MEDIA_SYNC_MISSING_MOUNT_OK (fail-closed across retention + skipped Section 7 tasks)")

        # 4. Live SABnzbd mutation via DownloaderClient + dry-run guard + restore
        # Note: mode=config&name=speedlimit updates the runtime speedlimit visible in mode=queue
        sab = DownloaderClient("http://127.0.0.1:8080", sab_key)
        orig_q = sab.queue()
        assert orig_q is not None
        orig_limit = str(orig_q.get("speedlimit_abs") or orig_q.get("speedlimit") or "")

        # Dry-run MUST NOT alter SABnzbd limit even with --apply + SAB_THROTTLE_ENABLED=true
        thr_dry = {**base_ms_env, "SAB_THROTTLE_ENABLED": "true", "MEDIA_SYNC_DRY_RUN": "true"}
        subprocess.run(
            ["python3", str(REPO_ROOT / "scripts" / "media_sync.py"), "--once", "--apply", "--lock-file", lock_file],
            env=thr_dry, text=True, capture_output=True, check=True,
        )
        after_dry_q = sab.queue()
        assert after_dry_q is not None
        after_dry_limit = str(after_dry_q.get("speedlimit_abs") or after_dry_q.get("speedlimit") or "")
        assert after_dry_limit == orig_limit, f"Dry-run changed SABnzbd speedlimit: {orig_limit!r} -> {after_dry_limit!r}"

        assert sab.set_speedlimit("15M") is True
        changed_q = sab.queue()
        assert changed_q is not None
        bw_val = str(changed_q.get("speedlimit_abs") or changed_q.get("speedlimit") or "")
        print(f"SABNZBD_RUNTIME_LIMIT: orig={orig_limit!r} after_15M={bw_val!r}")
        assert bw_val and bw_val != orig_limit, f"Expected SABnzbd runtime speedlimit change from {orig_limit!r}, got {bw_val!r}"
        assert sab.set_speedlimit("0") is True
        restored_q = sab.queue()
        assert restored_q is not None
        restored_val = str(restored_q.get("speedlimit_abs") or restored_q.get("speedlimit") or "")
        print(f"SABNZBD_RESTORED_LIMIT: {restored_val!r}")
        assert restored_val == orig_limit or restored_val in ("0", "", "0.0", "100"), f"Unexpected restored speedlimit: {restored_val!r}"
        print("SABNZBD_LIVE_MUTATION_AND_RESTORE_OK")

        # 5. Live Jellyfin 12 synthetic user policy update + atomic snapshot + rollback
        #    plus read-only Radarr unfound_movies and SABnzbd tuning preview.
        from toolkit.sync_access import build_access_rollback_plan  # noqa: PLC0415

        jf_client = JellyfinApiClient("http://127.0.0.1:8096", jf_key)
        sys_info = jf_client.system_info()
        assert isinstance(sys_info, dict) and sys_info.get("Id"), f"Missing Jellyfin /System/Info Id: {sys_info}"
        folders = jf_client.media_folders()
        assert isinstance(folders, list), f"Expected Jellyfin media_folders list, got {type(folders).__name__}"

        # Create a disposable non-admin synthetic user for live policy mutation + rollback test
        jf_auth_hdr = {"Authorization": f'MediaBrowser Token="{jf_key}"', "X-Emby-Token": jf_key}
        st_u, body_u = _http_req(
            "POST",
            "http://127.0.0.1:8096/Users/New",
            headers=jf_auth_hdr,
            payload={"Name": "e2e_viewer", "Password": secrets.token_hex(12)},
        )
        assert st_u == 200, f"Failed creating disposable Jellyfin user e2e_viewer: HTTP {st_u}"
        viewer_obj = json.loads(body_u)
        viewer_id = str(viewer_obj["Id"])
        orig_policy = dict(viewer_obj.get("Policy") or {})
        try:
            access_map_path = Path(td) / "live_access_map.json"
            snap_file = Path(td) / "live_access_snaps.json"
            access_map_path.write_text(
                json.dumps(
                    {
                        "users": [
                            {
                                "jellyfin_user": "e2e_viewer",
                                "allow_folders": [],
                                "enable_all_folders": False,
                                "is_administrator": False,
                                "allow_downloads": not bool(orig_policy.get("EnableContentDownloading", False)),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            snaps: list[dict] = []
            acc_prev = run_access_sync_task(
                jellyfin=jf_client,
                access_map_file=str(access_map_path),
                confirm_hash="",
                excluded_usernames=frozenset({"e2e_admin"}),
                max_changes=5,
                apply_actions=False,
                snapshots=snaps,
            )
            _assert_no_secrets(json.dumps(acc_prev), all_secrets, "access_sync live preview")
            assert acc_prev["ok"] and acc_prev["dry_run"] and acc_prev["plan_sha256"] and acc_prev["server_id"], acc_prev

            # Static map_sha256 MUST be rejected on live Jellyfin too
            acc_bad = run_access_sync_task(
                jellyfin=jf_client,
                access_map_file=str(access_map_path),
                confirm_hash=acc_prev["map_sha256"],
                excluded_usernames=frozenset({"e2e_admin"}),
                max_changes=5,
                apply_actions=True,
                snapshots=snaps,
            )
            assert acc_bad["blocked"] and acc_bad["reason"] == "confirm_hash_mismatch", acc_bad

            # Apply with confirmed concrete plan_sha256 + atomic snapshot persist
            def _persist_snaps(data: list[dict]) -> bool:
                snap_file.write_text(json.dumps(data), encoding="utf-8")
                return snap_file.is_file()

            acc_app = run_access_sync_task(
                jellyfin=jf_client,
                access_map_file=str(access_map_path),
                confirm_hash=acc_prev["plan_sha256"],
                excluded_usernames=frozenset({"e2e_admin"}),
                max_changes=5,
                apply_actions=True,
                snapshots=snaps,
                persist_snapshot_fn=_persist_snaps,
                now=time.time(),
            )
            assert acc_app["ok"] and len(acc_app["applied"]) == 1 and snap_file.is_file(), acc_app

            # Confirm live change persisted & 2nd run is idempotent
            updated_user = jf_client.user(viewer_id)
            assert isinstance(updated_user, dict)
            target_dl = not bool(orig_policy.get("EnableContentDownloading", False))
            assert bool((updated_user.get("Policy") or {}).get("EnableContentDownloading")) is target_dl
            acc_idem = run_access_sync_task(
                jellyfin=jf_client,
                access_map_file=str(access_map_path),
                confirm_hash=acc_prev["plan_sha256"],
                excluded_usernames=frozenset({"e2e_admin"}),
                max_changes=5,
                apply_actions=True,
            )
            assert acc_idem["proposals"] == [] and "e2e_viewer" in acc_idem["unchanged"], acc_idem

            # Roll back from saved snapshot & verify restored policy on live Jellyfin 12
            rb = build_access_rollback_plan(snaps[0])
            assert rb["ok"] and rb["dry_run"]
            assert jf_client.update_user_policy(viewer_id, rb["previous_policy"]) is True
            restored_user = jf_client.user(viewer_id)
            assert isinstance(restored_user, dict)
            assert bool((restored_user.get("Policy") or {}).get("EnableContentDownloading")) is bool(
                orig_policy.get("EnableContentDownloading", False)
            )
        finally:
            _http_req("DELETE", f"http://127.0.0.1:8096/Users/{viewer_id}", headers=jf_auth_hdr)

        radarr_client = ArrApiClient("http://127.0.0.1:7878", radarr_key, service="radarr")
        unf = run_unfound_movies_task(
            movies=radarr_client.library("/api/v3/movie"),
            alerted_ids=set(),
            grace_sec=7200.0,
            now=time.time(),
        )
        assert unf["dry_run"] is True and not unf["blocked"], unf

        # 6. Live Jellyfin 12 branding/CSS config apply + rollback & BoxSet dry-run preview
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import jellyfin_config as jc  # noqa: PLC0415
        from toolkit.sync_collections import run_collection_sync_task  # noqa: PLC0415

        orig_branding = jf_client.branding_configuration()
        assert isinstance(orig_branding, dict), f"Missing Jellyfin /Branding/Configuration: {orig_branding}"
        brand_snap = Path(td) / "jf_brand_snap.json"
        brand_prof = {"branding": {"LoginDisclaimer": "E2E Disposable Check", "SplashscreenEnabled": False}}
        b_prev = jc.plan_jellyfin_config(client=jf_client, profile=brand_prof, apply_actions=False)
        assert b_prev["ok"] and b_prev["plan_sha256"], b_prev
        b_app = jc.plan_jellyfin_config(
            client=jf_client, profile=brand_prof, snapshot_file=brand_snap, confirm_hash=b_prev["plan_sha256"], apply_actions=True
        )
        assert b_app["ok"] and brand_snap.is_file(), b_app
        assert jf_client.update_branding_configuration(orig_branding) is True

        col_pol = Path(td) / "live_cols.json"
        col_pol.write_text(json.dumps({"allow_names": [], "deny_names": [], "deny_ids": []}), encoding="utf-8")
        c_prev = run_collection_sync_task(
            jellyfin=jf_client, policy_file=str(col_pol), confirm_hash="", max_changes=5, apply_actions=False
        )
        assert c_prev["ok"] and c_prev["dry_run"], c_prev

        # 6b. Live Jellyfin 12 Scan Guard reversible RefreshLibrary trigger pause/restore
        from toolkit.scan_guard import default_scan_guard_state, evaluate_scan_guard  # noqa: PLC0415
        from toolkit.storage import StorageGuard as _SG_SCAN  # noqa: PLC0415
        sg_tasks_orig = jf_client.scheduled_tasks()
        assert isinstance(sg_tasks_orig, list), sg_tasks_orig
        sg_ref_orig = next((t for t in sg_tasks_orig if isinstance(t, dict) and t.get("Key") == "RefreshLibrary"), None)
        assert sg_ref_orig is not None and isinstance(sg_ref_orig.get("Triggers"), list), sg_tasks_orig
        sg_orig_triggers = list(sg_ref_orig["Triggers"])
        with tempfile.TemporaryDirectory() as sg_td:
            sg_data = Path(sg_td) / "data"
            sg_media = Path(sg_td) / "media"
            sg_data.mkdir()
            sg_media.mkdir()
            (sg_data / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (sg_media / ".mount_ok").write_text("ok\n", encoding="utf-8")
            sg_guard = _SG_SCAN(data_dir=str(sg_data), media_dir=str(sg_media), require_separate_device=False)
            sg_state = default_scan_guard_state()
            r_sg0 = evaluate_scan_guard(guard=sg_guard, state=sg_state, required_stable_cycles=2, pause_jellyfin_task=True, jellyfin=jf_client, apply_actions=True, now=1.0)
            assert r_sg0["status"] == "healthy" and not r_sg0["blocked"], r_sg0
            sg_media_bak = Path(sg_td) / "media_bak"
            sg_media.rename(sg_media_bak)
            r_sg1 = evaluate_scan_guard(guard=sg_guard, state=sg_state, required_stable_cycles=2, pause_jellyfin_task=True, jellyfin=jf_client, apply_actions=True, now=2.0)
            assert r_sg1["status"] == "outage" and r_sg1["jellyfin_refresh_paused"], r_sg1
            sg_ref_mid = next((t for t in (jf_client.scheduled_tasks() or []) if t.get("Key") == "RefreshLibrary"), {})
            assert sg_ref_mid.get("Triggers") == [], f"Expected empty RefreshLibrary triggers during outage, got {sg_ref_mid}"
            sg_media_bak.rename(sg_media)
            r_sg2 = evaluate_scan_guard(guard=sg_guard, state=sg_state, required_stable_cycles=2, pause_jellyfin_task=True, jellyfin=jf_client, apply_actions=True, now=3.0)
            assert r_sg2["status"] == "stabilizing" and r_sg2["blocked"], r_sg2
            r_sg3 = evaluate_scan_guard(guard=sg_guard, state=sg_state, required_stable_cycles=2, pause_jellyfin_task=True, jellyfin=jf_client, apply_actions=True, now=4.0)
            assert r_sg3["status"] == "healthy" and not r_sg3["jellyfin_refresh_paused"], r_sg3
            sg_ref_end = next((t for t in (jf_client.scheduled_tasks() or []) if t.get("Key") == "RefreshLibrary"), {})
            assert sg_ref_end.get("Triggers") == sg_orig_triggers, (sg_orig_triggers, sg_ref_end.get("Triggers"))
        print("JELLYFIN_LIVE_SCAN_GUARD_TRIGGER_ROUNDTRIP_OK")

        sab_misc = sab.get_misc_config()
        tun_prev = run_sab_tuning_apply_task(sab=sab, misc_cfg=sab_misc, backup_store={}, apply_actions=False)
        assert tun_prev["dry_run"] is True and not tun_prev["blocked"], tun_prev

        # Live SABnzbd tuning apply + rollback from backup_store
        sab_backup: dict[str, object] = {}
        tun_app = run_sab_tuning_apply_task(sab=sab, misc_cfg=sab_misc, backup_store=sab_backup, apply_actions=True)
        assert not tun_app["blocked"] and not tun_app["errors"], tun_app
        if tun_app["applied"]:
            for orig_k, orig_v in sab_backup.items():
                assert sab.set_misc_config(orig_k, str(orig_v)) is True, f"Failed restoring SABnzbd {orig_k}"
            print(f"SABNZBD_LIVE_TUNING_APPLY_AND_RESTORE_OK ({len(tun_app['applied'])} keys)")
        else:
            # Verify live misc_config write + exact restore using harmless boolean key
            orig_flag = str((sab_misc or {}).get("pause_on_pwrar", "0"))
            alt_flag = "1" if orig_flag in ("0", "", "False", "false") else "0"
            assert sab.set_misc_config("pause_on_pwrar", alt_flag) is True
            chk_misc = sab.get_misc_config() or {}
            assert str(chk_misc.get("pause_on_pwrar")) == alt_flag, chk_misc
            assert sab.set_misc_config("pause_on_pwrar", orig_flag) is True
            print("SABNZBD_LIVE_MISC_TOGGLE_AND_RESTORE_OK")

        # Live SABnzbd pause/resume cycle + restore
        assert sab.pause() is True
        assert bool((sab.queue() or {}).get("paused")) is True
        assert sab.resume() is True
        assert bool((sab.queue() or {}).get("paused")) is False
        from toolkit.sync_tasks import run_sab_queue_control_task  # noqa: PLC0415
        qc_dry = run_sab_queue_control_task(sab=sab, sab_queue=sab.queue(), apply_actions=False)
        assert qc_dry["ok"] and qc_dry["dry_run"], qc_dry
        print("SABNZBD_LIVE_PAUSE_RESUME_OK")

        # 7. Live Jellyfin 12 BoxSet removal proving underlying synthetic Movie & file remain intact
        synth_movie_file = media_dir / "movies" / "Synthetic Demo (2025)" / "Synthetic Demo (2025).mp4"
        if synth_movie_file.is_file():
            orig_movie_bytes = synth_movie_file.read_bytes()
            qs_vf = urllib.parse.urlencode(
                {"name": "Movies", "collectionType": "movies", "paths": "/data/media/movies", "refreshLibrary": "false"}
            )
            st_vf, _ = _http_req(
                "POST",
                f"http://127.0.0.1:8096/Library/VirtualFolders?{qs_vf}",
                headers=jf_auth_hdr,
                payload={"LibraryOptions": {"EnableRealtimeMonitor": True}},
            )
            assert st_vf in (200, 204), f"Failed creating Jellyfin Movies library: HTTP {st_vf}"
            st_vf_get, body_vf_get = _http_req("GET", "http://127.0.0.1:8096/Library/VirtualFolders", headers=jf_auth_hdr)
            assert st_vf_get == 200, f"GET /Library/VirtualFolders failed: HTTP {st_vf_get}"
            vf_list = json.loads(body_vf_get)
            mv_libs = [x for x in vf_list if isinstance(x, dict) and str(x.get("CollectionType") or "").lower() == "movies"]
            assert mv_libs and (mv_libs[0].get("LibraryOptions") or {}).get("EnableRealtimeMonitor") is True, mv_libs
            mv_lib_id = str(mv_libs[0].get("ItemId") or mv_libs[0].get("Id") or "")
            assert mv_lib_id, mv_libs[0]
            print("JELLYFIN_LIVE_REALTIME_MONITOR_ENABLED_OK")

            # Exercise real empty -> first-import indexing via sync_first_import_scan (NO manual POST /Library/Refresh!)
            assert jf_client.library_item_count(mv_lib_id, item_types="Movie") == 0, "Expected empty Movies library before first-import scan"
            from toolkit.sync_first_import_scan import default_first_import_scan_state, run_first_import_scan_task  # noqa: PLC0415

            class _SynthRadarrForFirstImport:
                configured = True

                def library(self, _path: str) -> list[dict[str, object]]:
                    return [
                        {
                            "id": 1,
                            "title": "Synthetic Demo",
                            "path": "/data/media/movies/Synthetic Demo (2025)",
                            "hasFile": True,
                            "movieFile": {
                                "path": "/data/media/movies/Synthetic Demo (2025)/Synthetic Demo (2025).mp4",
                                "size": len(orig_movie_bytes),
                            },
                        }
                    ]

            fis_state = default_first_import_scan_state()
            fis_dry = run_first_import_scan_task(
                jellyfin=jf_client,
                radarr=_SynthRadarrForFirstImport(),
                sonarr=None,
                state=fis_state,
                enabled=True,
                mount_ok=True,
                scan_guard_blocked=False,
                apply_actions=False,
                file_exists_fn=lambda p: p.endswith("Synthetic Demo (2025).mp4"),
            )
            assert fis_dry["status"] == "planned" and fis_dry["refreshed"] is False, fis_dry
            assert fis_dry["planned_libraries"] == ["Movies"], fis_dry

            fis_run = run_first_import_scan_task(
                jellyfin=jf_client,
                radarr=_SynthRadarrForFirstImport(),
                sonarr=None,
                state=fis_state,
                enabled=True,
                mount_ok=True,
                scan_guard_blocked=False,
                apply_actions=True,
                file_exists_fn=lambda p: p.endswith("Synthetic Demo (2025).mp4"),
            )
            assert fis_run["status"] == "triggered" and fis_run["refreshed"] is True, fis_run
            movies_found = []
            for _ in range(30):
                st_m, body_m = _http_req(
                    "GET", "http://127.0.0.1:8096/Items?IncludeItemTypes=Movie&Recursive=true", headers=jf_auth_hdr
                )
                if st_m == 200:
                    movies_found = json.loads(body_m).get("Items") or []
                    if movies_found:
                        break
                time.sleep(2.0)
            assert movies_found, "Jellyfin 12 did not index synthetic movie fixture via first_import_scan"
            fis_verify = run_first_import_scan_task(
                jellyfin=jf_client,
                radarr=_SynthRadarrForFirstImport(),
                sonarr=None,
                state=fis_state,
                enabled=True,
                mount_ok=True,
                scan_guard_blocked=False,
                apply_actions=True,
                file_exists_fn=lambda p: p.endswith("Synthetic Demo (2025).mp4"),
            )
            assert fis_verify["status"] == "verified" and fis_verify["refreshed"] is False, fis_verify
            print("JELLYFIN_LIVE_FIRST_IMPORT_SCAN_OK (0->1 via module path, 2nd run verified/0 refresh)")
            movie_id = str(movies_found[0]["Id"])

            def _wait_jf_scan_idle(timeout_sec: float = 30.0) -> list[str]:
                deadline = time.monotonic() + timeout_sec
                running_tasks: list[str] = []
                while time.monotonic() < deadline:
                    st_t, body_t = _http_req("GET", "http://127.0.0.1:8096/ScheduledTasks", headers=jf_auth_hdr)
                    if st_t == 200:
                        tasks_data = json.loads(body_t) or []
                        running_tasks = [
                            str(t.get("Name") or "")
                            for t in tasks_data
                            if isinstance(t, dict)
                            and str(t.get("State") or "") == "Running"
                            and ("Scan Media Library" in str(t.get("Name") or "") or "Collection" in str(t.get("Name") or ""))
                        ]
                        if not running_tasks:
                            return []
                    time.sleep(0.5)
                return running_tasks

            # Wait for initial library/collection scan tasks to settle before mutating BoxSets
            _wait_jf_scan_idle()

            qs_col = urllib.parse.urlencode({"Name": "Disposable BoxSet", "Ids": movie_id})
            st_c, body_c = _http_req("POST", f"http://127.0.0.1:8096/Collections?{qs_col}", headers=jf_auth_hdr)
            assert st_c in (200, 201, 204), f"Failed creating synthetic BoxSet: HTTP {st_c}"
            live_bs = jf_client.items(item_types="BoxSet")
            assert isinstance(live_bs, list) and any(b.get("Name") == "Disposable BoxSet" for b in live_bs), live_bs
            _wait_jf_scan_idle()

            col_deny = Path(td) / "live_cols_deny.json"
            col_deny.write_text(json.dumps({"allow_names": [], "deny_names": ["Disposable BoxSet"], "deny_ids": []}), encoding="utf-8")
            c_deny_prev = run_collection_sync_task(
                jellyfin=jf_client, policy_file=str(col_deny), confirm_hash="", max_changes=5, apply_actions=False
            )
            assert c_deny_prev["ok"] and len(c_deny_prev["proposals"]) == 1 and c_deny_prev["plan_sha256"], c_deny_prev
            c_deny_bad = run_collection_sync_task(
                jellyfin=jf_client, policy_file=str(col_deny), confirm_hash="bad", max_changes=5, apply_actions=True
            )
            assert c_deny_bad["blocked"] and c_deny_bad["reason"] == "confirm_hash_mismatch", c_deny_bad
            c_snaps: list[dict] = []
            c_deny_app = run_collection_sync_task(
                jellyfin=jf_client, policy_file=str(col_deny), confirm_hash=c_deny_prev["plan_sha256"],
                max_changes=5, apply_actions=True, snapshots=c_snaps,
            )
            assert c_deny_app["ok"] and len(c_deny_app["applied"]) == 1, c_deny_app
            # Jellyfin 12 updates BoxSet and Movie library indices asynchronously after DELETE 204.
            boxset_id = str(c_deny_app["applied"][0]["id"])
            t_del = time.monotonic()
            after_bs: list[dict] = []
            for _ in range(60):
                after_bs = jf_client.items(item_types="BoxSet") or []
                if not any(b.get("Name") == "Disposable BoxSet" for b in after_bs):
                    break
                time.sleep(0.5)
            st_bs_single, _ = _http_req("GET", f"http://127.0.0.1:8096/Items/{boxset_id}", headers=jf_auth_hdr)
            assert not any(b.get("Name") == "Disposable BoxSet" for b in after_bs), (
                f"BoxSet {boxset_id} still listed after {time.monotonic() - t_del:.1f}s "
                f"(single_item_status={st_bs_single}): {after_bs}"
            )
            st_chk = 0
            movies_chk: list[dict] = []
            movie_present = False
            for _ in range(60):
                st_chk, body_chk = _http_req(
                    "GET", "http://127.0.0.1:8096/Items?IncludeItemTypes=Movie&Recursive=true", headers=jf_auth_hdr
                )
                if st_chk == 200:
                    movies_chk = json.loads(body_chk).get("Items") or []
                    if any(str(m.get("Id")) == movie_id for m in movies_chk):
                        movie_present = True
                        break
                time.sleep(0.5)
            if not movie_present:
                st_nc, body_nc = _http_req(
                    "GET",
                    "http://127.0.0.1:8096/Items?IncludeItemTypes=Movie&Recursive=true&CollapseBoxSetItems=false",
                    headers=jf_auth_hdr,
                )
                nc_items = json.loads(body_nc).get("Items") if st_nc == 200 else []
                st_mv_single, _ = _http_req("GET", f"http://127.0.0.1:8096/Items/{movie_id}", headers=jf_auth_hdr)
                running_diag = _wait_jf_scan_idle(timeout_sec=0.1)
                raise AssertionError(
                    f"Movie {movie_id} missing after BoxSet delete: status={st_chk}, "
                    f"items={[{'Id': m.get('Id'), 'Name': m.get('Name'), 'Type': m.get('Type')} for m in movies_chk]}, "
                    f"nocollapse_status={st_nc}, "
                    f"nocollapse_items={[{'Id': m.get('Id'), 'Name': m.get('Name'), 'Type': m.get('Type')} for m in (nc_items or [])]}, "
                    f"movie_single_status={st_mv_single}, boxset_single_status={st_bs_single}, "
                    f"running_tasks={running_diag}, file_exists={synth_movie_file.exists()}"
                )
            assert synth_movie_file.read_bytes() == orig_movie_bytes
            print("JELLYFIN_LIVE_BOXSET_REMOVAL_PRESERVES_MOVIE_OK")
        else:
            print("JELLYFIN_LIVE_BOXSET_SKIPPED (no synthetic mp4 fixture present)")

        # 8. Live Radarr quality profiles + manual_import_candidates API check (no providers/indexers)
        r_profs = radarr_client.quality_profiles()
        assert isinstance(r_profs, list) and len(r_profs) >= 1, r_profs
        orphan_dir = Path(td) / "synthetic_orphan"
        orphan_dir.mkdir()
        r_mi = radarr_client.manual_import_candidates("/data/media/movies")
        assert isinstance(r_mi, list), f"Radarr /api/v3/manualimport unexpected response: {type(r_mi).__name__}"
        print(f"RADARR_LIVE_PROFILES_AND_MANUALIMPORT_OK (profiles={len(r_profs)}, candidates={len(r_mi)})")

        # 8b. Live API read-only checks for new parity client helpers (no real media/providers)
        jf_admin_users = jf_client.users()
        assert isinstance(jf_admin_users, list) and jf_admin_users, jf_admin_users
        watch_items_live = jf_client.user_watch_items(str(jf_admin_users[0]["Id"]))
        assert isinstance(watch_items_live, list), f"Unexpected user_watch_items: {type(watch_items_live).__name__}"
        assert DownloaderClient.is_throttled(sab.queue()) is False
        # Confirm auto-retention stays strictly fail-closed / dry-run without confirmation
        from toolkit.sync_auto_retention import run_auto_retention_task  # noqa: PLC0415
        from toolkit.sync_clients import MaintainerrClient as _MC, RequestClient as _RC  # noqa: PLC0415
        from toolkit.sync_config import SyncSettings as _SS_AR  # noqa: PLC0415
        ar_dry = run_auto_retention_task(
            radarr=radarr_client, sonarr=ArrApiClient("http://127.0.0.1:8989", sonarr_key, service="sonarr"),
            jellyfin=jf_client, maintainerr=_MC(""), seerr=_RC("", ""), sab=sab,
            guard=type("_G", (), {"verify_integrity": lambda _s: (True, []), "jit_write_probe": lambda _s: (True, [])})(),
            settings=_SS_AR(media_dir=str(media_dir), enable_auto_retention=True),
            seerr_requests=[], total_bytes=100, used_bytes=85, active_terms=set(),
            guardian_state={}, apply_actions=True,
        )
        assert ar_dry["dry_run"] is True and ar_dry["deleted"] == [], ar_dry
        print(f"PARITY_NEW_LIVE_CLIENT_AND_AUTO_RETENTION_DRYRUN_OK (watch_items={len(watch_items_live)})")

        # 9. HYBRID E2E: real same-device filesystem quarantine/restore + live Jellyfin users/sessions/refresh
        import datetime as _dt  # noqa: PLC0415
        from toolkit.sync_config import SyncSettings as _SS  # noqa: PLC0415
        from toolkit.sync_season_quarantine import restore_quarantined_season, run_season_quarantine_task  # noqa: PLC0415

        class _HybridGuard:
            def verify_integrity(self):
                return True, []

        class _HybridSonarr:
            configured = True
            base_url = "http://sonarr.hybrid.local:8989"

            def __init__(self, f1_p: Path, f2_p: Path) -> None:
                self._f1 = f1_p
                self._f2 = f2_p

            def library(self, ep: str):
                return [{"id": 99, "title": "Synthetic Hybrid Show", "tags": []}] if ep == "/api/v3/series" else []

            def tags(self):
                return {}

            def episodes(self, _sid: int):
                return [
                    {"id": 1, "seriesId": 99, "seasonNumber": 1, "hasFile": True, "episodeFileId": 11},
                    {"id": 2, "seriesId": 99, "seasonNumber": 2, "hasFile": True, "episodeFileId": 12},
                ]

            def episode_files(self, _sid: int):
                return [
                    {"id": 11, "path": str(self._f1), "dateAdded": "2023-01-01T00:00:00Z"},
                    {"id": 12, "path": str(self._f2), "dateAdded": "2023-01-01T00:00:00Z"},
                ]

            def post_command(self, _payload: dict) -> bool:
                return True

        hq_root = Path(td) / "hq"
        hm = hq_root / "media"
        hq = hq_root / "quarantine"
        (hm / "tv" / "S1").mkdir(parents=True)
        (hm / "tv" / "S2").mkdir(parents=True)
        hq.mkdir(parents=True)
        hf1 = hm / "tv" / "S1" / "Hybrid.S01E01.mkv"
        hf2 = hm / "tv" / "S2" / "Hybrid.S02E01.mkv"
        hf1.write_bytes(b"H1" * 64)
        hf2.write_bytes(b"H2" * 64)
        h_settings = _SS(media_dir=str(hm), retention_min_days=30)
        h_sonarr = _HybridSonarr(hf1, hf2)
        h_now = _dt.datetime(2025, 6, 1, tzinfo=_dt.timezone.utc)
        h_prev = run_season_quarantine_task(
            sonarr=h_sonarr, jellyfin=jf_client, guard=_HybridGuard(), settings=h_settings,
            quarantine_dir=str(hq), total_bytes=100, used_bytes=85, current_stage=0,
            active_terms=set(), apply_actions=False, now_dt=h_now, now_epoch=time.time(),
        )
        assert h_prev["ok"] and len(h_prev["proposals"]) == 1, h_prev
        h_app = run_season_quarantine_task(
            sonarr=h_sonarr, jellyfin=jf_client, guard=_HybridGuard(), settings=h_settings,
            quarantine_dir=str(hq), total_bytes=100, used_bytes=85, current_stage=0,
            active_terms=set(), confirm_hash=h_prev["plan_sha256"], apply_actions=True,
            now_dt=h_now, now_epoch=time.time(),
        )
        assert h_app["ok"] and not hf1.exists() and hf2.is_file(), h_app
        h_res = restore_quarantined_season(Path(h_app["manifest_path"]), apply_actions=True)
        assert h_res["ok"] and hf1.read_bytes() == b"H1" * 64, h_res
        print("HYBRID_SEASON_QUARANTINE_RESTORE_OK (real fs + live Jellyfin users/sessions/refresh + synthetic Sonarr eps)")
        print("PARITY_LIVE_E2E_OK (Jellyfin 12 policy+branding+BoxSet, SAB tuning+pause/resume, Radarr profiles+manualimport, hybrid quarantine)")

    print("ALL_LIVE_E2E_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
