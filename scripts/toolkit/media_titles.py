"""Generic media filename normalization and episode/season parsing (pure functions)."""

from __future__ import annotations

import os
import re
from functools import lru_cache
from typing import Optional
import unicodedata

RE_YEAR_BRACKETS = re.compile(r"[\(\[]\s*(19\d\d|20\d\d)\s*[\)\]]")
RE_YEAR_TRAILING = re.compile(r"(?<=\w)\s+(19\d\d|20\d\d)\b")
RE_NON_ALPHANUM = re.compile(r"[^\w\s]")
RE_WHITESPACE = re.compile(r"\s+")
RE_TAG_PATTERN = re.compile(
    r"[\s._\-]+(?:\(?(?:19\d\d|20\d\d)\)?|[Ss]\d{1,2}(?:[Ee]\d{1,2})?|[Ee]\d{1,2}|"
    r"2160p|1080p|720p|480p|4k|uhd|hdr|hdr10|hevc|h265|x265|h264|x264|"
    r"web[\-_]?dl|webrip|bluray|bdrip|dvdrip|hdtv|german|dl|repack)(?=[\s._\-]|$)",
    re.IGNORECASE,
)
RE_WORDS_AND_DIGITS = re.compile(r"\b[a-zA-Z0-9]+\b")
RE_SEASON_EPISODE = re.compile(r"[Ss]0*(\d+)[Ee]0*(\d+)")
RE_MULTI_EPISODE = re.compile(
    r"[Ss]0*(\d+)[Ee]0*(\d+)(?:[._\-\s]*[Ee]0*(\d+)|-0*(\d{1,2})(?=$|[._\-\s\]\)]))",
    re.IGNORECASE,
)
RE_FILE_EXTENSION = re.compile(
    r"\.(mkv|mp4|avi|ts|m2ts|iso|vob|m4v|mov|wmv|nfo|srt|ass|sub)$",
    re.IGNORECASE,
)

ROMAN_NUMERALS: dict[str, int] = {
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5,
    "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10,
}


@lru_cache(maxsize=2048)
def normalize_title(name: Optional[str]) -> str:
    """Normalize a media title or filename for matching (strips diacritics, year, punctuation)."""
    if not name:
        return ""
    raw = str(name).strip()
    if "/" in raw or "\\" in raw:
        raw = os.path.basename(raw.rstrip("/\\"))
    raw = RE_FILE_EXTENSION.sub("", raw)
    raw = "".join(c for c in unicodedata.normalize("NFD", raw) if unicodedata.category(c) != "Mn")

    clean = raw.lower().replace("·", "")
    for ch in (":", "-", ".", "_"):
        clean = clean.replace(ch, " ")

    clean = RE_YEAR_BRACKETS.sub(" ", clean)
    clean = RE_YEAR_TRAILING.sub(" ", clean)
    clean = RE_NON_ALPHANUM.sub(" ", clean)
    result = RE_WHITESPACE.sub(" ", clean).strip()

    if not result:
        fallback = RE_NON_ALPHANUM.sub(" ", raw.lower()).strip()
        result = RE_WHITESPACE.sub(" ", fallback).strip()
    return result


@lru_cache(maxsize=2048)
def extract_canonical_title(raw_name: Optional[str]) -> str:
    """Truncate filename at the first year, episode marker, or technical format token."""
    if not raw_name:
        return ""
    base = os.path.basename(str(raw_name).rstrip("/\\"))
    parts = RE_TAG_PATTERN.split(base, maxsplit=1)
    return parts[0].strip() if (parts and parts[0].strip()) else base


@lru_cache(maxsize=2048)
def extract_title_number_tokens(text: Optional[str]) -> tuple[int, ...]:
    """Extract arabic and roman numeral tokens in order to keep sequels distinct."""
    if not text:
        return ()
    tokens: list[int] = []
    for word in RE_WORDS_AND_DIGITS.findall(text.lower()):
        if word in ROMAN_NUMERALS:
            tokens.append(ROMAN_NUMERALS[word])
        elif word.isdigit():
            tokens.append(int(word))
    return tuple(tokens)


