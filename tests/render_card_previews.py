#!/usr/bin/env python3
"""Render authentic Before/After Discord embed previews from real Python payloads.

Compares the actual BEFORE renderer loaded from a Git ref (default: ``fc38fb4``)
against the current working tree using identical synthetic fixtures in EN and DE.
Zero external network requests, zero real Discord sends, zero real media/secrets.

Local usage:
    python3 -m pip install -r tests/requirements-visual-e2e.txt
    python3 -m playwright install chromium
    python3 tests/render_card_previews.py --before-ref fc38fb4 --out-dir ./card-previews
"""

from __future__ import annotations

import argparse
import base64
import html
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types
from typing import Any

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[1]
MOCK_PUBLIC_DNS = lambda _h: ["93.184.216.34"]  # noqa: E731
SYNTH_POSTER_URL = "https://images.tmdb.org/t/p/w500/synthetic-placeholder.jpg"

# Pure local inline SVG placeholder (zero network requests).
_POSTER_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="160" height="240" viewBox="0 0 160 240">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#1e293b"/>
      <stop offset="100%" stop-color="#0f766e"/>
    </linearGradient>
  </defs>
  <rect width="160" height="240" rx="10" fill="url(#g)"/>
  <circle cx="80" cy="96" r="28" fill="none" stroke="#5eead4" stroke-width="3" opacity="0.85"/>
  <polygon points="73,83 96,96 73,109" fill="#5eead4" opacity="0.9"/>
  <text x="80" y="168" fill="#e2e8f0" font-family="sans-serif" font-size="13" font-weight="600" text-anchor="middle">SYNTHETIC</text>
  <text x="80" y="186" fill="#94a3b8" font-family="sans-serif" font-size="11" text-anchor="middle">POSTER</text>
