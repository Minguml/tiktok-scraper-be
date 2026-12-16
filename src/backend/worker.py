"""
Background scrape jobs.

One asyncio task runs jobs one at a time, through one TikTok account and one
camoufox browser. That is deliberate: running scrapes in parallel on one account
is the fastest way to get it rate-limited or flagged. The browser stays open
while jobs are queued back to back and closes when the queue is empty.

Pause, cancel and shutdown cancel the running job's task. A paused job, or one
that was running when the server stopped, starts its listing again from the top
when resumed; videos it already saved are skipped, not saved twice.

suspend() hands the account to someone else (the re-login in account.py): it
stops the running job, puts it back first in line, closes the browser so the
account is free, and holds the queue until resume_queue().
"""

import asyncio
import contextlib
import logging
import time
import traceback
from typing import Any, Awaitable, Callable, Optional, Protocol

from . import config, db
from .fetch_comments import has_comment_template, more_comments
from .fetch_replies import fetch_replies
from .filters import VideoFilter
from .trim import trim_comment, trim_video

log = logging.getLogger(__name__)


class NoAccountError(RuntimeError):
    pass


class Session(Protocol):
    """What the worker needs from a scraping session (a pytok PyTok instance)."""

    def search(self, term: str) -> Any: ...
    def hashtag(self, name: str) -> Any: ...


async def open_pytok() -> tuple[Session, Callable[[], Awaitable[None]]]:
    """Start camoufox signed in as the pool account. Returns the session and its close function."""
    from pytok.accounts import AccountsPool
    from pytok.tiktok import PyTok

    pool = AccountsPool()
    try:
        api = await PyTok.from_pool(
            pool,
            username=config.ACCOUNT,
            headless=config.HEADLESS,
            request_delay=config.REQUEST_DELAY,
        )
    except Exception as ex:
        if type(ex).__name__ == "NoAccountError":
            raise NoAccountError(
                "No free TikTok account in the pytok pool. Log one in with "
                "`uv run python -m pytok.accounts.cli login --username <email>`."
            ) from ex
        raise
    await api.__aenter__()

    async def close() -> None:
        await api.__aexit__(None, None, None)

    return api, close


async def release_pool_account() -> None:
    """Free the account if a crash left it marked in use; this server is its only user."""
    from pytok.accounts import AccountsPool

    await AccountsPool().release_account(config.ACCOUNT)


