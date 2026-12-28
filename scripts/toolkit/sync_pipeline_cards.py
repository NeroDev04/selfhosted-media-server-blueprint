"""Full-parity opt-in Discord live-pipeline card engine (series+season & movie cards).

Design & safety guarantees:
  - Opt-in only: activated strictly when ``MEDIA_SYNC_LIVE_CARDS_ENABLED=true``
    AND ``MEDIA_SYNC_LIVE_CARDS_MODE=pipeline``. Default ``simple`` mode is unchanged.
  - Reuses existing ``DiscordLiveTransport``, ``sync_banners``, ``sync_cards``,
    ``media_server_checks``, ``media_titles``, and ``media_check`` helpers.
  - Zero private branding, names, URLs, assets, or fabricated metadata:
      * Personal Seerr requester display requires ``show_requester=True`` (default False).
      * Approval labels reflect only observed Seerr ``request.status`` (never fabricated).
      * Missing air dates render as TBA (never fabricated).
      * Storage metrics require ``show_storage=True`` (default False) AND ``mount_ok=True``.
      * ``minimize_data=True`` (default) strips raw release names/paths and disables
        external artwork fetching.
  - Fail-closed on API outages: ``sonarr_queue is None``, ``radarr_queue is None``,
    or Jellyfin API failures preserve existing cards instead of faking completion,
    failure, or deletion.
  - Static ``960x268`` cinema hero banners (``modern`` mode + optional Pillow) reuse
    ``attachment://hero.png`` via ``keep_hero=True`` across progress/stage/terminal
    PATCHes with a strictly static, truthful attachment alt-text.
  - ``classic`` mode stays text-only with block bars and zero banner uploads.
"""

from __future__ import annotations

import datetime
import hashlib
import math
import threading
import time
from typing import Any, Callable, Optional
import urllib.parse

from .http_client import sanitize_text
from .media_check import FAR_FUTURE, UTC, parse_iso_date
from .media_server_checks import media_playable
from .media_titles import filename_mentions_season, matches_title, series_aliases
from .sync_banners import (
    BANNER_FILENAME,
    banner_static_fingerprint,
    banners_available,
    fetch_safe_artwork_bytes,
    render_media_banner,
)
from .sync_cards import (
    DEFAULT_DISCORD_CARD_STYLE,
    extract_quality_label,
    format_size_mb,
    normalize_discord_card_style,
    render_progress_bar,
    truncate_card_title,
)
from .sync_live_cards import (
    DEFAULT_ALLOWED_POSTER_HOSTS,
    DiscordLiveTransport,
    _default_resolver,
    _payload_fingerprint,
    static_banner_alt,
    validate_poster_url,
)

MB_BYTES = 1024.0 * 1024.0
FAILOVER_MAX_AGE_SEC = 1800.0
MIN_PATCH_INTERVAL_SEC = 15.0
SMALL_CHANGE_INTERVAL_SEC = 30.0
MIN_PCT_DELTA_FOR_PATCH = 3
MAX_PROGRESS_PATCHES_PER_CYCLE = 2
INACTIVE_CARD_EXPIRY_SEC = 6 * 3600.0
REFRESH_TRIGGER_INTERVAL_SEC = 300.0
INDEXING_REFRESH_GRACE_SEC = 45.0
MAX_INDEXING_REFRESH_ATTEMPTS = 2
DORMANT_CARD_CHECK_INTERVAL_SEC = 60.0
LEGACY_FAIL_LOOKBACK_SEC = 300.0
LEGACY_FAIL_LOOKAHEAD_SEC = 1800.0
FAIL_EVENT_START_GRACE_SEC = 60.0
MAX_EPISODE_LINES = 10
_BANNER_BAR_LEN = 16
_CLASSIC_BAR_LEN = 16

STAGE_INDEXING = "STAGE_INDEXING"
STAGE_FAILED = "STAGE_FAILED"

MOVIE_HISTORY_PRIORITY: dict[str, int] = {
    "downloadFailed": 1,
    "grabbed": 2,
    "downloadFolderImported": 3,
    "movieFolderImported": 3,
}

# Palette matches accepted modern cinema cards (and classic fallback palette).
COLOR_RUNNING = 0x22C5DC
COLOR_WAITING = 0x8292A8
COLOR_UNPACKING = 0xA78BFA
COLOR_INDEXING = 0xF5C451
COLOR_WARNING = 0xF89544
COLOR_SUCCESS = 0x25C58C
COLOR_ERROR = 0xF05264

_CLASSIC_COLORS: dict[int, int] = {
    COLOR_RUNNING: 0x22C5DC,
    COLOR_WAITING: 0x64748B,
    COLOR_UNPACKING: 0xF97316,
    COLOR_INDEXING: 0xF97316,
    COLOR_WARNING: 0xF59E0B,
    COLOR_SUCCESS: 0x22C55E,
    COLOR_ERROR: 0xEF4444,
}

_SAB_PROCESSING_TOKENS: tuple[str, ...] = ("extract", "unpack", "verify", "verif", "repair")

_API_ERROR = object()

_APPROVAL_LABELS: dict[str, dict[int, str]] = {
    "de": {
        1: "Anfrage ausstehend",
        2: "Anfrage genehmigt",
        3: "Anfrage abgelehnt",
        4: "Anfrage fehlgeschlagen",
        5: "Anfrage abgeschlossen",
    },
    "en": {
        1: "Request pending",
        2: "Request approved",
        3: "Request declined",
        4: "Request failed",
        5: "Request completed",
    },
}

_SEERR_EMPTY: dict[str, Any] = {"name": None, "status": None, "media_status": None, "approved": None}


def _number(value: Any) -> Optional[float]:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) and n >= 0.0 else None


def _is_processing_status(status: str) -> bool:
    low = (status or "").lower()
    return any(tok in low for tok in _SAB_PROCESSING_TOKENS)


def _is_delayed_record(record: dict[str, Any]) -> bool:
    return str(record.get("status") or "").strip().lower() == "delay"


def _first_status_message(status_messages: Any) -> str:
    if not isinstance(status_messages, list):
        return ""
    for entry in status_messages:
        if not isinstance(entry, dict):
            continue
        msgs = entry.get("messages")
        if isinstance(msgs, list):
            for msg in msgs:
                clean = sanitize_text(str(msg or "")).strip()
                if clean:
                    return clean
        title = sanitize_text(str(entry.get("title") or "")).strip()
        if title:
            return title
    return ""


def _format_duration_sec(seconds: int) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _format_pct(pct: float, lang: str) -> str:
    return f"{int(round(pct))} %" if lang == "de" else f"{int(round(pct))}%"


def _safe_https_url(raw: str) -> str:
    val = (raw or "").strip().rstrip("/")
    if not val:
        return ""
    parsed = urllib.parse.urlparse(val)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    if any(ch.isspace() for ch in val):
        return ""
    return val


def _extract_image_url(images: Any, cover_type: str) -> str:
    if not isinstance(images, list):
        return ""
    target = cover_type.lower()
    for img in images:
        if isinstance(img, dict) and str(img.get("coverType") or "").lower() == target:
            url = str(img.get("remoteUrl") or img.get("url") or "").strip()
            if url.startswith("https://"):
                return url
    return ""


def _provider_equals(provider_ids: Any, key: str, value: Any, *, case_insensitive: bool = False) -> bool:
    if value is None or isinstance(value, bool) or not isinstance(provider_ids, dict):
        return False
    expected = str(value).strip()
    if not expected:
        return False
    found = provider_ids.get(key)
    if found is None or isinstance(found, bool):
        return False
    actual = str(found).strip()
    if not actual:
        return False
    return actual.lower() == expected.lower() if case_insensitive else actual == expected


def _provider_conflicts(provider_ids: Any, key: str, value: Any, *, case_insensitive: bool = False) -> bool:
    """Return True when both expected and candidate provider IDs are valid and disagree."""
    if value is None or isinstance(value, bool) or not isinstance(provider_ids, dict):
        return False
    expected = str(value).strip()
    if not expected:
        return False
    found = provider_ids.get(key)
    if found is None or isinstance(found, bool):
        return False
    actual = str(found).strip()
    if not actual:
        return False
    return (actual.lower() != expected.lower()) if case_insensitive else (actual != expected)


def _item_title_matches(title: Optional[str], item: dict[str, Any]) -> bool:
    if not title:
        return False
    return any(
        matches_title(title, str(item.get(field) or ""))
        for field in ("Name", "OriginalTitle", "Path")
    )


def _series_aliases(series_obj: dict[str, Any]) -> set[str]:
    """Reuse canonical media_titles.series_aliases (includes originalTitle) plus optional sortTitle."""
    aliases = series_aliases(series_obj)
    sort_val = series_obj.get("sortTitle")
    if isinstance(sort_val, str) and sort_val.strip():
        aliases.add(sort_val.strip())
    return aliases


def _format_approval_label(req_info: Optional[dict[str, Any]], lang: str) -> str:
    if not isinstance(req_info, dict):
        return ""
    status = req_info.get("status")
    if not isinstance(status, int) or isinstance(status, bool):
        return ""
    return _APPROVAL_LABELS.get(lang, _APPROVAL_LABELS["en"]).get(status, "")


def _format_storage_line(disk_info: Optional[dict[str, Any]], lang: str, *, mount_ok: bool) -> str:
    if not mount_ok or not isinstance(disk_info, dict):
        return ""
    total = _number(disk_info.get("total_bytes"))
    used = _number(disk_info.get("used_bytes"))
    if total is None or used is None or total <= 0.0:
        return ""
    free = max(0.0, total - used)
    free_gib = free / (1024.0 ** 3)
    used_pct = min(100.0, max(0.0, (used / total) * 100.0))
    if lang == "de":
        return f"HDD {free_gib:.1f} GiB frei ({used_pct:.1f} % belegt)".replace(".", ",")
    return f"HDD {free_gib:.1f} GiB free ({used_pct:.1f}% used)"


def _extract_record_quality(records: list[dict[str, Any]], fallback: str = "") -> str:
    for rec in records:
        if not isinstance(rec, dict):
            continue
        q_name = ""
        q_res = 0
        q_outer = rec.get("quality")
        if isinstance(q_outer, dict) and isinstance(q_outer.get("quality"), dict):
            q_inner = q_outer["quality"]
            q_name = str(q_inner.get("name") or "")
            try:
                q_res = int(q_inner.get("resolution") or 0)
            except (TypeError, ValueError):
                q_res = 0
        title = str(rec.get("title") or "")
        lbl = extract_quality_label(title, quality_name=q_name, resolution=q_res)
        if lbl and lbl.lower() != "unknown":
            return lbl
    return sanitize_text(fallback)[:64] if fallback and fallback.lower() != "unknown" else ""


def _search_resume_ts(retry_state: Optional[dict[str, Any]], ep_id: Any, *, fallback_lockout_sec: float = 6 * 3600.0) -> float:
    """Resolve earliest retry timestamp for an episode from Blueprint retry_state."""
    if not isinstance(retry_state, dict) or ep_id is None:
        return 0.0
    for key in (f"backlog:sonarr:ep:{ep_id}", f"backlog:sonarr:{ep_id}", str(ep_id)):
        entry = retry_state.get(key)
        if not isinstance(entry, dict):
            continue
        explicit = _number(entry.get("resume_at") or entry.get("next_attempt"))
        if explicit:
            return explicit
        retries = int(entry.get("retries") or 0)
        last_attempt = _number(entry.get("last_attempt")) or 0.0
        if retries >= 3 and last_attempt > 0.0:
            window = 24 * 3600.0 if (entry.get("lockout_alert_sent") or entry.get("retry_notification")) else fallback_lockout_sec
            return last_attempt + window
    return 0.0


def _fmt_date(dt: datetime.datetime, lang: str) -> str:
    return dt.strftime("%d.%m.%Y") if lang == "de" else dt.strftime("%Y-%m-%d")


class PipelineSabSnapshot:
    """Normalized snapshot of a SABnzbd queue payload."""

    def __init__(
        self,
        *,
        slots: list[dict[str, Any]],
        kbpersec: float = 0.0,
        top_nzo: Optional[str] = None,
        paused: bool = False,
        available: bool = True,
    ) -> None:
        self.slots = slots
        self.kbpersec = kbpersec
        self.top_nzo = top_nzo
        self.paused = paused
        self.available = available

    @classmethod
    def from_queue(cls, queue_data: Optional[dict[str, Any]]) -> PipelineSabSnapshot:
        if queue_data is None:
            return cls(slots=[], available=False)
        if not isinstance(queue_data, dict):
            return cls(slots=[], available=False)
        inner = queue_data.get("queue") if isinstance(queue_data.get("queue"), dict) else queue_data
        raw_slots = inner.get("slots") if isinstance(inner.get("slots"), list) else []
        slots = [s for s in raw_slots if isinstance(s, dict)]
        # SAB marks queued entries behind the active slot as "Downloading" too; only the first is live.
        top = next(
            (str(s.get("nzo_id")) for s in slots if s.get("nzo_id") and str(s.get("status") or "").lower() == "downloading"),
            None,
        )
        return cls(
            slots=slots,
            kbpersec=_number(inner.get("kbpersec")) or 0.0,
            top_nzo=top,
            paused=str(inner.get("paused", False)).lower() == "true",
            available=True,
        )


