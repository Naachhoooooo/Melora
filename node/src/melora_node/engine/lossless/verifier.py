"""True-Lossless FLAC integrity verification gate (magic header, bit depth, sample rate, duration, decode check)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from mutagen.flac import FLAC

MIN_FLAC_BYTES = 4096
MAX_FLAC_BYTES = 200 * 1024 * 1024  # 200 MB safety ceiling


@dataclass(frozen=True)
class VerifiedFlacInfo:
    path: Path
    bits_per_sample: int
    sample_rate: int
    channels: int
    duration_sec: int
    file_size_bytes: int

    @property
    def spec_label(self) -> str:
        khz = self.sample_rate / 1000.0
        khz_str = f"{khz:.1f}" if (self.sample_rate % 1000) else f"{int(khz)}"
        return f"FLAC {self.bits_per_sample}-bit / {khz_str} kHz"


def _subprocess_flags() -> int:
    if sys.platform == "win32":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def verify_lossless_flac(
    flac_path: Path,
    *,
    expected_duration_ms: int = 0,
    run_ffmpeg_check: bool = True,
) -> tuple[VerifiedFlacInfo | None, str]:
    """Verify a downloaded FLAC file is genuine, uncorrupted, lossless audio matching expected duration."""
    if not flac_path.is_file():
        return None, "File does not exist"

    try:
        size_bytes = flac_path.stat().st_size
    except OSError as exc:
        return None, f"Stat failed: {exc}"

    if size_bytes < MIN_FLAC_BYTES:
        return None, f"File too small ({size_bytes} B) to be valid lossless audio"
    if size_bytes > MAX_FLAC_BYTES:
        return None, f"File exceeds 200 MB safety ceiling ({size_bytes} B)"

    try:
        with flac_path.open("rb") as fh:
            magic = fh.read(4)
    except OSError as exc:
        return None, f"Could not read FLAC header: {exc}"

    if magic != b"fLaC":
        return None, "Invalid FLAC stream signature (expected fLaC header)"

    try:
        fl = FLAC(str(flac_path))
        info = fl.info
    except Exception as exc:
        return None, f"Mutagen FLAC parse failed: {exc}"

    bits = int(getattr(info, "bits_per_sample", 0) or 0)
    sample_rate = int(getattr(info, "sample_rate", 0) or 0)
    channels = int(getattr(info, "channels", 0) or 0)
    length_sec = float(getattr(info, "length", 0.0) or 0.0)
    duration_sec = max(0, int(round(length_sec)))

    if bits < 16 or sample_rate < 44100 or duration_sec <= 0:
        return None, f"Stream below lossless baseline ({bits}-bit / {sample_rate} Hz / {duration_sec}s)"

    if expected_duration_ms > 0:
        expected_sec = max(1, int(round(expected_duration_ms / 1000.0)))
        tolerance = max(5, min(12, int(round(expected_sec * 0.05))))
        if abs(duration_sec - expected_sec) > tolerance:
            return (
                None,
                f"Duration mismatch ({duration_sec}s vs expected {expected_sec}s, tolerance ±{tolerance}s)",
            )

    if run_ffmpeg_check and shutil.which("ffmpeg"):
        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(flac_path),
                    "-f",
                    "null",
                    "-",
                ],
                shell=False,
                check=False,
                timeout=30,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=_subprocess_flags(),
            )
            if proc.returncode != 0:
                err_tail = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()[:140]
                return None, f"ffmpeg integrity decode failed: {err_tail or 'corrupt stream'}"
        except Exception as exc:
            return None, f"ffmpeg integrity check error: {exc}"

    return (
        VerifiedFlacInfo(
            path=flac_path,
            bits_per_sample=bits,
            sample_rate=sample_rate,
            channels=channels,
            duration_sec=duration_sec,
            file_size_bytes=size_bytes,
        ),
        "",
    )
