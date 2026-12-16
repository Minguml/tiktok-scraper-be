"""
Fetch the replies to a TikTok comment.

Why this isn't left to pytok: pytok calls TikTok's API by reusing the query
parameters of a request TikTok's own web page made earlier ("templates", one
per endpoint). The page fetches the comment list on its own, so that template
exists. It only fetches replies when someone clicks "View replies", so the
reply template never exists in a scrape, and pytok's reply fetch gives up
without an error. The result was every comment saved with none of its replies.

The reply endpoint takes the same page parameters as the comment list, so
the comment list template is copied for it when it's missing. Errors are
raised, not swallowed, so the job can say when replies are missing.
"""

from typing import Any

COMMENTS_URL = "https://www.tiktok.com/api/comment/list/"
REPLIES_URL = "https://www.tiktok.com/api/comment/list/reply/"
# Comment-list parameters that mean something else, or nothing, for replies.
_NOT_FOR_REPLIES = ("aweme_id", "cursor", "count")
PAGE_SIZE = 50


def _ensure_reply_template(api: Any) -> None:
    if api.get_cached_api_params(REPLIES_URL) is not None:
        return
    base = api.get_cached_api_params(COMMENTS_URL)
    if base is None:
        raise RuntimeError("TikTok's comment request hasn't been seen yet, so replies can't be requested")
    api.cache_api_params(REPLIES_URL, {k: v for k, v in base.items() if k not in _NOT_FOR_REPLIES})


async def fetch_replies(video: Any, comment: dict, most: int) -> list[dict]:
    """
    Up to `most` replies to `comment`, oldest first: those TikTok sent with the
    comment, then the rest from the reply endpoint.
    """
    replies = list(comment.get("reply_comment") or [])
    total = comment.get("reply_comment_total") or 0
    want = min(total, most)
    if len(replies) >= want:
        return replies[:most]

    pytok = video.parent
    api = pytok.tiktok_api
    _ensure_reply_template(api)

    seen = {r.get("cid") for r in replies}
    cursor = len(replies)
    while len(replies) < want:
        res = await api.make_request(
            url=REPLIES_URL,
            params={
                "item_id": comment.get("aweme_id") or video.id,
                "comment_id": comment["cid"],
                "count": min(PAGE_SIZE, want - len(replies)),
                "cursor": cursor,
                "from_page": "video",
                "root_referer": "https://www.tiktok.com/",
            },
        )
        if not res:
            raise RuntimeError("TikTok sent an empty reply list")
        if res.get("type") == "verify":
            raise RuntimeError("TikTok asked for a captcha while loading replies")
        status = res.get("status_code") or 0
        if status != 0:
            raise RuntimeError(f"TikTok refused the replies: {status} {res.get('status_msg') or ''}".strip())

        batch = [r for r in res.get("comments") or [] if r.get("cid") not in seen]
        seen.update(r.get("cid") for r in batch)
        replies.extend(batch)
        if res.get("has_more") != 1 or not batch:
            break
        cursor = res.get("cursor") or cursor + len(batch)
        await pytok.request_delay()
    return replies[:most]
