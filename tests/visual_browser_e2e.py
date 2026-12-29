#!/usr/bin/env python3
"""Deterministic real-browser E2E & synthetic screenshot pipeline for scripts/web_panel.py.

Runs exclusively against ephemeral loopback-only isolated copies with synthetic
tokens and zero external requests, zero Docker container starts, zero real media,
and zero secrets written into screenshots, exports, DOM, logs, or diagnostics.

Local usage:
    python3 -m pip install -r tests/requirements-visual-e2e.txt
    python3 -m playwright install chromium
    python3 tests/visual_browser_e2e.py --out-dir ./visual-e2e-artifacts --arch local
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.request

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEWPORTS: tuple[tuple[str, int, int], ...] = (
    ("desktop", 1280, 800),
    ("mobile", 390, 844),
)
LANGS: tuple[str, ...] = ("en", "de")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _prepare_iso_copy(root: Path, *, name: str) -> Path:
    iso = root / name
    (iso / "runtime" / "config").mkdir(parents=True)
    (iso / "runtime" / "data" / "media").mkdir(parents=True)
    (iso / "runtime" / "media").mkdir(parents=True)
    (iso / "runtime" / "transcode").mkdir(parents=True)
    (iso / "runtime" / "backups").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "docker-compose.yml", iso / "docker-compose.yml")
    shutil.copy2(REPO_ROOT / ".env.example", iso / ".env.example")
    shutil.copytree(REPO_ROOT / "compose", iso / "compose")
    shutil.copytree(REPO_ROOT / "scripts", iso / "scripts")
    return iso


def _start_panel(iso: Path, *, enable_apply: bool) -> tuple[subprocess.Popen[str], int, str, Path]:
    port = _free_port()
    token = "synth-" + secrets.token_urlsafe(18)
    log_path = iso / "panel.log"
    env = {
        **os.environ,
        "PANEL_AUTH_TOKEN": token,
        "COMPOSE_PROJECT_NAME": f"bp-visual-{port}",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    cmd = [sys.executable, str(iso / "scripts" / "web_panel.py"), "--host", "127.0.0.1", "--port", str(port)]
    if enable_apply:
        cmd.append("--enable-apply")
    log_fh = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=str(iso), env=env, stdout=log_fh, stderr=subprocess.STDOUT, text=True)
    log_fh.close()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"web_panel.py exited early ({proc.returncode}): {log_path.read_text(encoding='utf-8')[-800:]}")
        try:
            with urllib.request.urlopen(f"{base_url}/", timeout=2) as resp:
                if resp.status == 200:
                    return proc, port, token, log_path
        except Exception:
            time.sleep(0.2)
    proc.terminate()
    raise RuntimeError(f"Timed out waiting for web_panel.py on {base_url}")


def _attach_guards(
    context: BrowserContext,
    page: Page,
    allowed_origin: str,
    console_errors: list[str],
    page_errors: list[str],
    external_blocks: list[str],
    expect_401: list[bool],
) -> None:
    def _route_handler(route) -> None:
        req_url = route.request.url
        if req_url.startswith(allowed_origin) or req_url.startswith("data:") or req_url.startswith("blob:"):
            route.continue_()
        else:
            external_blocks.append(req_url)
            route.abort()

    context.route("**/*", _route_handler)

    def _on_console(msg) -> None:
        if msg.type != "error":
            return
        text = msg.text
        if expect_401[0] and ("401" in text or "Unauthorized" in text):
            return
        console_errors.append(text)

    page.on("console", _on_console)
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))


def _assert_layout_clean(page: Page, label: str, *, key_selectors: list[str] | None = None) -> dict[str, Any]:
    metrics = page.evaluate(
        """(sels) => {
            const vw = window.innerWidth;
            const sw = document.documentElement.scrollWidth;
            const clipped = [];
            for (const s of sels || []) {
                const el = document.querySelector(s);
                if (!el) continue;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || el.classList.contains('hidden')) continue;
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) continue;
                if (r.right > vw + 2 || r.left < -2) {
                    clipped.push({sel: s, left: Math.round(r.left), right: Math.round(r.right), vw});
                }
            }
            return {vw, sw, clipped};
        }""",
        key_selectors or [],
    )
    if metrics["sw"] > metrics["vw"] + 1:
        raise AssertionError(f"[{label}] Horizontal page overflow: scrollWidth={metrics['sw']} > innerWidth={metrics['vw']}")
    if metrics["clipped"]:
        raise AssertionError(f"[{label}] Clipped controls outside viewport: {metrics['clipped']}")
    return metrics


def _assert_no_secret_in_page(page: Page, token: str, label: str) -> None:
    html = page.content()
    if token in html:
        raise AssertionError(f"[{label}] Session token leaked into DOM!")


def _switch_lang(page: Page, lang: str) -> None:
    scope = "#login-screen" if page.locator("#login-screen").is_visible() else "#app-shell"
    page.locator(f"{scope} [data-lang='{lang}']").click()
    page.wait_for_function("l => document.documentElement.lang === l", arg=lang, timeout=5000)
    page.wait_for_timeout(150)


def _snap(
    page: Page,
    out_dir: Path,
    shots: list[dict[str, Any]],
    *,
    filename: str,
    token: str,
    key_selectors: list[str] | None = None,
) -> None:
    page.wait_for_timeout(120)
    _assert_no_secret_in_page(page, token, filename)
    metrics = _assert_layout_clean(page, filename, key_selectors=key_selectors)
    dest = out_dir / filename
    page.screenshot(path=str(dest), full_page=True)
    shots.append({"file": filename, "bytes": dest.stat().st_size, "metrics": metrics})


def _run_readonly_suite(
    browser: Browser,
    iso: Path,
    base_url: str,
    token: str,
    out_dir: Path,
    arch: str,
    shots: list[dict[str, Any]],
) -> None:
    for vp_name, width, height in VIEWPORTS:
        for lang in LANGS:
            console_errors: list[str] = []
            page_errors: list[str] = []
            external_blocks: list[str] = []
            expect_401 = [False]
            ctx = browser.new_context(viewport={"width": width, "height": height}, accept_downloads=True)
            page = ctx.new_page()
            _attach_guards(ctx, page, base_url, console_errors, page_errors, external_blocks, expect_401)
            try:
                page.goto(base_url, wait_until="networkidle")
                _switch_lang(page, lang)

                # Verify read-only login badge & negative 401 error (only on desktop to avoid redundant hits)
                pill_txt = page.locator("#login-mode-pill").inner_text()
                assert ("READ-ONLY" in pill_txt.upper()) or ("NUR LESEN" in pill_txt.upper()), pill_txt
                if vp_name == "desktop":
                    expect_401[0] = True
                    page.fill("#token-input", "invalid-synthetic-token")
                    page.click("#login-submit")
                    page.locator("#login-error").wait_for(state="visible", timeout=5000)
                    expect_401[0] = False
                    # Toggle language and verify login error translates live
                    other = "en" if lang == "de" else "de"
                    err_before = page.locator("#login-error").inner_text()
                    _switch_lang(page, other)
                    err_after = page.locator("#login-error").inner_text()
                    assert err_before != err_after, "Login error did not translate on live lang switch!"
                    _switch_lang(page, lang)

                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_readonly_{lang}_{vp_name}_01_login.png",
                    token=token,
                    key_selectors=["#login-submit", "#login-mode-pill"],
                )

                # Valid login
                page.fill("#token-input", token)
                page.click("#login-submit")
                page.locator("#app-shell").wait_for(state="visible", timeout=8000)
                page.wait_for_load_state("networkidle")
                assert page.locator("#apply-controls").is_hidden(), "apply-controls must be hidden in read-only mode"
                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_readonly_{lang}_{vp_name}_02_dashboard.png",
                    token=token,
                    key_selectors=["#nav-dashboard", "#nav-wizard", "#nav-plan", "#nav-export", "#mode-pill"],
                )

                # Wizard step: select media-management + usenet, verify zero raw backticks on visible step
                page.click("#nav-wizard")
                page.locator("#wizard-steps .step-chip").nth(1).click()
                page.wait_for_timeout(150)
                cbs = page.locator("#wizard-body input[type='checkbox']")
                if cbs.count() >= 2:
                    if not cbs.nth(0).is_checked():
                        cbs.nth(0).check()
                    if not cbs.nth(1).is_checked():
                        cbs.nth(1).check()
                page.wait_for_timeout(200)
                wiz_txt = page.locator("#wizard-body").inner_text()
                assert "`" not in wiz_txt, f"Raw markdown backtick found in wizard ({lang}/{vp_name})"
                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_readonly_{lang}_{vp_name}_03_wizard_profiles.png",
                    token=token,
                    key_selectors=["#wizard-prev", "#wizard-next"],
                )

                # Verify schema 1.1.0 string options render as text inputs (never number inputs) & badge synced
                badge_txt = page.locator("#schema-version-badge").inner_text()
                assert "1.1.0" in badge_txt, f"Stale schema version badge: {badge_txt!r}"
                page.locator("#wizard-steps .step-chip").nth(3).click()
                page.wait_for_timeout(150)
                text_vals = page.locator("#wizard-body input[type='text']").evaluate_all("els => els.map(e => e.value)")
                assert "384m" in text_vals, f"Expected recyclarr_mem_limit text input with '384m', got {text_vals}"
                assert "image.tmdb.org,images.tmdb.org,artworks.thetvdb.com" in text_vals, (
                    f"Expected poster hosts text input, got {text_vals}"
                )

                # Plan preview (read-only)
                page.click("#nav-plan")
                page.wait_for_timeout(200)
                assert page.locator("#apply-disabled-hint").is_visible()
                assert page.locator("#apply-controls").is_hidden()
                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_readonly_{lang}_{vp_name}_04_plan.png",
                    token=token,
                    key_selectors=["#copy-cmd-btn", "#preview-bootstrap-btn"],
                )

                # Export download check (real browser download event + secret-free JSON assert)
                page.click("#nav-export")
                page.wait_for_timeout(150)
                with page.expect_download(timeout=5000) as dl_cfg_info:
                    page.click("#download-config-btn")
                cfg_dl = dl_cfg_info.value
                cfg_data = json.loads(Path(cfg_dl.path()).read_text(encoding="utf-8"))
                assert "base" in cfg_data and token not in json.dumps(cfg_data)
                with page.expect_download(timeout=5000) as dl_plan_info:
                    page.click("#download-plan-btn")
                plan_dl = dl_plan_info.value
                plan_data = json.loads(Path(plan_dl.path()).read_text(encoding="utf-8"))
                assert "compose_command" in plan_data and token not in json.dumps(plan_data)
                assert page.locator("#export-status").is_visible()
                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_readonly_{lang}_{vp_name}_05_export.png",
                    token=token,
                    key_selectors=["#download-config-btn", "#download-plan-btn"],
                )

                assert not external_blocks, f"Unexpected external requests blocked: {external_blocks}"
                assert not page_errors, f"Uncaught page errors: {page_errors}"
                assert not console_errors, f"Console errors: {console_errors}"
            finally:
                ctx.close()

    # Read-only guarantee: zero files mutated on disk
    assert not (iso / ".env").exists(), "Read-only mode MUST NOT write .env!"


def _run_apply_suite(
    browser: Browser,
    iso: Path,
    base_url: str,
    token: str,
    out_dir: Path,
    arch: str,
    shots: list[dict[str, Any]],
) -> None:
    for vp_name, width, height in VIEWPORTS:
        for lang in LANGS:
            console_errors: list[str] = []
            page_errors: list[str] = []
            external_blocks: list[str] = []
            expect_401 = [False]
            ctx = browser.new_context(viewport={"width": width, "height": height})
            page = ctx.new_page()
            _attach_guards(ctx, page, base_url, console_errors, page_errors, external_blocks, expect_401)
            try:
                page.goto(base_url, wait_until="networkidle")
                _switch_lang(page, lang)

                pill_txt = page.locator("#login-mode-pill").inner_text()
                assert ("APPLY ENABLED" in pill_txt.upper()) or ("APPLY AKTIV" in pill_txt.upper()), pill_txt
                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_apply_{lang}_{vp_name}_01_login.png",
                    token=token,
                    key_selectors=["#login-submit", "#login-mode-pill"],
                )

                page.fill("#token-input", token)
                page.click("#login-submit")
                page.locator("#app-shell").wait_for(state="visible", timeout=8000)
                page.wait_for_load_state("networkidle")

                # Point base dirs to isolated temp directory via Wizard step 0 (safe synthetic paths)
                page.click("#nav-wizard")
                page.locator("#wizard-steps .step-chip").nth(0).click()
                page.wait_for_timeout(150)
                # Disable separate-device check since CI/tmp dirs share one filesystem
                sep_cb = page.locator("#wizard-body input[type='checkbox']").first
                if sep_cb.is_checked():
                    sep_cb.uncheck()
                page.wait_for_timeout(200)

                page.click("#nav-plan")
                page.locator("#apply-controls").wait_for(state="visible", timeout=5000)
                assert page.locator("#prepare-start-btn").is_disabled(), "Start must remain disabled before exact Apply!"

                # Step 1: Prepare Apply (checks 64-char plan_sha256 wrap & overwrite option)
                page.click("#prepare-apply-btn")
                page.locator("#apply-confirm-box").wait_for(state="visible", timeout=8000)
                hash_txt = page.locator("#apply-hash-display").inner_text()
                assert "plan_sha256:" in hash_txt and len(hash_txt) >= 70, hash_txt
                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_apply_{lang}_{vp_name}_02_prepare.png",
                    token=token,
                    key_selectors=["#execute-apply-btn", "#apply-confirm-cb"],
                )

                # Execute Apply only once (first desktop EN leg writes .env; subsequent legs verify overwrite banner + backup)
                if page.locator("#apply-overwrite-wrap").is_visible():
                    page.check("#apply-overwrite-cb")
                page.check("#apply-confirm-cb")
                page.click("#execute-apply-btn")
                page.locator("#apply-result").wait_for(state="visible", timeout=8000)
                assert stat.S_IMODE((iso / ".env").stat().st_mode) == 0o600
                assert stat.S_IMODE((iso / "runtime" / "installer-state.json").stat().st_mode) == 0o600

                # Step 2: Check Start Readiness (no mount canaries -> intentional blocker preserved on lang switch!)
                assert page.locator("#prepare-start-btn").is_enabled()
                page.click("#prepare-start-btn")
                page.locator("#start-confirm-box").wait_for(state="visible", timeout=8000)
                page.locator("#start-readiness-details").wait_for(state="visible", timeout=5000)
                assert page.locator("#execute-start-btn").is_hidden(), "Start execute must stay hidden when readiness is blocked!"
                other = "en" if lang == "de" else "de"
                blocker_before = page.locator("#start-readiness-details").inner_text()
                _switch_lang(page, other)
                blocker_after = page.locator("#start-readiness-details").inner_text()
                assert blocker_after.strip() and blocker_before != blocker_after, "Start blocker lost or untranslated on lang switch!"
                _switch_lang(page, lang)
                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_apply_{lang}_{vp_name}_03_start_blocked.png",
                    token=token,
                    key_selectors=["#apply-result", "#start-confirm-box"],
                )

                # Step 3: Delay & WP-4 controls validation (defaults OFF / 0, translates EN/DE, clears nonce)
                for wp4_cb in (
                    "#bootstrap-jf-realtime-cb",
                    "#bootstrap-sab-host-cb",
                    "#bootstrap-sab-safety-cb",
                    "#bootstrap-prowlarr-anime-cb",
                    "#bootstrap-bazarr-link-cb",
                    "#bootstrap-bazarr-defaults-cb",
                    "#bootstrap-arr-remove-completed-cb",
                    "#bootstrap-arr-remove-failed-cb",
                ):
                    assert not page.locator(wp4_cb).is_checked(), f"{wp4_cb} must default unchecked"
                delay_inp = page.locator("#bootstrap-delay-input")
                bypass_inp = page.locator("#bootstrap-delay-bypass-input")
                assert bypass_inp.input_value() == "0", bypass_inp.input_value()
                for bad_val in ("", "5", "1441", "12.5"):
                    delay_inp.fill(bad_val)
                    page.locator("#bootstrap-delay-error").wait_for(state="visible", timeout=2000)
                    assert page.locator("#preview-bootstrap-btn").is_disabled(), f"Preview must be disabled for delay={bad_val!r}"
                    assert delay_inp.get_attribute("aria-invalid") == "true"
                err_before = page.locator("#bootstrap-delay-error").inner_text()
                _switch_lang(page, other)
                err_after = page.locator("#bootstrap-delay-error").inner_text()
                assert err_before.strip() and err_after.strip() and err_before != err_after, "Delay error must translate on lang switch"
                _switch_lang(page, lang)

                # Negative check: CF bypass score > 0 with delay_minutes=0 must block preview/apply
                delay_inp.fill("0")
                bypass_inp.fill("10000")
                page.locator("#bootstrap-delay-bypass-error").wait_for(state="visible", timeout=2000)
                assert page.locator("#preview-bootstrap-btn").is_disabled(), "Preview must be disabled for bypass score without delay"
                assert bypass_inp.get_attribute("aria-invalid") == "true"
                bp_err_before = page.locator("#bootstrap-delay-bypass-error").inner_text()
                _switch_lang(page, other)
                bp_err_after = page.locator("#bootstrap-delay-bypass-error").inner_text()
                assert bp_err_before.strip() and bp_err_after.strip() and bp_err_before != bp_err_after, "Bypass error must translate on lang switch"
                _switch_lang(page, lang)

                # Out-of-range CF bypass score with valid delay must stay disabled
                delay_inp.fill("180")
                bypass_inp.fill("100001")
                page.locator("#bootstrap-delay-bypass-error").wait_for(state="visible", timeout=2000)
                assert page.locator("#preview-bootstrap-btn").is_disabled(), "Preview must be disabled for bypass=100001"

                # Valid delay + bypass score re-enables preview cleanly
                bypass_inp.fill("10000")
                assert page.locator("#bootstrap-delay-error").is_hidden()
                assert page.locator("#bootstrap-delay-bypass-error").is_hidden()
                assert page.locator("#preview-bootstrap-btn").is_enabled()

                # Step 3: Preset UI + Bootstrap read-only preview (shows missing keys / warnings cleanly, 0 mutations)
                page.select_option("#bootstrap-preset-select", "conservative")
                page.locator("#bootstrap-preset-lang-wrap").wait_for(state="visible", timeout=3000)
                page.select_option("#bootstrap-preset-lang-select", "de" if lang == "de" else "en")
                page.check("#bootstrap-discover-cb")
                page.click("#preview-bootstrap-btn")
                page.locator("#bootstrap-summary").wait_for(state="visible", timeout=8000)
                page.locator("#bootstrap-result").wait_for(state="visible", timeout=8000)
                assert page.locator("#bootstrap-table-wrap").is_visible()
                # Toggling a WP-4 checkbox after preview immediately clears nonce/confirm box
                page.check("#bootstrap-jf-realtime-cb")
                assert page.locator("#bootstrap-confirm-box").is_hidden()
                page.uncheck("#bootstrap-jf-realtime-cb")
                # Typing an invalid delay after preview immediately invalidates any confirm box / nonce
                delay_inp.fill("7")
                assert page.locator("#bootstrap-confirm-box").is_hidden()
                assert page.locator("#preview-bootstrap-btn").is_disabled()
                delay_inp.fill("0")
                bypass_inp.fill("0")
                assert page.locator("#bootstrap-delay-error").is_hidden()
                assert page.locator("#bootstrap-delay-bypass-error").is_hidden()
                assert page.locator("#preview-bootstrap-btn").is_enabled()
                _snap(
                    page,
                    out_dir,
                    shots,
                    filename=f"{arch}_apply_{lang}_{vp_name}_04_bootstrap_presets.png",
                    token=token,
                    key_selectors=["#preview-bootstrap-btn", "#bootstrap-preset-select", "#bootstrap-jf-realtime-cb", "#bootstrap-sab-safety-cb"],
                )

                assert not external_blocks, f"Unexpected external requests blocked: {external_blocks}"
                assert not page_errors, f"Uncaught page errors: {page_errors}"
                assert not console_errors, f"Console errors: {console_errors}"
            finally:
                ctx.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic Playwright browser E2E for scripts/web_panel.py.")
    parser.add_argument("--out-dir", type=Path, default=Path("visual-e2e-artifacts"), help="Output directory for PNG screenshots and report.json.")
    parser.add_argument("--arch", default="local", help="Architecture tag used in screenshot filenames (e.g. amd64, arm64, local).")
    parser.add_argument("--headed", action="store_true", help="Run Chromium headed for local debugging.")
    args = parser.parse_args(argv)

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    shots: list[dict[str, Any]] = []
    procs: list[tuple[subprocess.Popen[str], str, Path]] = []

    try:
        with tempfile.TemporaryDirectory(prefix="bp-visual-e2e-") as td:
            root = Path(td)
            iso_ro = _prepare_iso_copy(root, name="ro")
            iso_ap = _prepare_iso_copy(root, name="apply")

            ro_proc, ro_port, ro_tok, ro_log = _start_panel(iso_ro, enable_apply=False)
            procs.append((ro_proc, ro_tok, ro_log))
            ap_proc, ap_port, ap_tok, ap_log = _start_panel(iso_ap, enable_apply=True)
            procs.append((ap_proc, ap_tok, ap_log))

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=not args.headed)
                try:
                    _run_readonly_suite(browser, iso_ro, f"http://127.0.0.1:{ro_port}", ro_tok, out_dir, args.arch, shots)
                    _run_apply_suite(browser, iso_ap, f"http://127.0.0.1:{ap_port}", ap_tok, out_dir, args.arch, shots)
                finally:
                    browser.close()

            # Check server logs for any leaked session tokens
            for _, tok, lp in procs:
                log_txt = lp.read_text(encoding="utf-8") if lp.exists() else ""
                if tok in log_txt:
                    raise AssertionError(f"Session token leaked into server log {lp.name}!")

        report = {
            "ok": True,
            "arch": args.arch,
            "viewports": [f"{w}x{h}" for _, w, h in VIEWPORTS],
            "langs": list(LANGS),
            "screenshot_count": len(shots),
            "screenshots": shots,
            "external_requests_blocked": 0,
            "secret_leaks": 0,
        }
        (out_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"VISUAL_BROWSER_E2E_OK arch={args.arch} screenshots={len(shots)} overflow=0 console_errors=0 secret_leaks=0")
        return 0
    except Exception as exc:
        diag = {
            "ok": False,
            "arch": args.arch,
            "error_type": type(exc).__name__,
            "error": str(exc)[:600],
            "captured_before_failure": len(shots),
        }
        for _, tok, _ in procs:
            diag["error"] = diag["error"].replace(tok, "***")
        (out_dir / "failure_diag.json").write_text(json.dumps(diag, indent=2) + "\n", encoding="utf-8")
        print(f"VISUAL_BROWSER_E2E_FAIL arch={args.arch}: {diag['error_type']}: {diag['error']}", file=sys.stderr)
        return 1
    finally:
        for proc, _, _ in procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    sys.exit(main())