class PipelineTransfer:
    """Normalized transfer state for one *arr queue record paired with its SAB slot."""

    def __init__(
        self,
        *,
        record: dict[str, Any],
        total_mb: float,
        left_mb: Optional[float],
        speed_kbs: float,
        status: str,
        stage_key: str,
        color: int,
        error: str = "",
    ) -> None:
        self.record = record
        self.total_mb = total_mb
        self.left_mb = left_mb
        self.speed_kbs = speed_kbs
        self.status = status
        self.stage_key = stage_key
        self.color = color
        self.error = error

    @property
    def loaded_mb(self) -> float:
        return max(0.0, self.total_mb - self.left_mb) if self.left_mb is not None else 0.0

    @property
    def pct(self) -> int:
        if not self.total_mb or self.left_mb is None:
            return 0
        if self.left_mb == 0:
            return 100
        return min(99, int(self.loaded_mb * 100.0 / self.total_mb))

    @property
    def episode(self) -> Optional[int]:
        ep = self.record.get("episode")
        val = ep.get("episodeNumber") if isinstance(ep, dict) else None
        return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None

    def progress_text(self, lang: str, *, bar_style: str = "slim") -> str:
        if not self.total_mb or self.left_mb is None:
            return self.status
        bar_len = _BANNER_BAR_LEN if bar_style == "slim" else _CLASSIC_BAR_LEN
        bar = render_progress_bar(self.pct, length=bar_len, style=bar_style)
        if bar_style == "slim":
            return f"{self.status}  ·  **{_format_pct(self.pct, lang)}**\n{bar}"
        return f"{self.status} · `{bar}` **{_format_pct(self.pct, lang)}**"

    def metric_fields(self, lang: str) -> list[dict[str, Any]]:
        fields: list[dict[str, Any]] = []
        if lang == "de":
            lbl_dl, lbl_spd, lbl_eta = "Download", "Tempo", "Restzeit"
        else:
            lbl_dl, lbl_spd, lbl_eta = "Download", "Speed", "ETA"
        if self.total_mb > 0.0:
            if self.left_mb is not None:
                if self.total_mb >= 1024.0:
                    amt = f"{self.loaded_mb / 1024.0:.2f} / {self.total_mb / 1024.0:.2f} GiB"
                else:
                    amt = f"{self.loaded_mb:.1f} / {self.total_mb:.1f} MiB"
                if lang == "de":
                    amt = amt.replace(".", ",")
            else:
                amt = format_size_mb(self.total_mb, lang=lang)
            fields.append({"name": lbl_dl, "value": amt, "inline": True})
        if self.speed_kbs > 0.0:
            spd = f"{self.speed_kbs / 1024.0:.1f} MiB/s"
            if lang == "de":
                spd = spd.replace(".", ",")
            fields.append({"name": lbl_spd, "value": spd, "inline": True})
            if self.left_mb and self.left_mb > 0.0:
                eta = _format_duration_sec(math.ceil(self.left_mb * 1024.0 / self.speed_kbs))
                fields.append({"name": lbl_eta, "value": eta, "inline": True})
        return fields


def _stage_label(stage_key: str, lang: str) -> str:
    de = {
        "import_blocked": "Import blockiert",
        "check_download": "Download prüfen",
        "unpacking": "Entpacken & Integritätsprüfung",
        "importing": "Import läuft",
        "indexing": "Indizierung in Jellyfin",
        "import_pending": "Wartet auf Import",
        "paused": "Pausiert",
        "downloading": "Download läuft",
        "queued": "Warteschlange",
    }
    en = {
        "import_blocked": "Import blocked",
        "check_download": "Check download",
        "unpacking": "Unpacking & verifying",
        "importing": "Importing",
        "indexing": "Indexing in Jellyfin",
        "import_pending": "Waiting for import",
        "paused": "Paused",
        "downloading": "Downloading",
        "queued": "Queued",
    }
    return (de if lang == "de" else en).get(stage_key, stage_key)


def compute_transfer(record: dict[str, Any], sab: PipelineSabSnapshot, lang: str = "en") -> PipelineTransfer:
    nzo = str(record.get("downloadId") or "").strip()
    slot = next((s for s in sab.slots if nzo and str(s.get("nzo_id") or "").strip() == nzo), {})
    # Keep total/left paired from the same source (SAB reports MiB, *arr reports bytes).
    total_mb = _number(slot.get("mb"))
    left_mb = _number(slot.get("mbleft"))
    if not total_mb or left_mb is None:
        total_mb = (_number(record.get("size")) or 0.0) / MB_BYTES
        rem_bytes = _number(record.get("sizeleft"))
        left_mb = (rem_bytes / MB_BYTES) if rem_bytes is not None else None
    if left_mb is not None:
        left_mb = min(total_mb, left_mb) if total_mb else None

    state = str(record.get("trackedDownloadState") or "").strip().lower()
    raw_status = str(slot.get("status") or record.get("status") or "").strip().lower()
    warning = str(record.get("trackedDownloadStatus") or "").strip().lower() in ("warning", "error")
    error = _first_status_message(record.get("statusMessages"))
    speed = 0.0

    if "importblocked" in state:
        skey, color = "import_blocked", COLOR_WARNING
    elif warning or error or raw_status == "failed":
        skey, color = "check_download", COLOR_WARNING
    elif _is_processing_status(raw_status):
        skey, color = "unpacking", COLOR_UNPACKING
    elif state == "importing":
        skey, color = "importing", COLOR_INDEXING
    elif state == "imported":
        skey, color = "indexing", COLOR_INDEXING
    elif state == "importpending" or raw_status == "completed" or left_mb == 0.0:
        skey, color = "import_pending", COLOR_INDEXING
    elif raw_status == "paused" or (slot and sab.paused):
        skey, color = "paused", COLOR_WAITING
    elif nzo and sab.top_nzo and nzo == sab.top_nzo and sab.kbpersec > 0.0:
        skey, color = "downloading", COLOR_RUNNING
        speed = sab.kbpersec
    else:
        skey, color = "queued", COLOR_WAITING

    return PipelineTransfer(
        record=record,
        total_mb=total_mb or 0.0,
        left_mb=left_mb,
        speed_kbs=speed,
        status=_stage_label(skey, lang),
        stage_key=skey,
        color=color,
        error=error,
    )


def current_record(records: list[dict[str, Any]], sab: PipelineSabSnapshot) -> dict[str, Any]:
    by_id: dict[str, dict[str, Any]] = {}
    for rec in records:
        if isinstance(rec, dict) and rec.get("downloadId"):
            by_id.setdefault(str(rec["downloadId"]), rec)
    if sab.top_nzo and sab.top_nzo in by_id:
        return by_id[sab.top_nzo]
    for slot in sab.slots:
        nid = str(slot.get("nzo_id") or "")
        if nid and nid in by_id:
            return by_id[nid]
    return records[0] if records else {}


def _row_dot(stage_kind: str) -> str:
    return {
        "available": "🟢 ",
        "downloading": "🔵 ",
        "processing": "🟣 ",
        "warning": "🟠 ",
        "paused": "🟡 ",
        "indexing": "🟡 ",
        "search_paused": "🟡 ",
        "queued": "⚪ ",
        "scheduled": "⚪ ",
        "tba": "⚪ ",
        "waiting": "⚪ ",
    }.get(stage_kind, "")


def group_episode_rows(
    rows: list[tuple[int, str, str]],
    target: int,
    *,
    mark: bool = True,
    lang: str = "en",
    max_lines: int = MAX_EPISODE_LINES,
) -> str:
    """Bundle consecutive episodes sharing an identical status while keeping the active episode separate."""
    spans: list[tuple[int, int, str, str]] = []
    for number, status_text, kind in rows:
        if spans:
            start, end, prev_text, prev_kind = spans[-1]
            if (
                number == end + 1
                and status_text == prev_text
                and kind == prev_kind
                and (not mark or target not in (number, end))
            ):
                spans[-1] = (start, number, status_text, kind)
                continue
        spans.append((number, number, status_text, kind))

    active_idx = next((i for i, (s, e, _, _) in enumerate(spans) if s <= target <= e), 0)
    offset = max(0, min(active_idx - 2, len(spans) - max_lines))
    visible = spans[offset : offset + max_lines]
    lines: list[str] = []
    if offset:
        n_prev = sum(e - s + 1 for s, e, _, _ in spans[:offset])
        lines.append(f"*… {n_prev} frühere Folgen*" if lang == "de" else f"*… {n_prev} earlier episodes*")
    for s, e, status_text, kind in visible:
        label = f"E{s:02d}" if s == e else f"E{s:02d}–{e:02d}"
        dot = _row_dot(kind)
        marker = dot or ("› " if mark and s == target else "")
        lines.append(f"{marker}`{label}`  {status_text}")
    hidden = spans[offset + max_lines :]
    if hidden:
        n_more = sum(e - s + 1 for s, e, _, _ in hidden)
        lines.append(f"*… {n_more} weitere Folgen*" if lang == "de" else f"*… {n_more} more episodes*")
    return "\n".join(lines)


class JellyfinPipelineInspector:
    """Cached, fail-closed Jellyfin playability verifier (uses ``require_codec=True``)."""

    CACHE_TTL = 10.0

    def __init__(self, jellyfin: Any, sonarr: Any) -> None:
        self.jf = jellyfin
        self.sonarr = sonarr
        self._lock = threading.Lock()
        self._series_id_cache: dict[str, tuple[float, Any]] = {}
        self._series_eps_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def clear_cache(self) -> None:
        with self._lock:
            self._series_id_cache.clear()
            self._series_eps_cache.clear()

    def playable_movie(
        self,
        title: Optional[str],
        *,
        tmdb_id: Any = None,
        imdb_id: Optional[str] = None,
    ) -> Any:
        """Return playable movie dict, ``None`` if confirmed absent, or ``_API_ERROR`` on outage."""
        if not getattr(self.jf, "configured", False):
            return _API_ERROR

        def _match(candidates: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
            id_hits: list[dict[str, Any]] = []
            title_hits: list[dict[str, Any]] = []
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get("Type") or "").strip().lower()
                if item_type and item_type != "movie":
                    continue
                pids = item.get("ProviderIds") or {}
                if _provider_conflicts(pids, "Tmdb", tmdb_id) or _provider_conflicts(pids, "Imdb", imdb_id, case_insensitive=True):
                    continue
                if not media_playable(item, require_codec=True):
                    continue
                if _provider_equals(pids, "Tmdb", tmdb_id) or _provider_equals(pids, "Imdb", imdb_id, case_insensitive=True):
                    id_hits.append(item)
                elif _item_title_matches(title, item):
                    title_hits.append(item)
            if len(id_hits) == 1:
                return id_hits[0]
            if id_hits:
                return None
            return title_hits[0] if len(title_hits) == 1 else None

        if title:
            res = self.jf.search_items("Movie", title, timeout=5.0)
            if res is None:
                return _API_ERROR
            found = _match(res)
            if found is not None:
                return found
        all_movies = self.jf.search_items("Movie", timeout=8.0)
        if all_movies is None:
            return _API_ERROR
        return _match(all_movies)

    def _aliases_for(
        self,
        title: Optional[str],
        tvdb_id: Any,
        sonarr_series: Optional[list[dict[str, Any]]],
    ) -> set[str]:
        aliases: set[str] = {title} if title else set()
        candidates = sonarr_series if isinstance(sonarr_series, list) else []
        expected_tvdb = "" if (tvdb_id is None or isinstance(tvdb_id, bool)) else str(tvdb_id).strip()
        title_hits: list[dict[str, Any]] = []
        for s in candidates:
            if not isinstance(s, dict):
                continue
            raw_tvdb = s.get("tvdbId")
            cand_tvdb = "" if (raw_tvdb is None or isinstance(raw_tvdb, bool)) else str(raw_tvdb).strip()
            if expected_tvdb and cand_tvdb and cand_tvdb == expected_tvdb:
                aliases.update(_series_aliases(s))
                return aliases
            if expected_tvdb and cand_tvdb and cand_tvdb != expected_tvdb:
                continue
            if title and any(matches_title(title, a) for a in _series_aliases(s)):
                title_hits.append(s)
        if len(title_hits) == 1:
            aliases.update(_series_aliases(title_hits[0]))
        return aliases

    def find_series_id(
        self,
        title: Optional[str],
        tvdb_id: Any = None,
        *,
        sonarr_series: Optional[list[dict[str, Any]]] = None,
    ) -> Any:
        """Return Jellyfin Series Id, ``None`` if absent, or ``_API_ERROR`` on outage."""
        if not getattr(self.jf, "configured", False):
            return _API_ERROR
        now = time.monotonic()
        cache_key = f"tvdb:{tvdb_id}" if tvdb_id else f"title:{title}"
        with self._lock:
            cached = self._series_id_cache.get(cache_key)
        if cached and (now - cached[0]) < self.CACHE_TTL:
            return cached[1]

        aliases = self._aliases_for(title, tvdb_id, sonarr_series)

        def _pick(candidates: list[dict[str, Any]]) -> Optional[Any]:
            id_hits: list[Any] = []
            title_hits: list[Any] = []
            for s in candidates:
                if not isinstance(s, dict):
                    continue
                item_type = str(s.get("Type") or "").strip().lower()
                if item_type and item_type != "series":
                    continue
                pids = s.get("ProviderIds") or {}
                if _provider_conflicts(pids, "Tvdb", tvdb_id):
                    continue
                if _provider_equals(pids, "Tvdb", tvdb_id):
                    id_hits.append(s.get("Id"))
                elif any(_item_title_matches(alias, s) for alias in aliases if alias):
                    title_hits.append(s.get("Id"))
            if len(id_hits) == 1:
                return id_hits[0]
            if id_hits:
                return None
            return title_hits[0] if len(title_hits) == 1 else None

        ordered_terms = ([title] if title else []) + [a for a in sorted(aliases) if a and a != title]
        for term in ordered_terms:
            found = self.jf.search_items("Series", term, timeout=6.0)
            if found is None:
                return _API_ERROR
            picked = _pick(found)
            if picked:
                with self._lock:
                    self._series_id_cache[cache_key] = (now, picked)
                return picked
        all_series = self.jf.search_items("Series", timeout=8.0)
        if all_series is None:
            return _API_ERROR
        picked = _pick(all_series)
        if picked:
            with self._lock:
                self._series_id_cache[cache_key] = (now, picked)
        return picked

    def verified_episodes(
        self,
        title: Optional[str],
        season_num: Optional[int],
        *,
        tvdb_id: Any = None,
        sonarr_series: Optional[list[dict[str, Any]]] = None,
    ) -> Optional[list[str]]:
        """Return sorted ``['E01', 'E02', ...]`` verified playable in Jellyfin, or ``None`` on API outage."""
        target_id = self.find_series_id(title, tvdb_id, sonarr_series=sonarr_series)
        if target_id is _API_ERROR:
            return None
        if not target_id:
            return []
        now = time.monotonic()
        t_key = str(target_id)
        with self._lock:
            cached = self._series_eps_cache.get(t_key)
        if cached and (now - cached[0]) < self.CACHE_TTL:
            all_eps = cached[1]
        else:
            fetched = self.jf.episodes_of_series(target_id, timeout=8.0)
            if fetched is None:
                return None
            all_eps = fetched
            with self._lock:
                self._series_eps_cache[t_key] = (now, all_eps)
        verified: set[str] = set()
        for ep in all_eps:
            if not isinstance(ep, dict):
                continue
            pnum = ep.get("ParentIndexNumber")
            if season_num is not None and (isinstance(pnum, bool) or pnum != season_num):
                continue
            enum = ep.get("IndexNumber")
            if media_playable(ep, require_codec=True) and isinstance(enum, int) and not isinstance(enum, bool) and enum >= 0:
                verified.add(f"E{enum:02d}")
        return sorted(verified)


