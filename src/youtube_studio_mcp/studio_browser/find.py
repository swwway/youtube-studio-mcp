"""When does the thing in an area appear and disappear: Studio's preview, one frame at a time.

The picture of the video cannot be read from the page (it comes from another host), so frames are compared as screenshots.
"""
from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from typing import Any

from youtube_studio_mcp.core.timing import fmt_ms
from youtube_studio_mcp.studio_browser import preview
from youtube_studio_mcp.studio_browser.editor import open_editor
from youtube_studio_mcp.studio_browser.session import StudioSession

CHANGED = 0.01  # share of the pixels in the area
LOOKS_MAX = 160
DIFF_JS = '''async ([a, b]) => {
  const read = async s => {
    const img = await createImageBitmap(new Blob([Uint8Array.from(atob(s), c => c.charCodeAt(0))], {type: 'image/png'}));
    const c = new OffscreenCanvas(img.width, img.height).getContext('2d'); c.drawImage(img, 0, 0);
    return c.getImageData(0, 0, img.width, img.height).data; };
  const [p, q] = [await read(a), await read(b)];
  if (p.length !== q.length) return 1;
  let n = 0;
  for (let i = 0; i < p.length; i += 4)
    if (Math.max(Math.abs(p[i] - q[i]), Math.abs(p[i + 1] - q[i + 1]), Math.abs(p[i + 2] - q[i + 2])) > 40) n++;
  return n * 4 / p.length;
}'''


async def edge(same: Callable[[int], Awaitable[bool]], start: int, way: int, step: int, limit: int) -> tuple[int, int | None]:
    """From a frame that shows the thing towards `limit`: (the last frame still the same, the first changed one or None)."""
    good, bad = start, None
    while bad is None and good != limit:
        n = min(good + step, limit) if way > 0 else max(good - step, limit)
        if await same(n):
            good = n
        else:
            bad = n
    while bad is not None and abs(bad - good) > 1:
        mid = (good + bad) // 2
        if await same(mid):
            good = mid
        else:
            bad = mid
    return good, bad


async def run_find(s: StudioSession, video_id: str, area: dict[str, float], at_ms: int, reach_ms: int, step_ms: int) -> dict[str, Any]:
    await s.page.set_viewport_size(preview.VIEWPORT)
    st = await open_editor(s, video_id, 'blur')
    if st['state'] != 'ready':
        return st
    clock = await preview.read_clock(s, fine=False)
    await preview.bare(s)
    await s.page.mouse.move(5, 5)

    async def look(n: int) -> str:
        f = await preview.show(s, clock, n)
        return base64.b64encode(await s.page.screenshot(clip=preview.clip_of(f, area), timeout=20_000)).decode()

    start, last = clock.frame_at(at_ms), clock.frame_at(clock.length_ms) - 1
    reach, step = round(reach_ms / clock.frame_ms), max(round(step_ms / clock.frame_ms), 1)
    model, looks = await look(start), 0

    async def same(n: int) -> bool:
        nonlocal looks
        looks += 1
        return await s.page.evaluate(DIFF_JS, [model, await look(n)]) < CHANGED

    first, before = await edge(same, start, -1, step, max(start - reach, 0))
    final, after = await edge(same, start, 1, step, min(start + reach, last))
    proof = []
    for n, what in ((before, 'before'), (first, 'first'), (final, 'last'), (after, 'after')):
        if n is not None:
            f = await preview.show(s, clock, n)
            proof.append({'what': what, 'at': fmt_ms(clock.frame_start(n)),
                          'path': await s.screenshot(f'{video_id}-moment-{what}-{n}', clip=preview.clip_of(f))})
    return {'state': 'ready', 'clock': clock.describe(), 'start': fmt_ms(clock.frame_start(first)),
            'end': fmt_ms(min(clock.frame_start(final + 1), clock.length_ms)),
            'start_found': before is not None or first == 0, 'end_found': after is not None or final == last,
            'step_ms': round(step * clock.frame_ms), 'frames_compared': looks, 'proof': proof}
