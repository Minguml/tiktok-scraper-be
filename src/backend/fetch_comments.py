"""
Finish a video's comment list when pytok stops after the first screen.

Why: pytok pages through comments by copying a comment request that TikTok's
own page made earlier (a "template", see fetch_replies.py). On the first video
of a job no such request has been seen yet, so pytok falls back to reading
what the page loaded by itself, about one screen (~20 comments), and then
stops without an error. Opening that page is what captures the template, so
by the time pytok stops, the rest can be requested the normal way. This
module does that: it carries on from where pytok stopped.
"""

from typing import Any, AsyncIterator, Optional

from .fetch_replies import COMMENTS_URL

PAGE_SIZE = 20  # what TikTok's own page asks for


def comment_api(video: Any) -> Optional[Any]:
    """pytok's API helper behind a video, or None (e.g. a test double without one)."""
    return getattr(getattr(video, "parent", None), "tiktok_api", None)


def has_comment_template(video: Any) -> bool:
    api = comment_api(video)
    return api is not None and api.get_cached_api_params(COMMENTS_URL) is not None


async def more_comments(video: Any, cursor: int, seen: set) -> AsyncIterator[dict]:
    """
    Top-level comments of `video` from `cursor` (how many top-level comments
    were already read) to the end, skipping any whose cid is in `seen`.
    Errors are raised, not swallowed, so the job can say comments are missing.
    """
    pytok = video.parent
    api = pytok.tiktok_api
    while True:
        res = await api.make_request(
            url=COMMENTS_URL,
            params={
                "aweme_id": video.id,
                "count": PAGE_SIZE,
                "cursor": cursor,
                "from_page": "video",
                "root_referer": "https://www.tiktok.com/",
            },
        )
        if not res:
            raise RuntimeError("TikTok sent an empty comment list")
        if res.get("type") == "verify":
            raise RuntimeError("TikTok asked for a captcha while loading comments")
        status = res.get("status_code") or 0
        if status != 0:
            raise RuntimeError(f"TikTok refused the comments: {status} {res.get('status_msg') or ''}".strip())

        page = res.get("comments") or []
        for c in page:
            if c.get("cid") not in seen:
                seen.add(c.get("cid"))
                yield c
        if res.get("has_more") != 1 or not page:
            return
        cursor = res.get("cursor") or cursor + len(page)
        await pytok.request_delay()
