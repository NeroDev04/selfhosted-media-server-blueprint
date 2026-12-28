"""Focused P1-D regression tests for safe Usenet cleanup parity.

Covers:
  - MediaSyncRuntime wiring & restart persistence for zombie SAB slots (always del_files=False)
  - Traceless dry-run (no state write, no grace-period advance, no canary write probe)
  - Conservative zombie guards (optional unconfigured service, malformed/missing queues,
    case-insensitive downloadId, processing status, integrity marker, empty metadata, JIT refresh)
  - Prefixed orphaned temporary regular files (_FAILED_, _UNPACK_) with symlink/marker/age guards
  - Real StorageGuard.jit_write_probe() (chmod 0o444 read-only canary & symlink canary refusal)
  - Candidate swap/inode race, mtime refresh race, nested blocked marker race, and parent swap
  - Fail-closed episodes_loader=None and unchanged safe defaults
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import media_sync  # noqa: E402
from toolkit.storage import StorageGuard  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402
from toolkit.sync_tasks import INTEGRITY_BLOCKED_MARKER, run_usenet_cleanup_task  # noqa: E402


class _SabZombieStub:
    def __init__(self, *, configured: bool = True, delete_ok: bool = True) -> None:
        self.configured = configured
        self.delete_ok = delete_ok
        self.deleted: list[tuple[str, bool]] = []
        self.slots: list[dict] = []

    def queue(self):
        return {"slots": list(self.slots)}

    def history(self, **_kw):
        return []

    def delete_queue_item(self, nzo_id: str, *, del_files: bool = False, **_kw) -> bool:
        self.deleted.append((nzo_id, del_files))
        return self.delete_ok


class _ArrStub:
    def __init__(self, *, configured: bool = True, items=None, q_records=None, eps=None) -> None:
        self.configured = configured
        self._items = items
        self._queue = q_records
        self._eps = eps

    def library(self, _ep: str, **_kw):
        return self._items

    def queue(self, **_kw):
        return self._queue

    def episodes(self, _sid, **_kw):
        return self._eps

    def tags(self, **_kw):
        return {}


def _make_guard(root: Path) -> tuple[Path, Path, Path, Path, StorageGuard]:
    data_dir = root / "data"
    media_dir = root / "media"
    dl_dir = root / "complete"
    inc_dir = root / "incomplete"
    for d in (data_dir, media_dir, dl_dir, inc_dir):
        d.mkdir(parents=True, exist_ok=True)
    (data_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
    (media_dir / ".mount_ok").write_text("ok\n", encoding="utf-8")
    guard = StorageGuard(data_dir=str(data_dir), media_dir=str(media_dir), require_separate_device=False)
    return data_dir, media_dir, dl_dir, inc_dir, guard


class TestP1DUsenetCleanupParity(unittest.TestCase):
    def test_defaults_remain_disabled_and_dry_run(self) -> None:
        s = SyncSettings()
        self.assertFalse(s.enable_usenet_cleanup)
        self.assertTrue(s.dry_run)

    def test_jit_write_probe_rejects_readonly_and_symlink_canaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir, media_dir, _dl, _inc, guard = _make_guard(root)
            hdd_canary = media_dir / ".mount_ok"
            outside_target = root / "outside_target.txt"
            outside_target.write_text("untouched\n", encoding="utf-8")

            # Normal writable canaries succeed and write "probe "
            ok, errs = guard.jit_write_probe()
            self.assertTrue(ok, errs)
            self.assertIn("probe ", hdd_canary.read_text(encoding="utf-8"))

            # Read-only HDD canary (0o444) fails closed on non-root POSIX
            if os.geteuid() != 0:
                os.chmod(hdd_canary, 0o444)
                try:
                    ok_ro, errs_ro = guard.jit_write_probe()
                    self.assertFalse(ok_ro)
                    self.assertTrue(errs_ro)
                finally:
                    os.chmod(hdd_canary, 0o644)

            # Symlinked canary must be refused without modifying the target (even as root)
            hdd_canary.unlink()
            hdd_canary.symlink_to(outside_target)
            ok_sym, errs_sym = guard.jit_write_probe()
            self.assertFalse(ok_sym)
            self.assertTrue(errs_sym)
            self.assertEqual(outside_target.read_text(encoding="utf-8"), "untouched\n")

            # Same check for data canary
            data_canary = data_dir / ".mount_ok"
            hdd_canary.unlink()
            hdd_canary.write_text("ok\n", encoding="utf-8")
            data_canary.unlink()
            data_canary.symlink_to(outside_target)
            ok_dsym, _ = guard.jit_write_probe()
            self.assertFalse(ok_dsym)
            self.assertEqual(outside_target.read_text(encoding="utf-8"), "untouched\n")

    def test_usenet_cleanup_temp_files_symlinks_markers_and_incomplete_ages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _data, media_dir, dl_dir, inc_dir, guard = _make_guard(root)
            movies = dl_dir / "movies"
            movies.mkdir()
            outside = root / "outside_secret.mkv"
            outside.write_bytes(b"keep-me")

            base_ts = 10_000.0
            now = base_ts + 4 * 3600.0

            failed_old = movies / "_FAILED_old_part.bin"
            unpack_old = movies / "_UNPACK_stale.tmp"
            failed_fresh = movies / "_FAILED_fresh.bin"
            regular_old = movies / "Normal.File.mkv"
            symlink_temp = movies / "_FAILED_sym.bin"
            inc_temp = inc_dir / "_FAILED_inc.nzb"
            inc_regular = inc_dir / "random.txt"

            for f in (failed_old, unpack_old, failed_fresh, regular_old, inc_temp, inc_regular):
                f.write_bytes(b"data")
            symlink_temp.symlink_to(outside)

            for f in (failed_old, unpack_old, regular_old, inc_temp, inc_regular):
                os.utime(f, (base_ts, base_ts))
            os.utime(failed_fresh, (now - 300.0, now - 300.0))

            # Nested blocked marker inside a directory protects it completely
            nested_dir = movies / "Nested.Blocked.2020.1"
            (nested_dir / "sub").mkdir(parents=True)
            (nested_dir / "sub" / INTEGRITY_BLOCKED_MARKER).write_text("bad\n", encoding="utf-8")
            os.utime(nested_dir, (base_ts, base_ts))
            os.utime(nested_dir / "sub", (base_ts, base_ts))
            os.utime(nested_dir / "sub" / INTEGRITY_BLOCKED_MARKER, (base_ts, base_ts))

            # Dry-run proposes stale temp files only, deletes nothing, touches no canary
            canary_before = (media_dir / ".mount_ok").read_text(encoding="utf-8")
            r_dry = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                incomplete_dir=str(inc_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                incomplete_max_age_hours=24.0,
                now=now,
                apply_actions=False,
                guard=guard,
                tiered_ages=True,
            )
            self.assertTrue(r_dry["ok"])
            self.assertEqual({p["path"] for p in r_dry["proposals"]}, {"_FAILED_old_part.bin", "_UNPACK_stale.tmp"})
            self.assertEqual(r_dry["applied"], [])
            self.assertTrue(failed_old.exists())
            self.assertEqual((media_dir / ".mount_ok").read_text(encoding="utf-8"), canary_before)

            # tiered_ages=False respects full max_age_hours (4h < 72h -> nothing deleted)
            r_flat = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                incomplete_dir=str(inc_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                incomplete_max_age_hours=24.0,
                now=now,
                apply_actions=True,
                guard=guard,
                tiered_ages=False,
            )
            self.assertEqual(r_flat["applied"], [])
            self.assertTrue(failed_old.exists())

            # tiered_ages=True at +4h cleans ONLY stale complete temp files; incomplete (24h) & regular/symlink/blocked stay
            r_app = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                incomplete_dir=str(inc_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                incomplete_max_age_hours=24.0,
                now=now,
                apply_actions=True,
                guard=guard,
                tiered_ages=True,
            )
            self.assertTrue(r_app["ok"])
            self.assertFalse(failed_old.exists())
            self.assertFalse(unpack_old.exists())
            self.assertTrue(failed_fresh.exists())
            self.assertTrue(regular_old.exists())
            self.assertTrue(symlink_temp.is_symlink())
            self.assertTrue(outside.exists())
            self.assertTrue(nested_dir.exists())
            self.assertTrue(inc_temp.exists())
            self.assertTrue(inc_regular.exists())
            self.assertTrue(movies.is_dir())
            self.assertIn("probe ", (media_dir / ".mount_ok").read_text(encoding="utf-8"))

            # At +25h, stale incomplete temp file and aged-out failed_fresh (>21h) are removed; non-temp regular files remain
            r_inc = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                incomplete_dir=str(inc_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                incomplete_max_age_hours=24.0,
                now=base_ts + 25 * 3600.0,
                apply_actions=True,
                guard=guard,
                tiered_ages=True,
            )
            self.assertFalse(inc_temp.exists())
            self.assertFalse(failed_fresh.exists())
            self.assertTrue(regular_old.exists())
            self.assertTrue(inc_regular.exists())
            self.assertEqual([a["reason"] for a in r_inc["applied"]], ["temp_prefix", "incomplete_temp_prefix"])

    def test_usenet_cleanup_blocks_symlink_root_and_readonly_canary_before_zombies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _data, media_dir, dl_dir, _inc, guard = _make_guard(root)
            sym_root = root / "sym_complete"
            sym_root.symlink_to(dl_dir)
            sab = _SabZombieStub()
            slots = [{"nzo_id": "z1", "filename": "Unlinked.Release.2020", "status": "Queued"}]

            r_sym = run_usenet_cleanup_task(
                downloads_dir=str(sym_root),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=100_000.0,
                apply_actions=True,
                guard=guard,
                sab=sab,
                sab_slots=slots,
                library_movies=[],
                library_series=[],
                active_download_ids=set(),
                cleanup_zombie_slots=True,
            )
            self.assertTrue(r_sym["blocked"])
            self.assertFalse(r_sym["ok"])
            self.assertEqual(sab.deleted, [])

            # Non-writable canary (simulated or real chmod 0o444) blocks BOTH zombie deletion and file deletion
            stale_tmp = dl_dir / "_FAILED_ro.bin"
            stale_tmp.write_bytes(b"x")
            os.utime(stale_tmp, (1000.0, 1000.0))
            hdd_canary = media_dir / ".mount_ok"
            outside = root / "other"
            outside.write_text("keep\n", encoding="utf-8")
            if os.geteuid() != 0:
                os.chmod(hdd_canary, 0o444)
                cleanup_ctx = lambda: os.chmod(hdd_canary, 0o644)  # noqa: E731
            else:
                hdd_canary.unlink()
                hdd_canary.symlink_to(outside)
                cleanup_ctx = lambda: None  # noqa: E731
            try:
                r_ro = run_usenet_cleanup_task(
                    downloads_dir=str(dl_dir),
                    active_titles=set(),
                    mount_ok=True,
                    max_age_hours=72.0,
                    now=100_000.0,
                    apply_actions=True,
                    guard=guard,
                    tiered_ages=True,
                    sab=sab,
                    sab_slots=slots,
                    library_movies=[],
                    library_series=[],
                    active_download_ids=set(),
                    cleanup_zombie_slots=True,
                )
            finally:
                cleanup_ctx()
            self.assertTrue(r_ro["blocked"])
            self.assertFalse(r_ro["ok"])
            self.assertTrue(any("jit_write_probe_failed" in e for e in r_ro["errors"]))
            self.assertEqual(sab.deleted, [])
            self.assertTrue(stale_tmp.exists())

    def test_usenet_cleanup_jit_races_candidate_swap_mount_swap_and_episodes_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _data, _media, dl_dir, _inc, guard = _make_guard(root)
            old_ts = 1000.0
            now = old_ts + 80 * 3600.0

            # 1) Candidate swapped to a new directory (different inode) during JIT refresh
            swap_dir = dl_dir / "Swap.Me.2020"
            swap_dir.mkdir()
            (swap_dir / "old.mkv").write_bytes(b"old")
            os.utime(swap_dir / "old.mkv", (old_ts, old_ts))
            os.utime(swap_dir, (old_ts, old_ts))

            def _swap_during_refresh():
                backup = root / "old_moved"
                swap_dir.rename(backup)
                swap_dir.mkdir()
                (swap_dir / "brand_new.mkv").write_bytes(b"new")
                return set(), set()

            r_swap = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=now,
                apply_actions=True,
                guard=guard,
                refresh_active_refs_fn=_swap_during_refresh,
            )
            self.assertFalse(r_swap["ok"])
            self.assertTrue(any("candidate_changed" in e for e in r_swap["errors"]))
            self.assertTrue((swap_dir / "brand_new.mkv").exists())

            # 2) Candidate newly referenced in fresh queue -> skipped safely
            swap_dir2 = dl_dir / "Just.Queued.2020"
            swap_dir2.mkdir()
            os.utime(swap_dir2, (old_ts, old_ts))
            r_queued = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=now,
                apply_actions=True,
                guard=guard,
                refresh_active_refs_fn=lambda: ({"Just Queued 2020"}, set()),
            )
            self.assertTrue(r_queued["ok"])
            self.assertTrue(swap_dir2.exists())
            self.assertEqual(r_queued["applied"], [])

            # 3) Fresh queue unavailable -> fail closed
            r_qfail = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=now,
                apply_actions=True,
                guard=guard,
                refresh_active_refs_fn=lambda: (None, None),
            )
            self.assertTrue(r_qfail["blocked"])
            self.assertFalse(r_qfail["ok"])
            self.assertTrue(swap_dir2.exists())

            # 4) Fresh mtime update mid-cycle -> skipped safely
            os.utime(swap_dir2, (old_ts, old_ts))

            def _touch_during_refresh():
                (swap_dir2 / "writing.part").write_bytes(b"active")
                os.utime(swap_dir2 / "writing.part", (now - 10.0, now - 10.0))
                return set(), set()

            r_mtime = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=now,
                apply_actions=True,
                guard=guard,
                refresh_active_refs_fn=_touch_during_refresh,
            )
            self.assertTrue(swap_dir2.exists())
            self.assertEqual(r_mtime["applied"], [])

            # 5) Nested blocked marker created mid-cycle -> skipped safely
            mk_dir = dl_dir / "Marker.Race.2020"
            (mk_dir / "sub").mkdir(parents=True)
            os.utime(mk_dir / "sub", (old_ts, old_ts))
            os.utime(mk_dir, (old_ts, old_ts))

            def _marker_during_refresh():
                (mk_dir / "sub" / INTEGRITY_BLOCKED_MARKER).write_text("bad\n", encoding="utf-8")
                return set(), set()

            r_mk = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=now,
                apply_actions=True,
                guard=guard,
                refresh_active_refs_fn=_marker_during_refresh,
            )
            self.assertTrue(mk_dir.exists())
            self.assertEqual(r_mk["applied"], [])

            # 6) Category parent dir swapped to symlink mid-cycle -> mount_swapped abort
            dl2 = root / "complete2"
            tv2 = dl2 / "tv"
            tv2.mkdir(parents=True)
            ep_dir = tv2 / "Show.S01E01.2020"
            ep_dir.mkdir()
            (ep_dir / "ep.mkv").write_bytes(b"v")
            os.utime(ep_dir / "ep.mkv", (old_ts, old_ts))
            os.utime(ep_dir, (old_ts, old_ts))
            outside_tv = root / "outside_tv"
            outside_tv.mkdir()
            (outside_tv / "Show.S01E01.2020").mkdir()

            def _swap_parent():
                tv2.rename(root / "tv_moved")
                tv2.symlink_to(outside_tv)
                return set(), set()

            r_pswap = run_usenet_cleanup_task(
                downloads_dir=str(dl2),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=now,
                apply_actions=True,
                guard=guard,
                refresh_active_refs_fn=_swap_parent,
            )
            self.assertTrue(r_pswap["blocked"])
            self.assertTrue(any("mount_swapped" in e for e in r_pswap["errors"]))
            self.assertTrue((outside_tv / "Show.S01E01.2020").exists())

            # 7) episodes_loader returning None fails closed for matching TV folder (no orphan_timeout delete)
            dl3 = root / "complete3"
            tv3 = dl3 / "tv"
            tv3.mkdir(parents=True)
            ep_err_dir = tv3 / "Harbor.Show.S01E02.2020"
            ep_err_dir.mkdir()
            (ep_err_dir / "ep.mkv").write_bytes(b"v")
            os.utime(ep_err_dir / "ep.mkv", (old_ts, old_ts))
            os.utime(ep_err_dir, (old_ts, old_ts))
            r_ep = run_usenet_cleanup_task(
                downloads_dir=str(dl3),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=now,
                apply_actions=True,
                guard=guard,
                tiered_ages=True,
                library_series=[{"id": 42, "title": "Harbor Show"}],
                episodes_loader=lambda _sid: None,
            )
            self.assertFalse(r_ep["ok"])
            self.assertIn("episodes_unavailable:42", r_ep["errors"])
            self.assertTrue(ep_err_dir.exists())

            # 8) Release folder ending in 4-digit year (.2020) is NOT treated as a 6h numeric_dup_suffix
            year_dir = tv3 / "Year.Ending.Film.2020"
            year_dir.mkdir()
            (year_dir / "film.mkv").write_bytes(b"v")
            os.utime(year_dir / "film.mkv", (old_ts, old_ts))
            os.utime(year_dir, (old_ts, old_ts))
            r_yr = run_usenet_cleanup_task(
                downloads_dir=str(dl3),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=old_ts + 10 * 3600.0,
                apply_actions=True,
                guard=guard,
                tiered_ages=True,
            )
            self.assertTrue(year_dir.exists())
            self.assertEqual(r_yr["applied"], [])

    def test_runtime_wires_zombie_slots_restart_persistence_and_optional_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir, media_dir, dl_dir, _inc, _guard = _make_guard(root)
            state_file = data_dir / "state.json"

            def _settings(dry_run: bool = False, sonarr_url: str = "http://127.0.0.1:8989", sonarr_key: str = "sk") -> SyncSettings:
                return SyncSettings(
                    data_dir=str(data_dir),
                    media_dir=str(media_dir),
                    downloads_dir=str(dl_dir),
                    state_file=str(state_file),
                    heartbeat_file=str(root / "hb"),
                    require_separate_device=False,
                    dry_run=dry_run,
                    enable_usenet_cleanup=True,
                    radarr_url="http://127.0.0.1:7878",
                    radarr_key="rk",
                    sonarr_url=sonarr_url,
                    sonarr_key=sonarr_key,
                    sabnzbd_url="http://127.0.0.1:8080",
                    sabnzbd_key="sbk",
                )

            sab = _SabZombieStub()
            blocked_slot_dir = dl_dir / "Blocked.Slot"
            blocked_slot_dir.mkdir()
            (blocked_slot_dir / INTEGRITY_BLOCKED_MARKER).write_text("bad\n", encoding="utf-8")

            sab.slots = [
                {"nzo_id": "SABnzbd_nzo_OBF1", "filename": "AbCdEfGhIjKlMnOp1234", "status": "Queued"},
                {"nzo_id": "SABnzbd_nzo_ACT1", "filename": "Unknown.Active.Name", "status": "Queued"},
                {"nzo_id": "SABnzbd_nzo_PROC", "filename": "Unlinked.Unpack.Name", "status": "Extracting"},
                {"nzo_id": "SABnzbd_nzo_BLK", "filename": "Unlinked.Blocked.Name", "status": "Queued", "storage": str(blocked_slot_dir)},
                {"nzo_id": "SABnzbd_nzo_EMPTY", "filename": "", "status": "Queued"},
                {"nzo_id": "SABnzbd_nzo_NOSTAT", "filename": "No.Status.Name", "status": ""},
                {"nzo_id": "SABnzbd_nzo_LIB", "filename": "Known.Film.2025.1080p", "status": "Queued"},
            ]
            radarr = _ArrStub(
                items=[{"id": 1, "title": "Known Film", "year": 2025, "hasFile": True}],
                q_records=[{"id": 10, "downloadId": "sabnzbd_nzo_act1", "title": "Other"}],  # case-insensitive match!
            )
            sonarr = _ArrStub(items=[], q_records=[])

            # 1) Dry-run is completely traceless (no state file, no delete, grace NOT advanced)
            rt_dry = media_sync.MediaSyncRuntime(_settings(dry_run=True), apply=False)
            rt_dry.sab, rt_dry.radarr, rt_dry.sonarr = sab, radarr, sonarr  # type: ignore[assignment]
            r_dry = rt_dry.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
            self.assertTrue(r_dry["dry_run"])
            self.assertFalse(state_file.exists())
            self.assertEqual(rt_dry._seen_obfuscated_zombies, set())
            self.assertEqual(sab.deleted, [])

            # 2) Optional service disabled (no sonarr) -> zombie cleanup stays OFF
            rt_noson = media_sync.MediaSyncRuntime(_settings(dry_run=False, sonarr_url="", sonarr_key=""), apply=True)
            rt_noson.sab, rt_noson.radarr = sab, radarr  # type: ignore[assignment]
            rt_noson.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
            self.assertEqual(sab.deleted, [])

            # 3) Apply Cycle 1: obfuscated slot enters grace set and persists atomically (0600)
            if state_file.exists():
                state_file.unlink()
            rt1 = media_sync.MediaSyncRuntime(_settings(dry_run=False), apply=True)
            rt1.sab, rt1.radarr, rt1.sonarr = sab, radarr, sonarr  # type: ignore[assignment]
            rt1.run_cycle(force_all=True, now_epoch=1_800_000_000.0)
            self.assertEqual(sab.deleted, [])
            self.assertIn("SABnzbd_nzo_OBF1", rt1._seen_obfuscated_zombies)
            self.assertEqual(os.stat(state_file).st_mode & 0o777, 0o600)
            persisted = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIn("SABnzbd_nzo_OBF1", persisted["seen_obfuscated_zombies"])

            # 4) Restart: new runtime loads state; malformed SAB queue fails closed without deleting
            sab_bad = _SabZombieStub()
            sab_bad.queue = lambda: {"slots": ["corrupt-slot"]}  # type: ignore[method-assign]
            rt_bad = media_sync.MediaSyncRuntime(_settings(dry_run=False), apply=True)
            rt_bad.sab, rt_bad.radarr, rt_bad.sonarr = sab_bad, radarr, sonarr  # type: ignore[assignment]
            r_bad = rt_bad.run_cycle(force_all=True, now_epoch=1_800_000_010.0)
            self.assertTrue(r_bad["tasks"]["usenet_cleanup"]["blocked"])
            self.assertEqual(sab_bad.deleted, [])

            # 5) Restart with healthy queues: Cycle 2 deletes ONLY obfuscated zombie (always del_files=False)
            rt2 = media_sync.MediaSyncRuntime(_settings(dry_run=False), apply=True)
            rt2.sab, rt2.radarr, rt2.sonarr = sab, radarr, sonarr  # type: ignore[assignment]
            rt2.run_cycle(force_all=True, now_epoch=1_800_000_020.0)
            self.assertEqual(sab.deleted, [("SABnzbd_nzo_OBF1", False)])
            self.assertEqual(rt2._seen_obfuscated_zombies, set())

            # 6) Failed delete keeps nzo in seen set and flags ok=False; JIT refresh abort protects changed slot
            sab_fail = _SabZombieStub(delete_ok=False)
            sab_fail.slots = [{"nzo_id": "z_fail", "filename": "Clear.Zombie.2020", "status": "Queued"}]
            seen_fail = {"z_fail"}
            r_fail = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=1_800_000_030.0,
                apply_actions=True,
                sab=sab_fail,
                sab_slots=sab_fail.slots,
                library_movies=[],
                library_series=[],
                active_download_ids=set(),
                seen_obfuscated_zombies=seen_fail,
                cleanup_zombie_slots=True,
            )
            self.assertFalse(r_fail["ok"])
            self.assertIn("sab_zombie_delete_failed:z_fail", r_fail["errors"])
            self.assertIn("z_fail", seen_fail)

            sab_race = _SabZombieStub()
            sab_race.slots = [{"nzo_id": "z_race", "filename": "Race.Zombie.2020", "status": "Queued"}]
            for fresh_slots, fresh_ids, fresh_titles in (
                ([{"nzo_id": "z_race", "filename": "Race.Zombie.2020", "status": "Repairing"}], set(), set()),
                ([{"nzo_id": "z_race", "filename": "Swapped.Name.2020", "status": "Queued"}], set(), set()),
                ([{"nzo_id": "z_race", "filename": "Race.Zombie.2020", "status": "Queued"}], {"Z_RACE"}, set()),
            ):
                r_race = run_usenet_cleanup_task(
                    downloads_dir=str(dl_dir),
                    active_titles=set(),
                    mount_ok=True,
                    max_age_hours=72.0,
                    now=1_800_000_030.0,
                    apply_actions=True,
                    sab=sab_race,
                    sab_slots=sab_race.slots,
                    library_movies=[],
                    library_series=[],
                    active_download_ids=set(),
                    cleanup_zombie_slots=True,
                    refresh_zombie_context_fn=lambda fs=fresh_slots, fi=fresh_ids, ft=fresh_titles: (fs, fi, ft),
                )
                self.assertEqual(sab_race.deleted, [])
                self.assertTrue(r_race["ok"])

            # Refresh failure aborts fail-closed
            r_jfail = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=1_800_000_030.0,
                apply_actions=True,
                sab=sab_race,
                sab_slots=sab_race.slots,
                library_movies=[],
                library_series=[],
                active_download_ids=set(),
                cleanup_zombie_slots=True,
                refresh_zombie_context_fn=lambda: (None, None, None),
            )
            self.assertTrue(r_jfail["blocked"])
            self.assertEqual(sab_race.deleted, [])

    def test_zombie_status_allowlist_blocks_active_unknown_malformed_and_resets_grace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir, media_dir, dl_dir, _inc, guard = _make_guard(root)
            blocked_statuses = [
                "Downloading",
                "Fetching",
                "Moving",
                "Grabbing",
                "Checking",
                "QuickCheck",
                "Propagating",
                "Extracting",
                "Unpacking",
                "Verifying",
                "Repairing",
                "Running",
                "Completed",
                "Failed",
                "UnknownStatus",
                "",
                "   ",
                None,
                123,
                True,
                ["Queued"],
            ]
            sab = _SabZombieStub()
            seen: set[str] = set()
            slots = [
                {"nzo_id": f"act_{idx}", "filename": f"AbCdEfGhIjKlMnOp{idx:04d}", "status": st}
                for idx, st in enumerate(blocked_statuses)
            ]
            # Malformed identity/metadata & duplicate nzo_id entries must also fail closed
            slots.extend([
                {"nzo_id": 999, "filename": "Bad.Int.Nzo", "status": "Queued"},
                {"nzo_id": "bad_fn", "filename": 123, "status": "Queued"},
                {"nzo_id": "bad_st_path", "filename": "Bad.Storage.Path", "status": "Queued", "storage": 42},
                {"nzo_id": "dup_1", "filename": "Dup.One.Release", "status": "Queued"},
                {"nzo_id": "DUP_1", "filename": "Dup.Two.Release", "status": "Queued"},
            ])
            for _ in range(3):
                r = run_usenet_cleanup_task(
                    downloads_dir=str(dl_dir),
                    active_titles=set(),
                    mount_ok=True,
                    max_age_hours=72.0,
                    now=1_800_000_100.0,
                    apply_actions=True,
                    guard=guard,
                    sab=sab,
                    sab_slots=slots,
                    library_movies=[],
                    library_series=[],
                    active_download_ids=set(),
                    seen_obfuscated_zombies=seen,
                    cleanup_zombie_slots=True,
                )
                self.assertTrue(r["ok"])
                self.assertEqual(r["proposals"], [])
                self.assertEqual(sab.deleted, [])
                self.assertEqual(seen, set())

            # Grace resets when an obfuscated slot switches Queued -> Downloading -> Queued
            sab_g = _SabZombieStub()
            seen_g: set[str] = set()
            def _run_slot(st: str, *, apply: bool = True):
                return run_usenet_cleanup_task(
                    downloads_dir=str(dl_dir),
                    active_titles=set(),
                    mount_ok=True,
                    max_age_hours=72.0,
                    now=1_800_000_100.0,
                    apply_actions=apply,
                    guard=guard,
                    sab=sab_g,
                    sab_slots=[{"nzo_id": "obf_flip", "filename": "AbCdEfGhIjKlMnOp9999", "status": st}],
                    library_movies=[],
                    library_series=[],
                    active_download_ids=set(),
                    seen_obfuscated_zombies=seen_g,
                    cleanup_zombie_slots=True,
                )

            _run_slot("Queued", apply=False)
            self.assertEqual(seen_g, set())
            _run_slot("Queued", apply=True)
            self.assertIn("obf_flip", seen_g)
            self.assertEqual(sab_g.deleted, [])
            _run_slot("Downloading", apply=True)
            self.assertNotIn("obf_flip", seen_g)
            self.assertEqual(sab_g.deleted, [])
            _run_slot("Queued", apply=True)  # starts fresh grace cycle
            self.assertIn("obf_flip", seen_g)
            self.assertEqual(sab_g.deleted, [])
            _run_slot("Queued", apply=False)  # dry-run still deletes nothing
            self.assertEqual(sab_g.deleted, [])
            _run_slot("Queued", apply=True)  # 2nd consecutive idle cycle deletes with del_files=False
            self.assertEqual(sab_g.deleted, [("obf_flip", False)])
            self.assertEqual(seen_g, set())

            # Positive restart check for unchanged Paused obfuscated orphan via MediaSyncRuntime
            state_file = data_dir / "state_paused.json"
            s_cfg = SyncSettings(
                data_dir=str(data_dir),
                media_dir=str(media_dir),
                downloads_dir=str(dl_dir),
                state_file=str(state_file),
                heartbeat_file=str(root / "hb_paused"),
                require_separate_device=False,
                dry_run=False,
                enable_usenet_cleanup=True,
                radarr_url="http://127.0.0.1:7878",
                radarr_key="rk",
                sonarr_url="http://127.0.0.1:8989",
                sonarr_key="sk",
                sabnzbd_url="http://127.0.0.1:8080",
                sabnzbd_key="sbk",
            )
            sab_pz = _SabZombieStub()
            sab_pz.slots = [{"nzo_id": "pz_obf", "filename": "ZzYyXxWwVvUuTtSs1234", "status": "Paused"}]
            rad_pz = _ArrStub(items=[], q_records=[])
            son_pz = _ArrStub(items=[], q_records=[])
            rt1 = media_sync.MediaSyncRuntime(s_cfg, apply=True)
            rt1.sab, rt1.radarr, rt1.sonarr = sab_pz, rad_pz, son_pz  # type: ignore[assignment]
            rt1.run_cycle(force_all=True, now_epoch=1_800_000_200.0)
            self.assertEqual(sab_pz.deleted, [])
            self.assertIn("pz_obf", rt1._seen_obfuscated_zombies)
            rt2 = media_sync.MediaSyncRuntime(s_cfg, apply=True)
            rt2.sab, rt2.radarr, rt2.sonarr = sab_pz, rad_pz, son_pz  # type: ignore[assignment]
            rt2.run_cycle(force_all=True, now_epoch=1_800_000_220.0)
            self.assertEqual(sab_pz.deleted, [("pz_obf", False)])

    def test_zombie_jit_requires_exact_status_and_identity_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _data, _media, dl_dir, _inc, guard = _make_guard(root)

            # Reproduces bp70r: Paused -> Downloading AND every other status/identity/storage drift -> 0 delete + grace reset
            transitions = [
                ("Paused", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Downloading"}], set(), set()),
                ("Paused", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Fetching"}], set(), set()),
                ("Paused", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Moving"}], set(), set()),
                ("Paused", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Extracting"}], set(), set()),
                ("Paused", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Queued"}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Paused"}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Downloading"}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Unknown"}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": ""}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": None}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": 42}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Queued", "storage": "/other"}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "Swapped.Name.2020", "status": "Queued"}], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Queued"}, {"nzo_id": "JIT1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Queued"}], set(), set()),
                ("Queued", [], set(), set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Queued"}], {"JIT1"}, set()),
                ("Queued", [{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": "Queued"}], set(), {"AbCdEfGhIjKlMnOp7777"}),
            ]
            for init_st, fresh_slots, fresh_ids, fresh_titles in transitions:
                sab = _SabZombieStub()
                seen = {"jit1"}
                r = run_usenet_cleanup_task(
                    downloads_dir=str(dl_dir),
                    active_titles=set(),
                    mount_ok=True,
                    max_age_hours=72.0,
                    now=1_800_000_300.0,
                    apply_actions=True,
                    guard=guard,
                    sab=sab,
                    sab_slots=[{"nzo_id": "jit1", "filename": "AbCdEfGhIjKlMnOp7777", "status": init_st}],
                    library_movies=[],
                    library_series=[],
                    active_download_ids=set(),
                    seen_obfuscated_zombies=seen,
                    cleanup_zombie_slots=True,
                    refresh_zombie_context_fn=lambda fs=fresh_slots, fi=fresh_ids, ft=fresh_titles: (fs, fi, ft),
                )
                self.assertTrue(r["ok"])
                self.assertEqual(sab.deleted, [], f"Deleted on {init_st} -> {fresh_slots}")
                self.assertNotIn("jit1", seen, f"Grace not reset on {init_st} -> {fresh_slots}")

            # fresh_titles=None aborts fail-closed
            sab_nt = _SabZombieStub()
            r_nt = run_usenet_cleanup_task(
                downloads_dir=str(dl_dir),
                active_titles=set(),
                mount_ok=True,
                max_age_hours=72.0,
                now=1_800_000_300.0,
                apply_actions=True,
                guard=guard,
                sab=sab_nt,
                sab_slots=[{"nzo_id": "jit_nt", "filename": "Clear.Orphan.Name", "status": "Queued"}],
                library_movies=[],
                library_series=[],
                active_download_ids=set(),
                cleanup_zombie_slots=True,
                refresh_zombie_context_fn=lambda: (
                    [{"nzo_id": "jit_nt", "filename": "Clear.Orphan.Name", "status": "Queued"}],
                    set(),
                    None,
                ),
            )
            self.assertTrue(r_nt["blocked"])
            self.assertEqual(sab_nt.deleted, [])

            # Positive controls: unchanged Queued -> Queued and Paused -> Paused delete with del_files=False
            for stable_st in ("Queued", "Paused"):
                sab_ok = _SabZombieStub()
                seen_ok = {"jit_ok"}
                r_ok = run_usenet_cleanup_task(
                    downloads_dir=str(dl_dir),
                    active_titles=set(),
                    mount_ok=True,
                    max_age_hours=72.0,
                    now=1_800_000_300.0,
                    apply_actions=True,
                    guard=guard,
                    sab=sab_ok,
                    sab_slots=[{"nzo_id": "jit_ok", "filename": "AbCdEfGhIjKlMnOp8888", "status": stable_st}],
                    library_movies=[],
                    library_series=[],
                    active_download_ids=set(),
                    seen_obfuscated_zombies=seen_ok,
                    cleanup_zombie_slots=True,
                    refresh_zombie_context_fn=lambda st=stable_st: (
                        [{"nzo_id": "jit_ok", "filename": "AbCdEfGhIjKlMnOp8888", "status": st}],
                        set(),
                        set(),
                    ),
                )
                self.assertTrue(r_ok["ok"])
                self.assertEqual(sab_ok.deleted, [("jit_ok", False)])
                self.assertEqual(seen_ok, set())


if __name__ == "__main__":
    unittest.main()
