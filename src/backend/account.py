"""
The TikTok account the worker scrapes with: adding it and signing it in from the web app.

There is one account. Adding another one replaces it. When TikTok expires the
session, jobs fail until the account signs in again. LoginManager does what
used to take a backend restart and the pytok CLI:

1. Suspend the job queue: the running job goes back to "queued", the browser
   closes and the account is released, so the login can take the account.
2. Open a visible camoufox window on the account's profile and sign in, either
   with the stored password or by hand (for a captcha the solver can't read).
3. Mark the account active and reopen the queue, so the held job carries on.

Only one login runs at a time. Its progress is kept in memory and read with
GET /account; the frontend polls it while a login runs.
"""

import asyncio
import contextlib
import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Literal, Optional

from . import config
from .worker import JobRunner

log = logging.getLogger(__name__)

LoginState = Literal["idle", "pausing", "running", "succeeded", "failed", "cancelled"]

# Seconds to wait for the sign-in, as in `pytok.accounts.cli login`.
LOGIN_TIMEOUT = 300
MANUAL_LOGIN_TIMEOUT = 600


class AccountError(RuntimeError):
    pass


@dataclass
class LoginStatus:
    state: LoginState = "idle"
    manual: bool = False
    # A new account is being added, rather than the current one signed in again.
    adding: bool = False
    message: Optional[str] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    # The time the login gives up, so the page can show how long is left.
    deadline: Optional[float] = None


@dataclass
class NewAccount:
    username: str
    # None when signing in by hand: nothing is stored then.
    password: Optional[str] = field(default=None, repr=False)
    manual: bool = False


# ---------------------------------------------------------------- pytok side


def _signed_in_before(account: Any) -> bool:
    return bool(account.cookies or account.user_id)


def _pick(accounts: list) -> Optional[Any]:
    """
    The account the worker uses: TT_BACKEND_ACCOUNT, or the pool's only account.
    One that never signed in (left by a crash while adding it) doesn't count
    next to one that did. None if there is no account.
    """
    if config.ACCOUNT:
        return _find(accounts, config.ACCOUNT)
    candidates = [a for a in accounts if _signed_in_before(a)] or accounts
    if len(candidates) > 1:
        raise AccountError(
            "The pytok pool has more than one account. Set TT_BACKEND_ACCOUNT in backend/.env "
            "to the one this app should use."
        )
    return candidates[0] if candidates else None


def _find(accounts: list, username: str) -> Optional[Any]:
    # pytok compares usernames without case.
    return next((a for a in accounts if a.username.lower() == username.lower()), None)


async def read_pool_account() -> Optional[dict]:
    """The account's row from the pytok pool, without secrets. None if there is no account."""
    from pytok.accounts import AccountsPool

    a = _pick(await AccountsPool().get(None))
    if a is None:
        return None
    return {
        "username": a.username,
        "handle": a.unique_id,
        "active": bool(a.active),
        "in_use": bool(a.in_use),
        "error": a.error_msg,
        "last_used": a.last_used.timestamp() if a.last_used else None,
        "has_cookies": bool(a.cookies),
        "has_password": bool(a.password),
    }


async def _sign_in(pool: Any, username: str, manual: bool, timeout: int) -> str:
    """
    Sign the account in from scratch in a visible browser, as
    `pytok.accounts.cli login --force-relogin [--manual-login]` does.
    Returns the TikTok handle it signed in as.
    """
    from pytok.tiktok import PyTok

    # The worker has closed its browser, so a leftover in_use flag is stale.
    await pool.release_account(username)
    account = await pool.get_account(username)
    if account is None:
        raise AccountError(f"Account {username} is not in the pytok pool")
    try:
        # force_relogin drops the expired session first, so TikTok shows a real sign-in
        # form instead of pytok trusting cookies that no longer work.
        api = PyTok(account=account, accounts_pool=pool, headless=False, force_relogin=True,
                    manual_login=manual, login_timeout=timeout)
        try:
            async with api:
                ident = await api._get_logged_in_identity()
        except asyncio.CancelledError:
            # pytok closes the browser when a login fails, but not when it is cancelled.
            # A window left open would also keep the profile locked for the next try.
            await api.shutdown()
            raise
    finally:
        await pool.release_account(username)
    # pytok marks the account active when it saves the new cookies; make sure of it,
    # since a login that got this far is one the worker can use.
    await pool.set_active(username, True, None)
    handle = (ident or {}).get("unique_id") or account.unique_id
    return handle or username


async def pytok_login(manual: bool, timeout: int) -> str:
    """Sign the pool's account in again."""
    from pytok.accounts import AccountsPool

    pool = AccountsPool()
    account = _pick(await pool.get(None))
    if account is None:
        raise AccountError("There is no TikTok account yet. Add one first.")
    return await _sign_in(pool, account.username, manual, timeout)


