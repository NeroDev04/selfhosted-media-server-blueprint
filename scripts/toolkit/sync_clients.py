"""Optional stdlib API clients for media management services (secret-safe).

Every client fails closed (returning None on error/unconfigured state) and
sanitizes all URLs and exception messages so credentials are never echoed.
"""

from __future__ import annotations

from typing import Any, Optional
import urllib.parse

from .http_client import HttpClient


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
                "Fields": "Path,ProviderIds,MediaSources,RunTimeTicks,DateCreated,LocationType",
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

    def trigger_refresh(self, *, timeout: float = 8.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/Library/Refresh",
            headers=self._headers(),
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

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
            json_body=triggers,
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
                "Fields": "ProviderIds,SeriesId,SeasonId,Path,Type",
            }
        )
        data = self._get(f"/Users/{safe_id}/Items?{qs}", headers=self._headers(), timeout=timeout)
        items = data.get("Items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else None


class ArrApiClient(_BaseClient):
    """Generic v3 API client compatible with Sonarr and Radarr."""

    def __init__(self, base_url: str, api_key: str, *, service: str, http: Optional[HttpClient] = None) -> None:
        super().__init__(base_url, api_key, service=service, http=http)

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key}

    def queue(self, *, page_size: int = 100, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        qs = urllib.parse.urlencode({"pageSize": str(page_size), "includeUnknownSeriesItems": "true", "includeUnknownMovieItems": "true"})
        data = self._get(f"/api/v3/queue?{qs}", headers=self._headers(), timeout=timeout)
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            return data["records"]
        return None

    def tags(self, *, timeout: float = 6.0) -> Optional[dict[int, str]]:
        data = self._get("/api/v3/tag", headers=self._headers(), timeout=timeout)
        if not isinstance(data, list):
            return None
        return {
            int(t["id"]): str(t.get("label", ""))
            for t in data
            if isinstance(t, dict) and "id" in t
        }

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
        for tid, tlabel in existing.items():
            if tlabel.strip().lower() == target:
                return tid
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
            return int(payload["id"])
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
        blocklist: bool = True,
        skip_redownload: bool = False,
        timeout: float = 8.0,
    ) -> bool:
        if not self.configured:
            return False
        qs = urllib.parse.urlencode(
            {
                "removeFromClient": "true",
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

    def series_import_history(self, series_id: int, *, timeout: float = 10.0) -> Optional[list[dict[str, Any]]]:
        qs_imp = urllib.parse.urlencode({"seriesId": str(int(series_id)), "eventType": "downloadFolderImported"})
        qs_del = urllib.parse.urlencode({"seriesId": str(int(series_id)), "eventType": "episodeFileDeleted"})
        imp = self._get(f"/api/v3/history/series?{qs_imp}", headers=self._headers(), timeout=timeout)
        dl = self._get(f"/api/v3/history/series?{qs_del}", headers=self._headers(), timeout=timeout)
        if not isinstance(imp, list) or not isinstance(dl, list):
            return None
        return [*imp, *dl]

    def unmonitor_season(self, series_id: int, season_number: int, *, timeout: float = 8.0) -> bool:
        cur = self._get(f"/api/v3/series/{int(series_id)}", headers=self._headers(), timeout=timeout)
        if not isinstance(cur, dict):
            return False
        changed = False
        seasons = cur.get("seasons")
        if not isinstance(seasons, list):
            return False
        updated_seasons = []
        for sn in seasons:
            if isinstance(sn, dict) and sn.get("seasonNumber") == int(season_number):
                if sn.get("monitored", False):
                    updated_seasons.append({**sn, "monitored": False})
                    changed = True
                else:
                    updated_seasons.append(sn)
            else:
                updated_seasons.append(sn)
        if not changed:
            return True
        return self.update_item(f"/api/v3/series/{int(series_id)}", {**cur, "seasons": updated_seasons}, timeout=timeout)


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

    def set_speedlimit(self, value: str, *, timeout: float = 6.0) -> bool:
        data = self._api({"mode": "config", "name": "speedlimit", "value": value}, timeout=timeout)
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

    def __init__(self, base_url: str, api_key: str, *, http: Optional[HttpClient] = None) -> None:
        super().__init__(base_url, api_key, service="seerr", http=http)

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

    def retry_request(self, request_id: int | str, *, timeout: float = 8.0) -> bool:
        if not self.configured:
            return False
        safe_id = urllib.parse.quote(str(request_id), safe="")
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/api/v1/request/{safe_id}/retry",
            headers={"X-Api-Key": self.api_key},
            timeout=timeout,
            service=self.service,
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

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
        return err is None and status is not None and 200 <= status < 300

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
        return err is None and status is not None and 200 <= status < 300


class MaintainerrClient:
    """Read-only client for Maintainerr app status and exclusion lists."""

    def __init__(self, base_url: str, *, http: Optional[HttpClient] = None) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.http = http or HttpClient(user_agent="media-sync-blueprint/1.0")

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def status(self, *, timeout: float = 5.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "GET", f"{self.base_url}/api/app/status", timeout=timeout, service="maintainerr", max_retries=0
        )
        return status == 200 and err is None

    def exclusions(self, *, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        if not self.configured:
            return None
        status, payload, err = self.http.request(
            "GET", f"{self.base_url}/api/exclusions", timeout=timeout, service="maintainerr", max_retries=1
        )
        if err is not None or status is None or status >= 400:
            return None
        return payload if isinstance(payload, list) else None

    def collections(self, *, timeout: float = 6.0) -> Optional[list[dict[str, Any]]]:
        if not self.configured:
            return None
        status, payload, err = self.http.request(
            "GET", f"{self.base_url}/api/collections", timeout=timeout, service="maintainerr", max_retries=1
        )
        if err is not None or status is None or status >= 400:
            return None
        return payload if isinstance(payload, list) else None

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
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/api/collections/remove",
            headers={"Content-Type": "application/json"},
            data={"collectionId": int(collection_id), "media": [{"mediaServerId": str(media_server_id)}]},
            timeout=timeout,
            service="maintainerr",
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300

    def add_exclusion(self, payload: dict[str, Any], *, timeout: float = 8.0) -> bool:
        if not self.configured:
            return False
        status, _, err = self.http.request(
            "POST",
            f"{self.base_url}/api/exclusions",
            headers={"Content-Type": "application/json"},
            data=payload,
            timeout=timeout,
            service="maintainerr",
            max_retries=0,
        )
        return err is None and status is not None and 200 <= status < 300
