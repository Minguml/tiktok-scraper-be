"""Re-login from the web app: the queue pauses for it and carries on after."""

import asyncio
import threading
import time

from fastapi.testclient import TestClient

import backend.main as main
from backend.account import LoginManager
from backend.worker import JobRunner

from conftest import FakeSession, FakeVideo, raw_video
from test_jobs import wait_for


class FakeLogin:
    """Stands in for the browser login; blocks until the test lets it finish."""

    def __init__(self, fail: Exception | None = None):
        self.release = threading.Event()
        self.started = threading.Event()
        self.fail = fail
        self.calls = []

    async def __call__(self, manual: bool, timeout: int) -> str:
        self.calls.append((manual, timeout))
        self.started.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        if self.fail:
            raise self.fail
        return "shop_handle"


def make_client(session: FakeSession, login: FakeLogin, opened: list | None = None):
    opened = opened if opened is not None else []

    async def open_session():
        opened.append("open")

        async def close():
            opened.append("close")

        return session, close

    async def read_account():
        return {"username": "me@example.com", "handle": "shop_handle", "active": True, "in_use": False,
                "error": None, "last_used": None, "has_cookies": True}

    main.make_runner = lambda: JobRunner(open_session=open_session, on_start=None)
    main.make_login_manager = lambda runner: LoginManager(runner, login=login, read_account=read_account)
    return TestClient(main.app)


def wait_login(client, states=("succeeded", "failed", "cancelled"), timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        body = client.get("/account").json()
        if body["login"]["state"] in states:
            return body
        time.sleep(0.02)
    raise AssertionError(f"login stuck: {body}")


def test_login_pauses_running_job_and_it_carries_on_after():
    session = FakeSession([FakeVideo(raw_video(str(i), desc="kho")) for i in range(30)], delay=0.02)
    login = FakeLogin()
    opened = []
    with make_client(session, login, opened) as client:
        job = client.post("/jobs", json={"source": "keyword", "query": "kho", "include_comments": False}).json()
        wait_for(client, job["id"], statuses=("running",))
        time.sleep(0.1)

        r = client.post("/account/login", json={"manual": True})
        assert r.status_code == 202
        assert login.started.wait(2)
        body = wait_login(client, states=("running",))
        assert body["jobs_suspended"] is True
        assert body["login"]["manual"] is True

        # The job went back in line and the browser was closed, freeing the account.
        held = client.get(f"/jobs/{job['id']}").json()
        assert held["status"] == "queued"
        assert opened[-1] == "close"
        assert client.get("/health").json()["logging_in"] is True

        # A job added during the login waits for it.
        later = client.post("/jobs", json={"source": "keyword", "query": "kho", "include_comments": False}).json()
        time.sleep(0.1)
        assert client.get(f"/jobs/{later['id']}").json()["status"] == "queued"

        login.release.set()
        body = wait_login(client)
        assert body["login"]["state"] == "succeeded"
        assert "@shop_handle" in body["login"]["message"]
        assert body["jobs_suspended"] is False
        assert login.calls == [(True, 600)]

        done = wait_for(client, job["id"], statuses=("done",))
        assert done["matched"] == 30
        wait_for(client, later["id"], statuses=("done",))


def test_login_while_idle_and_second_login_is_refused():
    login = FakeLogin()
    with make_client(FakeSession([]), login) as client:
        assert client.post("/account/login", json={}).status_code == 202
        assert login.started.wait(2)
        assert client.post("/account/login", json={}).status_code == 409
        login.release.set()
        body = wait_login(client)
        assert body["login"]["state"] == "succeeded"
        assert login.calls == [(False, 300)]
        assert body["account"]["handle"] == "shop_handle"
        assert "password" not in body["account"]


def test_failed_login_reports_why_and_reopens_the_queue():
    login = FakeLogin(fail=RuntimeError("captcha"))
    session = FakeSession([FakeVideo(raw_video("1", desc="kho"))])
    with make_client(session, login) as client:
        client.post("/account/login", json={})
        assert login.started.wait(2)
        job = client.post("/jobs", json={"source": "keyword", "query": "kho", "include_comments": False}).json()
        login.release.set()
        body = wait_login(client)
        assert body["login"]["state"] == "failed"
        assert "captcha" in body["login"]["message"]
        assert body["jobs_suspended"] is False
        assert wait_for(client, job["id"])["status"] == "done"


def test_cancel_login():
    login = FakeLogin()
    with make_client(FakeSession([]), login) as client:
        assert client.post("/account/login/cancel").status_code == 409
        client.post("/account/login", json={})
        assert login.started.wait(2)
        r = client.post("/account/login/cancel")
        assert r.status_code == 200
        body = r.json()
        assert body["login"]["state"] == "cancelled"
        assert body["jobs_suspended"] is False


def test_pausing_a_job_held_by_the_login():
    session = FakeSession([FakeVideo(raw_video(str(i), desc="kho")) for i in range(30)], delay=0.02)
    login = FakeLogin()
    with make_client(session, login) as client:
        job = client.post("/jobs", json={"source": "keyword", "query": "kho", "include_comments": False}).json()
        wait_for(client, job["id"], statuses=("running",))
        client.post("/account/login", json={})
        wait_login(client, states=("running",))
        assert client.post(f"/jobs/{job['id']}/pause").status_code == 200
        login.release.set()
        wait_login(client)
        time.sleep(0.2)
        assert client.get(f"/jobs/{job['id']}").json()["status"] == "paused"