async def pytok_add(new: NewAccount, timeout: int, sign_in: Callable[..., Awaitable[str]] = _sign_in) -> str:
    """
    Add an account to the pytok pool and sign it in. It takes the place of the
    current account, which is removed only once the new one is signed in; if the
    sign-in fails or is cancelled, the pool goes back to how it was.
    """
    from pytok.accounts import AccountsPool

    if config.ACCOUNT and config.ACCOUNT.lower() != new.username.lower():
        raise AccountError(
            f"TT_BACKEND_ACCOUNT in backend/.env is set to {config.ACCOUNT}. Clear it and restart "
            "the backend to use a different account."
        )
    pool = AccountsPool()
    accounts = await pool.get(None)
    _pick(accounts)  # Refuses a pool with several accounts: which one to replace is unclear.

    existing = _find(accounts, new.username)
    username = existing.username if existing else new.username
    if existing is None:
        await pool.add_account(username=username, password=new.password)
    elif new.password:
        await _set_password(pool, username, new.password)
    try:
        handle = await sign_in(pool, username, new.manual, timeout)
    except BaseException:
        if existing is None:
            await pool.delete_account(username)
        elif new.password:
            await _set_password(pool, username, existing.password)
        raise

    # With TT_BACKEND_ACCOUNT set, other accounts in the pool are there on purpose.
    others = [a.username for a in accounts if a.username != username]
    if others and not config.ACCOUNT:
        await pool.delete_account(others)
    return handle


async def _set_password(pool: Any, username: str, password: Optional[str]) -> None:
    account = await pool.get(username)
    account.password = password
    await pool.save(account)


# ---------------------------------------------------------------- manager


class LoginManager:
    def __init__(
        self,
        runner: JobRunner,
        login: Callable[[bool, int], Awaitable[str]] = pytok_login,
        read_account: Callable[[], Awaitable[Optional[dict]]] = read_pool_account,
        add: Callable[[NewAccount, int], Awaitable[str]] = pytok_add,
    ) -> None:
        self._runner = runner
        self._login = login
        self._read_account = read_account
        self._add = add
        self._task: Optional[asyncio.Task] = None
        self.status = LoginStatus()

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    async def snapshot(self) -> dict:
        try:
            account = await self._read_account()
            account_error = None
        except AccountError as ex:
            account, account_error = None, str(ex)
        except Exception as ex:
            log.warning("Could not read the pytok pool", exc_info=True)
            account, account_error = None, f"{type(ex).__name__}: {ex}"
        return {
            "account": account,
            "account_error": account_error,
            "login": asdict(self.status),
            "jobs_suspended": self._runner.suspended,
        }

    def start(self, manual: bool, new: Optional[NewAccount] = None) -> bool:
        """
        Start a login in the background: of `new`, which is added to the pool, or
        of the current account. False if one is already running.
        """
        if self.busy:
            return False
        self.status = LoginStatus(state="pausing", manual=manual, adding=new is not None, started_at=time.time(),
                                  message="Pausing the running job and closing the scraping browser…")
        self._task = asyncio.create_task(self._run(manual, new), name="tiktok-login")
        return True

    async def cancel(self) -> bool:
        if not self.busy:
            return False
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        return True

    async def stop(self) -> None:
        await self.cancel()

    async def _run(self, manual: bool, new: Optional[NewAccount]) -> None:
        s = self.status
        try:
            if new is None and not manual and await self._no_saved_password():
                manual = s.manual = True
            timeout = MANUAL_LOGIN_TIMEOUT if manual else LOGIN_TIMEOUT
            await self._runner.suspend()
            s.state = "running"
            s.deadline = time.time() + timeout
            s.message = (
                "A TikTok window is open on the computer running the backend. Sign in there and "
                "solve any captcha." if manual else
                "Signing in with the password in a TikTok window on the backend's computer. "
                "If a captcha appears, solve it there."
            )
            handle = await asyncio.wait_for(
                self._add(new, timeout) if new else self._login(manual, timeout), timeout + 60)
            s.state = "succeeded"
            s.message = f"Signed in as @{handle}. Jobs carry on."
        except asyncio.CancelledError:
            s.state = "cancelled"
            s.message = ("Login cancelled. The account was not added." if new else
                         "Login cancelled. Jobs carry on with the old session.")
            raise
        except asyncio.TimeoutError:
            s.state = "failed"
            s.message = "The login took too long and was stopped. Try again."
        except Exception as ex:
            log.exception("TikTok login failed")
            s.state = "failed"
            s.message = _failure_message(ex, manual)
        finally:
            s.finished_at = time.time()
            s.deadline = None
            self._runner.resume_queue()

    async def _no_saved_password(self) -> bool:
        with contextlib.suppress(Exception):  # The login itself reports an unreadable pool.
            account = await self._read_account()
            return account is not None and account.get("has_password") is False
        return False


def _failure_message(ex: Exception, manual: bool) -> str:
    text = f"{type(ex).__name__}: {ex}" if not isinstance(ex, AccountError) else str(ex)
    if not manual and type(ex).__name__ == "LoginException":
        text += " Try again with “Sign in by hand” if TikTok showed a captcha."
    return text
