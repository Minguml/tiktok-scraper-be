"""
Settings, read from environment variables or backend/.env (git-ignored).
Every option is listed in .env.example.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[2]
load_dotenv(BACKEND_DIR / ".env")


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    value = os.getenv(name)
    return int(value) if value and value.strip() else default


def _float(name: str, default: float) -> float:
    value = os.getenv(name)
    return float(value) if value and value.strip() else default


def _list(name: str, default: str) -> list[str]:
    return [x.strip() for x in os.getenv(name, default).split(",") if x.strip()]


DATA_DIR = Path(os.getenv("TT_BACKEND_DATA_DIR") or BACKEND_DIR / "data")
DB_PATH = DATA_DIR / "scraper.db"

API_TOKEN = os.getenv("TT_BACKEND_API_TOKEN") or None
CORS_ORIGINS = _list("TT_BACKEND_CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000")
ALLOWED_HOSTS = _list("TT_BACKEND_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]")
ALLOW_REMOTE = _bool("TT_BACKEND_ALLOW_REMOTE", False)

# The pytok pool account to scrape with (the email or username it was added with).
# Empty: use whichever account the pool has available. There is one account for
# now, so both behave the same.
ACCOUNT = os.getenv("TT_BACKEND_ACCOUNT") or None

# False shows the Firefox window (easiest locally, and TikTok trusts it more).
# On a Linux server use "virtual", which needs Xvfb.
_headless = os.getenv("TT_BACKEND_HEADLESS", "false").strip().lower()
HEADLESS: bool | str = "virtual" if _headless == "virtual" else _headless in ("1", "true", "yes", "on")

# Seconds pytok waits before each TikTok request.
REQUEST_DELAY = _float("TT_BACKEND_REQUEST_DELAY", 1.0)

# Defaults for new jobs when the request leaves them out.
DEFAULT_MAX_VIDEOS = _int("TT_BACKEND_DEFAULT_MAX_VIDEOS", 200)
DEFAULT_COMMENT_LIMIT = _int("TT_BACKEND_DEFAULT_COMMENT_LIMIT", 100)

# ---- Claude Code ("Ask Claude Code" on the job page, see analysis.py) -------

# The `claude` command, signed in with a Claude subscription. Empty = look for
# it on PATH and in Claude Code's usual install folder.
CLAUDE_CLI_PATH = os.getenv("TT_BACKEND_CLAUDE_PATH", "").strip() or None

# Answers are saved here, one folder per job (deleted with the job).
CLAUDE_ANSWERS_DIR = Path(os.getenv("TT_BACKEND_CLAUDE_ANSWERS_DIR") or DATA_DIR / "claude_answers")

# Stop one Claude Code call if it hasn't answered after this many seconds.
CLAUDE_TIMEOUT_SECONDS = _float("TT_BACKEND_CLAUDE_TIMEOUT", 900)

# A job's comments are sent in parts of at most this many characters, and the
# answers for the parts are then combined into one. Lower it if Claude says the
# text is too long (the backend also halves a part by itself when that happens).
CLAUDE_PART_CHARS = _int("TT_BACKEND_CLAUDE_PART_CHARS", 120_000)


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
