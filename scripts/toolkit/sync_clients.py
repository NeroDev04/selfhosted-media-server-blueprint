"""Optional stdlib API clients for media management services (secret-safe).

Every client fails closed (returning None on error/unconfigured state) and
sanitizes all URLs and exception messages so credentials are never echoed.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Optional
import urllib.parse

from .http_client import HttpClient


def summarize_library_realtime_monitoring(
    folders: Optional[list[dict[str, Any]]],
    *,
    relevant_types: tuple[str, ...] = ("movies", "tvshows"),
) -> dict[str, Any]:
    """Summarize Jellyfin EnableRealtimeMonitor status per library without exposing paths or tokens."""
    if folders is None:
        return {
            "status": "unavailable",
            "libraries": [],
            "disabled_count": 0,
            "unknown_count": 0,
            "missing_movie_library": None,
            "missing_tv_library": None,
        }
    relevant_set = {t.lower() for t in relevant_types}
    libraries: list[dict[str, Any]] = []
    has_movie = False
    has_tv = False
    disabled_count = 0
    unknown_count = 0
    for item in folders:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "").strip() or "(unnamed)"
        ctype = str(item.get("CollectionType") or "").strip().lower()
        opts = item.get("LibraryOptions")
        raw_mon = opts.get("EnableRealtimeMonitor") if isinstance(opts, dict) else None
        mon: Optional[bool] = raw_mon if isinstance(raw_mon, bool) else None
        is_rel = ctype in relevant_set
        if ctype == "movies":
            has_movie = True
        elif ctype == "tvshows":
            has_tv = True
        if is_rel:
            if mon is False:
                disabled_count += 1
            elif mon is None:
                unknown_count += 1
        libraries.append(
            {
                "name": name,
                "collection_type": ctype or "unknown",
                "enable_realtime_monitor": mon,
                "relevant": is_rel,
            }
        )
    missing_movie = not has_movie
    missing_tv = not has_tv
    if not has_movie and not has_tv:
        status = "missing"
    elif disabled_count > 0 or unknown_count > 0:
        status = "attention"
    else:
        status = "ok"
    return {
        "status": status,
        "libraries": libraries,
        "disabled_count": disabled_count,
        "unknown_count": unknown_count,
        "missing_movie_library": missing_movie,
        "missing_tv_library": missing_tv,
    }


class _BaseClient:
    def __init__(self, base_url: str, api_key: str, *, service: str, http: Optional[HttpClient] = None) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.api_key = api_key.strip()
        self.service = service
        self.http = http or HttpClient(user_agent="media-sync-blueprint/1.0")

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _get(
        self,
        path: str,
        *,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 6.0,
        max_retries: int = 1,
    ) -> Any:
        if not self.configured:
            return None
        status, payload, err = self.http.request(
            "GET",
            f"{self.base_url}{path}",
            headers=headers,
            timeout=timeout,
            service=self.service,
            max_retries=max_retries,
        )
        if err is not None or status is None or status >= 400:
            return None
        return payload


class JellyfinApiClient(_BaseClient):
    """Read-only Jellyfin client for health, sessions, users, and library checks."""

    def __init__(self, base_url: str, api_key: str, *, http: Optional[HttpClient] = None) -> None:
        super().__init__(base_url, api_key, service="jellyfin", http=http)
        self._refresh_lock = threading.Lock()
        self._last_refresh = 0.0
        self._last_item_refresh: dict[str, float] = {}

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f'MediaBrowser Token="{self.api_key}"',
            "X-Emby-Token": self.api_key,
        }

    def health(self, *, timeout: float = 5.0) -> bool:
        if not self.base_url:
            return False
        status, _, err = self.http.request(
            "GET", f"{self.base_url}/health", timeout=timeout, service=self.service, max_retries=0
        )
        return status == 200 and err is None

    def sessions(self, *, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        data = self._get("/Sessions", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def users(self, *, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        data = self._get("/Users", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def items(self, item_types: str = "Movie,Series", *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode(
            {
                "Recursive": "true",
                "IncludeItemTypes": item_types,
                "Fields": "Path,ProviderIds,MediaSources,MediaStreams,RunTimeTicks,DateCreated,LocationType",
            }
        )
        data = self._get(f"/Items?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            return data["Items"]
        return None

    def user_favorites(self, user_id: str, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode(
            {
                "Recursive": "true",
                "Filters": "IsFavorite",
                "IncludeItemTypes": "Movie,Series",
                "Fields": "ProviderIds",
            }
        )
        safe_uid = urllib.parse.quote(user_id, safe="")
        data = self._get(f"/Users/{safe_uid}/Items?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            return data["Items"]
        return None

    def user_all_favorites(self, user_id: str, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        """Fetch Movie, Series, Season, and Episode favorites with parent/path identity fields."""
        qs = urllib.parse.urlencode(
            {
                "Recursive": "true",
                "Filters": "IsFavorite",
                "IncludeItemTypes": "Movie,Series,Season,Episode",
                "Fields": "ProviderIds,SeriesId,SeriesName,Path,Type,ParentIndexNumber,IndexNumber",
            }
        )
        safe_uid = urllib.parse.quote(user_id, safe="")
        data = self._get(f"/Users/{safe_uid}/Items?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            return data["Items"]
        return None

    def items_by_ids(
        self,
        item_ids: list[str],
        *,
        fields: str = "ProviderIds,Path",
        timeout: float = 6.0,
    ) -> Optional[list[dict[str, Any]]]:
        """Fetch specific Jellyfin items by ID (used to resolve favorite Season/Episode parents)."""
        clean_ids = [str(i).strip() for i in item_ids if str(i).strip()]
        if not clean_ids:
            return []
        qs = urllib.parse.urlencode({"Ids": ",".join(clean_ids), "Fields": fields})
        data = self._get(f"/Items?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            return data["Items"]
        return None

    def user_episode_favorites(self, user_id: str, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode(
            {
                "Recursive": "true",
                "Filters": "IsFavorite",
                "IncludeItemTypes": "Episode",
                "Fields": "SeriesId,SeriesName,ProviderIds",
            }
        )
        safe_uid = urllib.parse.quote(user_id, safe="")
        data = self._get(f"/Users/{safe_uid}/Items?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            return data["Items"]
        return None

    def media_folders(self, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        data = self._get("/Library/MediaFolders", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            return data["Items"]
        return None

    def library_item_count(self, parent_id: str, *, item_types: str, timeout: float = 6.0) -> Optional[int]:
        """Return TotalRecordCount strictly scoped to one Jellyfin library (fail-closed)."""
        pid = str(parent_id or "").strip()
        if not pid:
            return None
        qs = urllib.parse.urlencode(
            {
                "ParentId": pid,
                "Recursive": "true",
                "IncludeItemTypes": item_types,
                "Limit": "1",
            }
        )
        data = self._get(f"/Items?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict):
            total = data.get("TotalRecordCount")
            if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
                return total
        return None

    def virtual_folders(self, *, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        """Return configured Jellyfin libraries via GET /Library/VirtualFolders (fail-closed)."""
        data = self._get("/Library/VirtualFolders", headers=self._headers(), timeout=timeout)
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        return None

    def update_library_options(
        self,
        item_id: str,
        library_options: dict[str, Any],
        *,
        timeout: float = 8.0,
    ) -> bool:
        """Update an existing library's LibraryOptions via POST /Library/VirtualFolders/LibraryOptions."""
        clean_id = str(item_id or "").strip()
        if not self.configured or not clean_id or not isinstance(library_options, dict):
            return False
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/Library/VirtualFolders/LibraryOptions",
            headers={**self._headers(), "Content-Type": "application/json"},
            data={"Id": clean_id, "LibraryOptions": library_options},
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def system_info(self, *, timeout: float = 6.0) -> Optional[dict[str, Any]]:
        data = self._get("/System/Info", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, dict) else None

    def user(self, user_id: str, *, timeout: float = 6.0) -> Optional[dict[str, Any]]:
        if not self.configured or not user_id.strip():
            return None
        safe_uid = urllib.parse.quote(user_id, safe="")
        data = self._get(f"/Users/{safe_uid}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, dict) else None

    def update_user_policy(self, user_id: str, policy: dict[str, Any], *, timeout: float = 8.0) -> bool:
        if not self.configured or not user_id.strip():
            return False
        safe_uid = urllib.parse.quote(user_id, safe="")
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/Users/{safe_uid}/Policy",
            headers={**self._headers(), "Content-Type": "application/json"},
            data=policy,
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def branding_configuration(self, *, timeout: float = 6.0) -> Optional[dict[str, Any]]:
        data = self._get("/Branding/Configuration", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, dict) else None

    def update_branding_configuration(self, branding: dict[str, Any], *, timeout: float = 8.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/System/Configuration/Branding",
            headers={**self._headers(), "Content-Type": "application/json"},
            data=branding,
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def system_configuration(self, *, timeout: float = 6.0) -> Optional[dict[str, Any]]:
        data = self._get("/System/Configuration", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, dict) else None

    def update_system_configuration(self, cfg: dict[str, Any], *, timeout: float = 8.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/System/Configuration",
            headers={**self._headers(), "Content-Type": "application/json"},
            data=cfg,
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def delete_item(self, item_id: str, *, timeout: float = 8.0) -> bool:
        if not self.configured or not item_id.strip():
            return False
        safe_id = urllib.parse.quote(item_id, safe="")
        status, _, err = self.http.request(
            "DELETE",
            f"{self.base_url}/Items/{safe_id}",
            headers=self._headers(),
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def trigger_refresh(
        self,
        item_id: Optional[str | int] = None,
        *,
        throttle_sec: float = 0.0,
        timeout: float = 8.0,
    ) -> bool:
        """Trigger full library refresh or targeted item refresh (optionally throttled)."""
        if not self.configured:
            return False
        now = time.monotonic()
        if item_id is not None and str(item_id).strip():
            safe_id = urllib.parse.quote(str(item_id).strip(), safe="")
            prune_after = max(float(throttle_sec), 300.0)
            with self._refresh_lock:
                for stale_id, ts in list(self._last_item_refresh.items()):
                    if (now - ts) >= prune_after:
                        self._last_item_refresh.pop(stale_id, None)
                if throttle_sec > 0:
                    last = self._last_item_refresh.get(safe_id, 0.0)
                    if last > 0.0 and (now - last) < throttle_sec:
                        return False
                self._last_item_refresh[safe_id] = now
            qs = urllib.parse.urlencode(
                {
                    "Recursive": "true",
                    "ImageRefreshMode": "Default",
                    "MetadataRefreshMode": "Default",
                }
            )
            status, _, err = self.http.request(
                "POST",
                f"{self.base_url}/Items/{safe_id}/Refresh?{qs}",
                headers=self._headers(),
                timeout=timeout,
                service=self.service,
                max_retries=0,
            )
            return err is None and status is not None and 200 <= status < 300
        if throttle_sec > 0:
            with self._refresh_lock:
                if self._last_refresh > 0.0 and (now - self._last_refresh) < throttle_sec:
                    return False
                self._last_refresh = now
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/Library/Refresh",
            headers=self._headers(),
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def search_items(
        self,
        item_type: str,
        search_term: str = "",
        *,
        timeout: float = 6.0,
    ) -> Optional[list[dict[str, Any]]]:
        """Search Jellyfin items with stream metadata (fail-closed: None on API error)."""
        fields = (
            "LocationType,ProviderIds,Name,OriginalTitle,Path"
            if item_type == "Series"
            else "LocationType,MediaSources,MediaStreams,RunTimeTicks,ProviderIds,Name,OriginalTitle,Path"
        )
        params: dict[str, str] = {
            "Recursive": "true",
            "IncludeItemTypes": item_type,
            "Fields": fields,
        }
        if search_term.strip():
            params["SearchTerm"] = search_term.strip()
        qs = urllib.parse.urlencode(params)
        data = self._get(f"/Items?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            return data["Items"]
        return None

    def episodes_of_series(
        self,
        series_id: str | int,
        *,
        timeout: float = 8.0,
    ) -> Optional[list[dict[str, Any]]]:
        """List all episode metadata records under a Jellyfin series ID (fail-closed: None)."""
        if not self.configured or not str(series_id).strip():
            return None
        qs = urllib.parse.urlencode(
            {
                "ParentId": str(series_id).strip(),
                "IncludeItemTypes": "Episode",
                "Recursive": "true",
                "Fields": "IndexNumber,ParentIndexNumber,MediaSources,MediaStreams,RunTimeTicks,LocationType,Path",
            }
        )
        data = self._get(f"/Items?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            return data["Items"]
        return None

    def scheduled_tasks(self, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        """Read Jellyfin scheduled tasks (used by opt-in scan guard)."""
        data = self._get("/ScheduledTasks", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def update_task_triggers(
        self,
        task_id: str,
        triggers: list[dict[str, Any]],
        *,
        timeout: float = 8.0,
    ) -> bool:
        """Replace triggers for one specific Jellyfin scheduled task (never stops services/streams)."""
        if not self.configured or not task_id or not isinstance(triggers, list):
            return False
        safe_id = urllib.parse.quote(str(task_id).strip(), safe="")
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/ScheduledTasks/{safe_id}/Triggers",
            headers=self._headers(),
            data=triggers,
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def user_watch_items(self, user_id: str, *, timeout: float = 10.0) -> Optional[list[dict[str, Any]]]:
        """Fetch user Movie/Series/Season/Episode watch & favorite states (read-only)."""
        safe_id = urllib.parse.quote(user_id, safe="")
        qs = urllib.parse.urlencode(
            {
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Series,Season,Episode",
                "Fields": "ProviderIds,SeriesId,SeasonId,Path,Type,UserData,SeriesName,ParentIndexNumber,IndexNumber",
            }
        )
        data = self._get(f"/Users/{safe_id}/Items?{qs}", headers=self._headers(), timeout=timeout)
        items = data.get("Items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else None


def _strict_positive_tag_id(raw: Any) -> Optional[int]:
    """Return a strict positive JSON integer tag ID, rejecting bool, float, NaN/Inf, strings, zero, and negatives."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if raw > 0 else None


class ArrApiClient(_BaseClient):
    """Generic v3 API client compatible with Sonarr and Radarr."""

    def __init__(self, base_url: str, api_key: str, *, service: str, http: Optional[HttpClient] = None) -> None:
        super().__init__(base_url, api_key, service=service, http=http)

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key}

    def queue(
        self,
        *,
        page_size: int = 100,
        include_details: bool = False,
        timeout: float = 6.0,
    ) -> Optional[list[dict[str, Any]]]:
        params: dict[str, str] = {
            "pageSize": str(page_size),
            "includeUnknownSeriesItems": "true",
            "includeUnknownMovieItems": "true",
        }
        if include_details:
            if self.service == "sonarr":
                params["includeSeries"] = "true"
                params["includeEpisode"] = "true"
            elif self.service == "radarr":
                params["includeMovie"] = "true"
        qs = urllib.parse.urlencode(params)
        data = self._get(f"/api/v3/queue?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            return data["records"]
        return None

    def tags(self, *, timeout: float = 6.0) -> Optional[dict[int, str]]:
        data = self._get("/api/v3/tag", headers=self._headers(), timeout=timeout)
        if not isinstance(data, list):
            return None
        parsed: dict[int, str] = {}
        seen_labels: dict[str, int] = {}
        for entry in data:
            if not isinstance(entry, dict) or "id" not in entry:
                return None
            tid = _strict_positive_tag_id(entry["id"])
            if tid is None or tid in parsed:
                return None
            raw_label = entry.get("label", "")
            if not isinstance(raw_label, str):
                return None
            norm_label = raw_label.strip().lower()
            if norm_label:
                if norm_label in seen_labels and seen_labels[norm_label] != tid:
                    return None
                seen_labels[norm_label] = tid
            parsed[tid] = raw_label
        return parsed

    def library(self, endpoint: str, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        data = self._get(endpoint, headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def health(self, *, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        data = self._get("/api/v3/health", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def delete_item(self, endpoint: str, *, timeout: float = 10.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "DELETE",
            f"{self.base_url}{endpoint}",
            headers=self._headers(),
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def post_command(self, payload: dict[str, Any], *, timeout: float = 10.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/api/v3/command",
            headers={**self._headers(), "Content-Type": "application/json"},
            data=payload,
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def ensure_tag(self, label: str, *, timeout: float = 8.0) -> Optional[int]:
        if not self.configured or not label.strip():
            return None
        existing = self.tags(timeout=timeout)
        if existing is None:
            return None
        target = label.strip().lower()
        matches = [tid for tid, tlabel in existing.items() if tlabel.strip().lower() == target]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return None
        status, payload, err = self.http.request(
            "POST",
            f"{self.base_url}/api/v3/tag",
            headers={**self._headers(), "Content-Type": "application/json"},
            data={"label": target},
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        if err is None and status is not None and 200 <= status < 300 and isinstance(payload, dict) and "id" in payload:
            tid = _strict_positive_tag_id(payload["id"])
            if tid is None:
                return None
            if "label" in payload:
                raw_label = payload["label"]
                if not isinstance(raw_label, str) or raw_label.strip().lower() != target:
                    return None
            return tid
        return None

    def update_item(self, endpoint: str, item: dict[str, Any], *, timeout: float = 10.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "PUT",
            f"{self.base_url}{endpoint}",
            headers={**self._headers(), "Content-Type": "application/json"},
            data=item,
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def remove_queue_item(
        self,
        queue_id: int | str,
        *,
        remove_from_client: bool = True,
        blocklist: bool = True,
        skip_redownload: bool = False,
        timeout: float = 8.0,
    ) -> bool:
        if not self.configured:
            return False
        qs = urllib.parse.urlencode(
            {
                "removeFromClient": "true" if remove_from_client else "false",
                "blocklist": "true" if blocklist else "false",
                "skipRedownload": "true" if skip_redownload else "false",
            }
        )
        safe_id = urllib.parse.quote(str(queue_id), safe="")
        status, _, err = self.http.request(
            "DELETE",
            f"{self.base_url}/api/v3/queue/{safe_id}?{qs}",
            headers=self._headers(),
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def episode(self, episode_id: int | str, *, timeout: float = 6.0) -> Optional[dict[str, Any]]:
        data = self._get(f"/api/v3/episode/{int(episode_id)}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, dict) else None

    def movie(self, movie_id: int | str, *, timeout: float = 6.0) -> Optional[dict[str, Any]]:
        data = self._get(f"/api/v3/movie/{int(movie_id)}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, dict) else None

    def manual_import_candidates(self, folder: str, *, timeout: float = 10.0) -> Optional[list[dict[str, Any]]]:
        if not self.configured or not folder.strip():
            return None
        qs = urllib.parse.urlencode({"folder": folder, "filterExistingFiles": "true"})
        data = self._get(f"/api/v3/manualimport?{qs}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def episodes(self, series_id: int, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode({"seriesId": str(int(series_id))})
        data = self._get(f"/api/v3/episode?{qs}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def episode_files(self, series_id: int, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode({"seriesId": str(int(series_id))})
        data = self._get(f"/api/v3/episodefile?{qs}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def quality_profiles(self, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        data = self._get("/api/v3/qualityprofile", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def delete_episode_file(self, episode_file_id: int, *, timeout: float = 8.0) -> bool:
        return self.delete_item(f"/api/v3/episodefile/{int(episode_file_id)}", timeout=timeout)

    def delete_movie(
        self, movie_id: int, *, delete_files: bool = True, add_exclusion: bool = False, timeout: float = 10.0
    ) -> bool:
        qs = urllib.parse.urlencode(
            {"deleteFiles": str(bool(delete_files)).lower(), "addImportExclusion": str(bool(add_exclusion)).lower()}
        )
        return self.delete_item(f"/api/v3/movie/{int(movie_id)}?{qs}", timeout=timeout)

    def delete_series(
        self, series_id: int, *, delete_files: bool = True, add_exclusion: bool = False, timeout: float = 10.0
    ) -> bool:
        qs = urllib.parse.urlencode(
            {"deleteFiles": str(bool(delete_files)).lower(), "addImportListExclusion": str(bool(add_exclusion)).lower()}
        )
        return self.delete_item(f"/api/v3/series/{int(series_id)}?{qs}", timeout=timeout)

    def movie_history(self, movie_id: int, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode({"movieId": str(int(movie_id))})
        data = self._get(f"/api/v3/history/movie?{qs}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def failed_history_movie(self, movie_id: int, *, timeout: float = 8.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode({"movieId": str(int(movie_id)), "eventType": "downloadFailed"})
        data = self._get(f"/api/v3/history/movie?{qs}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, list) else None

    def history_series(self, series_id: int, *, page_size: int = 15, timeout: float = 8.0) -> Optional[dict[str, Any]]:
        qs = urllib.parse.urlencode({"seriesId": str(int(series_id)), "pageSize": str(int(page_size))})
        data = self._get(f"/api/v3/history?{qs}", headers=self._headers(), timeout=timeout)
        return data if isinstance(data, dict) else None

    def series_import_history(self, series_id: int, *, timeout: float = 10.0) -> Optional[list[dict[str, Any]]]:
        qs_imp = urllib.parse.urlencode({"seriesId": str(int(series_id)), "eventType": "downloadFolderImported"})
        qs_del = urllib.parse.urlencode({"seriesId": str(int(series_id)), "eventType": "episodeFileDeleted"})
        imp = self._get(f"/api/v3/history/series?{qs_imp}", headers=self._headers(), timeout=timeout)
        dl = self._get(f"/api/v3/history/series?{qs_del}", headers=self._headers(), timeout=timeout)
        if not isinstance(imp, list) or not isinstance(dl, list):
            return None
        return [*imp, *dl]

    def unmonitor_season(self, series_id: int, season_number: int, *, timeout: float = 8.0) -> bool:
        """Set a season and all of its episodes to monitored=False with readback verification (fail-closed)."""
        if isinstance(season_number, bool) or not isinstance(season_number, int) or season_number < 0:
            return False
        snum = season_number

        def _is_target_season(val: Any) -> bool:
            return isinstance(val, int) and not isinstance(val, bool) and val == snum

        eps = self.episodes(int(series_id), timeout=timeout)
        if not isinstance(eps, list):
            return False
        ep_ids = [
            e["id"]
            for e in eps
            if isinstance(e, dict)
            and _is_target_season(e.get("seasonNumber"))
            and e.get("id") is not None
            and not isinstance(e.get("id"), bool)
        ]
        if ep_ids and not self.update_item(
            "/api/v3/episode/monitor",
            {"episodeIds": ep_ids, "monitored": False},
            timeout=timeout,
        ):
            return False

        cur = self._get(f"/api/v3/series/{int(series_id)}", headers=self._headers(), timeout=timeout)
        if not isinstance(cur, dict):
            return False
        seasons = cur.get("seasons")
        if not isinstance(seasons, list):
            return False
        found_season = False
        changed = False
        updated_seasons = []
        for sn in seasons:
            if isinstance(sn, dict) and _is_target_season(sn.get("seasonNumber")):
                found_season = True
                if sn.get("monitored", False):
                    updated_seasons.append({**sn, "monitored": False})
                    changed = True
                else:
                    updated_seasons.append(sn)
            else:
                updated_seasons.append(sn)
        if not found_season and not ep_ids:
            return False
        if changed and not self.update_item(
            f"/api/v3/series/{int(series_id)}",
            {**cur, "seasons": updated_seasons},
            timeout=timeout,
        ):
            return False

        # Readback verification: confirm both season and all target episodes are unmonitored.
        eps_after = self.episodes(int(series_id), timeout=timeout)
        cur_after = self._get(f"/api/v3/series/{int(series_id)}", headers=self._headers(), timeout=timeout)
        if not isinstance(eps_after, list) or not isinstance(cur_after, dict) or not isinstance(cur_after.get("seasons"), list):
            return False
        if any(
            isinstance(e, dict) and _is_target_season(e.get("seasonNumber")) and bool(e.get("monitored", False))
            for e in eps_after
        ):
            return False
        if any(
            isinstance(sn, dict) and _is_target_season(sn.get("seasonNumber")) and bool(sn.get("monitored", False))
            for sn in cur_after["seasons"]
        ):
            return False
        return True


class DownloaderClient(_BaseClient):
    """SABnzbd-compatible API client for authorized Usenet queue monitoring."""

    def __init__(self, base_url: str, api_key: str, *, http: Optional[HttpClient] = None) -> None:
        super().__init__(base_url, api_key, service="sabnzbd", http=http)

    def _api(self, params: dict[str, str], *, timeout: float = 6.0) -> Any:
        if not self.configured:
            return None
        qs = urllib.parse.urlencode({**params, "output": "json", "apikey": self.api_key})
        return self._get(f"/api?{qs}", timeout=timeout, max_retries=1)

    def queue(self, *, timeout: float = 6.0) -> Optional[dict[str, Any]]:
        data = self._api({"mode": "queue"}, timeout=timeout)
        q = data.get("queue") if isinstance(data, dict) else None
        return q if isinstance(q, dict) else None

    def history(self, *, limit: int = 20, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        data = self._api({"mode": "history", "limit": str(limit)}, timeout=timeout)
        h = (data.get("history") or {}).get("slots") if isinstance(data, dict) else None
        return h if isinstance(h, list) else None

    def get_misc_config(self, *, timeout: float = 6.0) -> Optional[dict[str, Any]]:
        data = self._api({"mode": "get_config", "section": "misc"}, timeout=timeout)
        cfg = (data.get("config") or {}).get("misc") if isinstance(data, dict) else None
        return cfg if isinstance(cfg, dict) else None

    def set_speedlimit(self, value: str | int, *, timeout: float = 6.0) -> bool:
        if isinstance(value, bool):
            val = "0"
        elif isinstance(value, int):
            val = "0" if value <= 0 else str(value)
        else:
            raw = str(value or "").strip().upper()
            if not raw or raw in ("0", "0B", "0K", "0M", "UNLIMITED", "NONE"):
                val = "0"
            elif re.fullmatch(r"\d+(?:\.\d+)?[KMGT]?", raw):
                val = raw
            else:
                raise ValueError(f"Invalid SABnzbd speedlimit: {value!r}")
        data = self._api({"mode": "config", "name": "speedlimit", "value": val}, timeout=timeout)
        return isinstance(data, dict) and bool(data.get("status", False))

    def pause(self, *, timeout: float = 6.0) -> bool:
        data = self._api({"mode": "pause"}, timeout=timeout)
        return isinstance(data, dict) and bool(data.get("status", False))

    def resume(self, *, timeout: float = 6.0) -> bool:
        data = self._api({"mode": "resume"}, timeout=timeout)
        return isinstance(data, dict) and bool(data.get("status", False))

    @staticmethod
    def is_throttled(queue: Optional[dict[str, Any]]) -> bool:
        if not isinstance(queue, dict):
            return False
        raw_abs = str(queue.get("speedlimit_abs") or "").strip()
        if raw_abs:
            try:
                return float(raw_abs) > 0.0
            except ValueError:
                pass
        raw_pct = str(queue.get("speedlimit") or "").strip().rstrip("%")
        if raw_pct:
            try:
                val = int(float(raw_pct))
                return 0 < val < 100
            except ValueError:
                pass
        return False

    def set_misc_config(self, keyword: str, value: str, *, timeout: float = 6.0) -> bool:
        if not keyword.strip():
            return False
        data = self._api(
            {"mode": "set_config", "section": "misc", "keyword": keyword, "value": value},
            timeout=timeout,
        )
        if not isinstance(data, dict) or data.get("status") is False or data.get("error"):
            return False
        if data.get("status") is True:
            return True
        # SABnzbd 5.x returns {"config": {"misc": {<keyword>: <value>}}} instead of {"status": true}.
        cfg = data.get("config")
        return isinstance(cfg, dict) and isinstance(cfg.get("misc"), dict) and keyword in cfg["misc"]

    def queue_priority(self, nzo_id: str, priority: int, *, timeout: float = 6.0) -> bool:
        if not nzo_id.strip():
            return False
        data = self._api(
            {"mode": "queue", "name": "priority", "value": nzo_id, "value2": str(int(priority))},
            timeout=timeout,
        )
        return isinstance(data, dict) and bool(data.get("status", False))

    def resume_slot(self, nzo_id: str, *, timeout: float = 6.0) -> bool:
        if not nzo_id.strip():
            return False
        data = self._api(
            {"mode": "queue", "name": "resume", "value": nzo_id},
            timeout=timeout,
        )
        return isinstance(data, dict) and bool(data.get("status", False))

    def switch_slot(self, nzo_id: str, position: int, *, timeout: float = 6.0) -> bool:
        if not nzo_id.strip():
            return False
        data = self._api(
            {"mode": "switch", "value": nzo_id, "value2": str(max(0, int(position)))},
            timeout=timeout,
        )
        return isinstance(data, dict) and data.get("status") is not False and not data.get("error")

    @staticmethod
    def status_map(slots: list[dict[str, Any]]) -> dict[str, str]:
        return {
            str(s["nzo_id"]): str(s.get("status") or "").strip().lower()
            for s in slots
            if isinstance(s, dict) and s.get("nzo_id")
        }

    @staticmethod
    def is_processing_status(status: str) -> bool:
        low = str(status or "").lower()
        return any(tok in low for tok in ("extract", "unpack", "verify", "verif", "repair"))

    def delete_queue_item(self, nzo_id: str, *, del_files: bool = False, timeout: float = 6.0) -> bool:
        if not nzo_id.strip():
            return False
        data = self._api(
            {"mode": "queue", "name": "delete", "value": nzo_id, "del_files": "1" if del_files else "0"},
            timeout=timeout,
        )
        return isinstance(data, dict) and bool(data.get("status", False))


class RequestClient(_BaseClient):
    """Read-only client compatible with Seerr/Jellyseerr API v1."""

    REQUEST_CACHE_TTL = 15.0

    def __init__(self, base_url: str, api_key: str, *, http: Optional[HttpClient] = None) -> None:
        super().__init__(base_url, api_key, service="seerr", http=http)
        self._requests_cache_lock = threading.Lock()
        self._requests_cache: dict[str, Any] = {"timestamp": 0.0, "results": []}

    def status(self, *, timeout: float = 5.0) -> Optional[dict[str, Any]]:
        if not self.base_url:
            return None
        status, payload, err = self.http.request(
            "GET", f"{self.base_url}/api/v1/status", timeout=timeout, service=self.service, max_retries=0
        )
        return payload if (status == 200 and err is None and isinstance(payload, dict)) else None

    def requests(self, *, take: int = 50, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode({"take": str(take), "sort": "added"})
        data = self._get(f"/api/v1/request?{qs}", headers={"X-Api-Key": self.api_key}, timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        return None

    def failed_requests(self, *, take: int = 20, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode({"take": str(max(1, int(take))), "filter": "failed"})
        data = self._get(f"/api/v1/request?{qs}", headers={"X-Api-Key": self.api_key}, timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        return None

    def all_requests_cached(
        self,
        *,
        ttl: float = REQUEST_CACHE_TTL,
        page_size: int = 50,
        max_pages: int = 10,
        timeout: float = 6.0,
    ) -> Optional[list[dict[str, Any]]]:
        """Paginate Seerr requests (capped) with short cache; returns None on API error."""
        if not self.configured:
            return None
        now = time.monotonic()
        with self._requests_cache_lock:
            ts = float(self._requests_cache.get("timestamp") or 0.0)
            if ttl > 0.0 and ts > 0.0 and (now - ts) <= ttl:
                return list(self._requests_cache["results"])
        collected: list[dict[str, Any]] = []
        skip = 0
        eff_take = max(1, min(int(page_size), 100))
        eff_max_pages = max(1, int(max_pages))
        total = 0
        completed = False
        for _page in range(eff_max_pages):
            qs = urllib.parse.urlencode({"take": str(eff_take), "skip": str(skip), "filter": "all"})
            data = self._get(f"/api/v1/request?{qs}", headers={"X-Api-Key": self.api_key}, timeout=timeout)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                return None
            if not all(isinstance(r, dict) for r in data["results"]):
                return None
            batch = list(data["results"])
            collected.extend(batch)
            raw_total = (data.get("pageInfo") or {}).get("results") if isinstance(data.get("pageInfo"), dict) else None
            if raw_total is not None:
                if isinstance(raw_total, bool):
                    return None
                try:
                    parsed_total = int(raw_total)
                except (TypeError, ValueError):
                    return None
                if parsed_total < 0:
                    return None
                total = max(total, parsed_total)
            if not batch or len(batch) < eff_take or (total > 0 and len(collected) >= total):
                completed = True
                break
            skip += len(batch)
        if not completed:
            return None
        with self._requests_cache_lock:
            self._requests_cache = {"timestamp": time.monotonic(), "results": list(collected)}
        return list(collected)

    def invalidate_requests_cache(self) -> None:
        with self._requests_cache_lock:
            self._requests_cache["timestamp"] = 0.0

    def requester_and_status(
        self,
        title: Optional[str] = None,
        *,
        tmdb_id: Any = None,
        tvdb_id: Any = None,
    ) -> dict[str, Any]:
        """Look up real requester name and approval/media status without inventing defaults."""
        empty: dict[str, Any] = {"name": None, "status": None, "media_status": None, "approved": None}
        if not self.configured:
            return empty
        results = self.all_requests_cached()
        if not results:
            return empty

        def _extract(req: dict[str, Any]) -> dict[str, Any]:
            by = req.get("requestedBy") if isinstance(req.get("requestedBy"), dict) else {}
            raw_name = by.get("displayName") or by.get("username")
            name = str(raw_name).strip() if raw_name and str(raw_name).strip() else None
            raw_status = req.get("status")
            status_int = int(raw_status) if isinstance(raw_status, (int, float)) and not isinstance(raw_status, bool) else None
            media = req.get("media") if isinstance(req.get("media"), dict) else {}
            raw_mstat = media.get("status")
            mstat_int = int(raw_mstat) if isinstance(raw_mstat, (int, float)) and not isinstance(raw_mstat, bool) else None
            approved: Optional[bool]
            if status_int in (2, 5):
                approved = True
            elif status_int in (1, 3, 4):
                approved = False
            else:
                approved = None
            return {"name": name, "status": status_int, "media_status": mstat_int, "approved": approved}

        for req in results:
            media = req.get("media") if isinstance(req.get("media"), dict) else {}
            if tmdb_id and media.get("tmdbId") and str(media.get("tmdbId")) == str(tmdb_id):
                return _extract(req)
            if tvdb_id and media.get("tvdbId") and str(media.get("tvdbId")) == str(tvdb_id):
                return _extract(req)

        if title and str(title).strip():
            qs = urllib.parse.urlencode({"query": str(title).strip()})
            found = self._get(f"/api/v1/search?{qs}", headers={"X-Api-Key": self.api_key}, timeout=4.0)
            hits = found.get("results") if isinstance(found, dict) and isinstance(found.get("results"), list) else []
            for hit in hits:
                if not isinstance(hit, dict):
                    continue
                media_id = (hit.get("mediaInfo") or {}).get("id") if isinstance(hit.get("mediaInfo"), dict) else None
                if not media_id:
                    continue
                for req in results:
                    if isinstance(req.get("media"), dict) and req["media"].get("id") == media_id:
                        return _extract(req)
        return empty

    def retry_request(self, request_id: int | str, *, timeout: float = 8.0) -> bool:
        return self.retry_request_result(request_id, timeout=timeout) is not None

    def retry_request_result(self, request_id: int | str, *, timeout: float = 8.0) -> Optional[dict[str, Any]]:
        if not self.configured:
            return None
        safe_id = urllib.parse.quote(str(request_id), safe="")
        status, payload, err = self.http.request(
            "POST",
            f"{self.base_url}/api/v1/request/{safe_id}/retry",
            headers={"X-Api-Key": self.api_key},
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        if err is not None or status is None or not (200 <= status < 300):
            return None
        return payload if isinstance(payload, dict) else {}

    def delete_request(self, request_id: int | str, *, timeout: float = 8.0) -> bool:
        if not self.configured:
            return False
        safe_id = urllib.parse.quote(str(request_id), safe="")
        status, _, err = self.http.request(
            "DELETE",
            f"{self.base_url}/api/v1/request/{safe_id}",
            headers={"X-Api-Key": self.api_key},
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        ok = err is None and status is not None and 200 <= status < 300
        if ok:
            self.invalidate_requests_cache()
        return ok

    def delete_media(self, media_id: int | str, *, timeout: float = 8.0) -> bool:
        if not self.configured:
            return False
        safe_id = urllib.parse.quote(str(media_id), safe="")
        status, _, err = self.http.request(
            "DELETE",
            f"{self.base_url}/api/v1/media/{safe_id}",
            headers={"X-Api-Key": self.api_key},
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        ok = err is None and status is not None and 200 <= status < 300
        if ok:
            self.invalidate_requests_cache()
        return ok


class MaintainerrClient:
    """Maintainerr 3.34.0+ API client (strict fail-closed contract validation).

    Uses `/api/rules`, `/api/rules/exclusion` (always scoped with `rulegroupId`
    or `mediaServerId` because Maintainerr 3.34.0 returns `[]` for param-less GET),
    `/api/collections/overlay-data`, `/api/collections/media/{id}/content/{page}`,
    `/api/collections/exclusions/{id}/content/{page}`, `/api/collections/remove`,
    and `/api/rules/execute/status`. The removed legacy `/api/exclusions` route
    (404 on Maintainerr 3.34.0) is never called.
    """

    def __init__(self, base_url: str, *, http: Optional[HttpClient] = None) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.http = http or HttpClient(user_agent="media-sync-blueprint/1.0")

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    @staticmethod
    def _valid_return_status_ok(payload: Any) -> bool:
        return isinstance(payload, dict) and type(payload.get("code")) is int and payload["code"] == 1

    def status(self, *, timeout: float = 5.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "GET", f"{self.base_url}/api/app/status", timeout=timeout, service="maintainerr", max_retries=0
        )
        return status == 200 and err is None

    def exclusions(
        self,
        *,
        media_server_ids: Optional[Any] = None,
        timeout: float = 6.0,
    ) -> Optional[list[dict[str, Any]]]:
        """List rule-group and global exclusions (handles 0 rule groups via `mediaServerId` fallback).

        In Maintainerr 3.34.0, param-less `GET /api/rules/exclusion` always returns `[]`,
        even when global exclusions exist:
          - When >= 1 rule group exists: query `?rulegroupId=<id>` once per group (returns
            group + all global exclusions; zero per-item N+1 queries).
          - When 0 rule groups exist: fail closed (`None`) unless explicit `media_server_ids`
            are supplied; then query `?mediaServerId=<id>` per unique ID and deduplicate.
        """
        if not self.configured:
            return None
        groups = self.rule_groups(timeout=timeout)
        if not isinstance(groups, list):
            return None
        dedup: list[dict[str, Any]] = []
        seen: set[tuple[Any, str, Any]] = set()

        def _collect(batch: Optional[list[dict[str, Any]]]) -> bool:
            if not isinstance(batch, list):
                return False
            for ex in batch:
                if not isinstance(ex, dict):
                    return False
                key = (ex.get("id"), str(ex.get("mediaServerId") or "").strip(), ex.get("ruleGroupId"))
                if key not in seen:
                    seen.add(key)
                    dedup.append(ex)
            return True

        if not groups:
            if media_server_ids is None:
                return None
            clean_ids = sorted(
                {
                    str(x).strip()
                    for x in media_server_ids
                    if x is not None and not isinstance(x, bool) and str(x).strip()
                }
            )
            for ms_id in clean_ids:
                if not _collect(self.rule_exclusions(media_server_id=ms_id, timeout=timeout)):
                    return None
            return dedup

        for rg in groups:
            if not isinstance(rg, dict):
                return None
            rg_id = rg.get("id")
            if type(rg_id) is not int or rg_id <= 0:
                return None
            if not _collect(self.rule_exclusions(rulegroup_id=rg_id, timeout=timeout)):
                return None
        return dedup

    def collections(self, *, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        if not self.configured:
            return None
        status, payload, err = self.http.request(
            "GET", f"{self.base_url}/api/collections", timeout=timeout, service="maintainerr", max_retries=1
        )
        if err is not None or status is None or status >= 400:
            return None
        if not isinstance(payload, list) or not all(isinstance(x, dict) for x in payload):
            return None
        return payload

    def collections_with_media(self, *, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        if not self.configured:
            return None
        status, payload, err = self.http.request(
            "GET", f"{self.base_url}/api/collections/overlay-data", timeout=timeout, service="maintainerr", max_retries=1
        )
        if err is not None or status is None or status >= 400:
            return None
        if not isinstance(payload, list) or not all(isinstance(x, dict) for x in payload):
            return None
        return payload

    def collection_media(
        self, collection_id: int | str, page: int = 1, size: int = 500, *, timeout: float = 6.0
    ) -> Optional[dict[str, Any]]:
        if not self.configured:
            return None
        safe_cid = urllib.parse.quote(str(collection_id), safe="")
        status, payload, err = self.http.request(
            "GET",
            f"{self.base_url}/api/collections/media/{safe_cid}/content/{int(page)}?size={int(size)}",
            timeout=timeout,
            service="maintainerr",
            max_retries=1,
        )
        if err is not None or status is None or status >= 400:
            return None
        return payload if isinstance(payload, dict) else None

    def all_collection_media(
        self, collection_id: int | str, size: int = 500, *, max_pages: int = 200, timeout: float = 6.0
    ) -> Optional[list[dict[str, Any]]]:
        """Paginate all media items inside a Maintainerr collection (fail-closed: None on any error)."""
        if not self.configured:
            return None
        items: list[dict[str, Any]] = []
        for page in range(1, max(1, int(max_pages)) + 1):
            data = self.collection_media(collection_id, page=page, size=size, timeout=timeout)
            if not isinstance(data, dict):
                return None
            batch = data.get("items")
            if batch is None:
                return None
            if not isinstance(batch, list) or not all(isinstance(x, dict) for x in batch):
                return None
            if not batch:
                break
            items.extend(batch)
            try:
                total = int(data.get("totalSize") or 0)
            except (TypeError, ValueError):
                return None
            if len(items) >= total:
                break
        return items

    def rule_groups(self, *, timeout: float = 5.0) -> Optional[list[dict[str, Any]]]:
        if not self.configured:
            return None
        status, payload, err = self.http.request(
            "GET", f"{self.base_url}/api/rules", timeout=timeout, service="maintainerr", max_retries=1
        )
        if err is not None or status is None or status >= 400:
            return None
        if not isinstance(payload, list) or not all(isinstance(x, dict) for x in payload):
            return None
        return payload

    def collection_exclusions(
        self, collection_id: int | str, page: int = 1, size: int = 500, *, timeout: float = 6.0
    ) -> Optional[dict[str, Any]]:
        if not self.configured:
            return None
        safe_cid = urllib.parse.quote(str(collection_id), safe="")
        status, payload, err = self.http.request(
            "GET",
            f"{self.base_url}/api/collections/exclusions/{safe_cid}/content/{int(page)}?size={int(size)}",
            timeout=timeout,
            service="maintainerr",
            max_retries=1,
        )
        if err is not None or status is None or status >= 400:
            return None
        if not isinstance(payload, dict):
            return None
        items = payload.get("items")
        if items is not None and (not isinstance(items, list) or not all(isinstance(x, dict) for x in items)):
            return None
        return payload

    def rule_exclusions(
        self,
        rulegroup_id: Optional[int | str] = None,
        media_server_id: Optional[str] = None,
        *,
        timeout: float = 5.0,
    ) -> Optional[list[dict[str, Any]]]:
        if not self.configured:
            return None
        params: dict[str, str] = {}
        if rulegroup_id is not None:
            params["rulegroupId"] = str(rulegroup_id)
        if media_server_id and str(media_server_id).strip():
            params["mediaServerId"] = str(media_server_id).strip()
        if not params:
            # Fail closed: Maintainerr 3.34.0 returns [] without a filter parameter.
            return None
        qs = urllib.parse.urlencode(params)
        status, payload, err = self.http.request(
            "GET", f"{self.base_url}/api/rules/exclusion?{qs}", timeout=timeout, service="maintainerr", max_retries=1
        )
        if err is not None or status is None or status >= 400:
            return None
        if not isinstance(payload, list) or not all(isinstance(x, dict) for x in payload):
            return None
        return payload

    def execution_status(self, *, timeout: float = 5.0) -> Optional[dict[str, Any]]:
        if not self.configured:
            return None
        status, payload, err = self.http.request(
            "GET", f"{self.base_url}/api/rules/execute/status", timeout=timeout, service="maintainerr", max_retries=0
        )
        if err is not None or status is None or status >= 400:
            return None
        return payload if isinstance(payload, dict) else None

    def remove_from_collection(self, collection_id: int | str, media_server_id: int | str, *, timeout: float = 6.0) -> bool:
        if not self.configured or isinstance(collection_id, bool):
            return False
        try:
            cid_int = int(collection_id)
        except (TypeError, ValueError):
            return False
        clean_ms_id = str(media_server_id or "").strip()
        if cid_int <= 0 or not clean_ms_id:
            return False
        status, payload, err = self.http.request(
            "POST",
            f"{self.base_url}/api/collections/remove",
            headers={"Content-Type": "application/json"},
            data={"collectionId": cid_int, "media": [{"mediaServerId": clean_ms_id}]},
            timeout=timeout,
            service="maintainerr",
            max_retries=0,
        )
        if err is not None or status is None or not (200 <= status < 300):
            return False
        if isinstance(payload, dict) and "code" in payload and not self._valid_return_status_ok(payload):
            return False
        return True

    def add_exclusion(self, payload: dict[str, Any], *, timeout: float = 8.0) -> bool:
        """Create a Maintainerr 3.34.0 exclusion via `POST /api/rules/exclusion` and verify `code == 1`."""
        if not self.configured or not isinstance(payload, dict):
            return False
        raw_media_id = payload.get("mediaId")
        media_id = str(raw_media_id).strip() if raw_media_id is not None and not isinstance(raw_media_id, bool) else ""
        if not media_id:
            return False
        body: dict[str, Any] = {"mediaId": media_id, "action": 0}
        if "action" in payload and payload["action"] is not None:
            if type(payload["action"]) is not int or payload["action"] not in (0, 1):
                return False
            body["action"] = payload["action"]
        if "collectionId" in payload and payload["collectionId"] is not None:
            if type(payload["collectionId"]) is not int or payload["collectionId"] <= 0:
                return False
            body["collectionId"] = payload["collectionId"]
        if "context" in payload and payload["context"] is not None:
            ctx = payload["context"]
            if not isinstance(ctx, dict) or not str(ctx.get("id") or "").strip() or not str(ctx.get("type") or "").strip():
                return False
            body["context"] = {"id": str(ctx["id"]).strip(), "type": str(ctx["type"]).strip()}
        status, resp_payload, err = self.http.request(
            "POST",
            f"{self.base_url}/api/rules/exclusion",
            headers={"Content-Type": "application/json"},
            data=body,
            timeout=timeout,
            service="maintainerr",
            max_retries=0,
        )
        if err is not None or status is None or not (200 <= status < 300):
            return False
        return self._valid_return_status_ok(resp_payload)
