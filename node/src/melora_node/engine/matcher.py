"""3-Tier Regional-Aware Spotify -> YouTube Music Track Mapper (Verified Quoted-ISRC + rapidfuzz)."""

from __future__ import annotations

import re
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any

from rapidfuzz import fuzz
from ytmusicapi import YTMusic

from .parser import CsvTrack

CONFIDENCE_THRESHOLD = 78.0
EARLY_STOP_SONG_SCORE = 92.0

_NOISE_PATTERNS = [
    re.compile(r"\s*[\(\[]\s*from\s+[\"“”']?[^)\]]+[\"“”']?\s*[\)\]]", re.IGNORECASE),
    re.compile(r"\s*-\s*from\s+[\"“”']?.*$", re.IGNORECASE),
    re.compile(
        r"\s*[\(\[]\s*(tamil|malayalam|hindi|telugu|kannada|original motion picture soundtrack|official\s+(audio|video|music\s+video|lyric\s+video)|explicit)\s*[\)\]]",
        re.IGNORECASE,
    ),
    re.compile(r"\s*-\s*(20\d\d|19\d\d)\s*remaster(ed)?", re.IGNORECASE),
    re.compile(r"\s*[\(\[]\s*(20\d\d|19\d\d)\s*remaster(ed)?\s*[\)\]]", re.IGNORECASE),
    re.compile(r"\s*-\s*version,?\s*\d+", re.IGNORECASE),
    re.compile(r"\s*[\(\[]\s*(feat\.?|ft\.?|featuring|with)\s+[^)\]]+[\)\]]", re.IGNORECASE),
    re.compile(r"\s*-\s*single version", re.IGNORECASE),
]

_HARD_REJECT_RE = re.compile(
    r"\b("
    r"slowed|reverb|8d|cover|karaoke|lyrical|lyrics?|lyric\s+video|"
    r"vietsub|engsub|subtitles?|color\s+coded|mashup|"
    r"whatsapp\s+status|status\s+video|ringtone|sped\s+up|nightcore|"
    r"bass\s+boost(?:ed)?|earrape|perfectly\s+clean|"
    r"reaction|tutorial|choreograph(?:y)?|dance\s+practice|parody|"
    r"teaser|trailer|dj\s+set|continuous\s+mix|full\s+album"
    r")\b",
    re.IGNORECASE,
)

_ALT_VERSION_RE = re.compile(
    r"\b("
    r"live|acoustic|instrumental|remix|bootleg|rework|vip|lofi|lo-fi|"
    r"extended\s+mix|club\s+mix|radio\s+edit|dub\s+mix|medley"
    r")\b",
    re.IGNORECASE,
)

_SPAM_RE = re.compile(r"(https?://|#[a-z0-9_]+|\bno\s+views\b)", re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(r"[,;]")
_COMBINE_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class MatchResult:
    video_id: str
    url: str
    source: str  # isrc | fuzzy
    score: float
    matched_title: str
    thumb_url: str = ""


@dataclass(frozen=True)
class _TrackContext:
    track: CsvTrack
    target_sec: int
    clean_title: str
    sp_title: str
    sp_raw_title: str
    sp_album: str
    sp_artists: str
    sp_artist_list: list[str]
    sp_primary: str
    allowed_ref: str


def _fold_text(raw: str) -> str:
    decomposed = unicodedata.normalize("NFKD", raw)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^\w\s]", " ", stripped.lower())
    return _COMBINE_WS_RE.sub(" ", cleaned).strip()


def normalize_title(raw: str) -> str:
    cleaned = raw
    for pat in _NOISE_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = re.sub(r"[\"'`“”‘’]", "", cleaned)
    cleaned = _COMBINE_WS_RE.sub(" ", cleaned).strip(" -–—")
    return cleaned or raw.strip()