class JobRunner:
    def __init__(
        self,
        open_session: Callable[[], Awaitable[tuple[Session, Callable[[], Awaitable[None]]]]] = open_pytok,
        on_start: Optional[Callable[[], Awaitable[None]]] = release_pool_account,
    ) -> None:
        self._open_session = open_session
        self._on_start = on_start
        self._queue: asyncio.Queue[int] = asyncio.Queue()
        self._loop_task: Optional[asyncio.Task] = None
        self._job_task: Optional[asyncio.Task] = None
        self._current: Optional[int] = None
        # Why the running job's task was cancelled: "paused", "cancelled" or "shutdown".
        self._stop_reason: Optional[str] = None
        self._session: Optional[Session] = None
        self._close_session: Optional[Callable[[], Awaitable[None]]] = None
        # Cleared while suspended: the loop takes no job until it is set again.
        self._open_gate = asyncio.Event()
        self._open_gate.set()
        # Held while the loop opens the browser and starts a job, so suspend()
        # can't slip in between the two.
        self._start_lock = asyncio.Lock()
        # A job stopped by suspend(), to run first once the queue reopens.
        self._held_job: Optional[int] = None
        # Called with the job id when a job ends as done (main.py hooks in the
        # "send to Claude Code when the job is done" setting).
        self.on_job_done: Optional[Callable[[int], None]] = None

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._on_start:
            try:
                await self._on_start()
            except Exception:
                log.warning("Could not release the pool account", exc_info=True)
        # Jobs left running by a crash or restart go back in the queue.
        for job in db.jobs_with_status("running", "queued"):
            if job["status"] == "running":
                db.update_job(job["id"], status="queued")
            self._queue.put_nowait(job["id"])
        self._loop_task = asyncio.create_task(self._loop(), name="scrape-worker")

    async def stop(self) -> None:
        if self._job_task and not self._job_task.done():
            self._stop_reason = "shutdown"
            self._job_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._job_task
        if self._loop_task:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
        await self._close()

    # ------------------------------------------------------------ controls

    def enqueue(self, job_id: int) -> None:
        self._queue.put_nowait(job_id)

    def current_job(self) -> Optional[int]:
        return self._current

    @property
    def suspended(self) -> bool:
        return not self._open_gate.is_set()

    async def suspend(self) -> None:
        """
        Stop the running job (it goes back to "queued" and runs first later),
        close the browser so the TikTok account is free, and take no job until
        resume_queue(). Jobs can still be added; they wait.
        """
        self._open_gate.clear()
        async with self._start_lock:
            task = self._job_task
            if self._current is not None and task and not task.done():
                self._stop_reason = "suspended"
                task.cancel()
        if task:
            await asyncio.wait({task})
        # Let the loop see the result of the job before the browser goes away.
        await asyncio.sleep(0)
        await self._close()

    def resume_queue(self) -> None:
        self._open_gate.set()

    def stop_job(self, job_id: int, reason: str) -> bool:
        """Pause or cancel a job (reason "paused" / "cancelled"). False if it can't be."""
        job = db.get_job(job_id)
        if job is None:
            return False
        if self._current == job_id and self._job_task and not self._job_task.done():
            self._stop_reason = reason
            self._job_task.cancel()
            return True
        if job["status"] == "queued" or (reason == "cancelled" and job["status"] == "paused"):
            # Still queued: the loop skips it because its status is no longer "queued".
            db.update_job(job_id, status=reason, finished_at=time.time())
            return True
        return False

    def resume(self, job_id: int) -> bool:
        job = db.get_job(job_id)
        if job is None or job["status"] not in ("paused", "failed", "cancelled"):
            return False
        db.update_job(job_id, status="queued", error=None, finished_at=None)
        self.enqueue(job_id)
        return True

    # ------------------------------------------------------------ worker loop

    async def _loop(self) -> None:
        while True:
            if self._held_job is not None:
                job_id, self._held_job = self._held_job, None
            else:
                job_id = await self._queue.get()
            await self._open_gate.wait()

            async with self._start_lock:
                if not self._open_gate.is_set():
                    # Suspended while this job waited for the lock: keep it for later.
                    self._held_job = job_id
                    continue
                job = db.get_job(job_id)
                if job is None or job["status"] != "queued":
                    continue

                try:
                    session = await self._ensure_session()
                except Exception as ex:
                    log.exception("Could not start the TikTok session")
                    db.update_job(job_id, status="failed", error=f"Could not start TikTok: {ex}",
                                  finished_at=time.time())
                    continue

                self._current = job_id
                self._stop_reason = None
                self._job_task = asyncio.create_task(self._run_job(session, job), name=f"job-{job_id}")
            task = self._job_task
            try:
                # Not `await task`: a job cancelled by pause or suspend must not stop the loop.
                # If the loop itself is cancelled, stop() takes care of the job task.
                await asyncio.wait({task})
            finally:
                self._current = None
            if task.cancelled():
                # Cancelled before its first step, so _run_job never recorded why.
                ok = True
                reason = self._stop_reason
                if reason in ("paused", "cancelled"):
                    db.update_job(job_id, status=reason, finished_at=time.time())
            else:
                ok = task.result()

            if self._stop_reason == "suspended":
                # suspend() closes the browser; this job runs first once the queue reopens.
                self._held_job = job_id
                continue
            # A failed job may have left the browser in a bad state, so start fresh.
            if not ok or self._queue.empty():
                await self._close()

    async def _ensure_session(self) -> Session:
        if self._session is None:
            self._session, self._close_session = await self._open_session()
        return self._session

    async def _close(self) -> None:
        close, self._session, self._close_session = self._close_session, None, None
        if close:
            try:
                await close()
            except Exception:
                log.warning("Error while closing the TikTok browser", exc_info=True)

    # ------------------------------------------------------------ one job

    async def _run_job(self, session: Session, job: dict) -> bool:
        """Run one job to the end. Returns False if it failed."""
        job_id = job["id"]
        p = job["params"]
        vfilter = VideoFilter(
            keywords=p.get("keywords") or "",
            match_caption=p.get("match_caption", True),
            match_hashtags=p.get("match_hashtags", True),
            date_from=_date(p.get("date_from")),
            date_to=_date(p.get("date_to")),
            min_views=p.get("min_views"),
            required_hashtag=job["query"] if job["source"] == "hashtag" else "",
        )
        max_videos = p.get("max_videos") or config.DEFAULT_MAX_VIDEOS
        max_results = p.get("max_results")
        include_comments = p.get("include_comments", True)
        comment_limit = p.get("comment_limit") or config.DEFAULT_COMMENT_LIMIT

        seen = db.job_video_ids(job_id)
        scanned, matched, comments = 0, len(seen), job["comments"]
        # Videos whose comments could not all be fetched: id -> reason. Shown on the job as a note.
        comment_failures: dict[str, str] = {}

        async def save_comments(video: Any, video_id: str) -> int:
            saved, problem = await self._save_comments(video, video_id, comment_limit)
            if problem:
                comment_failures[video_id] = problem
            else:
                comment_failures.pop(video_id, None)
            return saved
        db.update_job(job_id, status="running", started_at=job["started_at"] or time.time(), error=None, scanned=0)

        try:
            if job["source"] == "hashtag":
                listing = session.hashtag(name=job["query"].lstrip("#")).videos(count=max_videos)
            else:
                listing = session.search(job["query"]).videos(count=max_videos)

            async with contextlib.aclosing(listing) as videos:
                async for video in videos:
                    scanned += 1
                    item = trim_video(await video.info())
                    has_comments = include_comments and item["stats"]["commentCount"] > 0
                    if item["id"] and item["id"] not in seen and vfilter.matches(item):
                        db.save_video(job_id, item)
                        seen.add(item["id"])
                        matched += 1
                        if has_comments:
                            # Show the match now; fetching its comments can take a while.
                            db.update_job(job_id, scanned=scanned, matched=matched)
                            comments += await save_comments(video, item["id"])
                    elif item["id"] in seen and has_comments and not db.comments_fetched(item["id"]):
                        # Resumed job: the video was saved, but the pause came before its
                        # comments were fetched to the end.
                        comments += await save_comments(video, item["id"])
                    db.update_job(job_id, scanned=scanned, matched=matched, comments=comments)
                    if max_results and matched >= max_results:
                        break

            db.update_job(job_id, status="done", finished_at=time.time(),
                          error=_comment_note(comment_failures))
            if self.on_job_done:
                try:
                    self.on_job_done(job_id)
                except Exception:
                    log.exception("Job %s: the job-done hook failed", job_id)
            return True

        except asyncio.CancelledError:
            reason = self._stop_reason or "cancelled"
            status = "queued" if reason in ("shutdown", "suspended") else reason
            db.update_job(job_id, status=status, finished_at=None if status == "queued" else time.time())
            if reason == "shutdown":
                raise
            return True

        except Exception as ex:
            log.error("Job %s failed:\n%s", job_id, traceback.format_exc())
            db.update_job(job_id, status="failed", error=f"{type(ex).__name__}: {ex}", finished_at=time.time())
            return False

    async def _save_comments(self, video: Any, video_id: str, limit: int) -> tuple[int, Optional[str]]:
        """
        Save up to `limit` comments for a video. Replies count toward the same
        limit as top-level comments. pytok's own `count` only counts top-level
        comments, so the cut is made here. A comment failure never fails the job.

        Replies are fetched here (fetch_replies.py), not by pytok: pytok's own
        reply fetch fails without a word on most videos, see that file.

        The video is marked as fetched only when the fetch ends without an error,
        so a resumed job fetches again the comments of a video it was stopped on.
        """
        rows: list[dict] = []
        problems: list[str] = []
        seen: set = set()
        top_level = 0

        async def add(c: dict) -> bool:
            """Add a comment and its replies; True once the limit is reached."""
            nonlocal top_level
            seen.add(c.get("cid"))
            top_level += 1
            rows.append(trim_comment(c, video_id))
            room = limit - len(rows)
            if room <= 0:
                return True
            try:
                replies = await fetch_replies(video, c, room)
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                # Keep what came with the comment and go on with the next comment.
                log.warning("Replies to comment %s on video %s failed: %s", c.get("cid"), video_id, ex)
                if not problems:
                    problems.append(f"replies: {type(ex).__name__}: {ex}")
                replies = list(c.get("reply_comment") or [])
            for r in replies[:room]:
                rows.append(trim_comment(r, video_id, parent_cid=str(c.get("cid"))))
            return len(rows) >= limit

        # Without a comment template yet (the job's first video), pytok reads only
        # the first screen of comments and stops; see fetch_comments.py.
        first_screen_only = not has_comment_template(video)
        try:
            full = False
            async with contextlib.aclosing(video.comments(count=limit, fetch_replies=False)) as stream:
                async for c in stream:
                    if await add(c):
                        full = True
                        break
            if not full and first_screen_only and has_comment_template(video):
                async with contextlib.aclosing(more_comments(video, top_level, seen)) as stream:
                    async for c in stream:
                        if await add(c):
                            break
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            log.warning("Comments for video %s stopped early: %s", video_id, ex, exc_info=True)
            problems.insert(0, f"{type(ex).__name__}: {ex}".strip().rstrip(":"))
        saved = db.save_comments(rows[:limit])
        if not problems:
            db.mark_comments_fetched(video_id)
            return saved, None
        return saved, "; ".join(problems)


def _comment_note(failures: dict[str, str]) -> Optional[str]:
    """A note for a job that finished but missed comments, so it doesn't look like the videos had none."""
    if not failures:
        return None
    n = len(failures)
    parts = [f"{vid}: {why}" for vid, why in list(failures.items())[:3]]
    more = f" (and {n - 3} more)" if n > 3 else ""
    return (f"Comments could not be fetched for {n} video{'s' if n > 1 else ''}. "
            f"{'; '.join(parts)}{more}")


def _date(value: Optional[str]):
    from datetime import date

    return date.fromisoformat(value) if value else None
