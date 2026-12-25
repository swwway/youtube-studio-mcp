"""Attach to the user's already-running Chrome over CDP (127.0.0.1:9222 by default).

No own browser, no profile path, no cookies read or stored. Only a tab this session opened is touched; it is closed
without beforeunload (unsaved Studio state is discarded) and Playwright disconnects, leaving Chrome running.
A sign-in or verification page stops the work: this tool never enters credentials and never solves a check.
"""
from __future__ import annotations

import fcntl
import os
import re
import time
from typing import Any

from youtube_studio_mcp.core.config import Config

SIGN_IN = re.compile(r'accounts\.google\.com/(v3/)?signin|ServiceLogin', re.I)
CHALLENGE = re.compile(r"google\.[a-z.]+/sorry/|unusual traffic from your computer|необычный трафик|I'm not a robot|"
                       r'Я не робот|Verify you are human|Подтвердите, что вы человек|accounts\.google\.com/v3/signin/challenge',
                       re.I)
SAVE_LIKE = re.compile(r'save|publish|confirm|done|сохран|опубл|подтверд|готово', re.I)


class StudioError(Exception):
    pass


class NeedsHuman(StudioError):
    """Sign-in, captcha or verification page: the user must act in the browser; we stop."""


class StudioSession:
    """async with StudioSession(cfg) as s: await s.goto(...) — one own tab, one operation at a time."""

    def __init__(self, cfg: Config, keep_tab: bool = False):
        self.cfg, self.keep_tab = cfg, keep_tab
        self.page: Any = None
        self._pw: Any = None
        self._lock_fh: Any = None
        self.log: list[str] = []

    async def __aenter__(self) -> 'StudioSession':
        self.cfg.ensure_home()
        self._lock_fh = os.fdopen(os.open(self.cfg.home / 'studio.lock', os.O_WRONLY | os.O_CREAT, 0o600), 'w')
        try:
            fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_fh.close()
            raise StudioError('another Studio browser operation is running (one session per Google account at a time)')
        from playwright.async_api import async_playwright
        self._pw = await async_playwright().start()
        try:
            browser = await self._pw.chromium.connect_over_cdp(self.cfg.cdp_endpoint, timeout=30_000)
        except Exception as e:
            await self._pw.stop()
            self._release()
            raise StudioError(f'cannot attach to Chrome at {self.cfg.cdp_endpoint}: {str(e)[:200]}. Is Chrome '
                              'running with --remote-debugging-port? A crashed tab can also block attaching.') from None
        self.browser_version = browser.version
        self.page = await browser.contexts[0].new_page()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        try:
            if self.page and not self.keep_tab:
                await self.page.close(run_before_unload=False)
        finally:
            await self._pw.stop()  # disconnect only; Chrome and its other tabs keep running
            self._release()

    def _release(self) -> None:
        if self._lock_fh:
            fcntl.flock(self._lock_fh, fcntl.LOCK_UN)
            self._lock_fh.close()
            self._lock_fh = None

    def note(self, msg: str) -> None:
        self.log.append(msg)

    async def goto(self, url: str) -> None:
        await self.page.goto(url, wait_until='domcontentloaded', timeout=60_000)
        await self.check_page()

    async def signed_in_channel(self) -> str | None:
        await self.goto('https://studio.youtube.com/')
        await self.page.wait_for_url(re.compile(r'/channel/UC'), timeout=30_000)
        m = re.search(r'/channel/(UC[\w-]{22})', self.page.url)
        return m.group(1) if m else None

    async def assert_channel(self, expected: str | None) -> None:
        got = await self.signed_in_channel()
        if not expected or got != expected:
            raise StudioError(f'Studio in this Chrome is signed in to channel {got}, configured is {expected}: refused')
        self.note(f'channel {got} confirmed')

    async def check_page(self) -> None:
        url = self.page.url
        if SIGN_IN.search(url):
            raise NeedsHuman('Studio asks to sign in: sign in by hand in that Chrome; this tool does not enter credentials')
        html = await self.page.content()
        hit = CHALLENGE.search(url + '\n' + html[:400_000])
        if hit:
            raise NeedsHuman(f'verification page ({hit.group(0)[:60]}): stopped, nothing retried. '
                             'Look at that Chrome by hand')

    async def click(self, target: Any, what: str, *, allow_save: bool = False, content: bool = False) -> None:
        """Only the confirmed save step may press what looks like Save (`allow_save`). content: an item found by its exact
        title, such as a video «How to save money»: its words are not a button's."""
        loc = self.page.locator(target).first if isinstance(target, str) else target
        if not allow_save:
            text = '' if content else (await loc.inner_text(timeout=5_000) or '').strip()
            label = ' '.join([await loc.get_attribute('id') or '', await loc.get_attribute('aria-label') or '',
                              text if len(text) <= 30 else ''])  # long text = a list item (video title), not a button
            if SAVE_LIKE.search(label) or (isinstance(target, str) and SAVE_LIKE.search(target)):
                raise StudioError(f'refused to click "{label.strip()}" outside the confirmed save step')
        await self.page.wait_for_timeout(400)
        await loc.click(force=True, timeout=15_000)  # force: a background tab paints no frames, so Playwright would never call it "stable"
        self.note(f'click {what}')

    async def type_text(self, loc: Any, text: str, what: str) -> None:
        await loc.focus()
        await self.page.keyboard.press('ControlOrMeta+A')
        await self.page.keyboard.type(text, delay=80)
        await self.page.keyboard.press('Enter')
        await self.page.wait_for_timeout(700)
        self.note(f'type {what} = {text}')

    async def screenshot(self, tag: str, clip: dict[str, float] | None = None) -> str:
        d = self.cfg.screenshots_dir
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        safe_tag = re.sub(r'[^\w.-]', '_', tag)
        path = d / f'{time.strftime("%Y%m%d-%H%M%S")}-{safe_tag}.png'
        await self.page.screenshot(path=str(path), full_page=clip is None, clip=clip, timeout=20_000)
        os.chmod(path, 0o600)
        self.note(f'screenshot {path.name}')
        return str(path)


