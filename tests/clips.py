"""Editing of files, checked on what comes out. The test videos carry their own frame number as 12 black or white bars, the sound
has a beep at every full second: every frame and every sample of a result can be traced back to its source."""
from __future__ import annotations

import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from fakes import call_tool, make_client

from youtube_studio_mcp import server

BITS, W, H = 12, 192, 108
BARS = f"geq=lum='if(gt(Y,{H // 2}),if(mod(floor(N/pow(2,floor(X/16))),2),235,16),90)':cb=128:cr=128"


def ffmpeg(*args: str) -> None:
    subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-y', *args], check=True, stdin=subprocess.DEVNULL)


def make(path: Path, rate: str = '25', seconds: float = 8, extra: tuple[str, ...] = (), vf: str = '') -> Path:
    ffmpeg('-f', 'lavfi', '-i', f'color=gray:s={W}x{H}:r={rate}:d={seconds}', '-f', 'lavfi', '-i',
           f"aevalsrc='0.5*sin(2*PI*1000*t)*lt(mod(t,1),0.05)':s=48000:d={seconds}", '-vf', f'{BARS}{vf}', '-c:v', 'libx264', '-preset', 'ultrafast',
           '-crf', '12', '-g', '50', '-bf', '2', '-pix_fmt', 'yuv420p', '-c:a', 'aac', *extra, str(path))
    return path


def turned(mp4: bytes) -> bytes:
    """The same file lying on its side, as a phone writes it. ffmpeg changed the way to ask for this between versions."""
    at = mp4.index(b'tkhd') + 44
    if (mp4[at - 40], *struct.unpack('>9i', mp4[at:at + 36])) != (0, 1 << 16, 0, 0, 0, 1 << 16, 0, 0, 0, 1 << 30):
        raise ValueError('not the header this expects')
    return mp4[:at] + struct.pack('>9i', 0, 1 << 16, 0, -(1 << 16), 0, 0, H << 16, 0, 1 << 30) + mp4[at + 36:]


def pixels(path: Path) -> list[bytes]:
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vf', f'scale={W}:{H}:flags=neighbor,format=gray', '-fps_mode', 'passthrough',
                          '-f', 'rawvideo', '-'], check=True, capture_output=True).stdout
    return [raw[i:i + W * H] for i in range(0, len(raw), W * H)]


def number(frame: bytes) -> int:
    row = W * (H * 3 // 4)
    return sum((frame[row + 16 * i + 8] > 125) << i for i in range(BITS))


def numbers(path: Path) -> list[int]:
    return [number(f) for f in pixels(path)]


def beeps(path: Path) -> list[float]:
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-ac', '1', '-ar', '48000', '-f', 's16le', '-'], check=True, capture_output=True).stdout
    loud = [abs(int.from_bytes(raw[i:i + 2], 'little', signed=True)) > 3000 for i in range(0, len(raw), 2)]
    out, quiet = [], 4800
    for i, on in enumerate(loud):
        if on and quiet >= 2400:
            out.append(i / 48)
        quiet = 0 if on else quiet + 1
    return out


@unittest.skipUnless(shutil.which('ffmpeg'), 'needs ffmpeg')
class Files(unittest.TestCase):
    """A folder with one test video, and the file tools turned on."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.dir = Path(tempfile.mkdtemp(prefix='yts-test-'))
        cls.addClassCleanup(shutil.rmtree, cls.dir)
        cls.main = make(cls.dir / 'main.mp4')

    def setUp(self) -> None:
        client, _ = make_client([])
        object.__setattr__(client.cfg, 'editing_enabled', True)
        server.init(client.cfg, client)
        self.cfg = client.cfg
        self.out = self.dir / f'{self.id().rsplit(".", 1)[1]}.mp4'
        self.addCleanup(self.out.unlink, missing_ok=True)

    def make_video(self, clips: list[dict], **kw) -> dict:
        r = call_tool('file_render', {'output': str(self.out), 'clips': clips} | kw)
        self.assertFalse(r.is_error, r.content)
        plan = r.structured_content
        done = call_tool('file_render_status', {'job_id': plan['job_id'], 'wait_s': 60}).structured_content
        self.assertEqual(done['state'], 'done', done)
        return plan

    def refused(self, clips: list[dict], why: str, **kw) -> None:
        r = call_tool('file_render', {'output': str(self.out), 'clips': clips} | kw)
        self.assertTrue(r.is_error, r.structured_content)
        self.assertIn(why, r.content[0].text)
        self.assertFalse(self.out.exists())
