"""Isolated synthetic tests for backup_configs.sh and restore_from_backup.sh."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKUP_SH = REPO_ROOT / "scripts" / "backup_configs.sh"
RESTORE_SH = REPO_ROOT / "scripts" / "restore_from_backup.sh"


def _make_wal_sqlite(db_path: Path, value: str = "synthetic-ok") -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
        con.execute("INSERT INTO items (label) VALUES (?)", (value,))
        con.commit()
    finally:
        con.close()


def _make_archive(
    archive: Path,
    db_bytes: bytes | None = None,
    *,
    include_compose: bool = True,
    extra_member: tuple[str, bytes, int] | None = None,
    include_env: bool = False,
) -> None:
    with tempfile.TemporaryDirectory() as s:
        sdir = Path(s)
        if include_compose:
            (sdir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        if include_env:
            (sdir / ".env").write_text("EXAMPLE_KEY=placeholder\n", encoding="utf-8")
        if db_bytes is not None:
            snap = sdir / "sqlite_snapshots" / "config" / "app" / "app.db"
            snap.parent.mkdir(parents=True, exist_ok=True)
            snap.write_bytes(db_bytes)
        with tarfile.open(archive, "w:gz") as tf:
            for item in sdir.rglob("*"):
                tf.add(item, arcname=str(item.relative_to(sdir)), recursive=False)
            if extra_member is not None:
                name, payload, mtype = extra_member
                info = tarfile.TarInfo(name=name)
                if mtype == tarfile.SYMTYPE:
                    info.type = tarfile.SYMTYPE
                    info.linkname = payload.decode("utf-8")
                    tf.addfile(info)
                else:
                    info.type = mtype
                    info.size = len(payload)
                    import io
                    tf.addfile(info, io.BytesIO(payload))


class BackupRestoreTests(unittest.TestCase):
    def _base_env(self, tmp: Path) -> dict[str, str]:
        return {
            **os.environ,
            "SOURCE_DIR": str(tmp / "src"),
            "CONFIG_DIR": str(tmp / "src" / "config"),
            "BACKUP_DIR": str(tmp / "bak"),
            "MIRROR_DIR": "",
            "NOTIFY_WEBHOOK_URL": "",
            "OFFSITE_RCLONE_REMOTE": "",
        }

    def test_backup_fails_without_compose(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            (t / "src").mkdir()
            cp = subprocess.run([str(BACKUP_SH)], env=self._base_env(t), text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("docker-compose.yml", cp.stderr + cp.stdout)

    def test_backup_dry_run_creates_no_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            _make_wal_sqlite(src / "config" / "demo" / "demo.db")
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            cp = subprocess.run(
                [str(BACKUP_SH), "--dry-run"],
                env=self._base_env(t),
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
            self.assertIn("Found 1 SQLite database(s)", cp.stdout)
            self.assertFalse((t / "bak").exists())

    def test_backup_creates_valid_archive_excluding_env_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            _make_wal_sqlite(src / "config" / "demo" / "demo.db")
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            (src / ".env").write_text("DUMMY_SECRET=should-not-be-bundled\n", encoding="utf-8")
            cp = subprocess.run([str(BACKUP_SH)], env=self._base_env(t), text=True, capture_output=True, timeout=30)
            self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
            archives = list((t / "bak").glob("mediaserver_configs_*.tar.gz"))
            self.assertEqual(len(archives), 1)
            with tarfile.open(archives[0], "r:gz") as tf:
                names = set(tf.getnames())
            self.assertIn("docker-compose.yml", names)
            self.assertIn("sqlite_snapshots/config/demo/demo.db", names)
            self.assertNotIn(".env", names)

    def test_backup_fails_closed_on_corrupt_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            (src / "config" / "demo").mkdir(parents=True)
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            (src / "config" / "demo" / "bad.db").write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
            env = {**self._base_env(t), "MIN_SQLITE_DBS": "1"}
            cp = subprocess.run([str(BACKUP_SH)], env=env, text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp.returncode, 0)
            self.assertEqual(list((t / "bak").glob("*.tar.gz")), [])

    def test_backup_fails_closed_when_mirror_shares_root_device(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            src.mkdir()
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            mirror_base = t / "media"
            mirror_base.mkdir()
            (mirror_base / ".mount_ok").write_text("ok\n", encoding="utf-8")
            # Deterministically simulate identical device IDs for / and mirror_base even when /tmp is tmpfs.
            fake_bin = t / "bin"
            fake_bin.mkdir()
            real_stat = "/usr/bin/stat" if Path("/usr/bin/stat").exists() else "stat"
            fake_stat = fake_bin / "stat"
            fake_stat.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then\n'
                f'  if [ "$3" = "/" ] || [ "$3" = "{mirror_base}" ]; then echo 4242; exit 0; fi\n'
                "fi\n"
                f'exec {real_stat} "$@"\n',
                encoding="utf-8",
            )
            fake_stat.chmod(0o755)
            env = {
                **self._base_env(t),
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "MEDIA_DIR": str(mirror_base),
                "MIRROR_DIR": str(mirror_base / "backups"),
                "REQUIRE_SEPARATE_MIRROR_MOUNT": "true",
            }
            cp = subprocess.run([str(BACKUP_SH)], env=env, text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("shares device ID", cp.stderr + cp.stdout)

    def test_restore_rejects_path_traversal_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            db = t / "ok.db"
            _make_wal_sqlite(db)
            db_bytes = db.read_bytes()

            bad_trav = t / "trav.tar.gz"
            _make_archive(bad_trav, db_bytes, extra_member=("../evil.txt", b"x", tarfile.REGTYPE))
            cp1 = subprocess.run([str(RESTORE_SH), "--dry-run", str(bad_trav)], text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp1.returncode, 0)
            self.assertIn("traversal", (cp1.stderr + cp1.stdout).lower())

            bad_link = t / "sym.tar.gz"
            _make_archive(bad_link, db_bytes, extra_member=("link_out", b"/etc/passwd", tarfile.SYMTYPE))
            cp2 = subprocess.run([str(RESTORE_SH), "--dry-run", str(bad_link)], text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp2.returncode, 0)
            self.assertIn("symlink", (cp2.stderr + cp2.stdout).lower())

    def test_restore_validates_and_applies_to_isolated_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            db = t / "ok.db"
            _make_wal_sqlite(db, "restored-row")
            arch = t / "good.tar.gz"
            _make_archive(arch, db.read_bytes(), include_env=True)
            target = t / "restore_target"
            cfg_dir = target / "config"
            env = {
                **os.environ,
                "TARGET_DIR": str(target),
                "CONFIG_DIR": str(cfg_dir),
            }

            # Non-interactive without --yes must fail closed
            cp_no_yes = subprocess.run(
                [str(RESTORE_SH), str(arch)],
                env=env,
                stdin=subprocess.DEVNULL,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_no_yes.returncode, 0)
            self.assertFalse(target.exists())

            # Dry-run succeeds without creating target
            cp_dry = subprocess.run(
                [str(RESTORE_SH), "--dry-run", str(arch)],
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_dry.returncode, 0, cp_dry.stderr + cp_dry.stdout)
            self.assertFalse(target.exists())

            # Explicit --yes restores DB and skips .env unless --restore-env
            cp_apply = subprocess.run(
                [str(RESTORE_SH), "--yes", str(arch)],
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_apply.returncode, 0, cp_apply.stderr + cp_apply.stdout)
            restored_db = cfg_dir / "app" / "app.db"
            self.assertTrue(restored_db.is_file())
            self.assertFalse((target / ".env").exists())
            con = sqlite3.connect(str(restored_db))
            try:
                val = con.execute("SELECT label FROM items").fetchone()
            finally:
                con.close()
            self.assertEqual(val, ("restored-row",))

    def test_restore_rejects_corrupt_sqlite_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            arch = t / "corrupt.tar.gz"
            _make_archive(arch, b"SQLite format 3\x00" + b"\xaa" * 4096)
            cp = subprocess.run([str(RESTORE_SH), "--dry-run", str(arch)], text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp.returncode, 0)

    def test_backup_skips_symlinks_and_restore_rejects_empty_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            _make_wal_sqlite(src / "config" / "demo" / "demo.db")
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            outside = t / "outside.db"
            _make_wal_sqlite(outside, "outside")
            os.symlink(outside, src / "config" / "demo" / "linked.db")
            cp_dry = subprocess.run(
                [str(BACKUP_SH), "--dry-run"],
                env=self._base_env(t),
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_dry.returncode, 0, cp_dry.stderr + cp_dry.stdout)
            self.assertIn("Found 1 SQLite database(s)", cp_dry.stdout)

            cp_bak = subprocess.run(
                [str(BACKUP_SH)],
                env=self._base_env(t),
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_bak.returncode, 0, cp_bak.stderr + cp_bak.stdout)
            archives = list((t / "bak").glob("mediaserver_configs_*.tar.gz"))
            self.assertEqual(len(archives), 1)
            with tarfile.open(archives[0], "r:gz") as tf:
                names = set(tf.getnames())
            self.assertIn("sqlite_snapshots/config/demo/demo.db", names)
            self.assertNotIn("sqlite_snapshots/config/demo/linked.db", names)

            empty_arch = t / "empty_snap.tar.gz"
            _make_archive(empty_arch, b"")
            cp_res = subprocess.run(
                [str(RESTORE_SH), "--dry-run", str(empty_arch)],
                env={**os.environ, "MIN_SQLITE_DBS": "1"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_res.returncode, 0)

    def test_backup_dry_run_skips_logs_db_and_lean_caches_and_handles_special_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            src.mkdir()
            cfg = src / "cfg.v1,test"
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            _make_wal_sqlite(cfg / "demo" / "app#1.db", "special-uri")
            _make_wal_sqlite(cfg / "demo" / "logs.db", "skip-logs")
            _make_wal_sqlite(cfg / "recyclarr" / "resources" / "repo.db", "skip-recyclarr")
            _make_wal_sqlite(cfg / "bazarr" / "backup" / "old.db", "skip-bazarr")
            _make_wal_sqlite(cfg / "sonarr" / "Backups" / "old.db", "skip-sonarr")
            (cfg / "radarr" / "MediaCover").mkdir(parents=True)
            (cfg / "radarr" / "MediaCover" / "poster.jpg").write_bytes(b"img")
            (cfg / "jellyfin" / "introskipper").mkdir(parents=True)
            (cfg / "jellyfin" / "introskipper" / "cache.bin").write_bytes(b"tmp")
            (cfg / "recyclarr" / "resources" / "cache.yml").write_text("x: 1\n", encoding="utf-8")
            (cfg / "bazarr" / "backup" / "bazarr.zip").write_bytes(b"zip")
            (cfg / "demo" / "config.xml").write_text("<Config/>\n", encoding="utf-8")
            (cfg / "demo" / "login.settings.json").write_text("{\"ok\":true}\n", encoding="utf-8")
            (cfg / "demo" / "app.log.1").write_text("log\n", encoding="utf-8")
            (cfg / "demo" / "dangling.conf").symlink_to("/nonexistent/target")

            env = {**self._base_env(t), "CONFIG_DIR": str(cfg), "MIN_SQLITE_DBS": "1"}
            cp_dry = subprocess.run([str(BACKUP_SH), "--dry-run"], env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(cp_dry.returncode, 0, cp_dry.stderr + cp_dry.stdout)
            self.assertIn("Found 1 SQLite database(s)", cp_dry.stdout)

            # Real run must fail closed if MIN_SQLITE_DBS=2 (logs.db excluded in both dry-run and real run)
            cp_min = subprocess.run(
                [str(BACKUP_SH), "--dry-run"],
                env={**env, "MIN_SQLITE_DBS": "2"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_min.returncode, 0)

            cp_bak = subprocess.run([str(BACKUP_SH)], env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(cp_bak.returncode, 0, cp_bak.stderr + cp_bak.stdout)
            self.assertIn("Skipped 1 symlink/special", cp_bak.stdout + cp_bak.stderr)
            archives = list((t / "bak").glob("mediaserver_configs_*.tar.gz"))
            self.assertEqual(len(archives), 1)
            with tarfile.open(archives[0], "r:gz") as tf:
                names = set(tf.getnames())
            self.assertIn("sqlite_snapshots/config/demo/app#1.db", names)
            self.assertNotIn("sqlite_snapshots/config/demo/logs.db", names)
            self.assertIn("config/demo/config.xml", names)
            self.assertIn("config/demo/login.settings.json", names)
            self.assertNotIn("config/demo/app.log.1", names)
            self.assertNotIn("config/demo/dangling.conf", names)
            self.assertFalse(any("MediaCover" in n or "introskipper" in n or "recyclarr/resources" in n or "bazarr/backup" in n or "sonarr/Backups" in n for n in names))

            # Archive created by backup_configs.sh must pass restore_from_backup.sh --dry-run
            cp_res = subprocess.run(
                [str(RESTORE_SH), "--dry-run", str(archives[0])],
                env={**os.environ, "MIN_SQLITE_DBS": "1"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_res.returncode, 0, cp_res.stderr + cp_res.stdout)

    def test_backup_rejects_source_symlink_before_committing_archive_and_cleans_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            (src / "scripts").mkdir(parents=True)
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            outside = t / "outside.txt"
            outside.write_text("secret\n", encoding="utf-8")
            os.symlink(outside, src / "scripts" / "evil_link.sh")

            cp = subprocess.run([str(BACKUP_SH)], env=self._base_env(t), text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("Disallowed symlink", cp.stderr + cp.stdout)
            bak = t / "bak"
            self.assertEqual(list(bak.glob("*.tar.gz")), [])
            self.assertEqual(list(bak.glob("*.tmp")), [])

    def test_backup_mirror_checks_mirror_dir_device_and_symlinks_and_retention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            src.mkdir()
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

            # 1) MEDIA_DIR on separate device (9999), MIRROR_DIR accidentally on root device (4242)
            media = t / "media"
            media.mkdir()
            (media / ".mount_ok").write_text("ok\n", encoding="utf-8")
            mirror_on_root = t / "mirror_root"
            mirror_on_root.mkdir()
            fake_bin = t / "bin"
            fake_bin.mkdir()
            real_stat = "/usr/bin/stat" if Path("/usr/bin/stat").exists() else "stat"
            fake_stat = fake_bin / "stat"
            fake_stat.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then\n'
                f'  if [ "$3" = "{media}" ]; then echo 9999; exit 0; fi\n'
                f'  if [ "$3" = "/" ] || [ "$3" = "{mirror_on_root}" ]; then echo 4242; exit 0; fi\n'
                "fi\n"
                f'exec {real_stat} "$@"\n',
                encoding="utf-8",
            )
            fake_stat.chmod(0o755)
            env_split = {
                **self._base_env(t),
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "MEDIA_DIR": str(media),
                "MIRROR_DIR": str(mirror_on_root / "sub"),
                "REQUIRE_SEPARATE_MIRROR_MOUNT": "true",
            }
            cp_split = subprocess.run([str(BACKUP_SH)], env=env_split, text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp_split.returncode, 0)
            self.assertIn("Mirror target", cp_split.stderr + cp_split.stdout)
            self.assertFalse((mirror_on_root / "sub").exists())

            # 2) Symlinked BACKUP_DIR and MIRROR_DIR (with trailing slash) refused
            real_dir = t / "real_dir"
            real_dir.mkdir()
            sym_dir = t / "sym_dir"
            os.symlink(real_dir, sym_dir)
            cp_sym_bak = subprocess.run(
                [str(BACKUP_SH)],
                env={**self._base_env(t), "BACKUP_DIR": str(sym_dir) + "/"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_sym_bak.returncode, 0)
            self.assertIn("BACKUP_DIR is a symlink", cp_sym_bak.stderr + cp_sym_bak.stdout)

            cp_sym_mir = subprocess.run(
                [str(BACKUP_SH)],
                env={**self._base_env(t), "MIRROR_DIR": str(sym_dir) + "/"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_sym_mir.returncode, 0)
            self.assertIn("MIRROR_DIR is a symlink", cp_sym_mir.stderr + cp_sym_mir.stdout)

            # 3) Non-positive retention days refused when pruning is enabled
            cp_ret = subprocess.run(
                [str(BACKUP_SH)],
                env={**self._base_env(t), "BACKUP_PRUNE_ENABLED": "true", "BACKUP_RETENTION_DAYS": "0"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_ret.returncode, 0)
            self.assertIn("BACKUP_RETENTION_DAYS", cp_ret.stderr + cp_ret.stdout)

    def test_backup_mirror_rejects_same_device_as_backup_config_or_data_and_keeps_subs_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            cfg = src / "config"
            _make_wal_sqlite(cfg / "jellyfin" / "data" / "jellyfin.db", "jf-ok")
            (cfg / "jellyfin" / "data" / "subtitles" / "en.srt").parent.mkdir(parents=True)
            (cfg / "jellyfin" / "data" / "subtitles" / "en.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
            (cfg / "jellyfin" / "plugins" / "DemoPlugin_1.0.0").mkdir(parents=True)
            (cfg / "jellyfin" / "plugins" / "DemoPlugin_1.0.0" / "Demo.dll").write_bytes(b"dll")
            (cfg / "jellyfin" / "plugins" / "configurations").mkdir(parents=True)
            (cfg / "jellyfin" / "plugins" / "configurations" / "Demo.xml").write_text("<Cfg/>\n", encoding="utf-8")
            (cfg / "maintainerr" / "ui").mkdir(parents=True)
            (cfg / "maintainerr" / "ui" / "app.js").write_text("// ui\n", encoding="utf-8")
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

            data_d = t / "data"
            data_d.mkdir()
            (data_d / ".mount_ok").write_text("ok\n", encoding="utf-8")
            media_d = data_d / "media"
            media_d.mkdir()
            (media_d / ".mount_ok").write_text("ok\n", encoding="utf-8")
            bak_d = t / "bak"
            bak_d.mkdir()
            mir_same_data = data_d / "mirror"
            mir_same_data.mkdir()

            real_stat = "/usr/bin/stat" if Path("/usr/bin/stat").exists() else "stat"

            def _make_fake_stat(name: str, mapping: dict[Path, int]) -> Path:
                fbin = t / name
                fbin.mkdir(exist_ok=True)
                fstat = fbin / "stat"
                lines = [
                    "#!/bin/sh",
                    'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then',
                ]
                for pth, dev in mapping.items():
                    lines.append(f'  if [ "$3" = "{pth}" ]; then echo {dev}; exit 0; fi')
                lines += ["fi", f'exec {real_stat} "$@"']
                fstat.write_text("\n".join(lines) + "\n", encoding="utf-8")
                fstat.chmod(0o755)
                return fbin

            # 1) MEDIA_DIR empty + DATA_DEV == MIRROR_DEV (8888) != ROOT_DEV (4242) -> rejected
            fbin1 = _make_fake_stat(
                "bin1",
                {Path("/"): 4242, bak_d: 4242, cfg: 4242, data_d: 8888, mir_same_data: 8888},
            )
            cp1 = subprocess.run(
                [str(BACKUP_SH)],
                env={
                    **self._base_env(t),
                    "PATH": f"{fbin1}:{os.environ.get('PATH', '')}",
                    "BACKUP_DIR": str(bak_d),
                    "DATA_DIR": str(data_d),
                    "MEDIA_DIR": "",
                    "MIRROR_DIR": str(mir_same_data),
                    "REQUIRE_SEPARATE_MIRROR_MOUNT": "true",
                },
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp1.returncode, 0)
            self.assertIn("DATA_DIR", cp1.stderr + cp1.stdout)
            self.assertEqual(list(mir_same_data.glob("*.tar.gz")), [])

            # 2) BACKUP_DIR on separate device 7777 == MIRROR_DIR 7777 -> rejected even with MEDIA_DIR=9999
            fbin2 = _make_fake_stat(
                "bin2",
                {Path("/"): 4242, bak_d: 7777, cfg: 4242, media_d: 9999, mir_same_data: 7777},
            )
            cp2 = subprocess.run(
                [str(BACKUP_SH)],
                env={
                    **self._base_env(t),
                    "PATH": f"{fbin2}:{os.environ.get('PATH', '')}",
                    "BACKUP_DIR": str(bak_d),
                    "DATA_DIR": str(data_d),
                    "MEDIA_DIR": str(media_d),
                    "MIRROR_DIR": str(mir_same_data),
                    "REQUIRE_SEPARATE_MIRROR_MOUNT": "true",
                },
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp2.returncode, 0)
            self.assertIn("BACKUP_DIR", cp2.stderr + cp2.stdout)

            # 3) CONFIG_DIR on separate device 6666 == MIRROR_DIR 6666 -> rejected
            fbin3 = _make_fake_stat(
                "bin3",
                {Path("/"): 4242, bak_d: 4242, cfg: 6666, media_d: 9999, mir_same_data: 6666},
            )
            cp3 = subprocess.run(
                [str(BACKUP_SH)],
                env={
                    **self._base_env(t),
                    "PATH": f"{fbin3}:{os.environ.get('PATH', '')}",
                    "BACKUP_DIR": str(bak_d),
                    "DATA_DIR": str(data_d),
                    "MEDIA_DIR": str(media_d),
                    "MIRROR_DIR": str(mir_same_data),
                    "REQUIRE_SEPARATE_MIRROR_MOUNT": "true",
                },
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp3.returncode, 0)
            self.assertIn("CONFIG_DIR", cp3.stderr + cp3.stdout)

            # 4) Legitimate single-HDD layout (ROOT/BACKUP/CONFIG=4242, DATA/MEDIA/MIRROR=9999) succeeds,
            # warns about MIN_SQLITE_DBS=0, and preserves subtitles, plugin binaries, and plugin configs.
            fbin4 = _make_fake_stat(
                "bin4",
                {Path("/"): 4242, bak_d: 4242, cfg: 4242, data_d: 9999, media_d: 9999, mir_same_data: 9999},
            )
            cp4 = subprocess.run(
                [str(BACKUP_SH)],
                env={
                    **self._base_env(t),
                    "PATH": f"{fbin4}:{os.environ.get('PATH', '')}",
                    "BACKUP_DIR": str(bak_d),
                    "DATA_DIR": str(data_d),
                    "MEDIA_DIR": str(media_d),
                    "MIRROR_DIR": str(mir_same_data),
                    "REQUIRE_SEPARATE_MIRROR_MOUNT": "true",
                },
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp4.returncode, 0, cp4.stderr + cp4.stdout)
            self.assertIn("MIN_SQLITE_DBS=0", cp4.stdout)
            mir_archives = list(mir_same_data.glob("*.tar.gz"))
            self.assertEqual(len(mir_archives), 1)
            with tarfile.open(mir_archives[0], "r:gz") as tf:
                names = set(tf.getnames())
            self.assertIn("config/jellyfin/data/subtitles/en.srt", names)
            self.assertIn("config/jellyfin/plugins/DemoPlugin_1.0.0/Demo.dll", names)
            self.assertIn("config/jellyfin/plugins/configurations/Demo.xml", names)
            self.assertIn("config/maintainerr/ui/app.js", names)

    def test_backup_rclone_validation_and_verify_before_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            src.mkdir()
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            fake_bin = t / "bin"
            fake_bin.mkdir()
            call_log = t / "rclone_calls.log"
            fake_rclone = fake_bin / "rclone"
            fake_rclone.write_text(
                "#!/bin/sh\n"
                f'echo "$@" >> "{call_log}"\n'
                'case "$1" in\n'
                '  listremotes) echo "cryptbak:"; exit 0 ;;\n'
                '  copy) exit 0 ;;\n'
                '  lsf)\n'
                '    if [ "${FAKE_LSF_EMPTY:-0}" = "1" ]; then exit 0; fi\n'
                '    shift\n'
                '    for a in "$@"; do last="$a"; done\n'
                '    echo "$last"; exit 0 ;;\n'
                '  delete) exit 0 ;;\n'
                'esac\n'
                'exit 1\n',
                encoding="utf-8",
            )
            fake_rclone.chmod(0o755)
            base = {
                **self._base_env(t),
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "OFFSITE_RCLONE_REMOTE": "cryptbak",
                "OFFSITE_RCLONE_FOLDER": "safe-backups",
                "OFFSITE_PRUNE_ENABLED": "true",
                "OFFSITE_RETENTION_DAYS": "7",
            }

            # Unsafe folder traversal rejected before invoking rclone
            cp_bad = subprocess.run(
                [str(BACKUP_SH)],
                env={**base, "OFFSITE_RCLONE_FOLDER": "../escape"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_bad.returncode, 0)
            self.assertFalse(call_log.exists())

            # Upload missing from rclone lsf -> fail closed BEFORE rclone delete
            cp_miss = subprocess.run(
                [str(BACKUP_SH)],
                env={**base, "FAKE_LSF_EMPTY": "1"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_miss.returncode, 0)
            self.assertIn("verification failed", cp_miss.stderr + cp_miss.stdout)
            calls_miss = call_log.read_text(encoding="utf-8")
            self.assertIn("copy ", calls_miss)
            self.assertIn("lsf ", calls_miss)
            self.assertNotIn("delete ", calls_miss)

            # Upload verified by rclone lsf -> proceeds to rclone delete
            call_log.unlink()
            cp_ok = subprocess.run([str(BACKUP_SH)], env=base, text=True, capture_output=True, timeout=30)
            self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr + cp_ok.stdout)
            calls_ok = call_log.read_text(encoding="utf-8")
            self.assertIn("delete ", calls_ok)

    def test_backup_rclone_listremotes_avoids_sigpipe_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            src.mkdir()
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            fake_bin = t / "bin"
            fake_bin.mkdir()
            call_log = t / "rclone_calls.log"
            fake_rclone = fake_bin / "rclone"
            fake_rclone.write_text(
                "#!/bin/sh\n"
                f'echo "$@" >> "{call_log}"\n'
                'case "$1" in\n'
                '  listremotes)\n'
                '    case "${FAKE_LR_MODE:-slow_match}" in\n'
                '      slow_match)\n'
                '        echo "cryptbak:"\n'
                '        sleep 0.05\n'
                '        i=0\n'
                '        while [ "$i" -lt 2000 ]; do\n'
                '          echo "other_remote_${i}_padding_xxxxxxxxxxxxxxxxxxxxxxxxxxxx:"\n'
                '          i=$((i + 1))\n'
                '        done\n'
                '        exit 0 ;;\n'
                '      missing)\n'
                '        echo "other_a:"\n'
                '        echo "other_b:"\n'
                '        exit 0 ;;\n'
                '      partial_error)\n'
                '        echo "cryptbak:"\n'
                '        exit 2 ;;\n'
                '    esac ;;\n'
                '  copy) exit 0 ;;\n'
                '  lsf)\n'
                '    shift\n'
                '    for a in "$@"; do last="$a"; done\n'
                '    echo "$last"; exit 0 ;;\n'
                '  delete) exit 0 ;;\n'
                'esac\n'
                'exit 1\n',
                encoding="utf-8",
            )
            fake_rclone.chmod(0o755)
            base = {
                **self._base_env(t),
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "OFFSITE_RCLONE_REMOTE": "cryptbak",
                "OFFSITE_RCLONE_FOLDER": "safe-backups",
                "OFFSITE_PRUNE_ENABLED": "true",
                "OFFSITE_RETENTION_DAYS": "7",
            }

            # 1) Match before slow trailing multi-line output (>64 KiB) must NOT trigger SIGPIPE
            cp_sig = subprocess.run([str(BACKUP_SH)], env={**base, "FAKE_LR_MODE": "slow_match"}, text=True, capture_output=True, timeout=30)
            self.assertEqual(cp_sig.returncode, 0, cp_sig.stderr + cp_sig.stdout)
            calls_sig = call_log.read_text(encoding="utf-8")
            self.assertIn("copy ", calls_sig)
            self.assertIn("delete ", calls_sig)

            # 2) Missing remote fails closed with no copy/prune
            call_log.unlink()
            cp_miss = subprocess.run([str(BACKUP_SH)], env={**base, "FAKE_LR_MODE": "missing"}, text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp_miss.returncode, 0)
            self.assertIn("not configured", cp_miss.stderr + cp_miss.stdout)
            calls_miss = call_log.read_text(encoding="utf-8")
            self.assertNotIn("copy ", calls_miss)
            self.assertNotIn("delete ", calls_miss)

            # 3) Real listremotes error fails closed even with matching partial output (no copy/prune)
            call_log.unlink()
            cp_err = subprocess.run([str(BACKUP_SH)], env={**base, "FAKE_LR_MODE": "partial_error"}, text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp_err.returncode, 0)
            self.assertIn("listremotes failed", cp_err.stderr + cp_err.stdout)
            calls_err = call_log.read_text(encoding="utf-8")
            self.assertNotIn("copy ", calls_err)
            self.assertNotIn("delete ", calls_err)

    def test_restore_rejects_system_dir_symlinks_and_protects_unrelated_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            db = t / "ok.db"
            _make_wal_sqlite(db, "safe-row")
            arch = t / "good.tar.gz"
            with tempfile.TemporaryDirectory() as s:
                sdir = Path(s)
                (sdir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
                (sdir / ".env").write_text("EXAMPLE=placeholder\n", encoding="utf-8")
                snap = sdir / "sqlite_snapshots" / "config" / "app" / "app.db"
                snap.parent.mkdir(parents=True, exist_ok=True)
                snap.write_bytes(db.read_bytes())
                ds = sdir / "data_states"
                ds.mkdir()
                (ds / "media_sync_state.json").write_text("{\"ok\":true}\n", encoding="utf-8")
                with tarfile.open(arch, "w:gz") as tf:
                    for item in sdir.rglob("*"):
                        tf.add(item, arcname=str(item.relative_to(sdir)), recursive=False)

            # 1) Dangerous system directory rejected
            cp_sys = subprocess.run(
                [str(RESTORE_SH), "--dry-run", str(arch)],
                env={**os.environ, "TARGET_DIR": "/etc", "CONFIG_DIR": str(t / "cfg")},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_sys.returncode, 0)
            self.assertIn("unsafe system directory", cp_sys.stderr + cp_sys.stdout)

            # 2) Symlinked archive path rejected
            sym_arch = t / "link.tar.gz"
            os.symlink(arch, sym_arch)
            cp_sym_arch = subprocess.run(
                [str(RESTORE_SH), "--dry-run", str(sym_arch)],
                env={**os.environ, "TARGET_DIR": str(t / "tgt"), "CONFIG_DIR": str(t / "tgt" / "config")},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_sym_arch.returncode, 0)
            self.assertIn("symlink archive", cp_sym_arch.stderr + cp_sym_arch.stdout)

            # 3) Dry-run explicitly reports skipped .env when --restore-env not set
            tgt = t / "tgt"
            data_dir = t / "data"
            cp_dry = subprocess.run(
                [str(RESTORE_SH), "--dry-run", str(arch)],
                env={**os.environ, "TARGET_DIR": str(tgt), "CONFIG_DIR": str(tgt / "config"), "DATA_DIR": str(data_dir)},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_dry.returncode, 0, cp_dry.stderr + cp_dry.stdout)
            self.assertIn(".env (skipped", cp_dry.stdout)

            # 4) Destination symlink under CONFIG_DIR aborts with zero external overwrite
            outside = t / "outside.db"
            outside.write_bytes(b"KEEP-ME")
            (tgt / "config" / "app").mkdir(parents=True)
            os.symlink(outside, tgt / "config" / "app" / "app.db")
            cp_dst_sym = subprocess.run(
                [str(RESTORE_SH), "--yes", str(arch)],
                env={**os.environ, "TARGET_DIR": str(tgt), "CONFIG_DIR": str(tgt / "config")},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp_dst_sym.returncode, 0)
            self.assertIn("destination symlink", cp_dst_sym.stderr + cp_dst_sym.stdout)
            self.assertEqual(outside.read_bytes(), b"KEEP-ME")
            self.assertFalse((tgt / "docker-compose.yml").exists())

            # 5) Clean apply with --restore-env & --restore-data-states keeps unrelated JSON mode untouched
            (tgt / "config" / "app" / "app.db").unlink()
            data_dir.mkdir()
            unrelated = data_dir / "other.json"
            unrelated.write_text("{\"keep\":true}\n", encoding="utf-8")
            unrelated.chmod(0o644)
            cp_ok = subprocess.run(
                [str(RESTORE_SH), "--yes", "--restore-env", "--restore-data-states", str(arch)],
                env={**os.environ, "TARGET_DIR": str(tgt), "CONFIG_DIR": str(tgt / "config"), "DATA_DIR": str(data_dir)},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr + cp_ok.stdout)
            self.assertEqual((tgt / ".env").stat().st_mode & 0o777, 0o600)
            self.assertEqual((data_dir / "media_sync_state.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual(unrelated.stat().st_mode & 0o777, 0o644)

    def test_restore_blocks_running_containers_unless_stop_containers_passed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            db = t / "ok.db"
            _make_wal_sqlite(db, "after-stop")
            arch = t / "good.tar.gz"
            _make_archive(arch, db.read_bytes())
            target = t / "stack"
            target.mkdir()
            (target / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            (target / "marker.txt").write_text("before", encoding="utf-8")
            (target / "config" / "app").mkdir(parents=True)
            (target / "config" / "app" / "app.db").write_bytes(b"OLD")

            state_flag = t / "stopped.flag"
            fake_bin = t / "bin"
            fake_bin.mkdir()
            fake_docker = fake_bin / "docker"
            fake_docker.write_text(
                "#!/bin/sh\n"
                'for arg in "$@"; do\n'
                '  if [ "$arg" = "stop" ]; then touch "' + str(state_flag) + '"; exit 0; fi\n'
                '  if [ "$arg" = "ps" ]; then\n'
                '    if [ -f "' + str(state_flag) + '" ]; then exit 0; fi\n'
                '    echo "deadbeef1234"; exit 0\n'
                '  fi\n'
                'done\n'
                'exit 1\n',
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "TARGET_DIR": str(target),
                "CONFIG_DIR": str(target / "config"),
            }

            # Dry-run warns about running container without modifying anything
            cp_dry = subprocess.run([str(RESTORE_SH), "--dry-run", str(arch)], env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(cp_dry.returncode, 0, cp_dry.stderr + cp_dry.stdout)
            self.assertIn("Running container(s) detected", cp_dry.stdout)
            self.assertFalse(state_flag.exists())

            # Apply without --stop-containers fails closed
            cp_refuse = subprocess.run([str(RESTORE_SH), "--yes", str(arch)], env=env, text=True, capture_output=True, timeout=30)
            self.assertNotEqual(cp_refuse.returncode, 0)
            self.assertIn("Refusing to overwrite live SQLite", cp_refuse.stderr + cp_refuse.stdout)
            self.assertEqual((target / "config" / "app" / "app.db").read_bytes(), b"OLD")

            # Apply with --stop-containers stops container, re-verifies, and restores
            cp_stop = subprocess.run(
                [str(RESTORE_SH), "--yes", "--stop-containers", str(arch)],
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_stop.returncode, 0, cp_stop.stderr + cp_stop.stdout)
            self.assertTrue(state_flag.exists())
            con = sqlite3.connect(str(target / "config" / "app" / "app.db"))
            try:
                self.assertEqual(con.execute("SELECT label FROM items").fetchone(), ("after-stop",))
            finally:
                con.close()

    def test_restore_dry_run_rejects_missing_compose_file(self) -> None:
        # Maps to Ref test_backup_isolated.py::test_restore_dry_run_rejects_missing_compose_file
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            db = t / "ok.db"
            _make_wal_sqlite(db, "no-compose")
            con = sqlite3.connect(str(db))
            try:
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                con.close()
            arch = t / "missing_compose.tar.gz"
            _make_archive(arch, db.read_bytes(), include_compose=False)
            cp = subprocess.run(
                [str(RESTORE_SH), "--dry-run", str(arch)],
                env={**os.environ, "MIN_SQLITE_DBS": "1"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("docker-compose.yml missing from archive", cp.stderr + cp.stdout)

    def test_backup_fails_closed_when_min_sqlite_count_not_met(self) -> None:
        # Maps to Ref test_backup_isolated.py::test_backup_fails_closed_when_min_sqlite_count_not_met
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            _make_wal_sqlite(src / "config" / "demo" / "demo.db", "only-one")
            (src / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            env = {**self._base_env(t), "MIN_SQLITE_DBS": "5"}
            cp = subprocess.run(
                [str(BACKUP_SH)],
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("Expected at least 5", cp.stderr + cp.stdout)
            bak = t / "bak"
            if bak.exists():
                self.assertEqual(list(bak.glob("*.tar.gz")), [])
                self.assertEqual(list(bak.glob("*.tmp")), [])

    def test_restore_preserves_project_subdirs_modes_hashes_and_same_name_files(self) -> None:
        import hashlib
        import stat

        def _sha(p: Path) -> str:
            return hashlib.sha256(p.read_bytes()).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            src = t / "src"
            bak = t / "bak"
            dst = t / "dst"
            (src / "compose").mkdir(parents=True)
            (src / "scripts" / "toolkit").mkdir(parents=True)
            (src / "host" / "systemd").mkdir(parents=True)
            (src / "docker-compose.yml").write_text("services:\n  demo:\n    image: alpine:3.20\n", encoding="utf-8")
            (src / "README.md").write_text("root-readme\n", encoding="utf-8")
            (src / "requirements-banners.txt").write_text("# optional banner deps\n", encoding="utf-8")
            (src / "compose" / "README.md").write_text("compose-readme\n", encoding="utf-8")
            (src / "compose" / "media-sync.Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
            (src / "scripts" / "README.md").write_text("scripts-readme\n", encoding="utf-8")
            exec_sh = src / "scripts" / "run_demo.sh"
            exec_sh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            exec_sh.chmod(0o755)
            (src / "scripts" / "toolkit" / "helper.py").write_text("VALUE = 42\n", encoding="utf-8")
            (src / "host" / "README.md").write_text("host-readme\n", encoding="utf-8")
            (src / "host" / "systemd" / "demo.service").write_text("[Unit]\nDescription=Demo\n", encoding="utf-8")

            # 9 synthetic WAL SQLite DBs simulating real multi-service backup
            db_rels = [f"config/svc{i}/svc{i}.db" for i in range(9)]
            for idx, rel in enumerate(db_rels):
                _make_wal_sqlite(src / rel, f"row-{idx}")

            cp_bak = subprocess.run(
                [str(BACKUP_SH)],
                env={**self._base_env(t), "MIN_SQLITE_DBS": "9"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_bak.returncode, 0, cp_bak.stderr + cp_bak.stdout)
            arch = next(bak.glob("mediaserver_configs_*.tar.gz"))

            # 1. Dry-run creates zero files/dirs
            cp_dry = subprocess.run(
                [str(RESTORE_SH), "--dry-run", str(arch)],
                env={**os.environ, "TARGET_DIR": str(dst), "CONFIG_DIR": str(dst / "config"), "MIN_SQLITE_DBS": "9"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_dry.returncode, 0, cp_dry.stderr + cp_dry.stdout)
            self.assertFalse(dst.exists())

            # 2. Restore into empty target preserves exact relative paths, hashes, modes, and all 9 DBs
            cp_res = subprocess.run(
                [str(RESTORE_SH), "--yes", str(arch)],
                env={**os.environ, "TARGET_DIR": str(dst), "CONFIG_DIR": str(dst / "config"), "MIN_SQLITE_DBS": "9"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_res.returncode, 0, cp_res.stderr + cp_res.stdout)

            expected_files = [
                "docker-compose.yml",
                "README.md",
                "requirements-banners.txt",
                "compose/README.md",
                "compose/media-sync.Dockerfile",
                "scripts/README.md",
                "scripts/run_demo.sh",
                "scripts/toolkit/helper.py",
                "host/README.md",
                "host/systemd/demo.service",
            ]
            for rel in expected_files:
                self.assertTrue((dst / rel).is_file(), f"missing restored path: {rel}")
                self.assertEqual(_sha(dst / rel), _sha(src / rel), f"hash mismatch: {rel}")
            # Confirm NO flattened copies leaked to TARGET_DIR root
            for leaked in ("run_demo.sh", "media-sync.Dockerfile", "toolkit", "systemd"):
                self.assertFalse((dst / leaked).exists(), f"flattened leak in TARGET_DIR: {leaked}")
            self.assertEqual(stat.S_IMODE((dst / "scripts" / "run_demo.sh").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((dst / "scripts" / "toolkit" / "helper.py").stat().st_mode), 0o644)

            for idx, rel in enumerate(db_rels):
                con = sqlite3.connect(str(dst / rel))
                try:
                    self.assertEqual(con.execute("PRAGMA quick_check").fetchone(), ("ok",))
                    self.assertEqual(con.execute("SELECT label FROM items").fetchone(), (f"row-{idx}",))
                finally:
                    con.close()

            # 3. Existing unrelated user files survive intact when restoring over TARGET_DIR
            keep_root = dst / "user_notes.txt"
            keep_script = dst / "scripts" / "user_custom.sh"
            keep_root.write_text("keep-me-root\n", encoding="utf-8")
            keep_script.write_text("keep-me-script\n", encoding="utf-8")
            cp_res2 = subprocess.run(
                [str(RESTORE_SH), "--yes", str(arch)],
                env={**os.environ, "TARGET_DIR": str(dst), "CONFIG_DIR": str(dst / "config"), "MIN_SQLITE_DBS": "9"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp_res2.returncode, 0, cp_res2.stderr + cp_res2.stdout)
            self.assertEqual(keep_root.read_text(encoding="utf-8"), "keep-me-root\n")
            self.assertEqual(keep_script.read_text(encoding="utf-8"), "keep-me-script\n")

            # 4. Fail-closed Phase 1 guards (symlinked dir, symlinked nested dir, file/dir type conflicts)
            #    must refuse BEFORE writing docker-compose.yml or any other file!
            outside = t / "outside"
            outside.mkdir()
            for case in ("sym_top", "sym_nested", "file_at_dir", "dir_at_file", "dir_at_root_file"):
                bad_dst = t / f"bad_{case}"
                bad_dst.mkdir()
                sentinel = bad_dst / "existing.txt"
                sentinel.write_text("untouched\n", encoding="utf-8")
                if case == "sym_top":
                    os.symlink(outside, bad_dst / "scripts")
                elif case == "sym_nested":
                    (bad_dst / "scripts").mkdir()
                    os.symlink(outside, bad_dst / "scripts" / "toolkit")
                elif case == "file_at_dir":
                    (bad_dst / "compose").write_text("not-a-dir\n", encoding="utf-8")
                elif case == "dir_at_file":
                    (bad_dst / "scripts" / "run_demo.sh").mkdir(parents=True)
                elif case == "dir_at_root_file":
                    (bad_dst / "docker-compose.yml").mkdir()
                cp_bad = subprocess.run(
                    [str(RESTORE_SH), "--yes", str(arch)],
                    env={**os.environ, "TARGET_DIR": str(bad_dst), "CONFIG_DIR": str(bad_dst / "config")},
                    text=True,
                    capture_output=True,
                    timeout=30,
                )
                self.assertNotEqual(cp_bad.returncode, 0, f"case {case} should fail closed")
                self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched\n")
                self.assertFalse((bad_dst / "README.md").exists(), f"case {case} partially wrote README.md")
                self.assertFalse((bad_dst / "host" / "systemd" / "demo.service").exists(), f"case {case} partially wrote host/")
                self.assertEqual(list(outside.iterdir()), [], f"case {case} wrote outside target")


if __name__ == "__main__":
    unittest.main()
