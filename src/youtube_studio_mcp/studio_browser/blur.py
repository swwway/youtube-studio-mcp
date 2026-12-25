"""Studio Editor blur (custom areas) and frames for finding coordinates.

Coordinates are percent of the video frame, origin top left. Once an area is added, Studio offers no way back to
Trim without saving: a blur and a cut are two plans and two saves.
"""
from __future__ import annotations

from typing import Any

from youtube_studio_mcp.core.seo import fmt_ts
from youtube_studio_mcp.core.timing import fmt_ms, parse_ms
from youtube_studio_mcp.studio_browser import preview
from youtube_studio_mcp.studio_browser.editor import SEL, _finish, open_editor, set_label
from youtube_studio_mcp.studio_browser.preview import TOL_MS, Clock
from youtube_studio_mcp.studio_browser.session import StudioError, StudioSession

PANEL = 'ytve-blur-editor-options-panel'
OVERLAY = 'ytve-blur-editor-preview-overlay-item'
BSEL = {
    'custom': '#text-item-1:visible', 'add_more': f'{PANEL} #add-blur-icon-button', 'row': 'ytve-blur-row',
    'area': f'{OVERLAY} #surface.edit-overlay', 'times': f'{PANEL} ytcp-media-timestamp-input input:visible',
    'busy': f'{PANEL} #time-spinner:visible',
    'rect': f'{PANEL} #shape-radio-button-rectangle', 'oval': f'{PANEL} #shape-radio-button-oval',
    'track': f'{PANEL} #track-type', 'fix': f'{PANEL} #fix-type',
}
MAX_AREAS = 10
FOLLOW_WAIT_S = 600
MIN_PX = (14.0, 9.0)
SLACK_PX = 5.0
FRAMES_MAX = 24
TRACK_START_WAIT_S = 6


