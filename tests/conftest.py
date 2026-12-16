"""
Tests never touch TikTok: the worker gets a fake session that serves canned
videos and comments, so they run without a browser or an account.
"""

import asyncio
import os
import tempfile

# Settings must be in place before the app modules read them.
_tmp = tempfile.mkdtemp(prefix="tt-backend-test-")
os.environ["TT_BACKEND_DATA_DIR"] = _tmp
os.environ["TT_BACKEND_ALLOW_REMOTE"] = "1"
os.environ["TT_BACKEND_ALLOWED_HOSTS"] = "testserver,localhost"
os.environ.pop("TT_BACKEND_API_TOKEN", None)

import pytest  # noqa: E402

from backend import db  # noqa: E402


def raw_video(vid, desc="", tags=(), views=1000, created=1786968886, comments=0, author="someone"):
    return {
        "id": vid,
        "desc": desc,
        "createTime": created,
        "textLanguage": "vi",
        "textExtra": [{"hashtagName": t} for t in tags],
        "author": {"uniqueId": author, "nickname": "Nick", "signature": "", "verified": False},
        "stats": {"playCount": views, "diggCount": 1, "commentCount": comments, "shareCount": 0, "collectCount": 0},
        "video": {"huge": "x" * 100},
        "music": {"title": "song"},
    }


def raw_comment(cid, replies=0):
    return {
        "cid": cid,
        "text": f"comment {cid}",
        "create_time": 1,
        "digg_count": 0,
        "reply_comment_total": replies,
        "user": {"unique_id": "u" + cid, "nickname": "N"},
        "reply_comment": [
            {"cid": f"{cid}-r{i}", "text": "reply", "create_time": 2, "user": {"unique_id": "r"}} for i in range(replies)
        ],
    }


class FakeVideo:
    def __init__(self, raw, comments=None):
        self.raw = raw
        self._comments = comments or []

    async def info(self):
        return self.raw

    async def comments(self, count=200, batch_size=100, fetch_replies=True):
        for i, c in enumerate(self._comments):
            if count is not None and i >= count:
                return
            yield c


class FakeListing:
    def __init__(self, videos, delay=0.0):
        self.videos_ = videos
        self.delay = delay

    async def videos(self, count=30, **kwargs):
        for i, v in enumerate(self.videos_):
            if count is not None and i >= count:
                return
            if self.delay:
                await asyncio.sleep(self.delay)
            yield v


class FakeSession:
    def __init__(self, videos, delay=0.0):
        self.videos = videos
        self.delay = delay
        self.calls = []

    def search(self, term):
        self.calls.append(("search", term))
        return FakeListing(self.videos, self.delay)

    def hashtag(self, name):
        self.calls.append(("hashtag", name))
        return FakeListing(self.videos, self.delay)


@pytest.fixture(autouse=True)
def fresh_db():
    db.close()
    if os.path.exists(db.config.DB_PATH):
        os.remove(db.config.DB_PATH)
    for suffix in ("-wal", "-shm"):
        p = str(db.config.DB_PATH) + suffix
        if os.path.exists(p):
            os.remove(p)
    db.init_db()
    yield
    db.close()
