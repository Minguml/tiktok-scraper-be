"""Replies are fetched by the backend, since pytok's own reply fetch gives up silently."""

import asyncio

import pytest

from backend.fetch_replies import COMMENTS_URL, REPLIES_URL, fetch_replies


class FakeApi:
    def __init__(self, replies, has_comment_template=True):
        self.replies = replies
        self.cache = {"api/comment/list": {"aid": "1988", "aweme_id": "v", "count": "20"}} if has_comment_template else {}
        self.requests = []

    @staticmethod
    def _key(url):
        return url.split("tiktok.com/")[1].strip("/")

    def get_cached_api_params(self, url):
        return self.cache.get(self._key(url))

    def cache_api_params(self, url, params):
        self.cache[self._key(url)] = params

    async def make_request(self, url, params):
        assert url == REPLIES_URL
        self.requests.append(params)
        start, n = params["cursor"], params["count"]
        page = self.replies[start:start + n]
        return {"status_code": 0, "comments": page, "cursor": start + len(page),
                "has_more": 1 if start + n < len(self.replies) else 0}


class FakePyTok:
    def __init__(self, api):
        self.tiktok_api = api

    async def request_delay(self):
        pass


class FakeVideo:
    id = "v1"

    def __init__(self, api):
        self.parent = FakePyTok(api)


def replies(n):
    return [{"cid": f"r{i}", "text": "hi"} for i in range(n)]


def run(coro):
    return asyncio.run(coro)


def test_fetches_missing_replies_with_copied_template():
    api = FakeApi(replies(3))
    got = run(fetch_replies(FakeVideo(api), {"cid": "c1", "aweme_id": "v1", "reply_comment_total": 3}, most=10))
    assert [r["cid"] for r in got] == ["r0", "r1", "r2"]
    assert "aweme_id" not in api.cache["api/comment/list/reply"]
    assert api.requests[0]["comment_id"] == "c1" and api.requests[0]["item_id"] == "v1"


def test_pages_and_stops_at_the_limit():
    api = FakeApi(replies(120))
    got = run(fetch_replies(FakeVideo(api), {"cid": "c1", "reply_comment_total": 120,
                                             "reply_comment": [{"cid": "r0"}]}, most=70))
    assert len(got) == 70
    assert [p["cursor"] for p in api.requests] == [1, 51]


def test_no_request_when_tiktok_sent_them_all():
    api = FakeApi([])
    comment = {"cid": "c1", "reply_comment_total": 1, "reply_comment": [{"cid": "r0"}]}
    assert len(run(fetch_replies(FakeVideo(api), comment, most=10))) == 1
    assert api.requests == []


def test_error_is_raised_not_swallowed():
    api = FakeApi(replies(2), has_comment_template=False)
    with pytest.raises(RuntimeError):
        run(fetch_replies(FakeVideo(api), {"cid": "c1", "reply_comment_total": 2}, most=10))
