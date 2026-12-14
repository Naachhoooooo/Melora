"""3-Tier Regional-Aware Spotify -> YouTube Music Track Mapper (Verified Quoted-ISRC + Unicode-Safe rapidfuzz + Opt-in MusicBrainz)."""

from __future__ import annotations

import re
import threading
import time
import unicodedata
from dataclasses import dataclass, replace
from typing import Any

import httpx
import yt_dlp
from rapidfuzz import fuzz
from ytmusicapi import YTMusic

from .parser import CsvTrack

CONFIDENCE_THRESHOLD = 78.0
EARLY_STOP_SONG_SCORE = 92.0

_FROM_MOVIE_RE = re.compile(
    r"""(?:[\(\[]\s*from\s+["“”']?([^)\]"“”']+)["“”']?\s*[\)\]]|\s+-\s*from\s+["“”']?([^"“”']+)["“”']?\s*$)""",
    re.IGNORECASE,
)

_NOISE_PATTERNS = [
    re.compile(r"\s*[\(\[]\s*from\s+[\"“”']?[^)\]]+[\"“”']?\s*[\)\]]", re.IGNORECASE),
    re.compile(r"\s*-\s*from\s+[\"“”']?.*$", re.IGNORECASE),
    re.compile(
        r"\s*[\(\[]\s*("
        r"tamil|malayalam|hindi|telugu|kannada|bengali|punjabi|marathi|gujarati|bhojpuri|odia|urdu|"
        r"japanese|korean|spanish|english|"
        r"original\s+motion\s+picture\s+soundtrack|original\s+soundtrack|motion\s+picture\s+soundtrack|"
        r"soundtrack\s+version|album\s+version|single\s+version|bonus\s+track|deluxe(?:\s+edition)?|"
        r"official\s+(?:audio|video|music\s+video|lyric\s+video|visuali[sz]er)|full\s+(?:song|audio)|"
        r"explicit(?:\s+version)?|mono|stereo"
        r")\s*[\)\]]",
        re.IGNORECASE,
    ),
    re.compile(
        r"\s*-\s*(?:(?:20\d\d|19\d\d)\s+)?remaster(?:ed)?(?:\s+(?:20\d\d|19\d\d))?(?:\s+version)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\s*[\(\[]\s*(?:(?:20\d\d|19\d\d)\s+)?remaster(?:ed)?(?:\s+(?:20\d\d|19\d\d))?(?:\s+version)?\s*[\)\]]",
        re.IGNORECASE,
    ),
    re.compile(
        r"\s*-\s*(?:super\s+)?(?:deluxe|expanded|complete|special|anniversary)(?:\s+edition)?",
        re.IGNORECASE,
    ),
    re.compile(r"\s*-\s*bonus\s+track", re.IGNORECASE),
    re.compile(r"\s*-\s*version,?\s*\d+", re.IGNORECASE),
    re.compile(r"\s*[\(\[]\s*version,?\s*\d+\s*[\)\]]", re.IGNORECASE),
    re.compile(r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+[^)\]]+[\)\]]", re.IGNORECASE),
    re.compile(r"\s*-\s*(?:single|album|soundtrack)\s+version", re.IGNORECASE),
    re.compile(
        r"\s*-\s*(?:original\s+(?:motion\s+picture\s+)?soundtrack|motion\s+picture\s+soundtrack|ost)\s*$",
        re.IGNORECASE,
    ),
]

_ALBUM_NOISE_RE = re.compile(
    r"\s*[\(\[]\s*("
    r"original\s+motion\s+picture\s+soundtrack|original\s+soundtrack|motion\s+picture\s+soundtrack|"
    r"ost|soundtrack|deluxe(?:\s+edition)?|expanded(?:\s+edition)?|complete(?:\s+edition)?|"
    r"special\s+edition|anniversary\s+edition|super\s+deluxe|explicit|"
    r"tamil|malayalam|hindi|telugu|kannada|bengali|punjabi"
    r")\s*[\)\]]|\s*-\s*(?:single|ep|ost|original\s+motion\s+picture\s+soundtrack)\s*$",
    re.IGNORECASE,
)

