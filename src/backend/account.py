"""
The TikTok account the worker scrapes with, and re-logging it in from the web app.

When TikTok expires the session, jobs fail until the account signs in again.
LoginManager does what used to take a backend restart and the pytok CLI:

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
from dataclasses import asdict, dataclass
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
    message: Optional[str] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    # The time the login gives up, so the page can show how long is left.
    deadline: Optional[float] = None


# ---------------------------------------------------------------- pytok side


async def _pool_username(pool: Any) -> str:
    """The account the worker uses: TT_BACKEND_ACCOUNT, or the pool's only account."""
    if config.ACCOUNT:
        return config.ACCOUNT
    accounts = await pool.get(None)
    if not accounts:
        raise AccountError(
            "The pytok pool has no account. Add one with "
            "`uv run python -m pytok.accounts.cli add --username <email> --password <password>`."
        )
    if len(accounts) > 1:
        raise AccountError(
            "The pytok pool has more than one account. Set TT_BACKEND_ACCOUNT in backend/.env "
            "to the one this app should use."
        )
    return accounts[0].username


async def read_pool_account() -> Optional[dict]:
    """The account's row from the pytok pool, without secrets. None if there is no account."""
    from pytok.accounts import AccountsPool

    pool = AccountsPool()
    try:
        username = await _pool_username(pool)
        a = await pool.get(username)
    except (AccountError, ValueError):
        return None
    return {
        "username": a.username,
        "handle": a.unique_id,
        "active": bool(a.active),
        "in_use": bool(a.in_use),
        "error": a.error_msg,
        "last_used": a.last_used.timestamp() if a.last_used else None,
        "has_cookies": bool(a.cookies),
    }


async def pytok_login(manual: bool, timeout: int) -> str:
    """
    Sign the account in again in a visible browser, as
    `pytok.accounts.cli login --force-relogin [--manual-login]` does.
    Returns the TikTok handle it signed in as.
    """
    from pytok.accounts import AccountsPool
    from pytok.tiktok import PyTok

    pool = AccountsPool()
    username = await _pool_username(pool)
    # The worker has closed its browser, so a leftover in_use flag is stale.
    await pool.release_account(username)
    account = await pool.get_account(username)
    if account is None:
        raise AccountError(f"Account {username} is not in the pytok pool")
    try:
        # force_relogin drops the expired session first, so TikTok shows a real sign-in
        # form instead of pytok trusting cookies that no longer work.
        async with PyTok(account=account, accounts_pool=pool, headless=False, force_relogin=True,
                         manual_login=manual, login_timeout=timeout) as api:
            ident = await api._get_logged_in_identity()
    finally:
        await pool.release_account(username)
    # pytok marks the account active when it saves the new cookies; make sure of it,
    # since a login that got this far is one the worker can use.
    await pool.set_active(username, True, None)
    handle = (ident or {}).get("unique_id") or account.unique_id
    return handle or username


# ---------------------------------------------------------------- manager


class LoginManager:
    def __init__(
        self,
        runner: JobRunner,
        login: Callable[[bool, int], Awaitable[str]] = pytok_login,
        read_account: Callable[[], Awaitable[Optional[dict]]] = read_pool_account,
    ) -> None:
        self._runner = runner
        self._login = login
        self._read_account = read_account
        self._task: Optional[asyncio.Task] = None
        self.status = LoginStatus()

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    async def snapshot(self) -> dict:
        try:
            account = await self._read_account()
            account_error = None
        except Exception as ex:
            log.warning("Could not read the pytok pool", exc_info=True)
            account, account_error = None, f"{type(ex).__name__}: {ex}"
        return {
            "account": account,
            "account_error": account_error,
            "login": asdict(self.status),
            "jobs_suspended": self._runner.suspended,
        }

    def start(self, manual: bool) -> bool:
        """Start a login in the background. False if one is already running."""
        if self.busy:
            return False
        timeout = MANUAL_LOGIN_TIMEOUT if manual else LOGIN_TIMEOUT
        self.status = LoginStatus(state="pausing", manual=manual, started_at=time.time(),
                                  message="Pausing the running job and closing the scraping browser…")
        self._task = asyncio.create_task(self._run(manual, timeout), name="tiktok-login")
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

    async def _run(self, manual: bool, timeout: int) -> None:
        s = self.status
        try:
            await self._runner.suspend()
            s.state = "running"
            s.deadline = time.time() + timeout
            s.message = (
                "A TikTok window is open on the computer running the backend. Sign in there and "
                "solve any captcha." if manual else
                "Signing in with the saved password in a TikTok window on the backend's computer. "
                "If a captcha appears, solve it there."
            )
            handle = await asyncio.wait_for(self._login(manual, timeout), timeout + 60)
            s.state = "succeeded"
            s.message = f"Signed in as @{handle}. Jobs carry on."
        except asyncio.CancelledError:
            s.state = "cancelled"
            s.message = "Login cancelled. Jobs carry on with the old session."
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


def _failure_message(ex: Exception, manual: bool) -> str:
    text = f"{type(ex).__name__}: {ex}" if not isinstance(ex, AccountError) else str(ex)
    if not manual and type(ex).__name__ == "LoginException":
        text += " Try again with “Sign in by hand” if TikTok showed a captcha."
    return text
