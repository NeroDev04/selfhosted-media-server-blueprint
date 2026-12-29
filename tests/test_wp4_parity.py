#!/usr/bin/env python3
"""Static CLI / Web / Schema / Compose / DE-i18n parity check (WP-4 / PR-WIZ-03).

Fails deterministically if bootstrap preset flags, schema options, .env.example
defaults, Compose references, or German i18n labels drift apart.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
import re
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import bootstrap_stack  # noqa: E402
from toolkit import bootstrap_presets as bp  # noqa: E402
from toolkit import installer_core as ic  # noqa: E402

# Explicitly justified CLI-only bootstrap options (intentionally empty after WP-4:
# every preset/realtime-monitor option is mirrored in scripts/web_panel.py).
CLI_ONLY_ALLOWLIST: frozenset[str] = frozenset()

# Explicitly justified Compose-only expert environment variables kept out of the
# beginner installer wizard / installer_schema.json (neutral default 0, no new caps).
EXPERT_COMPOSE_ONLY_ALLOWLIST: frozenset[str] = frozenset({
    "JELLYFIN_OOM_SCORE_ADJ",
    "SABNZBD_OOM_SCORE_ADJ",
    "PROWLARR_OOM_SCORE_ADJ",
    "RADARR_OOM_SCORE_ADJ",
    "SONARR_OOM_SCORE_ADJ",
    "BAZARR_OOM_SCORE_ADJ",
    "SEERR_OOM_SCORE_ADJ",
    "MAINTAINERR_OOM_SCORE_ADJ",
    "RECYCLARR_OOM_SCORE_ADJ",
    "MEDIA_SYNC_OOM_SCORE_ADJ",
    "BESZEL_OOM_SCORE_ADJ",
    "BESZEL_AGENT_OOM_SCORE_ADJ",
    "DOZZLE_OOM_SCORE_ADJ",
    "SOCKET_PROXY_OOM_SCORE_ADJ",
    "DIUN_OOM_SCORE_ADJ",
    "AUTOHEAL_OOM_SCORE_ADJ",
    "CLOUDFLARED_OOM_SCORE_ADJ",
    "TAILSCALE_OOM_SCORE_ADJ",
    "CODE_SERVER_OOM_SCORE_ADJ",
    "CADDY_OOM_SCORE_ADJ",
    "THERMAL_OOM_SCORE_ADJ",
})

SCHEMA_110_NEW_ENV_KEYS: frozenset[str] = frozenset({
    "MEDIA_SYNC_LANG",
    "NOTIFY_LANG",
    "MEDIA_SYNC_INSTALL_BANNERS",
    "MEDIA_SYNC_LIVE_CARDS_MODE",
    "MEDIA_SYNC_LIVE_CARDS_SHOW_REQUESTER",
    "MEDIA_SYNC_LIVE_CARDS_SHOW_STORAGE",
    "MEDIA_SYNC_LIVE_CARDS_POSTER_HOSTS",
    "RECYCLARR_MEM_LIMIT",
})

BOOTSTRAP_UI_ELEMENT_MAP: dict[str, tuple[str, str]] = {
    "enable_jellyfin_realtime_monitor": ("bootstrap-jf-realtime-cb", "bootstrap_jf_realtime_lbl"),
    "jellyfin_id_naming": ("bootstrap-jf-naming-cb", "bootstrap_jf_naming_lbl"),
    "delay_minutes": ("bootstrap-delay-input", "bootstrap_delay_lbl"),
    "delay_bypass_cf_score": ("bootstrap-delay-bypass-input", "bootstrap_delay_bypass_lbl"),
    "arr_auto_unmonitor": ("bootstrap-arr-unmonitor-cb", "bootstrap_arr_unmonitor_lbl"),
    "arr_delete_empty_folders": ("bootstrap-arr-empty-dirs-cb", "bootstrap_arr_empty_dirs_lbl"),
    "arr_remove_completed": ("bootstrap-arr-remove-completed-cb", "bootstrap_arr_remove_completed_lbl"),
    "arr_remove_failed": ("bootstrap-arr-remove-failed-cb", "bootstrap_arr_remove_failed_lbl"),
    "prowlarr_anime_categories": ("bootstrap-prowlarr-anime-cb", "bootstrap_prowlarr_anime_lbl"),
    "sab_low_impact": ("bootstrap-sab-low-impact-cb", "bootstrap_sab_low_impact_lbl"),
    "sab_safety": ("bootstrap-sab-safety-cb", "bootstrap_sab_safety_lbl"),
    "sab_allow_internal_host": ("bootstrap-sab-host-cb", "bootstrap_sab_host_lbl"),
    "bazarr_link": ("bootstrap-bazarr-link-cb", "bootstrap_bazarr_link_lbl"),
    "bazarr_defaults": ("bootstrap-bazarr-defaults-cb", "bootstrap_bazarr_defaults_lbl"),
}


def _parse_env_example(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _extract_js_web_ui_block(js_text: str, lang: str) -> str:
    m = re.search(rf"\b{lang}:\s*\{{(.*?)\n  \}},", js_text, flags=re.DOTALL)
    if not m:
        raise AssertionError(f"Could not locate WEB_UI.{lang} block in app.js")
    return m.group(1)


def _check_bootstrap_parity(
    *,
    expected_flags: set[str],
    web_panel_src: str,
    plan_hash_params: set[str],
    index_html_src: str,
    app_js_src: str,
) -> list[str]:
    errors: list[str] = []
    en_block = _extract_js_web_ui_block(app_js_src, "en")
    de_block = _extract_js_web_ui_block(app_js_src, "de")
    for flag in sorted(expected_flags):
        if flag in CLI_ONLY_ALLOWLIST:
            continue
        if flag not in plan_hash_params:
            errors.append(f"compute_bootstrap_plan_sha256 missing param: {flag}")
        if f'"{flag}"' not in web_panel_src:
            errors.append(f"web_panel.py missing key reference: {flag}")
        mapping = BOOTSTRAP_UI_ELEMENT_MAP.get(flag)
        if not mapping:
            errors.append(f"BOOTSTRAP_UI_ELEMENT_MAP missing entry: {flag}")
            continue
        el_id, lbl_key = mapping
        if f'id="{el_id}"' not in index_html_src:
            errors.append(f"index.html missing control id={el_id!r} for {flag}")
        if f'"{flag}"' not in app_js_src and f"{flag}:" not in app_js_src:
            errors.append(f"app.js missing payload wiring for {flag}")
        if f"{lbl_key}:" not in en_block:
            errors.append(f"app.js WEB_UI.en missing label key: {lbl_key}")
        if f"{lbl_key}:" not in de_block:
            errors.append(f"app.js WEB_UI.de missing label key: {lbl_key}")
    return errors


def _check_schema_parity(
    *,
    schema: dict,
    de_catalog: dict,
    env_map: dict[str, str],
) -> list[str]:
    errors: list[str] = []
    de_opts = de_catalog.get("options", {})
    for opt in schema.get("options", []):
        oid = opt["id"]
        env_key = opt["env_key"]
        if env_key not in env_map:
            errors.append(f".env.example missing active key {env_key} for schema option {oid}")
        else:
            raw_default = opt["default"]
            expected = ("true" if raw_default else "false") if isinstance(raw_default, bool) else str(raw_default)
            if env_map[env_key] != expected:
                errors.append(
                    f".env.example default mismatch for {env_key}: got {env_map[env_key]!r}, schema expects {expected!r}"
                )
        de_entry = de_opts.get(oid)
        if not isinstance(de_entry, dict):
            errors.append(f"installer_i18n_de.json missing options.{oid}")
        else:
            for field in ("title", "description", "impact"):
                if not str(de_entry.get(field) or "").strip():
                    errors.append(f"installer_i18n_de.json options.{oid}.{field} is empty")
    return errors


class WP4ParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = ic.load_schema()
        cls.de_catalog = json.loads((SCRIPTS / "toolkit" / "installer_i18n_de.json").read_text(encoding="utf-8"))
        cls.env_example_text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        cls.env_map = _parse_env_example(cls.env_example_text)
        cls.compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        cls.thermal_text = (REPO_ROOT / "compose" / "thermal-linux-example.yml").read_text(encoding="utf-8")
        cls.web_panel_src = (SCRIPTS / "web_panel.py").read_text(encoding="utf-8")
        cls.index_html_src = (SCRIPTS / "web_panel_static" / "index.html").read_text(encoding="utf-8")
        cls.app_js_src = (SCRIPTS / "web_panel_static" / "app.js").read_text(encoding="utf-8")

    def test_bootstrap_cli_web_plan_hash_and_i18n_parity(self) -> None:
        extra_params = set(inspect.signature(bp.validate_preset_extras).parameters.keys())
        expected_flags = extra_params | {"enable_jellyfin_realtime_monitor"}
        plan_hash_params = set(inspect.signature(bootstrap_stack.compute_bootstrap_plan_sha256).parameters.keys())
        errors = _check_bootstrap_parity(
            expected_flags=expected_flags,
            web_panel_src=self.web_panel_src,
            plan_hash_params=plan_hash_params,
            index_html_src=self.index_html_src,
            app_js_src=self.app_js_src,
        )
        self.assertEqual(errors, [], "\n".join(errors))

        # Every flag in compute_bootstrap_plan_sha256 must also appear inside its hashed dict literal.
        hash_fn_src = inspect.getsource(bootstrap_stack.compute_bootstrap_plan_sha256)
        for flag in sorted(expected_flags):
            self.assertIn(f'"{flag}":', hash_fn_src, f"compute_bootstrap_plan_sha256 ignores {flag}")

        # Negative self-check: dropping one flag must fail deterministically.
        neg_errs = _check_bootstrap_parity(
            expected_flags=expected_flags,
            web_panel_src=self.web_panel_src.replace('"bazarr_defaults"', '"removed_flag"'),
            plan_hash_params=plan_hash_params - {"sab_safety"},
            index_html_src=self.index_html_src,
            app_js_src=self.app_js_src.replace("bootstrap_jf_realtime_lbl:", "removed_lbl:"),
        )
        self.assertTrue(any("bazarr_defaults" in e for e in neg_errs), neg_errs)
        self.assertTrue(any("sab_safety" in e for e in neg_errs), neg_errs)
        self.assertTrue(any("bootstrap_jf_realtime_lbl" in e for e in neg_errs), neg_errs)

    def test_schema_110_env_compose_and_de_i18n_parity(self) -> None:
        self.assertEqual(self.schema["schema_version"], "1.1.0")
        self.assertEqual(self.de_catalog["schema_version"], "1.1.0")

        errors = _check_schema_parity(schema=self.schema, de_catalog=self.de_catalog, env_map=self.env_map)
        self.assertEqual(errors, [], "\n".join(errors))

        schema_env_keys = {o["env_key"] for o in self.schema["options"]}
        missing_110 = sorted(SCHEMA_110_NEW_ENV_KEYS - schema_env_keys)
        self.assertEqual(missing_110, [], f"Missing schema 1.1.0 keys: {missing_110}")

        for env_key in sorted(SCHEMA_110_NEW_ENV_KEYS):
            self.assertIn(env_key, self.compose_text, f"docker-compose.yml missing reference to {env_key}")

        # Ensure every exact message added in WP-4 is localized in installer_i18n_de.json.
        exact_de = self.de_catalog.get("exact_messages", {})
        for en_msg in (
            "RECYCLARR_MEM_LIMIT below 384m may cause cgroup OOMKilled (exit 137) during `recyclarr sync --preview`.",
            "options.media_sync_live_cards_poster_hosts must contain comma-separated exact hostnames only (no wildcards, schemes, or paths).",
            "options.recyclarr_mem_limit must use a positive integer with k, m, or g suffix (e.g. 384m).",
        ):
            self.assertIn(en_msg, exact_de, f"installer_i18n_de.json exact_messages missing: {en_msg}")

        # Ensure both wizards handle `type: "string"` options and sidebar badge is synced.
        self.assertIn('opt.type === "string" || opt.type === "path"', self.app_js_src)
        self.assertIn('schema-version-badge', self.index_html_src)
        self.assertIn("v1.1.0 schema", self.index_html_src)
        install_py_src = (SCRIPTS / "install.py").read_text(encoding="utf-8")
        self.assertIn('opt["type"] in ("string", "path")', install_py_src)

        # Negative self-check: dropping one DE option entry or changing one .env default fails cleanly.
        broken_de = {"options": {k: v for k, v in self.de_catalog["options"].items() if k != "recyclarr_mem_limit"}}
        broken_env = dict(self.env_map)
        broken_env["RECYCLARR_MEM_LIMIT"] = "128m"
        neg_errs = _check_schema_parity(schema=self.schema, de_catalog=broken_de, env_map=broken_env)
        self.assertTrue(any("installer_i18n_de.json missing options.recyclarr_mem_limit" in e for e in neg_errs), neg_errs)
        self.assertTrue(any("default mismatch for RECYCLARR_MEM_LIMIT" in e for e in neg_errs), neg_errs)

    def test_oom_score_adj_expert_compose_only_allowlist(self) -> None:
        all_compose = self.compose_text + "\n" + self.thermal_text
        found_in_env = {k for k in self.env_map if k.endswith("_OOM_SCORE_ADJ")}
        found_in_compose = set(re.findall(r"\$\{([A-Z0-9_]+_OOM_SCORE_ADJ):-", all_compose))
        schema_env_keys = {o["env_key"] for o in self.schema["options"]}

        self.assertEqual(len(EXPERT_COMPOSE_ONLY_ALLOWLIST), 21)
        self.assertEqual(found_in_env, EXPERT_COMPOSE_ONLY_ALLOWLIST)
        self.assertEqual(found_in_compose, EXPERT_COMPOSE_ONLY_ALLOWLIST)
        for k in sorted(EXPERT_COMPOSE_ONLY_ALLOWLIST):
            self.assertEqual(self.env_map[k], "0", f"{k} must stay neutral default 0 in .env.example")
        self.assertEqual(sorted(schema_env_keys & EXPERT_COMPOSE_ONLY_ALLOWLIST), [])

    def test_delay_bypass_error_key_present_in_both_web_languages(self) -> None:
        en_block = _extract_js_web_ui_block(self.app_js_src, "en")
        de_block = _extract_js_web_ui_block(self.app_js_src, "de")
        for key in ("bootstrap_delay_bypass_err", "bootstrap_delay_bypass_desc", "bootstrap_delay_err"):
            self.assertIn(f"{key}:", en_block, f"WEB_UI.en missing {key}")
            self.assertIn(f"{key}:", de_block, f"WEB_UI.de missing {key}")


if __name__ == "__main__":
    unittest.main()