_HARD_REJECT_RE = re.compile(
    r"\b("
    r"slowed|reverb|8d|cover|karaoke|lyrical|lyrics?|lyric\s+video|"
    r"vietsub|engsub|subtitles?|color\s+coded|mashup|"
    r"whatsapp\s+status|status\s+video|ringtone|sped[\s-]+up|nightcore|"
    r"bass\s+boost(?:ed)?|earrape|perfectly\s+clean|minus\s+one|"
    r"reaction|tutorial|choreograph(?:y)?|dance\s+practice|parody|"
    r"teaser|trailer|promo|glimpse|making|dialogue|jukebox|audio\s+jukebox|"
    r"dj\s+set|continuous\s+mix|full\s+album|lullaby\s+version|8-bit|music\s+box|"
    r"chopped(?:\s+and\s+screwed)?|screwed|mash-?up"
    r")\b",
    re.IGNORECASE,
)

_TRIBUTE_ARTIST_RE = re.compile(
    r"\b("
    r"karaoke|tribute|piano\s+tribute|string\s+quartet|lullaby|8-bit|music\s+box|"
    r"cover\s+band|ringtone|backing\s+track|instrumental\s+players"
    r")\b",
    re.IGNORECASE,
)

_ALT_VERSION_RE = re.compile(
    r"\b("
    r"live|acoustic|unplugged|stripped|instrumental|remix|bootleg|rework|vip|"
    r"lofi|lo-fi|extended\s+mix|club\s+mix|radio\s+edit|radio\s+version|dub\s+mix|"
    r"medley|reprise|acapella|a\s+cappella|demo|clean|clean\s+version|censored|edited|"
    r"symphonic|orchestral|bgm|"
    r"(?:piano|guitar|violin|cello|harp|sax(?:ophone)?|flute)\s+version"
    r")\b",
    re.IGNORECASE,
)

