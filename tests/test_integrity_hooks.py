"""Isolated tests for optional SABnzbd/ARR integrity hooks, media-sync marker guards, and watch JSONL consumption."""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
SAB_HOOK = SCRIPTS_DIR / "sab_integrity_hook.py"
ARR_HOOK = SCRIPTS_DIR / "arr_post_import_hook.sh"
GUARD_SCRIPT = SCRIPTS_DIR / "media_integrity_guard.py"

sys.path.insert(0, str(SCRIPTS_DIR))
from toolkit import sync_tasks  # noqa: E402

SPEC_G = importlib.util.spec_from_file_location("media_integrity_guard", GUARD_SCRIPT)
assert SPEC_G and SPEC_G.loader
mig = importlib.util.module_from_spec(SPEC_G)
sys.modules[SPEC_G.name] = mig
SPEC_G.loader.exec_module(mig)

SPEC_S = importlib.util.spec_from_file_location("sab_integrity_hook", SAB_HOOK)
assert SPEC_S and SPEC_S.loader
sab_hook = importlib.util.module_from_spec(SPEC_S)
sys.modules[SPEC_S.name] = sab_hook
SPEC_S.loader.exec_module(sab_hook)

SPEC_T = importlib.util.spec_from_file_location("test_mig_helpers", Path(__file__).with_name("test_media_integrity_guard.py"))
assert SPEC_T and SPEC_T.loader
mig_t = importlib.util.module_from_spec(SPEC_T)
SPEC_T.loader.exec_module(mig_t)


