import time

from fastapi.testclient import TestClient

import backend.main as main
from backend import db
from backend.worker import JobRunner

from conftest import FakeSession, FakeVideo, raw_comment, raw_video


def make_client(session: FakeSession) -> TestClient:
    async def open_session():
        async def close():
            pass

        return session, close

    main.make_runner = lambda: JobRunner(open_session=open_session, on_start=None)
    return TestClient(main.app)


def wait_for(client, job_id, statuses=("done", "failed", "cancelled", "paused"), timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get(f"/jobs/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job stuck: {job}")


def test_keyword_job_filters_and_saves_comments():
    session = FakeSession([
        FakeVideo(raw_video("1", desc="Nhân viên kho", views=5000, comments=3),
                  [raw_comment("a", replies=2), raw_comment("b", replies=5), raw_comment("c")]),
        FakeVideo(raw_video("2", desc="nhân viên văn phòng", views=9000)),
        FakeVideo(raw_video("3", desc="kho nhân viên", views=10)),
    ])
    with make_client(session) as client:
        r = client.post("/jobs", json={"source": "keyword", "query": "nhan vien kho", "min_views": 100,
                                       "comment_limit": 5})
        assert r.status_code == 202
        job = wait_for(client, r.json()["id"])
        assert job["status"] == "done"
        assert job["scanned"] == 3
        assert job["matched"] == 1
        # Limit 5 counts replies: a, a-r0, a-r1, b, b-r0.
        assert job["comments"] == 5
        assert session.calls == [("search", "nhan vien kho")]

        videos = client.get(f"/jobs/{job['id']}/videos").json()
        assert [v["id"] for v in videos["items"]] == ["1"]
        detail = client.get("/videos/1").json()
        assert [c["cid"] for c in detail["comments"]] == ["a", "b"]
        assert [r["cid"] for r in detail["comments"][0]["replies"]] == ["a-r0", "a-r1"]


def test_hashtag_job_without_keywords_keeps_everything_and_skips_comments():
    session = FakeSession([FakeVideo(raw_video(str(i), comments=4), [raw_comment("x")]) for i in range(4)])
    with make_client(session) as client:
        r = client.post("/jobs", json={"source": "hashtag", "query": "#khovan", "include_comments": False})
        job = wait_for(client, r.json()["id"])
        assert job["matched"] == 4 and job["comments"] == 0
        assert session.calls == [("hashtag", "khovan")]


def test_same_video_in_two_jobs_is_stored_once():
    session = FakeSession([FakeVideo(raw_video("7", desc="kho"))])
    with make_client(session) as client:
        a = client.post("/jobs", json={"source": "keyword", "query": "kho", "include_comments": False}).json()
        wait_for(client, a["id"])
        session.videos = [FakeVideo(raw_video("7", desc="kho", views=99999))]
        b = client.post("/jobs", json={"source": "keyword", "query": "kho", "include_comments": False}).json()
        wait_for(client, b["id"])
        assert db.conn().execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 1
        assert client.get("/videos/7").json()["stats"]["playCount"] == 99999

        client.delete(f"/jobs/{a['id']}")
        assert client.get("/videos/7").status_code == 200
        client.delete(f"/jobs/{b['id']}")
        assert client.get("/videos/7").status_code == 404


def test_pause_then_resume_skips_saved_videos():
    session = FakeSession([FakeVideo(raw_video(str(i), desc="kho")) for i in range(30)], delay=0.02)
    with make_client(session) as client:
        job = client.post("/jobs", json={"source": "keyword", "query": "kho", "include_comments": False}).json()
        wait_for(client, job["id"], statuses=("running",))
        time.sleep(0.15)
        assert client.post(f"/jobs/{job['id']}/pause").status_code == 200
        paused = wait_for(client, job["id"], statuses=("paused",))
        assert 0 < paused["matched"] < 30

        assert client.post(f"/jobs/{job['id']}/resume").status_code == 200
        done = wait_for(client, job["id"], statuses=("done",))
        assert done["matched"] == 30
        assert client.get(f"/jobs/{job['id']}/videos?limit=100").json()["total"] == 30


def test_cancel_queued_job():
    session = FakeSession([FakeVideo(raw_video(str(i), desc="kho")) for i in range(20)], delay=0.02)
    with make_client(session) as client:
        first = client.post("/jobs", json={"source": "keyword", "query": "kho"}).json()
        second = client.post("/jobs", json={"source": "keyword", "query": "kho"}).json()
        assert client.post(f"/jobs/{second['id']}/cancel").status_code == 200
        wait_for(client, first["id"], statuses=("done",))
        assert client.get(f"/jobs/{second['id']}").json()["status"] == "cancelled"


def test_csv_export_has_bom_and_rows():
    session = FakeSession([FakeVideo(raw_video("1", desc="Kho thuốc", tags=["kho"]))])
    with make_client(session) as client:
        job = client.post("/jobs", json={"source": "keyword", "query": "kho", "include_comments": False}).json()
        wait_for(client, job["id"])
        text = client.get(f"/jobs/{job['id']}/export?format=csv").content.decode("utf-8")
        assert text.startswith("﻿id,link")
        assert "Kho thuốc" in text and "#kho" in text


def test_validation():
    with make_client(FakeSession([])) as client:
        assert client.post("/jobs", json={"source": "hashtag", "query": "#"}).status_code == 422
        assert client.post("/jobs", json={"source": "keyword", "query": "x",
                                          "date_from": "2026-02-01", "date_to": "2026-01-01"}).status_code == 422