</svg>"""
LOCAL_POSTER_DATA_URI = "data:image/svg+xml;base64," + base64.b64encode(_POSTER_SVG.encode("utf-8")).decode("ascii")


def _load_toolkit_from_git(ref: str, tmp_dir: Path) -> tuple[Any, Any]:
    """Load real historical sync_cards.py & sync_live_cards.py from a git ref."""
    import io
    import tarfile

    raw_tar = subprocess.check_output(["git", "archive", ref, "scripts/toolkit"], cwd=str(REPO_ROOT))
    with tarfile.open(fileobj=io.BytesIO(raw_tar)) as tf:
        tf.extractall(path=tmp_dir, filter="data")
    pkg_dir = tmp_dir / "scripts" / "toolkit"

    pkg_name = "_bp_before_toolkit"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(pkg_dir)]
    sys.modules[pkg_name] = pkg

    def _load(mod_short: str) -> Any:
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.{mod_short}", pkg_dir / f"{mod_short}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    sc = _load("sync_cards")
    slc = _load("sync_live_cards")
    return sc, slc


def _load_current_toolkit() -> tuple[Any, Any]:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from toolkit import sync_cards as sc  # noqa: E402
    from toolkit import sync_live_cards as slc  # noqa: E402

    return sc, slc


def _build_cases(sc: Any, slc: Any, *, lang: str, is_after: bool, card_style: str = "modern") -> list[dict[str, Any]]:
    is_de = lang == "de"
    cases: list[dict[str, Any]] = []

    def _live(key: str, label: str, **kw: Any) -> None:
        extra: dict[str, Any] = {"card_style": card_style} if is_after else {}
        payload = slc.build_live_embed_payload(
            source="media-sync",
            lang=lang,
            resolve_poster_dns=True,
            poster_resolver_fn=MOCK_PUBLIC_DNS,
            **extra,
            **kw,
        )
        assert payload["allowed_mentions"] == {"parse": []}
        cases.append({"key": key, "label": label, "payload": payload})

    _live(
        "downloading",
        "Fortschritt (mit Platzhalterbild)" if is_de else "Downloading (with placeholder poster)",
        title="Example Documentary (2025)",
        stage="Downloading",
        progress_pct=64.0,
        size_mb=2048.0,
        eta="0:12:30",
        quality="1080p / HEVC",
        poster_url=SYNTH_POSTER_URL,
    )
    _live(
        "importing",
        "Import" if is_de else "Importing",
        title="Alpine Archive S01E03",
        stage="Importing",
        progress_pct=100.0,
        size_mb=1480.0,
        quality="1080p / H.264",
        detail="Wird in die Bibliothek übernommen." if is_de else "Moving into media library.",
    )
    _live(
        "completed",
        "Abgeschlossen" if is_de else "Completed",
        title="Coastal Odyssey (2024)",
        stage="Completed",
        progress_pct=100.0,
        size_mb=3240.0,
        quality="2160p / HDR / HEVC",
        detail="Aktive Download-Warteschlange verlassen." if is_de else "Left active download queue.",
    )
    _live(
        "failed",
        "Fehler (Import blockiert)" if is_de else "Failed (import blocked)",
        title="Signal Drift (2025)",
        stage="Failed",
        progress_pct=0.0,
        detail=(
            "Import fehlgeschlagen oder blockiert (lokale *arr-Warteschlange prüfen)."
            if is_de
            else "Import failed or blocked (check local *arr queue)."
        ),
    )
    _live(
        "unknown",
        "Unbekannt (API nicht erreichbar)" if is_de else "Unknown (API unavailable)",
        title="Northern Lights Study (2023)",
        stage="Unknown",
        progress_pct=64.0,
        detail=(
            "Warteschlangen-API nicht erreichbar; Status unbekannt."
            if is_de
            else "Queue API unavailable; status unknown."
        ),
    )
    _live(
        "long_title",
        "Langer Titel & fehlendes Bild" if is_de else "Long title & missing poster",
        title=(
            "The Remarkably Extended Synthetic Documentary Series About Historical Cartography "
            "And Oceanic Navigation Across Centuries (2025)"
        ),
        stage="Downloading",
        progress_pct=38.0,
        size_mb=4620.0,
        eta="0:28:45",
        quality="2160p / Dolby Vision / HEVC",
        poster_url="",
    )

    ev_card = sc.build_event_card(
        "queue_issue",
        "Radarr-Warteschlange: Prüfung nötig" if is_de else "Radarr Queue Issue",
        [
            f"{'Element' if is_de else 'Item'}: Sample Archive Movie (2025)",
            f"{'Status' if is_de else 'Classification'}: stuck_deadman",
            f"{'Dauer' if is_de else 'Elapsed'}: 45 min",
            (
                "Keine automatische Löschung ausgelöst; bitte lokal prüfen."
                if is_de
                else "No automatic deletion triggered; review locally."
            ),
        ],
        severity="warn",
    )
    ev_kwargs: dict[str, Any] = {"notify_format": "discord", "source": "media-sync", "lang": lang}
    if is_after:
        ev_kwargs["card_style"] = card_style
    ev_payload = sc.card_to_webhook_payload(ev_card, **ev_kwargs)
    assert ev_payload["allowed_mentions"] == {"parse": []}
    cases.append({"key": "status_event", "label": "Status-/Ereigniskarte" if is_de else "Status / Event card", "payload": ev_payload})

    # Reproduces real-world notify EN/DE error card with 3 KV lines & long values.
    err_lines = (
        [
            "Dienst: radarr",
            "Ursache: Import wegen fehlendem Schreibrecht blockiert",
            "Maßnahme: Lokalen Container-Status und Warteschlange prüfen",
        ]
        if is_de
        else [
            "Service: radarr",
            "Reason: Import blocked due to unreadable mount target",
            "Action: Verify local container health and queue status",
        ]
    )
    err_title = "Radarr-Import fehlgeschlagen" if is_de else "Radarr Import Failed"
    err_extra: dict[str, Any] = {"card_style": card_style} if is_after else {}
    err_payload = sc._format_discord_status_embed(err_title, err_lines, severity="error", source="media-sync", lang=lang, **err_extra)
    assert err_payload["allowed_mentions"] == {"parse": []}
    cases.append({"key": "notify_error", "label": "Fehler-Benachrichtigung (3 KV)" if is_de else "Notify error alert (3 KV)", "payload": err_payload})

    if hasattr(slc, "build_panorama_embed_payload"):
        pano_extra: dict[str, Any] = {"card_style": card_style} if is_after else {}
        pano_payload = slc.build_panorama_embed_payload(
            [
                {"title": "Example Documentary (2025)", "stage": "Downloading", "progress_pct": 64.0, "size_mb": 2048.0},
                {"title": "Alpine Archive S01E03", "stage": "Importing", "progress_pct": 100.0, "size_mb": 1480.0},
                {"title": "Signal Drift (2025)", "stage": "Failed", "progress_pct": 0.0},
                {"title": "Northern Lights Study (2023)", "stage": "Unknown", "progress_pct": 64.0},
                {"title": "Coastal Odyssey (2024)", "stage": "Completed", "progress_pct": 100.0, "size_mb": 3240.0},
            ],
            lang=lang,
            source="media-sync",
            **pano_extra,
        )
        assert pano_payload["allowed_mentions"] == {"parse": []}
        cases.append({"key": "panorama", "label": "Panorama-Übersicht" if is_de else "Panorama overview", "payload": pano_payload})
    else:
        cases.append(
            {
                "key": "panorama",
                "label": "Panorama-Übersicht" if is_de else "Panorama overview",
                "payload": None,
                "absent_note": "Nicht vorhanden auf Basis-Commit" if is_de else "Not present on base commit",
            }
        )
    return cases


def _md_to_html(text: str) -> str:
    """Minimal safe Markdown renderer for Discord embed description subsets."""
    lines_out: list[str] = []
    for raw in text.split("\n"):
        is_quote = raw.startswith("> ")
        body = raw[2:] if is_quote else raw
        esc = html.escape(body)
        # Render inline code first without bolding inside backticks
        tokens = re.split(r"(`[^`]+`)", esc)
        parts: list[str] = []
        for tok in tokens:
            if tok.startswith("`") and tok.endswith("`") and len(tok) >= 2:
                parts.append(f"<code>{tok[1:-1]}</code>")
            else:
                parts.append(re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", tok))
        rendered = "".join(parts) or "&nbsp;"
        if is_quote:
            lines_out.append(f'<div class="blockquote">{rendered}</div>')
        else:
            lines_out.append(f'<div class="dline">{rendered}</div>')
    return "".join(lines_out)


def _render_embed_html(payload: dict[str, Any] | None, *, absent_note: str = "") -> str:
    if payload is None:
        return f'<div class="absent-card">{html.escape(absent_note or "N/A")}</div>'
    emb = payload["embeds"][0]
    color_hex = f"#{int(emb.get('color', 0x8B95A5)):06x}"
    author_html = ""
    if emb.get("author", {}).get("name"):
        author_html = f'<div class="e-author">{html.escape(emb["author"]["name"])}</div>'
    title_html = f'<div class="e-title">{html.escape(emb.get("title", ""))}</div>'
    desc_raw = emb.get("description", "")
    desc_html = f'<div class="e-desc">{_md_to_html(desc_raw)}</div>' if desc_raw else ""

    fields_html = ""
    fields = emb.get("fields") or []
    if fields:
        items = []
        for f in fields:
            cls = "field inline" if f.get("inline") else "field full"
            items.append(
                f'<div class="{cls}"><div class="f-name">{html.escape(str(f.get("name", "")))}</div>'
                f'<div class="f-val">{html.escape(str(f.get("value", "")))}</div></div>'
            )
        fields_html = f'<div class="e-fields">{"".join(items)}</div>'

    thumb_html = ""
    if emb.get("thumbnail", {}).get("url"):
        # Strictly swap to local SVG placeholder — zero external requests!
        thumb_html = f'<img class="e-thumb" src="{LOCAL_POSTER_DATA_URI}" alt="Synthetic poster">'

    footer_txt = emb.get("footer", {}).get("text", "")
    footer_html = f'<div class="e-footer">{html.escape(footer_txt)}</div>' if footer_txt else ""

    return (
        f'<div class="embed" style="border-left-color:{color_hex}">'
        f'<div class="embed-main">'
        f'<div class="embed-body">{author_html}{title_html}{desc_html}{fields_html}</div>'
        f'{thumb_html}'
        f'</div>'
        f'{footer_html}'
        f'</div>'
    )


_BASE_CSS = """
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 20px;
  background: #1e1f22;
  color: #dbdee1;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
}
.sheet-title { font-size: 18px; font-weight: 700; color: #f2f3f5; margin: 0 0 4px 0; }
.sheet-sub { font-size: 12px; color: #949ba4; margin: 0 0 18px 0; }
.row-head { font-size: 12px; font-weight: 600; color: #b5bac1; text-transform: uppercase; letter-spacing: 0.05em; margin: 16px 0 8px 0; }
.compare-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; align-items: start; }
.col-tag { font-size: 10px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; color: #949ba4; margin: 0 0 6px 2px; }
.col-tag.after { color: #5eead4; }
.showcase-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; align-items: start; }
.discord-bg { background: #313338; border-radius: 10px; padding: 14px; }
.embed {
  background: #2b2d31;
  border-left: 4px solid #8b95a5;
  border-radius: 4px;
  padding: 12px 14px 10px 14px;
  max-width: 520px;
  box-shadow: 0 1px 2px rgba(0,0,0,0.22);
}
.embed-main { display: flex; gap: 14px; align-items: flex-start; }
.embed-body { flex: 1; min-width: 0; }
.e-author { font-size: 11px; font-weight: 700; letter-spacing: 0.04em; color: #b5bac1; margin-bottom: 4px; }
.e-title { font-size: 15px; font-weight: 600; color: #f2f3f5; line-height: 1.3; margin-bottom: 6px; overflow-wrap: anywhere; }
.e-desc { font-size: 13px; color: #dbdee1; line-height: 1.45; }
.e-desc .dline { margin: 1px 0; overflow-wrap: anywhere; }
.e-desc .blockquote {
  border-left: 3px solid #4e5058;
  padding: 3px 0 3px 10px;
  margin: 8px 0 2px 0;
  color: #c9ced4;
}
.e-desc code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "DejaVu Sans Mono", monospace;
  font-size: 12px;
  line-height: 1.1;
  background: #1e1f22;
  padding: 2px 7px;
  border-radius: 3px;
  color: #38bdf8;
  letter-spacing: 0.04em;
  font-variant-numeric: tabular-nums;
  vertical-align: baseline;
}
.e-fields { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px 12px; margin-top: 10px; }
.field.full { grid-column: 1 / -1; }
.f-name { font-size: 11px; font-weight: 700; color: #b5bac1; text-transform: none; margin-bottom: 2px; }
.f-val { font-size: 13px; color: #e8eaed; overflow-wrap: anywhere; }
.e-thumb { width: 76px; height: 114px; border-radius: 6px; object-fit: cover; flex-shrink: 0; }
.e-footer { font-size: 11px; color: #949ba4; margin-top: 10px; padding-top: 6px; border-top: 1px solid rgba(255,255,255,0.06); }
.absent-card {
  border: 1px dashed #4e5058;
  border-radius: 6px;
  padding: 20px;
  color: #949ba4;
  font-size: 13px;
  text-align: center;
}
"""


def _wrap_page(inner: str, *, width: int) -> str:
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><style>{_BASE_CSS}'
        f'body{{width:{width}px;}}</style></head><body>{inner}</body></html>'
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render Before/After Discord embed PNG previews from real Python renderers.")
    parser.add_argument("--before-ref", default="8df685e", help="Git commit/ref for BEFORE payloads.")
    parser.add_argument("--out-dir", type=Path, default=Path("card-previews"), help="Directory for output PNGs & JSON report.")
    parser.add_argument("--docs-preview-dir", type=Path, default=None, help="Optional dir to save compact showcase PNGs (discord-cards-en.png / -de.png).")
    args = parser.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    if args.docs_preview_dir:
        args.docs_preview_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="bp-card-before-") as td:
        b_sc, b_slc = _load_toolkit_from_git(args.before_ref, Path(td))
        a_sc, a_slc = _load_current_toolkit()

        external_blocked: list[str] = []
        generated: list[dict[str, Any]] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1160, "height": 900}, device_scale_factor=2)
            page = ctx.new_page()

            def _block_ext(route) -> None:
                if route.request.url.startswith("data:"):
                    route.continue_()
                else:
                    external_blocked.append(route.request.url)
                    route.abort()

            ctx.route("**/*", _block_ext)
            try:
                for lang in ("en", "de"):
                    before_cases = _build_cases(b_sc, b_slc, lang=lang, is_after=False)
                    after_cases = _build_cases(a_sc, a_slc, lang=lang, is_after=True, card_style="modern")
                    classic_cases = _build_cases(a_sc, a_slc, lang=lang, is_after=True, card_style="classic")
                    rows_html: list[str] = []

                    for bc, ac in zip(before_cases, after_cases):
                        row = (
                            f'<div class="row-head">{html.escape(ac["label"])}</div>'
                            f'<div class="compare-grid">'
                            f'<div class="discord-bg"><div class="col-tag">BEFORE ({html.escape(args.before_ref[:7])})</div>'
                            f'{_render_embed_html(bc["payload"], absent_note=bc.get("absent_note", ""))}</div>'
                            f'<div class="discord-bg"><div class="col-tag after">AFTER modern (default)</div>'
                            f'{_render_embed_html(ac["payload"])}</div>'
                            f'</div>'
                        )
                        rows_html.append(row)

                        page.set_content(_wrap_page(row, width=1120), wait_until="load")
                        cmp_path = args.out_dir / f"compare_{ac['key']}_{lang}.png"
                        page.screenshot(path=str(cmp_path), full_page=True)
                        generated.append({"file": cmp_path.name, "bytes": cmp_path.stat().st_size})

                    title = "Discord-Karten: Vorher / Nachher (DE, synthetische Daten)" if lang == "de" else "Discord Cards: Before / After (EN, synthetic fixtures)"
                    sub = f"Gerendert aus echten Python-Embed-Payloads · Basis {args.before_ref[:7]} vs. modern (Standard) · 0 externe Requests" if lang == "de" else f"Rendered from real Python embed payloads · Base {args.before_ref[:7]} vs. modern (default) · 0 external requests"
                    sheet_html = f'<h1 class="sheet-title">{html.escape(title)}</h1><p class="sheet-sub">{html.escape(sub)}</p>{"".join(rows_html)}'
                    page.set_content(_wrap_page(sheet_html, width=1140), wait_until="load")
                    ov_path = args.out_dir / f"overview_compare_{lang}.png"
                    page.screenshot(path=str(ov_path), full_page=True)
                    generated.append({"file": ov_path.name, "bytes": ov_path.stat().st_size})

                    # Side-by-side comparison of DISCORD_CARD_STYLE=modern (default) vs. classic (opt-in)
                    mc_keys = ("downloading", "importing", "failed", "unknown", "notify_error", "panorama")
                    mod_by = {ac["key"]: ac for ac in after_cases}
                    cls_by = {cc["key"]: cc for cc in classic_cases}
                    mc_rows = "".join(
                        f'<div class="row-head">{html.escape(mod_by[k]["label"])}</div>'
                        f'<div class="compare-grid">'
                        f'<div class="discord-bg"><div class="col-tag after">DISCORD_CARD_STYLE=modern (default)</div>'
                        f'{_render_embed_html(mod_by[k]["payload"])}</div>'
                        f'<div class="discord-bg"><div class="col-tag">DISCORD_CARD_STYLE=classic (opt-in)</div>'
                        f'{_render_embed_html(cls_by[k]["payload"])}</div>'
                        f'</div>'
                        for k in mc_keys
                    )
                    mc_title = "Discord-Kartenstile: modern vs. classic (DE)" if lang == "de" else "Discord Card Styles: modern vs. classic (EN)"
                    mc_sub = "Beide Stile nutzen dieselbe Sicherheits- und Statuslogik · 0 externe Requests" if lang == "de" else "Both styles share identical safety and status logic · 0 external requests"
                    page.set_content(_wrap_page(f'<h1 class="sheet-title">{html.escape(mc_title)}</h1><p class="sheet-sub">{html.escape(mc_sub)}</p>{mc_rows}', width=1140), wait_until="load")
                    mc_path = args.out_dir / f"modern_vs_classic_{lang}.png"
                    page.screenshot(path=str(mc_path), full_page=True)
                    generated.append({"file": mc_path.name, "bytes": mc_path.stat().st_size})

                    # Representative compact showcase (modern default: downloading, failed, unknown, panorama)
                    pick_keys = ("downloading", "failed", "unknown", "panorama")
                    by_key = {ac["key"]: ac for ac in after_cases}
                    sh_cards = "".join(
                        f'<div class="discord-bg"><div class="col-tag after">{html.escape(by_key[k]["label"])}</div>'
                        f'{_render_embed_html(by_key[k]["payload"])}</div>'
                        for k in pick_keys
                    )
                    sh_title = "Discord-Karten-Beispiele – modern (DE, synthetische Daten)" if lang == "de" else "Discord Card Previews – modern (EN, synthetic fixtures)"
                    sh_sub = "Standardstil modern (optional: DISCORD_CARD_STYLE=classic) · Platzhalter-Grafik nur lokal · allowed_mentions: none" if lang == "de" else "Default style modern (optional: DISCORD_CARD_STYLE=classic) · Local SVG placeholder only · allowed_mentions: none"
                    sh_html = f'<h1 class="sheet-title">{html.escape(sh_title)}</h1><p class="sheet-sub">{html.escape(sh_sub)}</p><div class="showcase-grid">{sh_cards}</div>'
                    page.set_content(_wrap_page(sh_html, width=1060), wait_until="load")
                    target_dir = args.docs_preview_dir or args.out_dir
                    sh_path = target_dir / f"discord-cards-{lang}.png"
                    page.screenshot(path=str(sh_path), full_page=True)
                    generated.append({"file": str(sh_path.name), "bytes": sh_path.stat().st_size})
            finally:
                browser.close()

        assert not external_blocked, f"Unexpected external requests blocked: {external_blocked}"
        report = {
            "ok": True,
            "before_ref": args.before_ref,
            "external_requests_blocked": 0,
            "generated_count": len(generated),
            "files": generated,
        }
        (args.out_dir / "card_previews_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"CARD_PREVIEWS_OK files={len(generated)} external_blocked=0")
        return 0


if __name__ == "__main__":
    sys.exit(main())
