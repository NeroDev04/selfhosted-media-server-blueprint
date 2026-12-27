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


if __name__ == "__main__":
    unittest.main()
