"""Adding a TikTok account from the web app, against a real pytok pool in a temp folder."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from pytok.accounts import AccountsPool, db as pytok_db

import backend.main as main
from backend import config
from backend.account import AccountError, LoginManager, NewAccount, pytok_add, read_pool_account
from backend.worker import JobRunner

from conftest import FakeSession
from test_account import wait_login

SECRET = "hunter2-very-secret"


@pytest.fixture(autouse=True)
def pool(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTOK_HOME", str(tmp_path))
    monkeypatch.setattr(config, "ACCOUNT", None)
    # pytok shares one lock per process, but each test here has its own event loop.
    monkeypatch.setattr(pytok_db, "_lock", asyncio.Lock())
    return AccountsPool()


def signing_in(fail: BaseException | None = None):
    async def sign_in(pool, username, manual, timeout):
        if fail:
            raise fail
        await pool.update_cookies(username, [{"name": "sessionid", "value": "x"}])
        await pool.set_active(username, True)
        return "handle"

    return sign_in


def usernames(pool):
    return sorted(a.username for a in asyncio.run(pool.get(None)))


def add(username, password=SECRET, manual=False, fail=None):
    return asyncio.run(pytok_add(NewAccount(username, password, manual), 300, sign_in=signing_in(fail)))


def test_add_to_an_empty_pool(pool):
    assert asyncio.run(read_pool_account()) is None
    assert add("me@example.com") == "handle"
    row = asyncio.run(read_pool_account())
    assert row["username"] == "me@example.com" and row["active"] and row["has_password"]
    assert SECRET not in str(row)


def test_signing_in_by_hand_stores_no_password(pool):
    add("me@example.com", password=None, manual=True)
    assert asyncio.run(read_pool_account())["has_password"] is False


@pytest.mark.parametrize("fail", [RuntimeError("captcha"), asyncio.CancelledError()])
def test_failed_or_cancelled_add_leaves_the_pool_as_it_was(pool, fail):
    with pytest.raises(type(fail)):
        add("typo@example.com", fail=fail)
    assert usernames(pool) == []
    add("old@example.com")
    with pytest.raises(type(fail)):
        add("new@example.com", fail=fail)
    assert usernames(pool) == ["old@example.com"]
    assert asyncio.run(read_pool_account())["active"]


def test_new_account_replaces_the_old_one(pool):
    add("old@example.com")
    add("new@example.com")
    assert usernames(pool) == ["new@example.com"]


def test_adding_the_same_account_changes_its_password_only_if_it_signs_in(pool):
    add("me@example.com", password="old")
    with pytest.raises(RuntimeError):
        add("ME@example.com", password="wrong", fail=RuntimeError())
    assert asyncio.run(pool.get("me@example.com")).password == "old"
    add("ME@example.com", password="new")
    assert usernames(pool) == ["me@example.com"]
    assert asyncio.run(pool.get("me@example.com")).password == "new"


def test_leftover_that_never_signed_in_is_ignored_and_then_removed(pool):
    add("me@example.com")
    asyncio.run(pool.add_account("leftover@example.com", password="x"))
    assert asyncio.run(read_pool_account())["username"] == "me@example.com"
    add("new@example.com")
    assert usernames(pool) == ["new@example.com"]


def test_pool_with_several_accounts_is_left_alone(pool, monkeypatch):
    for name in ("a@example.com", "b@example.com"):
        asyncio.run(pool.add_account(name, cookies=[{"name": "sessionid", "value": "x"}]))
    with pytest.raises(AccountError, match="more than one"):
        add("c@example.com")
    monkeypatch.setattr(config, "ACCOUNT", "a@example.com")
    with pytest.raises(AccountError, match="TT_BACKEND_ACCOUNT"):
        add("c@example.com")
    add("a@example.com")
    assert usernames(pool) == ["a@example.com", "b@example.com"]


@pytest.fixture
def client(monkeypatch):
    async def open_session():
        async def close():
            pass

        return FakeSession([]), close

    calls = []

    async def fake_sign_in(pool, username, manual, timeout):
        calls.append((username, manual, timeout))
        return await signing_in()(pool, username, manual, timeout)

    async def login(manual, timeout):
        calls.append(("login", manual, timeout))
        return "handle"

    async def add_(new, timeout):
        return await pytok_add(new, timeout, sign_in=fake_sign_in)

    monkeypatch.setattr(main, "make_runner", lambda: JobRunner(open_session=open_session, on_start=None))
    monkeypatch.setattr(main, "make_login_manager", lambda r: LoginManager(r, login=login, add=add_))
    with TestClient(main.app) as c:
        c.calls = calls
        yield c


def test_endpoint_adds_and_never_returns_the_password(client, caplog):
    assert client.get("/account").json()["account"] is None
    r = client.post("/account", json={"username": " me@example.com ", "password": SECRET})
    assert r.status_code == 202 and SECRET not in r.text
    assert r.json()["login"]["adding"] is True
    body = wait_login(client)
    assert body["login"]["state"] == "succeeded", body
    assert body["account"]["username"] == "me@example.com"
    assert SECRET not in str(body) and SECRET not in caplog.text
    assert client.calls == [("me@example.com", False, 300)]


def test_relogin_without_a_saved_password_goes_by_hand(client):
    client.post("/account", json={"username": "me@example.com", "password": "ignored", "manual": True})
    assert wait_login(client)["account"]["has_password"] is False
    client.post("/account/login", json={"manual": False})
    assert wait_login(client)["login"]["manual"] is True
    assert client.calls[-1] == ("login", True, 600)


@pytest.mark.parametrize("body", [
    {"username": "me@example.com"},
    {"username": "x' OR '1'='1", "password": SECRET},
    {"password": SECRET},
    {"username": "me@example.com", "password": SECRET * 50},
])
def test_bad_input_is_refused_without_echoing_the_password(client, body):
    r = client.post("/account", json=body)
    assert r.status_code == 422
    assert SECRET not in r.text
    assert client.calls == []


def test_cancelling_closes_the_tiktok_window(pool, monkeypatch):
    """pytok leaves its browser open when a login is cancelled while it waits."""
    from pytok import tiktok

    from backend.account import _sign_in

    closed = []

    class FakePyTok:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            await asyncio.sleep(60)

        async def __aexit__(self, *exc):
            await self.shutdown()

        async def shutdown(self):
            closed.append(True)

    monkeypatch.setattr(tiktok, "PyTok", FakePyTok)

    async def go():
        await pool.add_account("me@example.com")
        task = asyncio.create_task(_sign_in(pool, "me@example.com", True, 600))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (await pool.get("me@example.com")).in_use

    asyncio.run(go())
    assert closed
