"""Pluggable audio provider protocol & opt-in local plugin loader (~/.melora/plugins/)."""

from __future__ import annotations

from .base import PLUGINS_DIR, AudioProvider, ProviderHit, load_external_providers

__all__ = ["AudioProvider", "PLUGINS_DIR", "ProviderHit", "load_external_providers"]
