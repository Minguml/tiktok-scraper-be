import time

from backend import db

from conftest import FakeSession, FakeVideo, raw_comment, raw_video
from test_jobs import make_client, wait_for


def comment(cid, text, created, replies=()):
    """A raw comment with chosen text, time and replies (each reply is (cid, text, created))."""
    return {
        "cid": cid,
        "text": text,
        "create_time": created,
        "digg_count": 3,
        "reply_comment_total": len(replies),
        "user": {"unique_id": "u" + cid, "nickname": "N"},
        "reply_comment": [
            {"cid": r, "text": t, "create_time": c, "user": {"unique_id": "r" + r}} for r, t, c in replies
        ],
    }


def run_job(client, **body):
    job = client.post("/jobs", json={"source": "keyword", "query": "kho", **body}).json()
    return wait_for(client, job["id"])


def two_videos():
    return FakeSession([
        FakeVideo(raw_video("1", desc="kho", comments=2, author="alice"), [
            comment("b", "Giá bao nhiêu vậy", 20),
            comment("a", "Kho ở đâu", 10, replies=[("a2", "ở Bình Dương", 12), ("a1", "inbox nhé", 11)]),
        ]),
        FakeVideo(raw_video("2", desc="kho", comments=1, author="bob"), [comment("c", "kho đẹp quá", 5)]),
    ])


def test_video_comments_are_paged_with_replies():
    with make_client(two_videos()) as client:
        run_job(client)
        page = client.get("/videos/1/comments?limit=1").json()
        assert page["total"] == 2 and page["total_with_replies"] == 4
        assert [c["cid"] for c in page["items"]] == ["a"]
        assert [r["cid"] for r in page["items"][0]["replies"]] == ["a1", "a2"]
        assert page["items"][0]["replies"][0]["parent_cid"] == "a"

        page2 = client.get("/videos/1/comments?offset=1&limit=1").json()
        assert [c["cid"] for c in page2["items"]] == ["b"] and page2["items"][0]["replies"] == []

        assert client.get("/videos/nope/comments").status_code == 404


def test_job_comments_flat_list_in_order():
    with make_client(two_videos()) as client:
        job = run_job(client)
        assert job["comments"] == 5
        data = client.get(f"/jobs/{job['id']}/comments").json()
        assert data["total"] == 5
        # Videos in the order found; in each, top-level comments by time, replies right after their parent.
        assert [c["cid"] for c in data["items"]] == ["a", "a1", "a2", "b", "c"]
        assert data["items"][0]["video_link"] == "https://www.tiktok.com/@alice/video/1"

        page = client.get(f"/jobs/{job['id']}/comments?offset=3&limit=1").json()
        assert [c["cid"] for c in page["items"]] == ["b"] and page["total"] == 5

        one = client.get(f"/jobs/{job['id']}/comments?video_id=2").json()
        assert [c["cid"] for c in one["items"]] == ["c"]

        assert client.get("/jobs/999/comments").status_code == 404


def test_job_comment_search_ignores_accents_and_needs_every_word():
    with make_client(two_videos()) as client:
        job = run_job(client)
        found = client.get(f"/jobs/{job['id']}/comments", params={"q": "BINH duong"}).json()
        assert [c["cid"] for c in found["items"]] == ["a2"]
        found = client.get(f"/jobs/{job['id']}/comments", params={"q": "kho"}).json()
        assert [c["cid"] for c in found["items"]] == ["a", "c"]
        found = client.get(f"/jobs/{job['id']}/comments", params={"q": "kho dep"}).json()
        assert [c["cid"] for c in found["items"]] == ["c"]
        # LIKE wildcards in the search are taken literally.
        assert client.get(f"/jobs/{job['id']}/comments", params={"q": "_"}).json()["total"] == 0


def test_comment_export_csv_and_json():
    with make_client(two_videos()) as client:
        job = run_job(client)
        r = client.get(f"/jobs/{job['id']}/comments/export?format=csv")
        assert r.headers["content-disposition"].endswith('tiktok-job-%d-comments.csv"' % job["id"])
        lines = r.content.decode("utf-8").splitlines()
        assert lines[0] == "﻿video_id,video_link,cid,parent_cid,create_time,author,nickname,text,digg_count,reply_total"
        assert len(lines) == 6 and "ở Bình Dương" in lines[3]

        data = client.get(f"/jobs/{job['id']}/comments/export", params={"q": "inbox"}).json()
        assert [c["cid"] for c in data["comments"]] == ["a1"]


