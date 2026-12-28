"""
FastAPI app: run with
    uv run uvicorn backend.main:app --host 127.0.0.1 --port 8000

Run a single process (no --workers): there is one browser and one TikTok
account, owned by the one job worker. Avoid --reload while a job is running,
because every reload restarts the browser.
"""

import asyncio
import csv
import io
import logging
import secrets
from contextlib import asynccontextmanager
from typing import Callable, Iterable, Iterator, Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from . import analysis, claude_cli, config, db, events
from .account import LoginManager, NewAccount
from .analysis import Analyzer
from .claude_cli import ClaudeError
from .schemas import AddAccountRequest, ClaudeAsk, ClaudeAuto, ClaudeSettings, JobCreate, LoginRequest, PresetSave
from .worker import JobRunner

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

runner: JobRunner
login_manager: LoginManager
analyzer: Analyzer


def make_runner() -> JobRunner:
    """Replaced in tests with a runner that uses a fake TikTok session."""
    return JobRunner()


def make_login_manager(runner: JobRunner) -> LoginManager:
    """Replaced in tests with one that fakes the browser login."""
    return LoginManager(runner)


def make_analyzer() -> Analyzer:
    """Replaced in tests with one that fakes Claude Code."""
    return Analyzer()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global runner, login_manager, analyzer
    db.init_db()
    events.install()
    runner = make_runner()
    login_manager = make_login_manager(runner)
    analyzer = make_analyzer()
    runner.on_job_done = analyzer.job_finished
    await analyzer.start()
    await runner.start()
    try:
        yield
    finally:
        await analyzer.stop()
        await login_manager.stop()
        await runner.stop()
        db.close()


app = FastAPI(title="TikTok scraper backend", lifespan=lifespan)

app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

_LOCAL_CLIENTS = {"127.0.0.1", "::1", "localhost"}


@app.middleware("http")
async def security(request: Request, call_next):
    client = request.client.host if request.client else ""
    if not config.ALLOW_REMOTE and client not in _LOCAL_CLIENTS:
        return JSONResponse({"detail": "Only local requests are allowed"}, status_code=403)
    if config.API_TOKEN and request.method != "OPTIONS" and request.url.path not in ("/health",):
        sent = request.headers.get("x-api-key", "")
        if not secrets.compare_digest(sent, config.API_TOKEN):
            return JSONResponse({"detail": "Missing or wrong X-API-Key"}, status_code=401)
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    """FastAPI's usual 422 without `input`, which would echo a submitted password."""
    detail = [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]
    return JSONResponse({"detail": detail}, status_code=422)


def _job_or_404(job_id: int) -> dict:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


# ------------------------------------------------------------------ routes


@app.get("/health")
async def health():
    return {"ok": True, "running_job": runner.current_job(), "logging_in": login_manager.busy}


@app.get("/account")
async def account_status():
    """The TikTok account from the pytok pool, and the state of the last re-login."""
    return await login_manager.snapshot()


@app.post("/account", status_code=202)
async def add_account(body: AddAccountRequest):
    """
    Add a TikTok account and sign it in, the same way as POST /account/login. It
    replaces the current account once signed in. Poll GET /account.
    """
    password = body.password.get_secret_value() if body.password and not body.manual else None
    if not login_manager.start(manual=body.manual, new=NewAccount(body.username, password, body.manual)):
        raise HTTPException(409, "A login is already running")
    return await login_manager.snapshot()


@app.post("/account/login", status_code=202)
async def account_login(body: LoginRequest):
    """
    Sign the TikTok account in again: pause the queue, open a visible browser on
    the backend's computer, sign in, then let the jobs carry on. Poll GET /account.
    """
    if not login_manager.start(manual=body.manual):
        raise HTTPException(409, "A login is already running")
    return await login_manager.snapshot()


@app.post("/account/login/cancel")
async def account_login_cancel():
    if not await login_manager.cancel():
        raise HTTPException(409, "No login is running")
    return await login_manager.snapshot()


@app.post("/jobs", status_code=202)
async def create_job(body: JobCreate):
    auto = {"state": "waiting", "reason": None} if body.ask_claude else None
    job = db.create_job(body.source, body.query, body.params(), claude_auto=auto)
    runner.enqueue(job["id"])
    return job


@app.get("/jobs")
async def list_jobs(limit: int = 100):
    return db.list_jobs(limit=min(max(limit, 1), 500))


@app.get("/jobs/events")
async def job_events():
    return StreamingResponse(
        events.stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/jobs/{job_id}")
async def get_job(job_id: int):
    return _job_or_404(job_id)


@app.post("/jobs/{job_id}/pause")
async def pause_job(job_id: int):
    _job_or_404(job_id)
    if not runner.stop_job(job_id, "paused"):
        raise HTTPException(409, "Only a queued or running job can be paused")
    return {"ok": True}


@app.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: int):
    _job_or_404(job_id)
    if not runner.stop_job(job_id, "cancelled"):
        raise HTTPException(409, "Only a queued, running or paused job can be cancelled")
    return {"ok": True}


