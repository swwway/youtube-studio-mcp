"""youtube-studio-mcp CLI.

  youtube-studio-mcp serve                              MCP server over stdio (what the MCP client starts)
  youtube-studio-mcp auth-init [--client-secret FILE]   print the Google consent URL (installs the client JSON first)
  youtube-studio-mcp auth-finish 'http://localhost:8765/?state=..&code=..'
  youtube-studio-mcp status                             OAuth, quota, configured channel — no network
  youtube-studio-mcp whoami                             channel the token is authorized for (1 quota unit)
  youtube-studio-mcp approve TOKEN                      your yes to a change, when the MCP client cannot ask you itself
  youtube-studio-mcp tools [TOOL]                       the tools and their arguments (* required); one tool in full
  youtube-studio-mcp call TOOL '{"json": "arguments"}'  one tool call, or @file.json; what cannot be undone asks you here
                                                        exit code: 0 answered, 1 failed, 2 wrong call, 3 server broke, 4 refused
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from youtube_studio_mcp.api_layer import oauth
from youtube_studio_mcp.core.config import ConfigError, load_config


def main(said_yes: bool = False) -> int:
    """`said_yes` is for a program that has already asked the user about this very call. There is no option for it: an agent
    with a shell would put it in by itself."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('serve')
    ai = sub.add_parser('auth-init')
    ai.add_argument('--client-secret', type=Path, help='downloaded client_secret*.json; moved into YTS_HOME (0600)')
    af = sub.add_parser('auth-finish')
    af.add_argument('redirect_url')
    sub.add_parser('status')
    sub.add_parser('whoami')
    sub.add_parser('approve').add_argument('token')
    sub.add_parser('tools').add_argument('tool', nargs='?')
    ca = sub.add_parser('call')
    ca.add_argument('tool')
    ca.add_argument('arguments', nargs='?', default='{}')
    a = ap.parse_args()

    if a.cmd == 'serve':
        from youtube_studio_mcp.server import main as serve
        serve()
        return 0
    try:
        if a.cmd == 'tools':
            from youtube_studio_mcp.calls import show_tools
            return show_tools(a.tool)
        cfg = load_config()
        if a.cmd == 'call':
            from youtube_studio_mcp.calls import call
            return call(cfg, a.tool, a.arguments, said_yes)
        cfg.ensure_home()
        if a.cmd == 'auth-init':
            if a.client_secret:
                print('client secret installed:', oauth.install_client_secret(cfg, a.client_secret))
            url = oauth.start_auth(cfg)
            print('1. Open this URL in a browser signed in to the channel owner account and pick the channel:\n')
            print(url)
            print('\n2. Google redirects to http://localhost:8765/?state=...&code=... — the page will not load, that is fine.')
            print(f"3. Copy that address and run:  {sys.argv[0]} auth-finish '<address>'   (single-use, valid a few minutes)")
        elif a.cmd == 'auth-finish':
            print(json.dumps(oauth.finish_auth(cfg, a.redirect_url), indent=1))
            return _whoami(cfg)
        elif a.cmd == 'status':
            from youtube_studio_mcp.core.store import Store
            print(json.dumps({'channel_id': cfg.channel_id, 'home': str(cfg.home), 'auth': oauth.auth_status(cfg),
                              'quota': Store(cfg.db_path, cfg.daily_quota).quota_status()}, indent=1, ensure_ascii=False))
        elif a.cmd == 'whoami':
            return _whoami(cfg)
        elif a.cmd == 'approve':
            return _approve(cfg, a.token)
    except oauth.AuthRequired as e:
        print(f'AUTH: {e}', file=sys.stderr)
        return 2
    except ConfigError as e:
        print(f'CONFIG: {e}', file=sys.stderr)
        return 2
    return 0


def _approve(cfg, token: str) -> int:
    from youtube_studio_mcp.core.store import Store
    if not sys.stdin.isatty():
        print('approve is for a person at a terminal: the answer is typed, not piped', file=sys.stderr)
        return 2
    store = Store(cfg.db_path, cfg.daily_quota)
    question = store.question(token)
    if not question:
        print('nothing waits for an answer under this token: it is unknown, used or older than 30 minutes', file=sys.stderr)
        return 3
    print(''.join(c if c.isprintable() else ' ' for c in question))
    if input('Type yes to allow it: ').strip().lower() != 'yes':
        print('not allowed, nothing changes')
        return 1
    if not store.approve(token, question):
        print('the question has changed meanwhile: run the command again', file=sys.stderr)
        return 3
    print('allowed once: the assistant can repeat its call now')
    return 0


def _whoami(cfg) -> int:
    from googleapiclient.discovery import build
    from youtube_studio_mcp.core.store import Store
    yt = build('youtube', 'v3', credentials=oauth.load_credentials(cfg), cache_discovery=False)
    store = Store(cfg.db_path, cfg.daily_quota)
    store.ensure_budget(1)
    items = yt.channels().list(part='id,snippet', mine=True).execute().get('items') or []
    store.charge('data', 'channels.list', 1)
    if not items:
        print('the authorized account has no channel: pick the Brand account at consent', file=sys.stderr)
        return 3
    ch = items[0]
    print(f'authorized channel: {ch["id"]}  "{ch["snippet"]["title"]}"')
    if cfg.channel_id and ch['id'] != cfg.channel_id:
        print(f'MISMATCH: YOUTUBE_CHANNEL_ID={cfg.channel_id}; the server will not work with this sign-in. Re-run '
              'auth-init and pick the right channel.', file=sys.stderr)
        return 4
    return 0


if __name__ == '__main__':
    sys.exit(main())
