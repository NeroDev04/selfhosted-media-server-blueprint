"""Isolated unit, false-positive, rotation, webhook, and watch tests for media_integrity_guard.py."""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "media_integrity_guard.py"
SPEC = importlib.util.spec_from_file_location("media_integrity_guard", SCRIPT_PATH)
assert SPEC and SPEC.loader
mig = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = mig
SPEC.loader.exec_module(mig)


def _vint_len(n: int) -> bytes:
    for width in range(1, 9):
        limit = (1 << (7 * width)) - 2
        if n <= limit:
            val = (1 << (7 * width)) | n
            return val.to_bytes(width, "big")
    raise ValueError("too large")


def _ebml_elem(eid: int, payload: bytes) -> bytes:
    return mig._encode_id_bytes(eid) + _vint_len(len(payload)) + payload


def _build_mkv(
    *,
    include_cues: bool = True,
    unknown_segment_size: bool = False,
    cluster_payload: bytes = b"\x00" * 128,
    truncate_by: int = 0,
    corrupt_cues_magic: bool = False,
    cues_pos_override: int | None = None,
    trailing_bytes: bytes = b"",
    secondary_seekhead_payload: bytes | None = None,
) -> bytes:
    ebml_hdr = _ebml_elem(0x1A45DFA3, _ebml_elem(0x4282, b"matroska"))
    info = _ebml_elem(mig.INFO_ID, b"\x00" * 16)
    cluster = _ebml_elem(mig.CLUSTER_ID, cluster_payload)
    cues = _ebml_elem(mig.CUES_ID, b"\x00" * 12)
    if corrupt_cues_magic:
        cues = b"\xde\xad\xbe\xef" + cues[4:]
    sec_sh = _ebml_elem(mig.SEEKHEAD_ID, secondary_seekhead_payload) if secondary_seekhead_payload is not None else b""

    def make_seekhead(cues_rel: int, sec_rel: int | None) -> bytes:
        entries = []
        if include_cues:
            entries.append(
                _ebml_elem(
                    mig.SEEK_ID,
                    _ebml_elem(mig.SEEK_ENTRY_ID, mig._encode_id_bytes(mig.CUES_ID))
                    + _ebml_elem(mig.SEEK_POSITION_ID, cues_rel.to_bytes(4, "big")),
                )
            )
        if sec_rel is not None:
            entries.append(
                _ebml_elem(
                    mig.SEEK_ID,
                    _ebml_elem(mig.SEEK_ENTRY_ID, mig._encode_id_bytes(mig.SEEKHEAD_ID))
                    + _ebml_elem(mig.SEEK_POSITION_ID, sec_rel.to_bytes(4, "big")),
                )
            )
        return _ebml_elem(mig.SEEKHEAD_ID, b"".join(entries))

    sh_probe = make_seekhead(0, 0 if sec_sh else None)
    cues_rel = len(sh_probe) + len(info) + len(cluster)
    if cues_pos_override is not None:
        cues_rel = cues_pos_override
    sec_rel = len(sh_probe) + len(info) + len(cluster) + (len(cues) if include_cues else 0) if sec_sh else None
    sh = make_seekhead(cues_rel, sec_rel)

    seg_body = sh + info + cluster + (cues if include_cues else b"") + sec_sh
    if unknown_segment_size:
        seg = mig._encode_id_bytes(mig.SEGMENT_ID) + b"\x01\xff\xff\xff\xff\xff\xff\xff" + seg_body
    else:
        seg = _ebml_elem(mig.SEGMENT_ID, seg_body)

    data = ebml_hdr + seg + trailing_bytes
    if truncate_by > 0:
        return data[:-truncate_by]
    return data