@app.post("/jobs/{job_id}/resume")
async def resume_job(job_id: int):
    _job_or_404(job_id)
    if not runner.resume(job_id):
        raise HTTPException(409, "Only a paused, failed or cancelled job can be resumed")
    return {"ok": True}


@app.delete("/jobs/{job_id}")
async def delete_job(job_id: int):
    job = _job_or_404(job_id)
    if job["status"] in ("running", "queued"):
        raise HTTPException(409, "Cancel the job before deleting it")
    analyzer.cancel(job_id)
    db.delete_job(job_id)
    analysis.delete_answers(job_id)
    return {"ok": True}


@app.get("/jobs/{job_id}/videos")
async def job_videos(job_id: int, offset: int = 0, limit: int = 50):
    _job_or_404(job_id)
    items, total = db.list_job_videos(job_id, offset=max(offset, 0), limit=min(max(limit, 1), 500))
    return {"items": items, "total": total, "offset": offset, "limit": limit}


def _preset_or_404(preset_id: int) -> dict:
    preset = db.get_preset(preset_id)
    if preset is None:
        raise HTTPException(404, "Preset not found")
    return preset


def _check_preset_name(name: str, own_id: Optional[int] = None) -> None:
    for p in db.list_presets():
        if p["id"] != own_id and p["name"].casefold() == name.casefold():
            raise HTTPException(409, f'There is already a preset called "{p["name"]}"')


@app.get("/presets")
async def list_presets():
    """Saved settings for the new-job form, by name."""
    return db.list_presets()


@app.post("/presets", status_code=201)
async def create_preset(body: PresetSave):
    _check_preset_name(body.name)
    return db.create_preset(body.name, body.settings.model_dump(mode="json"))


@app.put("/presets/{preset_id}")
async def update_preset(preset_id: int, body: PresetSave):
    _preset_or_404(preset_id)
    _check_preset_name(body.name, own_id=preset_id)
    return db.update_preset(preset_id, body.name, body.settings.model_dump(mode="json"))


@app.delete("/presets/{preset_id}")
async def delete_preset(preset_id: int):
    _preset_or_404(preset_id)
    db.delete_preset(preset_id)
    return {"ok": True}


@app.get("/videos/{video_id}")
async def get_video(video_id: str):
    video = db.get_video(video_id)
    if video is None:
        raise HTTPException(404, "Video not found")
    return {**video, "comments": db.list_comments(video_id)}


def _page(offset: int, limit: int, most: int = 500) -> tuple[int, int]:
    return max(offset, 0), min(max(limit, 1), most)


@app.get("/videos/{video_id}/comments")
async def video_comments(video_id: str, offset: int = 0, limit: int = 50):
    """A page of top-level comments, oldest first, each with all its replies."""
    if db.get_video(video_id) is None:
        raise HTTPException(404, "Video not found")
    offset, limit = _page(offset, limit)
    items, total, total_with_replies = db.list_video_comments(video_id, offset=offset, limit=limit)
    return {"items": items, "total": total, "total_with_replies": total_with_replies,
            "offset": offset, "limit": limit}


@app.get("/jobs/{job_id}/comments")
async def job_comments(job_id: int, offset: int = 0, limit: int = 100, q: Optional[str] = None,
                       video_id: Optional[str] = None):
    """
    All comments and replies of the job's videos as one flat list (a reply has
    `parent_cid`). `q` searches the text with the job filter's rule: accents and
    case ignored, every word must appear. `video_id` narrows it to one video.
    """
    _job_or_404(job_id)
    offset, limit = _page(offset, limit)
    items, total = db.list_job_comments(job_id, offset=offset, limit=limit, q=q, video_id=video_id)
    return {"items": items, "total": total, "offset": offset, "limit": limit}


_CSV_COLUMNS = [
    "id", "link", "createTime", "author", "nickname", "verified", "desc", "hashtags",
    "playCount", "diggCount", "commentCount", "shareCount", "collectCount",
    "music", "place", "textLanguage", "stored_comments",
]


def _csv_stream(columns: list[str], rows: Iterable[list]) -> Iterator[str]:
    buf = io.StringIO()
    writer = csv.writer(buf)

    def flush() -> str:
        out = buf.getvalue()
        buf.seek(0)
        buf.truncate()
        return out

    # The BOM makes Excel read the file as UTF-8, so Vietnamese text shows correctly.
    yield "\ufeff"
    writer.writerow(columns)
    yield flush()
    for row in rows:
        writer.writerow(row)
        yield flush()


def _video_csv_rows(job_id: int) -> Iterator[list]:
    for v in db.iter_job_videos(job_id):
        s, a, poi = v["stats"], v["author"], v.get("poi") or {}
        yield [
            v["id"], v["link"], v["createTime"], a["uniqueId"], a["nickname"], a["verified"],
            v["desc"], " ".join("#" + t for t in v["hashtags"]),
            s["playCount"], s["diggCount"], s["commentCount"], s["shareCount"], s["collectCount"],
            v.get("music"), ", ".join(x for x in (poi.get("name"), poi.get("city")) if x),
            v.get("textLanguage"), v["stored_comments"],
        ]


