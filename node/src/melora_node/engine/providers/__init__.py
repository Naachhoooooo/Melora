"""Pluggable audio provider protocol & opt-in local plugin loader (~/.melora/plugins/)."""

from __future__ import annotations

from .base import PLUGINS_DIR, AudioProvider, ProviderHit, load_external_providers
from .cli_provider import (
    SAMPLE_PLUGIN_FILENAME,
    SUPPORTED_CLI_PLACEHOLDERS,
    ExternalCliProvider,
    build_cli_argv,
    list_plugin_files,
    validate_cli_command,
    write_sample_plugin,
)

__all__ = [
    "AudioProvider",
    "ExternalCliProvider",
    "PLUGINS_DIR",
    "ProviderHit",
    "SAMPLE_PLUGIN_FILENAME",
    "SUPPORTED_CLI_PLACEHOLDERS",
    "build_cli_argv",
    "list_plugin_files",
    "load_external_providers",
    "validate_cli_command",
    "write_sample_plugin",
]