def _run_main(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = mig.main(argv)
    return rc, json.loads(buf.getvalue())


class TestMediaIntegrityGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, name: str, data: bytes) -> str:
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return str(p)

    def test_valid_mkv_ok(self) -> None:
        fp = self._write("ok.mkv", _build_mkv())
        res = mig.check_mkv_file(fp, expected_size=os.path.getsize(fp))
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.reasons, [])
        self.assertTrue(any(c["element"] == "Cues" and c["result"] == "ok" for c in res.seek_checks))

    def test_truncated_segment_detected(self) -> None:
        fp = self._write("trunc.mkv", _build_mkv(truncate_by=40))
        res = mig.check_mkv_file(fp)
        self.assertEqual(res.status, "truncated")
        self.assertGreaterEqual(res.missing_bytes or 0, 40)
        self.assertTrue(any("segment_past_eof" in r for r in res.reasons))

    def test_cues_past_eof_detected(self) -> None:
        fp = self._write("cues_eof.mkv", _build_mkv(cues_pos_override=999_999))
        res = mig.check_mkv_file(fp)
        self.assertEqual(res.status, "truncated")
        self.assertTrue(any("cues_past_eof" in r for r in res.reasons))

    def test_cues_magic_mismatch_detected(self) -> None:
        fp = self._write("bad_cues.mkv", _build_mkv(corrupt_cues_magic=True))
        res = mig.check_mkv_file(fp)
        self.assertEqual(res.status, "truncated")
        self.assertTrue(any("cues_magic_mismatch" in r for r in res.reasons))

    def test_incomplete_copy_size_mismatch_detected(self) -> None:
        full = _build_mkv()
        fp = self._write("copied.mkv", full)
        res = mig.check_mkv_file(fp, expected_size=len(full) + 4096)
        self.assertEqual(res.status, "truncated")
        self.assertEqual(res.missing_bytes, 4096)
        self.assertTrue(any("size_shorter_than_expected" in r for r in res.reasons))

    def test_unknown_segment_size_is_unclear_not_defective(self) -> None:
        fp = self._write("unk.mkv", _build_mkv(unknown_segment_size=True))
        rc, data = _run_main(["check-file", fp, "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertEqual(data["status"], "unclear")
        self.assertIn("unknown_segment_size", data["reasons"])
        self.assertTrue(os.path.exists(fp))

    def test_missing_cues_is_unclear(self) -> None:
        fp = self._write("nocues.mkv", _build_mkv(include_cues=False))
        rc, data = _run_main(["check-file", fp, "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertEqual(data["status"], "unclear")
        self.assertIn("cues_missing_in_header", data["reasons"])

    def test_misnamed_mp4_is_unclear(self) -> None:
        fp = self._write("fake.mkv", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        rc, data = _run_main(["check-file", fp, "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertEqual(data["status"], "unclear")
        self.assertIn("non_mkv_mp4_ftyp", data["reasons"])

    def test_trailing_bytes_after_segment_is_unclear(self) -> None:
        fp = self._write("trail.mkv", _build_mkv(trailing_bytes=b"\x00" * 16))
        rc, data = _run_main(["check-file", fp, "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertEqual(data["status"], "unclear")
        self.assertTrue(any("trailing_bytes_after_segment" in r for r in data["reasons"]))

    def test_size_larger_than_expected_is_unclear(self) -> None:
        full = _build_mkv()
        fp = self._write("larger.mkv", full)
        rc, data = _run_main(["check-file", fp, "--expected-size", str(len(full) - 10), "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertEqual(data["status"], "unclear")
        self.assertTrue(any("size_larger_than_expected" in r for r in data["reasons"]))

    def test_secondary_seekhead_exceeds_limit_is_unclear(self) -> None:
        fp = self._write("big_sec.mkv", _build_mkv(secondary_seekhead_payload=b"\xec" * (70 * 1024)))
        rc, data = _run_main(["check-file", fp, "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertEqual(data["status"], "unclear")
        self.assertTrue(any("secondary_seekhead_exceeds_limit" in r for r in data["reasons"]))

    def test_header_exceeds_window_is_unclear(self) -> None:
        ebml_hdr = _ebml_elem(0x1A45DFA3, _ebml_elem(0x4282, b"matroska"))
        big_info = _ebml_elem(mig.INFO_ID, b"\x00" * (200 * 1024))
        seg = _ebml_elem(mig.SEGMENT_ID, big_info)
        fp = self._write("bighdr.mkv", ebml_hdr + seg)
        rc, data = _run_main(["check-file", fp, "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertEqual(data["status"], "unclear")
        self.assertIn("header_exceeds_read_window", data["reasons"])

    def test_missing_file_returns_unclear_without_crash(self) -> None:
        rc, data = _run_main(["check-file", str(self.dir / "nope.mkv"), "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertEqual(data["status"], "unclear")
        self.assertTrue(any("stat_error" in r for r in data["reasons"]))

    def test_pre_import_skips_junk_symlinks_and_never_deletes(self) -> None:
        good = self._write("job/good.mkv", _build_mkv())
        trunc = self._write("job/bad.mkv", _build_mkv(truncate_by=20))
        self._write("job/movie-sample.mkv", _build_mkv(truncate_by=20))
        self._write("job/partial.mkv.part", b"junk")
        outside = self._write("outside.mkv", _build_mkv(truncate_by=20))
        os.symlink(outside, self.dir / "job" / "link.mkv")
        os.symlink(self.dir / "outside_dir", self.dir / "job" / "link_dir")
        self._write("outside_dir/hidden.mkv", _build_mkv(truncate_by=20))

        rc, data = _run_main(["pre-import", str(self.dir / "job"), "--json", "--alert", "--dry-run"])
        self.assertEqual(rc, mig.EXIT_TRUNCATED)
        self.assertEqual(data["checked"], 2)
        self.assertEqual(data["truncated"], 1)
        checked_paths = {f["path"] for f in data["findings"]}
        self.assertEqual(checked_paths, {good, trunc})
        self.assertTrue(os.path.exists(trunc))

    def test_post_import_reads_arr_env_vars(self) -> None:
        src = self._write("src.mkv", _build_mkv())
        dst = self._write("dst.mkv", _build_mkv(truncate_by=32))
        with mock.patch.dict(os.environ, {"radarr_moviefile_path": dst, "radarr_moviefile_sourcepath": src}, clear=False):
            rc, data = _run_main(["post-import", "--json", "--alert", "--dry-run"])
        self.assertEqual(rc, mig.EXIT_TRUNCATED)
        self.assertEqual(data["status"], "truncated")
        self.assertTrue(os.path.exists(dst))

    def test_post_import_test_event_is_ok(self) -> None:
        with mock.patch.dict(os.environ, {"radarr_eventtype": "Test"}, clear=False):
            rc, data = _run_main(["post-import", "--json"])
        self.assertEqual(rc, mig.EXIT_OK)
        self.assertTrue(data.get("test"))

    def test_check_events_conflicts_oom_dedup_and_rotation(self) -> None:
        rad_log = self._write(
            "radarr.txt",
            (
                "2026-11-16 13:36:11.4|Warn|ImportApprovedMovie|Couldn't import movie /x/a.mkv\n"
                "[v6.4] NzbDrone.Common.Disk.DestinationAlreadyExistsException: Destination /m/a.mkv already exists.\n"
            ).encode(),
        )
        journal = self._write(
            "journal.txt",
            (
                "2026-11-16T13:35:08+01:00 host kernel: oom-kill:constraint=CONSTRAINT_MEMCG,oom_memcg=/system.slice/docker-abc.scope,task=Radarr,pid=123,uid=1000\n"
                "2026-11-16T13:35:09+01:00 host kernel: Memory cgroup out of memory: Killed process 123 (Radarr) total-vm:1kB\n"
                "2026-11-16T13:35:10+01:00 host kernel: Memory cgroup out of memory: Killed process 999 (harmless) total-vm:1kB\n"
            ).encode(),
        )
        state = str(self.dir / "state.json")
        res1 = mig.collect_events(radarr_log=rad_log, journal_file=journal, state_path=state)
        self.assertEqual(len(res1["import_conflicts"]), 1)
        self.assertEqual(len(res1["oom_kills"]), 1)
        self.assertEqual(res1["oom_kills"][0]["task"], "Radarr")

        res2 = mig.collect_events(radarr_log=rad_log, journal_file=journal, state_path=state)
        self.assertEqual(len(res2["import_conflicts"]), 0)
        self.assertEqual(len(res2["oom_kills"]), 0)

        old_off = os.path.getsize(rad_log)
        self._write(
            "radarr.0.txt",
            (
                "x" * old_off
                + "\nDestinationAlreadyExistsException: Destination /m/from_rotated.mkv already exists.\n"
            ).encode(),
        )
        mig._save_json_state(state, {"log_offsets": {"radarr": old_off}, "seen_oom_keys": []})
        self._write(
            "radarr.txt",
            b"DestinationAlreadyExistsException: Destination /m/b.mkv already exists.\n",
        )
        res3 = mig.collect_events(radarr_log=rad_log, journal_file=journal, state_path=state)
        self.assertEqual(len(res3["import_conflicts"]), 2)
        self.assertEqual(res3["import_conflicts"][0]["source"], "radarr.0.txt")
        self.assertEqual(res3["import_conflicts"][1]["source"], "radarr.txt")

    def test_sanitize_env_loader_and_webhook_validation(self) -> None:
        raw = (
            "GET https://discord.com/api/webhooks/123/abc?wait=true "
            "https://user:pass@example.invalid/hook apikey=SECRET123 api_key=XYZ token=TOK key=KVAL Bearer abc.def"
        )
        clean = mig._sanitize_text(raw)
        for secret in ("SECRET123", "XYZ", "TOK", "KVAL", "user:pass", "abc.def", "webhooks/123/abc"):
            self.assertNotIn(secret, clean)

        env_fp = self._write(
            "test.env",
            b"OTHER_KEY=ignore\nNOTIFY_WEBHOOK_URL=https://example.invalid/wh\nNOTIFY_FORMAT=discord\n",
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            url, fmt = mig._load_notify_config_from_env_file(env_fp)
            self.assertEqual(url, "https://example.invalid/wh")
            self.assertEqual(fmt, "discord")
            self.assertNotIn("OTHER_KEY", os.environ)

        self.assertFalse(mig._validate_http_url("file:///etc/passwd"))
        self.assertFalse(mig._validate_http_url("https://user:pass@example.invalid/hook"))
        self.assertTrue(mig._validate_http_url("https://example.invalid/hook"))

        discord_payload = mig._build_webhook_payload("Alert", ["line"], severity="error", notify_format="discord")
        self.assertEqual(discord_payload["allowed_mentions"], {"parse": []})
        generic_payload = mig._build_webhook_payload("Alert", ["line"], severity="warn", notify_format="generic")
        self.assertEqual(generic_payload["source"], mig.WEBHOOK_SOURCE)
        self.assertEqual(generic_payload["severity"], "warn")

    def test_webhook_dry_run_and_invalid_scheme_never_call_network(self) -> None:
        with mock.patch("urllib.request.build_opener") as m_build:
            with mock.patch.dict(os.environ, {"NOTIFY_WEBHOOK_URL": "https://example.invalid/hook"}, clear=False):
                self.assertFalse(mig.send_webhook_alert("Test", ["line"], dry_run=True))
            with mock.patch.dict(os.environ, {"NOTIFY_WEBHOOK_URL": "file:///etc/passwd"}, clear=False):
                self.assertFalse(mig.send_webhook_alert("Test", ["line"], dry_run=False))
        m_build.assert_not_called()

    def test_watch_parser_has_no_hardcoded_host_paths(self) -> None:
        args = mig.build_parser().parse_args(["watch", "--state", "/tmp/state.json"])
        self.assertEqual(args.pre_dirs, [])
        for attr in (
            "env_file",
            "radarr_log",
            "sonarr_log",
            "sab_events_log",
            "radarr_post_log",
            "sonarr_post_log",
            "radarr_xml",
            "sonarr_xml",
            "radarr_url",
            "sonarr_url",
            "journal_file",
        ):
            self.assertIsNone(getattr(args, attr), f"{attr} must default to None")

    def test_watch_initializes_silently_then_catches_new_defects(self) -> None:
        pre_dir = self.dir / "complete"
        pre_dir.mkdir()
        rad_log = self._write("radarr.txt", b"old DestinationAlreadyExistsException ignored on init\n")
        son_log = self._write("sonarr.txt", b"")
        journal = self._write("journal.txt", b"")
        state = str(self.dir / "watch_state.json")
        rad_xml = self._write("radarr.xml", b"<Config><ApiKey>dummy</ApiKey></Config>")
        son_xml = self._write("sonarr.xml", b"<Config><ApiKey>dummy</ApiKey></Config>")
        fake_dst = self._write("lib/movie.mkv", _build_mkv(truncate_by=25))
        old_ts = 1_700_000_000
        os.utime(fake_dst, (old_ts, old_ts))

        def fake_api(_url, _xml, path):
            if "history" in path:
                return {"records": [{"id": 10, "eventType": "downloadFolderImported", "movieId": 1}]}
            return {}

        with mock.patch.object(mig, "_arr_api_get", side_effect=fake_api):
            rc1, d1 = _run_main([
                "watch", "--state", state, "--pre-dirs", str(pre_dir),
                "--radarr-log", rad_log, "--sonarr-log", son_log,
                "--radarr-url", "http://127.0.0.1:7878", "--sonarr-url", "http://127.0.0.1:8989",
                "--radarr-xml", rad_xml, "--sonarr-xml", son_xml,
                "--journal-file", journal, "--min-age-sec", "0", "--json",
            ])
        self.assertEqual(rc1, mig.EXIT_OK)
        self.assertTrue(d1["initialized"])
        self.assertEqual(d1["import_conflicts"], [])

        bad_pre = self._write("complete/new_bad.mkv", _build_mkv(truncate_by=16))
        os.utime(bad_pre, (old_ts, old_ts))
        fresh_pre = self._write("complete/unpacking.mkv", _build_mkv(truncate_by=16))
        with open(rad_log, "a", encoding="utf-8") as fh:
            fh.write("DestinationAlreadyExistsException: Destination /lib/x.mkv already exists.\n")

        def fake_api2(_url, _xml, path):
            if "history" in path:
                return {"records": [{"id": 11, "eventType": "downloadFolderImported", "movieId": 1}]}
            if path.endswith("/movie/1"):
                return {"movieFile": {"path": fake_dst, "size": os.path.getsize(fake_dst) + 4096}}
            return {}

        with mock.patch.object(mig, "_arr_api_get", side_effect=fake_api2):
            rc2, d2 = _run_main([
                "watch", "--state", state, "--pre-dirs", str(pre_dir),
                "--radarr-log", rad_log, "--sonarr-log", son_log,
                "--radarr-url", "http://127.0.0.1:7878", "--sonarr-url", "http://127.0.0.1:8989",
                "--radarr-xml", rad_xml, "--sonarr-xml", son_xml,
                "--journal-file", journal, "--min-age-sec", "10", "--json",
            ])
        self.assertEqual(rc2, mig.EXIT_TRUNCATED)
        self.assertEqual(len(d2["pre_issues"]), 1)
        self.assertEqual(d2["pre_issues"][0]["path"], bad_pre)
        self.assertEqual(len(d2["post_issues"]), 1)
        self.assertEqual(len(d2["import_conflicts"]), 1)
        self.assertTrue(os.path.exists(bad_pre))
        self.assertTrue(os.path.exists(fresh_pre))
        self.assertTrue(os.path.exists(fake_dst))

    def test_watch_persists_pending_alerts_with_backoff_restart_dedup_and_first_run(self) -> None:
        pre_dir = self.dir / "complete"
        pre_dir.mkdir()
        rad_log = self._write("radarr.txt", b"old DestinationAlreadyExistsException ignored on init\n")
        journal = self._write("journal.txt", b"")
        state_path = self.dir / "watch_retry_state.json"
        env_file = self._write(
            "guard.env",
            b"NOTIFY_WEBHOOK_URL=https://example.invalid/webhook\nNOTIFY_FORMAT=generic\n",
        )
        bad_pre = self._write("complete/first_bad.mkv", _build_mkv(truncate_by=20))
        old_ts = 1_700_000_000
        os.utime(bad_pre, (old_ts, old_ts))

        def _make_args(*, alert: bool = True, dry_run: bool = False):
            argv = [
                "watch", "--state", str(state_path), "--pre-dirs", str(pre_dir),
                "--radarr-log", rad_log, "--journal-file", journal,
                "--env-file", env_file, "--min-age-sec", "0", "--json",
            ]
            if alert:
                argv.append("--alert")
            if dry_run:
                argv.append("--dry-run")
            return mig.build_parser().parse_args(argv)

        # Dry-run writes 0 state files and performs 0 webhook calls
        with mock.patch.object(mig, "send_webhook_alert") as m_dry:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_dry = mig.run_watch(_make_args(alert=True, dry_run=True), now=1000.0)
        self.assertEqual(rc_dry, mig.EXIT_TRUNCATED)
        self.assertFalse(state_path.exists())
        m_dry.assert_not_called()

        # Run 1 (first run): old radarr.log conflict seeded silently; truncated MKV alert fails -> queued atomically (0600)
        with mock.patch.object(mig, "send_webhook_alert", return_value=False) as m_fail:
            buf1 = io.StringIO()
            with redirect_stdout(buf1):
                rc1 = mig.run_watch(_make_args(), now=1000.0)
        d1 = json.loads(buf1.getvalue())
        self.assertEqual(rc1, mig.EXIT_TRUNCATED)
        self.assertTrue(d1["initialized"])
        self.assertEqual(d1["import_conflicts"], [])
        self.assertFalse(d1["alert_sent"])
        self.assertTrue(d1.get("alert_retry_queued"))
        self.assertEqual(d1["pending_alerts_count"], 1)
        m_fail.assert_called_once()
        self.assertEqual(os.stat(state_path).st_mode & 0o777, 0o600)
        saved1 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved1["log_offsets"]["radarr"], os.path.getsize(rad_log))
        self.assertEqual(len(saved1["pending_alerts"]), 1)
        self.assertEqual(saved1["pending_alerts"][0]["attempts"], 1)
        self.assertEqual(saved1["pending_alerts"][0]["next_retry_at"], 1060.0)
        self.assertNotIn("https://example.invalid/webhook", state_path.read_text(encoding="utf-8"))

        # Run 2 (backoff not yet elapsed, simulated restart): 0 webhook calls, old conflict not re-alerted
        os.remove(bad_pre)  # File removed before retry: alert must still survive via pending_alerts!
        with mock.patch.object(mig, "send_webhook_alert") as m_skip:
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = mig.run_watch(_make_args(), now=1030.0)
        d2 = json.loads(buf2.getvalue())
        self.assertEqual(rc2, mig.EXIT_OK)
        self.assertFalse(d2["initialized"])
        self.assertEqual(d2["pending_alerts_count"], 1)
        m_skip.assert_not_called()

        # Run 3 (after backoff elapsed): webhook recovers -> delivered exactly once, queue cleared
        with mock.patch.object(mig, "send_webhook_alert", return_value=True) as m_ok:
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = mig.run_watch(_make_args(), now=1065.0)
        d3 = json.loads(buf3.getvalue())
        self.assertEqual(rc3, mig.EXIT_OK)
        self.assertTrue(d3["alert_sent"])
        self.assertEqual(d3["pending_alerts_count"], 0)
        m_ok.assert_called_once()
        self.assertIn("first_bad.mkv", "\n".join(m_ok.call_args.args[1]))

        # Run 4: no duplicate delivery after queue cleared
        with mock.patch.object(mig, "send_webhook_alert") as m_none:
            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                rc4 = mig.run_watch(_make_args(), now=1200.0)
        self.assertEqual(rc4, mig.EXIT_OK)
        m_none.assert_not_called()

        # No webhook configured: do NOT queue endlessly
        empty_env = self._write("empty.env", b"")
        bad2 = self._write("complete/no_wh.mkv", _build_mkv(truncate_by=20))
        os.utime(bad2, (old_ts, old_ts))
        args_no_wh = mig.build_parser().parse_args([
            "watch", "--state", str(state_path), "--pre-dirs", str(pre_dir),
            "--radarr-log", rad_log, "--journal-file", journal,
            "--env-file", empty_env, "--min-age-sec", "0", "--alert", "--json",
        ])
        with mock.patch.dict(os.environ, {"NOTIFY_WEBHOOK_URL": ""}, clear=False):
            buf_nw = io.StringIO()
            with redirect_stdout(buf_nw):
                rc_nw = mig.run_watch(args_no_wh, now=1300.0)
        d_nw = json.loads(buf_nw.getvalue())
        self.assertEqual(rc_nw, mig.EXIT_TRUNCATED)
        self.assertEqual(d_nw.get("alert_skipped"), "webhook_not_configured")
        self.assertEqual(d_nw["pending_alerts_count"], 0)

        # Exhausted attempts, TTL expiry, and bounded cap preserving urgent entries
        raw_many = [
            {
                "key": f"notice:{i}", "kind": "pre_issue", "urgent": False,
                "line": f"- notice {i} api_key=SECRET{i}", "first_seen": 1000.0 + i,
                "attempts": 0, "next_retry_at": 1000.0,
            }
            for i in range(60)
        ] + [
            {
                "key": "urgent:keep", "kind": "oom_kill", "urgent": True,
                "line": "- OOM kill radarr", "first_seen": 900.0,
                "attempts": 0, "next_retry_at": 900.0,
            },
            {
                "key": "exhausted:drop", "kind": "oom_kill", "urgent": True,
                "line": "- exhausted", "first_seen": 1000.0,
                "attempts": mig.MAX_PENDING_ALERT_ATTEMPTS, "next_retry_at": 1000.0,
            },
            {
                "key": "expired:drop", "kind": "oom_kill", "urgent": True,
                "line": "- expired", "first_seen": 1000.0,
                "attempts": 1, "next_retry_at": 1000.0,
            },
        ]
        norm, dropped = mig._normalize_pending_alerts(raw_many, now=1000.0 + mig.PENDING_ALERT_MAX_AGE_SEC + 100.0)
        self.assertEqual(norm, [])
        self.assertEqual(dropped, len(raw_many))

        norm2, dropped2 = mig._normalize_pending_alerts(raw_many, now=1500.0)
        self.assertEqual(len(norm2), mig.MAX_PENDING_ALERTS)
        self.assertTrue(any(e["key"] == "urgent:keep" for e in norm2))
        self.assertFalse(any(e["key"] == "exhausted:drop" for e in norm2))
        self.assertFalse(any("SECRET" in e["line"] for e in norm2))
        self.assertGreaterEqual(dropped2, 11)

        # Save state calls fsync for crash safety
        with mock.patch("os.fsync") as m_fsync:
            mig._save_json_state(str(self.dir / "fsync_state.json"), {"ok": True})
        m_fsync.assert_called_once()

        # Corrupt Infinity attempts does not crash with OverflowError; HTTPException returns False
        corrupt_norm, _ = mig._normalize_pending_alerts(
            [
                {
                    "key": "corrupt:inf", "kind": "pre_issue", "urgent": True,
                    "line": "- corrupt", "first_seen": 1000.0,
                    "attempts": float("inf"), "next_retry_at": 1000.0,
                }
            ],
            now=1000.0,
        )
        self.assertEqual(len(corrupt_norm), 1)
        self.assertEqual(corrupt_norm[0]["attempts"], 0)

        import http.client
        fake_opener = mock.Mock()
        fake_opener.open.side_effect = http.client.BadStatusLine("bad")
        with mock.patch.object(mig.urllib.request, "build_opener", return_value=fake_opener):
            self.assertFalse(mig.send_webhook_alert("Test", ["line"], env_file=env_file))

        # Overflow coalescing delivers at most 8 detailed alerts per POST and keeps items 9..10 queued
        ov_state = self.dir / "overflow_state.json"
        mig._save_json_state(
            str(ov_state),
            {
                "log_offsets": {},
                "jsonl_offsets": {},
                "seen_oom_keys": [],
                "pre_checked": {},
                "pending_alerts": [
                    {
                        "key": f"pre_issue:ov{i:02d}",
                        "kind": "pre_issue",
                        "urgent": True,
                        "line": f"- Pre-import `clip_{i:02d}.mkv` [truncated]: segment_past_eof",
                        "first_seen": 2000.0 + i,
                        "attempts": 0,
                        "next_retry_at": 2000.0,
                    }
                    for i in range(10)
                ],
            },
        )
        ov_args = mig.build_parser().parse_args([
            "watch", "--state", str(ov_state), "--journal-file", journal,
            "--env-file", env_file, "--alert", "--json",
        ])
        sent_batches: list[list[str]] = []

        def _capture_send(_title, lines, **_kw):
            sent_batches.append(list(lines))
            return True

        with mock.patch.object(mig, "send_webhook_alert", side_effect=_capture_send):
            buf_ov1 = io.StringIO()
            with redirect_stdout(buf_ov1):
                self.assertEqual(mig.run_watch(ov_args, now=2100.0), mig.EXIT_OK)
            d_ov1 = json.loads(buf_ov1.getvalue())
            self.assertEqual(d_ov1["pending_alerts_count"], 2)
            self.assertTrue(any("clip_00.mkv" in l for l in sent_batches[0]))
            self.assertTrue(any("clip_07.mkv" in l for l in sent_batches[0]))
            self.assertTrue(any("+2 more pending" in l for l in sent_batches[0]))

            # Remaining 2 deliver cleanly with full detail on next due cycle
            buf_ov2 = io.StringIO()
            with redirect_stdout(buf_ov2):
                self.assertEqual(mig.run_watch(ov_args, now=2200.0), mig.EXIT_OK)
            d_ov2 = json.loads(buf_ov2.getvalue())
            self.assertEqual(d_ov2["pending_alerts_count"], 0)
            self.assertTrue(any("clip_08.mkv" in l for l in sent_batches[1]))
            self.assertTrue(any("clip_09.mkv" in l for l in sent_batches[1]))


if __name__ == "__main__":
    unittest.main()
