"""
QUANT.OS — Canonical Gateway & Service Configuration
===================================================
Authoritative configuration object providing single source of truth for:
- Market Data Gateway (IPv4 127.0.0.1:5051)
- Backend Core (127.0.0.1:5050)
- Frontend BFF (127.0.0.1:3100)

Never use localhost fallbacks that can resolve to IPv6 ::1 on macOS.
"""

import os
from typing import Dict, Any


def _resolve_gateway_http_url(raw_url: str, default_host: str, default_port: int) -> str:
    """Normalizes internal/cloud Market Data Gateway HTTP URL from environment variables."""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        cleaned = f"http://{default_host}:{default_port}"
    elif not (cleaned.startswith("http://") or cleaned.startswith("https://")):
        scheme = "https" if cleaned.endswith(".onrender.com") else "http"
        cleaned = f"{scheme}://{cleaned}"
    if "localhost" in cleaned:
        cleaned = cleaned.replace("localhost", "127.0.0.1")
    return cleaned


def _resolve_gateway_ws_url(raw_ws_url: str, http_base_url: str) -> str:
    """Resolves Market Data Gateway WebSocket URL, deriving from HTTP URL if omitted."""
    cleaned = (raw_ws_url or "").strip().rstrip("/")
    if not cleaned:
        if http_base_url.startswith("https://"):
            cleaned = f"wss://{http_base_url[len('https://'):]}/ws"
        elif http_base_url.startswith("http://"):
            cleaned = f"ws://{http_base_url[len('http://'):]}/ws"
        else:
            cleaned = f"ws://{http_base_url}/ws"
    elif cleaned.startswith("http://"):
        cleaned = "ws://" + cleaned[len("http://"):]
    elif cleaned.startswith("https://"):
        cleaned = "wss://" + cleaned[len("https://"):]
    elif not (cleaned.startswith("ws://") or cleaned.startswith("wss://")):
        scheme = "wss" if cleaned.endswith(".onrender.com") else "ws"
        cleaned = f"{scheme}://{cleaned}"
    if "localhost" in cleaned:
        cleaned = cleaned.replace("localhost", "127.0.0.1")
    return cleaned


class GatewayConfig:
    """Canonical Gateway and Internal Service Configuration."""

    GATEWAY_HOST: str = os.getenv("MARKET_GATEWAY_HOST", "127.0.0.1")
    GATEWAY_PORT: int = int(os.getenv("MARKET_GATEWAY_PORT", "5051"))

    # Internal/Cloud HTTP Base URL (Honors Render MARKET_GATEWAY_URL and explicit MARKET_DATA_GATEWAY_URL)
    HTTP_BASE_URL: str = _resolve_gateway_http_url(
        os.getenv("MARKET_DATA_GATEWAY_URL") or os.getenv("MARKET_GATEWAY_URL", ""),
        GATEWAY_HOST,
        GATEWAY_PORT,
    )

    # WebSocket Base URL
    WS_BASE_URL: str = _resolve_gateway_ws_url(
        os.getenv("MARKET_DATA_GATEWAY_WS_URL") or os.getenv("MARKET_GATEWAY_WS_URL", ""),
        HTTP_BASE_URL,
    )

    # Health URL
    HEALTH_URL: str = f"{HTTP_BASE_URL}/health"
    SNAPSHOT_URL: str = f"{HTTP_BASE_URL}/snapshot"
    SEARCH_URL: str = f"{HTTP_BASE_URL}/search"

    # Backend Core
    BACKEND_PORT: int = int(os.getenv("BACKEND_PORT", "5050"))
    BACKEND_URL: str = os.getenv("BACKEND_URL", f"http://127.0.0.1:{BACKEND_PORT}")
    if "localhost" in BACKEND_URL:
        BACKEND_URL = BACKEND_URL.replace("localhost", "127.0.0.1")

    # Cache Settings
    CACHE_BACKEND: str = "REDIS" if os.getenv("REDIS_ENABLED", "false").lower() == "true" else "IN_MEMORY"
    MAX_QUOTE_AGE_MS: int = int(os.getenv("MAX_QUOTE_AGE_MS", "15000"))
    MAX_LEG_QUOTE_SKEW_MS: int = int(os.getenv("MAX_LEG_QUOTE_SKEW_MS", "5000"))

    @classmethod
    def to_dict(cls) -> Dict[str, Any]:
        return {
            "httpBaseUrl": cls.HTTP_BASE_URL,
            "wsBaseUrl": cls.WS_BASE_URL,
            "healthUrl": cls.HEALTH_URL,
            "snapshotUrl": cls.SNAPSHOT_URL,
            "searchUrl": cls.SEARCH_URL,
            "backendUrl": cls.BACKEND_URL,
            "cacheBackend": cls.CACHE_BACKEND,
            "maxQuoteAgeMs": cls.MAX_QUOTE_AGE_MS,
            "maxLegQuoteSkewMs": cls.MAX_LEG_QUOTE_SKEW_MS,
        }


# Global singleton instance
global_gateway_config = GatewayConfig()
