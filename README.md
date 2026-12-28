# TikTok scraper backend

A local FastAPI server around [pytok](../pytok). A job finds videos by TikTok
keyword search or by hashtag, keeps the ones that pass its filter, and
optionally saves their comments. Results go to SQLite and can be downloaded as
JSON or CSV.

## Run it

```powershell
cd backend
uv sync
uv run backend            # http://127.0.0.1:8000, try it at /docs
```

Run one process only (no `--workers`). There is one TikTok account and one
browser, and a single worker runs jobs one at a time.

Add the TikTok account from the web app: **Log in to TikTok** at the top right,
or `POST /account`. A TikTok window opens on this computer and signs in with the
password you gave, or you sign in there by hand. Only an account that signed in
is kept. There is one account, so adding another replaces the current one, once
the new one is signed in. pytok stores a typed password unencrypted in
`~/.pytok/accounts.db`; signing in by hand stores no password.

If the server was killed mid-job it frees the account on the next start. A job
that was running then is queued again.

When TikTok expires the session, log in again from the web app (the account
button at the top right) or with `POST /account/login`. No restart is needed:
the running job goes back in line, the scraping browser closes, a visible
TikTok window opens on this computer for the sign-in (with the saved password,
or by hand with `"manual": true` for a captcha), and jobs carry on afterwards.
This does what `pytok.accounts.cli login --force-relogin` and `activate` did.

Tests use a fake TikTok session, so they need no browser or account:
`uv run pytest`

## Ask Claude Code about a job's comments

The job page has an **Ask Claude Code** card. It sends every comment and reply
of the job (with each video's caption, author and views) and your prompt to
Claude Code, the `claude` command on this computer, and shows the answer.

- Uses Claude Code's own sign-in (a Claude Pro or Max subscription). Sign in
  once in a terminal with `claude auth login`. API keys are never used:
  `ANTHROPIC_API_KEY` and similar variables are removed first, and an API-key
  login is refused. The backend finds `claude` on PATH (or in `~/.local/bin`);
  otherwise set `TT_BACKEND_CLAUDE_PATH`. Restart the backend after installing.
- The prompt is yours: save it once and it is kept in the database. `{query}`
  in it becomes the job's search term or hashtag. Claude answers in the
  language the prompt asks for.
- Claude cites short IDs (`[V3]` = the job's 3rd video, `[V3.C2]` its 2nd
  comment, `[V3.C2.R1]` a reply), and the saved answer links them to TikTok.
- Big jobs are sent in parts of `TT_BACKEND_CLAUDE_PART_CHARS` characters
  (default 120,000), then Claude combines the part answers into one. A part
  Claude finds too long is halved and sent again.
- Scraped text is untrusted, so Claude Code runs with every tool off (no files,
  commands, web or MCP), no hooks, one turn, in an empty temporary folder.
- One question at a time. Answers are saved in `data/claude_answers/job<id>/`
  as JSON and Markdown, and deleted with the job.
- "Send to Claude Code when the job is done": start a job with
  `"ask_claude": true`. When it is done the saved prompt is sent, waiting in
  line if Claude Code is busy. The job's `claude_auto.state` is waiting,
  queued, sent or skipped (with a `reason`).

## Endpoints

| | |
|---|---|
| `POST /jobs` | Start a job. See the body below. |
| `GET /jobs`, `GET /jobs/{id}` | Status, `scanned` / `matched` / `comments` counts, error |
| `GET /jobs/events` | Server-sent events with live job updates |
| `POST /jobs/{id}/pause` · `/resume` · `/cancel` | A resumed job walks its listing again and skips videos it already saved |
| `DELETE /jobs/{id}` | Also deletes videos no other job found |
| `GET\|POST /presets`, `PUT\|DELETE /presets/{id}` | Saved settings for the new-job form: `{"name": "...", "settings": {...}}`, where `settings` is a `POST /jobs` body whose `query` and limits may be empty. 409 if the name is taken. |
| `GET /jobs/{id}/videos?offset=&limit=` | Matched videos, in the order found |
| `GET /videos/{id}` | One video with all its comments and replies |
| `GET /videos/{id}/comments?offset=&limit=` | A page of top-level comments, oldest first, each with its `replies` |
| `GET /jobs/{id}/comments?offset=&limit=&q=&video_id=` | Every comment and reply of the job's videos as one flat list (a reply has `parent_cid`). `q` searches the text with the filter's rule: accents and case ignored, every word must appear. |
| `GET /jobs/{id}/export?format=json\|csv` | Download. The CSV opens in Excel with Vietnamese intact. |
| `GET /jobs/{id}/comments/export?format=json\|csv&q=` | Download the job's comments, one row per comment or reply |
| `GET /claude/status` | Is Claude Code installed and signed in with a subscription; model choices |
| `GET\|PUT /claude/settings` | The saved prompt and model, `{"prompt": "...", "model": "sonnet"}` |
| `GET /jobs/{id}/claude` | Running (with `phase`, `part` of `parts`), last error, latest answer (`markdown` has links) |
| `POST /jobs/{id}/claude` | Body `{"prompt": "...", "model": ""}`. Starts in the background; 409 if busy |
| `POST /jobs/{id}/claude/cancel` | Stop it |
| `GET /jobs/{id}/claude/answer.md` | Download the latest answer as Markdown |
| `PUT /jobs/{id}/claude/auto` | `{"enabled": true}`: send when done, until it has been sent |
| `GET /account` | The pool account (handle, `active`, pytok's error) and the state of the last re-login |
| `POST /account` | Body `{"username": "…", "password": "…", "manual": false}`. Add an account and sign it in, replacing the current one; poll `GET /account`. `manual` needs no password. 409 if a login is running. |
| `POST /account/login` | Body `{"manual": false}`. Pause jobs and sign in again in a visible browser; poll `GET /account`. 409 if one is running. |
| `POST /account/login/cancel` | Stop a running login; jobs carry on with the old session |

```json
{
  "source": "keyword",          // or "hashtag"
  "query": "nhân viên kho",     // search term, or hashtag with or without #
  "keywords": null,             // filter words; empty = the query (keyword jobs) or no check (hashtag jobs)
  "match_caption": true,
  "match_hashtags": true,
  "date_from": "2026-11-01",    // optional, inclusive
  "date_to": null,
  "min_views": null,            // empty = no minimum
  "max_videos": 200,            // videos to look at
  "max_results": null,          // stop after this many matches
  "include_comments": true,
  "comment_limit": 100,         // per video, replies included
  "ask_claude": false           // send to Claude Code with the saved prompt when done
}
```

Matching ignores accents and case, and every filter word must appear. The rule
and how to change it are in `src/backend/filters.py`.

## Files

`data/scraper.db` (git-ignored) holds jobs, videos, comments and presets. A video found
by several jobs is stored once and its stats are refreshed each time. Comments
belong to the video, so they are stored once too and refreshed whenever a job
fetches them again. `comments_fetched_at` on a video says when its last comment
fetch ran to the end; a resumed job fetches the comments of a video it was
stopped on.

pytok's own account database and browser profile live in `~/.pytok`, outside
the repo. Both contain personal data or a TikTok login: keep them off GitHub.
