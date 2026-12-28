"""Isolated tests for DE/EN installer localization, JSON stability, safety parity, and README.de.md."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import install as install_cli  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_i18n as i18n  # noqa: E402


class InstallerI18nTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schema = ic.load_schema()
        self.de = i18n.load_i18n_catalog("de")

    def test_de_catalog_covers_every_schema_id_and_ui_key(self) -> None:
        self.assertEqual(self.de["schema_version"], self.schema["schema_version"])
        self.assertEqual(set(self.de["ui"].keys()), set(i18n.UI_STRINGS_EN.keys()))
        self.assertEqual(set(self.de["badges"].keys()), set(i18n.BADGES_EN.keys()))
        self.assertEqual(set(self.de["risk_levels"].keys()), {"low", "medium", "high", "critical"})

        for group in ("categories", "hardware_tiers", "base_fields", "profiles", "overlays", "options", "host_actions"):
            schema_ids = {e["id"] for e in self.schema[group]}
            de_ids = set(self.de[group].keys())
            self.assertEqual(de_ids, schema_ids, f"Translation ID mismatch in group '{group}'")
            for entry in self.schema[group]:
                tr = self.de[group][entry["id"]]
                self.assertTrue(tr.get("title"), f"Missing DE title for {group}:{entry['id']}")
                self.assertTrue(tr.get("description"), f"Missing DE description for {group}:{entry['id']}")
                if "prerequisites" in entry:
                    self.assertEqual(
                        len(tr.get("prerequisites", [])),
                        len(entry["prerequisites"]),
                        f"Prerequisite count mismatch for {group}:{entry['id']}",
                    )
                if "impact" in entry:
                    self.assertTrue(tr.get("impact"), f"Missing DE impact for {group}:{entry['id']}")
                if "manual_steps" in entry:
                    self.assertEqual(
                        len(tr.get("manual_steps", [])),
                        len(entry["manual_steps"]),
                        f"manual_steps count mismatch for {group}:{entry['id']}",
                    )

        # Every prerequisite check ID produced by check_prerequisites() has DE translations
        prereq_ids = {c["id"] for c in ic.check_prerequisites()["checks"]}
        self.assertEqual(set(self.de["prereq_checks"].keys()), prereq_ids)

    def test_json_outputs_and_plans_identical_between_en_and_de(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = ic.default_config(self.schema)
            cfg["base"].update({
                "timezone": "UTC",
                "config_dir": str(root / "config"),
                "data_root": str(root / "data"),
                "media_dir": str(root / "media"),
                "transcode_dir": str(root / "transcode"),
                "backup_dir": str(root / "backups"),
                "mount_guard_require_separate_device": False,
                "tier": "compact",
            })
            cfg["profiles"] = ["media-management", "usenet", "automation"]
            cfg["overlays"] = ["integrity-hooks"]

            script = str(SCRIPTS / "install.py")
            for extra in (
                ["--dump-schema"],
                ["--list-options", "--json"],
                ["--config-json", json.dumps(cfg), "--validate-only", "--json"],
                [
                    "--config-json", json.dumps(cfg),
                    "--env-output", str(root / ".env"),
                    "--state-file", str(root / "state.json"),
                    "--plan", "--json",
                ],
            ):
                cp_en = subprocess.run([sys.executable, script, "--lang", "en", *extra], text=True, capture_output=True, timeout=20)
                cp_de = subprocess.run([sys.executable, script, "--lang", "de", *extra], text=True, capture_output=True, timeout=20)
                self.assertEqual(cp_en.returncode, 0, cp_en.stderr)
                self.assertEqual(cp_de.returncode, 0, cp_de.stderr)
                self.assertEqual(json.loads(cp_en.stdout), json.loads(cp_de.stdout))

            # Applied .env and state files are byte-identical in EN and DE
            for lang, sub in (("en", "out_en"), ("de", "out_de")):
                cp_app = subprocess.run(
                    [
                        sys.executable, script, "--lang", lang,
                        "--config-json", json.dumps(cfg),
                        "--env-output", str(root / sub / ".env"),
                        "--state-file", str(root / sub / "state.json"),
                        "--apply", "--yes", "--json",
                    ],
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(cp_app.returncode, 0, cp_app.stderr + cp_app.stdout)
            self.assertEqual(
                (root / "out_en" / ".env").read_text(encoding="utf-8"),
                (root / "out_de" / ".env").read_text(encoding="utf-8"),
            )
            self.assertEqual(
                (root / "out_en" / "state.json").read_text(encoding="utf-8"),
                (root / "out_de" / "state.json").read_text(encoding="utf-8"),
            )

    def test_de_human_output_and_error_translation(self) -> None:
        script = str(SCRIPTS / "install.py")
        cp_list = subprocess.run([sys.executable, script, "--lang", "de", "--list-options"], text=True, capture_output=True, timeout=20)
        self.assertEqual(cp_list.returncode, 0)
        for token in ("Zweck:", "Voraussetzungen:", "Auswirkung:", "EBML-Medienintegritäts-Hooks", "KRITISCH"):
            self.assertIn(token, cp_list.stdout)

        cp_pre = subprocess.run([sys.executable, script, "--lang", "de", "--check-prereqs"], text=True, capture_output=True, timeout=20)
        self.assertEqual(cp_pre.returncode, 0)
        self.assertIn("Voraussetzungsprüfung", cp_pre.stdout)

        bad_cfg = ic.default_config(self.schema)
        bad_cfg["overlays"] = ["integrity-hooks"]
        cp_val = subprocess.run(
            [sys.executable, script, "--lang", "de", "--config-json", json.dumps(bad_cfg), "--validate-only"],
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp_val.returncode, 2)
        self.assertIn("benötigt mindestens eines dieser Profile", cp_val.stderr)

        # --dump-i18n de works cleanly
        cp_i18n = subprocess.run([sys.executable, script, "--dump-i18n", "de"], text=True, capture_output=True, timeout=20)
        self.assertEqual(cp_i18n.returncode, 0)
        self.assertEqual(json.loads(cp_i18n.stdout)["lang"], "de")

    def test_de_interactive_confirmation_and_backward_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_out = root / ".env"
            state_out = root / "state.json"

            # Unsupported language rejected
            cp_bad_lang = subprocess.run(
                [sys.executable, str(SCRIPTS / "install.py"), "--lang", "fr", "--list-options"],
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertNotEqual(cp_bad_lang.returncode, 0)

            # Backward compatibility: omitting --lang defaults to English
            cp_def = subprocess.run(
                [sys.executable, str(SCRIPTS / "install.py"), "--list-options"],
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(cp_def.returncode, 0)
            self.assertIn("Purpose:", cp_def.stdout)
            self.assertIn("Prerequisites:", cp_def.stdout)

            # German interactive mode keeps identical CONFIRM token (refuses non-matching word)
            # Base fields (10), review profiles (j), select autoheal (9th profile), decline rest,
            # overlays (n), advanced (n), prepare_dirs (n), apply now (j), confirm risky ("BESTAETIGEN" -> refused!)
            answers = [
                "UTC", str(root / "cfg"), str(root / "data"), str(root / "media"),
                str(root / "tc"), str(root / "bak"), "", "127.0.0.1", "n", "compact",
                "j",
                "n", "n", "n", "n", "n", "n", "n", "n", "j", "n", "n", "n", "n",
                "n", "n", "n",
                "j",
                "BESTAETIGEN",
            ]
            with mock.patch("builtins.input", side_effect=answers):
                with mock.patch.object(sys.stdin, "isatty", return_value=True):
                    rc = install_cli.main(["--lang", "de", "--env-output", str(env_out), "--state-file", str(state_out)])
            self.assertEqual(rc, 0)
            self.assertFalse(env_out.exists())
            self.assertFalse(state_out.exists())

            # Interactive abort with 'q' writes nothing
            with mock.patch("builtins.input", return_value="q"):
                with mock.patch.object(sys.stdin, "isatty", return_value=True):
                    rc_abort = install_cli.main(["--lang", "de", "--env-output", str(env_out), "--state-file", str(state_out)])
            self.assertEqual(rc_abort, 0)
            self.assertFalse(env_out.exists())

    def test_readme_de_language_links_and_key_sections(self) -> None:
        en_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        de_text = (REPO_ROOT / "README.de.md").read_text(encoding="utf-8")
        self.assertIn("[Deutsch](README.de.md)", en_text)
        self.assertIn("[English](README.md)", de_text)
        self.assertIn("312", en_text)
        self.assertIn("312", de_text)
        self.assertIn("scripts/install.py --lang de", en_text)
        self.assertIn("scripts/install.py --lang de", de_text)
        self.assertIn("rechtmäßig", de_text.lower())
        self.assertIn("lawfully obtained", de_text.lower())
        self.assertIn("127.0.0.1", de_text)
        self.assertIn("Dry-run", de_text)


if __name__ == "__main__":
    unittest.main()
