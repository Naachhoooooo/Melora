"""Melora Node v3.0 Hybrid Zero-Config Lossless Acquisition Engine."""

from .accounts import OfficialAccountPool
from .engine import HybridLosslessEngine, LosslessAcquisition
from .mirrors import BUILTIN_MIRRORS, MirrorEndpoint, MirrorPool
from .resolver import CrossPlatformResolver, ResolvedTrackIds, extract_spotify_track_id
from .verifier import VerifiedFlacInfo, verify_lossless_flac

__all__ = [
    "BUILTIN_MIRRORS",
    "CrossPlatformResolver",
    "HybridLosslessEngine",
    "LosslessAcquisition",
    "MirrorEndpoint",
    "MirrorPool",
    "OfficialAccountPool",
    "ResolvedTrackIds",
    "VerifiedFlacInfo",
    "extract_spotify_track_id",
    "verify_lossless_flac",
]
