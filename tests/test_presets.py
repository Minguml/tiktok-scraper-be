"""Presets: named settings for the new-job form."""

import pytest

from backend import db

from conftest import FakeSession
from test_jobs import make_client

SETTINGS = {
    "source": "hashtag", "query": "#reviewphim", "keywords": "phim hay", "match_caption": False,
    "match_hashtags": True, "date_from": "2026-11-01", "date_to": None, "min_views": 1000,
    "max_videos": 300, "max_results": None, "include_comments": True, "comment_limit": 50, "ask_claude": True,
}


@pytest.fixture
def client():
    with make_client(FakeSession([])) as c:
        yield c


def save(client, name, settings=SETTINGS):
    return client.post("/presets", json={"name": name, "settings": settings})


def test_preset_keeps_every_setting_and_starts_no_job(client):
    r = save(client, "  Phim   review ")
    assert r.status_code == 201
    assert r.json()["name"] == "Phim review"
    assert r.json()["settings"] == SETTINGS
    assert client.get("/presets").json() == [r.json()]
    assert client.get("/jobs").json() == []


def test_preset_survives_a_restart(client):
    save(client, "a")
    db.close()
    db.init_db()
    assert [p["name"] for p in client.get("/presets").json()] == ["a"]


def test_empty_search_and_limits_stay_empty(client):
    s = save(client, "filter only", {"source": "keyword"}).json()["settings"]
    assert s["query"] == ""
    assert s["max_videos"] is None and s["comment_limit"] is None and s["keywords"] is None


def test_update_rename_and_delete(client):
    p = save(client, "one").json()
    r = client.put(f"/presets/{p['id']}", json={"name": "One", "settings": {**SETTINGS, "min_views": 5}})
    assert r.status_code == 200
    assert (r.json()["id"], r.json()["name"], r.json()["settings"]["min_views"]) == (p["id"], "One", 5)
    assert client.delete(f"/presets/{p['id']}").status_code == 200
    assert client.get("/presets").json() == []
    assert client.delete(f"/presets/{p['id']}").status_code == 404
    assert client.put(f"/presets/{p['id']}", json={"name": "x", "settings": SETTINGS}).status_code == 404


def test_names_are_unique_ignoring_case(client):
    save(client, "Đồ ăn")
    other = save(client, "other").json()
    assert save(client, "đồ ĂN").status_code == 409
    assert client.put(f"/presets/{other['id']}", json={"name": "đồ ăn", "settings": SETTINGS}).status_code == 409


@pytest.mark.parametrize("name, change", [
    ("  ", {}),
    ("x", {"max_videos": 0}),
    ("x", {"comment_limit": 5001}),
    ("x", {"source": "user"}),
    ("x", {"date_from": "2026-12-02", "date_to": "2026-12-01"}),
])
def test_bad_presets_are_refused(client, name, change):
    assert save(client, name, {**SETTINGS, **change}).status_code == 422
    assert client.get("/presets").json() == []


def test_jobs_still_need_a_search_term_and_get_the_default_limits(client):
    assert client.post("/jobs", json={"source": "keyword", "query": " "}).status_code == 422
    assert client.post("/jobs", json={"source": "hashtag", "query": "#"}).status_code == 422
    params = client.post("/jobs", json={"source": "keyword", "query": "kho"}).json()["params"]
    assert (params["max_videos"], params["comment_limit"]) == (200, 100)
