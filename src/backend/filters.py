"""
Decides whether a scraped video matches a job's filter.

TikTok's own search is relevance-ranked and loose, so every video it returns is
checked again here before it is saved.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional


def normalize(text: str) -> str:
    """Lowercase and strip Vietnamese (and other) accents: "Thuốc Đắt" -> "thuoc dat".

    KEYWORD MATCHING RULE: matching ignores accents and letter case, so a filter
    typed without accents still finds accented captions and the other way round.
    To make accents count again, return `text.casefold()` here instead. Every
    match in this file goes through this function, so that is the only change.
    """
    # đ/Đ is its own letter, not d + a combining mark, so NFD leaves it alone.
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return stripped.casefold()


_WORD = re.compile(r"\w+", re.UNICODE)


def words(text: str) -> list[str]:
    return _WORD.findall(normalize(text))


def _squash(text: str) -> str:
    """normalize() and keep only letters and digits: "Buymed.com" -> "buymedcom"."""
    return "".join(c for c in normalize(text) if c.isalnum())


@dataclass
class VideoFilter:
    keywords: str = ""
    match_caption: bool = True
    match_hashtags: bool = True
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    min_views: Optional[int] = None
    # Hashtag jobs set this to the job's hashtag (without "#"). Empty = no check.
    required_hashtag: str = ""

    def __post_init__(self) -> None:
        self._words = words(self.keywords)
        self._tag = _squash(self.required_hashtag.lstrip("#"))

    def hashtag_match(self, video: dict) -> bool:
        """
        HASHTAG JOB RULE: TikTok's hashtag page mixes in videos that do not carry
        the hashtag, so a hashtag job keeps a video only if:
          - one of its hashtags IS the job's hashtag (whole tag, case and accents
            ignored: #BuyMed counts for "buymed", #caythongbuymed2026 does not); or
          - it was posted by the brand's own account: the author's username or
            display name, with accents, case, dots, spaces and symbols removed,
            contains the hashtag ("buymed.com" -> "buymedcom" contains "buymed").
        The account rule is a name match, so a fan account such as "buymed_fan"
        also passes. To drop the account exception, delete the `author` lines.
        To let hashtags that only contain the tag count, use `self._tag in t`.
        """
        if not self._tag:
            return True
        if any(_squash(t) == self._tag for t in video.get("hashtags") or []):
            return True
        author = video.get("author") or {}
        names = (author.get("uniqueId") or "", author.get("nickname") or "")
        return any(self._tag in _squash(n) for n in names)

    def keywords_match(self, caption: str, hashtags: list[str]) -> bool:
        """
        KEYWORD MATCHING RULE: every word of the filter must appear (AND, not OR),
        in any order, in the fields switched on for the job:
          - caption: as a whole word, so "an" does not match "bán";
          - hashtags: anywhere inside a hashtag name, because hashtags glue words
            together ("#vieclambinhduong" matches "binh duong").
        Each field is a per-job toggle (match_caption / match_hashtags, both on by
        default). With both off, or no keywords, every video passes this check.

        To match ANY word instead of all of them, change `all(` to `any(` below.
        To match only whole hashtags, change the hashtag test to `w in tags`.
        """
        if not self._words:
            return True
        if not (self.match_caption or self.match_hashtags):
            return True

        caption_words = set(words(caption)) if self.match_caption else set()
        tags = [normalize(t) for t in hashtags] if self.match_hashtags else []

        def found(w: str) -> bool:
            return w in caption_words or any(w in tag for tag in tags)

        return all(found(w) for w in self._words)

    def matches(self, video: dict) -> bool:
        """`video` is a trimmed item from trim.trim_video()."""
        if self.min_views is not None and (video.get("stats", {}).get("playCount") or 0) < self.min_views:
            return False

        created = video.get("createTime")
        if created and (self.date_from or self.date_to):
            # Dates are compared in this computer's time zone.
            day = datetime.fromtimestamp(int(created)).date()
            if self.date_from and day < self.date_from:
                return False
            if self.date_to and day > self.date_to:
                return False

        if not self.hashtag_match(video):
            return False

        return self.keywords_match(video.get("desc") or "", video.get("hashtags") or [])