class TestIntegrityHooks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, rel: str, data: bytes) -> Path:
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_sab_hook_ok_exit_0_no_marker(self) -> None:
        job_dir = self._write("job_ok/movie.mkv", mig_t._build_mkv()).parent
        ev_log = self.dir / "logs" / "sab.jsonl"
        proc = subprocess.run(
            [sys.executable, str(SAB_HOOK)],
            env={
                **os.environ,
                "SAB_COMPLETE_DIR": str(job_dir),
                "SAB_PP_STATUS": "0",
                "SAB_FINAL_NAME": "job_ok",
                "SAB_CAT": "movies",
                "MEDIA_INTEGRITY_EVENTS_LOG": str(ev_log),
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("Integrity-Guard OK:", proc.stdout.strip().splitlines()[-1])
        self.assertFalse((job_dir / ".media_integrity_blocked").exists())
        self.assertFalse(ev_log.exists())

    def test_sab_hook_truncated_blocks_exit_2_marks_and_keeps_file(self) -> None:
        mkv = self._write("job_bad/movie.mkv", mig_t._build_mkv(truncate_by=30))
        ev_log = self.dir / "logs" / "sab.jsonl"
        proc = subprocess.run(
            [sys.executable, str(SAB_HOOK)],
            env={
                **os.environ,
                "SAB_COMPLETE_DIR": str(mkv.parent),
                "SAB_PP_STATUS": "0",
                "SAB_FINAL_NAME": "job_bad",
                "SAB_CAT": "tv",
                "MEDIA_INTEGRITY_EVENTS_LOG": str(ev_log),
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertTrue(proc.stdout.strip().splitlines()[-1].startswith("Integrity-Guard BLOCK (truncated):"))
        self.assertTrue(mkv.exists())
        marker = mkv.parent / ".media_integrity_blocked"
        self.assertTrue(marker.exists())
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["status"], "truncated")
        logged = json.loads(ev_log.read_text(encoding="utf-8").strip())
        self.assertEqual(logged["status"], "truncated")
        self.assertEqual(logged["cat"], "tv")

    def test_sab_hook_unclear_warns_exit_0_no_marker(self) -> None:
        mkv = self._write("job_unk/movie.mkv", mig_t._build_mkv(unknown_segment_size=True))
        ev_log = self.dir / "logs" / "sab.jsonl"
        proc = subprocess.run(
            [sys.executable, str(SAB_HOOK)],
            env={
                **os.environ,
                "SAB_COMPLETE_DIR": str(mkv.parent),
                "SAB_PP_STATUS": "0",
                "SAB_FINAL_NAME": "job_unk",
                "SAB_CAT": "movies",
                "MEDIA_INTEGRITY_EVENTS_LOG": str(ev_log),
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("WARN (unclear)", proc.stdout.strip().splitlines()[-1])
        self.assertTrue(mkv.exists())
        self.assertFalse((mkv.parent / ".media_integrity_blocked").exists())
        logged = json.loads(ev_log.read_text(encoding="utf-8").strip())
        self.assertEqual(logged["status"], "unclear")

    def test_sab_hook_skips_already_failed_pp_status(self) -> None:
        mkv = self._write("job_fail/movie.mkv", mig_t._build_mkv(truncate_by=30))
        proc = subprocess.run(
            [sys.executable, str(SAB_HOOK)],
            env={
                **os.environ,
                "SAB_COMPLETE_DIR": str(mkv.parent),
                "SAB_PP_STATUS": "2",
                "SAB_FINAL_NAME": "job_fail",
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("skipped", proc.stdout)

    def test_sab_hook_validator_error_fails_open_with_warning(self) -> None:
        mkv = self._write("job_err/movie.mkv", mig_t._build_mkv())
        ev_log = self.dir / "logs" / "sab.jsonl"
        buf = io.StringIO()
        with mock.patch.object(sab_hook, "_load_validator", side_effect=RuntimeError("boom")):
            with redirect_stdout(buf):
                rc = sab_hook.run_hook(
                    {
                        "SAB_COMPLETE_DIR": str(mkv.parent),
                        "SAB_PP_STATUS": "0",
                        "SAB_FINAL_NAME": "job_err",
                        "MEDIA_INTEGRITY_EVENTS_LOG": str(ev_log),
                    }
                )
        self.assertEqual(rc, 0)
        self.assertIn("validator_error", ev_log.read_text(encoding="utf-8"))

    def test_sab_hook_marker_name_rejects_traversal(self) -> None:
        self.assertEqual(sab_hook._safe_marker_name("../escape"), ".media_integrity_blocked")
        self.assertEqual(sab_hook._safe_marker_name("sub/file"), ".media_integrity_blocked")
        self.assertEqual(sab_hook._safe_marker_name(".custom_marker"), ".custom_marker")

    def test_arr_hook_test_event(self) -> None:
        proc = subprocess.run(
            ["sh", str(ARR_HOOK)],
            env={**os.environ, "radarr_eventtype": "Test"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("OK (Test)", proc.stdout)

    def test_arr_hook_valid_short_empty_non_ebml_and_missing(self) -> None:
        log = self.dir / "post.jsonl"
        good = self._write("lib/good.mkv", mig_t._build_mkv())
        src = self._write("src/good.mkv", mig_t._build_mkv())
        short = self._write("lib/short.mkv", mig_t._build_mkv(truncate_by=40))
        empty = self._write("lib/empty.mkv", b"")
        mp4 = self._write("lib/misnamed.mkv", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

        p1 = subprocess.run(
            ["sh", str(ARR_HOOK)],
            env={**os.environ, "radarr_eventtype": "Download", "radarr_moviefile_path": str(good), "radarr_moviefile_sourcepath": str(src), "MEDIA_POST_IMPORT_LOG": str(log)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(p1.returncode, 0)

        p2 = subprocess.run(
            ["sh", str(ARR_HOOK)],
            env={**os.environ, "sonarr_eventtype": "Download", "sonarr_episodefile_path": str(short), "sonarr_episodefile_sourcepath": str(src), "MEDIA_POST_IMPORT_LOG": str(log)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(p2.returncode, 1)
        self.assertTrue(short.exists())

        p3 = subprocess.run(
            ["sh", str(ARR_HOOK)],
            env={**os.environ, "radarr_eventtype": "Upgrade", "radarr_moviefile_path": str(mp4), "MEDIA_POST_IMPORT_LOG": str(log)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(p3.returncode, 0)
        self.assertTrue(mp4.exists())

        p4 = subprocess.run(
            ["sh", str(ARR_HOOK)],
            env={**os.environ, "radarr_eventtype": "Download", "radarr_moviefile_path": str(self.dir / "lib/missing.mkv"), "MEDIA_POST_IMPORT_LOG": str(log)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(p4.returncode, 1)

        p5 = subprocess.run(
            ["sh", str(ARR_HOOK)],
            env={**os.environ, "radarr_eventtype": "Download", "radarr_moviefile_path": str(empty), "MEDIA_POST_IMPORT_LOG": str(log)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(p5.returncode, 1)

        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["status"] for r in rows], ["ok", "truncated", "unclear", "truncated", "truncated"])
        self.assertEqual(rows[1]["app"], "sonarr")
        self.assertEqual(rows[2]["magic_ok"], False)
        self.assertEqual(rows[4]["reason"], "target_empty")

    def test_sync_tasks_respect_blocked_marker(self) -> None:
        dl_dir = self.dir / "complete"
        blocked_mkv = self._write("complete/Example.Movie.2026/movie.mkv", b"\x00" * (2 * 1024 * 1024))
        blocked_dir = blocked_mkv.parent
        (blocked_dir / ".media_integrity_blocked").write_text('{"status":"truncated"}', encoding="utf-8")
        old_ts = time.time() - (96 * 3600)
        os.utime(blocked_mkv, (old_ts, old_ts))
        os.utime(blocked_dir / ".media_integrity_blocked", (old_ts, old_ts))
        os.utime(blocked_dir, (old_ts, old_ts))

        clean_mkv = self._write("complete/Clean.Movie.2026/movie.mkv", b"\x00" * (2 * 1024 * 1024))
        clean_dir = clean_mkv.parent
        os.utime(clean_mkv, (old_ts, old_ts))
        os.utime(clean_dir, (old_ts, old_ts))

        fake_client = mock.MagicMock()
        fake_client.manual_import_candidates.return_value = [
            {"path": str(clean_mkv), "size": 100 * 1024 * 1024, "movie": {"id": 1}},
        ]

        # auto_import skips blocked folder
        ai = sync_tasks.run_auto_import_task(
            app_name="radarr",
            client=fake_client,
            queue_records=[
                {"trackedDownloadStatus": "ok", "trackedDownloadState": "importPending", "outputPath": str(blocked_dir), "title": "Example Movie"},
                {"trackedDownloadStatus": "ok", "trackedDownloadState": "importPending", "outputPath": str(clean_dir), "title": "Clean Movie"},
            ],
            mount_ok=True,
            apply_actions=False,
        )
        self.assertEqual([p["path"] for p in ai["proposals"]], [str(clean_dir)])

        # force_import skips blocked folder (runs before cleanup removes clean_dir)
        fi = sync_tasks.run_force_import_task(
            app_name="radarr",
            client=fake_client,
            queue_records=[
                {"trackedDownloadState": "importBlocked", "outputPath": str(blocked_dir), "title": "Example Movie"},
                {"trackedDownloadState": "importBlocked", "outputPath": str(clean_dir), "title": "Clean Movie"},
            ],
            downloads_dir=str(dl_dir),
            mount_ok=True,
            apply_actions=False,
            min_size_mb=1.0,
        )
        self.assertEqual([p["title"] for p in fi["proposals"]], ["Clean Movie"])

        # usenet_cleanup preserves blocked folder even past max_age_hours
        uc = sync_tasks.run_usenet_cleanup_task(
            downloads_dir=str(dl_dir),
            active_titles=set(),
            mount_ok=True,
            max_age_hours=24.0,
            now=time.time(),
            apply_actions=True,
        )
        self.assertTrue((blocked_dir / "movie.mkv").exists())
        self.assertTrue((blocked_dir / ".media_integrity_blocked").exists())
        self.assertEqual([p["path"] for p in uc["proposals"]], [clean_dir.name])

        # orphan_alias_import skips blocked folder
        oi = sync_tasks.run_orphan_alias_import_task(
            app_name="radarr",
            client=fake_client,
            library_items=[
                {"id": 1, "title": "Example Movie"},
                {"id": 2, "title": "Clean Movie"},
            ],
            active_titles=set(),
            downloads_dir=str(dl_dir),
            mount_ok=True,
            now=time.time(),
            settle_sec=60.0,
            min_size_mb=1.0,
            apply_actions=False,
        )
        self.assertEqual(oi["proposals"], [])
        self.assertEqual(fake_client.manual_import_candidates.call_count, 1)

    def test_watch_consumes_new_hook_jsonl_events(self) -> None:
        state = str(self.dir / "state.json")
        sab_log = self.dir / "sab_events.jsonl"
        rad_post = self.dir / "rad_post.jsonl"
        son_post = self.dir / "son_post.jsonl"
        rad_log = str(self._write("radarr.txt", b""))
        son_log = str(self._write("sonarr.txt", b""))
        journal = str(self._write("journal.txt", b""))
        rad_xml = str(self._write("radarr.xml", b"<Config><ApiKey>dummy</ApiKey></Config>"))
        son_xml = str(self._write("sonarr.xml", b"<Config><ApiKey>dummy</ApiKey></Config>"))

        def fake_api(_url, _xml, _path):
            return {"records": []}

        with mock.patch.object(mig, "_arr_api_get", side_effect=fake_api):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1 = mig.main([
                    "watch", "--state", state, "--pre-dirs", str(self.dir / "empty"),
                    "--radarr-log", rad_log, "--sonarr-log", son_log,
                    "--sab-events-log", str(sab_log), "--radarr-post-log", str(rad_post), "--sonarr-post-log", str(son_post),
                    "--radarr-url", "http://127.0.0.1:7878", "--sonarr-url", "http://127.0.0.1:8989",
                    "--radarr-xml", rad_xml, "--sonarr-xml", son_xml,
                    "--journal-file", journal, "--json",
                ])
        self.assertEqual(rc1, 0)

        sab_log.write_text(
            json.dumps({"ts": "2026-12-24T20:00:00Z", "stage": "sab_pre_import", "status": "unclear", "job": "x", "reasons": ["unknown_segment_size"]}) + "\n",
            encoding="utf-8",
        )
        bad_dst = self._write("lib/imported_bad.mkv", mig_t._build_mkv(truncate_by=20))
        rad_post.write_text(
            json.dumps({"ts": "2026-12-24T20:00:01Z", "app": "radarr", "status": "ok", "target": str(bad_dst), "source_size": None}) + "\n",
            encoding="utf-8",
        )

        with mock.patch.object(mig, "_arr_api_get", side_effect=fake_api):
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = mig.main([
                    "watch", "--state", state, "--pre-dirs", str(self.dir / "empty"),
                    "--radarr-log", rad_log, "--sonarr-log", son_log,
                    "--sab-events-log", str(sab_log), "--radarr-post-log", str(rad_post), "--sonarr-post-log", str(son_post),
                    "--radarr-url", "http://127.0.0.1:7878", "--sonarr-url", "http://127.0.0.1:8989",
                    "--radarr-xml", rad_xml, "--sonarr-xml", son_xml,
                    "--journal-file", journal, "--json",
                ])
        data2 = json.loads(buf2.getvalue())
        self.assertEqual(rc2, 2)
        self.assertEqual(len(data2["hook_events"]), 1)
        self.assertEqual(len(data2["post_issues"]), 1)
        self.assertEqual(data2["post_issues"][0]["status"], "truncated")

        with mock.patch.object(mig, "_arr_api_get", side_effect=fake_api):
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = mig.main([
                    "watch", "--state", state, "--pre-dirs", str(self.dir / "empty"),
                    "--radarr-log", rad_log, "--sonarr-log", son_log,
                    "--sab-events-log", str(sab_log), "--radarr-post-log", str(rad_post), "--sonarr-post-log", str(son_post),
                    "--radarr-url", "http://127.0.0.1:7878", "--sonarr-url", "http://127.0.0.1:8989",
                    "--radarr-xml", rad_xml, "--sonarr-xml", son_xml,
                    "--journal-file", journal, "--json",
                ])
        self.assertEqual(rc3, 0)

    def test_resource_cost_20mb_synthetic_mkv(self) -> None:
        big = self._write("big/synth20m.mkv", mig_t._build_mkv(cluster_payload=b"\x00" * (20 * 1024 * 1024)))
        measure_code = (
            "import importlib.util, sys, time; "
            f"spec=importlib.util.spec_from_file_location('h',{str(SAB_HOOK)!r}); "
            "m=importlib.util.module_from_spec(spec); sys.modules['h']=m; spec.loader.exec_module(m); "
            "t0=time.monotonic(); rc=m.run_hook(); dt=(time.monotonic()-t0)*1000.0; "
            "hwm=[int(l.split()[1]) for l in open('/proc/self/status') if l.startswith('VmHWM:')][0]; "
            "print(f'MEASURE rc={rc} dt_ms={dt:.2f} rss_kib={hwm}')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", measure_code],
            env={**os.environ, "SAB_COMPLETE_DIR": str(big.parent), "SAB_PP_STATUS": "0", "SAB_FINAL_NAME": "synth20m"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        last = proc.stdout.strip().splitlines()[-1]
        parts = dict(kv.split("=") for kv in last.split()[1:])
        self.assertEqual(int(parts["rc"]), 0)
        self.assertLess(float(parts["dt_ms"]), 1000.0)
        self.assertLess(int(parts["rss_kib"]), 64 * 1024)


if __name__ == "__main__":
    unittest.main()