def _season_episodes(
    all_eps: list[dict[str, Any]],
    season: Any,
    now_dt: datetime.datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(monitored_season_eps_sorted, aired_or_present_eps)``."""
    season_eps = sorted(
        [e for e in all_eps if isinstance(e, dict) and e.get("seasonNumber") == season and e.get("monitored", True)],
        key=lambda e: int(e.get("episodeNumber") or 0),
    )
    aired = [
        e
        for e in season_eps
        if e.get("hasFile") or (e.get("airDateUtc") and parse_iso_date(str(e["airDateUtc"])) <= now_dt)
    ]
    return season_eps, aired


def _aired_verified(aired: list[dict[str, Any]], verified: list[str]) -> set[str]:
    expected = {f"E{int(ep.get('episodeNumber') or 0):02d}" for ep in aired}
    return expected.intersection(verified)


def _build_details_lines(
    *,
    requester_name: Optional[str],
    show_requester: bool,
    storage_line: str,
    extra_lines: Optional[list[str]] = None,
    lang: str,
) -> list[str]:
    lines: list[str] = []
    if extra_lines:
        lines.extend(x for x in extra_lines if x)
    if show_requester and requester_name:
        clean_req = sanitize_text(requester_name)[:64]
        lines.append(f"Angefragt von **{clean_req}**" if lang == "de" else f"Requested by **{clean_req}**")
    if storage_line:
        lines.append(storage_line)
    return lines


def _finalize_embed(
    *,
    author: str,
    title: str,
    description: str,
    color: int,
    footer: str,
    fields: Optional[list[dict[str, Any]]] = None,
    item_url: str = "",
    poster_url: str = "",
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
    card_style: str = DEFAULT_DISCORD_CARD_STYLE,
    has_banner: bool = False,
) -> dict[str, Any]:
    style = normalize_discord_card_style(card_style)
    eff_color = _CLASSIC_COLORS.get(color, color) if style == "classic" else color
    embed: dict[str, Any] = {
        "author": {"name": author[:256]},
        "title": truncate_card_title(title or "Media item")[:256] or "Media item",
        "description": description[:3800],
        "color": eff_color,
        "footer": {"text": footer[:100]},
    }
    if fields:
        embed["fields"] = fields
    if item_url and item_url.startswith("https://"):
        embed["url"] = item_url
    use_banner = bool(has_banner) and style == "modern"
    if use_banner:
        embed["image"] = {"url": f"attachment://{BANNER_FILENAME}"}
    elif style == "modern" and poster_url:
        safe_p = validate_poster_url(
            poster_url,
            allowed_hosts=allowed_poster_hosts,
            resolve_dns=resolve_poster_dns,
            resolver_fn=poster_resolver_fn,
        )
        if safe_p:
            embed["thumbnail"] = {"url": safe_p}
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def _meta_line(kind: str, quality_tag: str, approval_label: str) -> str:
    parts = [kind]
    if quality_tag:
        q_parts = [
            sanitize_text(p).strip()
            for p in quality_tag.replace("•", "/").replace("·", "/").split("/")
            if sanitize_text(p).strip() and sanitize_text(p).strip().lower() != "unknown"
        ]
        parts.extend(q_parts[:3])
    if approval_label:
        parts.append(approval_label)
    return "  ·  ".join(parts)


def _select_unique_season_jobs(
    records: list[dict[str, Any]],
    sab: PipelineSabSnapshot,
    lang: str,
) -> tuple[list[PipelineTransfer], bool]:
    """Deduplicate season jobs by ``downloadId`` and drop exact/subsumed overlaps.

    Independent disjoint jobs (and records lacking episode numbers) are always kept.
    Returns ``(kept_transfers, has_partial_overlap)``.
    """
    slot_pos = {
        str(s.get("nzo_id")): idx
        for idx, s in enumerate(sab.slots)
        if isinstance(s, dict) and s.get("nzo_id")
    }
    by_dl: dict[str, dict[str, Any]] = {}
    for rec in records:
        if not isinstance(rec, dict) or not rec.get("downloadId"):
            continue
        dl_id = str(rec["downloadId"])
        entry = by_dl.get(dl_id)
        if entry is None:
            tr = compute_transfer(rec, sab, lang)
            entry = {
                "dl_id": dl_id,
                "transfer": tr,
                "eps": set(),
                "is_active": bool(sab.top_nzo and dl_id == sab.top_nzo),
                "slot_idx": slot_pos.get(dl_id, 10_000_000),
            }
            by_dl[dl_id] = entry
        ep = rec.get("episode")
        ep_num = ep.get("episodeNumber") if isinstance(ep, dict) else None
        if isinstance(ep_num, (int, float)) and not isinstance(ep_num, bool):
            entry["eps"].add(int(ep_num))

    ordered = sorted(
        by_dl.values(),
        key=lambda e: (
            -len(e["eps"]),
            0 if e["is_active"] else 1,
            0 if e["transfer"].color != COLOR_WARNING else 1,
            0 if e["transfer"].left_mb is not None else 1,
            e["slot_idx"],
            e["dl_id"],
        ),
    )
    kept: list[dict[str, Any]] = []
    for cand in ordered:
        c_eps: set[int] = cand["eps"]
        if c_eps and any(k["eps"] and c_eps <= k["eps"] for k in kept):
            continue
        kept.append(cand)

    has_partial_overlap = False
    seen_eps: set[int] = set()
    for entry in kept:
        if entry["eps"] & seen_eps:
            has_partial_overlap = True
            break
        seen_eps.update(entry["eps"])
    return [e["transfer"] for e in kept], has_partial_overlap


def render_pipeline_tv_card(
    group: dict[str, Any],
    sab: PipelineSabSnapshot,
    *,
    disk_info: Optional[dict[str, Any]] = None,
    mount_ok: bool = False,
    episode_files: Optional[list[dict[str, Any]]] = None,
    req_info: Optional[dict[str, Any]] = None,
    quality_tag: str = "",
    failover_note: Optional[str] = None,
    source: str = "media-sync",
    lang: str = "en",
    card_style: str = DEFAULT_DISCORD_CARD_STYLE,
    has_banner: bool = False,
    show_requester: bool = False,
    show_storage: bool = False,
    minimize_data: bool = True,
    now_dt: Optional[datetime.datetime] = None,
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
) -> dict[str, Any]:
    """Render a full-parity series+season Discord live card (DE/EN, modern/classic)."""
    eff_lang = lang if lang in ("en", "de") else "en"
    style = normalize_discord_card_style(card_style)
    bar_style = "slim" if (style == "modern" and has_banner) else ("slim" if style == "modern" else "block")
    now = now_dt or datetime.datetime.now(UTC)
    season = group.get("season", 1)
    records = [r for r in (group.get("queue_records") or []) if isinstance(r, dict)]
    focus = current_record(records, sab)
    job = compute_transfer(focus, sab, eff_lang)
    target = job.episode or int(group.get("active_target_ep") or 1)
    aired = group.get("aired_eps") or []
    episodes = group.get("season_eps") or []
    verified_nums: set[int] = set(group.get("verified_nums") or set())
    online = sum(int(e.get("episodeNumber") or 0) in verified_nums for e in aired)
    imported_mb = 0.0
    if show_storage and mount_ok and isinstance(episode_files, list):
        imported_mb = sum(
            float(f.get("size") or 0.0)
            for f in episode_files
            if isinstance(f, dict) and f.get("seasonNumber") == season
        ) / MB_BYTES

    by_ep: dict[Optional[int], PipelineTransfer] = {}
    for rec in records:
        ep_num = (rec.get("episode") or {}).get("episodeNumber") if isinstance(rec.get("episode"), dict) else None
        if ep_num not in by_ep or rec is focus:
            by_ep[ep_num] = compute_transfer(rec, sab, eff_lang)

    rows: list[tuple[int, str, str]] = []
    warnings: list[str] = []
    search_resume = group.get("search_resume") or {}
    for ep in episodes:
        num = int(ep.get("episodeNumber") or 1)
        tr = by_ep.get(num)
        if tr is not None:
            if tr.color == COLOR_WARNING:
                fallback_warn = "Bitte in Sonarr prüfen" if eff_lang == "de" else "Check in Sonarr"
                reason = fallback_warn if minimize_data else (tr.error or fallback_warn)
                warnings.append(f"**E{num:02d}**  {sanitize_text(reason)[:300]}")
            if num == target and focus:
                continue
            if tr.stage_key == "queued" and job.speed_kbs > 0.0:
                status_txt = f"Wartet auf E{target:02d}" if eff_lang == "de" else f"Waiting for E{target:02d}"
                kind = "waiting"
            else:
                status_txt = tr.status
                kind = {
                    "downloading": "downloading",
                    "unpacking": "processing",
                    "importing": "processing",
                    "import_pending": "waiting",
                    "import_blocked": "warning",
                    "check_download": "warning",
                    "paused": "paused",
                    "indexing": "indexing",
                    "queued": "queued",
                }.get(tr.stage_key, "queued")
            if num in verified_nums:
                status_txt += " · Version verfügbar" if eff_lang == "de" else " · Version available"
            rows.append((num, status_txt, kind))
            continue
        if num in verified_nums:
            rows.append((num, "In Jellyfin verfügbar" if eff_lang == "de" else "Available in Jellyfin", "available"))
        elif ep.get("hasFile"):
            rows.append((num, "Indizierung in Jellyfin" if eff_lang == "de" else "Indexing in Jellyfin", "indexing"))
        elif ep.get("airDateUtc"):
            air_dt = parse_iso_date(str(ep["airDateUtc"]))
            if air_dt != FAR_FUTURE and air_dt > now:
                lbl = f"Geplant für {_fmt_date(air_dt, eff_lang)}" if eff_lang == "de" else f"Scheduled {_fmt_date(air_dt, eff_lang)}"
                rows.append((num, lbl, "scheduled"))
            elif float(search_resume.get(num) or 0.0) > now.timestamp():
                resume_ts = int(search_resume[num])
                lbl = (
                    f"Suche pausiert · Prüfung frühestens <t:{resume_ts}:R>"
                    if eff_lang == "de"
                    else f"Search paused · next check <t:{resume_ts}:R>"
                )
                rows.append((num, lbl, "search_paused"))
            else:
                rows.append((num, "Suche & Warteschlange" if eff_lang == "de" else "Searching & queued", "queued"))
        else:
            rows.append((num, "Ausstrahlung offen" if eff_lang == "de" else "Air date TBA", "tba"))

    if not aired:
        if not episodes:
            summary = "**Warte auf Episodendaten**" if eff_lang == "de" else "**Waiting for episode metadata**"
        else:
            summary = "**Noch keine Folge erschienen**" if eff_lang == "de" else "**No episodes aired yet**"
    else:
        summary = (
            f"**{online} von {len(aired)} Folgen in Jellyfin verfügbar**"
            if eff_lang == "de"
            else f"**{online} of {len(aired)} episodes available in Jellyfin**"
        )
    future_count = max(0, len(episodes) - len(aired))
    if future_count:
        summary += (
            f"  ·  {future_count} noch unveröffentlicht"
            if eff_lang == "de"
            else f"  ·  {future_count} unreleased"
        )

    dl_label = "Download"
    if job.episode is not None:
        is_pack = bool(focus.get("downloadId")) and sum(r.get("downloadId") == focus.get("downloadId") for r in records) > 1
        if is_pack:
            dl_label = f"Folgenpaket · E{job.episode:02d}" if eff_lang == "de" else f"Season Pack · E{job.episode:02d}"
        else:
            dl_label = f"E{job.episode:02d}"

    fields = job.metric_fields(eff_lang)
    if focus:
        if job.episode in verified_nums:
            summary += "  ·  Version verfügbar" if eff_lang == "de" else "  ·  Version available"
        summary += f"\n**{dl_label}**  ·  {job.progress_text(eff_lang, bar_style=bar_style)}"

    extra_amounts: list[str] = []
    # Deduplicate season packs by downloadId AND drop subsumed single-ep/duplicate overlaps.
    if all(r.get("downloadId") for r in records) and records:
        kept_trs, partial_overlap = _select_unique_season_jobs(records, sab, eff_lang)
        focus_dl_id = str(focus.get("downloadId") or "")
        show_sum = len(kept_trs) > 1 or (
            len(kept_trs) == 1 and str(kept_trs[0].record.get("downloadId") or "") != focus_dl_id
        )
        if show_sum and all(t.left_mb is not None for t in kept_trs):
            left_sum = sum(t.left_mb for t in kept_trs if t.left_mb is not None)
            if left_sum > 0.0:
                sz = format_size_mb(left_sum, lang=eff_lang)
                if eff_lang == "de":
                    ov_note = " (inkl. Überlappung)" if partial_overlap else ""
                    extra_amounts.append(f"Offene Downloads dieser Staffel  ·  {sz} übrig{ov_note}")
                else:
                    ov_note = " (incl. overlap)" if partial_overlap else ""
                    extra_amounts.append(f"Open season downloads  ·  {sz} left{ov_note}")
    if imported_mb > 0.0:
        sz_imp = format_size_mb(imported_mb, lang=eff_lang)
        extra_amounts.append(
            f"Bereits auf der HDD  ·  {sz_imp}" if eff_lang == "de" else f"Already on disk  ·  {sz_imp}"
        )

    if len(warnings) > 3:
        more_n = len(warnings) - 3
        warnings = warnings[:3] + [
            f"… {more_n} weitere blockierte Importe" if eff_lang == "de" else f"… {more_n} more blocked imports"
        ]

    approval_lbl = _format_approval_label(req_info, eff_lang) if show_requester else ""
    cat_word = "Serie" if eff_lang == "de" else "Series"
    sections = [f"{_meta_line(cat_word, quality_tag, approval_lbl)}\n{summary}"]
    if failover_note:
        sections.append(failover_note)
    if warnings:
        sections.append("\n".join(warnings))

    if rows:
        pivot = min(rows, key=lambda row: abs(row[0] - target))[0]
        fields.append(
            {
                "name": "Folgen" if eff_lang == "de" else "Episodes",
                "value": group_episode_rows(rows, pivot, mark=not focus, lang=eff_lang)[:1024],
                "inline": False,
            }
        )

    s_line = _format_storage_line(disk_info, eff_lang, mount_ok=mount_ok) if show_storage else ""
    req_name = str(req_info.get("name")) if (show_requester and isinstance(req_info, dict) and req_info.get("name")) else None
    detail_lines: list[str] = list(extra_amounts)
    if s_line:
        detail_lines.append(s_line)
    if req_name or detail_lines:
        if req_name:
            hdr_name = f"Angefragt von {sanitize_text(req_name)}" if eff_lang == "de" else f"Requested by {sanitize_text(req_name)}"
            fields.append({"name": hdr_name[:256], "value": "\n".join(detail_lines) or "—", "inline": False})
        else:
            fields.append(
                {
                    "name": "Speicher" if eff_lang == "de" else "Storage",
                    "value": "\n".join(detail_lines),
                    "inline": False,
                }
            )

    color = COLOR_WARNING if (warnings or failover_note) else job.color
    if not focus and not failover_note and any(
        ep.get("hasFile") and int(ep.get("episodeNumber") or 0) not in verified_nums for ep in aired
    ):
        color = COLOR_INDEXING

    src_label = sanitize_text(source)[:48] or "media-sync"
    if focus:
        author_suffix = job.status
    elif color == COLOR_INDEXING:
        author_suffix = "Indizierung in Jellyfin" if eff_lang == "de" else "Indexing in Jellyfin"
    elif any(kind == "search_paused" for _, _, kind in rows):
        author_suffix = "Suche pausiert" if eff_lang == "de" else "Search paused"
    else:
        author_suffix = "Warteschlange & Suche" if eff_lang == "de" else "Queue & Search"

    season_lbl = "Staffel" if eff_lang == "de" else "Season"
    display_header = f"{group.get('title') or ('Serie' if eff_lang == 'de' else 'Series')} · {season_lbl} {season}"
    footer_lbl = "Live-Aktualisierung" if eff_lang == "de" else "Live Update"
    states_sig = hashlib.sha256(
        repr((rows, warnings, bool(failover_note), focus.get("downloadId"))).encode("utf-8")
    ).hexdigest()[:16]
    stage = f"tv|{target}|{online}|{color}|{future_count}|{job.stage_key}|{states_sig}"

    payload = _finalize_embed(
        author=f"{src_label}  ·  {author_suffix}",
        title=display_header,
        description="\n\n".join(sections),
        color=color,
        footer=f"{src_label}  ·  {footer_lbl}",
        fields=fields,
        poster_url="" if minimize_data else str(group.get("poster_url") or ""),
        allowed_poster_hosts=allowed_poster_hosts,
        resolve_poster_dns=resolve_poster_dns,
        poster_resolver_fn=poster_resolver_fn,
        card_style=style,
        has_banner=has_banner,
    )
    return {
        "payload": payload,
        "display_header": display_header,
        "stage": stage,
        "pct": job.pct,
    }


def render_pipeline_movie_card(
    group: dict[str, Any],
    sab: PipelineSabSnapshot,
    *,
    is_ready: bool = False,
    disk_info: Optional[dict[str, Any]] = None,
    mount_ok: bool = False,
    req_info: Optional[dict[str, Any]] = None,
    quality_tag: str = "",
    failover_note: Optional[str] = None,
    source: str = "media-sync",
    lang: str = "en",
    card_style: str = DEFAULT_DISCORD_CARD_STYLE,
    has_banner: bool = False,
    show_requester: bool = False,
    show_storage: bool = False,
    minimize_data: bool = True,
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
) -> dict[str, Any]:
    """Render a full-parity movie Discord live card (DE/EN, modern/classic)."""
    eff_lang = lang if lang in ("en", "de") else "en"
    style = normalize_discord_card_style(card_style)
    bar_style = "slim" if style == "modern" else "block"
    title = str(group.get("title") or ("Film" if eff_lang == "de" else "Movie"))
    year = group.get("year")
    display_header = f"{title} ({year})" if year else title
    records = [r for r in (group.get("queue_records") or []) if isinstance(r, dict)]
    rec = current_record(records, sab)
    job = compute_transfer(rec, sab, eff_lang)

    approval_lbl = _format_approval_label(req_info, eff_lang) if show_requester else ""
    cat_word = "Film" if eff_lang == "de" else "Movie"
    sections = [_meta_line(cat_word, quality_tag, approval_lbl)]
    if job.color == COLOR_WARNING:
        fb = "Bitte in Radarr prüfen" if eff_lang == "de" else "Check in Radarr"
        sections.append(fb if minimize_data else (sanitize_text(job.error)[:1200] or fb))
    if failover_note:
        sections.append(failover_note)
    if is_ready:
        sections.append(
            "Eine Version ist bereits in Jellyfin verfügbar."
            if eff_lang == "de"
            else "A version is already available in Jellyfin."
        )
    sections.append(job.progress_text(eff_lang, bar_style=bar_style))

    fields = job.metric_fields(eff_lang)
    s_line = _format_storage_line(disk_info, eff_lang, mount_ok=mount_ok) if show_storage else ""
    req_name = str(req_info.get("name")) if (show_requester and isinstance(req_info, dict) and req_info.get("name")) else None
    if req_name:
        hdr_name = f"Angefragt von {sanitize_text(req_name)}" if eff_lang == "de" else f"Requested by {sanitize_text(req_name)}"
        fields.append({"name": hdr_name[:256], "value": s_line or "—", "inline": False})
    elif s_line:
        fields.append({"name": "Speicher" if eff_lang == "de" else "Storage", "value": s_line, "inline": False})

    src_label = sanitize_text(source)[:48] or "media-sync"
    footer_lbl = "Live-Aktualisierung" if eff_lang == "de" else "Live Update"
    color = COLOR_WARNING if failover_note else job.color
    stage = f"movie|{job.stage_key}|{color}|{is_ready}|{rec.get('downloadId')}"
    payload = _finalize_embed(
        author=f"{src_label}  ·  {job.status}",
        title=display_header,
        description="\n\n".join(sections),
        color=color,
        footer=f"{src_label}  ·  {footer_lbl}",
        fields=fields,
        poster_url="" if minimize_data else str(group.get("poster_url") or ""),
        allowed_poster_hosts=allowed_poster_hosts,
        resolve_poster_dns=resolve_poster_dns,
        poster_resolver_fn=poster_resolver_fn,
        card_style=style,
        has_banner=has_banner,
    )
    return {
        "payload": payload,
        "display_header": display_header,
        "stage": stage,
        "pct": job.pct,
    }


def _banner_meta_fp(
    title: str,
    quality_tag: str,
    media_type: str,
    lang: str,
    poster_url: str,
    backdrop_url: str,
    poster_bytes: Optional[bytes],
    backdrop_bytes: Optional[bytes],
) -> str:
    """Compute a deterministic fingerprint for static banner inputs before artwork fetches."""
    return hashlib.sha256(
        (
            f"{title}|{quality_tag}|{media_type}|{lang}|{poster_url}|{backdrop_url}|"
            f"{hashlib.sha256(poster_bytes).hexdigest()[:16] if poster_bytes else ''}|"
            f"{hashlib.sha256(backdrop_bytes).hexdigest()[:16] if backdrop_bytes else ''}"
        ).encode("utf-8")
    ).hexdigest()


def _render_indexing_payload(
    card: dict[str, Any],
    *,
    req_info: Optional[dict[str, Any]],
    disk_info: Optional[dict[str, Any]],
    mount_ok: bool,
    source: str,
    lang: str,
    card_style: str,
    has_banner: bool,
    show_requester: bool,
    show_storage: bool,
    minimize_data: bool,
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
) -> dict[str, Any]:
    eff_lang = lang if lang in ("en", "de") else "en"
    cat_word = ("Serie" if eff_lang == "de" else "Series") if card.get("m_type") == "tv" else ("Film" if eff_lang == "de" else "Movie")
    approval_lbl = _format_approval_label(req_info, eff_lang) if show_requester else ""
    req_name = str(req_info.get("name")) if (show_requester and isinstance(req_info, dict) and req_info.get("name")) else None
    s_line = _format_storage_line(disk_info, eff_lang, mount_ok=mount_ok) if show_storage else ""
    wait_txt = "**Warte auf die Bestätigung von Jellyfin**" if eff_lang == "de" else "**Waiting for Jellyfin confirmation**"
    sections = [_meta_line(cat_word, str(card.get("quality_tag") or ""), approval_lbl), wait_txt]
    details = _build_details_lines(requester_name=req_name, show_requester=show_requester, storage_line=s_line, lang=eff_lang)
    if details:
        sections.append("\n".join(details))
    src_label = sanitize_text(source)[:48] or "media-sync"
    author_txt = "Indizierung in Jellyfin" if eff_lang == "de" else "Indexing in Jellyfin"
    footer_txt = "Live-Aktualisierung" if eff_lang == "de" else "Live Update"
    return _finalize_embed(
        author=f"{src_label}  ·  {author_txt}",
        title=str(card.get("display_header") or card.get("title") or "Media item"),
        description="\n\n".join(sections),
        color=COLOR_INDEXING,
        footer=f"{src_label}  ·  {footer_txt}",
        poster_url="" if minimize_data else str(card.get("poster_url") or ""),
        allowed_poster_hosts=allowed_poster_hosts,
        resolve_poster_dns=resolve_poster_dns,
        poster_resolver_fn=poster_resolver_fn,
        card_style=card_style,
        has_banner=has_banner,
    )


def _render_failed_payload(
    card: dict[str, Any],
    *,
    error_message: str,
    source_title: Optional[str],
    req_info: Optional[dict[str, Any]],
    disk_info: Optional[dict[str, Any]],
    mount_ok: bool,
    source: str,
    lang: str,
    card_style: str,
    has_banner: bool,
    show_requester: bool,
    show_storage: bool,
    minimize_data: bool,
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
) -> dict[str, Any]:
    eff_lang = lang if lang in ("en", "de") else "en"
    cat_word = ("Serie" if eff_lang == "de" else "Series") if card.get("m_type") == "tv" else ("Film" if eff_lang == "de" else "Movie")
    approval_lbl = _format_approval_label(req_info, eff_lang) if show_requester else ""
    req_name = str(req_info.get("name")) if (show_requester and isinstance(req_info, dict) and req_info.get("name")) else None
    s_line = _format_storage_line(disk_info, eff_lang, mount_ok=mount_ok) if show_storage else ""
    default_msg = "Download abgebrochen oder fehlgeschlagen." if eff_lang == "de" else "Download aborted or failed."
    clean_msg = default_msg if minimize_data else (sanitize_text(error_message)[:700] or default_msg)
    release_line = "" if (minimize_data or not source_title) else f"\n`{sanitize_text(source_title)[:200]}`"
    heading = "**✗  Download fehlgeschlagen**" if eff_lang == "de" else "**✗  Download failed**"
    sections = [_meta_line(cat_word, str(card.get("quality_tag") or ""), approval_lbl), f"{heading}{release_line}\n`{clean_msg}`"]
    details = _build_details_lines(requester_name=req_name, show_requester=show_requester, storage_line=s_line, lang=eff_lang)
    if details:
        sections.append("\n".join(details))
    src_label = sanitize_text(source)[:48] or "media-sync"
    author_txt = "Download fehlgeschlagen" if eff_lang == "de" else "Download failed"
    return _finalize_embed(
        author=f"{src_label}  ·  {author_txt}",
        title=str(card.get("display_header") or card.get("title") or "Media item"),
        description="\n\n".join(sections),
        color=COLOR_ERROR,
        footer=f"{src_label}  ·  {author_txt}",
        poster_url="" if minimize_data else str(card.get("poster_url") or ""),
        allowed_poster_hosts=allowed_poster_hosts,
        resolve_poster_dns=resolve_poster_dns,
        poster_resolver_fn=poster_resolver_fn,
        card_style=card_style,
        has_banner=has_banner,
    )


def _render_success_payload(
    card: dict[str, Any],
    *,
    verified_count: int,
    season_eps: list[dict[str, Any]],
    future_eps: list[dict[str, Any]],
    item_url: str,
    req_info: Optional[dict[str, Any]],
    disk_info: Optional[dict[str, Any]],
    mount_ok: bool,
    source: str,
    lang: str,
    card_style: str,
    has_banner: bool,
    show_requester: bool,
    show_storage: bool,
    minimize_data: bool,
    allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
    resolve_poster_dns: bool = True,
    poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
) -> dict[str, Any]:
    eff_lang = lang if lang in ("en", "de") else "en"
    is_tv = card.get("m_type", "tv") == "tv"
    season_lbl = "Staffel" if eff_lang == "de" else "Season"
    title_raw = str(card.get("title") or "Media item")
    header = f"{title_raw} · {season_lbl} {card.get('season', 1)}" if is_tv else str(card.get("display_header") or title_raw)
    cat_word = ("Serie" if eff_lang == "de" else "Series") if is_tv else ("Film" if eff_lang == "de" else "Movie")
    approval_lbl = _format_approval_label(req_info, eff_lang) if show_requester else ""
    req_name = str(req_info.get("name")) if (show_requester and isinstance(req_info, dict) and req_info.get("name")) else None
    s_line = _format_storage_line(disk_info, eff_lang, mount_ok=mount_ok) if show_storage else ""
    if is_tv:
        status_txt = (
            f"{verified_count} von {len(season_eps)} Folgen in Jellyfin verfügbar"
            if eff_lang == "de"
            else f"{verified_count} of {len(season_eps)} episodes available in Jellyfin"
        )
    else:
        status_txt = "Jetzt in Jellyfin verfügbar" if eff_lang == "de" else "Now available in Jellyfin"

    sections = [_meta_line(cat_word, str(card.get("quality_tag") or ""), approval_lbl), f"**✓  {status_txt}**"]
    if future_eps:
        upcoming = min(future_eps, key=lambda e: parse_iso_date(str(e.get("airDateUtc") or "")))
        air_raw = upcoming.get("airDateUtc")
        air_dt = parse_iso_date(str(air_raw)) if air_raw else FAR_FUTURE
        ep_num = int(upcoming.get("episodeNumber") or 1)
        if air_dt != FAR_FUTURE:
            when = f"voraussichtlich am {_fmt_date(air_dt, eff_lang)}" if eff_lang == "de" else f"expected {_fmt_date(air_dt, eff_lang)}"
        else:
            when = "Termin offen" if eff_lang == "de" else "Date TBA"
        note = "Automatischer Download bei Veröffentlichung." if eff_lang == "de" else "Automatic download upon release."
        sections.append(f"**E{ep_num:02d}**  ·  {when}\n{note}")

    details = _build_details_lines(requester_name=req_name, show_requester=show_requester, storage_line=s_line, lang=eff_lang)
    if details:
        sections.append("\n".join(details))
    src_label = sanitize_text(source)[:48] or "media-sync"
    author_txt = "Bereit zum Streamen" if eff_lang == "de" else "Ready to stream"
    footer_txt = "Videostream verifiziert" if eff_lang == "de" else "Video stream verified"
    return _finalize_embed(
        author=f"{src_label}  ·  {author_txt}",
        title=header,
        description="\n\n".join(sections),
        color=COLOR_SUCCESS,
        footer=f"{src_label}  ·  {footer_txt}",
        item_url=item_url,
        poster_url="" if minimize_data else str(card.get("poster_url") or ""),
        allowed_poster_hosts=allowed_poster_hosts,
        resolve_poster_dns=resolve_poster_dns,
        poster_resolver_fn=poster_resolver_fn,
        card_style=card_style,
        has_banner=has_banner,
    )


def resolve_movie_inactive_outcome(
    card: dict[str, Any],
    movie_obj: dict[str, Any],
    radarr: Any,
) -> tuple[str, Optional[dict[str, Any]]]:
    """Distinguish real import indexing, confirmed download failure, or unclear API state."""
    if movie_obj.get("hasFile"):
        return "indexing", None
    movie_id = movie_obj.get("id") if movie_obj.get("id") is not None else card.get("id")
    if movie_id is None:
        return "unclear", None
    history = radarr.movie_history(int(movie_id), timeout=6.0)
    if not isinstance(history, list):
        return "unclear", None

    relevant: list[tuple[float, int, int, str, dict[str, Any]]] = []
    for ev in history:
        if not isinstance(ev, dict):
            return "unclear", None
        ev_type = str(ev.get("eventType") or "")
        prio = MOVIE_HISTORY_PRIORITY.get(ev_type)
        if prio is None:
            continue
        dt = parse_iso_date(str(ev.get("date") or ""))
        if dt == FAR_FUTURE:
            return "unclear", None
        ev_id = ev.get("id")
        numeric_id = int(ev_id) if isinstance(ev_id, (int, float)) and not isinstance(ev_id, bool) else 0
        relevant.append((dt.timestamp(), prio, numeric_id, ev_type, ev))

    if not relevant:
        return "indexing", None
    relevant.sort(key=lambda item: (item[0], item[1], item[2]))
    latest_ts, _, _, latest_type, latest_ev = relevant[-1]
    if latest_type != "downloadFailed":
        return "indexing", None

    card_dl_id = str(card.get("last_download_id") or "").strip().lower()
    ev_dl_id = str(latest_ev.get("downloadId") or "").strip().lower()
    dl_started = card.get("download_started_at")
    if card_dl_id:
        if ev_dl_id:
            return ("failed", latest_ev) if ev_dl_id == card_dl_id else ("unclear", None)
        if dl_started is not None and latest_ts >= float(dl_started) - FAIL_EVENT_START_GRACE_SEC:
            return "failed", latest_ev
        return "unclear", None
    if dl_started is not None:
        return ("failed", latest_ev) if latest_ts >= float(dl_started) - FAIL_EVENT_START_GRACE_SEC else ("unclear", None)
    last_active = float(card.get("last_active") or 0.0)
    if last_active > 0.0 and (last_active - LEGACY_FAIL_LOOKBACK_SEC) <= latest_ts <= (last_active + LEGACY_FAIL_LOOKAHEAD_SEC):
        return "failed", latest_ev
    return "unclear", None


class PipelineCardManager:
    """Orchestrates grouped series+season and movie Discord live cards."""

    def __init__(
        self,
        transport: DiscordLiveTransport,
        *,
        jellyfin: Any = None,
        radarr: Any = None,
        sonarr: Any = None,
        sab: Any = None,
        seerr: Any = None,
        max_creates_per_cycle: int = 2,
        allowed_poster_hosts: frozenset[str] = DEFAULT_ALLOWED_POSTER_HOSTS,
        resolve_poster_dns: bool = True,
        poster_resolver_fn: Callable[[str], list[str]] = _default_resolver,
        source: str = "media-sync",
        lang: str = "en",
        card_style: str = DEFAULT_DISCORD_CARD_STYLE,
        minimize_data: bool = True,
        show_requester: bool = False,
        show_storage: bool = False,
        public_url: str = "",
        banners_enabled: Optional[bool] = None,
    ) -> None:
        self.transport = transport
        self.jellyfin = jellyfin
        self.radarr = radarr
        self.sonarr = sonarr
        self.sab = sab
        self.seerr = seerr
        self.inspector = JellyfinPipelineInspector(jellyfin, sonarr)
        self.max_creates_per_cycle = max(1, int(max_creates_per_cycle))
        self.allowed_poster_hosts = allowed_poster_hosts
        self.resolve_poster_dns = resolve_poster_dns
        self.poster_resolver_fn = poster_resolver_fn
        self.source = source
        self.lang = lang if lang in ("en", "de") else "en"
        self.card_style = normalize_discord_card_style(card_style)
        self.minimize_data = bool(minimize_data)
        self.show_requester = bool(show_requester)
        self.show_storage = bool(show_storage)
        self.public_url = _safe_https_url(public_url)
        want_banners = banners_available() if banners_enabled is None else bool(banners_enabled and banners_available())
        self.banners_enabled = (self.card_style == "modern") and want_banners
        self._cards: dict[str, dict[str, Any]] = {}
        self._episodes_cache: dict[Any, Optional[list[dict[str, Any]]]] = {}
        self._verified_cache: dict[tuple[Any, Any], Optional[list[str]]] = {}

    def load(self, data: Any) -> None:
        if isinstance(data, dict):
            self._cards = {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}

    def export(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._cards.items()}

    def _episodes_of(self, series_id: Any) -> Optional[list[dict[str, Any]]]:
        if series_id not in self._episodes_cache:
            if not self.sonarr or not getattr(self.sonarr, "configured", False):
                self._episodes_cache[series_id] = None
            else:
                res = self.sonarr.episodes(int(series_id))
                self._episodes_cache[series_id] = res if isinstance(res, list) else None
        return self._episodes_cache[series_id]

    def _verified_eps(
        self,
        title: str,
        season: Any,
        tvdb_id: Any,
        *,
        sonarr_series: Optional[list[dict[str, Any]]] = None,
    ) -> Optional[list[str]]:
        if not self.jellyfin or not getattr(self.jellyfin, "configured", False):
            return None
        key = (tvdb_id or title, season)
        if key not in self._verified_cache:
            self._verified_cache[key] = self.inspector.verified_episodes(
                title,
                season,
                tvdb_id=tvdb_id,
                sonarr_series=sonarr_series,
            )
        return self._verified_cache[key]

    def _lookup_requester(self, title: str, *, tmdb_id: Any = None, tvdb_id: Any = None) -> dict[str, Any]:
        if not self.show_requester or not self.seerr or not getattr(self.seerr, "configured", False):
            return dict(_SEERR_EMPTY)
        if hasattr(self.seerr, "requester_and_status"):
            res = self.seerr.requester_and_status(title, tmdb_id=tmdb_id, tvdb_id=tvdb_id)
            if isinstance(res, dict):
                return res
        return dict(_SEERR_EMPTY)

    def _failover_note(self, m_type: str, obj_id: Any, now_dt: datetime.datetime) -> Optional[str]:
        if obj_id is None:
            return None
        hdr = (
            "**Automatischer Ersatz**  ·  Vorheriges Release verworfen"
            if self.lang == "de"
            else "**Automatic failover**  ·  Previous release discarded"
        )
        fallback_msg = "Defektes Release oder fehlgeschlagener Download" if self.lang == "de" else "Defective release or failed download"
        if m_type == "movie" and self.radarr and getattr(self.radarr, "configured", False):
            events = self.radarr.failed_history_movie(int(obj_id)) if hasattr(self.radarr, "failed_history_movie") else None
            for ev in events or []:
                if not isinstance(ev, dict):
                    continue
                ev_dt = parse_iso_date(str(ev.get("date") or ""))
                if ev_dt != FAR_FUTURE and (now_dt - ev_dt).total_seconds() <= FAILOVER_MAX_AGE_SEC:
                    raw_msg = str((ev.get("data") or {}).get("message") or "")
                    msg = fallback_msg if self.minimize_data else (sanitize_text(raw_msg)[:700] or fallback_msg)
                    return f"{hdr}\n`{msg}`"
        elif m_type == "tv" and self.sonarr and getattr(self.sonarr, "configured", False):
            hist = self.sonarr.history_series(int(obj_id), page_size=15) if hasattr(self.sonarr, "history_series") else None
            recs = hist.get("records") if isinstance(hist, dict) and isinstance(hist.get("records"), list) else []
            for rec in recs:
                if not isinstance(rec, dict):
                    continue
                if rec.get("eventType") in ("downloadFailed", 3):
                    ev_dt = parse_iso_date(str(rec.get("date") or ""))
                    if ev_dt != FAR_FUTURE and (now_dt - ev_dt).total_seconds() <= FAILOVER_MAX_AGE_SEC:
                        raw_msg = str((rec.get("data") or {}).get("message") or "")
                        msg = fallback_msg if self.minimize_data else (sanitize_text(raw_msg)[:700] or fallback_msg)
                        return f"{hdr}\n`{msg}`"
        return None

    def _resolve_artwork_bytes(self, obj: dict[str, Any]) -> tuple[Optional[bytes], Optional[bytes]]:
        p_raw = obj.get("poster_bytes")
        b_raw = obj.get("backdrop_bytes")
        p_out = bytes(p_raw) if isinstance(p_raw, (bytes, bytearray)) and p_raw else None
        b_out = bytes(b_raw) if isinstance(b_raw, (bytes, bytearray)) and b_raw else None
        if not self.minimize_data:
            if p_out is None and obj.get("poster_url"):
                p_out = fetch_safe_artwork_bytes(
                    str(obj["poster_url"]),
                    allowed_hosts=self.allowed_poster_hosts,
                    resolve_dns=self.resolve_poster_dns,
                    resolver_fn=self.poster_resolver_fn,
                )
            if b_out is None:
                b_url = obj.get("backdrop_url") or obj.get("banner_url")
                if b_url:
                    b_out = fetch_safe_artwork_bytes(
                        str(b_url),
                        allowed_hosts=self.allowed_poster_hosts,
                        resolve_dns=self.resolve_poster_dns,
                        resolver_fn=self.poster_resolver_fn,
                    )
        return p_out, b_out

    def _collect_groups(
        self,
        sonarr_queue: list[dict[str, Any]],
        radarr_queue: list[dict[str, Any]],
        sab: PipelineSabSnapshot,
        now_dt: datetime.datetime,
        now_epoch: float,
    ) -> dict[str, dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}

        for rec in sonarr_queue:
            if not isinstance(rec, dict) or _is_delayed_record(rec):
                continue
            sid = rec.get("seriesId")
            if not sid:
                continue
            series = rec.get("series") if isinstance(rec.get("series"), dict) else {}
            ep = rec.get("episode") if isinstance(rec.get("episode"), dict) else {}
            season = int(ep.get("seasonNumber", 1))
            key = f"series_{sid}_s{season}"
            if key not in groups:
                fanart_url = _extract_image_url(series.get("images"), "fanart")
                groups[key] = {
                    "m_type": "tv",
                    "id": sid,
                    "title": str(series.get("title") or ("Serie" if self.lang == "de" else "Series")),
                    "season": season,
                    "tvdb_id": series.get("tvdbId"),
                    "tmdb_id": series.get("tmdbId"),
                    "banner_url": fanart_url,
                    "backdrop_url": fanart_url,
                    "poster_url": _extract_image_url(series.get("images"), "poster"),
                    "poster_bytes": series.get("poster_bytes"),
                    "backdrop_bytes": series.get("backdrop_bytes"),
                    "queue_records": [],
                    "nzo_ids": set(),
                    "has_live_activity": True,
                }
            groups[key]["queue_records"].append(rec)
            if rec.get("downloadId"):
                groups[key]["nzo_ids"].add(str(rec["downloadId"]))

        # Dormant season cards or active SAB slots not yet mapped in Sonarr queue.
        if (sab.slots or any(c.get("m_type") == "tv" for c in self._cards.values())) and self.sonarr and getattr(self.sonarr, "configured", False):
            all_series = self.sonarr.library("/api/v3/series")
            if isinstance(all_series, list):
                for series in all_series:
                    if not isinstance(series, dict):
                        continue
                    sid = series.get("id")
                    title = str(series.get("title") or "")
                    for sz in series.get("seasons") or []:
                        if not isinstance(sz, dict):
                            continue
                        season = sz.get("seasonNumber")
                        if not sz.get("monitored") or season == 0 or season is None:
                            continue
                        key = f"series_{sid}_s{season}"
                        if key in groups:
                            continue
                        has_sab = any(
                            matches_title(title, str(s.get("filename") or ""))
                            and filename_mentions_season(str(s.get("filename") or ""), int(season))
                            for s in sab.slots
                        )
                        if not (key in self._cards or has_sab):
                            continue
                        if not has_sab:
                            prev = self._cards[key]
                            if max(0.0, now_epoch - float(prev.get("last_active", now_epoch))) > INACTIVE_CARD_EXPIRY_SEC:
                                continue
                        verified = self._verified_eps(title, int(season), series.get("tvdbId"), sonarr_series=all_series)
                        all_eps = self._episodes_of(sid)
                        if all_eps is None:
                            continue
                        _, aired = _season_episodes(all_eps, int(season), now_dt)
                        if verified is None:
                            continue
                        if aired and len(_aired_verified(aired, verified)) < len(aired):
                            fanart_url = _extract_image_url(series.get("images"), "fanart")
                            groups[key] = {
                                "m_type": "tv",
                                "id": sid,
                                "title": title,
                                "season": int(season),
                                "tvdb_id": series.get("tvdbId"),
                                "tmdb_id": series.get("tmdbId"),
                                "banner_url": fanart_url,
                                "backdrop_url": fanart_url,
                                "poster_url": _extract_image_url(series.get("images"), "poster"),
                                "poster_bytes": series.get("poster_bytes"),
                                "backdrop_bytes": series.get("backdrop_bytes"),
                                "queue_records": [],
                                "nzo_ids": set(),
                                "has_live_activity": has_sab,
                            }

        for rec in radarr_queue:
            if not isinstance(rec, dict) or _is_delayed_record(rec):
                continue
            mid = rec.get("movieId")
            if not mid:
                continue
            movie = rec.get("movie") if isinstance(rec.get("movie"), dict) else {}
            key = f"movie_{mid}"
            if key not in groups:
                fanart_url = _extract_image_url(movie.get("images"), "fanart")
                groups[key] = {
                    "m_type": "movie",
                    "id": mid,
                    "title": str(movie.get("title") or ("Film" if self.lang == "de" else "Movie")),
                    "year": movie.get("year"),
                    "tmdb_id": movie.get("tmdbId"),
                    "imdb_id": movie.get("imdbId"),
                    "banner_url": fanart_url,
                    "backdrop_url": fanart_url,
                    "poster_url": _extract_image_url(movie.get("images"), "poster"),
                    "poster_bytes": movie.get("poster_bytes"),
                    "backdrop_bytes": movie.get("backdrop_bytes"),
                    "queue_records": [],
                    "nzo_ids": set(),
                    "has_live_activity": True,
                }
            groups[key]["queue_records"].append(rec)
            if rec.get("downloadId"):
                groups[key]["nzo_ids"].add(str(rec["downloadId"]))

        return groups

    def _enrich_tv_groups(
        self,
        groups: dict[str, dict[str, Any]],
        now_dt: datetime.datetime,
        retry_state: Optional[dict[str, Any]],
    ) -> None:
        for group in groups.values():
            if group.get("m_type") != "tv":
                continue
            all_eps = self._episodes_of(group["id"]) or []
            season_eps, aired = _season_episodes(all_eps, group["season"], now_dt)
            raw_verified = self._verified_eps(group["title"], group["season"], group.get("tvdb_id"))
            verified = sorted(_aired_verified(aired, raw_verified or []))
            verified_nums = {int(tag[1:]) for tag in verified}
            unfinished = [int(e.get("episodeNumber") or 0) for e in aired if int(e.get("episodeNumber") or 0) not in verified_nums]
            target = min(unfinished) if unfinished else (int(aired[-1].get("episodeNumber") or 1) if aired else 1)
            group["search_resume"] = {
                int(ep.get("episodeNumber") or 0): _search_resume_ts(retry_state, ep.get("id"))
                for ep in aired
            }
            group.update(
                season_eps=season_eps,
                aired_eps=aired,
                verified_eps=verified,
                verified_nums=verified_nums,
                active_target_ep=target,
                jellyfin_unavailable=(raw_verified is None),
            )

    def sync(
        self,
        *,
        now_epoch: float,
        apply_actions: bool,
        mount_ok: bool = False,
        disk_info: Optional[dict[str, Any]] = None,
        retry_state: Optional[dict[str, Any]] = None,
        sab_queue: Any = _API_ERROR,
        sonarr_queue: Any = _API_ERROR,
        radarr_queue: Any = _API_ERROR,
    ) -> dict[str, Any]:
        """Run one pipeline reconciliation cycle (zero Discord writes unless apply_actions=True)."""
        self._episodes_cache.clear()
        self._verified_cache.clear()
        self.inspector.clear_cache()

        summary: dict[str, Any] = {
            "enabled": True,
            "mode": "pipeline",
            "ok": True,
            "dry_run": not apply_actions,
            "active_count": 0,
            "tracked_count": len(self._cards),
            "actions": [],
            "errors": [],
            "blocked": False,
        }
        if apply_actions:
            valid, reason = self.transport.is_valid()
            if not valid:
                summary.update({"ok": False, "blocked": True, "reason": f"invalid_webhook:{reason}"})
                return summary

        now_dt = datetime.datetime.fromtimestamp(now_epoch, tz=UTC)
        sab_raw = self.sab.queue() if (sab_queue is _API_ERROR and self.sab and getattr(self.sab, "configured", False)) else (
            None if sab_queue is _API_ERROR else sab_queue
        )
        sab = PipelineSabSnapshot.from_queue(sab_raw)

        if sonarr_queue is _API_ERROR:
            sq = self.sonarr.queue(include_details=True) if (self.sonarr and getattr(self.sonarr, "configured", False)) else []
        else:
            sq = sonarr_queue
        if radarr_queue is _API_ERROR:
            rq = self.radarr.queue(include_details=True) if (self.radarr and getattr(self.radarr, "configured", False)) else []
        else:
            rq = radarr_queue

        unavailable: set[str] = set()
        if sq is None:
            unavailable.add("tv")
        if rq is None:
            unavailable.add("movie")

        groups = self._collect_groups(sq or [], rq or [], sab, now_dt, now_epoch)
        if "tv" in unavailable:
            groups = {k: g for k, g in groups.items() if g["m_type"] != "tv"}
        if "movie" in unavailable:
            groups = {k: g for k, g in groups.items() if g["m_type"] != "movie"}

        self._enrich_tv_groups(groups, now_dt, retry_state)
        summary["active_count"] = len(groups)

        min_patch_interval = max(MIN_PATCH_INTERVAL_SEC, len(groups) * 2.0)
        progress_patches = 0
        creates_this_cycle = 0

        for group_key, group in sorted(
            groups.items(),
            key=lambda kv: float(self._cards.get(kv[0], {}).get("last_update", 0.0)),
        ):
            did_create, did_progress = self._upsert_card(
                group_key,
                group,
                sab,
                disk_info=disk_info,
                mount_ok=mount_ok,
                min_patch_interval=min_patch_interval,
                now_dt=now_dt,
                now_epoch=now_epoch,
                allow_create=creates_this_cycle < self.max_creates_per_cycle,
                allow_progress_patch=progress_patches < MAX_PROGRESS_PATCHES_PER_CYCLE,
                apply_actions=apply_actions,
                summary=summary,
            )
            if did_create:
                creates_this_cycle += 1
            if did_progress:
                progress_patches += 1

        self._finalize_inactive_cards(
            groups,
            disk_info=disk_info,
            mount_ok=mount_ok,
            now_dt=now_dt,
            now_epoch=now_epoch,
            unavailable=unavailable,
            apply_actions=apply_actions,
            summary=summary,
        )
        summary["tracked_count"] = len(self._cards)
        return summary

    def _upsert_card(
        self,
        group_key: str,
        group: dict[str, Any],
        sab: PipelineSabSnapshot,
        *,
        disk_info: Optional[dict[str, Any]],
        mount_ok: bool,
        min_patch_interval: float,
        now_dt: datetime.datetime,
        now_epoch: float,
        allow_create: bool,
        allow_progress_patch: bool,
        apply_actions: bool,
        summary: dict[str, Any],
    ) -> tuple[bool, bool]:
        m_type, title, obj_id = group["m_type"], str(group["title"]), group["id"]
        card = self._cards.get(group_key, {})
        msg_id = card.get("message_id")
        has_live = bool(group.get("has_live_activity", True))
        verified_count = len(group.get("verified_eps") or []) if m_type == "tv" else 0

        if not has_live and msg_id:
            last_dormant = card.get("last_dormant_check")
            if (
                last_dormant is not None
                and (now_epoch - float(last_dormant)) < DORMANT_CARD_CHECK_INTERVAL_SEC
                and verified_count == card.get("last_verified_count")
            ):
                summary["actions"].append({"key": group_key, "op": "dormant_skip"})
                return False, False
            card["last_dormant_check"] = now_epoch

        focus = current_record(group["queue_records"], sab)
        quality_tag = _extract_record_quality([focus] if focus else [], str(card.get("quality_tag") or ""))
        failover_note = self._failover_note(m_type, obj_id, now_dt)
        req_info = self._lookup_requester(title, tmdb_id=group.get("tmdb_id"), tvdb_id=group.get("tvdb_id"))

        raw_poster_b = bytes(group["poster_bytes"]) if isinstance(group.get("poster_bytes"), (bytes, bytearray)) and group.get("poster_bytes") else None
        raw_backdrop_b = bytes(group["backdrop_bytes"]) if isinstance(group.get("backdrop_bytes"), (bytes, bytearray)) and group.get("backdrop_bytes") else None
        eff_banner_title = (
            f"{title} · {'Staffel' if self.lang == 'de' else 'Season'} {group.get('season', 1)}"
            if m_type == "tv"
            else (f"{title} ({group['year']})" if group.get("year") else title)
        )
        eff_poster_url = "" if self.minimize_data else str(group.get("poster_url") or "")
        eff_backdrop_url = "" if self.minimize_data else str(group.get("backdrop_url") or group.get("banner_url") or "")
        meta_fp = (
            _banner_meta_fp(
                eff_banner_title,
                quality_tag,
                m_type,
                self.lang,
                eff_poster_url,
                eff_backdrop_url,
                raw_poster_b,
                raw_backdrop_b,
            )
            if self.banners_enabled
            else ""
        )
        # Decide keep_hero from static metadata BEFORE fetching any remote artwork bytes!
        can_keep_existing = bool(
            msg_id
            and self.banners_enabled
            and card.get("has_banner")
            and card.get("banner_fp")
            and card.get("banner_meta_fp") == meta_fp
        )
        poster_b: Optional[bytes] = raw_poster_b
        backdrop_b: Optional[bytes] = raw_backdrop_b
        if self.banners_enabled and can_keep_existing:
            b_fp = str(card["banner_fp"])
        elif self.banners_enabled:
            b_fp = banner_static_fingerprint(
                title=eff_banner_title,
                quality=quality_tag,
                media_type=m_type,
                lang=self.lang,
                poster_bytes=poster_b,
                backdrop_bytes=backdrop_b,
            )
        else:
            b_fp = ""

        if m_type == "tv":
            ep_files = (
                self.sonarr.episode_files(int(obj_id))
                if (self.show_storage and mount_ok and self.sonarr and getattr(self.sonarr, "configured", False))
                else []
            )
            rendered = render_pipeline_tv_card(
                group,
                sab,
                disk_info=disk_info,
                mount_ok=mount_ok,
                episode_files=ep_files,
                req_info=req_info,
                quality_tag=quality_tag,
                failover_note=failover_note,
                source=self.source,
                lang=self.lang,
                card_style=self.card_style,
                has_banner=self.banners_enabled,
                show_requester=self.show_requester,
                show_storage=self.show_storage,
                minimize_data=self.minimize_data,
                now_dt=now_dt,
                allowed_poster_hosts=self.allowed_poster_hosts,
                resolve_poster_dns=self.resolve_poster_dns,
                poster_resolver_fn=self.poster_resolver_fn,
            )
        else:
            mv = self.inspector.playable_movie(title, tmdb_id=group.get("tmdb_id"), imdb_id=group.get("imdb_id"))
            is_ready = isinstance(mv, dict)
            rendered = render_pipeline_movie_card(
                group,
                sab,
                is_ready=is_ready,
                disk_info=disk_info,
                mount_ok=mount_ok,
                req_info=req_info,
                quality_tag=quality_tag,
                failover_note=failover_note,
                source=self.source,
                lang=self.lang,
                card_style=self.card_style,
                has_banner=self.banners_enabled,
                show_requester=self.show_requester,
                show_storage=self.show_storage,
                minimize_data=self.minimize_data,
                allowed_poster_hosts=self.allowed_poster_hosts,
                resolve_poster_dns=self.resolve_poster_dns,
                poster_resolver_fn=self.poster_resolver_fn,
            )

        payload = rendered["payload"]
        current_pct = int(rendered["pct"])
        stage = str(rendered["stage"])
        display_header = str(rendered["display_header"])
        fp = _payload_fingerprint({**payload, "_bfp": b_fp}) if self.banners_enabled else _payload_fingerprint(payload)

        made_progress = (
            (m_type == "tv" and "last_verified_count" in card and verified_count > int(card.get("last_verified_count") or 0))
            or (bool(focus) and "last_pct" in card and current_pct > float(card.get("last_pct") or 0.0))
        )
        eff_last_active = now_epoch if (not msg_id or has_live or made_progress) else float(card.get("last_active", now_epoch))

        shared_fields: dict[str, Any] = {
            "m_type": m_type,
            "id": obj_id,
            "season": group.get("season"),
            "title": sanitize_text(title)[:120],
            "display_header": sanitize_text(display_header)[:140],
            "quality_tag": quality_tag,
            "poster_url": eff_poster_url,
            "banner_url": eff_backdrop_url,
            "backdrop_url": eff_backdrop_url,
            "tmdb_id": group.get("tmdb_id"),
            "tvdb_id": group.get("tvdb_id"),
            "imdb_id": group.get("imdb_id"),
            "last_active": eff_last_active,
        }
        if self.show_requester:
            shared_fields["req_info"] = req_info
        if m_type == "tv":
            shared_fields["last_verified_count"] = verified_count
        else:
            dl_id = str(focus.get("downloadId") or "").strip()
            prev_dl_id = str(card.get("last_download_id") or "").strip()
            if dl_id:
                shared_fields["last_download_id"] = dl_id
                if not msg_id or dl_id.lower() != prev_dl_id.lower():
                    shared_fields["download_started_at"] = now_epoch
                    if msg_id:
                        for k in ("indexing_started_at", "last_refresh_trigger", "refresh_attempts"):
                            card.pop(k, None)
                elif "download_started_at" in card:
                    shared_fields["download_started_at"] = card["download_started_at"]
            elif prev_dl_id:
                shared_fields["last_download_id"] = prev_dl_id
                if "download_started_at" in card:
                    shared_fields["download_started_at"] = card["download_started_at"]
            elif not msg_id:
                shared_fields["download_started_at"] = now_epoch

        if not msg_id:
            if not allow_create:
                summary["actions"].append({"key": group_key, "op": "deferred_burst_cap", "stage": stage})
                return False, False
            summary["actions"].append({"key": group_key, "op": "create", "stage": stage})
            if apply_actions:
                if self.banners_enabled:
                    poster_b, backdrop_b = self._resolve_artwork_bytes(group)
                    b_fp = banner_static_fingerprint(
                        title=eff_banner_title,
                        quality=quality_tag,
                        media_type=m_type,
                        lang=self.lang,
                        poster_bytes=poster_b,
                        backdrop_bytes=backdrop_b,
                    )
                    fp = _payload_fingerprint({**payload, "_bfp": b_fp})
                hero_png = (
                    render_media_banner(
                        title=display_header,
                        quality=quality_tag,
                        media_type=m_type,
                        lang=self.lang,
                        poster_bytes=poster_b,
                        backdrop_bytes=backdrop_b,
                    )
                    if self.banners_enabled
                    else None
                )
                send_payload = payload
                if self.banners_enabled and hero_png is None:
                    emb = {k: v for k, v in payload["embeds"][0].items() if k != "image"}
                    send_payload = {**payload, "embeds": [emb]}
                alt = static_banner_alt(display_header, quality_tag, media_type=m_type, lang=self.lang) if hero_png else ""
                new_id, status = self.transport.create_message(send_payload, image_bytes=hero_png, image_alt=alt)
                if new_id:
                    self._cards[group_key] = {
                        "message_id": str(new_id),
                        "fingerprint": fp,
                        "banner_fp": b_fp if hero_png else "",
                        "banner_meta_fp": meta_fp if hero_png else "",
                        "has_banner": bool(hero_png),
                        "last_update": now_epoch,
                        "last_pct": current_pct,
                        "last_stage": stage,
                        **shared_fields,
                    }
                else:
                    summary["errors"].append(f"create:{group_key}:{status}")
                    summary["ok"] = False
            return True, False

        # Existing message: preserve metadata, commit revision/signature ONLY after Discord accepts!
        card.update(shared_fields)
        elapsed = max(0.0, now_epoch - float(card.get("last_update", 0.0)))
        pct_delta = abs(current_pct - float(card.get("last_pct", -999)))
        stage_changed = stage != card.get("last_stage")
        keep_hero = can_keep_existing
        if not stage_changed and (not self.banners_enabled or keep_hero):
            if not allow_progress_patch:
                summary["actions"].append({"key": group_key, "op": "deferred_patch_cap", "stage": stage})
                return False, False
            if fp == card.get("fingerprint"):
                summary["actions"].append({"key": group_key, "op": "noop", "stage": stage})
                return False, False
            interval = max(min_patch_interval, SMALL_CHANGE_INTERVAL_SEC) if pct_delta < MIN_PCT_DELTA_FOR_PATCH else min_patch_interval
            if elapsed < interval:
                summary["actions"].append({"key": group_key, "op": "throttled", "stage": stage})
                return False, False

        summary["actions"].append({"key": group_key, "op": "edit", "stage": stage})
        if apply_actions:
            hero_png = None
            if self.banners_enabled and not keep_hero:
                poster_b, backdrop_b = self._resolve_artwork_bytes(group)
                b_fp = banner_static_fingerprint(
                    title=eff_banner_title,
                    quality=quality_tag,
                    media_type=m_type,
                    lang=self.lang,
                    poster_bytes=poster_b,
                    backdrop_bytes=backdrop_b,
                )
                fp = _payload_fingerprint({**payload, "_bfp": b_fp})
                if card.get("has_banner") and card.get("banner_fp") == b_fp:
                    keep_hero = True
                else:
                    hero_png = render_media_banner(
                        title=display_header,
                        quality=quality_tag,
                        media_type=m_type,
                        lang=self.lang,
                        poster_bytes=poster_b,
                        backdrop_bytes=backdrop_b,
                    )
            send_payload = payload
            if self.banners_enabled and not keep_hero and hero_png is None:
                emb = {k: v for k, v in payload["embeds"][0].items() if k != "image"}
                send_payload = {**payload, "embeds": [emb]}
            alt = static_banner_alt(display_header, quality_tag, media_type=m_type, lang=self.lang) if hero_png else ""
            ok, status = self.transport.edit_message(
                str(msg_id),
                send_payload,
                image_bytes=hero_png,
                image_alt=alt,
                keep_hero=keep_hero,
                clear_attachments=(not self.banners_enabled and bool(card.get("has_banner"))),
            )
            if ok:
                card.update(
                    {
                        "fingerprint": fp,
                        "banner_fp": b_fp if (hero_png or keep_hero) else "",
                        "banner_meta_fp": meta_fp if (hero_png or keep_hero) else "",
                        "has_banner": bool(hero_png or keep_hero),
                        "last_update": now_epoch,
                        "last_pct": current_pct,
                        "last_stage": stage,
                    }
                )
            elif status == "http_404":
                card.pop("message_id", None)
                summary["errors"].append(f"edit:{group_key}:http_404_cleared")
                summary["ok"] = False
            else:
                summary["errors"].append(f"edit:{group_key}:{status}")
                summary["ok"] = False
        return False, (not stage_changed)

    def _finalize_inactive_cards(
        self,
        groups: dict[str, dict[str, Any]],
        *,
        disk_info: Optional[dict[str, Any]],
        mount_ok: bool,
        now_dt: datetime.datetime,
        now_epoch: float,
        unavailable: set[str],
        apply_actions: bool,
        summary: dict[str, Any],
    ) -> None:
        for group_key in list(self._cards):
            if group_key in groups:
                continue
            card = self._cards[group_key]
            msg_id = str(card.get("message_id") or "")
            title = str(card.get("title") or "Media item")
            season = card.get("season", 1)
            m_type = str(card.get("m_type") or "tv")
            if m_type in unavailable:
                summary["actions"].append({"key": group_key, "op": "skip_api_unavailable"})
                continue

            verified: list[str] = []
            season_eps: list[dict[str, Any]] = []
            future_eps: list[dict[str, Any]] = []
            finished = False
            jf_movie: Any = None

            if m_type == "tv":
                raw_verified = self._verified_eps(title, season, card.get("tvdb_id"))
                if raw_verified is None:
                    summary["actions"].append({"key": group_key, "op": "skip_jellyfin_unavailable"})
                    continue
                all_eps = self._episodes_of(card.get("id"))
                if all_eps is None:
                    all_series = self.sonarr.library("/api/v3/series") if (self.sonarr and getattr(self.sonarr, "configured", False)) else None
                    if not isinstance(all_series, list):
                        continue
                    if card.get("id") in {s.get("id") for s in all_series if isinstance(s, dict)}:
                        continue
                    self._delete_orphan_card(group_key, msg_id, "series_deleted", apply_actions, summary)
                    continue
                season_eps, aired = _season_episodes(all_eps, season, now_dt)
                if not season_eps:
                    self._delete_orphan_card(group_key, msg_id, "season_unmonitored", apply_actions, summary)
                    continue
                if not aired:
                    self._delete_orphan_card(group_key, msg_id, "season_unaired", apply_actions, summary)
                    continue
                verified = sorted(_aired_verified(aired, raw_verified))
                finished = len(verified) == len(aired)
                future_eps = [e for e in season_eps if e not in aired]
            else:
                jf_movie = self.inspector.playable_movie(title, tmdb_id=card.get("tmdb_id"), imdb_id=card.get("imdb_id"))
                if jf_movie is _API_ERROR:
                    summary["actions"].append({"key": group_key, "op": "skip_jellyfin_unavailable"})
                    continue
                finished = isinstance(jf_movie, dict)
                if not finished:
                    all_movies = self.radarr.library("/api/v3/movie") if (self.radarr and getattr(self.radarr, "configured", False)) else None
                    if not isinstance(all_movies, list):
                        continue
                    movie_obj = next(
                        (
                            m
                            for m in all_movies
                            if isinstance(m, dict)
                            and (
                                (card.get("id") is not None and m.get("id") == card.get("id"))
                                or (bool(card.get("tmdb_id")) and m.get("tmdbId") == card.get("tmdb_id"))
                            )
                        ),
                        None,
                    )
                    if movie_obj is None:
                        self._delete_orphan_card(group_key, msg_id, "movie_deleted", apply_actions, summary)
                        continue
                    outcome, failed_ev = resolve_movie_inactive_outcome(card, movie_obj, self.radarr)
                    if outcome == "unclear":
                        summary["actions"].append({"key": group_key, "op": "skip_unclear_movie"})
                        continue
                    if outcome == "failed":
                        self._show_failed(
                            group_key,
                            card,
                            msg_id,
                            failed_ev or {},
                            disk_info=disk_info,
                            mount_ok=mount_ok,
                            apply_actions=apply_actions,
                            summary=summary,
                        )
                        continue

            if not finished:
                self._show_indexing(
                    group_key,
                    card,
                    msg_id,
                    disk_info=disk_info,
                    mount_ok=mount_ok,
                    now_epoch=now_epoch,
                    apply_actions=apply_actions,
                    summary=summary,
                )
                continue

            # Verified ready in Jellyfin!
            summary["actions"].append({"key": group_key, "op": "complete"})
            if not apply_actions:
                continue
            if msg_id:
                req_info = card.get("req_info") if self.show_requester else None
                if self.show_requester and not isinstance(req_info, dict):
                    req_info = self._lookup_requester(title, tmdb_id=card.get("tmdb_id"), tvdb_id=card.get("tvdb_id"))
                item_url = ""
                if self.public_url:
                    jf_id = (
                        self.inspector.find_series_id(title, card.get("tvdb_id"))
                        if m_type == "tv"
                        else (jf_movie.get("Id") if isinstance(jf_movie, dict) else None)
                    )
                    if jf_id and jf_id is not _API_ERROR:
                        item_url = f"{self.public_url}/web/#/details?id={urllib.parse.quote(str(jf_id), safe='')}"
                keep_hero = bool(self.banners_enabled and card.get("has_banner") and card.get("banner_fp"))
                hero_png = (
                    render_media_banner(
                        title=str(card.get("display_header") or title),
                        quality=str(card.get("quality_tag") or ""),
                        media_type=m_type,
                        lang=self.lang,
                    )
                    if (self.banners_enabled and not keep_hero)
                    else None
                )
                has_b = bool(hero_png or keep_hero)
                payload = _render_success_payload(
                    card,
                    verified_count=len(verified),
                    season_eps=season_eps,
                    future_eps=future_eps,
                    item_url=item_url,
                    req_info=req_info,
                    disk_info=disk_info,
                    mount_ok=mount_ok,
                    source=self.source,
                    lang=self.lang,
                    card_style=self.card_style,
                    has_banner=has_b,
                    show_requester=self.show_requester,
                    show_storage=self.show_storage,
                    minimize_data=self.minimize_data,
                    allowed_poster_hosts=self.allowed_poster_hosts,
                    resolve_poster_dns=self.resolve_poster_dns,
                    poster_resolver_fn=self.poster_resolver_fn,
                )
                alt = static_banner_alt(
                    str(card.get("display_header") or title),
                    str(card.get("quality_tag") or ""),
                    media_type=m_type,
                    lang=self.lang,
                ) if hero_png else ""
                ok, status = self.transport.edit_message(
                    msg_id,
                    payload,
                    image_bytes=hero_png,
                    image_alt=alt,
                    keep_hero=keep_hero,
                    clear_attachments=(not has_b and bool(card.get("has_banner"))),
                )
                if not ok and status != "http_404":
                    summary["errors"].append(f"complete:{group_key}:{status}")
                    summary["ok"] = False
                    continue
            self._cards.pop(group_key, None)

    def _delete_orphan_card(
        self,
        group_key: str,
        msg_id: str,
        reason: str,
        apply_actions: bool,
        summary: dict[str, Any],
    ) -> None:
        summary["actions"].append({"key": group_key, "op": "delete_orphan", "reason": reason})
        if not apply_actions:
            return
        if msg_id:
            ok, status = self.transport.delete_message(msg_id)
            if not ok:
                summary["errors"].append(f"delete_orphan:{group_key}:{status}")
                summary["ok"] = False
                return
        self._cards.pop(group_key, None)

    def _show_failed(
        self,
        group_key: str,
        card: dict[str, Any],
        msg_id: str,
        failed_ev: dict[str, Any],
        *,
        disk_info: Optional[dict[str, Any]],
        mount_ok: bool,
        apply_actions: bool,
        summary: dict[str, Any],
    ) -> None:
        summary["actions"].append({"key": group_key, "op": "failed"})
        if not apply_actions:
            return
        if msg_id:
            req_info = card.get("req_info") if self.show_requester else None
            keep_hero = bool(self.banners_enabled and card.get("has_banner") and card.get("banner_fp"))
            hero_png = (
                render_media_banner(
                    title=str(card.get("display_header") or card.get("title") or "Media item"),
                    quality=str(card.get("quality_tag") or ""),
                    media_type=str(card.get("m_type") or "movie"),
                    lang=self.lang,
                )
                if (self.banners_enabled and not keep_hero)
                else None
            )
            has_b = bool(hero_png or keep_hero)
            payload = _render_failed_payload(
                card,
                error_message=str((failed_ev.get("data") or {}).get("message") or ""),
                source_title=failed_ev.get("sourceTitle"),
                req_info=req_info,
                disk_info=disk_info,
                mount_ok=mount_ok,
                source=self.source,
                lang=self.lang,
                card_style=self.card_style,
                has_banner=has_b,
                show_requester=self.show_requester,
                show_storage=self.show_storage,
                minimize_data=self.minimize_data,
                allowed_poster_hosts=self.allowed_poster_hosts,
                resolve_poster_dns=self.resolve_poster_dns,
                poster_resolver_fn=self.poster_resolver_fn,
            )
            alt = static_banner_alt(
                str(card.get("display_header") or card.get("title") or "Media item"),
                str(card.get("quality_tag") or ""),
                media_type=str(card.get("m_type") or "movie"),
                lang=self.lang,
            ) if hero_png else ""
            ok, status = self.transport.edit_message(
                msg_id,
                payload,
                image_bytes=hero_png,
                image_alt=alt,
                keep_hero=keep_hero,
                clear_attachments=(not has_b and bool(card.get("has_banner"))),
            )
            if not ok and status != "http_404":
                summary["errors"].append(f"failed:{group_key}:{status}")
                summary["ok"] = False
                return
        self._cards.pop(group_key, None)

    def _show_indexing(
        self,
        group_key: str,
        card: dict[str, Any],
        msg_id: str,
        *,
        disk_info: Optional[dict[str, Any]],
        mount_ok: bool,
        now_epoch: float,
        apply_actions: bool,
        summary: dict[str, Any],
    ) -> None:
        last_active = float(card.get("last_active", now_epoch))
        if max(0.0, now_epoch - last_active) > INACTIVE_CARD_EXPIRY_SEC:
            summary["actions"].append({"key": group_key, "op": "expired"})
            if apply_actions:
                self._cards.pop(group_key, None)
            return

        indexing_since = float(card.setdefault("indexing_started_at", now_epoch))
        attempts = int(card.get("refresh_attempts", 0))
        if (
            apply_actions
            and mount_ok
            and self.jellyfin
            and getattr(self.jellyfin, "configured", False)
            and attempts < MAX_INDEXING_REFRESH_ATTEMPTS
            and (now_epoch - indexing_since) >= INDEXING_REFRESH_GRACE_SEC
            and (now_epoch - float(card.get("last_refresh_trigger", 0.0))) >= REFRESH_TRIGGER_INTERVAL_SEC
        ):
            jf_id = (
                self.inspector.find_series_id(card.get("title"), card.get("tvdb_id"))
                if card.get("m_type", "tv") == "tv"
                else None
            )
            eff_id = jf_id if (jf_id and jf_id is not _API_ERROR) else None
            self.jellyfin.trigger_refresh(item_id=eff_id, throttle_sec=REFRESH_TRIGGER_INTERVAL_SEC)
            card["last_refresh_trigger"] = now_epoch
            card["refresh_attempts"] = attempts + 1
            summary["actions"].append({"key": group_key, "op": "refresh_triggered", "attempt": attempts + 1})

        if msg_id and card.get("last_stage") != STAGE_INDEXING:
            summary["actions"].append({"key": group_key, "op": "indexing"})
            if not apply_actions:
                return
            req_info = card.get("req_info") if self.show_requester else None
            b_title = str(card.get("display_header") or card.get("title") or "Media item")
            b_quality = str(card.get("quality_tag") or "")
            b_type = str(card.get("m_type") or "tv")
            keep_hero = bool(self.banners_enabled and card.get("has_banner") and card.get("banner_fp"))
            hero_png = (
                render_media_banner(
                    title=b_title,
                    quality=b_quality,
                    media_type=b_type,
                    lang=self.lang,
                )
                if (self.banners_enabled and not keep_hero)
                else None
            )
            has_b = bool(hero_png or keep_hero)
            payload = _render_indexing_payload(
                card,
                req_info=req_info,
                disk_info=disk_info,
                mount_ok=mount_ok,
                source=self.source,
                lang=self.lang,
                card_style=self.card_style,
                has_banner=has_b,
                show_requester=self.show_requester,
                show_storage=self.show_storage,
                minimize_data=self.minimize_data,
                allowed_poster_hosts=self.allowed_poster_hosts,
                resolve_poster_dns=self.resolve_poster_dns,
                poster_resolver_fn=self.poster_resolver_fn,
            )
            alt = static_banner_alt(
                b_title,
                b_quality,
                media_type=b_type,
                lang=self.lang,
            ) if hero_png else ""
            ok, status = self.transport.edit_message(
                msg_id,
                payload,
                image_bytes=hero_png,
                image_alt=alt,
                keep_hero=keep_hero,
                clear_attachments=(not has_b and bool(card.get("has_banner"))),
            )
            if ok:
                if keep_hero:
                    b_fp = str(card.get("banner_fp") or "")
                    b_meta_fp = str(card.get("banner_meta_fp") or "")
                elif hero_png:
                    b_fp = banner_static_fingerprint(
                        title=b_title,
                        quality=b_quality,
                        media_type=b_type,
                        lang=self.lang,
                    )
                    b_meta_fp = _banner_meta_fp(b_title, b_quality, b_type, self.lang, "", "", None, None)
                else:
                    b_fp = ""
                    b_meta_fp = ""
                card.update(
                    {
                        "last_stage": STAGE_INDEXING,
                        "last_pct": 95,
                        "last_update": now_epoch,
                        "has_banner": has_b,
                        "banner_fp": b_fp,
                        "banner_meta_fp": b_meta_fp,
                    }
                )
            elif status == "http_404":
                card.pop("message_id", None)
            else:
                summary["errors"].append(f"indexing:{group_key}:{status}")
                summary["ok"] = False
