import unicodedata
from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator

from . import config


class JobSettings(BaseModel):
    """What a preset stores: a job's settings, where the search term and the limits may be left empty."""

    source: Literal["keyword", "hashtag"] = Field(description="Find videos by TikTok search or by hashtag.")
    query: str = Field(default="", max_length=200, description="Search term, or hashtag name (with or without #).")

    # Filter. Empty keywords: for a keyword job the query words are used, for a
    # hashtag job there is no keyword check.
    keywords: Optional[str] = Field(default=None, max_length=500)
    match_caption: bool = True
    match_hashtags: bool = True
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    min_views: Optional[int] = Field(default=None, ge=0, description="Empty means no minimum.")

    # Limits.
    max_videos: Optional[int] = Field(default=None, ge=1, le=5000,
                                      description="How many videos to look at before stopping.")
    max_results: Optional[int] = Field(default=None, ge=1, description="Stop early after this many matches.")

    include_comments: bool = True
    comment_limit: Optional[int] = Field(default=None, ge=1, le=5000,
                                         description="Per video; replies count toward it.")

    ask_claude: bool = Field(default=False, description="When the job is done, send its comments to Claude Code "
                                                        "with the saved prompt.")

    @model_validator(mode="after")
    def _check_settings(self):
        self.query = self.query.strip()
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from is after date_to")
        return self


class JobCreate(JobSettings):
    query: str = Field(min_length=1, max_length=200, description="Search term, or hashtag name (with or without #).")
    max_videos: int = Field(default_factory=lambda: config.DEFAULT_MAX_VIDEOS, ge=1, le=5000,
                            description="How many videos to look at before stopping.")
    comment_limit: int = Field(default_factory=lambda: config.DEFAULT_COMMENT_LIMIT, ge=1, le=5000,
                               description="Per video; replies count toward it.")

    @model_validator(mode="after")
    def _check_query(self):
        if self.source == "hashtag":
            self.query = self.query.lstrip("#").strip()
        if not self.query:
            raise ValueError("query is empty")
        return self

    def params(self) -> dict:
        p = self.model_dump(mode="json", exclude={"source", "query", "ask_claude"})
        if not p["keywords"] and self.source == "keyword":
            p["keywords"] = self.query
        return p


class PresetSave(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    settings: JobSettings

    @field_validator("name", mode="before")
    @classmethod
    def _clean_name(cls, v):
        # NFC, so an accent typed as a separate character doesn't make a second "same" name.
        return unicodedata.normalize("NFC", " ".join(v.split())) if isinstance(v, str) else v


class AddAccountRequest(BaseModel):
    # The allowed characters also keep quotes out: pytok builds its SQL from the username.
    username: str = Field(max_length=254, pattern=r"^[A-Za-z0-9._+\-@]+$",
                          description="What you type into TikTok to sign in: email or username.")
    password: Optional[SecretStr] = Field(default=None, max_length=256,
                                          description="Needed unless `manual`. pytok stores it in ~/.pytok.")
    manual: bool = Field(default=False, description="Sign in by hand in the browser window; no password is stored.")

    @field_validator("username", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _password_needed(self):
        if not self.manual and not (self.password and self.password.get_secret_value()):
            raise ValueError("Enter the password, or choose to sign in by hand")
        return self


class LoginRequest(BaseModel):
    manual: bool = Field(default=False, description="Sign in by hand in the browser window (for captchas) "
                                                     "instead of typing the stored password.")


_MODEL = Field(default="", max_length=20, description='"" (Claude Code\'s default), "opus", "sonnet" or "haiku"')


class ClaudeAsk(BaseModel):
    prompt: str = Field(min_length=1, max_length=20_000, description='Prompt for Claude. "{query}" becomes the '
                                                                     "job's search term or hashtag.")
    model: str = _MODEL


class ClaudeSettings(BaseModel):
    """The saved prompt (and model) the web app starts from and auto-send uses."""
    prompt: str = Field(default="", max_length=20_000)
    model: str = _MODEL


class ClaudeAuto(BaseModel):
    enabled: bool
