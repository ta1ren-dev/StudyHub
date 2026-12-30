"""Configuration loader combining .env secrets and config.yaml user settings."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from studyhub.logging_setup import register_secrets

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

DEFAULT_URGENT_KEYWORDS: tuple[str, ...] = (
    "отмен",
    "перенос",
    "срочно",
    "дедлайн",
    "экзамен",
    "зачет",
    "аудитор",
)


class EnvSecrets(BaseSettings):
    """Secrets loaded exclusively from .env / environment variables. Never logged."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    moodle_token: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: SecretStr | None = None
    telegram_proxy_secret: SecretStr | None = None
    vk_access_token: SecretStr | None = None
    ticktick_api_token: SecretStr | None = None

    @field_validator(
        "moodle_token",
        "telegram_bot_token",
        "telegram_chat_id",
        "telegram_proxy_secret",
        "vk_access_token",
        "ticktick_api_token",
        mode="before",
    )
    @classmethod
    def _empty_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    def secret_values(self) -> list[str]:
        """Return unwrapped secret values strictly for registering with the log redactor."""
        values: list[str] = []
        for field_name in (
            "moodle_token",
            "telegram_bot_token",
            "telegram_chat_id",
            "telegram_proxy_secret",
            "vk_access_token",
            "ticktick_api_token",
        ):
            secret = getattr(self, field_name)
            if secret is not None:
                raw = secret.get_secret_value().strip()
                if raw:
                    values.append(raw)
        return values

    def presence_summary(self) -> dict[str, bool]:
        """Return boolean configured status per secret key without revealing any values."""
        return {
            "MOODLE_TOKEN": self.moodle_token is not None,
            "TELEGRAM_BOT_TOKEN": self.telegram_bot_token is not None,
            "TELEGRAM_CHAT_ID": self.telegram_chat_id is not None,
            "TELEGRAM_PROXY_SECRET": self.telegram_proxy_secret is not None,
            "VK_ACCESS_TOKEN": self.vk_access_token is not None,
            "TICKTICK_API_TOKEN": self.ticktick_api_token is not None,
        }


class SubgroupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default: str | None = None
    by_subject: dict[str, str | list[str] | None] = Field(default_factory=dict)
    unmatched_policy: Literal["keep_and_warn", "drop_and_warn"] = "keep_and_warn"


class ScheduleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["uni_web"] = "uni_web"
    api_url: AnyHttpUrl
    group_id: str = Field(min_length=1)
    horizon_days: int = Field(14, ge=7, le=30)
    optional_blocks_time: bool = False
    request_timeout_seconds: float = Field(15.0, gt=0)
    subgroups: SubgroupConfig = Field(default_factory=SubgroupConfig)
    pe_group: str | None = None


class MoodleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: AnyHttpUrl
    service: str = "moodle_mobile_app"
    poll_interval_minutes: int = Field(15, ge=5, le=120)
    file_poll_interval_minutes: int = Field(60, ge=5, le=1440)
    active_only: bool = True
    tracked_courses: list[str | int] = Field(default_factory=list)
    ignored_courses: list[str | int] = Field(default_factory=list)
    request_timeout_seconds: float = Field(20.0, gt=0)
    course_aliases: dict[str, str | int] = Field(default_factory=dict)


class MonitorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    morning_digest_time: str = "07:30"
    deadline_horizon_days: int = Field(7, ge=1, le=30)
    file_changes_window_hours: int = Field(24, ge=1, le=168)
    urgent_keywords: list[str] = Field(default_factory=lambda: list(DEFAULT_URGENT_KEYWORDS))

    @field_validator("morning_digest_time")
    @classmethod
    def _validate_hhmm(cls, value: str) -> str:
        if not _HHMM_RE.match(value.strip()):
            raise ValueError("morning_digest_time must be in HH:MM (24-hour) format")
        return value.strip()


class NotifierToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True


class TelegramNotifierConfig(NotifierToggle):
    api_base_url: AnyHttpUrl = AnyHttpUrl("https://api.telegram.org")


class NotifiersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    telegram: TelegramNotifierConfig = Field(default_factory=TelegramNotifierConfig)
    win_toast: NotifierToggle = Field(default_factory=NotifierToggle)


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    provider: Literal["cli", "mock"] = "cli"
    cli_command: str = "agy -p"
    timeout_seconds: int = Field(120, ge=10, le=600)


class BundlerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_preview_lines: int = Field(20, ge=5, le=100)
    max_bundle_chars: int = Field(400_000, ge=10_000)


class AppConfig(BaseModel):
    """Typed user settings loaded from config.yaml."""

    model_config = ConfigDict(extra="forbid")

    timezone: str = "Asia/Tomsk"
    moodle: MoodleConfig
    schedule: ScheduleConfig
    monitor: MonitorConfig = Field(default_factory=MonitorConfig)
    notifiers: NotifiersConfig = Field(default_factory=NotifiersConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    bundler: BundlerConfig = Field(default_factory=BundlerConfig)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(
                f"Unknown IANA timezone '{value}'. Ensure 'tzdata' is installed."
            ) from exc
        return value

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class StudyHubPaths:
    """Resolved workspace paths so CLI and tests never rely on hardcoded global locations."""

    root: Path
    config_file: Path
    env_file: Path
    state_dir: Path
    output_dir: Path
    courses_dir: Path
    log_file: Path
    overrides_file: Path
    upstream_schedule_file: Path
    moodle_hashes_file: Path
    monitor_state_file: Path
    schedule_human_file: Path
    schedule_agent_file: Path

    @classmethod
    def from_root(
        cls,
        root: Path,
        *,
        config_file: Path | None = None,
        env_file: Path | None = None,
    ) -> StudyHubPaths:
        resolved_root = root.resolve()
        state_dir = resolved_root / "state"
        output_dir = resolved_root / "output"
        courses_dir = resolved_root / "courses"
        return cls(
            root=resolved_root,
            config_file=(config_file or (resolved_root / "config.yaml")).resolve(),
            env_file=(env_file or (resolved_root / ".env")).resolve(),
            state_dir=state_dir,
            output_dir=output_dir,
            courses_dir=courses_dir,
            log_file=state_dir / "studyhub.log",
            overrides_file=state_dir / "schedule_overrides.yaml",
            upstream_schedule_file=state_dir / "schedule_upstream.json",
            moodle_hashes_file=state_dir / "moodle_hashes.json",
            monitor_state_file=state_dir / "monitor_state.json",
            schedule_human_file=output_dir / "schedule_human.md",
            schedule_agent_file=output_dir / "schedule_agent.json",
        )


@dataclass(frozen=True)
class SettingsBundle:
    config: AppConfig
    secrets: EnvSecrets
    paths: StudyHubPaths


def load_settings(
    *,
    config_path: Path | None = None,
    env_path: Path | None = None,
    root_dir: Path | None = None,
) -> SettingsBundle:
    """Load config.yaml + .env, register secrets with the redactor, and return SettingsBundle."""
    if root_dir is None:
        root_dir = config_path.resolve().parent if config_path is not None else Path.cwd()

    paths = StudyHubPaths.from_root(root_dir, config_file=config_path, env_file=env_path)
    if not paths.config_file.exists():
        raise FileNotFoundError(
            f"Config file not found: {paths.config_file}. "
            "Copy config.example.yaml to config.yaml and adjust your settings."
        )

    raw_yaml = yaml.safe_load(paths.config_file.read_text(encoding="utf-8")) or {}
    if not isinstance(raw_yaml, dict):
        raise ValueError(f"Expected YAML mapping at top level of {paths.config_file}")

    config = AppConfig.model_validate(raw_yaml)
    secrets = EnvSecrets(_env_file=paths.env_file if paths.env_file.exists() else None)
    register_secrets(secrets.secret_values())
    return SettingsBundle(config=config, secrets=secrets, paths=paths)
