"""The first video of a job: pytok stops after one screen of comments, the backend carries on."""

import asyncio

from backend import db, worker
from backend.fetch_comments import more_comments
from backend.fetch_replies import COMMENTS_URL
from backend.trim import trim_video

from conftest import raw_video


def top(cid):
    return {"cid": cid, "text": "hi", "create_time": 1, "reply_comment_total": 0, "user": {"unique_id": "u"}}


class FakeApi:
    """TikTok's comment list: `total` top-level comments, paged by offset cursor."""

    def __init__(self, total, has_template=False):
        self.all = [top(f"c{i}") for i in range(total)]
        self.cache = {"api/comment/list": {"aid": "1988"}} if has_template else {}
        self.requests = []

    def get_cached_api_params(self, url):
        return self.cache.get(url.split("tiktok.com/")[1].strip("/"))

    async def make_request(self, url, params):
        assert url == COMMENTS_URL
        self.requests.append(params)
        start, n = params["cursor"], params["count"]
        page = self.all[start:start + n]
        return {"status_code": 0, "comments": page, "cursor": start + len(page),
                "has_more": 1 if start + n < len(self.all) else 0}


class FakePyTok:
    def __init__(self, api):
        self.tiktok_api = api

    async def request_delay(self):
        pass


class FirstScreenVideo:
    """Like pytok with no template yet: yields the first `screen` comments, then stops.
    Opening the page is what captures the template."""

    id = "v1"

    def __init__(self, api, screen=20):
        self.parent = FakePyTok(api)
        self.screen = screen

    async def comments(self, count=200, batch_size=100, fetch_replies=True):
        self.parent.tiktok_api.cache["api/comment/list"] = {"aid": "1988"}
        for c in self.parent.tiktok_api.all[: min(self.screen, count)]:
            yield c


def test_more_comments_skips_seen_and_pages_to_the_end():
    api = FakeApi(45, has_template=True)
    video = FirstScreenVideo(api)

    async def collect():
        return [c["cid"] async for c in more_comments(video, 17, {"c17", "c18"})]

    got = asyncio.run(collect())
    assert got == [f"c{i}" for i in range(19, 45)]
    assert [p["cursor"] for p in api.requests] == [17, 37]


def save(video, limit):
    job = db.create_job("hashtag", "cooking", {})
    db.save_video(job["id"], trim_video(raw_video("v1", comments=429)))
    runner = worker.JobRunner.__new__(worker.JobRunner)
    return asyncio.run(runner._save_comments(video, "v1", limit))


def test_first_video_gets_more_than_one_screen():
    api = FakeApi(429)
    saved, problem = save(FirstScreenVideo(api, screen=17), 100)
    assert problem is None and saved == 100
    assert api.requests[0]["cursor"] == 17


def test_no_extra_request_when_pytok_already_had_the_template():
    api = FakeApi(5, has_template=True)
    saved, _ = save(FirstScreenVideo(api), 100)
    assert saved == 5 and api.requests == []
