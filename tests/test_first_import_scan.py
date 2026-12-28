"""Isolated regression tests for event-/state-based Jellyfin first-import library scan."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import install as install_cli  # noqa: E402
import media_sync  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_doctor as doctor  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_first_import_scan import (  # noqa: E402
    default_first_import_scan_state,
    run_first_import_scan_task,
    summarize_first_import_scan_for_doctor,
)


class _FakeJF:
    def __init__(self, folders: list[dict[str, object]], counts: dict[str, int], *, server_id: str = "srv-1") -> None:
        self.configured = True
        self.server_id: str | None = server_id
        self.folders: list[dict[str, object]] | None = copy.deepcopy(folders)
        self.counts: dict[str, int | None] = dict(counts)
        self.tasks: list[dict[str, object]] | None = [{"Id": "t1", "Key": "RefreshLibrary", "Name": "Scan Media Library", "State": "Idle"}]
        self.refresh_ok = True
        self.refresh_calls = 0

    def system_info(self) -> dict[str, object] | None:
        return {"Id": self.server_id} if self.server_id else None

    def virtual_folders(self) -> list[dict[str, object]] | None:
        return copy.deepcopy(self.folders) if self.folders is not None else None

    def scheduled_tasks(self) -> list[dict[str, object]] | None:
        return copy.deepcopy(self.tasks) if self.tasks is not None else None

    def library_item_count(self, parent_id: str, *, item_types: str = "") -> int | None:
        _ = item_types
        return self.counts.get(parent_id)

    def trigger_refresh(self, item_id: str | int | None = None, *, throttle_sec: float = 0.0) -> bool:
        _ = (item_id, throttle_sec)
        self.refresh_calls += 1
        return self.refresh_ok


class _FakeRadarr:
    def __init__(self, movies: list[dict[str, object]] | None) -> None:
        self.configured = True
        self.movies = movies

    def library(self, _path: str) -> list[dict[str, object]] | None:
        return copy.deepcopy(self.movies) if self.movies is not None else None


class _FakeSonarr:
    def __init__(
        self,
        series: list[dict[str, object]] | None,
        ep_files: dict[int, list[dict[str, object]] | None] | None = None,
    ) -> None:
        self.configured = True
        self.series = series
        self.ep_files = ep_files or {}
        self.ep_file_calls: list[int] = []

    def library(self, _path: str) -> list[dict[str, object]] | None:
        return copy.deepcopy(self.series) if self.series is not None else None

    def episode_files(self, series_id: int | str) -> list[dict[str, object]] | None:
        sid = int(series_id)
        self.ep_file_calls.append(sid)
        return copy.deepcopy(self.ep_files.get(sid)) if self.ep_files.get(sid) is not None else None


def _movie_lib(lib_id: str = "lib-m", *, monitor: bool | None = True, loc: str = "/data/media/movies") -> dict[str, object]:
    opts: dict[str, object] = {} if monitor is None else {"EnableRealtimeMonitor": monitor}
    return {"ItemId": lib_id, "Name": "Movies", "CollectionType": "movies", "Locations": [loc], "LibraryOptions": opts}


def _tv_lib(lib_id: str = "lib-t", *, monitor: bool | None = True, loc: str = "/data/media/tv") -> dict[str, object]:
    opts: dict[str, object] = {} if monitor is None else {"EnableRealtimeMonitor": monitor}
    return {"ItemId": lib_id, "Name": "Shows", "CollectionType": "tvshows", "Locations": [loc], "LibraryOptions": opts}


def _real_movie(path: str = "/data/media/movies/Demo (2025)/Demo (2025).mp4", size: int = 1024) -> dict[str, object]:
    return {"id": 1, "title": "Demo", "hasFile": True, "path": "/data/media/movies/Demo (2025)", "movieFile": {"path": path, "size": size}}


def _real_series(sid: int = 10, *, ep_count: int = 1, path: str = "/data/media/tv/Show") -> dict[str, object]:
    return {"id": sid, "title": "Show", "path": path, "statistics": {"episodeFileCount": ep_count}}


class FirstImportScanTests(unittest.TestCase):
    def test_movie_0_to_1_dry_run_trigger_verify_and_normal_imports(self) -> None:
        jf = _FakeJF([_movie_lib()], {"lib-m": 0})
        rad = _FakeRadarr([_real_movie()])
        son = _FakeSonarr([])
        state = default_first_import_scan_state()
        snap = copy.deepcopy(state)

        # Dry-run: planned, zero POST, zero state mutation
        r_dry = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=son, state=state, mount_ok=True, apply_actions=False, now=1000.0
        )
        self.assertEqual(r_dry["status"], "planned")
        self.assertFalse(r_dry["refreshed"])
        self.assertEqual(jf.refresh_calls, 0)
        self.assertEqual(state, snap)

        # Apply: triggers ONCE -> pending_verify (204 is NOT completion)
        r_trig = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=son, state=state, mount_ok=True, apply_actions=True, now=1000.0
        )
        self.assertEqual(r_trig["status"], "triggered")
        self.assertTrue(r_trig["refreshed"])
        self.assertEqual(jf.refresh_calls, 1)
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["status"], "pending_verify")

        # Next cycle while still 0 and within timeout: waits, zero extra POST
        r_wait = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=son, state=state, mount_ok=True, apply_actions=True, now=1060.0
        )
        self.assertEqual(r_wait["status"], "idle")
        self.assertEqual(jf.refresh_calls, 1)

        # Once Jellyfin reports count=1 -> verified
        jf.counts["lib-m"] = 1
        r_ver = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=son, state=state, mount_ok=True, apply_actions=True, now=1100.0
        )
        self.assertEqual(r_ver["status"], "verified")
        self.assertEqual(r_ver["verified_libraries"], ["Movies"])
        self.assertEqual(jf.refresh_calls, 1)

        # Subsequent normal import (1 -> 2): zero refresh, zero extra writes
        jf.counts["lib-m"] = 2
        persisted = 0

        def _persist() -> None:
            nonlocal persisted
            persisted += 1

        r_norm = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=son, state=state, mount_ok=True, apply_actions=True, now=1200.0, persist_fn=_persist
        )
        self.assertEqual(r_norm["status"], "idle")
        self.assertEqual(jf.refresh_calls, 1)
        self.assertEqual(persisted, 0)

    def test_coalesces_simultaneous_empty_libraries_and_handles_staggered_tv_import(self) -> None:
        # Case A: Both Movies & Shows empty with real files -> EXACTLY 1 coalesced POST /Library/Refresh
        jf = _FakeJF([_movie_lib(), _tv_lib()], {"lib-m": 0, "lib-t": 0})
        rad = _FakeRadarr([_real_movie()])
        son = _FakeSonarr(
            [_real_series(10, ep_count=1), _real_series(11, ep_count=0)],
            {10: [{"path": "/data/media/tv/Show/S01E01.mkv", "size": 2048}]},
        )
        st_coal = default_first_import_scan_state()
        r_coal = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=son, state=st_coal, mount_ok=True, apply_actions=True, now=2000.0
        )
        self.assertEqual(r_coal["status"], "triggered")
        self.assertEqual(jf.refresh_calls, 1)
        self.assertEqual(sorted(r_coal["refreshed_libraries"]), ["Movies", "Shows"])
        self.assertEqual(son.ep_file_calls, [10])  # skipped series 11 with episodeFileCount=0

        # Case B: Staggered (Movies imports first, TV later)
        jf2 = _FakeJF([_movie_lib(), _tv_lib()], {"lib-m": 0, "lib-t": 0})
        son_empty = _FakeSonarr([])
        st_stag = default_first_import_scan_state()
        r1 = run_first_import_scan_task(
            jellyfin=jf2, radarr=rad, sonarr=son_empty, state=st_stag, mount_ok=True, apply_actions=True, now=3000.0
        )
        self.assertEqual(r1["refreshed_libraries"], ["Movies"])
        self.assertEqual(jf2.refresh_calls, 1)

        jf2.counts["lib-m"] = 1
        r2 = run_first_import_scan_task(
            jellyfin=jf2, radarr=rad, sonarr=son, state=st_stag, mount_ok=True, apply_actions=True, now=3100.0
        )
        self.assertEqual(r2["refreshed_libraries"], ["Shows"])
        self.assertEqual(jf2.refresh_calls, 2)
        self.assertEqual(st_stag["libraries"]["srv-1:lib-m"]["status"], "verified")

    def test_scan_running_defers_and_does_not_spam(self) -> None:
        jf = _FakeJF([_movie_lib()], {"lib-m": 0})
        jf.tasks = [{"Id": "t1", "Key": "RefreshLibrary", "Name": "Scan Media Library", "State": "Running"}]
        rad = _FakeRadarr([_real_movie()])
        state = default_first_import_scan_state()

        r_def = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1000.0
        )
        self.assertEqual(r_def["status"], "deferred_scan_running")
        self.assertEqual(jf.refresh_calls, 0)

        # Already pending_verify + running scan marks scan_started_seen without firing a 2nd refresh
        jf.tasks = [{"Id": "t1", "Key": "RefreshLibrary", "Name": "Scan Media Library", "State": "Idle"}]
        run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1000.0
        )
        jf.tasks = [{"Id": "t1", "Key": "RefreshLibrary", "Name": "Scan Media Library", "State": "Running"}]
        run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1500.0
        )
        self.assertEqual(jf.refresh_calls, 1)
        self.assertTrue(state["libraries"]["srv-1:lib-m"]["scan_started_seen"])

    def test_timeout_failure_backoff_and_exhausted_cap(self) -> None:
        jf = _FakeJF([_movie_lib()], {"lib-m": 0})
        rad = _FakeRadarr([_real_movie()])
        state = default_first_import_scan_state()

        # Attempt 1 succeeds (204) but stays 0 past timeout -> backoff 120s
        run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1000.0
        )
        r_to = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1185.0
        )
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["status"], "backoff")
        self.assertTrue(r_to["warnings"])
        # Inside backoff window: zero retry
        run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1250.0
        )
        self.assertEqual(jf.refresh_calls, 1)

        # Attempt 2 fails POST -> backoff 300s
        jf.refresh_ok = False
        r_fail = run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1310.0
        )
        self.assertEqual(r_fail["status"], "refresh_failed")
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["attempts"], 2)

        # Attempt 3 fails POST -> exhausted permanently (no endless loop)
        run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1700.0
        )
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["status"], "exhausted")
        self.assertEqual(jf.refresh_calls, 3)

        run_first_import_scan_task(
            jellyfin=jf, radarr=rad, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=99999.0
        )
        self.assertEqual(jf.refresh_calls, 3)

    def test_post_retention_empty_rearms_generation_safely(self) -> None:
        jf = _FakeJF([_movie_lib()], {"lib-m": 1})
        rad_empty = _FakeRadarr([])
        state = default_first_import_scan_state()
        run_first_import_scan_task(
            jellyfin=jf, radarr=rad_empty, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1000.0
        )
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["status"], "verified")
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["generation"], 1)

        # Retention removed the last movie -> 0 items & 0 files -> bumps generation, ZERO scan while empty
        jf.counts["lib-m"] = 0
        run_first_import_scan_task(
            jellyfin=jf, radarr=rad_empty, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=2000.0
        )
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["generation"], 2)
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["status"], "idle")
        self.assertEqual(jf.refresh_calls, 0)

        # New real file imported later -> triggers once for generation 2
        run_first_import_scan_task(
            jellyfin=jf, radarr=_FakeRadarr([_real_movie()]), sonarr=None, state=state, mount_ok=True, apply_actions=True, now=3000.0
        )
        self.assertEqual(jf.refresh_calls, 1)
        self.assertEqual(state["libraries"]["srv-1:lib-m"]["generation"], 2)

    def test_rejects_samples_staging_path_mismatch_inaccessible_and_api_errors(self) -> None:
        jf = _FakeJF([_movie_lib(loc="/data/media/movies")], {"lib-m": 0})
        bad_movies = [
            _real_movie("/data/media/movies/Demo/demo-sample.mkv"),
            _real_movie("/data/media/movies/Demo/sample/clip.mkv"),
            _real_movie("/data/media/movies2/Demo/Demo.mkv"),  # prefix mismatch!
            _real_movie("/data/usenet/complete/Demo/Demo.mkv"),  # staging dir!
            _real_movie("/data/media/movies/Demo/Demo.mkv.part"),  # temp suffix!
            _real_movie("/data/media/movies/Demo/Zero.mkv", size=0),
            {"id": 9, "title": "Pending", "hasFile": False, "path": "/data/media/movies/Pending"},
        ]
        state = default_first_import_scan_state()
        run_first_import_scan_task(
            jellyfin=jf, radarr=_FakeRadarr(bad_movies), sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1000.0
        )
        self.assertEqual(jf.refresh_calls, 0)

        # Inaccessible file on disk
        run_first_import_scan_task(
            jellyfin=jf,
            radarr=_FakeRadarr([_real_movie()]),
            sonarr=None,
            state=state,
            mount_ok=True,
            apply_actions=True,
            file_exists_fn=lambda _p: False,
            now=1100.0,
        )
        self.assertEqual(jf.refresh_calls, 0)

        # Disabled monitor / unknown monitor / storage guard / disabled flag / API errors
        for kw in (
            dict(enabled=False, mount_ok=True),
            dict(enabled=True, mount_ok=False),
            dict(enabled=True, mount_ok=True, scan_guard_blocked=True),
        ):
            r = run_first_import_scan_task(
                jellyfin=jf, radarr=_FakeRadarr([_real_movie()]), sonarr=None, state=state, apply_actions=True, now=1200.0, **kw
            )
            self.assertFalse(r["refreshed"])

        for mon in (False, None):
            jf_mon = _FakeJF([_movie_lib(monitor=mon)], {"lib-m": 0})
            run_first_import_scan_task(
                jellyfin=jf_mon, radarr=_FakeRadarr([_real_movie()]), sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1200.0
            )
            self.assertEqual(jf_mon.refresh_calls, 0)

        jf_err = _FakeJF([_movie_lib()], {"lib-m": None})  # type: ignore[dict-item]
        run_first_import_scan_task(
            jellyfin=jf_err, radarr=_FakeRadarr([_real_movie()]), sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1200.0
        )
        self.assertEqual(jf_err.refresh_calls, 0)

        jf_no_vf = _FakeJF([_movie_lib()], {"lib-m": 0})
        jf_no_vf.folders = None
        run_first_import_scan_task(
            jellyfin=jf_no_vf, radarr=_FakeRadarr([_real_movie()]), sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1200.0
        )
        self.assertEqual(jf_no_vf.refresh_calls, 0)

        rad_down = _FakeRadarr(None)
        run_first_import_scan_task(
            jellyfin=jf, radarr=rad_down, sonarr=None, state=state, mount_ok=True, apply_actions=True, now=1200.0
        )
        self.assertEqual(jf.refresh_calls, 0)

    def test_restart_persistence_dedup_via_mediasync_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            data_dir = t / "data"
            media_dir = t / "media"
            mov_file = media_dir / "movies" / "Demo (2025)" / "Demo (2025).mp4"
            mov_file.parent.mkdir(parents=True)
            mov_file.write_bytes(b"mp4-synth")
            data_dir.mkdir()
            (data_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
            state_path = data_dir / "media_sync_state.json"

            s = SyncSettings(
                jellyfin_url="http://127.0.0.1:8096",
                jellyfin_key="synth_key_fis",
                radarr_url="http://127.0.0.1:7878",
                radarr_key="synth_rad_fis",
                data_dir=str(data_dir),
                media_dir=str(media_dir),
                require_separate_device=False,
                state_file=str(state_path),
                heartbeat_file=str(t / "hb"),
                dry_run=False,
                enable_first_import_scan=True,
            )
            jf = _FakeJF([_movie_lib()], {"lib-m": 0})
            rad = _FakeRadarr([_real_movie()])
            rad.queue = lambda **_kw: []  # type: ignore[attr-defined]
            rad.tags = lambda **_kw: {}  # type: ignore[attr-defined]

            rt1 = media_sync.MediaSyncRuntime(s, apply=True)
            rt1.jellyfin = jf  # type: ignore[assignment]
            rt1.radarr = rad  # type: ignore[assignment]
            with mock.patch.object(jf, "items", create=True, return_value=[]), mock.patch.object(
                jf, "users", create=True, return_value=[]
            ), mock.patch.object(jf, "sessions", create=True, return_value=[]), mock.patch.object(
                jf, "health", create=True, return_value=True
            ):
                rt1.run_cycle(force_all=True, now_epoch=5000.0)
                self.assertEqual(jf.refresh_calls, 1)
                self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)

                # Restart new runtime instance loading persisted state -> MUST NOT fire 2nd refresh!
                rt2 = media_sync.MediaSyncRuntime(s, apply=True)
                rt2.jellyfin = jf  # type: ignore[assignment]
                rt2.radarr = rad  # type: ignore[assignment]
                rt2.run_cycle(force_all=True, now_epoch=5060.0)
                self.assertEqual(jf.refresh_calls, 1)

    def test_doctor_summarizes_first_import_scan_state_read_only(self) -> None:
        raw = {
            "version": 1,
            "libraries": {
                "s:1": {"library_name": "Movies", "collection_type": "movies", "status": "exhausted", "generation": 1, "attempts": 3, "last_error": "still empty"},
            },
        }
        summary = summarize_first_import_scan_for_doctor(raw)
        self.assertEqual(summary["status"], "exhausted")
        self.assertEqual(summary["exhausted_count"], 1)

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            schema = ic.load_schema()
            data_dir = t / "data"
            media_dir = t / "media"
            data_dir.mkdir()
            (data_dir / "media").mkdir()
            media_dir.mkdir()
            (data_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (data_dir / "media_sync_state.json").write_text(json.dumps({"first_import_scan": raw}), encoding="utf-8")
            env_out = t / ".env"
            state_out = t / "state.json"
            cfg = ic.default_config(schema)
            cfg["base"]["data_root"] = str(data_dir)
            cfg["base"]["media_dir"] = str(media_dir)
            cfg["base"]["mount_guard_require_separate_device"] = False
            ic.apply_plan(cfg, schema, env_example=REPO_ROOT / ".env.example", env_output=env_out, state_output=state_out, dry_run=False, allow_overwrite=True, run_host_setup=False)

            rep = doctor.run_doctor(
                schema=schema,
                env_example=REPO_ROOT / ".env.example",
                env_output=env_out,
                state_output=state_out,
                runner=lambda cmd, **_kw: mock.Mock(returncode=1 if cmd[:3] == ["docker", "network", "inspect"] else 0, stdout="", stderr="network not found"),
                which=lambda _n: "/usr/bin/docker",
            )
            self.assertEqual(rep["first_import_scan"]["status"], "exhausted")
            self.assertTrue(any("exhausted retries" in w for w in rep["warnings"]))
            buf = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(buf):
                install_cli._print_doctor_report(rep, schema=schema, lang="de")
            self.assertIn("Jellyfin-Erstimport-Scan-Status", buf.getvalue())
            self.assertIn("Movies (movies): exhausted", buf.getvalue())

    def test_real_client_contracts_match_first_import_scan(self) -> None:
        from toolkit.sync_clients import ArrApiClient, JellyfinApiClient  # noqa: PLC0415

        # Ensure every client method/signature used by sync_first_import_scan exists on real classes.
        import inspect  # noqa: PLC0415

        for method_name in ("system_info", "virtual_folders", "scheduled_tasks", "library_item_count", "trigger_refresh"):
            self.assertTrue(callable(getattr(JellyfinApiClient, method_name, None)), method_name)
        self.assertIn("throttle_sec", inspect.signature(JellyfinApiClient.trigger_refresh).parameters)
        self.assertIn("item_types", inspect.signature(JellyfinApiClient.library_item_count).parameters)
        for method_name in ("library", "episode_files"):
            self.assertTrue(callable(getattr(ArrApiClient, method_name, None)), method_name)

        # Verify JellyfinApiClient.trigger_refresh(throttle_sec=0.0) dispatches POST /Library/Refresh.
        calls: list[tuple[str, str]] = []

        class _MockHttp:
            def request(self, method: str, url: str, **_kw: object) -> tuple[int, dict[str, object], None]:
                calls.append((method, url))
                return (204, {}, None)

        jf_real = JellyfinApiClient("http://127.0.0.1:8096", "synth_key", http=_MockHttp())  # type: ignore[arg-type]
        self.assertTrue(jf_real.trigger_refresh(throttle_sec=0.0))
        self.assertEqual(calls, [("POST", "http://127.0.0.1:8096/Library/Refresh")])

    def test_compose_forwards_first_import_scan_env_and_runtime_disabled(self) -> None:
        import os  # noqa: PLC0415
        import subprocess  # noqa: PLC0415

        def _compose_media_sync_env(extra_env_text: str) -> dict[str, str]:
            with tempfile.TemporaryDirectory() as td:
                env_file = Path(td) / ".env"
                env_file.write_text(extra_env_text, encoding="utf-8")
                proc_env = dict(os.environ)
                proc_env.pop("MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN", None)
                cp = subprocess.run(
                    [
                        "docker",
                        "compose",
                        "-f",
                        str(REPO_ROOT / "docker-compose.yml"),
                        "--env-file",
                        str(env_file),
                        "--profile",
                        "automation",
                        "config",
                        "--format",
                        "json",
                    ],
                    text=True,
                    capture_output=True,
                    env=proc_env,
                    timeout=30,
                )
                self.assertEqual(cp.returncode, 0, cp.stderr)
                parsed = json.loads(cp.stdout)
                raw_env = parsed["services"]["media-sync"]["environment"]
                self.assertIsInstance(raw_env, dict)
                return {str(k): "" if v is None else str(v) for k, v in raw_env.items()}

        # Default (.env.example and unset) resolves to "true" and SyncSettings reads True.
        env_default = _compose_media_sync_env((REPO_ROOT / ".env.example").read_text(encoding="utf-8"))
        self.assertEqual(env_default.get("MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN"), "true")
        env_unset = _compose_media_sync_env("")
        self.assertEqual(env_unset.get("MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN"), "true")
        with mock.patch.dict(os.environ, env_default, clear=True):
            self.assertTrue(SyncSettings.from_env().enable_first_import_scan)

        # Explicit false is forwarded through Compose and honored by SyncSettings + MediaSyncRuntime (0 scan POSTs).
        env_disabled = _compose_media_sync_env("MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN=false\n")
        self.assertEqual(env_disabled.get("MEDIA_SYNC_ENABLE_FIRST_IMPORT_SCAN"), "false")
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            data_dir = t / "data"
            media_dir = t / "media"
            mov_file = media_dir / "movies" / "Demo (2025)" / "Demo (2025).mp4"
            mov_file.parent.mkdir(parents=True)
            mov_file.write_bytes(b"mp4-synth")
            data_dir.mkdir()
            (data_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
            runtime_env = {
                **env_disabled,
                "MEDIA_SYNC_DRY_RUN": "false",
                "DATA_ROOT": str(data_dir),
                "MEDIA_DIR": str(media_dir),
                "MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE": "false",
                "MEDIA_SYNC_STATE_FILE": str(data_dir / "media_sync_state.json"),
                "MEDIA_SYNC_HEARTBEAT_FILE": str(t / "hb"),
                "JELLYFIN_URL": "http://127.0.0.1:8096",
                "JELLYFIN_API_KEY": "synth_jf_key",
                "RADARR_URL": "http://127.0.0.1:7878",
                "RADARR_API_KEY": "synth_rad_key",
            }
            with mock.patch.dict(os.environ, runtime_env, clear=True):
                s_disabled = SyncSettings.from_env()
            self.assertFalse(s_disabled.enable_first_import_scan)

            jf = _FakeJF([_movie_lib()], {"lib-m": 0})
            rad = _FakeRadarr([_real_movie()])
            rad.queue = lambda **_kw: []  # type: ignore[attr-defined]
            rad.tags = lambda **_kw: {}  # type: ignore[attr-defined]
            rt = media_sync.MediaSyncRuntime(s_disabled, apply=True)
            rt.jellyfin = jf  # type: ignore[assignment]
            rt.radarr = rad  # type: ignore[assignment]
            with mock.patch.object(jf, "items", create=True, return_value=[]), mock.patch.object(
                jf, "users", create=True, return_value=[]
            ), mock.patch.object(jf, "sessions", create=True, return_value=[]), mock.patch.object(
                jf, "health", create=True, return_value=True
            ):
                summary = rt.run_cycle(force_all=True, now_epoch=6000.0)
            self.assertNotIn("first_import_scan", summary["tasks"])
            self.assertEqual(jf.refresh_calls, 0)

    def test_dry_run_never_creates_or_modifies_state_file_and_apply_persists_0600(self) -> None:
        import hashlib  # noqa: PLC0415
        import os  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            data_dir = t / "data"
            media_dir = t / "media"
            mov_file = media_dir / "movies" / "Demo (2025)" / "Demo (2025).mp4"
            mov_file.parent.mkdir(parents=True)
            mov_file.write_bytes(b"mp4-synth")
            data_dir.mkdir()
            (data_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
            (media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
            state_path = data_dir / "media_sync_state.json"

            def _make_settings(*, dry_run: bool, enable_scan_guard: bool = False) -> SyncSettings:
                return SyncSettings(
                    jellyfin_url="http://127.0.0.1:8096",
                    jellyfin_key="synth_key_dr",
                    radarr_url="http://127.0.0.1:7878",
                    radarr_key="synth_rad_dr",
                    data_dir=str(data_dir),
                    media_dir=str(media_dir),
                    require_separate_device=False,
                    state_file=str(state_path),
                    heartbeat_file=str(t / "hb"),
                    dry_run=dry_run,
                    enable_first_import_scan=True,
                    enable_scan_guard=enable_scan_guard,
                )

            def _attach_fakes(rt: media_sync.MediaSyncRuntime) -> _FakeJF:
                jf = _FakeJF([_movie_lib()], {"lib-m": 0})
                rad = _FakeRadarr([_real_movie()])
                rad.queue = lambda **_kw: []  # type: ignore[attr-defined]
                rad.tags = lambda **_kw: {}  # type: ignore[attr-defined]
                rt.jellyfin = jf  # type: ignore[assignment]
                rt.radarr = rad  # type: ignore[assignment]
                return jf

            # Missing state file across all dry-run flag combinations (including scan_guard persist_fn outage path)
            for dry_run_flag, apply_arg, sg_flag in ((True, False, False), (True, True, False), (False, False, False), (True, False, True)):
                if sg_flag:
                    (media_dir / ".mount_ok").unlink()
                rt = media_sync.MediaSyncRuntime(_make_settings(dry_run=dry_run_flag, enable_scan_guard=sg_flag), apply=apply_arg)
                jf = _attach_fakes(rt)
                with mock.patch.object(jf, "items", create=True, return_value=[]), mock.patch.object(
                    jf, "users", create=True, return_value=[]
                ), mock.patch.object(jf, "sessions", create=True, return_value=[]), mock.patch.object(
                    jf, "health", create=True, return_value=True
                ):
                    rt.run_cycle(force_all=True, now_epoch=7000.0)
                    self.assertFalse(rt._save_state(force=True))
                self.assertFalse(state_path.exists(), f"dry-run created state file for {(dry_run_flag, apply_arg, sg_flag)}")
                self.assertEqual(jf.refresh_calls, 0)
                if sg_flag:
                    (media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")

            # Existing state file: bytes, SHA-256, mtime_ns and mode stay untouched in dry-run (including scan_guard outage)
            initial = json.dumps({"cards_seen": {"k": 1}, "first_import_scan": default_first_import_scan_state()}).encode("utf-8")
            state_path.write_bytes(initial)
            os.chmod(state_path, 0o600)
            os.utime(state_path, ns=(1700000000_000000000, 1700000000_000000000))
            before_sha = hashlib.sha256(state_path.read_bytes()).hexdigest()
            before_mtime = state_path.stat().st_mtime_ns

            (media_dir / ".mount_ok").unlink()
            for sg_flag in (False, True):
                rt_existing = media_sync.MediaSyncRuntime(_make_settings(dry_run=True, enable_scan_guard=sg_flag), apply=False)
                jf_existing = _attach_fakes(rt_existing)
                with mock.patch.object(jf_existing, "items", create=True, return_value=[]), mock.patch.object(
                    jf_existing, "users", create=True, return_value=[]
                ), mock.patch.object(jf_existing, "sessions", create=True, return_value=[]), mock.patch.object(
                    jf_existing, "health", create=True, return_value=True
                ):
                    rt_existing.run_cycle(force_all=True, now_epoch=7010.0)
                    self.assertFalse(rt_existing._save_state(force=True))
                self.assertEqual(hashlib.sha256(state_path.read_bytes()).hexdigest(), before_sha)
                self.assertEqual(state_path.stat().st_mtime_ns, before_mtime)
                self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
                self.assertEqual(jf_existing.refresh_calls, 0)
            (media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")

            # Apply mode still persists atomically with 0600 and preserves dedupe across restart
            s_apply = _make_settings(dry_run=False, enable_scan_guard=False)
            rt_apply1 = media_sync.MediaSyncRuntime(s_apply, apply=True)
            jf_apply = _attach_fakes(rt_apply1)
            with mock.patch.object(jf_apply, "items", create=True, return_value=[]), mock.patch.object(
                jf_apply, "users", create=True, return_value=[]
            ), mock.patch.object(jf_apply, "sessions", create=True, return_value=[]), mock.patch.object(
                jf_apply, "health", create=True, return_value=True
            ):
                rt_apply1.run_cycle(force_all=True, now_epoch=7100.0)
                self.assertEqual(jf_apply.refresh_calls, 1)
                self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
                persisted = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(persisted["first_import_scan"]["libraries"]["srv-1:lib-m"]["status"], "pending_verify")
                self.assertNotEqual(hashlib.sha256(state_path.read_bytes()).hexdigest(), before_sha)

                rt_apply2 = media_sync.MediaSyncRuntime(s_apply, apply=True)
                rt_apply2.jellyfin = jf_apply  # type: ignore[assignment]
                rt_apply2.radarr = rt_apply1.radarr  # type: ignore[assignment]
                rt_apply2.run_cycle(force_all=True, now_epoch=7160.0)
                self.assertEqual(jf_apply.refresh_calls, 1)


if __name__ == "__main__":
    unittest.main()