def plan_blurs(duration_s: int | None, blurs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not duration_s:
        raise ValueError('video duration unknown (still processing?): cannot plan a blur')
    if not 1 <= len(blurs) <= MAX_AREAS:
        raise ValueError(f'give 1 to {MAX_AREAS} blur areas')
    out = []
    for i, b in enumerate(blurs, 1):
        x, y, w, h = (float(b[k]) for k in ('x', 'y', 'w', 'h'))
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > 100.01 or y + h > 100.01:
            raise ValueError(f'blur #{i}: x, y, w, h are percent of the frame and must stay inside 0..100')
        whole = duration_s * 1000
        start = parse_ms(b['start']) if b.get('start') else 0
        end = parse_ms(b['end']) if b.get('end') else whole
        if not 0 <= start < end <= whole:
            raise ValueError(f'blur #{i}: {fmt_ms(start)}-{fmt_ms(end)} is outside 0:00-{fmt_ts(duration_s)} or empty')
        out.append({'x': x, 'y': y, 'w': w, 'h': h, 'start_ms': start, 'end_ms': end, 'to_end': end == whole,
                    'start': fmt_ms(start), 'end': fmt_ms(end), 'shape': b.get('shape') or 'rect', 'follow': bool(b.get('follow'))})
    return out


def target_box(frame: dict[str, float], b: dict[str, Any]) -> tuple[float, float, float, float]:
    """Percent -> page pixels (left, top, right, bottom), widened to the smallest area Studio allows, kept in the frame."""
    out = []
    for origin, size, pos, length, least in ((frame['x'], frame['width'], b['x'], b['w'], MIN_PX[0]),
                                             (frame['y'], frame['height'], b['y'], b['h'], MIN_PX[1])):
        lo, hi = origin + size * pos / 100, origin + size * (pos + length) / 100
        if hi - lo < least:
            mid = min(max((lo + hi) / 2, origin + least / 2), origin + size - least / 2)
            lo, hi = mid - least / 2, mid + least / 2
        out.append((lo, hi))
    return out[0][0], out[1][0], out[0][1], out[1][1]


def misfit(got: dict[str, float], want: tuple[float, float, float, float], under: float = 1.5) -> str | None:
    """None when the area covers the target (up to `under` px short) and exceeds it by at most SLACK_PX per side."""
    edges = {'left': want[0] - got['x'], 'top': want[1] - got['y'], 'right': got['x'] + got['width'] - want[2],
             'bottom': got['y'] + got['height'] - want[3]}
    bad = {k: round(v, 1) for k, v in edges.items() if not -under <= v <= SLACK_PX}
    return f'px beyond the target per side: {bad}' if bad else None


async def _drag(s: StudioSession, start: tuple[float, float], end: tuple[float, float]) -> None:
    m = s.page.mouse
    await m.move(*start)
    await m.down()
    await m.move((start[0] + end[0]) / 2, (start[1] + end[1]) / 2, steps=6)
    await m.move(*end, steps=6)
    await s.page.wait_for_timeout(150)
    await m.up()
    await s.page.wait_for_timeout(400)


async def _choose(s: StudioSession, sel: str, what: str) -> None:
    loc = s.page.locator(sel).first
    await s.click(loc, what)
    await s.page.wait_for_timeout(500)
    if await loc.get_attribute('aria-checked') != 'true':
        raise StudioError(f'{what}: the option did not get checked — stopped before save')


async def _box(loc: Any) -> dict[str, float]:
    b = await loc.bounding_box()
    if not b:
        raise StudioError('the blur area is not on the preview — stopped before save')
    return b


async def _place(s: StudioSession, frame: dict[str, Any], b: dict[str, Any], what: str) -> None:
    left, top, right, bottom = want = target_box(frame, b)
    area = s.page.locator(BSEL['area']).last
    g = await _box(area)
    await _drag(s, (g['x'] + g['width'] / 2, g['y'] + g['height'] / 2), ((left + right) / 2, (top + bottom) / 2))
    for _ in range(3):
        for side, pos in (('left', left), ('right', right), ('top', top), ('bottom', bottom)):
            h = await _box(s.page.locator(f'{OVERLAY} #drag-{side}').last)
            cx, cy = h['x'] + h['width'] / 2, h['y'] + h['height'] / 2
            to = (pos, cy) if side in ('left', 'right') else (cx, pos)
            if abs(to[0] - cx) + abs(to[1] - cy) > 0.6:
                await _drag(s, (cx, cy), to)
        problem = misfit(await _box(area), want)
        if not problem:
            s.note(f'{what} placed')
            return
    raise StudioError(f'{what}: the area does not match the target, {problem} — stopped before save')


async def _wait_tracking(s: StudioSession, what: str) -> None:
    """Following starts 1-2 s after the click: the time fields vanish, a spinner turns, then the fields come back."""
    async def idle() -> bool:
        return await s.page.locator(BSEL['times']).count() == 2 and not await s.page.locator(BSEL['busy']).count()

    for _ in range(TRACK_START_WAIT_S * 5):
        if not await idle():
            break
        await s.page.wait_for_timeout(200)
    else:
        s.note(f'{what}: no sign of following in {TRACK_START_WAIT_S} s')
    quiet = 0
    for _ in range(FOLLOW_WAIT_S):
        quiet = quiet + 1 if await idle() else 0
        if quiet >= 2:
            return
        await s.page.wait_for_timeout(1_000)
    raise StudioError(f'{what}: Studio did not finish following the object in {FOLLOW_WAIT_S} s — stopped before save')


def blur_labels(clock: Clock, b: dict[str, Any]) -> tuple[int, int]:
    """Labels that hide every frame shown between start and end."""
    if b['start_ms'] >= clock.length_ms - clock.frame_ms:
        raise StudioError(f'blur at {b["start"]}: the video ends at {fmt_ms(clock.length_ms)} — stopped before save')
    a, z = clock.cover(b['start_ms'], min(b['end_ms'], clock.length_ms))
    return a, clock.last_label if b['to_end'] else min(z, clock.last_label)


def covered(clock: Clock, a: int, z: int) -> tuple[int, int]:
    """Numbers of the first and the last hidden frame between the labels which Studio kept."""
    return clock.first_frame(a), min(int((clock.moment(z) + TOL_MS) / clock.frame_ms), clock.frame_at(clock.length_ms) - 1)


async def _labels(s: StudioSession, clock: Clock) -> list[int | None]:
    times = s.page.locator(BSEL['times'])
    return [clock.read(await times.nth(k).get_attribute('aria-label')) for k in (0, 1)]


async def run_blurs(s: StudioSession, video_id: str, blurs: list[dict[str, Any]], mode: str, duration_s: int) -> dict[str, Any]:
    await s.page.set_viewport_size(preview.VIEWPORT)
    st = await open_editor(s, video_id, 'blur')
    if st['state'] != 'ready':
        return st
    clock = await preview.read_clock(s)
    preview.check_length(clock, duration_s)
    await preview.bare(s)
    shots, exact, check_at = [], [], []
    for i, b in enumerate(blurs, 1):
        what = f'blur #{i}'
        a, z = await preview.exact(s, clock, lambda b=b: blur_labels(clock, b))
        await preview.go_to(s, clock, a)
        if i == 1:
            await s.click(SEL['blur'], 'Blur')
        else:
            await s.click(BSEL['add_more'], 'one more blur')
        await s.page.wait_for_timeout(700)
        await s.click(BSEL['custom'], 'custom blur')
        await s.page.locator(BSEL['times']).nth(1).wait_for(timeout=30_000)
        rows = await s.page.locator(BSEL['row']).count()
        if rows != i:
            raise StudioError(f'{what}: the timeline has {rows} blur row(s) — stopped before save')
        await _choose(s, BSEL['fix'], f'{what} fixed position')
        await _choose(s, BSEL[b['shape']], f'{what} {b["shape"]}')
        await _place(s, await preview.frame(s), b, what)  # the open panel shrinks the preview: measure only now
        slack = 2 if z == clock.last_label else 0
        if b['follow']:  # before the times: following resets them to the whole stretch where Studio sees the object
            await _choose(s, BSEL['track'], f'{what} follow the object')
            await _wait_tracking(s, what)
            seen = await _labels(s, clock)
            if None in seen or seen[0] > a or seen[1] < z - slack:
                where = ' - '.join('?' if k is None else fmt_ms(clock.moment(k)) for k in seen)
                raise StudioError(f'{what}: Studio follows the object only during {where}, the plan asks for {b["start"]} - {b["end"]}. '
                                  'Outside of that stretch the object would stay visible: plan follow=true inside it and '
                                  'fixed areas for the rest — stopped before save')
        times = s.page.locator(BSEL['times'])
        order = [(0, a, 'start', 0), (1, z, 'end', slack)]
        for k, label, name, less in reversed(order) if a >= ((await _labels(s, clock))[1] or 0) else order:
            shown = clock.read(await times.nth(k).get_attribute('aria-label'))
            if shown is None or not label - less <= shown <= label:
                await set_label(s, times.nth(k), clock, label, f'{what} {name}', less)
        got = await _labels(s, clock)
        if None in got or got[0] != a or not z - slack <= got[1] <= z:
            kept = '-'.join('?' if k is None else clock.text(k) for k in got)
            raise StudioError(f'{what}: Studio keeps {kept}, planned {clock.text(a)}-{clock.text(z)} — stopped before save')
        first, last = covered(clock, *got)
        if (bare := covered(clock, a, z)[1] - last) > 0:
            raise StudioError(f'{what}: Studio ends it at {fmt_ms(clock.frame_start(last + 1))}, the last {bare} frame(s) would stay open: '
                              'cut them off as well — stopped before save')
        for n in sorted({first, (first + last) // 2, last}):
            frame = await preview.show(s, clock, n)
            if not b['follow'] and (problem := misfit(await _box(s.page.locator(BSEL['area']).last), target_box(frame, b))):
                raise StudioError(f'{what}: the area moved after placing, {problem} — stopped before save')
            shots.append({'blur': i, 'at': fmt_ms(clock.frame_start(n)),
                          'path': await s.screenshot(f'{video_id}-blur{i}-{n}', clip=preview.clip_of(frame))})
        exact.append({'first_hidden_frame': fmt_ms(clock.frame_start(first)), 'last_hidden_frame': fmt_ms(clock.frame_start(last))})
        check_at += [fmt_ms(clock.frame_start(n)) for n in (first - 1, first, last, last + 1)
                     if 0 <= n < clock.frame_at(clock.length_ms)]
    return await _finish(s, video_id, 'blur', mode) | {'clock': clock.describe(), 'blurs_exact': exact, 'check_at': check_at,
                                                       'blur_screenshots': shots}


async def run_frames(s: StudioSession, video_id: str, at: list[int], grid: bool) -> dict[str, Any]:
    await s.page.set_viewport_size(preview.VIEWPORT)
    st = await open_editor(s, video_id, 'blur')
    if st['state'] != 'ready':
        return st
    clock = await preview.read_clock(s, fine=False)
    await preview.bare(s)
    frames = []
    for ms in at:
        f = await preview.show(s, clock, clock.frame_at(ms))
        await s.page.mouse.move(5, 5)
        await s.page.evaluate(preview.GRID_JS, f if grid else None)
        frames.append({'at': fmt_ms(ms), 'frame_shown_from': fmt_ms(clock.frame_start(f['n'])),
                       'path': await s.screenshot(f'{video_id}-frame-{round(clock.frame_start(f["n"]))}', clip=preview.clip_of(f))})
    return {'state': 'ready', 'clock': clock.describe(), 'frames': frames}
