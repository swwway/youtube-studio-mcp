"""Joining, cutting, other sizes and rates: every frame and beep of the result is traced to its source."""
from __future__ import annotations

import unittest
from fractions import Fraction

from clips import Files, H, W, beeps, ffmpeg, make, number, numbers, pixels

from youtube_studio_mcp.media.probe import probe


class Joins(Files):
    # ---- joining and cutting
    def test_cuts_and_joins_to_the_frame_and_the_sample(self) -> None:
        plan = self.make_video([{'file': str(self.main), 'start': '0:01.200', 'end': '0:06', 'cuts': [{'start': '0:02.480', 'end': '0:04.520'}]},
                                {'file': str(self.main), 'start': '0:00', 'end': '0:01.480'}])
        want = [*range(30, 62), *range(113, 150), *range(0, 37)]
        self.assertEqual(numbers(self.out), want)
        self.assertEqual((plan['frames'], plan['duration']), (len(want), '0:00:04.240'))
        self.assertEqual(plan['check_at'], ['0:00:01.240', '0:00:01.280', '0:00:02.720', '0:00:02.760'])
        heard = beeps(self.out)  # source 2 s; 5 s; 0 s and 1 s of the second clip
        for got, exp in zip(heard, (800, 1280 + 480, 2760, 3760), strict=True):
            self.assertAlmostEqual(got, exp, delta=2.0)

    def test_many_cuts_keep_picture_and_sound_together_at_29_97(self) -> None:
        src = make(self.dir / 'ntsc.mp4', '30000/1001', 20)
        cuts = [{'start': f'0:{s:02d}.400', 'end': f'0:{s:02d}.733'} for s in range(1, 19)]
        self.make_video([{'file': str(src), 'cuts': cuts}])
        m, rate = probe(self.out), Fraction(30000, 1001)
        self.assertEqual(m.fps, rate)
        gone = {n for s in range(1, 19) for n in range(round((s + Fraction(2, 5)) * rate), round((s + Fraction(733, 1000)) * rate))}
        shown = numbers(self.out)
        self.assertEqual(shown, [n for n in range(len(probe(src).times)) if n not in gone])
        for i, at in enumerate(beeps(self.out)):  # every beep stands with the frame it had in the source
            self.assertAlmostEqual(at, float(shown.index(round(i * rate)) / rate * 1000), delta=34)

    def test_screen_recording_with_a_varying_rate(self) -> None:
        """Frames 0-49 every 40 ms, then only every 5th: the last one stays on the screen until the next."""
        src = make(self.dir / 'vfr.mkv', vf=",select='lt(n,50)+not(mod(n,5))'", extra=('-fps_mode', 'passthrough', '-c:a', 'pcm_s16le'))
        m = probe(src)
        self.assertFalse(m.constant)
        self.assertTrue(m.warnings)
        self.make_video([{'file': str(src), 'start': '0:01.800', 'end': '0:02.600'}, {'file': str(src), 'start': '0:04.120', 'end': '0:04.400'}], fps=25)
        self.assertEqual(numbers(self.out), [45, 46, 47, 48, 49] + [50] * 5 + [55] * 5 + [60] * 5 + [100] * 2 + [105] * 5)

    def test_other_sizes_rates_turns_and_files_without_sound(self) -> None:
        tall = self.dir / 'tall.mp4'
        ffmpeg('-i', str(self.main), '-map', '0:v', '-t', '1', '-c', 'copy', str(self.dir / 'flat.mp4'))
        ffmpeg('-i', str(self.dir / 'flat.mp4'), '-c', 'copy', '-metadata:s:v:0', 'rotate=90', str(tall))
        m = probe(tall)
        self.assertEqual((m.width, m.height, m.audio), (H, W, False))
        picture = self.dir / 'title 100%d.png'
        ffmpeg('-f', 'lavfi', '-i', 'color=red:s=301x201', '-frames:v', '1', '-update', '1', str(picture))
        fast = make(self.dir / 'fast.mp4', '50', 2)
        plan = self.make_video([{'file': str(self.main), 'end': '0:01'}, {'file': str(tall), 'end': '0:01'}, {'file': str(picture), 'duration_ms': 500},
                                {'file': str(fast), 'start': '0:00.500', 'end': '0:01.500'}])
        self.assertEqual([r['until'] for r in plan['timeline']], ['0:00:01.000', '0:00:02.000', '0:00:02.520', '0:00:03.520'])
        got = pixels(self.out)
        self.assertEqual([number(f) for f in got[63:88]], [26 + 2 * i for i in range(25)])
        self.assertTrue(all(f[W * 50 + 2] < 25 and f[W * 51 - 3] < 25 and max(f[W * 50:W * 51]) > 60 for f in got[25:50]))  # bars around the tall one
        self.assertEqual([round(b / 1000, 2) for b in beeps(self.out)], [0.0, 3.0])


if __name__ == '__main__':
    unittest.main(verbosity=2)
