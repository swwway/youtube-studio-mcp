# youtube-studio-mcp

MCP server (stdio, Python) for one YouTube channel. Public repository, MIT.

## Layout

- `src/youtube_studio_mcp/server.py` — tool definitions; `cli.py` — `serve`, `auth-init`, `auth-finish`, `status`, `whoami`, `approve`, `tools`, `call`;
  `calls.py` — the last two: the server inside this process, exit codes
- `core/` — config, policy gate, SQLite store, lock between processes, chapters and SEO rules (no network)
- `api_layer/` — OAuth and the YouTube Data / Analytics client
- `studio_browser/` — optional Studio Editor layer over CDP; `preview.py` measures the clock of a video, `find.py` finds moments
- `media/` — optional editing of local files with ffmpeg: `probe`, `moments`, `render` (plan and command), `job` (its own process)
- `tests/` — offline, on a fake API; `tests/live_readonly.py` is manual and needs your own channel

- `packaging/` — the MCP bundle and the registry card; `build.py` puts them together with the version of `pyproject.toml`

## Release

Raise `version` in `pyproject.toml`, run `uv lock`, merge, push the tag `vX.Y.Z`. `.github/workflows/release.yml` runs the
tests, makes the GitHub release with the `.mcpb` and publishes the card to the MCP registry.

## Check

`python -m unittest discover -s tests` in an environment with `pip install -e .`

## Rules

- A mutation goes through `PolicyGate`. Do not add a way around it, and do not add deletion.
- What cannot be undone goes through `_ask()`: a dialog, or the user's own `approve` in a terminal. A tool argument is the
  model's word and is never enough.
- A tool that changes the channel runs through `_edit()`: another server of this user may be between its read and its write.
  Studio tools hold `studio.lock` instead: `StudioSession` takes it for as long as the browser works.
- Every new Data API method gets its price in `DATA_COST`; a test checks this.
- Read-modify-write starts from `_base()`, not `get_video()`: YouTube serves stale reads for minutes after a write. It ends
  in `_update()`, which remembers the write even when its answer is lost.
- The privacy of an upload has no default at any level: `videos.insert` without it makes the video public.
- An upload goes on after a break only through `next_chunk()` of the same request. What was sent is seen by `_UploadWire`, not guessed from the progress: «may be on the channel» is said from the last piece on.
- `call` has no option that says yes for the user. `cli.main(said_yes=True)` is for a wrapper that has asked them.
- We do not retry any other insert: without an answer it may have been done. (httplib2 still sends it once more when the
  connection breaks before the first byte of the answer.)
- A rollback puts back only what its edit changed (`Snapshot.restores`). A snapshot exists only for an edit that can be
  undone: not after a refusal, a Studio save, or a request that changed neither text nor visibility.
- A rollback takes a `snapshot_id` and nothing else. «Undo the last edit of this video» would guess, and a wrong guess
  reopens a hidden video.
- Times of an edit are integers in ms (`core/timing.py`); they become frames in one place, by the measured clock of the video
  (`preview.Clock`) or the output grid (`media/render.py`). Never by a constant frame rate or a Studio label taken at its word.
- A blur may cover a frame too many, never one too few. A cut removes exactly the frames it names.
- Tools and their nested fields forbid unknown names (`Server`, `Strict`): a misspelled `dry_run` must not become an edit, and
  a misspelled `end` must be an error, not a blur to the end of the video.
- File tools never write over a file and never read or write in `YTS_HOME`, except their screenshots and render jobs.
- Studio steps verify each field and stop before Save on any difference. `rehearse` never saves.
- No tokens, channel IDs, real video IDs or Studio screenshots in the repository, tests included.
