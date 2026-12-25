"""Moments in a local file, to the frame or to the sound sample: silences, picture changes, when a thing is on the screen."""
from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

from youtube_studio_mcp.core.timing import fmt_ms
from youtube_studio_mcp.media.probe import SAFE, Media, MediaError, run

FFMPEG = ['ffmpeg', '-hide_banner', '-nostdin', '-nostats']
LIST_MAX = 400
FRAME_LINE = re.compile(r'^frame:\s*\d+\s+pts:\s*\S+\s+pts_time:\s*([\d.]+)', re.M)
SILENCE = re.compile(r'silence_(start|end): (-?[\d.]+)')
PLANES = re.compile(r'lavfi\.signalstats\.[YUV]AVG=([\d.]+)')
GRID = ("drawgrid=w=iw/10:h=ih/10:t=1:c=red@0.65," + ','.join(
    f"drawtext=font=Sans:text={i * 10}:fontsize=h/40:fontcolor=white:borderw=1:x=w*{i}/10+2:y=2,"
    f"drawtext=font=Sans:text={i * 10}:fontsize=h/40:fontcolor=white:borderw=1:x=2:y=h*{i}/10+2" for i in range(1, 10)))


def _span(a: float, b: float) -> dict[str, Any]:
    return {'start': fmt_ms(a * 1000), 'end': fmt_ms(b * 1000), 'length_ms': round((b - a) * 1000)}


def _crop(area: dict[str, float] | None) -> str:
    if not area:
        return ''
    return "crop=w='max(iw*{w}/100,2)':h='max(ih*{h}/100,2)':x='iw*{x}/100':y='ih*{y}/100':exact=1,".format(**area)


def silences(m: Media, noise_db: float, least_ms: int) -> list[dict[str, Any]]:
    if not m.audio:
        raise MediaError('the file has no sound')
    log = run([*FFMPEG, *SAFE, '-i', f'file:{m.path}', '-map', '0:a:0', '-af', f'silencedetect=n={noise_db}dB:d={least_ms / 1000}',
               '-f', 'null', '-'])
    out, start = [], None
    for kind, at in SILENCE.findall(log):
        if kind == 'start':
            start = max(float(at), 0.0)
        elif start is not None:
            out.append(_span(start, float(at)))
            start = None
    if start is not None:
        out.append(_span(start, m.duration_s))
    return out


def changes(m: Media, area: dict[str, float] | None, threshold: float) -> list[str]:
    raw = run([*FFMPEG, *SAFE, '-i', f'file:{m.path}', '-map', '0:V:0', '-vf',
               f"{_crop(area)}select='gt(scene,{threshold / 100})',metadata=print:file=-", '-fps_mode', 'passthrough', '-f', 'null', '-'])
    return [fmt_ms(m.times[m.shown_at(float(t))] * 1000) for t in FRAME_LINE.findall(raw)]


def save_frame(m: Media, n: int, path: Path, grid: bool = False) -> None:
    seek, trim = m.from_frame(n)
    run([*FFMPEG, '-y', *seek, *SAFE, '-i', f'file:{m.path}', '-map', '0:V:0', '-frames:v', '1', '-update', '1', '-vf',
         f'{trim}{GRID if grid else "null"}', f'file:{path}'])


def visible(m: Media, area: dict[str, float], at_s: float, reach_s: float, share: float) -> dict[str, Any]:
    """Every frame within reach is compared with the one at `at_s`; the first different one on each side is the edge."""
    here = m.shown_at(at_s)
    first, last = m.shown_at(max(at_s - reach_s, 0)), m.shown_at(min(at_s + reach_s, m.duration_s))
    crop = ',' + _crop(area).rstrip(',')  # after the conversion: ffmpeg 5.1 gives a cropped frame other colours after a seek
    (seek_here, trim_here), (seek, trim) = m.from_frame(here), m.from_frame(first)
    with tempfile.TemporaryDirectory(prefix='yts-') as tmp:
        model = Path(tmp) / 'model.mkv'  # the same pixel format: through PNG the colours at the edges of letters change
        run([*FFMPEG, *seek_here, *SAFE, '-i', f'file:{m.path}', '-map', '0:V:0', '-frames:v', '1', '-vf', f'{trim_here}format=yuv444p{crop}',
             '-c:v', 'ffv1', f'file:{model}'])
        graph = (f"[0:V:0]{trim}format=yuv444p{crop}[a];[1:v]format=yuv444p[b];[a][b]blend=all_mode=difference,"
                 "lutyuv=y='if(gt(val,30),255,0)':u='if(gt(val,20),255,0)':v='if(gt(val,20),255,0)',signalstats,metadata=print:file=-[o]")
        raw = run([*FFMPEG, *seek, *SAFE, '-i', f'file:{m.path}', '-i', f'file:{model}', '-filter_complex', graph,
                   '-map', '[o]', '-frames:v', str(last - first + 1), '-fps_mode', 'passthrough', '-f', 'null', '-'])
    marks = FRAME_LINE.split(raw)[2::2][:last - first + 1]  # the text after each frame line; the filter runs a frame ahead
    same = [max((float(x) for x in PLANES.findall(block)), default=255.0) / 255 < share for block in marks]
    if len(same) != last - first + 1:
        raise MediaError(f'compared {len(same)} frames of {last - first + 1}: the file does not decode evenly')
    if not same[here - first]:
        raise MediaError(f'the frame at {fmt_ms(m.times[here] * 1000)} differs from itself when read again: the file does not decode evenly')
    spans, start = [], None
    for i, ok in enumerate([*same, False]):
        if ok and start is None:
            start = i
        elif not ok and start is not None:
            spans.append((first + start, first + i))
            start = None
    a, b = next(s for s in spans if s[0] <= here < s[1])

    def moment(n: int) -> float:
        return m.times[n] if n < len(m.times) else m.duration_s
    return _span(moment(a) if a else 0.0, moment(b)) | {
        'start_found': a > first or a == 0, 'end_found': b <= last or b == len(m.times), 'frames_compared': len(same),
        'other_spans': [_span(moment(x), moment(y)) for x, y in spans if (x, y) != (a, b)][:LIST_MAX],
        'frames': [n for n in (a - 1, a, b - 1, b) if 0 <= n < len(m.times)]}