def _build_track_context(track: CsvTrack) -> _TrackContext:
    clean_title = normalize_title(track.title)
    artist_list = [_fold_text(a) for a in _ARTIST_SPLIT_RE.split(track.artists) if _fold_text(a)]
    sp_artists = _fold_text(track.artists)
    if not artist_list and sp_artists:
        artist_list = [sp_artists]
    return _TrackContext(
        track=track,
        target_sec=max(1, round(track.duration_ms / 1000)),
        clean_title=clean_title,
        sp_title=_fold_text(clean_title),
        sp_raw_title=_fold_text(track.title),
        sp_album=_fold_text(track.album),
        sp_artists=sp_artists,
        sp_artist_list=artist_list,
        sp_primary=artist_list[0] if artist_list else "",
        allowed_ref=f"{track.title} {track.album}".lower(),
    )


def _parse_duration_sec(item: dict[str, Any]) -> int | None:
    if item.get("duration_seconds") is not None:
        try:
            return int(item["duration_seconds"])
        except (TypeError, ValueError):
            pass
    dur_str = item.get("duration")
    if isinstance(dur_str, str) and ":" in dur_str:
        parts = dur_str.split(":")
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        except ValueError:
            return None
    return None


def _item_artists(item: dict[str, Any]) -> str:
    artists = item.get("artists") or []
    names = [a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")]
    return ", ".join(names)


def _item_thumb(item: dict[str, Any]) -> str:
    thumbs = item.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        last = thumbs[-1]
        if isinstance(last, dict):
            return str(last.get("url") or "")
    return ""


def _item_album(item: dict[str, Any]) -> str:
    alb = item.get("album")
    if isinstance(alb, dict):
        return str(alb.get("name") or "")
    if isinstance(alb, str):
        return alb
    return ""


def _has_disallowed_keyword(pattern: re.Pattern[str], cand_text: str, allowed_ref: str) -> bool:
    for m in pattern.finditer(cand_text):
        kw = m.group(0).lower()
        if not re.search(rf"\b{re.escape(kw)}\b", allowed_ref):
            return True
    return False


def _score_candidate(
    ctx: _TrackContext,
    item: dict[str, Any],
    *,
    is_song: bool,
) -> tuple[float, float, float, int | None]:
    """Return (score, title_sim, artist_sim, duration_sec) or (-1, ...) if rejected."""
    cand_title = str(item.get("title") or "")
    cand_artists = _item_artists(item)
    if not cand_title or _SPAM_RE.search(cand_title) or _SPAM_RE.search(cand_artists):
        return -1.0, 0.0, 0.0, None

    if _has_disallowed_keyword(_HARD_REJECT_RE, cand_title, ctx.allowed_ref):
        return -1.0, 0.0, 0.0, None
    if _has_disallowed_keyword(_ALT_VERSION_RE, cand_title, ctx.allowed_ref):
        return -1.0, 0.0, 0.0, None

    dur = _parse_duration_sec(item)
    if dur is None:
        return -1.0, 0.0, 0.0, None
    delta = abs(dur - ctx.target_sec)
    if delta > 15:
        return -1.0, 0.0, 0.0, dur

    ca_title_raw = _fold_text(cand_title)
    ca_title_norm = _fold_text(normalize_title(cand_title))
    ca_artists = _fold_text(cand_artists)
    ca_all_credits = f"{ca_artists} {ca_title_raw}".strip()

    # For YouTube videos titled "Artist - Song", also evaluate the right-hand song segment
    ca_title_candidates = [ca_title_norm]
    if not is_song and " - " in cand_title:
        left, right = cand_title.split(" - ", 1)
        left_folded = _fold_text(left)
        if any(fuzz.token_set_ratio(a, left_folded) >= 70 for a in ctx.sp_artist_list):
            ca_title_candidates.append(_fold_text(normalize_title(right)))

    title_sim = max(
        max(fuzz.ratio(ctx.sp_title, ct), fuzz.token_sort_ratio(ctx.sp_title, ct))
        for ct in ca_title_candidates
    )

    cand_album = _fold_text(_item_album(item))
    album_sim = (
        fuzz.token_sort_ratio(ctx.sp_album, cand_album) if (ctx.sp_album and cand_album) else 0.0
    )

    # Evaluate primary artist and credited artist coverage across artist + title credits
    if is_song:
        primary_sim = (
            max(
                fuzz.token_set_ratio(ctx.sp_primary, ca_artists),
                fuzz.token_sort_ratio(ctx.sp_artists, ca_artists),
            )
            if ctx.sp_primary
            else 0.0
        )
        per_artist_credit = [
            max(
                fuzz.token_set_ratio(a, ca_artists),
                fuzz.token_sort_ratio(a, ca_artists),
                fuzz.token_set_ratio(a, ca_all_credits),
            )
            for a in ctx.sp_artist_list
        ]
    else:
        primary_sim = fuzz.token_set_ratio(ctx.sp_primary, ca_all_credits) if ctx.sp_primary else 0.0
        per_artist_credit = [fuzz.token_set_ratio(a, ca_all_credits) for a in ctx.sp_artist_list]

    best_any_artist = max(per_artist_credit, default=0.0)
    matched_count = sum(1 for s in per_artist_credit if s >= 75.0)
    coverage = (100.0 * matched_count / len(ctx.sp_artist_list)) if ctx.sp_artist_list else 0.0

    # Prevent single-featured-artist hijacks (e.g. DaBaby "Did It" matching DJ Khaled "I DID IT")
    if len(ctx.sp_artist_list) <= 1:
        artist_ok = primary_sim >= 65.0
    else:
        artist_ok = (
            primary_sim >= 65.0
            or matched_count >= 2
            or (best_any_artist >= 85.0 and album_sim >= 80.0 and title_sim >= 85.0)
        )

    if title_sim < 68.0 or not artist_ok:
        return -1.0, title_sim, best_any_artist, dur

    effective_artist_sim = (
        primary_sim
        if len(ctx.sp_artist_list) <= 1
        else 0.60 * max(primary_sim, best_any_artist if matched_count >= 2 else primary_sim)
        + 0.40 * coverage
    )

    dur_score = max(0.0, 100.0 - delta * 6.0)
    song_bonus = 8.0 if is_song else 0.0
    album_bonus = 4.0 if album_sim >= 80.0 else 0.0
    channel_bonus = (
        3.0
        if (not is_song and ctx.sp_primary and fuzz.token_set_ratio(ctx.sp_primary, ca_artists) >= 75.0)
        else 0.0
    )
    raw_exact_bonus = 1.5 if ca_title_raw == ctx.sp_raw_title else 0.0

    score = min(
        100.0,
        0.45 * title_sim
        + 0.35 * effective_artist_sim
        + 0.20 * dur_score
        + song_bonus
        + album_bonus
        + channel_bonus
        + raw_exact_bonus,
    )
    return score, title_sim, effective_artist_sim, dur


def _build_song_queries(ctx: _TrackContext) -> list[str]:
    primary_raw = _ARTIST_SPLIT_RE.split(ctx.track.artists)[0].strip()
    queries: list[str] = []
    seen_lower: set[str] = set()

    def _add(q: str) -> None:
        norm = _COMBINE_WS_RE.sub(" ", q).strip()
        if norm and norm.lower() not in seen_lower:
            seen_lower.add(norm.lower())
            queries.append(norm)

    _add(f"{ctx.clean_title} {primary_raw}")
    if ctx.track.album and ctx.sp_album != ctx.sp_title:
        _add(f"{ctx.clean_title} {ctx.track.album}")
    if ctx.sp_raw_title != ctx.sp_title:
        _add(f"{ctx.track.title} {primary_raw}")
    if len(queries) < 2:
        _add(f"{ctx.track.title} {ctx.track.artists}")
    return queries[:3]


class TrackMatcher:
    def __init__(self) -> None:
        self._ytm = YTMusic()
        self._owner_tid = threading.get_ident()
        self._tls = threading.local()

    def _client(self) -> YTMusic:
        # Preserve self._ytm on owner thread (and when unit tests monkeypatch self._ytm.search)
        if threading.get_ident() == self._owner_tid or type(self._ytm).search is not YTMusic.search:
            return self._ytm
        client = getattr(self._tls, "ytm", None)
        if client is None:
            client = YTMusic()
            self._tls.ytm = client
        return client

    def _search(self, query: str, *, filter: str, limit: int) -> list[dict[str, Any]]:
        try:
            return self._client().search(query, filter=filter, limit=limit) or []
        except Exception:
            return []

    def match(self, track: CsvTrack) -> tuple[MatchResult | None, str]:
        ctx = _build_track_context(track)

        # Tier 1: Exact quoted-ISRC lookup (songs only, strictly verified against title/artists/duration)
        if track.isrc:
            isrc_results = self._search(f'"{track.isrc.strip()}"', filter="songs", limit=5)
            best_isrc: tuple[float, MatchResult] | None = None
            for item in isrc_results:
                vid = item.get("videoId")
                if not vid:
                    continue
                score, title_sim, artist_sim, dur = _score_candidate(ctx, item, is_song=True)
                if (
                    score >= 0
                    and dur is not None
                    and abs(dur - ctx.target_sec) <= 6
                    and title_sim >= 75.0
                    and artist_sim >= 65.0
                ):
                    cand = MatchResult(
                        video_id=vid,
                        url=f"https://music.youtube.com/watch?v={vid}",
                        source="isrc",
                        score=100.0,
                        matched_title=str(item.get("title") or track.title),
                        thumb_url=_item_thumb(item),
                    )
                    if best_isrc is None or score > best_isrc[0]:
                        best_isrc = (score, cand)
            if best_isrc is not None:
                return best_isrc[1], ""

        # Tier 2: Focused song queries + official rapidfuzz scoring
        song_queries = _build_song_queries(ctx)
        seen_vids: set[str] = set()
        best_match: MatchResult | None = None
        best_score = 0.0

        for q in song_queries:
            for item in self._search(q, filter="songs", limit=8):
                vid = item.get("videoId")
                if not vid or vid in seen_vids:
                    continue
                seen_vids.add(vid)
                score, _, _, _ = _score_candidate(ctx, item, is_song=True)
                if score > best_score:
                    best_score = score
                    best_match = MatchResult(
                        video_id=vid,
                        url=f"https://music.youtube.com/watch?v={vid}",
                        source="fuzzy",
                        score=round(score, 1),
                        matched_title=str(item.get("title") or ""),
                        thumb_url=_item_thumb(item),
                    )
            if best_score >= EARLY_STOP_SONG_SCORE:
                break

        # Video fallback only when official songs did not clear threshold
        if best_score < CONFIDENCE_THRESHOLD and song_queries:
            for item in self._search(song_queries[0], filter="videos", limit=6):
                vid = item.get("videoId")
                if not vid or vid in seen_vids:
                    continue
                seen_vids.add(vid)
                score, _, _, _ = _score_candidate(ctx, item, is_song=False)
                if score > best_score:
                    best_score = score
                    best_match = MatchResult(
                        video_id=vid,
                        url=f"https://music.youtube.com/watch?v={vid}",
                        source="fuzzy",
                        score=round(score, 1),
                        matched_title=str(item.get("title") or ""),
                        thumb_url=_item_thumb(item),
                    )

        # Tier 3: Confidence gate -> #dead-letter
        if best_match and best_match.score >= CONFIDENCE_THRESHOLD:
            return best_match, ""

        reason = (
            f"Best candidate scored {best_score:.0f}% (below {CONFIDENCE_THRESHOLD:.0f}% gate)"
            if best_match
            else "No verified YouTube Music match within duration tolerance"
        )
        return None, reason