_COMMENT_CSV_COLUMNS = [
    "video_id", "video_link", "cid", "parent_cid", "create_time", "author", "nickname",
    "text", "digg_count", "reply_total",
]


def _comment_csv_rows(job_id: int, q: Optional[str]) -> Iterator[list]:
    for c in db.iter_job_comments(job_id, q=q):
        yield [
            c["video_id"], c["video_link"], c["cid"], c["parent_cid"] or "", c["create_time"],
            c["author_unique_id"], c["author_nickname"], c["text"], c["digg_count"], c["reply_total"],
        ]


def _download(job_id: int, name: str, format: str, rows: Callable[[], Iterator[list]], columns: list[str],
              data: Callable[[], dict]):
    filename = f"tiktok-job-{job_id}{name}.{format}"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    if format == "csv":
        return StreamingResponse(_csv_stream(columns, rows()), media_type="text/csv; charset=utf-8",
                                 headers=headers)
    return JSONResponse(data(), headers=headers)


@app.get("/jobs/{job_id}/export")
async def export_job(job_id: int, format: Literal["json", "csv"] = "json", comments: bool = True):
    _job_or_404(job_id)

    def data() -> dict:
        videos = []
        for v in db.iter_job_videos(job_id):
            if comments:
                v["comments"] = db.list_comments(v["id"])
            videos.append(v)
        return {"job": db.get_job(job_id), "videos": videos}

    return _download(job_id, "", format, lambda: _video_csv_rows(job_id), _CSV_COLUMNS, data)


@app.get("/jobs/{job_id}/comments/export")
async def export_job_comments(job_id: int, format: Literal["json", "csv"] = "json", q: Optional[str] = None):
    """Every comment and reply of the job's videos, one per row, in the order of GET /jobs/{id}/comments."""
    _job_or_404(job_id)
    return _download(
        job_id, "-comments", format, lambda: _comment_csv_rows(job_id, q), _COMMENT_CSV_COLUMNS,
        lambda: {"job": db.get_job(job_id), "comments": list(db.iter_job_comments(job_id, q=q))},
    )


# ------------------------------------------------------------------ ask Claude Code


def _claude_http_error(e: ClaudeError) -> HTTPException:
    return HTTPException(409 if e.code in ("busy", "not_editable") else 400, e.message)


@app.get("/claude/status")
async def claude_status():
    """Is Claude Code (the `claude` command) installed and signed in with a Claude subscription?"""
    return {**(await asyncio.to_thread(claude_cli.check)), "models": claude_cli.MODELS,
            "busy_with_job": analyzer.state(0)["busy_with_job"]}


@app.get("/claude/settings")
async def get_claude_settings():
    """The saved prompt and model."""
    return analysis.get_settings()


@app.put("/claude/settings")
async def put_claude_settings(body: ClaudeSettings):
    try:
        return analysis.save_settings(body.prompt, body.model)
    except ClaudeError as e:
        raise _claude_http_error(e)


def _claude_state(job_id: int) -> dict:
    out = analyzer.state(job_id)
    out["answer"] = analysis.latest_answer(job_id)
    return out


@app.get("/jobs/{job_id}/claude")
async def get_claude(job_id: int):
    """Whether Claude Code is working on this job (and on which part), its last error, and the latest answer."""
    _job_or_404(job_id)
    return _claude_state(job_id)


@app.post("/jobs/{job_id}/claude", status_code=202)
async def ask_claude(job_id: int, body: ClaudeAsk):
    """
    Send all the job's comments and the prompt to Claude Code on this computer.
    Big jobs go in parts and the part answers are combined. Runs in the
    background; poll GET /jobs/{job_id}/claude.
    """
    _job_or_404(job_id)
    try:
        await analyzer.ask(job_id, body.prompt, body.model)
    except ClaudeError as e:
        raise _claude_http_error(e)
    return _claude_state(job_id)


@app.post("/jobs/{job_id}/claude/cancel")
async def cancel_claude(job_id: int):
    _job_or_404(job_id)
    return {"ok": analyzer.cancel(job_id)}


@app.get("/jobs/{job_id}/claude/answer.md")
async def claude_answer_markdown(job_id: int):
    """The latest answer as a Markdown file, IDs linked to the TikTok videos."""
    _job_or_404(job_id)
    path = analysis.latest_markdown_file(job_id)
    if path is None:
        raise HTTPException(404, "No answer yet")
    return FileResponse(path, media_type="text/markdown; charset=utf-8",
                        filename=f"tiktok-job-{job_id}-claude-{path.stem}.md")


@app.put("/jobs/{job_id}/claude/auto")
async def set_claude_auto(job_id: int, body: ClaudeAuto):
    """Switch "send to Claude Code when the job is done" on or off, before it has been sent."""
    job = _job_or_404(job_id)
    try:
        analyzer.set_auto(job, body.enabled)
    except ClaudeError as e:
        raise _claude_http_error(e)
    return db.get_job(job_id)
