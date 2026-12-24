"""OAuth 2.0 for one channel. Two steps, so it also works on a server without a browser:

auth-init   -> prints the Google consent URL (PKCE), remembers state + verifier in a 0600 file
auth-finish -> takes the http://localhost:8765/?state=..&code=.. URL the browser was sent to, saves token.json (0600)

Testing-mode consent screens issue refresh tokens that die 7 days after consent; we record obtained_at
and turn Google's `invalid_grant` into a clear "run auth-init again" message.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from youtube_studio_mcp.core.config import Config

SCOPES = [
    'https://www.googleapis.com/auth/youtube',
    'https://www.googleapis.com/auth/youtube.force-ssl',
    'https://www.googleapis.com/auth/yt-analytics.readonly',
]
REDIRECT_URI = 'http://localhost:8765/'
TESTING_REFRESH_DAYS = 7
REAUTH = 'youtube-studio-mcp auth-init  (then auth-finish \'<redirect URL>\'); see docs/OAUTH_SETUP.md'


class AuthRequired(Exception):
    pass


class AuthExpired(AuthRequired):
    pass


def _write_private(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # a .tmp left by a crash keeps its old mode: O_CREAT sets the mode only for a new file
    with os.fdopen(fd, 'w') as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def install_client_secret(cfg: Config, source: Path) -> Path:
    """Move a downloaded client_secret*.json into YTS_HOME (0600) and remove the original upload."""
    if not source.is_file():
        raise AuthRequired(f'{source}: no such file')
    installed = cfg.client_secret_path
    same = installed.exists() and source.samefile(installed)
    if not same and (source.is_symlink() or source.stat().st_nlink > 1):
        raise AuthRequired(f'{source} is a link: give the file itself, or a readable copy of the secret stays behind')
    try:
        data = json.loads(source.read_text())
    except ValueError:
        raise AuthRequired(f'{source} is not the JSON file that Google Cloud gives for an OAuth client') from None
    if not isinstance(data, dict) or not isinstance(data.get('installed'), dict):
        raise AuthRequired('client secret must be an OAuth client of type "Desktop app" (key "installed")')
    cfg.ensure_home()
    _write_private(installed, data)
    if not source.samefile(installed):
        source.unlink()
    return installed


def start_auth(cfg: Config) -> str:
    from google_auth_oauthlib.flow import Flow
    if not cfg.client_secret_path.exists():
        raise AuthRequired(f'no {cfg.client_secret_path}: download the Desktop OAuth client JSON and run '
                           'auth-init --client-secret <file>')
    flow = Flow.from_client_secrets_file(str(cfg.client_secret_path), scopes=SCOPES, redirect_uri=REDIRECT_URI)
    url, state = flow.authorization_url(access_type='offline', prompt='consent', include_granted_scopes='true')
    _write_private(cfg.pending_auth_path, {'state': state, 'code_verifier': flow.code_verifier,
                                           'created_at': datetime.now(timezone.utc).isoformat()})
    return url


def finish_auth(cfg: Config, redirected_url: str) -> dict[str, Any]:
    from google_auth_oauthlib.flow import Flow
    if not cfg.pending_auth_path.exists():
        raise AuthRequired('no pending auth: run auth-init first')
    pending = json.loads(cfg.pending_auth_path.read_text())
    q = parse_qs(urlparse(redirected_url.strip()).query)
    if q.get('error'):
        raise AuthRequired(f'Google returned error={q["error"][0]}')
    if q.get('state', [''])[0] != pending['state']:
        raise AuthRequired('state mismatch: use the URL from the latest auth-init')
    code = q.get('code', [''])[0]
    if not code:
        raise AuthRequired('no ?code= in the URL')
    flow = Flow.from_client_secrets_file(str(cfg.client_secret_path), scopes=SCOPES, redirect_uri=REDIRECT_URI,
                                         state=pending['state'], code_verifier=pending['code_verifier'])
    flow.fetch_token(code=code)
    creds = flow.credentials
    if not creds.refresh_token:
        raise AuthRequired('Google gave no refresh token: remove the app at myaccount.google.com/permissions and retry')
    info = json.loads(creds.to_json())
    info['obtained_at'] = datetime.now(timezone.utc).isoformat()
    _write_private(cfg.token_path, info)
    cfg.pending_auth_path.unlink(missing_ok=True)
    return auth_status(cfg)


def _age_days(info: dict[str, Any]) -> float | None:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(info['obtained_at'])).total_seconds() / 86400
    except (KeyError, ValueError):
        return None


def auth_status(cfg: Config) -> dict[str, Any]:
    st: dict[str, Any] = {'client_secret_present': cfg.client_secret_path.exists(), 'authorized': False,
                          'app_mode': cfg.oauth_app_mode}
    if not cfg.token_path.exists():
        st['next_step'] = REAUTH
        return st
    info = json.loads(cfg.token_path.read_text())
    age = _age_days(info)
    granted = set(info.get('scopes') or [])
    st.update(authorized=True, obtained_at=info.get('obtained_at'), age_days=round(age, 2) if age is not None else None,
              missing_scopes=sorted(set(SCOPES) - granted) if granted else [])
    if cfg.oauth_app_mode == 'testing' and age is not None:
        left = TESTING_REFRESH_DAYS - age
        st['refresh_token_days_left'] = round(left, 2)
        if left <= 1:
            st['warning'] = ('consent screen in Testing: the refresh token expires 7 days after consent '
                             f'({max(left, 0):.1f} days left). Re-run auth-init, or publish the app to Production.')
    return st


def load_credentials(cfg: Config):
    """Valid google.oauth2 Credentials or AuthRequired/AuthExpired with the exact next step."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if not cfg.token_path.exists():
        raise AuthRequired(f'not authorized yet: {REAUTH}')
    info = json.loads(cfg.token_path.read_text())
    missing = set(SCOPES) - set(info.get('scopes') or SCOPES)
    if missing:
        raise AuthRequired(f'token lacks scopes {sorted(missing)}: {REAUTH}')
    creds = Credentials.from_authorized_user_info(info, SCOPES)
    if not creds.valid:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            age = _age_days(info)
            hint = ''
            if 'invalid_grant' in str(e):
                hint = (f' The refresh token was revoked or expired (obtained {age:.1f} days ago; consent screens in '
                        'Testing expire refresh tokens after 7 days).') if age is not None else ' Token revoked or expired.'
            raise AuthExpired(f'token refresh failed ({str(e)[:120]}).{hint} {REAUTH}') from None
        info.update(json.loads(creds.to_json()))
        _write_private(cfg.token_path, info)
    return creds
