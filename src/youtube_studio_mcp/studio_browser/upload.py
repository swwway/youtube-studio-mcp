"""Upload a video file through the Studio upload dialog in the user's Chrome.

The file is not streamed through Playwright (set_input_files over CDP stops at 50 MiB): Chrome gets a path via CDP
DOM.setFileInputFiles, so the file must be readable at the same path on the machine where Chrome runs.
Picking the file already creates the video on the channel (private draft), so there is no rehearsal: every rule is
checked before the pick, and visibility is verified twice — radio in the dialog, then the API.
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from youtube_studio_mcp.studio_browser.session import StudioError, StudioSession

SEL = {
    'file_input': 'input[type=file][name=Filedata]',
    'dialog': 'ytcp-uploads-dialog',
    'title': 'ytcp-uploads-dialog #title-textarea #textbox',
    'not_for_kids': 'ytcp-uploads-dialog tp-yt-paper-radio-button[name=VIDEO_MADE_FOR_KIDS_NOT_MFK]',
    'next': 'ytcp-uploads-dialog #next-button',
    'privacy': 'ytcp-uploads-dialog tp-yt-paper-radio-button[name={name}]',
    'schedule': 'ytcp-uploads-dialog #schedule-radio-button',
    'premiere': 'ytcp-uploads-dialog #enable-premiere-checkbox',
    'link': 'ytcp-uploads-dialog a[href*="youtu.be/"], ytcp-uploads-dialog a[href*="/shorts/"], ytcp-uploads-dialog a[href*="watch?v="]',
    'progress': 'ytcp-uploads-dialog ytcp-video-upload-progress',
    'done': 'ytcp-uploads-dialog #done-button',
}
UPLOADED = re.compile(r'Загрузка завершена|Upload complete|Проверка|Checks|Обработка|Processing|Обработано|Processed|SD|HD', re.I)
UNREADABLE = re.compile(r'Нечитаемый файл|Не удается найти или открыть файл|Unreadable file|Can.t find or open', re.I)
FAILED = re.compile(r'ошибк|error|отклон|rejected|не удалось|failed|дубликат|duplicate', re.I)
VIDEO_ID = re.compile(r'(?:youtu\.be/|/shorts/|[?&]v=)([\w-]{11})')
STEP_MS = 30_000


async def _set_file(s: StudioSession, browser_path: str) -> None:
    await s.page.wait_for_selector(SEL['file_input'], state='attached', timeout=STEP_MS)
    cdp = await s.page.context.new_cdp_session(s.page)
    try:
        res = await cdp.send('Runtime.evaluate', {'expression': f'document.querySelector({SEL["file_input"]!r})'})
        oid = res.get('result', {}).get('objectId')
        if not oid:
            raise StudioError('upload file input not found (Studio UI changed?)')
        await cdp.send('DOM.setFileInputFiles', {'files': [browser_path], 'objectId': oid})
    finally:
        await cdp.detach()
    s.note('file chosen')


async def _checked(s: StudioSession, sel: str) -> bool:
    loc = s.page.locator(sel).first
    if not await loc.count():
        return False
    return await loc.evaluate("e => e.hasAttribute('checked') || e.getAttribute('aria-checked') === 'true' || !!e.checked")


async def _wait_uploaded(s: StudioSession, size: int) -> str:
    deadline = time.monotonic() + 600 + size / (1024 ** 2)  # ≥ 1 MiB/s
    last = ''
    while time.monotonic() < deadline:
        loc = s.page.locator(SEL['progress']).first
        last = re.sub(r'\s+', ' ', (await loc.inner_text(timeout=5_000)) if await loc.count() else '').strip()
        if FAILED.search(last):
            raise StudioError(f'Studio reports a problem with the upload: «{last[:120]}»')
        if UPLOADED.search(last) and not re.search(r'\d+\s*%', last):
            s.note(f'uploaded: {last[:60]}')
            return last
        await asyncio.sleep(10)
    raise StudioError(f'upload did not finish in time (last status «{last[:80]}»); the video stays a private draft')


async def run_upload(s: StudioSession, channel_id: str, browser_path: str, title: str, privacy: str,
                     size: int) -> dict[str, Any]:
    await s.goto(f'https://studio.youtube.com/channel/{channel_id}/videos/upload?d=ud')
    await _set_file(s, browser_path)
    await s.page.wait_for_selector(SEL['title'], timeout=120_000)
    await s.page.wait_for_timeout(3_000)
    if UNREADABLE.search(await s.page.locator(SEL['dialog']).first.inner_text()):
        raise StudioError(f'Studio cannot read the file at {browser_path} (is the path visible to that Chrome?); '
                          f'screenshot {await s.screenshot("upload-unreadable")}')
    m = None
    for _ in range(30):  # the link appears once YouTube has assigned the id
        href = await s.page.locator(SEL['link']).first.get_attribute('href') if await s.page.locator(SEL['link']).count() else None
        if href and (m := VIDEO_ID.search(href)):
            break
        await asyncio.sleep(2)
    video_id = m.group(1) if m else None
    s.note(f'video id {video_id}')
    out: dict[str, Any] = {'video_id': video_id}
    try:
        await s.type_text(s.page.locator(SEL['title']).first, title, 'title')
        got = (await s.page.locator(SEL['title']).first.inner_text()).strip()
        if got != title.strip():
            raise StudioError(f'title field shows «{got[:60]}» after typing — stopped, video stays a private draft')
        await s.click(SEL['not_for_kids'], 'not made for kids')
        radio = s.page.locator(SEL['privacy'].format(name=privacy.upper())).first
        for i in range(6):  # Details > Video elements > Checks > Visibility; #next-button can be hidden mid-way
            if await radio.is_visible():
                break
            nxt = s.page.locator(f'{SEL["next"]}:not([hidden])')
            if await nxt.count():
                await s.click(nxt.first, f'next {i + 1}')
            await s.page.wait_for_timeout(2_000)
        else:
            raise StudioError(f'visibility step not reached — stopped, video stays a private draft; '
                              f'screenshot {await s.screenshot("upload-no-visibility")}')
        await s.click(radio, privacy)
        await s.page.wait_for_timeout(800)
        if not await _checked(s, SEL['privacy'].format(name=privacy.upper())):
            raise StudioError(f'{privacy} radio did not get checked — stopped, video stays a private draft')
        if await _checked(s, SEL['schedule']) or await _checked(s, SEL['premiere']):
            raise StudioError('schedule or premiere is on in the dialog — stopped, video stays a private draft')
        out['status_before_done'] = await _wait_uploaded(s, size)
        out['pre_done_screenshot'] = await s.screenshot(f'{video_id}-upload-pre-done')
        await s.click(SEL['done'], 'done', allow_save=True)
        await s.page.wait_for_timeout(5_000)
        out['after_done_screenshot'] = await s.screenshot(f'{video_id}-upload-after')
    except StudioError as e:
        raise StudioError(f'{e} (video id {video_id})') from None
    return out
