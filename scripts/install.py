#!/usr/bin/env python3
"""Interactive Linux Installer & Non-Interactive JSON CLI (Presentation Layer).

All schema definitions, validation rules, dependency checks, and execution live
in ``scripts/toolkit/installer_schema.json`` and ``scripts/toolkit/installer_core.py`` so
a future web control panel can share the exact same logic without duplication.

DE/EN localization lives centrally in ``scripts/toolkit/installer_i18n.py`` and
``scripts/toolkit/installer_i18n_de.json`` (English is default; machine-readable
``--json`` outputs, schema IDs, defaults, and safety gates stay language-independent).

Safety guarantees:
  - Defaults strictly to dry-run (no files or directories modified).
  - Never prompts for, accepts, logs, or commits API keys, passwords, or tokens.
  - Never runs sudo, never modifies firewall rules, never fetches remote scripts,
    and never starts containers automatically.
  - Refuses to overwrite an existing .env without explicit confirmation /
    --allow-overwrite (and preserves existing local secret lines verbatim).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from toolkit import installer_core as ic  # noqa: E402
from toolkit import installer_doctor as doctor  # noqa: E402
from toolkit import installer_i18n as i18n  # noqa: E402

REPO_ROOT = SCRIPTS_DIR.parent


class _AbortInstall(Exception):
    """Raised cleanly when the user aborts the interactive walkthrough."""


def _ask(prompt: str, default: str = "", *, lang: str = i18n.DEFAULT_LANG) -> str:
    suffix = f" [{default}]" if default != "" else ""
    abort_txt = i18n.t("abort_suffix", lang)
    try:
        raw = input(f"{prompt}{suffix}{abort_txt}: ").strip()
    except (EOFError, KeyboardInterrupt):
        raise _AbortInstall from None
    if raw.lower() in ("q", "quit", "abort", "exit"):
        raise _AbortInstall
    return raw if raw != "" else default


def _ask_yes_no(prompt: str, default: bool = False, *, lang: str = i18n.DEFAULT_LANG) -> bool:
    hint = "Y/n" if default else "y/N"
    abort_txt = i18n.t("abort_suffix", lang)
    try:
        raw = input(f"{prompt} [{hint}]{abort_txt}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        raise _AbortInstall from None
    if raw in ("q", "quit", "abort", "exit"):
        raise _AbortInstall
    if not raw:
        return default
    return raw in ("y", "yes", "j", "ja", "true", "1") if lang == "de" else raw in ("y", "yes", "true", "1")


def _print_prereqs(report: dict[str, Any], *, lang: str = i18n.DEFAULT_LANG) -> None:
    host = report["host"]
    unk = i18n.t("unknown", lang)
    print(i18n.t("step1_title", lang))
    print(i18n.t("host_line", lang, os=host["os"], machine=host["machine"], python=host["python"]))
    print(
        i18n.t(
            "hw_line",
            lang,
            cpu=host["cpu_count"],
            ram=host["mem_total_mib"] or unk,
            free=host["root_free_gib"] or unk,
            tier=host["recommended_tier"],
        )
    )
    print(
        i18n.t(
            "ids_line",
            lang,
            puid=host["puid"],
            pgid=host["pgid"],
            dgid=host["docker_gid"] or "n/a",
            vgid=host["video_gid"] or "n/a",
            rgid=host["render_gid"] or "n/a",
            gpu=host["suggested_gpu_overlay"],
        )
    )
    for chk in report["checks"]:
        b = i18n.badge(str(chk["status"]), lang)
        title, detail = i18n.localize_prereq_check(chk, host, lang)
        print(f"  {b} {title}: {detail}")


def _print_entry_card(
    group: str,
    entry: dict[str, Any],
    *,
    selected: bool | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> None:
    loc = i18n.localize_entry(group, entry, lang)
    risk = i18n.localize_risk(str(entry.get("risk_level", "low")), lang)
    default_txt = json.dumps(entry.get("default"))
    state_tag = ""
    if selected is not None:
        state_tag = i18n.badge("enabled" if selected else "off", lang)
    print(
        i18n.t(
            "card_header",
            lang,
            title=loc["title"],
            id=entry["id"],
            risk=risk,
            default=default_txt,
            state=state_tag,
        )
    )
    print(i18n.t("card_purpose", lang, text=loc["description"]))
    prereqs = loc.get("prerequisites") or []
    if prereqs:
        print(i18n.t("card_prereqs", lang, text="; ".join(prereqs)))
    if loc.get("impact"):
        print(i18n.t("card_impact", lang, text=loc["impact"]))


def _print_plan_summary(
    plan: dict[str, Any],
    *,
    schema: dict[str, Any] | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> None:
    val = plan["validation"]
    print(i18n.t("plan_title", lang))
    print(i18n.t("plan_schema_version", lang, val=plan["schema_version"]))
    mode_val = i18n.t("plan_mode_dry" if plan["dry_run"] else "plan_mode_apply", lang)
    print(i18n.t("plan_mode", lang, val=mode_val))
    env_tag = i18n.t("plan_env_exists" if plan["existing_env_detected"] else "plan_env_new", lang)
    print(i18n.t("plan_env", lang, path=plan["env_output"], tag=env_tag))
    if plan["existing_env_preserved_secrets_count"]:
        print(i18n.t("plan_preserved_secrets", lang, count=plan["existing_env_preserved_secrets_count"]))
    print(i18n.t("plan_state", lang, path=plan["state_output"]))
    print(
        i18n.t(
            "plan_tier",
            lang,
            tier=plan["resource_tier"],
            mem=plan["jellyfin_limits"]["memory"],
            cpus=plan["jellyfin_limits"]["cpus"],
        )
    )
    profs_val = ", ".join(plan["profiles"]) if plan["profiles"] else i18n.t("plan_none_jf", lang)
    ovs_val = ", ".join(plan["overlays"]) if plan["overlays"] else i18n.t("plan_none", lang)
    print(i18n.t("plan_profiles", lang, val=profs_val))
    print(i18n.t("plan_overlays", lang, val=ovs_val))
    print(i18n.t("plan_compose_cmd", lang, cmd=plan["compose_command"]))
    if plan["directories_planned"]:
        print(i18n.t("plan_dirs", lang, count=len(plan["directories_planned"])))
    if plan["env_changes_vs_example"]:
        print(i18n.t("plan_overrides", lang, count=len(plan["env_changes_vs_example"])))
    if val["warnings"]:
        print(i18n.t("plan_warnings", lang))
        for w in val["warnings"]:
            print(f"  [WARN] {i18n.localize_message(w, lang, schema=schema)}")
    if val["requires_confirmations"]:
        print(i18n.t("plan_confirmations", lang))
        for c in val["requires_confirmations"]:
            rl = i18n.localize_risk(c["risk_level"], lang)
            print(f"  [{rl}] {c['id']}: {i18n.localize_message(c['reason'], lang, schema=schema)}")
    if val["errors"]:
        print(i18n.t("plan_errors", lang))
        for e in val["errors"]:
            print(f"  [ERROR] {i18n.localize_message(e, lang, schema=schema)}")


def _print_doctor_report(report: dict[str, Any], *, schema: dict[str, Any] | None = None, lang: str = i18n.DEFAULT_LANG) -> None:
    print(i18n.t("doctor_title", lang))
    state_key = f"doctor_state_{report['install_state']}"
    state_label = i18n.t(state_key, lang) if state_key in i18n.UI_STRINGS_EN else str(report["install_state"])
    print(i18n.t("doctor_state_line", lang, state=state_label, code=report["exit_code"]))
    rec = report.get("recovery") or {}
    if rec.get("install_in_progress"):
        print(i18n.t("doctor_recovery_line", lang, phase=rec.get("phase") or "unknown"))
    if report.get("profiles"):
        print(i18n.t("plan_profiles", lang, val=", ".join(report["profiles"])))
    if report.get("overlays"):
        print(i18n.t("plan_overlays", lang, val=", ".join(report["overlays"])))
    if report.get("secret_presence"):
        print(i18n.t("doctor_secrets_title", lang))
        for key, status in sorted(report["secret_presence"].items()):
            st_lbl = i18n.t("doctor_secret_present" if status == "present" else "doctor_secret_missing", lang)
            print(f"  - {key}: {st_lbl}")
    if report.get("services"):
        print(i18n.t("doctor_services_title", lang))
        for svc in report["services"]:
            badge_name = "ok" if svc["status"] == "ok" else ("warn" if svc["status"] == "warn" else "missing")
            b = i18n.badge(badge_name, lang)
            tag = f" ({i18n.t('doctor_oneshot_tag', lang)})" if svc.get("oneshot") else ""
            health = f" health={svc['health']}" if svc.get("health") else ""
            print(f"  {b} {svc['service']}{tag}: {svc['state']}{health}")
            if svc.get("hint"):
                print(f"      -> {i18n.localize_message(svc['hint'], lang, schema=schema)}")
    if report.get("http_checks"):
        print(i18n.t("doctor_http_title", lang))
        for chk in report["http_checks"]:
            b = i18n.badge("ok" if chk["status"] == "ok" else "missing", lang)
            print(f"  {b} {chk['service']} ({chk['url']}): {chk['detail']}")
    jf_libs = report.get("jellyfin_libraries") or {}
    jf_status = str(jf_libs.get("status") or "skipped")
    if jf_status != "skipped":
        print(i18n.t("doctor_jf_libs_title", lang))
        if jf_status == "skipped_no_key":
            print(f"  {i18n.badge('info', lang)} {i18n.t('doctor_jf_libs_no_key', lang)}")
        elif jf_status == "unavailable":
            print(f"  {i18n.badge('warn', lang)} {i18n.t('doctor_jf_libs_unavailable', lang)}")
        elif jf_status == "missing":
            print(f"  {i18n.badge('warn', lang)} {i18n.t('doctor_jf_libs_missing', lang)}")
        else:
            for lib in jf_libs.get("libraries") or []:
                mon = lib.get("enable_realtime_monitor")
                mon_lbl = i18n.t(
                    "doctor_jf_rt_on" if mon is True else ("doctor_jf_rt_off" if mon is False else "doctor_jf_rt_unknown"),
                    lang,
                )
                b_name = "ok" if mon is True else ("warn" if (lib.get("relevant") and mon is not True) else "info")
                print(f"  {i18n.badge(b_name, lang)} {lib['name']} ({lib['collection_type']}): {mon_lbl}")
    fis = report.get("first_import_scan") or {}
    if fis.get("libraries"):
        print(i18n.t("doctor_fis_title", lang))
        for ent in fis["libraries"]:
            st_f = str(ent.get("status") or "idle")
            b_name = "ok" if st_f == "verified" else ("warn" if st_f in ("backoff", "exhausted", "pending_verify") else "info")
            print(f"  {i18n.badge(b_name, lang)} {ent['library_name']} ({ent['collection_type']}): {st_f} (gen={ent['generation']}, attempts={ent['attempts']})")
    if report.get("warnings"):
        print(i18n.t("plan_warnings", lang))
        for w in report["warnings"]:
            print(f"  [WARN] {i18n.localize_message(w, lang, schema=schema)}")
    if report.get("issues"):
        print(i18n.t("doctor_issues_title", lang))
        for iss in report["issues"]:
            print(f"  [ERROR] {i18n.localize_message(iss, lang, schema=schema)}")
    print(i18n.t("doctor_next_steps_title", lang))
    for idx, step in enumerate(report.get("next_steps") or [], 1):
        print(f"  {idx}. {i18n.localize_message(step, lang, schema=schema)}")
    print(i18n.t("doctor_port_note", lang))


def _print_start_result(
    start_res: dict[str, Any],
    *,
    schema: dict[str, Any] | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> None:
    if start_res.get("started"):
        print(i18n.t("start_ok", lang, cmd=start_res["compose_command_display"]))
        return
    if start_res.get("skipped"):
        return
    readiness = start_res.get("readiness") or {}
    print(i18n.t("start_aborted", lang))
    for blk in readiness.get("blockers", []):
        print(f"  [BLOCK] {i18n.localize_message(blk, lang, schema=schema)}")
    for warn in readiness.get("warnings", []):
        print(f"  [WARN]  {i18n.localize_message(warn, lang, schema=schema)}")
    if start_res.get("error"):
        print(f"  [ERROR] {i18n.localize_message(start_res['error'], lang, schema=schema)}", file=sys.stderr)


def _parse_option_assignment(raw: str, schema: dict[str, Any]) -> tuple[str, Any]:
    if "=" not in raw:
        opt_map = {o["id"]: o for o in schema["options"]}
        if raw in opt_map and opt_map[raw]["type"] == "bool":
            return raw, True
        raise ValueError(f"Invalid --set format {raw!r} (use option_id=value or bool option_id).")
    key, val_s = raw.split("=", 1)
    key = key.strip()
    val_s = val_s.strip()
    opt_map = {o["id"]: o for o in schema["options"]}
    if key not in opt_map:
        raise ValueError(f"Unknown option id: {key!r}")
    ftype = opt_map[key]["type"]
    if ftype == "bool":
        low = val_s.lower()
        if low in ("true", "1", "yes", "on"):
            return key, True
        if low in ("false", "0", "no", "off"):
            return key, False
        raise ValueError(f"Option {key!r} expects a boolean value (true/false).")
    if ftype == "int":
        return key, int(val_s)
    if ftype == "float":
        return key, float(val_s)
    return key, val_s


def _run_interactive(args: argparse.Namespace, schema: dict[str, Any], *, lang: str) -> int:
    print(i18n.t("welcome_title", lang))
    print(i18n.t("safe_defaults_header", lang))
    print(i18n.t("safe_bullet_1", lang))
    print(i18n.t("safe_bullet_2", lang))
    print(i18n.t("safe_bullet_3", lang))
    print(i18n.t("lang_hint", lang))

    prereqs = ic.check_prerequisites()
    _print_prereqs(prereqs, lang=lang)
    host = prereqs["host"]

    state_path = args.state_file.resolve()
    rec_info = ic.read_recovery_state(state_path)
    rec_data = rec_info["data"] if rec_info["exists"] and not rec_info["corrupt"] and not rec_info["symlink"] else None
    if rec_info["symlink"] or rec_info["corrupt"]:
        print(i18n.t("err_prefix", lang, msg=rec_info["error"]), file=sys.stderr)
        return 1
    if rec_data and rec_data.get("install_in_progress") and not args.resume:
        print(i18n.t("recovery_incomplete_warn", lang, phase=rec_data.get("phase") or "unknown"))
        return 2

    cfg = ic.default_config(schema)
    if state_path.is_file() and (args.resume or not (rec_data and rec_data.get("install_in_progress"))):
        prompt_key = "resume_prompt"
        if _ask_yes_no(i18n.t(prompt_key, lang, path=state_path), default=True, lang=lang):
            try:
                cfg = ic.load_config_file(state_path, schema)
                print(i18n.t("resume_loaded", lang))
            except ValueError as exc:
                print(i18n.t("resume_invalid", lang, err=exc))
                cfg = ic.default_config(schema)

    print(i18n.t("step2_title", lang))
    base = cfg["base"]
    for field in schema["base_fields"]:
        fid = field["id"]
        cur = base[fid]
        loc = i18n.localize_entry("base_fields", field, lang)
        if field["type"] == "bool":
            if fid == "mount_guard_require_separate_device":
                sep, reason = ic.setup_wizard.detect_storage_separation(base["data_root"], base["media_dir"])
                print(i18n.t("storage_check", lang, reason=reason))
                default_bool = bool(cur) if state_path.is_file() else (sep is not False)
                base[fid] = _ask_yes_no(f"{loc['title']}? ({loc['description']})", default=default_bool, lang=lang)
            else:
                base[fid] = _ask_yes_no(f"{loc['title']}?", default=bool(cur), lang=lang)
        elif field["type"] == "enum":
            choices = "/".join(field["choices"])
            hint = f"{cur}" if cur else str(field["default"])
            ans = _ask(f"{loc['title']} ({choices}) — {loc['description']}", hint, lang=lang).lower()
            base[fid] = ans if ans in field["choices"] else str(field["default"])
        else:
            ans = _ask(f"{loc['title']} — {loc['description']}", str(cur), lang=lang)
            base[fid] = ans

    print(i18n.t("step3_title", lang))
    if _ask_yes_no(i18n.t("review_profiles_prompt", lang), default=bool(cfg["profiles"]), lang=lang):
        selected_profiles: list[str] = []
        for prof in schema["profiles"]:
            already = prof["id"] in cfg["profiles"]
            _print_entry_card("profiles", prof, selected=already, lang=lang)
            if _ask_yes_no(i18n.t("enable_profile_prompt", lang, id=prof["id"]), default=already, lang=lang):
                selected_profiles.append(prof["id"])
        cfg["profiles"] = selected_profiles

    print(i18n.t("step4_title", lang))
    if _ask_yes_no(i18n.t("review_overlays_prompt", lang), default=bool(cfg["overlays"]), lang=lang):
        selected_overlays: list[str] = []
        active_profs = set(cfg["profiles"])
        for ov in schema["overlays"]:
            loc_ov = i18n.localize_entry("overlays", ov, lang)
            req_any = ov.get("requires_any_profiles", [])
            if req_any and not (active_profs & set(req_any)):
                print(i18n.t("overlay_skip", lang, title=loc_ov["title"], req=" / ".join(req_any)))
                continue
            already = ov["id"] in cfg["overlays"]
            if ov["id"] == host["suggested_gpu_overlay"] and not cfg["overlays"]:
                print(i18n.t("overlay_suggested", lang, id=ov["id"]))
            _print_entry_card("overlays", ov, selected=already, lang=lang)
            if _ask_yes_no(i18n.t("enable_overlay_prompt", lang, id=ov["id"]), default=already, lang=lang):
                selected_overlays.append(ov["id"])
        cfg["overlays"] = selected_overlays

    print(i18n.t("step5_title", lang))
    if _ask_yes_no(i18n.t("customize_advanced_prompt", lang), default=False, lang=lang):
        active_profs = set(cfg["profiles"])
        active_ovs = set(cfg["overlays"])
        for cat in schema["categories"]:
            cat_opts = [o for o in schema["options"] if o["category"] == cat["id"]]
            if not cat_opts:
                continue
            loc_cat = i18n.localize_entry("categories", cat, lang)
            print(f"\n--- {loc_cat['title']}: {loc_cat['description']} ---")
            for opt in cat_opts:
                if any(rp not in active_profs for rp in opt.get("requires_profiles", [])):
                    continue
                if any(ro not in active_ovs for ro in opt.get("requires_overlays", [])):
                    continue
                if any(not cfg["options"].get(ro) for ro in opt.get("requires_options", [])):
                    continue
                if any(cfg["options"].get(k) != v for k, v in opt.get("requires_option_values", {}).items()):
                    continue
                cur = cfg["options"][opt["id"]]
                _print_entry_card("options", opt, selected=(cur if isinstance(cur, bool) else None), lang=lang)
                if opt["type"] == "bool":
                    cfg["options"][opt["id"]] = _ask_yes_no(i18n.t("set_bool_prompt", lang, id=opt["id"]), default=bool(cur), lang=lang)
                elif opt["type"] == "enum":
                    choices = "/".join(opt["choices"])
                    ans = _ask(i18n.t("choose_enum_prompt", lang, id=opt["id"], choices=choices), str(cur), lang=lang).lower()
                    cfg["options"][opt["id"]] = ans if ans in opt["choices"] else cur
                elif opt["type"] == "int":
                    raw = _ask(i18n.t("value_range_prompt", lang, id=opt["id"], min=opt.get("min"), max=opt.get("max")), str(cur), lang=lang)
                    try:
                        cfg["options"][opt["id"]] = int(raw)
                    except ValueError:
                        print(i18n.t("invalid_int_warn", lang, cur=cur))
                elif opt["type"] == "float":
                    raw = _ask(i18n.t("value_range_prompt", lang, id=opt["id"], min=opt.get("min"), max=opt.get("max")), str(cur), lang=lang)
                    try:
                        cfg["options"][opt["id"]] = float(raw)
                    except ValueError:
                        print(i18n.t("invalid_float_warn", lang, cur=cur))
                elif opt["type"] in ("string", "path"):
                    loc = i18n.localize_entry("options", opt, lang)
                    cfg["options"][opt["id"]] = _ask(f"{loc['title']} ({opt['id']})", str(cur), lang=lang)

    print(i18n.t("step6_title", lang))
    prep_default = bool(cfg["host_actions"].get("prepare_directories"))
    cfg["host_actions"]["prepare_directories"] = _ask_yes_no(i18n.t("prepare_dirs_prompt", lang), default=prep_default, lang=lang)
    if cfg["host_actions"]["prepare_directories"]:
        cfg["host_actions"]["create_mount_canary"] = _ask_yes_no(i18n.t("create_canary_prompt", lang), default=False, lang=lang)
    else:
        cfg["host_actions"]["create_mount_canary"] = False

    plan = ic.build_plan(
        cfg,
        schema,
        env_example=args.env_example.resolve(),
        env_output=args.env_output.resolve(),
        state_output=state_path,
        host_info=host,
        dry_run=not args.apply,
    )
    _print_plan_summary(plan, schema=schema, lang=lang)
    if not plan["validation"]["valid"]:
        print(i18n.t("validation_failed_exit", lang))
        return 2

    if not args.apply:
        if not _ask_yes_no(i18n.t("apply_now_prompt", lang), default=False, lang=lang):
            print(i18n.t("dry_run_complete", lang))
            return 0

    allow_overwrite = args.allow_overwrite
    if plan["existing_env_detected"] and not allow_overwrite:
        allow_overwrite = _ask_yes_no(i18n.t("overwrite_prompt", lang, path=plan["env_output"]), default=False, lang=lang)
        if not allow_overwrite:
            print(i18n.t("overwrite_refused", lang))
            return 0

    confirm_risky = args.confirm_risky
    if plan["validation"]["requires_confirmations"] and not confirm_risky:
        # Exact CONFIRM token stays identical across EN/DE for consistent safety gates.
        typed = _ask(i18n.t("confirm_risky_prompt", lang), "", lang=lang)
        if typed != "CONFIRM":
            print(i18n.t("confirm_risky_refused", lang))
            return 0
        confirm_risky = True

    if not _ask_yes_no(i18n.t("final_confirm_prompt", lang, env_path=plan["env_output"], state_path=plan["state_output"]), default=False, lang=lang):
        print(i18n.t("aborted_no_changes", lang))
        return 0

    res = ic.apply_plan(
        cfg,
        schema,
        env_example=args.env_example.resolve(),
        env_output=args.env_output.resolve(),
        state_output=state_path,
        repo_root=REPO_ROOT,
        host_info=host,
        dry_run=False,
        allow_overwrite=allow_overwrite,
        confirm_risky=confirm_risky,
        run_host_setup=True,
        resume=bool(args.resume),
    )
    if not res["applied"]:
        print("\n" + i18n.t("err_prefix", lang, msg=i18n.localize_message(res["error"], lang, schema=schema)), file=sys.stderr)
        return 1

    print(i18n.t("saved_title", lang))
    for act in res["actions_taken"]:
        print(f"  - {act}")

    wants_start = bool(args.start_stack)
    if not wants_start:
        wants_start = _ask_yes_no(i18n.t("optional_start_prompt", lang), default=False, lang=lang)
    if wants_start:
        start_res = ic.start_stack(
            res["plan"],
            env_output=args.env_output.resolve(),
            repo_root=REPO_ROOT,
            dry_run=False,
            start_requested=True,
        )
        _print_start_result(start_res, schema=schema, lang=lang)
        if not start_res["started"]:
            return 1

    print(i18n.t("manual_steps_title", lang))
    for idx, step in enumerate(res["plan"]["manual_next_steps"], 1):
        print(f"  {idx}. {i18n.localize_message(step, lang, schema=schema)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Guided Linux installer and non-interactive JSON CLI (dry-run by default)."
    )
    p.add_argument("--lang", choices=i18n.SUPPORTED_LANGS, default=i18n.DEFAULT_LANG, help="Human output language (en default, de German). JSON outputs remain canonical English.")
    p.add_argument("--schema", type=Path, default=ic.DEFAULT_SCHEMA_PATH, help="Path to installer_schema.json.")
    p.add_argument("--env-example", type=Path, default=REPO_ROOT / ".env.example")
    p.add_argument("--env-output", type=Path, default=REPO_ROOT / ".env")
    p.add_argument("--state-file", type=Path, default=REPO_ROOT / "runtime" / "installer-state.json")

    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dump-schema", action="store_true", help="Output the versioned JSON schema and exit.")
    mode.add_argument("--dump-i18n", choices=i18n.SUPPORTED_LANGS, default=None, help="Output the centralized translation catalog JSON and exit.")
    mode.add_argument("--list-options", action="store_true", help="List all supported profiles, overlays, and options.")
    mode.add_argument("--check-prereqs", action="store_true", help="Run read-only prerequisite checks and exit.")
    mode.add_argument("--doctor", action="store_true", help="Run strictly read-only stack/recovery diagnostics and exit.")
    mode.add_argument("--validate-only", action="store_true", help="Validate configuration without writing files.")
    mode.add_argument("--plan", "--dry-run", dest="dry_run", action="store_true", help="Preview plan without writing files (default).")
    mode.add_argument("--apply", action="store_true", help="Apply validated configuration (requires confirmation or --yes).")

    p.add_argument("--non-interactive", action="store_true", help="Disable prompts (use defaults, flags, or config JSON).")
    p.add_argument("--json", action="store_true", help="Output structured JSON for web UI / automation.")
    p.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt in non-interactive --apply mode.")
    p.add_argument("--allow-overwrite", action="store_true", help="Allow updating an existing .env (creates 0600 backup and keeps secrets).")
    p.add_argument("--confirm-risky", action="store_true", help="Explicitly confirm risky/destructive/security-sensitive selections.")
    p.add_argument("--start-stack", action="store_true", help="Separate opt-in (default NO): start ONLY the selected stack after --apply succeeds and readiness checks pass.")

    p.add_argument("--config-file", type=Path, default=None, help="Load configuration from a versioned JSON file (no secrets).")
    p.add_argument("--config-json", default=None, help="Inline configuration JSON string (no secrets).")
    p.add_argument("--resume", action="store_true", help="Load previous selections from --state-file if present.")

    p.add_argument("--profiles", default=None, help="Comma-separated optional Compose profile IDs.")
    p.add_argument("--overlays", default=None, help="Comma-separated optional Compose overlay IDs.")
    p.add_argument("--set", dest="set_options", action="append", default=[], help="Set option_id=value (repeatable).")
    p.add_argument("--tier", choices=("auto", "compact", "balanced", "performance"), default=None)
    p.add_argument("--timezone", default=None)
    p.add_argument("--config-dir", default=None)
    p.add_argument("--data-root", default=None)
    p.add_argument("--media-dir", default=None)
    p.add_argument("--transcode-dir", default=None)
    p.add_argument("--backup-dir", default=None)
    p.add_argument("--mirror-dir", default=None)
    p.add_argument("--bind-address", default=None)
    p.add_argument("--separate-device", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--prepare-dirs", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--create-canary", action=argparse.BooleanOptionalAction, default=None)
    return p


def _load_cli_config(args: argparse.Namespace, schema: dict[str, Any]) -> dict[str, Any]:
    if args.config_file is not None:
        cfg = ic.load_config_file(args.config_file.resolve(), schema)
    elif args.config_json is not None:
        cfg = ic.normalize_config(json.loads(args.config_json), schema)
    elif args.resume and args.state_file.resolve().is_file():
        cfg = ic.load_config_file(args.state_file.resolve(), schema)
    else:
        cfg = ic.default_config(schema)

    if args.profiles is not None:
        cfg["profiles"] = [p.strip() for p in args.profiles.split(",") if p.strip()]
    if args.overlays is not None:
        cfg["overlays"] = [o.strip() for o in args.overlays.split(",") if o.strip()]
    for item in args.set_options:
        k, v = _parse_option_assignment(item, schema)
        cfg["options"][k] = v

    base_map = {
        "tier": args.tier,
        "timezone": args.timezone,
        "config_dir": args.config_dir,
        "data_root": args.data_root,
        "media_dir": args.media_dir,
        "transcode_dir": args.transcode_dir,
        "backup_dir": args.backup_dir,
        "mirror_dir": args.mirror_dir,
        "bind_address": args.bind_address,
        "mount_guard_require_separate_device": args.separate_device,
    }
    for key, val in base_map.items():
        if val is not None:
            cfg["base"][key] = val

    if args.prepare_dirs is not None:
        cfg["host_actions"]["prepare_directories"] = args.prepare_dirs
    if args.create_canary is not None:
        cfg["host_actions"]["create_mount_canary"] = args.create_canary
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    lang = args.lang

    if args.dump_i18n:
        print(json.dumps(i18n.load_i18n_catalog(args.dump_i18n), indent=2, ensure_ascii=False))
        return 0

    try:
        schema = ic.load_schema(args.schema.resolve())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(i18n.t("err_schema_load", lang, err=exc), file=sys.stderr)
        return 1

    if args.dump_schema:
        print(json.dumps(schema, indent=2))
        return 0

    if args.list_options:
        if args.json:
            print(json.dumps({
                "schema_version": schema["schema_version"],
                "profiles": schema["profiles"],
                "overlays": schema["overlays"],
                "options": schema["options"],
                "host_actions": schema["host_actions"],
            }, indent=2))
            return 0
        print(i18n.t("list_header", lang, version=schema["schema_version"]))
        for group, hdr_key in (
            ("profiles", "list_profiles"),
            ("overlays", "list_overlays"),
            ("options", "list_options"),
            ("host_actions", "list_host_actions"),
        ):
            print(i18n.t(hdr_key, lang))
            for item in schema[group]:
                _print_entry_card(group, item, lang=lang)
        return 0

    if args.check_prereqs:
        rep = ic.check_prerequisites()
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            _print_prereqs(rep, lang=lang)
        return 0

    if args.doctor:
        rep = doctor.run_doctor(
            schema=schema,
            env_example=args.env_example.resolve(),
            env_output=args.env_output.resolve(),
            state_output=args.state_file.resolve(),
            repo_root=REPO_ROOT,
        )
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            _print_doctor_report(rep, schema=schema, lang=lang)
        return int(rep["exit_code"])

    non_interactive = (
        args.non_interactive
        or args.validate_only
        or args.json
        or args.config_file is not None
        or args.config_json is not None
        or args.dry_run
    )
    if not non_interactive and sys.stdin.isatty():
        try:
            return _run_interactive(args, schema, lang=lang)
        except _AbortInstall:
            print(i18n.t("aborted_by_user", lang))
            return 0

    try:
        cfg = _load_cli_config(args, schema)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        if args.json:
            print(json.dumps({"valid": False, "applied": False, "error": str(exc)}, indent=2))
        else:
            print(i18n.t("err_prefix", lang, msg=exc), file=sys.stderr)
        return 2

    if args.validate_only:
        val = ic.validate_config(cfg, schema)
        if args.json:
            print(json.dumps(val, indent=2))
        else:
            if val["valid"]:
                print(i18n.t("config_valid", lang))
            for w in val["warnings"]:
                print(f"[WARN] {i18n.localize_message(w, lang, schema=schema)}")
            for e in val["errors"]:
                print(f"[ERROR] {i18n.localize_message(e, lang, schema=schema)}", file=sys.stderr)
        return 0 if val["valid"] else 2

    if args.apply and not args.yes:
        msg = i18n.t("err_non_int_apply_yes", "en")
        if args.json:
            print(json.dumps({"applied": False, "error": msg}, indent=2))
        else:
            print(i18n.t("err_prefix", lang, msg=i18n.t("err_non_int_apply_yes", lang)), file=sys.stderr)
        return 2

    if args.start_stack and not args.apply:
        msg = i18n.t("err_start_requires_apply", "en")
        if args.json:
            print(json.dumps({"applied": False, "started": False, "error": msg}, indent=2))
        else:
            print(i18n.t("err_prefix", lang, msg=i18n.t("err_start_requires_apply", lang)), file=sys.stderr)
        return 2

    res = ic.apply_plan(
        cfg,
        schema,
        env_example=args.env_example.resolve(),
        env_output=args.env_output.resolve(),
        state_output=args.state_file.resolve(),
        repo_root=REPO_ROOT,
        dry_run=not args.apply,
        allow_overwrite=args.allow_overwrite,
        confirm_risky=args.confirm_risky,
        run_host_setup=True,
        resume=bool(args.resume),
    )
    if args.apply and res["applied"] and args.start_stack:
        res["start_result"] = ic.start_stack(
            res["plan"],
            env_output=args.env_output.resolve(),
            repo_root=REPO_ROOT,
            dry_run=False,
            start_requested=True,
        )
    else:
        res["start_result"] = ic.start_stack(
            res["plan"],
            env_output=args.env_output.resolve(),
            repo_root=REPO_ROOT,
            dry_run=not args.apply,
            start_requested=False,
        )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        _print_plan_summary(res["plan"], schema=schema, lang=lang)
        if res["error"]:
            print("\n" + i18n.t("err_prefix", lang, msg=i18n.localize_message(res["error"], lang, schema=schema)), file=sys.stderr)
        elif res["dry_run"]:
            print(i18n.t("dry_run_no_changes", lang))
        else:
            print(i18n.t("applied_title", lang))
            for act in res["actions_taken"]:
                print(f"  - {act}")
            _print_start_result(res["start_result"], schema=schema, lang=lang)
            print(i18n.t("manual_steps_title", lang))
            for idx, step in enumerate(res["plan"]["manual_next_steps"], 1):
                print(f"  {idx}. {i18n.localize_message(step, lang, schema=schema)}")

    if not res["plan"]["validation"]["valid"]:
        return 2
    if args.apply and not res["applied"]:
        return 1
    if args.apply and args.start_stack and not res["start_result"]["started"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
