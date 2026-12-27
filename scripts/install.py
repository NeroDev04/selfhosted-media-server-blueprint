#!/usr/bin/env python3
"""Interactive Linux Installer & Non-Interactive JSON CLI (Presentation Layer).

All schema definitions, validation rules, dependency checks, and execution live
in ``scripts/toolkit/installer_schema.json`` and ``scripts/toolkit/installer_core.py`` so
a future web control panel can share the exact same logic without duplication.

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

REPO_ROOT = SCRIPTS_DIR.parent


class _AbortInstall(Exception):
    """Raised cleanly when the user aborts the interactive walkthrough."""


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default != "" else ""
    try:
        raw = input(f"{prompt}{suffix} (or 'q' to abort): ").strip()
    except (EOFError, KeyboardInterrupt):
        raise _AbortInstall from None
    if raw.lower() in ("q", "quit", "abort", "exit"):
        raise _AbortInstall
    return raw if raw != "" else default


def _ask_yes_no(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    try:
        raw = input(f"{prompt} [{hint}] (or 'q' to abort): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        raise _AbortInstall from None
    if raw in ("q", "quit", "abort", "exit"):
        raise _AbortInstall
    if not raw:
        return default
    return raw in ("y", "yes", "true", "1")


def _print_prereqs(report: dict[str, Any]) -> None:
    host = report["host"]
    print("\n=== Step 1: Host & Prerequisite Check ===")
    print(f"Host: {host['os']} / {host['machine']} | Python {host['python']}")
    print(
        f"CPU: {host['cpu_count']} cores | RAM: {host['mem_total_mib'] or 'unknown'} MiB | "
        f"Free /: {host['root_free_gib'] or 'unknown'} GiB | Recommended tier: {host['recommended_tier']}"
    )
    print(
        f"IDs: PUID={host['puid']} PGID={host['pgid']} DOCKER_GID={host['docker_gid'] or 'n/a'} "
        f"video={host['video_gid'] or 'n/a'} render={host['render_gid'] or 'n/a'} | "
        f"Suggested GPU: {host['suggested_gpu_overlay']}"
    )
    for chk in report["checks"]:
        badge = {"ok": "[OK]     ", "warn": "[WARN]   ", "missing": "[MISSING]"}.get(chk["status"], "[INFO]   ")
        print(f"  {badge} {chk['title']}: {chk['detail']}")


def _print_entry_card(entry: dict[str, Any], *, selected: bool | None = None) -> None:
    risk = str(entry.get("risk_level", "low")).upper()
    default_txt = json.dumps(entry.get("default"))
    state_tag = ""
    if selected is not None:
        state_tag = " [ENABLED]" if selected else " [OFF]"
    print(f"\n  • {entry['title']} (id: {entry['id']}, risk: {risk}, default: {default_txt}){state_tag}")
    print(f"    Purpose:       {entry['description']}")
    prereqs = entry.get("prerequisites") or []
    if prereqs:
        print(f"    Prerequisites: {'; '.join(prereqs)}")
    if entry.get("impact"):
        print(f"    Impact:        {entry['impact']}")


def _print_plan_summary(plan: dict[str, Any]) -> None:
    val = plan["validation"]
    print("\n=== Installation Plan Summary ===")
    print(f"Schema version:   {plan['schema_version']}")
    print(f"Mode:             {'DRY-RUN (no files modified)' if plan['dry_run'] else 'APPLY (confirmed writes)'}")
    print(f"Target .env:      {plan['env_output']}" + (" (exists!)" if plan["existing_env_detected"] else " (new)"))
    if plan["existing_env_preserved_secrets_count"]:
        print(f"Existing secrets: {plan['existing_env_preserved_secrets_count']} local secret key(s) will be preserved untouched")
    print(f"State file:       {plan['state_output']} (mode 0600, zero secrets)")
    print(f"Resource tier:    {plan['resource_tier']} (Jellyfin mem={plan['jellyfin_limits']['memory']}, cpus={plan['jellyfin_limits']['cpus']})")
    print(f"Profiles:         {', '.join(plan['profiles']) if plan['profiles'] else 'none (Jellyfin core only)'}")
    print(f"Overlays:         {', '.join(plan['overlays']) if plan['overlays'] else 'none'}")
    print(f"Compose command:  {plan['compose_command']}")
    if plan["directories_planned"]:
        print(f"Directories:      {len(plan['directories_planned'])} path(s) via scripts/setup_host.sh")
    if plan["env_changes_vs_example"]:
        print(f"Env overrides:    {len(plan['env_changes_vs_example'])} non-default setting(s) (zero secrets shown)")
    if val["warnings"]:
        print("\nWarnings:")
        for w in val["warnings"]:
            print(f"  [WARN] {w}")
    if val["requires_confirmations"]:
        print("\nRisky / Security-Sensitive Selections Requiring Confirmation:")
        for c in val["requires_confirmations"]:
            print(f"  [{c['risk_level'].upper()}] {c['id']}: {c['reason']}")
    if val["errors"]:
        print("\nValidation Errors:")
        for e in val["errors"]:
            print(f"  [ERROR] {e}")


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


def _run_interactive(args: argparse.Namespace, schema: dict[str, Any]) -> int:
    print("=== Self-Hosted Media Server Blueprint - Guided Linux Installer ===")
    print("Safe defaults enabled:")
    print("  - Zero remote scripts, zero sudo calls, zero firewall changes.")
    print("  - Never asks for, stores, or prints API keys, passwords, or tokens.")
    print("  - Reviews the full plan before asking for confirmation to write anything.")

    prereqs = ic.check_prerequisites()
    _print_prereqs(prereqs)
    host = prereqs["host"]

    state_path = args.state_file.resolve()
    cfg = ic.default_config(schema)
    if state_path.is_file():
        if _ask_yes_no(f"\nFound previous installer state at {state_path}. Resume from it?", default=True):
            try:
                cfg = ic.load_config_file(state_path, schema)
                print("Loaded previous non-secret selections.")
            except ValueError as exc:
                print(f"[WARN] Ignoring invalid state file ({exc}); starting from safe defaults.")
                cfg = ic.default_config(schema)

    # Step 2: Base paths & sizing
    print("\n=== Step 2: Base Setup & Storage Paths ===")
    base = cfg["base"]
    for field in schema["base_fields"]:
        fid = field["id"]
        cur = base[fid]
        if field["type"] == "bool":
            if fid == "mount_guard_require_separate_device":
                sep, reason = ic.setup_wizard.detect_storage_separation(base["data_root"], base["media_dir"])
                print(f"  Storage check: {reason}")
                default_bool = bool(cur) if state_path.is_file() else (sep is not False)
                base[fid] = _ask_yes_no(f"{field['title']}? ({field['description']})", default=default_bool)
            else:
                base[fid] = _ask_yes_no(f"{field['title']}?", default=bool(cur))
        elif field["type"] == "enum":
            choices = "/".join(field["choices"])
            hint = f"{cur}" if cur else str(field["default"])
            ans = _ask(f"{field['title']} ({choices}) — {field['description']}", hint).lower()
            base[fid] = ans if ans in field["choices"] else str(field["default"])
        else:
            ans = _ask(f"{field['title']} — {field['description']}", str(cur))
            base[fid] = ans

    # Step 3: Optional Compose profiles
    print("\n=== Step 3: Optional Stack Profiles (Core Jellyfin Is Always Included) ===")
    if _ask_yes_no("Review and select optional profiles?", default=bool(cfg["profiles"])):
        selected_profiles: list[str] = []
        for prof in schema["profiles"]:
            already = prof["id"] in cfg["profiles"]
            _print_entry_card(prof, selected=already)
            if _ask_yes_no(f"Enable profile '{prof['id']}'?", default=already):
                selected_profiles.append(prof["id"])
        cfg["profiles"] = selected_profiles

    # Step 4: Optional overlays (GPU, integrity hooks, thermal)
    print("\n=== Step 4: Optional Compose Overlays ===")
    if _ask_yes_no("Review optional overlays (GPU transcoding, EBML integrity hooks, thermal limiter)?", default=bool(cfg["overlays"])):
        selected_overlays: list[str] = []
        active_profs = set(cfg["profiles"])
        for ov in schema["overlays"]:
            req_any = ov.get("requires_any_profiles", [])
            if req_any and not (active_profs & set(req_any)):
                print(f"\n  [SKIP] {ov['title']} (requires profile: {' or '.join(req_any)})")
                continue
            already = ov["id"] in cfg["overlays"]
            if ov["id"] == host["suggested_gpu_overlay"] and not cfg["overlays"]:
                print(f"\n  [SUGGESTED] Detected matching hardware for '{ov['id']}'.")
            _print_entry_card(ov, selected=already)
            if _ask_yes_no(f"Enable overlay '{ov['id']}'?", default=already):
                selected_overlays.append(ov["id"])
        cfg["overlays"] = selected_overlays

    # Step 5: Advanced opt-in options (default OFF; grouped by category)
    print("\n=== Step 5: Optional Advanced Settings (All Risky Options Stay OFF by Default) ===")
    if _ask_yes_no("Customize advanced opt-in features (integrity, notifications, automation, retention, backups, maintenance)?", default=False):
        active_profs = set(cfg["profiles"])
        active_ovs = set(cfg["overlays"])
        for cat in schema["categories"]:
            cat_opts = [o for o in schema["options"] if o["category"] == cat["id"]]
            if not cat_opts:
                continue
            print(f"\n--- {cat['title']}: {cat['description']} ---")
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
                _print_entry_card(opt, selected=(cur if isinstance(cur, bool) else None))
                if opt["type"] == "bool":
                    cfg["options"][opt["id"]] = _ask_yes_no(f"Set '{opt['id']}' = true?", default=bool(cur))
                elif opt["type"] == "enum":
                    choices = "/".join(opt["choices"])
                    ans = _ask(f"Choose '{opt['id']}' ({choices})", str(cur)).lower()
                    cfg["options"][opt["id"]] = ans if ans in opt["choices"] else cur
                elif opt["type"] == "int":
                    raw = _ask(f"Value for '{opt['id']}' ({opt.get('min')}..{opt.get('max')})", str(cur))
                    try:
                        cfg["options"][opt["id"]] = int(raw)
                    except ValueError:
                        print(f"  [WARN] Invalid integer; keeping {cur}.")
                elif opt["type"] == "float":
                    raw = _ask(f"Value for '{opt['id']}' ({opt.get('min')}..{opt.get('max')})", str(cur))
                    try:
                        cfg["options"][opt["id"]] = float(raw)
                    except ValueError:
                        print(f"  [WARN] Invalid number; keeping {cur}.")

    # Step 6: Host actions (directory preparation via scripts/setup_host.sh)
    print("\n=== Step 6: Local Directory Preparation ===")
    prep_default = bool(cfg["host_actions"].get("prepare_directories"))
    cfg["host_actions"]["prepare_directories"] = _ask_yes_no(
        "Create local stack directories via scripts/setup_host.sh when applying?", default=prep_default
    )
    if cfg["host_actions"]["prepare_directories"]:
        cfg["host_actions"]["create_mount_canary"] = _ask_yes_no(
            "Also create DATA_ROOT/.mount_ok canary? (Verify real MEDIA_DIR mount manually too!)",
            default=False,
        )
    else:
        cfg["host_actions"]["create_mount_canary"] = False

    # Step 7: Validate & summarize
    plan = ic.build_plan(
        cfg,
        schema,
        env_example=args.env_example.resolve(),
        env_output=args.env_output.resolve(),
        state_output=state_path,
        host_info=host,
        dry_run=not args.apply,
    )
    _print_plan_summary(plan)
    if not plan["validation"]["valid"]:
        print("\nConfiguration has validation errors. No changes were written.")
        return 2

    if not args.apply:
        if not _ask_yes_no("\nApply this configuration now? (No = exit in dry-run mode)", default=False):
            print("\n[DRY-RUN] Complete. No files or directories were modified.")
            return 0

    allow_overwrite = args.allow_overwrite
    if plan["existing_env_detected"] and not allow_overwrite:
        allow_overwrite = _ask_yes_no(
            f"\n{plan['env_output']} already exists. Create a 0600 backup and update it while preserving local secrets?",
            default=False,
        )
        if not allow_overwrite:
            print("Refused to overwrite existing .env. No changes were written.")
            return 0

    confirm_risky = args.confirm_risky
    if plan["validation"]["requires_confirmations"] and not confirm_risky:
        typed = _ask("Type 'CONFIRM' to acknowledge the risky/security-sensitive options listed above", "")
        if typed != "CONFIRM":
            print("Confirmation not given. No changes were written.")
            return 0
        confirm_risky = True

    if not _ask_yes_no(f"\nFinal confirmation: write {plan['env_output']} and {plan['state_output']} (mode 0600)?", default=False):
        print("Aborted. No changes were written.")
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
    )
    if not res["applied"]:
        print(f"\nERROR: {res['error']}", file=sys.stderr)
        return 1

    print("\n=== Installation Configuration Saved ===")
    for act in res["actions_taken"]:
        print(f"  - {act}")

    wants_start = bool(args.start_stack)
    if not wants_start:
        wants_start = _ask_yes_no(
            "\nOptional: start the selected Docker Compose stack now (only selected profiles/overlays)?",
            default=False,
        )
    if wants_start:
        start_res = ic.start_stack(
            res["plan"],
            env_output=args.env_output.resolve(),
            repo_root=REPO_ROOT,
            dry_run=False,
            start_requested=True,
        )
        _print_start_result(start_res)
        if not start_res["started"]:
            return 1

    print("\n=== Manual Next Steps ===")
    for idx, step in enumerate(res["plan"]["manual_next_steps"], 1):
        print(f"  {idx}. {step}")
    return 0


def _print_start_result(start_res: dict[str, Any]) -> None:
    if start_res.get("started"):
        print(f"\n[OK] Started selected stack: {start_res['compose_command_display']}")
        return
    if start_res.get("skipped"):
        return
    readiness = start_res.get("readiness") or {}
    print("\n[ABORTED] Stack was NOT started.")
    for blk in readiness.get("blockers", []):
        print(f"  [BLOCK] {blk}")
    for warn in readiness.get("warnings", []):
        print(f"  [WARN]  {warn}")
    if start_res.get("error"):
        print(f"  [ERROR] {start_res['error']}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Guided Linux installer and non-interactive JSON CLI (dry-run by default)."
    )
    p.add_argument("--schema", type=Path, default=ic.DEFAULT_SCHEMA_PATH, help="Path to installer_schema.json.")
    p.add_argument("--env-example", type=Path, default=REPO_ROOT / ".env.example")
    p.add_argument("--env-output", type=Path, default=REPO_ROOT / ".env")
    p.add_argument("--state-file", type=Path, default=REPO_ROOT / "runtime" / "installer-state.json")

    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dump-schema", action="store_true", help="Output the versioned JSON schema and exit.")
    mode.add_argument("--list-options", action="store_true", help="List all supported profiles, overlays, and options.")
    mode.add_argument("--check-prereqs", action="store_true", help="Run read-only prerequisite checks and exit.")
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
    try:
        schema = ic.load_schema(args.schema.resolve())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: Failed to load installer schema: {exc}", file=sys.stderr)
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
        print(f"Installer schema v{schema['schema_version']} — Available Opt-Ins:")
        print("\n[Profiles]")
        for item in schema["profiles"]:
            _print_entry_card(item)
        print("\n[Overlays]")
        for item in schema["overlays"]:
            _print_entry_card(item)
        print("\n[Environment Options]")
        for item in schema["options"]:
            _print_entry_card(item)
        print("\n[Host Actions]")
        for item in schema["host_actions"]:
            _print_entry_card(item)
        return 0

    if args.check_prereqs:
        rep = ic.check_prerequisites()
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            _print_prereqs(rep)
        return 0

    non_interactive = args.non_interactive or args.validate_only or args.json or args.config_file is not None or args.config_json is not None or args.dry_run
    if not non_interactive and sys.stdin.isatty():
        try:
            return _run_interactive(args, schema)
        except _AbortInstall:
            print("\nAborted by user. No files or directories were modified.")
            return 0

    # Non-interactive / API-friendly flow
    try:
        cfg = _load_cli_config(args, schema)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        if args.json:
            print(json.dumps({"valid": False, "applied": False, "error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.validate_only:
        val = ic.validate_config(cfg, schema)
        if args.json:
            print(json.dumps(val, indent=2))
        else:
            if val["valid"]:
                print("Configuration is valid.")
            for w in val["warnings"]:
                print(f"[WARN] {w}")
            for e in val["errors"]:
                print(f"[ERROR] {e}", file=sys.stderr)
        return 0 if val["valid"] else 2

    if args.apply and not args.yes:
        msg = "Non-interactive --apply requires --yes (and --confirm-risky for risky options)."
        if args.json:
            print(json.dumps({"applied": False, "error": msg}, indent=2))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 2

    if args.start_stack and not args.apply:
        msg = "--start-stack requires --apply --yes; refusing to start containers in dry-run mode."
        if args.json:
            print(json.dumps({"applied": False, "started": False, "error": msg}, indent=2))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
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
        _print_plan_summary(res["plan"])
        if res["error"]:
            print(f"\nERROR: {res['error']}", file=sys.stderr)
        elif res["dry_run"]:
            print("\n[DRY-RUN] No files or directories were modified.")
        else:
            print("\n=== Applied ===")
            for act in res["actions_taken"]:
                print(f"  - {act}")
            _print_start_result(res["start_result"])
            print("\n=== Manual Next Steps ===")
            for idx, step in enumerate(res["plan"]["manual_next_steps"], 1):
                print(f"  {idx}. {step}")

    if not res["plan"]["validation"]["valid"]:
        return 2
    if args.apply and not res["applied"]:
        return 1
    if args.apply and args.start_stack and not res["start_result"]["started"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
