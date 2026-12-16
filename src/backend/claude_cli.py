"""
Run Claude Code (the `claude` command) on this computer, for one prompt.

Ported from the Facebook scraper's "Ask Claude Code". It uses the computer's
own Claude Code sign-in (a Claude Pro or Max subscription), never an API key:
ANTHROPIC_API_KEY and similar variables are removed from Claude Code's
environment, and a login that is an API key (pay per use) is refused.

Scraped comments are untrusted text, so Claude Code is locked down:
- every tool is off (no files, no commands, no web, no MCP servers),
- hooks, skills and slash commands are off,
- it runs in an empty temporary folder, for a single turn,
- the data is fenced in tags and the system prompt says it is data.

Everything here blocks; analysis.py runs it in a thread.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Optional

from . import config

# Model choices in the app. "" = whatever Claude Code is set to use.
MODELS = {"": "Claude Code's default", "opus": "Opus", "sonnet": "Sonnet", "haiku": "Haiku"}

# Logins that use the subscription (claude.ai sign-in, or `claude setup-token`).
SUBSCRIPTION_AUTH = {"claude.ai", "oauth_token"}

# Variables that would make Claude Code bill an API key or another provider.
_STRIP_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)

# Claude Code settings for the run: no hooks, and deny every tool as a second lock.
RUN_SETTINGS = {"disableAllHooks": True, "permissions": {"deny": ["*"]}}

INSTALL_HELP = (
    "Claude Code isn't installed on this computer (the `claude` command wasn't found). "
    "Install it from https://claude.com/claude-code, sign in with `claude auth login`, then restart the backend. "
    "If it is installed somewhere else, put its full path in TT_BACKEND_CLAUDE_PATH in backend/.env."
)
LOGIN_HELP = (
    "Claude Code isn't signed in. Open a terminal, run `claude auth login` and sign in with the Claude "
    "account that has the Pro or Max subscription. Then try again."
)
API_KEY_HELP = (
    "Claude Code is signed in with an API key, which is billed per use. Run `claude auth logout`, then "
    "`claude auth login` and sign in with the Claude subscription account instead."
)
PROVIDER_HELP = (
    "Claude Code is set up to use another provider (Bedrock, Vertex or a gateway), not a Claude subscription. "
    "Run `claude auth login` and sign in with the Claude subscription account."
)


class ClaudeError(Exception):
    """code: not_ready | too_long | limit | timeout | cancelled | failed | busy | ..."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- finding and checking the CLI


def find_cli() -> Optional[str]:
    if config.CLAUDE_CLI_PATH:
        p = Path(config.CLAUDE_CLI_PATH).expanduser()
        return str(p) if p.is_file() else None
    found = shutil.which("claude")
    if found:
        return found
    # The native installer puts it here; the backend may have started before PATH was updated.
    exe = "claude.exe" if os.name == "nt" else "claude"
    for p in (Path.home() / ".local" / "bin" / exe, Path.home() / ".claude" / "local" / exe):
        if p.is_file():
            return str(p)
    return None


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] = "1"
    return env


def _popen_kwargs() -> dict:
    # No console window popping up on Windows.
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def kill(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        # claude.cmd (npm install) starts node as a child: kill the whole tree.
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, **_popen_kwargs())
    else:
        proc.kill()


def check() -> dict:
    """Is Claude Code installed and signed in with a subscription? Never raises."""
    cli = find_cli()
    out = {"ready": False, "installed": bool(cli), "logged_in": False, "auth_method": None, "problem": None}
    if not cli:
        out["problem"] = INSTALL_HELP
        return out
    try:
        r = subprocess.run(
            [cli, "auth", "status"], capture_output=True, timeout=60, env=_env(), stdin=subprocess.DEVNULL,
            **_popen_kwargs(),
        )
        info = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        out["problem"] = f"Couldn't run Claude Code ({cli}): {e}. Try `claude auth status` in a terminal."
        return out
    method = info.get("authMethod") or "none"
    out["auth_method"] = method
    out["logged_in"] = bool(info.get("loggedIn"))
    if not out["logged_in"] or method == "none":
        out["problem"] = LOGIN_HELP
    elif method in ("api_key", "api_key_helper"):
        out["problem"] = API_KEY_HELP
    elif method not in SUBSCRIPTION_AUTH:
        out["problem"] = PROVIDER_HELP
    else:
        out["ready"] = True
    return out


# ---------------------------------------------------------------- one prompt


def command(cli: str, model: str, workdir: str) -> list[str]:
    cmd = [
        cli, "-p",
        "--output-format", "json",
        "--system-prompt-file", os.path.join(workdir, "system-prompt.txt"),
        "--settings", os.path.join(workdir, "settings.json"),
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--max-turns", "1",
        "--permission-mode", "dontAsk",
        "--tools", "",
    ]
    if model:
        cmd += ["--model", model]
    # Variadic option: keep it last so it can't swallow anything after it.
    cmd += ["--disallowedTools", "*"]
    return cmd


def run(
    system_prompt: str,
    prompt: str,
    model: str = "",
    on_start: Optional[Callable[[subprocess.Popen], None]] = None,
) -> dict:
    """
    Send one prompt and wait for the answer. Blocks. on_start(proc) gets the
    process so another thread can kill() it. Returns {"text", "model_used",
    "duration_ms"}; raises ClaudeError.
    """
    cli = find_cli()
    if not cli:
        raise ClaudeError("not_ready", INSTALL_HELP)
    with tempfile.TemporaryDirectory(prefix="tt-claude-") as tmp:
        Path(tmp, "system-prompt.txt").write_text(system_prompt, encoding="utf-8")
        Path(tmp, "settings.json").write_text(json.dumps(RUN_SETTINGS), encoding="utf-8")
        work = Path(tmp, "work")
        work.mkdir()
        proc = subprocess.Popen(
            command(cli, model, tmp), cwd=work, env=_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_popen_kwargs(),
        )
        if on_start:
            on_start(proc)
        try:
            out, err = proc.communicate(prompt.encode("utf-8"), timeout=config.CLAUDE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            kill(proc)
            proc.communicate()
            raise ClaudeError(
                "timeout",
                f"Claude Code didn't answer within {config.CLAUDE_TIMEOUT_SECONDS:.0f} seconds, so it was stopped.",
            )
    return parse_output(proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


def parse_output(returncode: int, out: str, err: str) -> dict:
    try:
        data = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
    except ValueError:
        data = {}
    result = (data.get("result") or "").strip()
    if data.get("is_error") or returncode != 0 or not result:
        msg = result or err.strip()[-1000:] or f"Claude Code stopped with exit code {returncode}."
        if re.search(r"prompt is too long|context (window|length)|too many tokens", msg, re.I):
            raise ClaudeError("too_long", f"The text was too long for Claude. (Claude Code said: {msg})")
        if re.search(r"not (signed|logged) in|/login|authentication", msg, re.I):
            raise ClaudeError("not_ready", f"{LOGIN_HELP} (Claude Code said: {msg})")
        if re.search(r"usage limit|rate limit|limit reached", msg, re.I):
            raise ClaudeError(
                "limit", f"The Claude subscription's usage limit was reached. Try again later. (Claude Code said: {msg})"
            )
        raise ClaudeError("failed", msg)
    return {
        "text": result,
        "model_used": next(iter(data.get("modelUsage") or {}), None),
        "duration_ms": data.get("duration_ms"),
    }