def test_comments_are_not_fetched_when_box_is_unticked():
    with make_client(two_videos()) as client:
        job = run_job(client, include_comments=False)
        assert job["comments"] == 0
        assert client.get(f"/jobs/{job['id']}/comments").json()["total"] == 0
        assert client.get("/videos/1").json()["comments_fetched_at"] is None


def test_comment_refresh_keeps_one_row_per_comment():
    session = FakeSession([FakeVideo(raw_video("1", desc="kho", comments=1), [raw_comment("a", replies=1)])])
    with make_client(session) as client:
        first = run_job(client)
        session.videos = [FakeVideo(raw_video("1", desc="kho", comments=1),
                                    [{**raw_comment("a", replies=1), "digg_count": 42}])]
        second = run_job(client)
        assert first["comments"] == second["comments"] == 2
        assert db.conn().execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
        assert client.get("/videos/1/comments").json()["items"][0]["digg_count"] == 42
        # Both jobs show the shared video's comments.
        assert client.get(f"/jobs/{first['id']}/comments").json()["total"] == 2


def test_comments_without_id_are_skipped():
    bad = {**raw_comment("x"), "cid": None}
    session = FakeSession([FakeVideo(raw_video("1", desc="kho", comments=2), [bad, raw_comment("ok")])])
    with make_client(session) as client:
        job = run_job(client)
        assert job["comments"] == 1
        assert [c["cid"] for c in client.get("/videos/1/comments").json()["items"]] == ["ok"]


class SlowCommentVideo(FakeVideo):
    """Blocks in its comment fetch until `release` is set, so the job can be paused there."""

    started = False
    release = False

    async def comments(self, count=200, batch_size=100, fetch_replies=True):
        import asyncio

        SlowCommentVideo.started = True
        while not SlowCommentVideo.release:
            await asyncio.sleep(0.01)
        for c in self._comments:
            yield c


def test_resumed_job_fetches_comments_it_was_paused_on():
    SlowCommentVideo.started = SlowCommentVideo.release = False
    session = FakeSession([SlowCommentVideo(raw_video("1", desc="kho", comments=1), [raw_comment("a")])])
    with make_client(session) as client:
        job = client.post("/jobs", json={"source": "keyword", "query": "kho"}).json()
        end = time.time() + 5
        while not SlowCommentVideo.started and time.time() < end:
            time.sleep(0.01)
        assert client.post(f"/jobs/{job['id']}/pause").status_code == 200
        paused = wait_for(client, job["id"], statuses=("paused",))
        assert paused["matched"] == 1 and paused["comments"] == 0
        assert client.get("/videos/1").json()["comments_fetched_at"] is None

        SlowCommentVideo.release = True
        client.post(f"/jobs/{job['id']}/resume")
        done = wait_for(client, job["id"], statuses=("done",))
        assert done["comments"] == 1
        assert client.get("/videos/1").json()["comments_fetched_at"] is not None


def test_old_database_gets_the_new_column():
    db.close()
    import os
    import sqlite3

    os.remove(db.config.DB_PATH)
    old = sqlite3.connect(db.config.DB_PATH)
    old.execute("CREATE TABLE videos (id TEXT PRIMARY KEY, author_unique_id TEXT, create_time INTEGER, "
                "play_count INTEGER, data TEXT NOT NULL, first_seen_at REAL NOT NULL, updated_at REAL NOT NULL)")
    old.commit()
    old.close()
    db.init_db()
    cols = {r["name"] for r in db.conn().execute("PRAGMA table_info(videos)")}
    assert "comments_fetched_at" in cols


class BrokenCommentsVideo(FakeVideo):
    async def comments(self, count=200, batch_size=100, fetch_replies=True):
        raise RuntimeError("TikTok sent no comments")
        yield  # pragma: no cover


def test_failed_comment_fetch_is_noted_on_the_job():
    from test_jobs import make_client, wait_for

    session = FakeSession([
        BrokenCommentsVideo(raw_video("1", desc="kho", comments=8)),
        FakeVideo(raw_video("2", desc="kho", comments=1), [raw_comment("a")]),
    ])
    with make_client(session) as client:
        job = client.post("/jobs", json={"source": "keyword", "query": "kho"}).json()
        done = wait_for(client, job["id"])
        assert done["status"] == "done"
        assert done["comments"] == 1
        assert "1 video" in done["error"] and "TikTok sent no comments" in done["error"]
        assert client.get("/videos/1").json()["comments_fetched_at"] is None
