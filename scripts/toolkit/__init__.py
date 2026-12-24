"""Generic stdlib helpers for the Self-Hosted Media Server Blueprint.

Provides secret-safe HTTP requests, circuit-breaker health tracking, atomic
JSON persistence, fail-closed mount guards, media validation/organization
helpers, read-only Jellyfin checks, and optional webhook notifications.
"""

__all__ = ["__version__"]
__version__ = "1.0.0"
