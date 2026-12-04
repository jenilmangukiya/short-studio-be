"""Configuration-gated factory for approved automatic audio discovery providers (Phase 3H.2)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx

from app.audio.discovery.types import DiscoveryBudget
from app.audio.discovery.wikimedia import (
    WIKIMEDIA_PROVIDER_NAME,
    WikimediaCommonsDiscoveryProvider,
    validate_operator_user_agent,
)
from app.config import settings

logger = logging.getLogger(__name__)


def get_configured_discovery_provider(
    *,
    allow_network_discovery: bool = False,
    cfg: Any = None,
    cache_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[WikimediaCommonsDiscoveryProvider | None, str | None]:
    """Return (provider, diagnostic_warning) strictly gated on config AND background authorization.

    Returns (None, None) when `AUDIO_AUTO_DISCOVERY_ENABLED=false` or `allow_network_discovery=False`.
    Fails closed (returns None + warning) when enabled without a valid operator User-Agent
    or with an unapproved provider name.
    """
    s = cfg or settings
    if not bool(getattr(s, "audio_auto_discovery_enabled", False)):
        return None, None
    if not allow_network_discovery:
        return None, None

    prov_name = str(getattr(s, "audio_discovery_provider", WIKIMEDIA_PROVIDER_NAME) or "").strip().lower()
    if prov_name != WIKIMEDIA_PROVIDER_NAME:
        return (
            None,
            f"Unsupported AUDIO_DISCOVERY_PROVIDER '{prov_name}'; only '{WIKIMEDIA_PROVIDER_NAME}' is approved.",
        )

    ua = str(getattr(s, "audio_discovery_user_agent", "") or "").strip()
    ua_ok, ua_err = validate_operator_user_agent(ua)
    if not ua_ok:
        return None, ua_err

    budget = DiscoveryBudget.from_settings(s)
    provider = WikimediaCommonsDiscoveryProvider(
        user_agent=ua,
        budget=budget,
        cache_dir=cache_dir,
        transport=transport,
    )
    return provider, None
