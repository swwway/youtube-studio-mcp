"""Blurs, words and music in a rendered file."""
from __future__ import annotations

import unittest

from clips import Files, W, ffmpeg, pixels

from youtube_studio_mcp.media import moments
from youtube_studio_mcp.media.probe import probe


class Hides(Files):
    # ---- hiding
    def test_blur_hides_exactly_the_planned_frames(self) -> None:
        for style in ('blur', 'pixels', 'solid'):
            with self.subTest(style):
                self.out.unlink(missing_ok=True)
                plan = self.make_video([{'file': str(self.main), 'start': '0:01', 'end': '0:04', 'blurs': [
                    {'x': 4, 'y': 50, 'w': 96, 'h': 50, 'start': '0:02.110', 'end': '0:03.050', 'style': style}]}], quality='high')
                got, clean = pixels(self.out), pixels(self.main)[25:100]
                differ = [i for i, (a, b) in enumerate(zip(got, clean, strict=True))
                          if sum(abs(x - y) > 40 for x, y in zip(a[W * 80:W * 81], b[W * 80:W * 81])) > 4]
                self.assertEqual(differ, list(range(52 - 25, 77 - 25)))  # 2.080 is on the screen at 2.110, 3.040 at 3.049
                self.assertEqual(plan['blurs_exact_source_time'], [{'clip': 1, 'first_hidden_frame': '0:00:02.080', 'last_hidden_frame': '0:00:03.040'}])

    def test_blur_moves_along_its_path(self) -> None:
        self.make_video([{'file': str(self.main), 'end': '0:02', 'blurs': [
            {'x': 0, 'y': 10, 'w': 25, 'h': 20, 'style': 'solid', 'path': [{'at': '0:00', 'x': 0, 'y': 10}, {'at': '0:01', 'x': 75, 'y': 10}]}]}])
        got = pixels(self.out)
        for n, left in ((0, 0), (1, 4), (10, 56), (24, 138), (25, 144), (49, 144)):
            dark = [x for x in range(W) if got[n][W * 20 + x] < 40]
            self.assertAlmostEqual(dark[0], left, delta=2)
            self.assertAlmostEqual(len(dark), 48, delta=6)

    # ---- words and music
    def test_words_are_only_words(self) -> None:
        """Characters that mean something to ffmpeg must reach the picture, and stay for the given time only."""
        self.make_video([{'file': str(self.main), 'end': '0:02'}], texts=[
            {'text': "50% of 'it'; [x], a:b \\ %{pts}\nsecond", 'start': '0:00.400', 'end': '0:01', 'y': 25, 'size': 12, 'color': '#FFFF00'}])
        lit = [i for i, f in enumerate(pixels(self.out)) if max(f[:W * 50]) > 180]
        self.assertEqual(lit, list(range(10, 25)))

    def test_music_lies_under_the_voice_and_fades(self) -> None:
        tone = self.dir / 'tone.wav'
        ffmpeg('-f', 'lavfi', '-i', 'sine=f=300:d=1.5:r=44100', '-af', 'volume=12dB', str(tone))
        self.make_video([{'file': str(self.main), 'end': '0:04'}], music={'file': str(tone), 'volume_db': -6}, fade_out_ms=1000)
        spans = moments.silences(probe(self.out), -40, 100)
        self.assertEqual(probe(self.out).duration_s, 4.0)
        self.assertTrue(all(s['start'] >= '0:00:03.700' for s in spans), spans)  # the track repeats: no gap at 1.5 and 3 s


if __name__ == '__main__':
    unittest.main(verbosity=2)
