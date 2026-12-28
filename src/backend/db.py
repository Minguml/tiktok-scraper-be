"""
SQLite storage (stdlib sqlite3, WAL mode).

Everything that touches the database runs on the server's one event-loop thread
(the API routes are async and the worker is an asyncio task), so one shared
connection is enough. Queries are small and local, so they don't hold the loop
long enough to matter.

A video found by several jobs is stored once in `videos` and linked to each job
through `job_videos`; finding it again refreshes its stats.
"""

import json
import sqlite3
import time
from typing import Any, Callable, Iterator, Optional

from . import config
from .filters import normalize, words
from .trim import video_link

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL,              -- queued | running | paused | done | failed | cancelled
    source TEXT NOT NULL,              -- keyword | hashtag
    query TEXT NOT NULL,
    params TEXT NOT NULL,              -- JSON of the filter and limits
    scanned INTEGER NOT NULL DEFAULT 0,
    matched INTEGER NOT NULL DEFAULT 0,
    comments INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL
);

CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY,
    author_unique_id TEXT,
    create_time INTEGER,
    play_count INTEGER,
    data TEXT NOT NULL,                -- trimmed item, see trim.trim_video
    first_seen_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    comments_fetched_at REAL           -- last comment fetch that ran to the end; NULL = never
);
CREATE INDEX IF NOT EXISTS idx_videos_author ON videos(author_unique_id);
CREATE INDEX IF NOT EXISTS idx_videos_time ON videos(create_time);
CREATE INDEX IF NOT EXISTS idx_videos_views ON videos(play_count);

CREATE TABLE IF NOT EXISTS job_videos (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    video_id TEXT NOT NULL REFERENCES videos(id),
    position INTEGER NOT NULL,         -- order the job found it in
    found_at REAL NOT NULL,
    PRIMARY KEY (job_id, video_id)
);
CREATE INDEX IF NOT EXISTS idx_job_videos_video ON job_videos(video_id);

CREATE TABLE IF NOT EXISTS comments (
    cid TEXT PRIMARY KEY,
    video_id TEXT NOT NULL REFERENCES videos(id),
    parent_cid TEXT,                   -- NULL for a top-level comment
    text TEXT NOT NULL,
    create_time INTEGER,
    digg_count INTEGER,
    reply_total INTEGER,
    author_unique_id TEXT,
    author_nickname TEXT,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_video ON comments(video_id);
CREATE INDEX IF NOT EXISTS idx_comments_parent ON comments(parent_cid);

-- App-wide settings the user saves in the web app, e.g. the Claude prompt.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL                -- JSON
);

-- Named settings for the new-job form.
CREATE TABLE IF NOT EXISTS presets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    settings TEXT NOT NULL,            -- JSON, see schemas.JobSettings
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""

# Columns added after the first release, for databases created before them.
_ADDED_COLUMNS = {
    "videos": {"comments_fetched_at": "REAL"},
    # "Send to Claude Code when the job is done" (JSON, see analysis.py). NULL = off.
    "jobs": {"claude_auto": "TEXT"},
}

_conn: Optional[sqlite3.Connection] = None

# Called with (job_id, deleted) after every change to a job row; events.py hooks in.
on_job_change: Optional[Callable[[int, bool], None]] = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        config.ensure_data_dir()
        _conn = sqlite3.connect(config.DB_PATH, isolation_level=None, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        # unaccent(text) in SQL applies the same accent/case rule as the job filter,
        # so comment search behaves like keyword matching (see filters.normalize).
        _conn.create_function("unaccent", 1, lambda s: normalize(s) if s else "", deterministic=True)
    return _conn


def init_db() -> None:
    c = conn()
    c.executescript(SCHEMA)
    for table, columns in _ADDED_COLUMNS.items():
        have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns.items():
            if name not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")


def close() -> None:
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None


def _notify(job_id: int, deleted: bool = False) -> None:
    if on_job_change:
        on_job_change(job_id, deleted)


# ------------------------------------------------------------------ jobs


def _job(row: Optional[sqlite3.Row]) -> Optional[dict]:
    if row is None:
        return None
    job = dict(row)
    job["params"] = json.loads(job["params"])
    job["claude_auto"] = json.loads(job["claude_auto"]) if job.get("claude_auto") else None
    return job


def create_job(source: str, query: str, params: dict, claude_auto: Optional[dict] = None) -> dict:
    cur = conn().execute(
        "INSERT INTO jobs (status, source, query, params, created_at, claude_auto) VALUES ('queued', ?, ?, ?, ?, ?)",
        (source, query, json.dumps(params), time.time(),
         json.dumps(claude_auto, ensure_ascii=False) if claude_auto else None),
    )
    _notify(cur.lastrowid)
    return get_job(cur.lastrowid)


def get_job(job_id: int) -> Optional[dict]:
    return _job(conn().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())


def list_jobs(limit: int = 100) -> list[dict]:
    rows = conn().execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_job(r) for r in rows]


