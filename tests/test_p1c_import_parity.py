"""Regression tests for P1-C: auto/orphan/force import parity, category descent, multi-file TV, specials, and safety guards."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
from toolkit import media_check  # noqa: E402
from toolkit.media_titles import is_multi_episode_text  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_media_ops import ImportClaimTracker, has_fatal_import_rejection  # noqa: E402
from toolkit.sync_tasks import (  # noqa: E402
    INTEGRITY_BLOCKED_MARKER,
    _build_import_file_metadata,
    _default_quality_for_hint,
    _is_integrity_blocked,
    _rejection_text,
    run_auto_import_task,
    run_force_import_task,
    run_orphan_alias_import_task,
)


class _ImportStub:
    def __init__(
        self,
        *,
        cands: list[dict] | None = None,
        episodes: list[dict] | None = None,
        movie_by_id: dict[int, dict] | None = None,
        ep_by_id: dict[int, dict] | None = None,
        post_ok: bool = True,
    ) -> None:
        self.configured = True
        self._cands = cands if cands is not None else []
        self._episodes = episodes if episodes is not None else []
        self._movie_by_id = movie_by_id or {}
        self._ep_by_id = ep_by_id or {}
        self.post_ok = post_ok
        self.commands: list[dict] = []
        self.removed: list[int] = []
        self.queue_calls: list[bool] = []

    def queue(self, *, include_details: bool = False, **_kw):
        self.queue_calls.append(include_details)
        return []

    def library(self, _ep, **_kw):
        return []

    def tags(self, **_kw):
        return {}

    def manual_import_candidates(self, _path: str):
        return self._cands

    def episodes(self, _series_id: int):
        return self._episodes

    def episode(self, ep_id: int):
        return self._ep_by_id.get(ep_id, {"id": ep_id, "hasFile": False})

    def movie(self, movie_id: int):
        return self._movie_by_id.get(movie_id, {"id": movie_id, "hasFile": False})

    def post_command(self, cmd: dict) -> bool:
        self.commands.append(cmd)
        return self.post_ok

    def remove_queue_item(self, qid, **_kw) -> bool:
        self.removed.append(int(qid))
        return True


class TestP1CImportParity(unittest.TestCase):
    def test_media_sync_skips_blocked_marker_deep_in_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "complete"
            pack = base / "tv" / "Blocked.Show.Pack"
            nested = pack / "Season 01"
            nested.mkdir(parents=True)
            ep_file = nested / "Blocked.Show.S01E01.mkv"
            ep_file.write_bytes(b"v" * 1024)
            (pack / INTEGRITY_BLOCKED_MARKER).write_text('{"status":"truncated"}', encoding="utf-8")

            self.assertTrue(_is_integrity_blocked(str(pack), stop_at=base))
            self.assertTrue(_is_integrity_blocked(str(ep_file), stop_at=base))
            self.assertTrue(_is_integrity_blocked(str(ep_file)))

            cli = _ImportStub(cands=[{"path": str(ep_file), "size": 60 * 1024 * 1024, "episodes": [{"id": 1}]}], episodes=[{"id": 1, "seasonNumber": 1, "episodeNumber": 1}])
            r_auto = run_auto_import_task(
                app_name="sonarr",
                client=cli,
                queue_records=[{"trackedDownloadStatus": "ok", "trackedDownloadState": "importPending", "outputPath": str(nested)}],
                mount_ok=True,
                apply_actions=True,
            )
            r_force = run_force_import_task(
                app_name="sonarr",
                client=cli,
                queue_records=[{"id": 1, "seriesId": 5, "title": "Blocked.Show.S01E01", "trackedDownloadState": "importBlocked", "outputPath": str(nested)}],
                downloads_dir=str(base),
                mount_ok=True,
                apply_actions=True,
                min_size_mb=1.0,
            )
            r_orphan = run_orphan_alias_import_task(
                app_name="sonarr",
                client=cli,
                library_items=[{"id": 5, "title": "Blocked Show Pack"}],
                active_titles=set(),
                downloads_dir=str(base),
                mount_ok=True,
                now=10**10,
                settle_sec=0.0,
                min_size_mb=1.0,
                apply_actions=True,
            )
            self.assertEqual(r_auto["proposals"], [])
            self.assertEqual(r_force["proposals"], [])
            self.assertEqual(r_orphan["proposals"], [])
            self.assertEqual(cli.commands, [])

            # Marker placed ABOVE stop_at (outside download root) does not falsely block clean folders below base.
            clean_dir = base / "tv" / "Clean.Show"
            clean_dir.mkdir(parents=True)
            clean_ep = clean_dir / "Clean.Show.S01E01.mkv"
            clean_ep.write_bytes(b"v" * 1024)
            (Path(td) / INTEGRITY_BLOCKED_MARKER).write_text("{}", encoding="utf-8")
            self.assertFalse(_is_integrity_blocked(str(clean_ep), stop_at=base))

    def test_auto_import_fail_closed_when_sab_queue_none(self) -> None:
        cli = _ImportStub()
        r_direct = run_auto_import_task(
            app_name="sonarr",
            client=cli,
            queue_records=[{"trackedDownloadStatus": "ok", "trackedDownloadState": "importPending", "outputPath": "/tmp/x"}],
            mount_ok=True,
            apply_actions=True,
            sab_queue=None,
            require_sab_queue=True,
        )
        self.assertTrue(r_direct["blocked"])
        self.assertEqual(r_direct["reason"], "sabnzbd queue unavailable")
        self.assertEqual(cli.commands, [])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".mount_ok").write_text("ok\n", encoding="utf-8")
            s = SyncSettings(
                data_dir=str(root), media_dir=str(root), downloads_dir=str(root),
                require_separate_device=False, state_file=str(root / "st.json"), heartbeat_file=str(root / "hb"),
                sonarr_url="http://127.0.0.1:8989", sonarr_key="sk",
                sabnzbd_url="http://127.0.0.1:8080", sabnzbd_key="sbk",
                dry_run=False, enable_auto_import=True,
            )
            rt = media_sync.MediaSyncRuntime(s, apply=True)
            rt.sonarr = _ImportStub()  # type: ignore[assignment]
            rt.sab = mock.Mock(configured=True)
            rt.sab.queue.return_value = None
            rt.sab.get_misc_config.return_value = {}
            out = rt.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
            self.assertTrue(out["tasks"]["auto_import_sonarr"]["blocked"])
            self.assertEqual(rt.sonarr.commands, [])  # type: ignore[attr-defined]

    def test_media_sync_requests_queue_details_for_force_import_and_sab_control(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".mount_ok").write_text("ok\n", encoding="utf-8")
            base_kw = dict(
                data_dir=str(root), media_dir=str(root), downloads_dir=str(root),
                require_separate_device=False, state_file=str(root / "st.json"), heartbeat_file=str(root / "hb"),
                sonarr_url="http://127.0.0.1:8989", sonarr_key="sk",
                radarr_url="http://127.0.0.1:7878", radarr_key="rk",
                sabnzbd_url="http://127.0.0.1:8080", sabnzbd_key="sbk",
                dry_run=True,
            )

            rt_plain = media_sync.MediaSyncRuntime(SyncSettings(**base_kw), apply=False)
            son_plain = _ImportStub()
            rad_plain = _ImportStub()
            rt_plain.sonarr, rt_plain.radarr = son_plain, rad_plain  # type: ignore[assignment]
            rt_plain.sab = mock.Mock(configured=True)
            rt_plain.sab.queue.return_value = {"slots": []}
            rt_plain.sab.get_misc_config.return_value = {}
            rt_plain.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
            self.assertEqual(son_plain.queue_calls, [False])
            self.assertEqual(rad_plain.queue_calls, [False])

            for flag in ("enable_force_import", "enable_sab_queue_control"):
                rt_det = media_sync.MediaSyncRuntime(SyncSettings(**base_kw, **{flag: True}), apply=False)
                son_det = _ImportStub()
                rad_det = _ImportStub()
                rt_det.sonarr, rt_det.radarr = son_det, rad_det  # type: ignore[assignment]
                rt_det.sab = mock.Mock(configured=True)
                rt_det.sab.queue.return_value = {"slots": []}
                rt_det.sab.get_misc_config.return_value = {}
                rt_det.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
                self.assertEqual(son_det.queue_calls, [True], flag)
                self.assertEqual(rad_det.queue_calls, [True], flag)

    def test_orphan_import_category_descent_multifile_tv_and_specials(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "complete"
            mv_dir = base / "movies" / "Example.Movie.2025.2160p"
            tv_pack = base / "tv" / "Harbor.Show.S01"
            s01 = tv_pack / "Season 01"
            mv_dir.mkdir(parents=True)
            s01.mkdir(parents=True)
            mv_file = mv_dir / "Example.Movie.2025.2160p.WEB-DL.mkv"
            ep1 = s01 / "Harbor.Show.S01E01.German.DL.1080p.WEB-DL.mkv"
            ep2 = s01 / "Harbor.Show.S01E02.1080p.WEB-DL.mkv"
            ep0 = s01 / "Harbor.Show.S00E00.mkv"
            for f in (mv_file, ep1, ep2, ep0):
                f.write_bytes(b"v" * 2048)

            # Movie orphan seen ONLY by radarr (never sonarr, never matching literal "movies" dir)
            rad_cli = _ImportStub(cands=[{"path": str(mv_file), "size": 200 * 1024**2, "rejections": [{"reason": "Unknown Movie"}]}])
            son_cli = _ImportStub(
                cands=[
                    {"path": str(ep1), "size": 200 * 1024**2, "releaseGroup": "GRP1", "rejections": ["Unknown Series"]},
                    {"path": str(ep2), "size": 200 * 1024**2, "rejections": []},
                    {"path": str(ep0), "size": 200 * 1024**2, "rejections": []},
                ],
                episodes=[
                    {"id": 100, "seasonNumber": 0, "episodeNumber": 0},
                    {"id": 101, "seasonNumber": 1, "episodeNumber": 1},
                    {"id": 102, "seasonNumber": 1, "episodeNumber": 2},
                ],
            )
            now = 10**10

            # Cross-category isolation: sonarr ignores complete/movies; radarr ignores complete/tv
            r_mv_by_son = run_orphan_alias_import_task(
                app_name="sonarr", client=son_cli, library_items=[{"id": 1, "title": "Example Movie"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=now, settle_sec=0.0, min_size_mb=1.0,
            )
            self.assertEqual(r_mv_by_son["proposals"], [])
            r_tv_by_rad = run_orphan_alias_import_task(
                app_name="radarr", client=rad_cli, library_items=[{"id": 2, "title": "Harbor Show"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=now, settle_sec=0.0, min_size_mb=1.0,
            )
            self.assertEqual(r_tv_by_rad["proposals"], [])

            # Movie import with 2160p WEB-DL fallback (English, NOT German because WEB-DL != DL)
            r_mv = run_orphan_alias_import_task(
                app_name="radarr", client=rad_cli, library_items=[{"id": 20, "title": "Example Movie"}, {"id": 99, "title": "Movies"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=now, settle_sec=0.0, min_size_mb=1.0, apply_actions=True,
            )
            self.assertEqual(len(r_mv["applied"]), 1)
            mf = rad_cli.commands[0]["files"][0]
            self.assertEqual(mf["movieId"], 20)
            self.assertEqual(mf["quality"]["quality"]["resolution"], 2160)
            self.assertEqual(mf["languages"], [{"id": 1, "name": "English"}])

            # Dry-run TV multi-file pack proposes 3 files, sends 0 commands, releases claims
            claims = ImportClaimTracker(ttl_sec=180.0)
            recent: dict[str, float] = {}
            r_dry = run_orphan_alias_import_task(
                app_name="sonarr", client=son_cli, library_items=[{"id": 7, "title": "Harbor Show"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=now, settle_sec=0.0, min_size_mb=1.0,
                claims=claims, recent_imports=recent, apply_actions=False,
            )
            self.assertEqual(r_dry["proposals"][0]["files"], 3)
            self.assertEqual(son_cli.commands, [])
            self.assertFalse(claims.is_claimed(str(ep1), now=now))

            # Failed post_command releases all claimed paths
            son_cli.post_ok = False
            r_fail = run_orphan_alias_import_task(
                app_name="sonarr", client=son_cli, library_items=[{"id": 7, "title": "Harbor Show"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=now, settle_sec=0.0, min_size_mb=1.0,
                claims=claims, recent_imports=recent, apply_actions=True,
            )
            self.assertFalse(r_fail["ok"])
            self.assertFalse(claims.is_claimed(str(ep1), now=now))
            self.assertEqual(recent, {})

            # Apply succeeds: German.DL -> German+English + releaseGroup; WEB-DL -> English; S00E00 -> unlabeled quality={}
            son_cli.post_ok = True
            son_cli.commands.clear()
            r_ok = run_orphan_alias_import_task(
                app_name="sonarr", client=son_cli, library_items=[{"id": 7, "title": "Harbor Show"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=now, settle_sec=0.0, min_size_mb=1.0,
                claims=claims, recent_imports=recent, apply_actions=True,
            )
            self.assertEqual(r_ok["applied"][0]["files"], 3)
            by_name = {Path(f["path"]).name: f for f in son_cli.commands[0]["files"]}
            self.assertEqual(by_name[ep1.name]["episodeIds"], [101])
            self.assertEqual(by_name[ep1.name]["languages"][0]["name"], "German")
            self.assertEqual(by_name[ep1.name]["releaseGroup"], "GRP1")
            self.assertEqual(by_name[ep1.name]["quality"]["quality"]["resolution"], 1080)
            self.assertEqual(by_name[ep2.name]["episodeIds"], [102])
            self.assertEqual(by_name[ep2.name]["languages"], [{"id": 1, "name": "English"}])
            self.assertEqual(by_name[ep0.name]["episodeIds"], [100])
            self.assertEqual(by_name[ep0.name]["quality"], {})

            # Repeat within cooldown sends zero duplicate commands
            son_cli.commands.clear()
            r_rep = run_orphan_alias_import_task(
                app_name="sonarr", client=son_cli, library_items=[{"id": 7, "title": "Harbor Show"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=now + 30.0, settle_sec=0.0, min_size_mb=1.0,
                claims=claims, recent_imports=recent, apply_actions=True,
            )
            self.assertEqual(r_rep["applied"], [])
            self.assertEqual(son_cli.commands, [])

    def test_ambiguous_multi_episode_and_duplicate_files_fail_closed(self) -> None:
        self.assertTrue(is_multi_episode_text("Show.S01E01E02.1080p.mkv"))
        self.assertTrue(is_multi_episode_text("Show.S01E01-E02.1080p.mkv"))
        self.assertTrue(is_multi_episode_text("Show.S01E01-02.1080p.mkv"))
        self.assertFalse(is_multi_episode_text("Show.S01E01.1080p.mkv"))
        self.assertFalse(is_multi_episode_text("Show.S01E01.2026.WEB-DL.mkv"))

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "complete"
            pack = base / "tv" / "Ambig.Show"
            pack.mkdir(parents=True)
            f_multi = pack / "Ambig.Show.S01E01E02.1080p.mkv"
            f_dup_a = pack / "Ambig.Show.S01E03.a.mkv"
            f_dup_b = pack / "Ambig.Show.S01E03.b.mkv"
            for f in (f_multi, f_dup_a, f_dup_b):
                f.write_bytes(b"v" * 1024)

            eps = [
                {"id": 1, "seasonNumber": 1, "episodeNumber": 1},
                {"id": 2, "seasonNumber": 1, "episodeNumber": 2},
                {"id": 3, "seasonNumber": 1, "episodeNumber": 3},
            ]
            cli_multi = _ImportStub(cands=[{"path": str(f_multi), "size": 200 * 1024**2, "rejections": []}], episodes=eps)
            r_multi = run_orphan_alias_import_task(
                app_name="sonarr", client=cli_multi, library_items=[{"id": 1, "title": "Ambig Show"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=10**10, settle_sec=0.0, min_size_mb=1.0, apply_actions=True,
            )
            self.assertEqual(r_multi["applied"], [])

            cli_dup = _ImportStub(
                cands=[
                    {"path": str(f_dup_a), "size": 200 * 1024**2, "episodes": [{"id": 3}], "rejections": []},
                    {"path": str(f_dup_b), "size": 200 * 1024**2, "episodes": [{"id": 3}], "rejections": []},
                ],
                episodes=eps,
            )
            r_dup = run_orphan_alias_import_task(
                app_name="sonarr", client=cli_dup, library_items=[{"id": 1, "title": "Ambig Show"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=10**10, settle_sec=0.0, min_size_mb=1.0, apply_actions=True,
            )
            self.assertEqual(r_dup["applied"], [])

            # Force import Radarr with 2 valid movies refuses to guess
            mv_dir = base / "movies" / "Two.Movies"
            mv_dir.mkdir(parents=True)
            m1, m2 = mv_dir / "a.mkv", mv_dir / "b.mkv"
            m1.write_bytes(b"v" * 1024)
            m2.write_bytes(b"v" * 1024)
            rad_cli = _ImportStub(cands=[
                {"path": str(m1), "size": 200 * 1024**2, "movie": {"id": 9}, "rejections": []},
                {"path": str(m2), "size": 200 * 1024**2, "movie": {"id": 9}, "rejections": []},
            ])
            r_rad_amb = run_force_import_task(
                app_name="radarr", client=rad_cli,
                queue_records=[{"id": 9, "movieId": 9, "title": "Two Movies", "trackedDownloadState": "importBlocked", "outputPath": str(mv_dir)}],
                downloads_dir=str(base), mount_ok=True, apply_actions=True, min_size_mb=1.0,
            )
            self.assertEqual(r_rad_amb["applied"], [])

    def test_force_import_radarr_key_isolated_from_sonarr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mv_dir = base / "Film.2024"
            mv_dir.mkdir()
            mv_file = mv_dir / "Film.2024.1080p.mkv"
            mv_file.write_bytes(b"v" * 1024)
            in_flight = {"sonarr:102": {"queue_id": 102, "episode_id": 1, "first_seen": 100.0, "title": "S", "paths": []}}
            rad_cli = _ImportStub(
                cands=[{"path": str(mv_file), "size": 200 * 1024**2, "movie": {"id": 55}, "rejections": []}],
                movie_by_id={55: {"id": 55, "hasFile": False}},
            )
            rec = {"id": 102, "movieId": 55, "title": "Film.2024", "outputPath": str(mv_dir), "trackedDownloadState": "importBlocked"}
            res = run_force_import_task(
                app_name="radarr", client=rad_cli, queue_records=[rec], downloads_dir=str(base),
                mount_ok=True, apply_actions=True, min_size_mb=1.0, in_flight=in_flight, now=110.0,
            )
            self.assertEqual(len(res["applied"]), 1)
            self.assertIn("sonarr:102", in_flight)
            self.assertIn("radarr:102", in_flight)

    def test_force_import_filters_multi_episode_and_allows_specials(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pack = base / "pack"
            pack.mkdir()
            s00 = pack / "Show.S00E00.mkv"
            s01 = pack / "Show.S01E02.mkv"
            s00.write_bytes(b"v" * 1024)
            s01.write_bytes(b"v" * 1024)
            son_cli = _ImportStub(
                cands=[
                    {"path": str(s00), "size": 200 * 1024**2, "rejections": [{"reason": "Unknown Series"}]},
                    {"path": str(s01), "size": 200 * 1024**2, "rejections": []},
                ],
                episodes=[{"id": 500, "seasonNumber": 0, "episodeNumber": 0, "hasFile": False}],
            )
            rec = {
                "id": 42, "seriesId": 1, "title": "Show.S00E00.1080p",
                "outputPath": str(pack), "trackedDownloadState": "importBlocked",
                "episode": {"seasonNumber": 0, "episodeNumber": 0},
            }
            res = run_force_import_task(
                app_name="sonarr", client=son_cli, queue_records=[rec], downloads_dir=str(base),
                mount_ok=True, apply_actions=True, min_size_mb=1.0,
            )
            self.assertEqual(len(res["applied"]), 1)
            self.assertEqual(len(son_cli.commands[0]["files"]), 1)
            picked = son_cli.commands[0]["files"][0]
            self.assertTrue(picked["path"].endswith("Show.S00E00.mkv"))
            self.assertEqual(picked["episodeIds"], [500])

            # Sample rejection is still rejected even when it is the only file
            son_sample = _ImportStub(
                cands=[{"path": str(s00), "size": 200 * 1024**2, "rejections": [{"reason": "Sample file"}]}],
                episodes=[{"id": 500, "seasonNumber": 0, "episodeNumber": 0, "hasFile": False}],
            )
            r_sample = run_force_import_task(
                app_name="sonarr", client=son_sample, queue_records=[rec], downloads_dir=str(base),
                mount_ok=True, apply_actions=True, min_size_mb=1.0,
            )
            self.assertEqual(r_sample["applied"], [])

            # Multi-file TV pack (no single target episode on queue record) imports distinct episodes
            p1, p2 = pack / "Show.S01E01.mkv", pack / "Show.S01E03.mkv"
            p1.write_bytes(b"v" * 1024)
            p2.write_bytes(b"v" * 1024)
            son_pack = _ImportStub(
                cands=[
                    {"path": str(p1), "size": 200 * 1024**2, "rejections": ["Unknown Series"]},
                    {"path": str(p2), "size": 200 * 1024**2, "rejections": []},
                ],
                episodes=[
                    {"id": 501, "seasonNumber": 1, "episodeNumber": 1},
                    {"id": 503, "seasonNumber": 1, "episodeNumber": 3},
                ],
            )
            r_pack = run_force_import_task(
                app_name="sonarr", client=son_pack,
                queue_records=[{"id": 43, "seriesId": 1, "title": "Show.S01.1080p", "outputPath": str(pack), "trackedDownloadState": "importBlocked"}],
                downloads_dir=str(base), mount_ok=True, apply_actions=True, min_size_mb=1.0,
            )
            self.assertEqual(len(r_pack["applied"]), 1)
            self.assertEqual([f["episodeIds"] for f in son_pack.commands[0]["files"]], [[501], [503]])

    def test_sample_and_junk_detection(self) -> None:
        self.assertTrue(media_check.is_junk_path("/dl/tv/Show/sample-show.mkv"))
        self.assertTrue(media_check.is_junk_path("/dl/tv/Show/Sample/ep.mkv"))
        self.assertTrue(media_check.is_junk_path("/dl/tv/_FAILED_Show/ep.mkv"))
        self.assertFalse(media_check.is_junk_path("/media/tv/Bulletproof (2018)/Bulletproof.S01E01.mkv"))

        self.assertTrue(has_fatal_import_rejection(_rejection_text([{"reason": "Sample file"}])))
        self.assertTrue(has_fatal_import_rejection(_rejection_text(["Video stream appears corrupt"])))
        self.assertFalse(has_fatal_import_rejection(_rejection_text([{"reason": "Unknown Series"}])))

        with tempfile.TemporaryDirectory() as tmp:
            vid = os.path.join(tmp, "Show.S01E01.mkv")
            with open(vid, "wb") as fh:
                fh.write(b"nonsparse" * 8)
                fh.truncate(150 * 1024 * 1024)
            with mock.patch("toolkit.media_check.shutil.which", return_value="/usr/bin/ffprobe"):
                with mock.patch(
                    "toolkit.media_check.probe_media_file",
                    return_value={"format": {"duration": "50.1"}, "streams": [{"codec_type": "video", "width": 1920, "height": 1080}]},
                ):
                    ok, reason = media_check.validate_video_file(vid, media_type="tv", expected_runtime_min=27)
                    self.assertFalse(ok)
                    self.assertIn("truncated_duration", reason)

                with mock.patch(
                    "toolkit.media_check.probe_media_file",
                    return_value={"format": {"duration": "180.0"}, "streams": [{"codec_type": "video", "width": 1920, "height": 1080}]},
                ):
                    ok_short, _ = media_check.validate_video_file(vid, media_type="tv", expected_runtime_min=3)
                    self.assertTrue(ok_short)

                with mock.patch(
                    "toolkit.media_check.probe_media_file",
                    return_value={"format": {"duration": "120.0"}, "streams": [{"codec_type": "audio"}]},
                ):
                    ok_novid, reason_novid = media_check.validate_video_file(vid, media_type="tv", expected_runtime_min=2)
                    self.assertFalse(ok_novid)
                    self.assertEqual(reason_novid, "no_valid_video_stream")

                with mock.patch(
                    "toolkit.media_check.probe_media_file",
                    return_value={"format": {"duration": "1620.0"}, "streams": [{"codec_type": "video", "width": 1920, "height": 1080}]},
                ):
                    ok_full, _ = media_check.validate_video_file(vid, media_type="tv", expected_runtime_min=27)
                    self.assertTrue(ok_full)

            tiny = os.path.join(tmp, "tiny.mkv")
            Path(tiny).write_bytes(b"x" * 1024)
            ok_tiny, reason_tiny = media_check.validate_video_file(tiny, media_type="movie", expected_runtime_min=110)
            self.assertFalse(ok_tiny)
            self.assertIn("too_small", reason_tiny)

    def test_force_import_settle_sample_rejection_claims_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mv_dir = base / "Movie.2025"
            mv_dir.mkdir()
            vid = mv_dir / "Movie.2025.1080p.mkv"
            vid.write_bytes(b"v" * 2048)
            rec = {
                "id": 77, "movieId": 10, "title": "Movie (2025)", "outputPath": str(mv_dir),
                "trackedDownloadState": "importBlocked", "movie": {"id": 10, "title": "Movie", "runtime": 110},
            }
            cli_sample = _ImportStub(cands=[{"path": str(vid), "size": 120 * 1024**2, "rejections": ["Sample"]}])
            seen: dict[str, float] = {}
            self.assertEqual(
                run_force_import_task(
                    app_name="radarr", client=cli_sample, queue_records=[rec], downloads_dir=str(base),
                    mount_ok=True, apply_actions=True, min_size_mb=1.0, blocked_first_seen=seen, settle_sec=15.0, now=100.0,
                )["applied"],
                [],
            )
            self.assertEqual(
                run_force_import_task(
                    app_name="radarr", client=cli_sample, queue_records=[rec], downloads_dir=str(base),
                    mount_ok=True, apply_actions=True, min_size_mb=1.0, blocked_first_seen=seen, settle_sec=15.0, now=120.0,
                )["applied"],
                [],
            )

            # Non-fatal rejection in dry-run produces proposal with 0 commands and releases claim
            cli_ok = _ImportStub(cands=[{"path": str(vid), "size": 120 * 1024**2, "rejections": [{"reason": "Unknown Movie"}]}])
            claims = ImportClaimTracker(ttl_sec=180.0)
            r_dry = run_force_import_task(
                app_name="radarr", client=cli_ok, queue_records=[rec], downloads_dir=str(base),
                mount_ok=True, apply_actions=False, min_size_mb=1.0, claims=claims, settle_sec=0.0, now=120.0,
            )
            self.assertEqual(len(r_dry["proposals"]), 1)
            self.assertEqual(cli_ok.commands, [])
            self.assertFalse(claims.is_claimed(str(vid), now=120.0))

            # Pre-claimed file skips duplicate concurrent import
            self.assertTrue(claims.claim(str(vid), now=120.0))
            r_claimed = run_force_import_task(
                app_name="radarr", client=cli_ok, queue_records=[rec], downloads_dir=str(base),
                mount_ok=True, apply_actions=True, min_size_mb=1.0, claims=claims, settle_sec=0.0, now=121.0,
            )
            self.assertEqual(r_claimed["applied"], [])
            self.assertEqual(cli_ok.commands, [])

            # mount_ok=False and queue_records=None both fail closed
            self.assertTrue(run_force_import_task(app_name="radarr", client=cli_ok, queue_records=[rec], downloads_dir=str(base), mount_ok=False, apply_actions=True)["blocked"])
            self.assertTrue(run_force_import_task(app_name="radarr", client=cli_ok, queue_records=None, downloads_dir=str(base), mount_ok=True, apply_actions=True)["blocked"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe not installed on host PATH")
    def test_real_ffprobe_sample_rejection(self) -> None:
        ffmpeg_bin = shutil.which("ffmpeg")
        assert ffmpeg_bin is not None
        with tempfile.TemporaryDirectory() as tmp:
            sample_mkv = os.path.join(tmp, "Show.S01E01.1080p.mkv")
            cp = subprocess.run(
                [ffmpeg_bin, "-y", "-f", "lavfi", "-i", "color=c=black:s=320x240:d=2", "-c:v", "mpeg4", "-loglevel", "error", sample_mkv],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(cp.returncode, 0, msg=cp.stderr)
            os.truncate(sample_mkv, 55 * 1024 * 1024)
            ok, reason = media_check.validate_video_file(sample_mkv, media_type="tv", expected_runtime_min=27, require_ffprobe=True)
            self.assertFalse(ok)
            self.assertIn("truncated_duration", reason)

    def test_quality_fallback_prefers_filename_over_parent_and_guards_ambiguity(self) -> None:
        # Filename resolution wins over conflicting parent folder
        self.assertEqual(
            _default_quality_for_hint("/dl/tv/Show.1080p.Pack/S00E00.2160p.WEB-DL.mkv")["quality"]["name"],
            "WEBDL-2160p",
        )
        self.assertEqual(
            _default_quality_for_hint("/dl/tv/Show.2160p.Pack/S01E01.1080p.BluRay.mkv")["quality"]["name"],
            "Bluray-1080p",
        )
        # Parent path fallback applies only when filename has no resolution token
        self.assertEqual(
            _default_quality_for_hint("/dl/tv/Show.2160p.Pack/S01E02.mkv")["quality"]["name"],
            "WEBDL-2160p",
        )
        self.assertEqual(
            _default_quality_for_hint("/dl/tv/Show.4K.Pack/S01E02.mkv")["quality"]["name"],
            "WEBDL-2160p",
        )
        self.assertEqual(
            _default_quality_for_hint("/dl/tv/Show.1080p.Pack/S01E02.mkv")["quality"]["name"],
            "Bluray-1080p",
        )
        # Unlabelled or ambiguous filename/parent returns {} (never guesses or falls back past ambiguity)
        self.assertEqual(_default_quality_for_hint("/dl/tv/Show.Pack/S01E02.mkv"), {})
        self.assertEqual(_default_quality_for_hint("/dl/tv/Show.1080p.2160p.Pack/S01E02.mkv"), {})
        self.assertEqual(_default_quality_for_hint("/dl/tv/Show.1080p.Pack/S01E02.1080p.2160p.mkv"), {})
        self.assertEqual(_default_quality_for_hint("/dl/tv/Show.Pack/S01E02.4kb.mkv"), {})

        # Explicit API quality is always preserved verbatim
        explicit_q = {"quality": {"id": 9, "name": "HDTV-720p", "source": "tv", "resolution": 720}}
        built = _build_import_file_metadata(
            {"path": "/dl/tv/Show.1080p.Pack/S00E00.2160p.WEB-DL.mkv", "quality": explicit_q, "languages": []},
            hint="/dl/tv/Show.1080p.Pack/S00E00.2160p.WEB-DL.mkv",
            folder_name="Show.1080p.Pack",
        )
        self.assertEqual(built["quality"], explicit_q)

        # End-to-end orphan import payload emits WEBDL-2160p for S00E00.2160p inside 1080p folder
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "complete"
            pack = base / "tv" / "Harbor.Show.1080p"
            pack.mkdir(parents=True)
            sp = pack / "Harbor.Show.S00E00.2160p.WEB-DL.mkv"
            sp.write_bytes(b"v" * 1024)
            cli = _ImportStub(
                cands=[{"path": str(sp), "size": 200 * 1024**2, "rejections": []}],
                episodes=[{"id": 900, "seasonNumber": 0, "episodeNumber": 0}],
            )
            res = run_orphan_alias_import_task(
                app_name="sonarr", client=cli, library_items=[{"id": 1, "title": "Harbor Show"}],
                active_titles=set(), downloads_dir=str(base), mount_ok=True, now=10**10, settle_sec=0.0, min_size_mb=1.0, apply_actions=True,
            )
            self.assertEqual(len(res["applied"]), 1)
            self.assertEqual(cli.commands[0]["files"][0]["quality"]["quality"]["name"], "WEBDL-2160p")


if __name__ == "__main__":
    unittest.main()
