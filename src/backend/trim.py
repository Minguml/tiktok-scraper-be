"""
Cut pytok's raw video and comment dicts down to the text fields we keep.
Media URLs, covers, the video block and other bulky fields are dropped.
"""

from typing import Any, Optional


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def video_link(unique_id: str, video_id: str) -> str:
    return f"https://www.tiktok.com/@{unique_id}/video/{video_id}"


def trim_video(raw: dict) -> dict:
    author = raw.get("author") or {}
    # statsV2 holds strings but is present on more responses; prefer stats.
    stats = raw.get("stats") or raw.get("statsV2") or {}
    poi = raw.get("poi") or None
    music = raw.get("music") or {}
    video_id = str(raw.get("id", ""))
    unique_id = author.get("uniqueId", "")

    return {
        "id": video_id,
        "desc": raw.get("desc") or "",
        "createTime": _int(raw.get("createTime")),
        "textLanguage": raw.get("textLanguage"),
        "hashtags": [t["hashtagName"] for t in raw.get("textExtra") or [] if t.get("hashtagName")],
        "author": {
            "uniqueId": unique_id,
            "nickname": author.get("nickname"),
            "signature": author.get("signature"),
            "verified": bool(author.get("verified")),
        },
        "stats": {
            "playCount": _int(stats.get("playCount")),
            "diggCount": _int(stats.get("diggCount")),
            "commentCount": _int(stats.get("commentCount")),
            "shareCount": _int(stats.get("shareCount")),
            "collectCount": _int(stats.get("collectCount")),
        },
        "poi": {"name": poi.get("name"), "address": poi.get("address"), "city": poi.get("city")} if poi else None,
        "music": music.get("title"),
        "link": video_link(unique_id, video_id),
    }


def trim_comment(raw: dict, video_id: str, parent_cid: Optional[str] = None) -> dict:
    user = raw.get("user") or {}
    return {
        "cid": str(raw["cid"]) if raw.get("cid") else "",  # empty = not saved
        "video_id": video_id,
        "parent_cid": parent_cid,
        "text": raw.get("text") or "",
        "create_time": _int(raw.get("create_time")),
        "digg_count": _int(raw.get("digg_count")),
        "reply_total": _int(raw.get("reply_comment_total")),
        "author_unique_id": user.get("unique_id"),
        "author_nickname": user.get("nickname"),
    }