def jobs_with_status(*statuses: str) -> list[dict]:
    marks = ",".join("?" * len(statuses))
    rows = conn().execute(f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY id", statuses).fetchall()
    return [_job(r) for r in rows]


_JOB_FIELDS = {"status", "scanned", "matched", "comments", "error", "started_at", "finished_at", "claude_auto"}


def update_job(job_id: int, **fields: Any) -> None:
    unknown = set(fields) - _JOB_FIELDS
    if unknown:
        raise ValueError(f"unknown job fields: {unknown}")
    if "claude_auto" in fields and fields["claude_auto"] is not None:
        fields["claude_auto"] = json.dumps(fields["claude_auto"], ensure_ascii=False)
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn().execute(f"UPDATE jobs SET {sets} WHERE id = ?", (*fields.values(), job_id))
    _notify(job_id)


def delete_job(job_id: int) -> None:
    """Delete the job and its links. Videos and comments no other job links to go too."""
    c = conn()
    c.execute("BEGIN")
    try:
        c.execute("DELETE FROM job_videos WHERE job_id = ?", (job_id,))
        c.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        orphans = "SELECT id FROM videos WHERE id NOT IN (SELECT video_id FROM job_videos)"
        c.execute(f"DELETE FROM comments WHERE video_id IN ({orphans})")
        c.execute(f"DELETE FROM videos WHERE id IN ({orphans})")
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    _notify(job_id, deleted=True)


# ------------------------------------------------------------------ settings


def get_setting(key: str, default: Any = None) -> Any:
    row = conn().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_setting(key: str, value: Any) -> None:
    conn().execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


# ------------------------------------------------------------------ presets


def _preset(row: Optional[sqlite3.Row]) -> Optional[dict]:
    return {**dict(row), "settings": json.loads(row["settings"])} if row else None


def list_presets() -> list[dict]:
    # Sorted here because SQLite only folds the case of ASCII letters.
    rows = conn().execute("SELECT * FROM presets").fetchall()
    return sorted((_preset(r) for r in rows), key=lambda p: p["name"].casefold())


def get_preset(preset_id: int) -> Optional[dict]:
    return _preset(conn().execute("SELECT * FROM presets WHERE id = ?", (preset_id,)).fetchone())


def create_preset(name: str, settings: dict) -> dict:
    now = time.time()
    cur = conn().execute(
        "INSERT INTO presets (name, settings, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (name, json.dumps(settings, ensure_ascii=False), now, now),
    )
    return get_preset(cur.lastrowid)


def update_preset(preset_id: int, name: str, settings: dict) -> dict:
    conn().execute(
        "UPDATE presets SET name = ?, settings = ?, updated_at = ? WHERE id = ?",
        (name, json.dumps(settings, ensure_ascii=False), time.time(), preset_id),
    )
    return get_preset(preset_id)


def delete_preset(preset_id: int) -> None:
    conn().execute("DELETE FROM presets WHERE id = ?", (preset_id,))


# ------------------------------------------------------------------ videos


def save_video(job_id: int, video: dict) -> bool:
    """Store or refresh a trimmed video and link it to the job. False if the job already had it."""
    now = time.time()
    c = conn()
    c.execute(
        """
        INSERT INTO videos (id, author_unique_id, create_time, play_count, data, first_seen_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            play_count = excluded.play_count, data = excluded.data, updated_at = excluded.updated_at
        """,
        (
            video["id"],
            video["author"]["uniqueId"],
            video["createTime"],
            video["stats"]["playCount"],
            json.dumps(video, ensure_ascii=False),
            now,
            now,
        ),
    )
    position = c.execute("SELECT COUNT(*) FROM job_videos WHERE job_id = ?", (job_id,)).fetchone()[0]
    cur = c.execute(
        "INSERT OR IGNORE INTO job_videos (job_id, video_id, position, found_at) VALUES (?, ?, ?, ?)",
        (job_id, video["id"], position, now),
    )
    return cur.rowcount == 1


def job_video_ids(job_id: int) -> set[str]:
    rows = conn().execute("SELECT video_id FROM job_videos WHERE job_id = ?", (job_id,)).fetchall()
    return {r[0] for r in rows}


def _video_row(row: sqlite3.Row) -> dict:
    video = json.loads(row["data"])
    video["stored_comments"] = row["stored_comments"]
    video["comments_fetched_at"] = row["comments_fetched_at"]
    return video


_VIDEO_SELECT = """
    SELECT v.data, v.comments_fetched_at,
           (SELECT COUNT(*) FROM comments c WHERE c.video_id = v.id) AS stored_comments
    FROM job_videos jv JOIN videos v ON v.id = jv.video_id
    WHERE jv.job_id = ?
    ORDER BY jv.position
"""


def list_job_videos(job_id: int, offset: int = 0, limit: int = 50) -> tuple[list[dict], int]:
    c = conn()
    total = c.execute("SELECT COUNT(*) FROM job_videos WHERE job_id = ?", (job_id,)).fetchone()[0]
    rows = c.execute(_VIDEO_SELECT + " LIMIT ? OFFSET ?", (job_id, limit, offset)).fetchall()
    return [_video_row(r) for r in rows], total


def iter_job_videos(job_id: int) -> Iterator[dict]:
    for row in conn().execute(_VIDEO_SELECT, (job_id,)):
        yield _video_row(row)


def get_video(video_id: str) -> Optional[dict]:
    row = conn().execute(
        """
        SELECT v.data, v.comments_fetched_at,
               (SELECT COUNT(*) FROM comments c WHERE c.video_id = v.id) AS stored_comments
        FROM videos v WHERE v.id = ?
        """,
        (video_id,),
    ).fetchone()
    return _video_row(row) if row else None


# ------------------------------------------------------------------ comments
#
# Comments belong to a video, not to a job: a video found by several jobs keeps
# one set of comments, refreshed whenever a job fetches them again. A job's
# comments are the comments of the videos linked to it in job_videos.
# A reply is a row whose parent_cid is the top-level comment's cid.


def save_comments(comments: list[dict]) -> int:
    """Insert or refresh comments. Rows without a cid are skipped. Returns how many were saved."""
    now = time.time()
    rows = [{**c, "now": now} for c in comments if c.get("cid")]
    conn().executemany(
        """
        INSERT INTO comments (cid, video_id, parent_cid, text, create_time, digg_count, reply_total,
                              author_unique_id, author_nickname, updated_at)
        VALUES (:cid, :video_id, :parent_cid, :text, :create_time, :digg_count, :reply_total,
                :author_unique_id, :author_nickname, :now)
        ON CONFLICT(cid) DO UPDATE SET
            text = excluded.text, digg_count = excluded.digg_count,
            reply_total = excluded.reply_total, updated_at = excluded.updated_at
        """,
        rows,
    )
    return len(rows)


def mark_comments_fetched(video_id: str) -> None:
    conn().execute("UPDATE videos SET comments_fetched_at = ? WHERE id = ?", (time.time(), video_id))


def comments_fetched(video_id: str) -> bool:
    row = conn().execute("SELECT comments_fetched_at FROM videos WHERE id = ?", (video_id,)).fetchone()
    return bool(row and row[0] is not None)


def _comment(row: sqlite3.Row) -> dict:
    c = dict(row)
    c.pop("updated_at", None)
    return c


def list_video_comments(video_id: str, offset: int = 0, limit: Optional[int] = None) -> tuple[list[dict], int, int]:
    """
    One page of a video's top-level comments, oldest first, each with all its
    stored replies under `replies`. Returns (page, top-level total, total with replies).
    """
    c = conn()
    total_top, total_all = c.execute(
        "SELECT COUNT(*) FILTER (WHERE parent_cid IS NULL), COUNT(*) FROM comments WHERE video_id = ?",
        (video_id,),
    ).fetchone()
    tops = [
        _comment(r)
        for r in c.execute(
            "SELECT * FROM comments WHERE video_id = ? AND parent_cid IS NULL "
            "ORDER BY create_time, cid LIMIT ? OFFSET ?",
            (video_id, -1 if limit is None else limit, offset),
        )
    ]
    if tops:
        marks = ",".join("?" * len(tops))
        by_parent: dict[str, list[dict]] = {}
        for r in c.execute(
            f"SELECT * FROM comments WHERE video_id = ? AND parent_cid IN ({marks}) ORDER BY create_time, cid",
            (video_id, *(t["cid"] for t in tops)),
        ):
            by_parent.setdefault(r["parent_cid"], []).append(_comment(r))
        for t in tops:
            t["replies"] = by_parent.get(t["cid"], [])
    return tops, total_top, total_all


def list_comments(video_id: str) -> list[dict]:
    """All top-level comments of a video in order, each with its stored replies under `replies`."""
    return list_video_comments(video_id)[0]


# Flat list of a job's comments: videos in the order the job found them, and in
# each video every top-level comment followed by its replies.
_JOB_COMMENTS_FROM = """
    FROM job_videos jv
    JOIN videos v ON v.id = jv.video_id
    JOIN comments c ON c.video_id = jv.video_id
    LEFT JOIN comments p ON p.cid = c.parent_cid
    WHERE jv.job_id = ?
"""
_JOB_COMMENTS_ORDER = """
    ORDER BY jv.position, COALESCE(p.create_time, c.create_time), COALESCE(c.parent_cid, c.cid),
             c.parent_cid IS NOT NULL, c.create_time, c.cid
"""


def _job_comment_where(q: Optional[str], video_id: Optional[str]) -> tuple[str, list]:
    """
    Extra WHERE terms for the job comment list. `q` uses the keyword rule of the
    job filter: accents and case are ignored and every word must appear in the
    comment text (anywhere, not only as a whole word).
    """
    sql, args = "", []
    if video_id:
        sql += " AND c.video_id = ?"
        args.append(video_id)
    for w in words(q or ""):
        escaped = w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        sql += " AND unaccent(c.text) LIKE ? ESCAPE '\\'"
        args.append(f"%{escaped}%")
    return sql, args


def _job_comment_row(row: sqlite3.Row) -> dict:
    c = _comment(row)
    c["video_link"] = video_link(c.pop("video_author") or "", c["video_id"])
    return c


def list_job_comments(
    job_id: int, offset: int = 0, limit: int = 100, q: Optional[str] = None, video_id: Optional[str] = None
) -> tuple[list[dict], int]:
    """One page of a job's comments and replies as a flat list, plus the total that match."""
    where, args = _job_comment_where(q, video_id)
    c = conn()
    total = c.execute(f"SELECT COUNT(*) {_JOB_COMMENTS_FROM} {where}", (job_id, *args)).fetchone()[0]
    rows = c.execute(
        f"SELECT c.*, v.author_unique_id AS video_author {_JOB_COMMENTS_FROM} {where} {_JOB_COMMENTS_ORDER} "
        "LIMIT ? OFFSET ?",
        (job_id, *args, limit, offset),
    ).fetchall()
    return [_job_comment_row(r) for r in rows], total


def iter_job_comments(job_id: int, q: Optional[str] = None) -> Iterator[dict]:
    where, args = _job_comment_where(q, None)
    for row in conn().execute(
        f"SELECT c.*, v.author_unique_id AS video_author {_JOB_COMMENTS_FROM} {where} {_JOB_COMMENTS_ORDER}",
        (job_id, *args),
    ):
        yield _job_comment_row(row)
