"""Isolated unit & CLI tests for scripts/recyclarr_presets.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import recyclarr_presets as rp  # noqa: E402


class RecyclarrPresetsTests(unittest.TestCase):
    def test_profile_selection_and_de_compact_warning(self) -> None:
        sel_en_c, w_en_c = rp.select_profiles(services=["radarr", "sonarr"], profile_lang="en", resolution="1080p", storage_tier="compact")
        self.assertEqual(w_en_c, [])
        self.assertEqual(sel_en_c[0]["trash_id"], "e8c5acb741363a0dbda67d3978f4912f")  # WEB 1080p
        self.assertEqual(sel_en_c[1]["trash_id"], "72dae194fc92bf828f32cde7744e51a1")  # WEB-1080p

        sel_de_4k, w_de_4k = rp.select_profiles(services=["radarr", "sonarr"], profile_lang="de", resolution="4k", storage_tier="compact")
        self.assertEqual(len(w_de_4k), 1)
        self.assertEqual(sel_de_4k[0]["trash_id"], "27cc3d153c0a799fd139ef1ff4c4cc42")
        self.assertEqual(sel_de_4k[1]["trash_id"], "3b0fa37fddaaefc931b75f2889d4b4f5")

        with self.assertRaises(ValueError):
            rp.select_profiles(services=["jellyfin"], profile_lang="en", resolution="1080p", storage_tier="balanced")
        with self.assertRaises(ValueError):
            rp.select_profiles(services=["radarr"], profile_lang="fr", resolution="1080p", storage_tier="balanced")

    def test_yaml_safe_defaults_no_secrets_no_sources(self) -> None:
        sel, _ = rp.select_profiles(services=["radarr", "sonarr"], profile_lang="de", resolution="1080p", storage_tier="balanced")
        yml = rp.render_recyclarr_yaml(sel)
        self.assertIn("https://schemas.recyclarr.dev/v9/config-schema.json", yml)
        self.assertIn("api_key: !env_var RADARR_API_KEY", yml)
        self.assertIn("api_key: !env_var SONARR_API_KEY", yml)
        self.assertIn("delete_old_custom_formats: false", yml)
        self.assertIn("allowed: false", yml)
        self.assertIn("enabled: false", yml)
        self.assertNotIn("indexer", yml.lower().replace("zero indexers", ""))
        self.assertNotIn("usenet", yml.lower())
        self.assertNotIn("\n    custom_formats:", yml)

    def test_dry_run_no_write_and_hash_bound_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "recyclarr.yml"
            rep_dry = rp.run_generator(services=["radarr", "sonarr"], profile_lang="en", resolution="1080p", output_path=out, apply=False)
            self.assertTrue(rep_dry["ok"])
            self.assertTrue(rep_dry["dry_run"])
            self.assertEqual(rep_dry["status"], "would_create")
            self.assertFalse(out.exists())

            # Missing or wrong confirm_plan refuses apply
            rep_bad = rp.run_generator(services=["radarr", "sonarr"], profile_lang="en", resolution="1080p", output_path=out, apply=True, confirm_plan="0" * 64)
            self.assertFalse(rep_bad["ok"])
            self.assertEqual(rep_bad["status"], "confirm_hash_mismatch")
            self.assertFalse(out.exists())

            # Exact hash applies with 0600 mode
            rep_ok = rp.run_generator(services=["radarr", "sonarr"], profile_lang="en", resolution="1080p", output_path=out, apply=True, confirm_plan=rep_dry["plan_sha256"])
            self.assertTrue(rep_ok["ok"])
            self.assertEqual(rep_ok["status"], "created")
            self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)

            # Second run is idempotent (unchanged, zero backup)
            rep_idem = rp.run_generator(services=["radarr", "sonarr"], profile_lang="en", resolution="1080p", output_path=out, apply=True, confirm_plan=rep_dry["plan_sha256"])
            self.assertTrue(rep_idem["ok"])
            self.assertEqual(rep_idem["status"], "unchanged")
            self.assertFalse(rep_idem["backup_saved"])

    def test_refuses_overwrite_without_flag_and_creates_0600_backup_with_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "recyclarr.yml"
            bk = Path(td) / "recyclarr.yml.bak"
            custom = "# custom user yaml\nradarr: {}\n"
            out.write_text(custom, encoding="utf-8")

            dry = rp.run_generator(services=["radarr"], profile_lang="en", resolution="4k", output_path=out, backup_path=bk, apply=False)
            self.assertEqual(dry["status"], "would_overwrite")

            ref = rp.run_generator(services=["radarr"], profile_lang="en", resolution="4k", output_path=out, backup_path=bk, apply=True, confirm_plan=dry["plan_sha256"])
            self.assertFalse(ref["ok"])
            self.assertEqual(ref["status"], "refused_overwrite")
            self.assertEqual(out.read_text(encoding="utf-8"), custom)
            self.assertFalse(bk.exists())

            upd = rp.run_generator(
                services=["radarr"],
                profile_lang="en",
                resolution="4k",
                output_path=out,
                backup_path=bk,
                allow_overwrite=True,
                apply=True,
                confirm_plan=dry["plan_sha256"],
            )
            self.assertTrue(upd["ok"])
            self.assertTrue(upd["backup_saved"])
            self.assertEqual(stat.S_IMODE(os.stat(bk).st_mode), 0o600)
            self.assertEqual(bk.read_text(encoding="utf-8"), custom)
            self.assertIn("64fb5f9858489bdac2af690e27c8f42f", out.read_text(encoding="utf-8"))

    def test_unsupported_major_and_symlink_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "recyclarr.yml"
            bad_ver = rp.run_generator(services=["radarr"], output_path=out, recyclarr_major=8, apply=True)
            self.assertFalse(bad_ver["ok"])
            self.assertEqual(bad_ver["status"], "unsupported_version")
            self.assertFalse(out.exists())

            real = Path(td) / "real.yml"
            real.write_text("x", encoding="utf-8")
            link = Path(td) / "link.yml"
            link.symlink_to(real)
            sym = rp.run_generator(services=["radarr"], output_path=link, apply=True)
            self.assertFalse(sym["ok"])
            self.assertEqual(sym["status"], "refused_symlink")

            bk_link = Path(td) / "bk_link"
            bk_link.symlink_to(real)
            sym_bk = rp.run_generator(services=["radarr"], output_path=out, backup_path=bk_link, apply=True)
            self.assertFalse(sym_bk["ok"])
            self.assertEqual(sym_bk["status"], "refused_symlink")

    def test_env_presence_warning_never_leaks_key_value(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_f = Path(td) / ".env"
            dummy_val = "SYNTH_RADARR_FIXTURE_RECYCLARR_12345"
            env_f.write_text(f"RADARR_API_KEY={dummy_val}\nSONARR_API_KEY=\n", encoding="utf-8")
            out = Path(td) / "recyclarr.yml"
            rep = rp.run_generator(services=["radarr", "sonarr"], output_path=out, env_file=env_f, apply=False)
            blob = json.dumps(rep)
            self.assertNotIn(dummy_val, blob)
            self.assertTrue(any("SONARR_API_KEY" in w for w in rep["warnings"]))
            self.assertFalse(any("RADARR_API_KEY" in w for w in rep["warnings"]))

    def test_cli_json_and_german_human_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "recyclarr.yml"
            cp_en = subprocess.run(
                [sys.executable, str(SCRIPTS / "recyclarr_presets.py"), "--output", str(out), "--profile-lang", "de", "--lang", "en", "--json"],
                text=True, capture_output=True, check=True, timeout=15,
            )
            cp_de = subprocess.run(
                [sys.executable, str(SCRIPTS / "recyclarr_presets.py"), "--output", str(out), "--profile-lang", "de", "--lang", "de", "--json"],
                text=True, capture_output=True, check=True, timeout=15,
            )
            self.assertEqual(json.loads(cp_en.stdout), json.loads(cp_de.stdout))

            cp_h = subprocess.run(
                [sys.executable, str(SCRIPTS / "recyclarr_presets.py"), "--output", str(out), "--profile-lang", "de", "--lang", "de", "--human"],
                text=True, capture_output=True, check=True, timeout=15,
            )
            self.assertIn("TRaSH-Profil-Generator", cp_h.stdout)
            self.assertIn("DRY-RUN", cp_h.stdout)

    def test_alternative_profile_variants_and_honest_fallbacks(self) -> None:
        sel_de4k, w_de4k = rp.select_profiles(
            services=["radarr", "sonarr"],
            profile_lang="de",
            resolution="4k",
            storage_tier="balanced",
            profile_variant="alternative",
        )
        self.assertEqual(w_de4k, [])
        self.assertEqual(sel_de4k[0]["trash_id"], "425da1ba30711b55d2eb371437ec98d7")
        self.assertEqual(sel_de4k[0]["profile_variant"], "alternative")
        self.assertEqual(sel_de4k[1]["trash_id"], "7324309a7d1e10dc0dc2cea6c70ed852")
        self.assertEqual(sel_de4k[1]["profile_variant"], "alternative")

        sel_en, w_en = rp.select_profiles(
            services=["radarr", "sonarr"],
            profile_lang="en",
            resolution="4k",
            storage_tier="balanced",
            profile_variant="alternative",
        )
        self.assertEqual(sel_en[0]["trash_id"], "64fb5f9858489bdac2af690e27c8f42f")
        self.assertEqual(sel_en[0]["profile_variant"], "standard")
        self.assertEqual(len(w_en), 1)
        self.assertIn("No official TRaSH '(Alternative)'", w_en[0])
        self.assertEqual(sel_en[1]["trash_id"], "dfa5eaae7894077ad6449169b6eb03e0")
        self.assertEqual(sel_en[1]["profile_variant"], "alternative")

        sel_en1080, w_en1080 = rp.select_profiles(
            services=["sonarr"],
            profile_lang="en",
            resolution="1080p",
            storage_tier="balanced",
            profile_variant="alternative",
        )
        self.assertEqual(w_en1080, [])
        self.assertEqual(sel_en1080[0]["trash_id"], "9d142234e45d6143785ac55f5a9e8dc9")

        sel_de1080, w_de1080 = rp.select_profiles(
            services=["radarr", "sonarr"],
            profile_lang="de",
            resolution="1080p",
            storage_tier="balanced",
            profile_variant="alternative",
        )
        self.assertEqual(len(w_de1080), 2)
        self.assertEqual(sel_de1080[0]["trash_id"], "2b90e905c99490edc7c7a5787443748b")
        self.assertEqual(sel_de1080[1]["trash_id"], "dca7e5e9e99c703bcbdaaa471dd40e98")

    def test_audio_codec_hdr_tuning_groups_and_default_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "recyclarr.yml"
            base = rp.run_generator(
                services=["radarr", "sonarr"],
                profile_lang="de",
                resolution="4k",
                storage_tier="balanced",
                output_path=out,
                apply=False,
            )
            self.assertNotIn("custom_format_groups:", base["yaml_preview"])
            self.assertEqual(base["profile_variant"], "standard")
            self.assertEqual(base["audio_tier"], "default")
            self.assertEqual(base["codec_pref"], "default")
            self.assertFalse(base["exclude_dv_no_hdr"])

            tuned = rp.run_generator(
                services=["radarr", "sonarr"],
                profile_lang="de",
                resolution="4k",
                storage_tier="balanced",
                profile_variant="alternative",
                audio_tier="compatible",
                codec_pref="allow-x265",
                exclude_dv_no_hdr=True,
                output_path=out,
                apply=False,
            )
            self.assertNotEqual(base["plan_sha256"], tuned["plan_sha256"])
            yml = tuned["yaml_preview"]
            self.assertIn("custom_format_groups:", yml)
            self.assertIn("delete_old_custom_formats: false", yml)
            self.assertIn("allowed: false", yml)
            self.assertIn("enabled: false", yml)
            # Radarr DE 4K alt skips Audio Formats + Golden Rule UHD, adds DV (w/o HDR fallback)
            self.assertIn("- 9d5acd8f1da78dfbae788182f7605200", yml)
            self.assertIn("- ff204bbcecdd487d1cefcefdbf0c278d", yml)
            self.assertIn("- trash_id: 7fc2751eef7e6bdc70b74136e5e35c76", yml)
            # Sonarr DE 4K alt skips Golden Rule UHD, adds DV (w/o HDR fallback), warns audio no-op
            self.assertIn("- e3f37512790f00d0e89e54fe5e790d1c", yml)
            self.assertIn("- trash_id: d776a1ea912a117d66d83b880ff2055d", yml)
            self.assertTrue(any("not enabled by default" in w for w in tuned["warnings"]))

            hq_en = rp.run_generator(
                services=["sonarr"],
                profile_lang="en",
                resolution="4k",
                profile_variant="alternative",
                audio_tier="hq",
                output_path=out,
                apply=False,
            )
            self.assertIn("- trash_id: e9a1944a254e6f8a9da63083f7ae15cb", hq_en["yaml_preview"])
            self.assertEqual(hq_en["warnings"], [])

            hd_warn = rp.run_generator(
                services=["radarr"],
                profile_lang="en",
                resolution="1080p",
                audio_tier="hq",
                exclude_dv_no_hdr=True,
                output_path=out,
                apply=False,
            )
            self.assertNotIn("custom_format_groups:", hd_warn["yaml_preview"])
            self.assertTrue(any("does not attach '[Audio] Audio Formats'" in w for w in hd_warn["warnings"]))
            self.assertTrue(any("only applies to 4K/UHD" in w for w in hd_warn["warnings"]))

    def test_cli_tuning_flags_json_and_de_human(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "recyclarr.yml"
            cmd = [
                sys.executable,
                str(SCRIPTS / "recyclarr_presets.py"),
                "--output",
                str(out),
                "--services",
                "radarr,sonarr",
                "--profile-lang",
                "de",
                "--resolution",
                "4k",
                "--profile-variant",
                "alternative",
                "--audio-tier",
                "compatible",
                "--codec-pref",
                "allow-x265",
                "--exclude-dv-no-hdr",
            ]
            cp_en = subprocess.run(cmd + ["--lang", "en", "--json"], text=True, capture_output=True, check=True, timeout=15)
            cp_de = subprocess.run(cmd + ["--lang", "de", "--json"], text=True, capture_output=True, check=True, timeout=15)
            parsed_en = json.loads(cp_en.stdout)
            self.assertEqual(parsed_en, json.loads(cp_de.stdout))
            self.assertEqual(parsed_en["profile_variant"], "alternative")
            self.assertEqual(parsed_en["audio_tier"], "compatible")
            self.assertEqual(parsed_en["codec_pref"], "allow-x265")
            self.assertTrue(parsed_en["exclude_dv_no_hdr"])

            cp_h = subprocess.run(cmd + ["--lang", "de", "--human"], text=True, capture_output=True, check=True, timeout=15)
            self.assertIn("Feintuning:", cp_h.stdout)
            self.assertIn("Variante=alternative", cp_h.stdout)
            self.assertIn("Audio=compatible", cp_h.stdout)
            self.assertIn("Codec=allow-x265", cp_h.stdout)

    def test_naming_jellyfin_id_opt_in_and_default_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "recyclarr.yml"
            base = rp.run_generator(services=["radarr", "sonarr"], profile_lang="de", resolution="1080p", output_path=out, apply=False)
            self.assertEqual(base["naming"], "none")
            self.assertNotIn("media_naming:", base["yaml_preview"])

            jf = rp.run_generator(
                services=["radarr", "sonarr"],
                profile_lang="de",
                resolution="1080p",
                naming="jellyfin-id",
                output_path=out,
                apply=False,
            )
            self.assertEqual(jf["naming"], "jellyfin-id")
            self.assertNotEqual(base["plan_sha256"], jf["plan_sha256"])
            yml = jf["yaml_preview"]
            self.assertIn("folder: jellyfin-imdb", yml)
            self.assertIn("standard: jellyfin-imdb", yml)
            self.assertIn("series: jellyfin-tvdb", yml)
            self.assertIn("season: default", yml)
            self.assertIn("daily: default", yml)
            self.assertIn("anime: default", yml)
            self.assertIn("delete_old_custom_formats: false", yml)
            self.assertIn("allowed: false", yml)
            self.assertIn("enabled: false", yml)

            with self.assertRaises(ValueError):
                rp.render_recyclarr_yaml([], naming="plex-invalid")

            # CLI rejects unknown --naming cleanly and accepts jellyfin-id
            bad = subprocess.run(
                [sys.executable, str(SCRIPTS / "recyclarr_presets.py"), "--naming", "plex-invalid", "--output", str(out)],
                text=True, capture_output=True, timeout=15, check=False,
            )
            self.assertNotEqual(bad.returncode, 0)
            ok_de = subprocess.run(
                [sys.executable, str(SCRIPTS / "recyclarr_presets.py"), "--naming", "jellyfin-id", "--output", str(out), "--lang", "de", "--human"],
                text=True, capture_output=True, check=True, timeout=15,
            )
            self.assertIn("Benennung=jellyfin-id", ok_de.stdout)


if __name__ == "__main__":
    unittest.main()
