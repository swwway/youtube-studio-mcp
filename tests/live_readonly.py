"""Live, read-only check against your own channel. Never saves. Prints GREEN / RED / NOT VERIFIED per check; exit 1 on any RED.

  python tests/live_readonly.py --video ID --duration-s N [--card-title "Other video title"]

API: runs only if token.json exists (list_videos + channel analytics, a few quota units), else NOT VERIFIED.
Browser: attaches to your Chrome, checks Studio channel, rehearses cut / end screen / card
(every step up to Save, then the tab closes unsaved) and re-opens the editor: it must be ready, with nothing to undo.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from youtube_studio_mcp.core.config import load_config
from youtube_studio_mcp.studio_browser import editor
from youtube_studio_mcp.studio_browser.session import StudioSession, session_status

results: list[tuple[str, str, str]] = []


def mark(check: str, status: str, evidence: str) -> None:
    results.append((check, status, evidence))
    print(f'{status:13} {check}: {evidence}', flush=True)


def api_checks(cfg) -> None:
    if not cfg.token_path.exists():
        mark('live API read', 'NOT VERIFIED', 'no token.json: run youtube-studio-mcp auth-init / auth-finish (docs/OAUTH_SETUP.md)')
        return
    from youtube_studio_mcp.api_layer.youtube_client import YouTubeClient
    from youtube_studio_mcp.core.policy_gate import PolicyGate
    from youtube_studio_mcp.core.store import Store
    c = YouTubeClient(cfg, Store(cfg.db_path, cfg.daily_quota), PolicyGate(cfg.channel_id))
    try:
        vids = c.list_videos(5, fresh=True)
        mark('live API list_videos', 'GREEN', f'{len(vids["videos"])} videos of {vids["channel_title"]}')
        a = c.channel_analytics(fresh=True)
        mark('live API channel analytics', 'GREEN', f'views {a["totals"].get("views")} in {a["period"]}')
    except Exception as e:
        mark('live API read', 'RED', f'{type(e).__name__}: {str(e)[:200]}')


async def editor_untouched(cfg, vid: str) -> tuple[bool, str]:
    async with StudioSession(cfg) as s:
        st = await editor.open_editor(s, vid)
        undo_off = await s.page.locator('#undo-button').evaluate(
            "e => e.hasAttribute('disabled') || e.getAttribute('aria-disabled') === 'true'")
        return st['state'] == 'ready' and undo_off, f'editor {st["state"]}, undo disabled={undo_off}'


async def rehearse(cfg, name: str, fn) -> None:
    try:
        async with StudioSession(cfg) as s:
            await s.assert_channel(cfg.channel_id)
            out = await fn(s)
        ok = out.get('saved') is False and out.get('pre_save_screenshot')
        mark(f'rehearse {name}', 'GREEN' if ok else 'RED',
             f'{"; ".join(s.log[-4:])} | screenshot {Path(out.get("pre_save_screenshot") or "-").name} | {out.get("state", "")}')
    except Exception as e:
        mark(f'rehearse {name}', 'RED', f'{type(e).__name__}: {str(e)[:240]}')


async def browser_checks(cfg, vid: str, duration: int, card_title: str | None) -> None:
    try:
        st = await session_status(cfg)
        mark('attach + Studio channel', 'GREEN' if st['ready'] else 'RED',
             f'Chrome {st["chrome"]} at {st["cdp_endpoint"]}, Studio channel {st["signed_in_channel"]}, lang {st["studio_language"]}')
        if not st['ready']:
            return
    except Exception as e:
        mark('attach + Studio channel', 'RED', f'{type(e).__name__}: {str(e)[:200]}')
        return
    plan = editor.plan_cuts(duration, trim_start='0:00:05', cuts=[{'start': '0:10:00', 'end': '0:10:30'}])
    await rehearse(cfg, 'trim+cut', lambda s: editor.run_cuts(s, vid, plan['cuts'], 'rehearse'))
    await rehearse(cfg, 'end screen template 0', lambda s: editor.run_end_screen(s, vid, 0, 'rehearse'))
    if card_title:
        await rehearse(cfg, 'info card', lambda s: editor.run_card(s, vid, card_title, 600, 'rehearse'))
    else:
        mark('rehearse info card', 'NOT VERIFIED', 'no --card-title given')
    ok, ev = await editor_untouched(cfg, vid)
    mark('no unsaved edit left', 'GREEN' if ok else 'RED', ev)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--video', required=True)
    ap.add_argument('--duration-s', type=int, required=True)
    ap.add_argument('--card-title')
    a = ap.parse_args()
    cfg = load_config()
    if not cfg.channel_id:
        print('set YOUTUBE_CHANNEL_ID', file=sys.stderr)
        return 2
    api_checks(cfg)
    asyncio.run(browser_checks(cfg, a.video, a.duration_s, a.card_title))
    return 1 if any(s == 'RED' for _, s, _ in results) else 0


if __name__ == '__main__':
    sys.exit(main())
