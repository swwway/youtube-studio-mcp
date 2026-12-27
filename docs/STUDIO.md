# Studio Editor tools (optional)

Off by default. `YTS_ENABLE_STUDIO=1` turns them on.

## Read this first

- These tools click through the YouTube Studio web page. That is not an official API. YouTube's Terms of Service restrict
  automated access, so using them is your decision and your risk.
- A saved Studio edit re-processes the video and **cannot be undone** (YouTube Help 16564646). Keep the original file. A video
  that is not published yet is better edited as a file: [EDITING.md](EDITING.md).
- The selectors were checked in December 2026 on a Russian-language Studio. Element ids do not depend on the language and
  the texts are matched in English and Russian, but **the English interface has not been checked live**, and other
  languages are not supported.
- If Studio asks you to sign in or shows a verification page, the tool stops. It never types credentials and never tries
  to pass a check.

## Start Chrome

The tools attach to a Chrome that is already running. Use a separate profile for it:

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.chrome-youtube-studio"
```

Sign in to the channel there by hand. **Any program on your computer that can reach port 9222 controls that browser and
the account in it.** Do not use your everyday profile, never expose the port to the network, and close this Chrome when
you are done. The server accepts loopback addresses only.

## How an edit goes

1. A plan tool (`studio_trim_or_cut_plan`, `studio_blur_plan`, `studio_set_end_screen_or_cards`) checks the numbers
   without a browser and returns a preview token.
2. `studio_apply_editor_changes` with `mode="rehearse"` does every step, reads every field back, takes a screenshot and
   closes the tab without saving.
3. You look at the screenshot.
4. The same tool with `mode="apply"` and `confirm=true` asks you in a dialog, or for a `yes` in your terminal if your
   MCP client has no dialogs, then repeats the steps and saves. Without a finished rehearsal it refuses. If a value differs from the plan, it stops before Save.

An info card finds its video by the exact title. If two of your videos have the same title, the tool stops.

For a blur, `studio_frames` returns screenshots of the frame with a percent grid to read coordinates from, and
`studio_find_moment` finds the first and the last frame on which that area looks the same: these times go into the plan.

## Exact times

Times are given to the millisecond (`0:15:20.360`). Studio itself counts in frames, and on a video that was edited before, its
time fields are up to 40 ms away from the picture. So the tool first measures the clock of the very video: it finds the frame rate
and the moment that Studio means by its labels, then picks the labels by these moments. Measured on saved videos at 25 and
30 fps, December 2026:

- **Cut.** Exactly the frames from `first_removed_frame` up to `first_kept_frame` go. Both are the nearest to your times, at most
  half a frame away.
- **Blur.** Covers every frame from the one on the screen at `start` to the last one before `end`, and none beyond them if the
  clock allows it. With `follow=true` Studio may add a frame on each side.

The rehearsal already returns the exact frames (`cuts_exact`, `blurs_exact`) and `check_at`, the moments to look at with
`studio_frames(grid=false)` once processing is over. If the video in the editor has another length than the one the plan was made
for, the tool stops before Save.

Rates other than 25 and 30 fps are covered by offline tests only. Trim and blur are not offered by Studio for most Shorts; the
answer then carries Studio's own reason.

After a cut, YouTube does not move the timestamps in the description. The plan returns recalculated chapters; write them
with `set_video_chapters` once processing is over.

## Upload

Use `upload_video`: it goes through the API and needs no browser. `studio_upload_video` is from the time when YouTube locked API
uploads of unaudited projects to private (until 2 November 2026) and stays for the case that the API refuses. It
uploads as unlisted or private only, and there is no rehearsal: choosing the file already creates a private draft. The
file has to be readable at the same path on the machine where Chrome runs. It marks the video as **not made for kids**;
if yours is, change that in Studio.

Try `dry_run=true` first.

## Check your own setup

From a clone of the repository (see Tests in the [README](../README.md)). This rehearses a trim with a cut and an end
screen on one of your videos (at least 11 minutes long), saves nothing, and then checks that the editor opens with no
unsaved edit in it:

```bash
YTS_ENABLE_STUDIO=1 YOUTUBE_CHANNEL_ID=UC… .venv/bin/python tests/live_readonly.py --video VIDEO_ID --duration-s SECONDS
```

Add `--card-title "Title of another public video"` to rehearse an info card too. Blur, moments, frames and upload are not covered.