def matches_title(target: Optional[str], candidate: Optional[str]) -> bool:
    """Compare two titles/filenames while preserving numeric sequel distinctions."""
    if not target or not candidate:
        return False
    nt = normalize_title(target)
    nc = normalize_title(candidate)
    if not nt or not nc:
        return False

    target_canon = normalize_title(extract_canonical_title(target))
    cand_canon = normalize_title(extract_canonical_title(candidate))

    if extract_title_number_tokens(target_canon or nt) != extract_title_number_tokens(cand_canon or nc):
        return False

    if nt == nc or nt.replace(" ", "") == nc.replace(" ", ""):
        return True
    if target_canon and cand_canon and target_canon == cand_canon:
        return True
    if target_canon and target_canon == nc:
        return True
    if cand_canon and cand_canon == nt:
        return True

    if len(nt) <= 4 or len(nc) <= 4:
        return False

    pattern_t = r"\b" + re.escape(nt) + r"\b"
    pattern_c = r"\b" + re.escape(nc) + r"\b"
    if re.search(pattern_t, nc, re.IGNORECASE) or re.search(pattern_c, nt, re.IGNORECASE):
        return min(len(nt), len(nc)) / max(len(nt), len(nc)) >= 0.60
    return False


def season_episode_from_text(text: Optional[str]) -> Optional[tuple[int, int]]:
    """Parse (season, episode) from SxxEyy notation."""
    if not text:
        return None
    m = RE_SEASON_EPISODE.search(text)
    return (int(m.group(1)), int(m.group(2))) if m else None


def is_multi_episode_text(text: Optional[str]) -> bool:
    """Return True for filenames/titles mentioning multiple distinct episodes (e.g. S01E01E02, S01E01-E02, S01E01-02, S01E01.S02E01)."""
    if not text:
        return False
    raw = str(text)
    for m in RE_MULTI_EPISODE.finditer(raw):
        first = int(m.group(2))
        second_raw = m.group(3) or m.group(4)
        if second_raw is not None and int(second_raw) != first:
            return True
    distinct_se = {(int(s), int(e)) for s, e in RE_SEASON_EPISODE.findall(raw)}
    return len(distinct_se) > 1


def filename_mentions_season(filename: str, season: int) -> bool:
    """Detect S01 / Season 1 / Season.1 / Staffel 1 markers in a filename."""
    return bool(
        re.search(r"[Ss]0*" + str(season) + r"([Ee]|\b)", filename)
        or re.search(rf"\bseason[\s._-]*0*{season}\b", filename, re.IGNORECASE)
        or re.search(rf"\bstaffel[\s._-]*0*{season}\b", filename, re.IGNORECASE)
    )


def filename_mentions_episode(filename: str, season: int, episode: int) -> bool:
    """Detect SxxEyy, multi-episode markers (SxxE01E02), or season-scoped Eyy."""
    seasons = [int(s) for s in re.findall(r"(?<![A-Za-z0-9])[Ss]0*(\d+)", filename)]
    if seasons and season not in seasons:
        return False
    chunks = re.findall(r"(?:[Ss]0*\d+(?:[._\-\s]*[Ee]0*\d+)+|\b[Ee]0*\d+)", filename)
    if chunks:
        eps = [int(e) for chunk in chunks for e in re.findall(r"[Ee]0*(\d+)", chunk)]
        return episode in eps
    return bool(re.search(rf"(?<![A-Za-z0-9])[Ss]0*{season}\b", filename))


def series_aliases(item: dict[str, object]) -> set[str]:
    """Collect title, originalTitle, cleanTitle, and alternateTitles strings from an *arr item."""
    aliases: set[str] = set()
    for field in ("title", "originalTitle", "cleanTitle"):
        val = item.get(field)
        if isinstance(val, str) and val.strip():
            aliases.add(val.strip())
    alt_titles = item.get("alternateTitles")
    if isinstance(alt_titles, list):
        for alt in alt_titles:
            if isinstance(alt, dict):
                val = alt.get("title")
                if isinstance(val, str) and val.strip():
                    aliases.add(val.strip())
    return aliases
