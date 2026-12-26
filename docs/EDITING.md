# Editing local files (optional)

Off by default. `YTS_ENABLE_EDITING=1` adds four tools. They need `ffmpeg` and `ffprobe` (tested with 5.1, 6.1, 8.1 and 9.1) on the `PATH` and
work without the network, the YouTube account or a browser.

| Tool | What it does |
|---|---|
| `file_inspect` | Exact length, frame rate, size, warnings. With `at`: screenshots of exactly the frames on the screen at these times, with a percent grid |
| `file_find_moments` | `visible`: from which frame to which an area looks as it does now. `silence`: pauses, for cuts between words. `changes`: scene changes |
| `file_render` | Joins clips and pictures, cuts parts out, blurs areas, adds words and music, fades. Makes one new `.mp4` |
| `file_render_status` | Percent, result, cancel |

## Which way to edit

| | File first, then upload | Studio Editor ([STUDIO.md](STUDIO.md)) |
|---|---|---|
| Undo | the source file is never changed | none |
| Joining, words, music, moving blur along a path | yes | no |
| Views, comments and link of a published video | a new video | kept |

If the video is not published yet, edit the file.

## Times

All times are `H:MM:SS.mmm` (or `M:SS.mmm`). A picture can only change between frames, so an edge is put on a frame and the
answer names the real one:

- a cut, a clip and a text begin and end at the frame nearest to the given time, at most half a frame away;
- a cut shorter than one frame removes nothing and is refused;
- a blur covers every frame of its stretch: from the one on the screen at `start` to the one on the screen right before `end`.
  If the result has another frame rate, it covers every copy of these frames and at most one frame more on each side;
- sound is cut at the same moments as the picture, to the sample, with 5 ms of fade at each joint against clicks. Where the
  sound of the source has a hole or is over, the result has silence. If the recorder wrote uneven times for the sound, they are
  not corrected: the sound stays whole, `file_inspect` and the plan say by how many milliseconds it may be off. Unevenness and
  holes under 20 ms are never corrected. The finished file is measured: another number of frames or another
  length of the sound means `failed`, not `done`;
- a screen recording with a varying frame rate is laid out on an even grid first. `file_inspect` warns about such a file.

The plan returns `timeline`, `blurs_exact_source_time` and `check_at`: the frames around every joint and blur edge. Look at
them with `file_inspect(grid=false)` on the finished file before you upload it. This matters most for a blur that hides
something: the tool guarantees the frames, only you can see whether the area is large enough.

## Example

```json
{"output": "/home/me/videos/episode.mp4",
 "clips": [
   {"file": "/home/me/videos/title.png", "duration_ms": 2500},
   {"file": "/home/me/videos/raw.mp4", "start": "0:03.200", "end": "12:40",
    "cuts": [{"start": "4:10.480", "end": "4:31.920"}],
    "blurs": [{"x": 62, "y": 8, "w": 24, "h": 6, "start": "6:02.120", "end": "6:18.360", "style": "blur"},
              {"w": 12, "h": 10, "x": 0, "y": 0, "path": [{"at": "8:00", "x": 10, "y": 20}, {"at": "8:04", "x": 55, "y": 24}]}]}],
 "texts": [{"text": "Part one", "start": "0:02.500", "end": "0:06", "y": 85}],
 "music": {"file": "/home/me/music/quiet.mp3", "volume_db": -24},
 "fade_out_ms": 800}
```

Clip start, end, cuts and blurs are in the time of the source file, texts in the time of the result.

## Limits

- Video is read from `.mp4`, `.mov`, `.mkv` and `.webm`. `.ts`, `.flv` and `.avi` are refused: they have no exact index of their
  frames, so an edit could land on other ones. Convert them first: `ffmpeg -i rec.ts -crf 16 rec.mkv`.
- Of several sound tracks only the first one is used; `file_inspect` warns about it.
- The blur follows the points you give it. It does not find a face or an object by itself.
- One render at a time. It runs in its own process at low priority and goes on if the client disconnects.
- An existing file is never overwritten, a failed or cancelled render leaves nothing at the output path.
- Playlists are refused, and neither input nor output may be in the credentials directory.
- The result is H.264 with AAC sound in 8-bit color. HDR comes out washed out; `file_inspect` warns about it.