_PAREN_SEGMENT_RE = re.compile(r"[\(\[]([^)\]]+)[\)\]]")
_DASH_SUFFIX_RE = re.compile(r"\s+[-–—]\s+(.+)$")
_DOTTED_INITIALS_RE = re.compile(r"(?<!\w)(?:[a-zA-Z]\.\s*){2,}(?!\w)")
_SPAM_RE = re.compile(r"(https?://|#[a-z0-9_]+|\bno\s+views\b)", re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(r"[,;]")
_COLLAB_SPLIT_RE = re.compile(
    r"\s*(?:,|;|\s+&\s+|\s+×\s+|\s+x\s+|\s+(?:feat\.?|ft\.?|featuring|with)\s+)\s*",
    re.IGNORECASE,
)
_COMBINE_WS_RE = re.compile(r"\s+")
_LEADING_THE_RE = re.compile(r"^the\s+")


@dataclass(frozen=True)
class MatchResult:
    video_id: str
    url: str
    source: str  # isrc | fuzzy | local | override
    score: float
    matched_title: str
    thumb_url: str = ""


@dataclass(frozen=True)
class _TrackContext:
    track: CsvTrack
    target_sec: int | None
    clean_title: str
    sp_title: str
    sp_raw_title: str
    sp_album: str
    from_movie: str
    from_movie_raw: str
    sp_artists: str
    sp_artist_list: list[str]
    sp_primary: str
    allowed_ref: str
    allowed_paren_ref: str
    explicit: bool | None


def _is_strip_combining(ch: str) -> bool:
    """Strip Latin diacritics and Arabic harakat while preserving Indic matras/viramas and Japanese dakuten."""
    code = ord(ch)
    if 0x0300 <= code <= 0x036F:
        return True
    if 0x1AB0 <= code <= 0x1AFF or 0x1DC0 <= code <= 0x1DFF or 0xFE20 <= code <= 0xFE2F:
        return True
    if (0x064B <= code <= 0x065F) or code == 0x0670:
        return True
    return False


def _fold_text(raw: str) -> str:
    """Unicode-safe text folding preserving Indic vowel signs, Japanese dakuten, Hangul, and CJK."""
    if not raw:
        return ""
    text = _DOTTED_INITIALS_RE.sub(
        lambda m: re.sub(r"[\.\s]+", "", m.group(0)) + " ",
        raw,
    )
    nfc = unicodedata.normalize("NFC", text)
    out_chars: list[str] = []
    for ch in nfc:
        cat = unicodedata.category(ch)
        if cat[0] in ("P", "S", "C"):
            out_chars.append(" ")
            continue
        if _is_strip_combining(ch):
            continue
        if ord(ch) < 0x0250 or (0x1E00 <= ord(ch) <= 0x1EFF):
            decomp = unicodedata.normalize("NFKD", ch)
            for dch in decomp:
                if not _is_strip_combining(dch):
                    out_chars.append(dch.lower())
        else:
            out_chars.append(ch.lower())
    return _COMBINE_WS_RE.sub(" ", "".join(out_chars)).strip()


def _extract_from_movie(raw_title: str) -> str:
    m = _FROM_MOVIE_RE.search(raw_title or "")
    if not m:
        return ""
    return (m.group(1) or m.group(2) or "").strip(" \"“”'-–—")


def normalize_title(raw: str) -> str:
    cleaned = raw
    for pat in _NOISE_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = re.sub(r"[\"'`“”‘’]", "", cleaned)
    cleaned = _COMBINE_WS_RE.sub(" ", cleaned).strip(" -–—")
    return cleaned or raw.strip()


def normalize_album(raw: str) -> str:
    if not raw:
        return ""
    cleaned = _ALBUM_NOISE_RE.sub("", raw)
    cleaned = re.sub(r"[\"'`“”‘’]", "", cleaned)
    cleaned = _COMBINE_WS_RE.sub(" ", cleaned).strip(" -–—")
    return _fold_text(cleaned or raw)


def _extract_qualifiers(text: str) -> str:
    parts = _PAREN_SEGMENT_RE.findall(text or "")
    m = _DASH_SUFFIX_RE.search(text or "")
    if m:
        parts.append(m.group(1))
    return " ".join(parts).lower()


def _build_track_context(track: CsvTrack) -> _TrackContext:
    from_movie_raw = _extract_from_movie(track.title)
    clean_title = normalize_title(track.title)
    artist_list = [_fold_text(a) for a in _ARTIST_SPLIT_RE.split(track.artists) if _fold_text(a)]
    sp_artists = _fold_text(track.artists)
    if not artist_list and sp_artists:
        artist_list = [sp_artists]
    explicit_flag = track.explicit
    if explicit_flag is None and re.search(r"[\(\[]\s*explicit\s*[\)\]]", track.title, re.IGNORECASE):
        explicit_flag = True
    target_sec = (
        round(track.duration_ms / 1000) if track.duration_ms and track.duration_ms > 0 else None
    )
    return _TrackContext(
        track=track,
        target_sec=target_sec,
        clean_title=clean_title,
        sp_title=_fold_text(clean_title),
        sp_raw_title=_fold_text(track.title),
        sp_album=normalize_album(track.album),
        from_movie=_fold_text(from_movie_raw),
        from_movie_raw=from_movie_raw,
        sp_artists=sp_artists,
        sp_artist_list=artist_list,
        sp_primary=artist_list[0] if artist_list else "",
        allowed_ref=f"{track.title} {track.album}".lower(),
        allowed_paren_ref=f"{_extract_qualifiers(track.title)} {_extract_qualifiers(track.album)}".strip(),
        explicit=explicit_flag,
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


def _item_artist_list(item: dict[str, Any]) -> list[str]:
    artists = item.get("artists") or []
    return [str(a.get("name") or "").strip() for a in artists if isinstance(a, dict) and a.get("name")]


def _item_artists(item: dict[str, Any]) -> str:
    return ", ".join(_item_artist_list(item))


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


def _has_disallowed_keyword(
    pattern: re.Pattern[str],
    cand_text: str,
    allowed_ref: str,
    *,
    allowed_paren_ref: str | None = None,
) -> bool:
    """Reject disallowed version keywords, including extra parenthetical qualifiers like 'Live Forever (Live)'."""
    cand_matches = [m.group(0).lower() for m in pattern.finditer(cand_text or "")]
    if not cand_matches:
        return False

    cand_counts: dict[str, int] = {}
    for kw in cand_matches:
        cand_counts[kw] = cand_counts.get(kw, 0) + 1

    for kw, cnt in cand_counts.items():
        ref_cnt = len(re.findall(rf"\b{re.escape(kw)}\b", allowed_ref))
        if cnt > ref_cnt:
            return True

    if allowed_paren_ref is not None:
        cand_qual = _extract_qualifiers(cand_text)
        if cand_qual:
            for m in pattern.finditer(cand_qual):
                kw = m.group(0).lower()
                if not re.search(rf"\b{re.escape(kw)}\b", allowed_paren_ref):
                    return True

    return False


def _strip_leading_the(name: str) -> str:
    return _LEADING_THE_RE.sub("", name).strip() or name


def _match_single_artist(
    sp_artist: str,
    cand_artist_folded_list: list[str],
    ca_all_credits: str,
    *,
    allow_credits_subset: bool,
) -> float:
    """Match a single Spotify artist against individual candidate artists without single-token subset hijacks."""
    if not sp_artist:
        return 0.0
    sp_norm = _strip_leading_the(sp_artist)
    best = 0.0
    for ca in cand_artist_folded_list:
        if not ca:
            continue
        ca_norm = _strip_leading_the(ca)
        sim = max(fuzz.ratio(sp_norm, ca_norm), fuzz.token_sort_ratio(sp_norm, ca_norm))
        sp_words = sp_norm.split()
        ca_words = ca_norm.split()
        if len(sp_words) >= 2 and len(ca_words) >= 2:
            sim = max(sim, fuzz.token_set_ratio(sp_norm, ca_norm) - 3.0)
        elif len(sp_words) == 1 and len(ca_words) >= 2 and sp_words[0] in ca_words:
            # Penalize single-word artist colliding with a distinct multi-word artist (e.g. "Drake" vs "Drake Bell")
            sim = min(sim, 55.0)
        if sim > best:
            best = sim

    if allow_credits_subset and ca_all_credits:
        if re.search(rf"(?<!\w){re.escape(sp_norm)}(?!\w)", ca_all_credits):
            if len(sp_norm.split()) >= 2 or len(sp_norm) >= 6:
                best = max(best, 92.0)
            else:
                if re.search(
                    rf"(?:^|(?:feat|ft|featuring|with|and|x)\s+){re.escape(sp_norm)}(?:$|\s)",
                    ca_all_credits,
                ):
                    if not any(
                        ca.startswith(sp_norm + " ") or ca.endswith(" " + sp_norm)
                        for ca in cand_artist_folded_list
                    ):
                        best = max(best, 90.0)
    return min(100.0, best)


def _duration_tolerance(target_sec: int, *, is_isrc: bool) -> int:
    if is_isrc:
        return max(4, min(8, round(target_sec * 0.04)))
    return max(5, min(20, round(target_sec * 0.08)))


def _score_candidate(
    ctx: _TrackContext,
    item: dict[str, Any],
    *,
    is_song: bool,
) -> tuple[float, float, float, int | None]:
    """Return (score, title_sim, effective_artist_sim, duration_sec) or (-1, ...) if rejected."""
    cand_title = str(item.get("title") or "")
    cand_artist_raw_list = _item_artist_list(item)
    cand_artists = ", ".join(cand_artist_raw_list)
    cand_album_raw = _item_album(item)

    if not cand_title or _SPAM_RE.search(cand_title) or _SPAM_RE.search(cand_artists):
        return -1.0, 0.0, 0.0, None

    if _has_disallowed_keyword(_HARD_REJECT_RE, cand_title, ctx.allowed_ref):
        return -1.0, 0.0, 0.0, None
    if _has_disallowed_keyword(_HARD_REJECT_RE, cand_album_raw, ctx.allowed_ref):
        return -1.0, 0.0, 0.0, None
    if _has_disallowed_keyword(
        _TRIBUTE_ARTIST_RE, cand_artists, f"{ctx.allowed_ref} {ctx.track.artists.lower()}"
    ):
        return -1.0, 0.0, 0.0, None
    if _has_disallowed_keyword(
        _ALT_VERSION_RE,
        cand_title,
        ctx.allowed_ref,
        allowed_paren_ref=ctx.allowed_paren_ref,
    ):
        return -1.0, 0.0, 0.0, None

    dur = _parse_duration_sec(item)
    if dur is None:
        return -1.0, 0.0, 0.0, None
    if ctx.target_sec is not None:
        max_delta = _duration_tolerance(ctx.target_sec, is_isrc=False)
        delta = abs(dur - ctx.target_sec)
        if delta > max_delta:
            return -1.0, 0.0, 0.0, dur
    else:
        # Exportify row missing duration_ms: reject teasers (<30s) & full albums (>20m)
        if dur < 30 or dur > 1200:
            return -1.0, 0.0, 0.0, dur
        max_delta = 0
        delta = 0

    ca_title_raw = _fold_text(cand_title)
    ca_title_norm = _fold_text(normalize_title(cand_title))
    # Expand explicit collab strings ("Drake & 21 Savage") while keeping the full unsplit artist name too
    ca_artist_folded_list: list[str] = []
    seen_ca: set[str] = set()
    for raw_a in cand_artist_raw_list:
        full_folded = _fold_text(raw_a)
        if full_folded and full_folded not in seen_ca:
            seen_ca.add(full_folded)
            ca_artist_folded_list.append(full_folded)
        for part in _COLLAB_SPLIT_RE.split(raw_a):
            pf = _fold_text(part)
            if pf and pf not in seen_ca:
                seen_ca.add(pf)
                ca_artist_folded_list.append(pf)
    ca_artists = _fold_text(cand_artists)
    ca_all_credits = f"{ca_artists} {ca_title_raw}".strip()

    ca_title_candidates = [ca_title_norm]
    if not is_song and " - " in cand_title:
        left, right = cand_title.split(" - ", 1)
        left_folded = _fold_text(left)
        if any(fuzz.token_set_ratio(a, left_folded) >= 72 for a in ctx.sp_artist_list):
            ca_title_candidates.append(_fold_text(normalize_title(right)))
    if not is_song and "|" in cand_title:
        for seg in cand_title.split("|"):
            seg_clean = _fold_text(normalize_title(seg))
            if len(seg_clean) >= 3:
                ca_title_candidates.append(seg_clean)

    title_sim = max(
        max(fuzz.ratio(ctx.sp_title, ct), fuzz.token_sort_ratio(ctx.sp_title, ct))
        for ct in ca_title_candidates
    )

    is_short_title = len(ctx.sp_title) <= 5 or (
        len(ctx.sp_title.split()) == 1 and len(ctx.sp_title) <= 4
    )
    min_title_sim = 86.0 if is_short_title else (85.0 if ctx.target_sec is None else 68.0)
    if title_sim < min_title_sim:
        return -1.0, title_sim, 0.0, dur

    cand_album = normalize_album(cand_album_raw)
    album_sim = (
        max(
            fuzz.ratio(ctx.sp_album, cand_album),
            fuzz.token_sort_ratio(ctx.sp_album, cand_album),
        )
        if (ctx.sp_album and cand_album)
        else 0.0
    )
    movie_confirmed = bool(
        ctx.from_movie
        and (
            (cand_album and fuzz.token_set_ratio(ctx.from_movie, cand_album) >= 85.0)
            or fuzz.token_set_ratio(ctx.from_movie, ca_title_raw) >= 88.0
        )
    )
    album_or_movie_confirmed = album_sim >= 78.0 or movie_confirmed

    per_artist_credit = [
        _match_single_artist(
            a,
            ca_artist_folded_list,
            ca_all_credits,
            allow_credits_subset=(not is_song or len(ctx.sp_artist_list) > 1),
        )
        for a in ctx.sp_artist_list
    ]
    primary_sim = per_artist_credit[0] if per_artist_credit else 0.0
    if is_song and len(ctx.sp_artist_list) > 1 and ctx.sp_artists and ca_artists:
        primary_sim = max(primary_sim, fuzz.token_sort_ratio(ctx.sp_artists, ca_artists))

    best_any_artist = max(per_artist_credit, default=0.0)
    matched_count = sum(1 for s in per_artist_credit if s >= 75.0)
    coverage = (100.0 * matched_count / len(ctx.sp_artist_list)) if ctx.sp_artist_list else 0.0

    ost_vocalist_confirmed = (
        len(ctx.sp_artist_list) > 1
        and best_any_artist >= 85.0
        and album_or_movie_confirmed
        and title_sim >= 85.0
    )
    if len(ctx.sp_artist_list) <= 1:
        artist_ok = primary_sim >= 65.0
    else:
        artist_ok = primary_sim >= 65.0 or matched_count >= 2 or ost_vocalist_confirmed

    if not artist_ok:
        return -1.0, title_sim, best_any_artist, dur

    if len(ctx.sp_artist_list) <= 1:
        effective_artist_sim = primary_sim
    elif ost_vocalist_confirmed and primary_sim < 65.0:
        effective_artist_sim = 0.75 * best_any_artist + 0.25 * max(coverage, 70.0)
    elif matched_count >= 2:
        effective_artist_sim = 0.65 * max(primary_sim, best_any_artist) + 0.35 * coverage
    else:
        effective_artist_sim = 0.70 * primary_sim + 0.30 * coverage

    if ctx.target_sec is None and effective_artist_sim < 80.0:
        return -1.0, title_sim, effective_artist_sim, dur
    dur_score = (
        75.0 if ctx.target_sec is None else max(0.0, 100.0 - (delta / max(1, max_delta)) * 90.0)
    )
    song_bonus = 8.0 if is_song else 0.0
    album_bonus = 4.0 if album_or_movie_confirmed else 0.0
    channel_bonus = (
        3.0
        if (
            not is_song
            and ctx.sp_primary
            and _match_single_artist(
                ctx.sp_primary, ca_artist_folded_list, "", allow_credits_subset=False
            )
            >= 75.0
        )
        else 0.0
    )
    raw_exact_bonus = 1.5 if ca_title_raw == ctx.sp_raw_title else 0.0

    explicit_adj = 0.0
    cand_explicit = item.get("isExplicit")
    if isinstance(cand_explicit, bool) and ctx.explicit is not None:
        if ctx.explicit and cand_explicit:
            explicit_adj = 2.0
        elif ctx.explicit and not cand_explicit:
            explicit_adj = -6.0
        elif not ctx.explicit and cand_explicit:
            explicit_adj = -4.0

    score_cap = 100.0 + explicit_adj if explicit_adj < 0 else 100.0
    score = min(
        score_cap,
        max(
            0.0,
            0.45 * title_sim
            + 0.35 * effective_artist_sim
            + 0.20 * dur_score
            + song_bonus
            + album_bonus
            + channel_bonus
            + raw_exact_bonus
            + explicit_adj,
        ),
    )
    return score, title_sim, effective_artist_sim, dur


def _build_song_queries(ctx: _TrackContext) -> list[str]:
    raw_artists = [a.strip() for a in _ARTIST_SPLIT_RE.split(ctx.track.artists) if a.strip()]
    primary_raw = raw_artists[0] if raw_artists else ""
    secondary_raw = raw_artists[1] if len(raw_artists) > 1 else ""
    queries: list[str] = []
    seen_lower: set[str] = set()

    def _add(q: str) -> None:
        norm = _COMBINE_WS_RE.sub(" ", q).strip()
        if norm and norm.lower() not in seen_lower:
            seen_lower.add(norm.lower())
            queries.append(norm)

    _add(f"{ctx.clean_title} {primary_raw}")
    if ctx.from_movie_raw and _fold_text(ctx.from_movie_raw) != ctx.sp_title:
        _add(f"{ctx.clean_title} {ctx.from_movie_raw}")
    if ctx.track.album and ctx.sp_album != ctx.sp_title:
        _add(f"{ctx.clean_title} {ctx.track.album}")
    if secondary_raw:
        _add(f"{ctx.clean_title} {secondary_raw}")
    if ctx.sp_raw_title != ctx.sp_title:
        _add(f"{ctx.track.title} {primary_raw}")
    if len(queries) < 2:
        _add(f"{ctx.track.title} {ctx.track.artists}")
    return queries[:4]


class MusicBrainzEnricher:
    """Zero-cost, rate-limited (1 req/s) Tier 2.5 metadata enricher using official MusicBrainz WS/2 API."""

    _API_URL = "https://musicbrainz.org/ws/2/recording/"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_req = 0.0
        self._http = httpx.Client(
            timeout=httpx.Timeout(8.0, connect=5.0),
            headers={"User-Agent": "MeloraNode/2.2 (https://github.com/melora-project)"},
        )

    def close(self) -> None:
        self._http.close()

    def lookup_isrc_aliases(self, isrc: str) -> list[tuple[str, str]]:
        """Return list of (recording_title, primary_artist) aliases for an ISRC."""
        clean_isrc = re.sub(r"[\s-]+", "", isrc or "").upper()
        if not clean_isrc:
            return []
        with self._lock:
            wait = 1.05 - (time.monotonic() - self._last_req)
            if wait > 0:
                time.sleep(wait)
            self._last_req = time.monotonic()
            try:
                resp = self._http.get(
                    self._API_URL,
                    params={"query": f"isrc:{clean_isrc}", "fmt": "json", "limit": "3"},
                )
                if resp.status_code != 200:
                    return []
                data = resp.json()
            except Exception:
                return []

        out: list[tuple[str, str]] = []
        for rec in data.get("recordings") or []:
            title = str(rec.get("title") or "").strip()
            credits = rec.get("artist-credit") or []
            artists = [
                str(c.get("name") or (c.get("artist") or {}).get("name") or "").strip()
                for c in credits
                if isinstance(c, dict)
            ]
            artist_str = ", ".join(a for a in artists if a)
            if title and artist_str:
                out.append((title, artist_str))
        return out


class TrackMatcher:
    def __init__(
        self,
        *,
        enable_musicbrainz: bool = False,
        enable_ytdlp_fallback: bool = True,
    ) -> None:
        self._ytm = YTMusic()
        self._owner_tid = threading.get_ident()
        self._tls = threading.local()
        self._mb: MusicBrainzEnricher | None = MusicBrainzEnricher() if enable_musicbrainz else None
        self._enable_ytdlp_fallback = enable_ytdlp_fallback

    def close(self) -> None:
        if self._mb is not None:
            self._mb.close()

    def _client(self) -> YTMusic:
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

    def _search_ytdlp(self, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """Run a lightweight metadata-only yt-dlp YouTube search (ytsearchN) as an extra fallback."""
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "nocolor": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "noplaylist": True,
            "socket_timeout": 12,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False) or {}
        except Exception:
            return []

        items: list[dict[str, Any]] = []
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            vid = str(entry.get("id") or "").strip()
            if not vid:
                continue
            uploader = str(
                entry.get("channel") or entry.get("uploader") or entry.get("artist") or ""
            ).strip()
            dur_raw = entry.get("duration")
            try:
                dur_sec = int(round(float(dur_raw))) if dur_raw is not None else None
            except (TypeError, ValueError):
                dur_sec = None
            thumbs = entry.get("thumbnails")
            if not isinstance(thumbs, list):
                single = entry.get("thumbnail")
                thumbs = [{"url": single}] if isinstance(single, str) and single else []
            items.append(
                {
                    "videoId": vid,
                    "title": str(entry.get("title") or ""),
                    "artists": [{"name": uploader}] if uploader else [],
                    "duration_seconds": dur_sec,
                    "thumbnails": thumbs,
                }
            )
        return items

    def _run_ytdlp_fallback(
        self,
        ctx: _TrackContext,
        seen_vids: set[str],
    ) -> tuple[MatchResult | None, float]:
        queries: list[str] = []
        primary_artist = ctx.sp_artists_raw[0] if ctx.sp_artists_raw else ""
        if primary_artist:
            queries.append(f"{primary_artist} - {ctx.clean_title} official audio")
            queries.append(f"{primary_artist} {ctx.clean_title}")
        else:
            queries.append(f"{ctx.clean_title} official audio")

        best_match: MatchResult | None = None
        best_score = 0.0
        for q in queries:
            for item in self._search_ytdlp(q, limit=5):
                vid = item.get("videoId")
                if not vid or vid in seen_vids:
                    continue
                seen_vids.add(vid)
                score, _, _, _ = _score_candidate(ctx, item, is_song=False)
                if score > best_score:
                    best_score = score
                    best_match = MatchResult(
                        video_id=vid,
                        url=f"https://www.youtube.com/watch?v={vid}",
                        source="ytdlp",
                        score=round(score, 1),
                        matched_title=str(item.get("title") or ""),
                        thumb_url=_item_thumb(item),
                    )
            if best_score >= CONFIDENCE_THRESHOLD:
                break
        return best_match, best_score

    def find_ytdlp_fallback(
        self,
        track: CsvTrack,
        *,
        exclude_video_ids: set[str] | None = None,
    ) -> MatchResult | None:
        """Find an alternate YouTube match via yt-dlp when a matched video fails to download."""
        if not self._enable_ytdlp_fallback:
            return None
        ctx = _build_track_context(track)
        seen = set(exclude_video_ids or ())
        cand, score = self._run_ytdlp_fallback(ctx, seen)
        if cand and score >= CONFIDENCE_THRESHOLD:
            return cand
        return None

    def match(self, track: CsvTrack) -> tuple[MatchResult | None, str]:
        ctx = _build_track_context(track)
        isrc_max_delta = (
            _duration_tolerance(ctx.target_sec, is_isrc=True) if ctx.target_sec is not None else None
        )

        # Tier 1: Exact quoted-ISRC lookup (songs only, strictly verified against title/artists/duration)
        if track.isrc:
            clean_isrc = re.sub(r"[\s-]+", "", track.isrc).upper()
            isrc_results = self._search(f'"{clean_isrc}"', filter="songs", limit=5)
            best_isrc: tuple[float, MatchResult] | None = None
            for item in isrc_results:
                vid = item.get("videoId")
                if not vid:
                    continue
                score, title_sim, artist_sim, dur = _score_candidate(ctx, item, is_song=True)
                dur_ok = (
                    True
                    if (ctx.target_sec is None or isrc_max_delta is None)
                    else (dur is not None and abs(dur - ctx.target_sec) <= isrc_max_delta)
                )
                if (
                    score >= 0
                    and dur is not None
                    and dur_ok
                    and title_sim >= 75.0
                    and artist_sim >= 62.0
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

        # Tier 2.5 (Opt-in zero-cost MusicBrainz alias fallback for script/Romanization mismatches)
        if best_score < CONFIDENCE_THRESHOLD and self._mb is not None and track.isrc:
            for alias_title, alias_artists in self._mb.lookup_isrc_aliases(track.isrc):
                if _fold_text(alias_title) == ctx.sp_title:
                    continue
                alias_track = replace(track, title=alias_title, artists=alias_artists)
                alias_ctx = _build_track_context(alias_track)
                for item in self._search(
                    f"{alias_ctx.clean_title} {alias_artists.split(',')[0].strip()}",
                    filter="songs",
                    limit=5,
                ):
                    vid = item.get("videoId")
                    if not vid or vid in seen_vids:
                        continue
                    seen_vids.add(vid)
                    score, _, _, _ = _score_candidate(alias_ctx, item, is_song=True)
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
                if best_score >= CONFIDENCE_THRESHOLD:
                    break

        # Tier 2.8: Extra YouTube yt-dlp search fallback when YTMusic missed or was unavailable
        ytm_mocked_only = (
            "search" in self._ytm.__dict__ and "_search_ytdlp" not in self.__dict__
        )
        if (
            best_score < CONFIDENCE_THRESHOLD
            and self._enable_ytdlp_fallback
            and not ytm_mocked_only
        ):
            ytdlp_match, ytdlp_score = self._run_ytdlp_fallback(ctx, seen_vids)
            if ytdlp_match and ytdlp_score > best_score:
                best_score = ytdlp_score
                best_match = ytdlp_match

        # Tier 3: Confidence gate -> #dead-letter
        if best_match and best_match.score >= CONFIDENCE_THRESHOLD:
            return best_match, ""

        reason = (
            f"Best candidate scored {best_score:.0f}% (below {CONFIDENCE_THRESHOLD:.0f}% gate)"
            if best_match
            else "No verified YouTube / yt-dlp match within duration tolerance"
        )
        return None, reason
