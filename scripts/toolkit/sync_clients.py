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
        return {"X-Emby-Token": self.api_key}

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
