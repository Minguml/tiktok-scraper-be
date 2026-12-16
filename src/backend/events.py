"""
Live job updates for the frontend as server-sent events (GET /jobs/events).

db.py reports every job change here. Each open stream collects the changed job
ids, waits a moment so a burst of changes becomes one message, then sends the
current rows. Everything runs on the event loop thread, so no locking is needed.
"""

import asyncio
import json
from typing import AsyncIterator

from . import db

# Changes within this many seconds are sent as one message.
COALESCE_SECONDS = 0.5
# A comment line this often keeps proxies and the browser from closing the stream.
HEARTBEAT_SECONDS = 15.0
RETRY_MS = 3000


class _Subscriber:
    def __init__(self) -> None:
        self.pending: dict[int, bool] = {}
        self.wake = asyncio.Event()


_subscribers: set[_Subscriber] = set()


def publish(job_id: int, deleted: bool = False) -> None:
    for sub in _subscribers:
        sub.pending[job_id] = deleted or sub.pending.get(job_id, False)
        sub.wake.set()


def install() -> None:
    db.on_job_change = publish


async def stream() -> AsyncIterator[str]:
    sub = _Subscriber()
    _subscribers.add(sub)
    try:
        yield f"retry: {RETRY_MS}\n\n"
        yield _message("snapshot", {"jobs": db.list_jobs()})
        while True:
            try:
                await asyncio.wait_for(sub.wake.wait(), HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            await asyncio.sleep(COALESCE_SECONDS)
            sub.wake.clear()
            pending, sub.pending = sub.pending, {}
            jobs = []
            deleted = []
            for job_id, was_deleted in pending.items():
                job = None if was_deleted else db.get_job(job_id)
                if job is None:
                    deleted.append(job_id)
                else:
                    jobs.append(job)
            yield _message("jobs", {"jobs": jobs, "deleted": deleted})
    finally:
        _subscribers.discard(sub)


def _message(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