async def session_status(cfg: Config, with_features: bool = False) -> dict[str, Any]:
    """Read-only: attach, open Studio in an own tab, report signed-in channel, close the tab."""
    out: dict[str, Any] = {'cdp_endpoint': cfg.cdp_endpoint, 'configured_channel': cfg.channel_id}
    async with StudioSession(cfg) as s:
        out['chrome'] = s.browser_version
        out['signed_in_channel'] = await s.signed_in_channel()
        out['studio_language'] = await s.page.evaluate('document.documentElement.lang')
        if with_features and out['signed_in_channel'] == cfg.channel_id:
            await s.goto('https://www.youtube.com/features')  # redirects to Studio settings, Feature eligibility
            await s.page.wait_for_timeout(9_000)
            out['features'] = parse_features(await s.page.inner_text('body'))
    return out | readiness(out['signed_in_channel'], cfg.channel_id)


FEATURE_LEVEL = re.compile(r'^\s*([123])\.\s*(.+)\n.*\n\s*(.+?)\s*$', re.M)


def parse_features(body: str) -> dict[str, Any]:
    """Settings > Channel > Feature eligibility: three numbered levels, each with a description line and a status line.
    Level 3 is Help's «Advanced features»: chapters need it (YouTube Help 9884579)."""
    levels = {int(n): {'name': name.strip(), 'status': status} for n, name, status in FEATURE_LEVEL.findall(body)}
    if 3 not in levels:
        return {'levels': levels, 'chapters_available': None, 'note': 'feature list not found (Studio UI changed?)'}
    on = bool(re.match(r'(Включен|Enabled|On\b)', levels[3]['status'], re.I))
    out: dict[str, Any] = {'levels': levels, 'chapters_available': on}
    if not on:
        out['note'] = ('chapters in descriptions will not show: enable level 3 in Studio > Settings > Channel > '
                       'Feature eligibility (you pass the verification, not this tool)')
    return out


def readiness(signed_in: str | None, configured: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {'ready': bool(signed_in) and signed_in == configured}
    if signed_in and signed_in != configured:
        out['problem'] = 'Studio in this Chrome is signed in to another channel than YOUTUBE_CHANNEL_ID: Studio tools refuse to run'
    return out
