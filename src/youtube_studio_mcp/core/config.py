"""Configuration from environment variables. Secrets never live in the repository: only paths to files outside it."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

CHANNEL_RE = re.compile(r'UC[\w-]{22}')
VIDEO_RE = re.compile(r'[\w-]{11}')
DEFAULT_CDP = 'http://127.0.0.1:9222'
TRUE = ('1', 'true', 'yes', 'on')


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    home: Path
    channel_id: str | None
    cdp_endpoint: str
    oauth_app_mode: str  # 'testing' (refresh token lives 7 days) | 'production'
    daily_quota: int
    studio_enabled: bool = False
    editing_enabled: bool = False
    allow_public_longform: bool = False

    @property
    def db_path(self) -> Path:
        return self.home / 'youtube_studio.db'

    @property
    def client_secret_path(self) -> Path:
        return self.home / 'client_secret.json'

    @property
    def token_path(self) -> Path:
        return self.home / 'token.json'

    @property
    def pending_auth_path(self) -> Path:
        return self.home / 'oauth_pending.json'

    @property
    def screenshots_dir(self) -> Path:
        return self.home / 'screenshots'

    def owns(self, path: Path) -> bool:
        """True for a file inside YTS_HOME (tokens, database, screenshots): such a file is never uploaded."""
        return self.home.exists() and any(p.exists() and p.samefile(self.home) for p in path.resolve().parents)

    def ensure_home(self) -> None:
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.home, 0o700)


def _default_home(env: dict[str, str]) -> Path:
    base = env.get('XDG_CONFIG_HOME')
    return (Path(base) if base else Path.home() / '.config') / 'youtube-studio-mcp'


def _flag(env: dict[str, str], name: str) -> bool:
    return (env.get(name) or '').strip().lower() in TRUE


def load_config(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    channel = env.get('YOUTUBE_CHANNEL_ID') or None
    if channel and not CHANNEL_RE.fullmatch(channel):
        raise ConfigError(f'YOUTUBE_CHANNEL_ID is not a channel id (UC + 22 chars): {channel!r}')
    cdp = env.get('YTS_CDP_ENDPOINT') or DEFAULT_CDP
    if not re.fullmatch(r'http://(127\.0\.0\.1|localhost):\d{2,5}', cdp):
        raise ConfigError('YTS_CDP_ENDPOINT must be a loopback http://127.0.0.1:<port> address')
    mode = (env.get('YTS_OAUTH_APP_MODE') or 'testing').lower()
    if mode not in ('testing', 'production'):
        raise ConfigError('YTS_OAUTH_APP_MODE must be testing or production')
    quota = env.get('YTS_DAILY_QUOTA') or '10000'
    if not quota.isdigit() or int(quota) < 1:
        raise ConfigError('YTS_DAILY_QUOTA must be a positive integer')
    return Config(
        home=Path(env['YTS_HOME']).expanduser() if env.get('YTS_HOME') else _default_home(env),
        channel_id=channel,
        cdp_endpoint=cdp,
        oauth_app_mode=mode,
        daily_quota=int(quota),
        studio_enabled=_flag(env, 'YTS_ENABLE_STUDIO'),
        editing_enabled=_flag(env, 'YTS_ENABLE_EDITING'),
        allow_public_longform=_flag(env, 'YTS_ALLOW_PUBLIC_LONGFORM'),
    )
