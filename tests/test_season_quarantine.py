"""Unit and negative safety tests for reversible season-level quarantine & shutdown hooks."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
import season_quarantine  # noqa: E402
from toolkit.sync_clients import ArrApiClient, DownloaderClient, JellyfinApiClient, MaintainerrClient  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_queue import TIER_MODERATE, TIER_UNLIMITED  # noqa: E402
from toolkit.sync_season_quarantine import (  # noqa: E402
    purge_quarantined_season,
    restore_quarantined_season,
    resume_quarantined_season,
    run_season_quarantine_task,
)


class _FakeGuard:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    def verify_integrity(self) -> tuple[bool, list[str]]:
        return (self.ok, [] if self.ok else ["canary missing"])


class _FakeSonarr:
    def __init__(self, series: list[dict], episodes: dict[int, list[dict]], ep_files: dict[int, list[dict]], tags: dict[int, str] | None = None) -> None:
        self.configured = True
        self.base_url = "http://sonarr.invalid:8989"
        self.series_list = series
        self.episodes_map = episodes
        self.ep_files_map = ep_files
        self.tag_map = tags if tags is not None else {}
        self.commands: list[dict] = []
        self.episodes_fail = False

    def library(self, endpoint: str):
        if endpoint == "/api/v3/series":
            return self.series_list
        return None

    def tags(self):
        return self.tag_map

    def episodes(self, series_id: int):
        if self.episodes_fail:
            return None
        return self.episodes_map.get(series_id)

    def episode_files(self, series_id: int):
        if self.episodes_fail:
            return None
        return self.ep_files_map.get(series_id)

    def post_command(self, payload: dict) -> bool:
        self.commands.append(payload)
        return True


class _FakeJellyfin:
    def __init__(self, users: list[dict] | None = None, sessions: list[dict] | None = None, ep_favs: dict[str, list[dict]] | None = None, item_favs: dict[str, list[dict]] | None = None) -> None:
        self.configured = True
        self._users = users if users is not None else [{"Id": "u1", "Name": "alice"}, {"Id": "u2", "Name": "bob"}]
        self._sessions = sessions if sessions is not None else []
        self._ep_favs = ep_favs or {}
        self._item_favs = item_favs or {}
        self.refreshed = 0
        self.favs_fail = False

    def sessions(self):
        return self._sessions

    def users(self):
        return self._users

    def user_episode_favorites(self, uid: str):
        if self.favs_fail:
            return None
        return self._ep_favs.get(uid, [])

    def user_favorites(self, uid: str):
        if self.favs_fail:
            return None
        return self._item_favs.get(uid, [])

    def trigger_refresh(self) -> bool:
        self.refreshed += 1
        return True


class _FakeHttp:
    def __init__(self, status: int = 200, payload=None) -> None:
        self.status = status
        self.payload = payload
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, url: str, **_kwargs):
        self.calls.append((method, url))
        return self.status, self.payload, None


class TestSeasonQuarantineDefaultsAndClients(unittest.TestCase):
    def test_defaults_are_all_off(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            s = SyncSettings.from_env()
        self.assertFalse(s.enable_season_quarantine)
        self.assertEqual(s.season_quarantine_dir, "")
        self.assertEqual(s.season_quarantine_confirm_hash, "")
        self.assertFalse(s.season_quarantine_purge_enabled)
        self.assertFalse(s.season_quarantine_auto_resume_sab)
        self.assertEqual(s.season_quarantine_max_seasons, 1)

    def test_new_client_helpers(self) -> None:
        http_jf = _FakeHttp(204, None)
        jf = JellyfinApiClient("http://jellyfin.invalid:8096", "k", http=http_jf)
        self.assertTrue(jf.trigger_refresh())
        self.assertEqual(http_jf.calls[0][0], "POST")
        self.assertTrue(http_jf.calls[0][1].endswith("/Library/Refresh"))

        http_arr = _FakeHttp(200, [{"id": 1}])
        arr = ArrApiClient("http://sonarr.invalid:8989", "k", service="sonarr", http=http_arr)
        self.assertEqual(arr.episodes(7), [{"id": 1}])
        self.assertEqual(arr.episode_files(7), [{"id": 1}])
        self.assertEqual(arr.quality_profiles(), [{"id": 1}])
        self.assertTrue(arr.delete_episode_file(9))
        self.assertIn("/api/v3/episode?seriesId=7", http_arr.calls[0][1])
        self.assertIn("/api/v3/episodefile?seriesId=7", http_arr.calls[1][1])
        self.assertTrue(http_arr.calls[2][1].endswith("/api/v3/qualityprofile"))
        self.assertEqual(http_arr.calls[3][0], "DELETE")

        http_sab = _FakeHttp(200, {"status": True})
        sab = DownloaderClient("http://sab.invalid:8080", "k", http=http_sab)
        self.assertTrue(sab.resume())
        self.assertIn("mode=resume", http_sab.calls[0][1])

        # SABnzbd 5.x set_config returns {"config": {"misc": {<keyword>: ...}}} without "status".
        sab_cfg_ok = DownloaderClient("http://sab.invalid:8080", "k", http=_FakeHttp(200, {"config": {"misc": {"cache_limit": "128M"}}}))
        self.assertTrue(sab_cfg_ok.set_misc_config("cache_limit", "128M"))
        sab_cfg_err = DownloaderClient("http://sab.invalid:8080", "k", http=_FakeHttp(200, {"status": False, "error": "bad"}))
        self.assertFalse(sab_cfg_err.set_misc_config("cache_limit", "128M"))
        sab_cfg_empty = DownloaderClient("http://sab.invalid:8080", "k", http=_FakeHttp(200, {}))
        self.assertFalse(sab_cfg_empty.set_misc_config("cache_limit", "128M"))

        http_m = _FakeHttp(200, [{"id": 1}])
        m = MaintainerrClient("http://maintainerr.invalid:6246", http=http_m)
        self.assertEqual(m.collections(), [{"id": 1}])
        self.assertTrue(http_m.calls[0][1].endswith("/api/collections"))


class TestSeasonQuarantineSafety(unittest.TestCase):
    def _setup_fixture(self, td: str):
        root = Path(td)
        media = root / "media"
        quar = root / "quarantine"
        s1_dir = media / "tv" / "Example Show" / "Season 01"
        s2_dir = media / "tv" / "Example Show" / "Season 02"
        s1_dir.mkdir(parents=True)
        s2_dir.mkdir(parents=True)
        quar.mkdir(parents=True)
        f1 = s1_dir / "Example.Show.S01E01.mkv"
        f2 = s1_dir / "Example.Show.S01E02.mkv"
        f3 = s2_dir / "Example.Show.S02E01.mkv"
        f1.write_bytes(b"A" * 100)
        f2.write_bytes(b"B" * 200)
        f3.write_bytes(b"C" * 300)

        old_dt = "2024-01-01T00:00:00Z"
        now_dt = datetime.datetime(2025, 6, 1, tzinfo=datetime.timezone.utc)
        series = [{"id": 10, "title": "Example Show", "tags": [], "tvdbId": 1001}]
        episodes = {
            10: [
                {"id": 1, "seriesId": 10, "seasonNumber": 1, "hasFile": True, "episodeFileId": 101},
                {"id": 2, "seriesId": 10, "seasonNumber": 1, "hasFile": True, "episodeFileId": 102},
                {"id": 3, "seriesId": 10, "seasonNumber": 2, "hasFile": True, "episodeFileId": 201},
            ]
        }
        ep_files = {
            10: [
                {"id": 101, "path": str(f1), "dateAdded": old_dt},
                {"id": 102, "path": str(f2), "dateAdded": old_dt},
                {"id": 201, "path": str(f3), "dateAdded": old_dt},
            ]
        }
        settings = SyncSettings(
            media_dir=str(media),
            retention_min_days=30,
            storage_stage1_trigger_pct=80.0,
            storage_stage1_target_pct=75.0,
        )
        return media, quar, f1, f2, f3, series, episodes, ep_files, settings, now_dt

    def test_full_quarantine_restore_idempotency_and_separate_purge_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, quar, f1, f2, f3, series, eps, efs, settings, now_dt = self._setup_fixture(td)
            sonarr = _FakeSonarr(series, eps, efs)
            jf = _FakeJellyfin()
            guard = _FakeGuard(True)
            journal: list[dict] = []
            events: list[str] = []

            def _persist(j):
                events.append("journal_saved")
                return len(j) > 0

            # Preview first (dry-run default)
            prev = run_season_quarantine_task(
                sonarr=sonarr, jellyfin=jf, guard=guard, settings=settings, quarantine_dir=str(quar),
                total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(),
                apply_actions=False, now_dt=now_dt, now_epoch=1000.0,
            )
            self.assertTrue(prev["ok"] and prev["dry_run"])
            self.assertEqual(len(prev["proposals"]), 1)
            self.assertEqual(prev["proposals"][0]["season_number"], 1)  # latest season 2 protected!
            self.assertTrue(f1.is_file() and f2.is_file() and f3.is_file())

            plan_hash = prev["plan_sha256"]
            self.assertTrue(plan_hash)

            # Wrong hash blocked
            bad = run_season_quarantine_task(
                sonarr=sonarr, jellyfin=jf, guard=guard, settings=settings, quarantine_dir=str(quar),
                total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(),
                confirm_hash="deadbeef", apply_actions=True, now_dt=now_dt, now_epoch=1005.0,
            )
            self.assertTrue(bad["blocked"] and bad["reason"] == "confirm_hash_mismatch")
            self.assertTrue(f1.is_file())

            # Confirmed apply moves season 1 atomically, persists 0600 manifest & journal BEFORE rename
            real_rename = os.rename

            def _spy_rename(src, dst):
                events.append("rename")
                return real_rename(src, dst)

            with mock.patch("toolkit.sync_season_quarantine.os.rename", side_effect=_spy_rename):
                app = run_season_quarantine_task(
                    sonarr=sonarr, jellyfin=jf, guard=guard, settings=settings, quarantine_dir=str(quar),
                    total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(),
                    confirm_hash=plan_hash, apply_actions=True, journal=journal,
                    persist_journal_fn=_persist, now_dt=now_dt, now_epoch=1010.0,
                )
            self.assertTrue(app["ok"] and not app["partial_failure"], app)
            self.assertEqual(events[0], "journal_saved")
            self.assertIn("rename", events[1:])
            self.assertFalse(f1.exists() or f2.exists())
            self.assertTrue(f3.is_file())  # latest season untouched!
            self.assertEqual(sonarr.commands, [{"name": "RescanSeries", "seriesId": 10}])
            self.assertEqual(jf.refreshed, 1)
            manifest_path = Path(app["manifest_path"])
            self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)

            # True reversible restore via CLI dry-run then apply
            self.assertEqual(season_quarantine.main(["--manifest", str(manifest_path), "--action", "restore"]), 0)
            self.assertFalse(f1.exists())
            self.assertEqual(season_quarantine.main(["--manifest", str(manifest_path), "--action", "restore", "--apply"]), 0)
            self.assertEqual(f1.read_bytes(), b"A" * 100)
            self.assertEqual(f2.read_bytes(), b"B" * 200)
            # Idempotent restore re-run
            again = restore_quarantined_season(manifest_path, apply_actions=True)
            self.assertTrue(again["ok"] and len(again["skipped"]) == 2 and again["restored"] == [])

            # Re-quarantine to test separate purge opt-in + hash gate
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            app2 = run_season_quarantine_task(
                sonarr=sonarr, jellyfin=jf, guard=guard, settings=settings, quarantine_dir=str(quar),
                total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(),
                confirm_hash=plan_hash, apply_actions=True, now_dt=now_dt, now_epoch=1020.0,
            )
            self.assertTrue(app2["ok"])
            q_sibling = Path(app2["manifest_path"]).parent / "keep-sibling.txt"
            q_sibling.write_text("unrelated", encoding="utf-8")

            # Purge blocked without purge_enabled=True
            p_off = purge_quarantined_season(manifest_path, purge_enabled=False, confirm_hash=manifest["purge_plan_sha256"], apply_actions=True)
            self.assertTrue(p_off["blocked"] and p_off["reason"] == "purge_opt_in_disabled")

            # Purge blocked with wrong hash
            p_bad = purge_quarantined_season(manifest_path, purge_enabled=True, confirm_hash="wrong", apply_actions=True)
            self.assertTrue(p_bad["blocked"] and p_bad["reason"] == "purge_confirm_hash_mismatch")

            # Valid purge unlinks ONLY manifest-listed files (no rmtree!)
            with mock.patch.dict(os.environ, {"MEDIA_SYNC_SEASON_QUARANTINE_PURGE_ENABLED": "true"}):
                rc = season_quarantine.main([
                    "--manifest", str(manifest_path), "--action", "purge",
                    "--confirm-hash", manifest["purge_plan_sha256"], "--apply",
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(q_sibling.is_file())
            self.assertTrue(manifest_path.is_file())
            self.assertEqual(len([p for p in manifest_path.parent.glob("*.mkv")]), 0)

    def test_negative_guards_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, quar, f1, f2, f3, series, eps, efs, settings, now_dt = self._setup_fixture(td)
            guard = _FakeGuard(True)

            # 1. Missing active queue -> fail closed
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=None, now_dt=now_dt,
            )
            self.assertTrue(r["blocked"] and r["reason"] == "active_queue_unavailable")

            # 2. Disk usage below stage trigger -> 0 proposals
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=50,
                current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertTrue(r["ok"] and r["proposals"] == [])

            # 3. Single-season series protected
            eps_single = {10: [e for e in eps[10] if e["seasonNumber"] == 1]}
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps_single, efs), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertEqual(r["proposals"], [])

            # 4. Missing dateAdded even with old airDateUtc -> fail closed!
            efs_no_date = {10: [{**ef, "dateAdded": ""} if ef["id"] == 101 else ef for ef in efs[10]]}
            eps_old_air = {10: [{**e, "airDateUtc": "2020-01-01T00:00:00Z"} for e in eps[10]]}
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps_old_air, efs_no_date), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertEqual(r["proposals"], [])

            # 5. Second non-service user favorite protects season
            jf_fav = _FakeJellyfin(ep_favs={"u2": [{"Id": "ep-fav-1", "SeriesName": "Example Show"}]})
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=jf_fav, guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertEqual(r["proposals"], [])

            # 6. Unavailable favorites API fails closed
            jf_fail = _FakeJellyfin()
            jf_fail.favs_fail = True
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=jf_fail, guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertTrue(r["blocked"] and r["reason"] == "jellyfin_favorites_unavailable")

            # 7. Active playback session matching SeriesName protects series
            jf_play = _FakeJellyfin(sessions=[{"NowPlayingItem": {"Name": "Pilot", "SeriesName": "Example Show"}}])
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=jf_play, guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertEqual(r["proposals"], [])

            # 8. Active download term protects series
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms={"Example.Show.S03E01.1080p.WEB"}, now_dt=now_dt,
            )
            self.assertEqual(r["proposals"], [])

            # 9. Keep tag protects series
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr([{**series[0], "tags": [7]}], eps, efs, tags={7: "keep"}),
                jellyfin=_FakeJellyfin(), guard=guard, settings=settings, quarantine_dir=str(quar),
                total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertEqual(r["proposals"], [])

            # 10. Overlapping quarantine_dir rejected
            overlap = media / "quarantine"
            overlap.mkdir()
            r = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(overlap), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertTrue(r["blocked"] and r["reason"] == "quarantine_and_media_dirs_must_not_overlap")

            # 11. Plan expiry & journal persist failure abort with 0 moves
            seen: dict[str, float] = {}
            prev = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), plan_seen=seen, now_dt=now_dt, now_epoch=100.0,
            )
            exp = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), confirm_hash=prev["plan_sha256"],
                apply_actions=True, plan_seen=seen, plan_max_age_sec=60.0, now_dt=now_dt, now_epoch=200.0,
            )
            self.assertTrue(exp["blocked"] and exp["reason"] == "plan_expired")

            jp = run_season_quarantine_task(
                sonarr=_FakeSonarr(series, eps, efs), jellyfin=_FakeJellyfin(), guard=guard,
                settings=settings, quarantine_dir=str(quar), total_bytes=100, used_bytes=85,
                current_stage=0, active_terms=set(), confirm_hash=prev["plan_sha256"],
                apply_actions=True, persist_journal_fn=lambda _j: False, now_dt=now_dt, now_epoch=200.0,
            )
            self.assertTrue(jp["blocked"] and jp["reason"] == "journal_persist_failed")
            self.assertTrue(f1.is_file() and f2.is_file())

    def test_drift_partial_failure_resume_and_symlink_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, quar, f1, f2, _f3, series, eps, efs, settings, now_dt = self._setup_fixture(td)
            sonarr = _FakeSonarr(series, eps, efs)
            jf = _FakeJellyfin()
            guard = _FakeGuard(True)
            prev = run_season_quarantine_task(
                sonarr=sonarr, jellyfin=jf, guard=guard, settings=settings, quarantine_dir=str(quar),
                total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(), now_dt=now_dt, now_epoch=100.0,
            )
            plan_hash = prev["plan_sha256"]

            # Drift BETWEEN initial plan build and pre-move re-check (via guard call #2)
            guard_calls = {"n": 0}

            class _DriftingGuard:
                def verify_integrity(self):
                    guard_calls["n"] += 1
                    if guard_calls["n"] == 2:
                        f1.write_bytes(b"X" * 150)
                    return True, []

            drifted = run_season_quarantine_task(
                sonarr=sonarr, jellyfin=jf, guard=_DriftingGuard(), settings=settings, quarantine_dir=str(quar),
                total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(),
                confirm_hash=plan_hash, apply_actions=True, now_dt=now_dt, now_epoch=105.0,
            )
            self.assertTrue(drifted["blocked"] and drifted["reason"] == "state_drifted_before_move", drifted)
            f1.write_bytes(b"A" * 100)  # restore original size

            # Partial failure on file 2 -> resume finishes file 2 cleanly
            real_rename = os.rename
            calls = {"n": 0}

            def _flaky_rename(src, dst):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("simulated rename failure")
                return real_rename(src, dst)

            with mock.patch("toolkit.sync_season_quarantine.os.rename", side_effect=_flaky_rename):
                part = run_season_quarantine_task(
                    sonarr=sonarr, jellyfin=jf, guard=guard, settings=settings, quarantine_dir=str(quar),
                    total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(),
                    confirm_hash=plan_hash, apply_actions=True, now_dt=now_dt, now_epoch=110.0,
                )
            self.assertFalse(part["ok"])
            self.assertTrue(part["partial_failure"])
            self.assertFalse(f1.exists())
            self.assertTrue(f2.is_file())

            mpath = Path(part["manifest_path"])
            resumed = resume_quarantined_season(mpath, apply_actions=True)
            self.assertTrue(resumed["ok"])
            self.assertEqual(len(resumed["skipped"]), 1)
            self.assertEqual(len(resumed["quarantined"]), 1)
            self.assertFalse(f2.exists())

            # Restore refuses overwriting an existing file conflict
            f1.write_bytes(b"NEW-USER-FILE")
            conf = restore_quarantined_season(mpath, apply_actions=True)
            self.assertFalse(conf["ok"])
            self.assertEqual(f1.read_bytes(), b"NEW-USER-FILE")

            # Outside manifest rejected
            outside = Path(td) / "manifest.json"
            outside.write_text(mpath.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertFalse(restore_quarantined_season(outside, apply_actions=True)["ok"])
            self.assertTrue(purge_quarantined_season(outside, purge_enabled=True, confirm_hash="x", apply_actions=True)["blocked"])

            # Symlink quarantine dir rejected
            sym_q = Path(td) / "sym_q"
            sym_q.symlink_to(quar)
            sr = run_season_quarantine_task(
                sonarr=sonarr, jellyfin=jf, guard=guard, settings=settings, quarantine_dir=str(sym_q),
                total_bytes=100, used_bytes=85, current_stage=0, active_terms=set(), now_dt=now_dt,
            )
            self.assertTrue(sr["blocked"] and sr["reason"] == "quarantine_dir_missing_or_symlink")

    def test_daemon_shutdown_restores_owned_throttle_and_pause_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            s = SyncSettings(
                data_dir=td,
                media_dir=td,
                state_file=str(Path(td) / "state.json"),
                sabnzbd_url="http://sab.invalid:8080",
                sabnzbd_key="k",
                dry_run=False,
                sab_throttle_enabled=True,
                season_quarantine_auto_resume_sab=True,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            rt.sab = mock.Mock(configured=True)
            rt.sab.set_speedlimit.return_value = True
            rt.sab.resume.return_value = True

            # Not paused by daemon & unlimited -> NO calls!
            rt._throttle_tier = TIER_UNLIMITED
            rt._paused_by_daemon = False
            out0 = rt.shutdown()
            self.assertEqual(out0, {"throttle_restored": False, "downloader_resumed": False})
            rt.sab.set_speedlimit.assert_not_called()
            rt.sab.resume.assert_not_called()

            # Owned throttle + owned pause -> BOTH restored!
            rt._throttle_tier = TIER_MODERATE
            rt._paused_by_daemon = True
            out1 = rt.shutdown()
            self.assertEqual(out1, {"throttle_restored": True, "downloader_resumed": True})
            rt.sab.set_speedlimit.assert_called_once_with("0")
            rt.sab.resume.assert_called_once_with()
            self.assertEqual(rt._throttle_tier, TIER_UNLIMITED)
            self.assertFalse(rt._paused_by_daemon)


if __name__ == "__main__":
    unittest.main()
