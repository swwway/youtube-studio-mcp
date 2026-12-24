# youtube-studio-mcp

MCP server (stdio, Python) for one YouTube channel. Public repository, MIT.

## Layout

- `src/youtube_studio_mcp/server.py` — tool definitions; `cli.py` — `serve`, `auth-init`, `auth-finish`, `status`, `whoami`
- `core/` — config, policy gate, SQLite store, chapters and SEO rules (no network)
- `api_layer/` — OAuth and the YouTube Data / Analytics client
- `studio_browser/` — optional Studio Editor layer over CDP
- `tests/` — offline, on a fake API; `tests/live_readonly.py` is manual and needs your own channel

## Check

`python -m unittest discover -s tests` in an environment with `pip install -e .`

## Rules

- A mutation goes through `PolicyGate`. Do not add a way around it, and do not add deletion.
- Every new Data API method gets its price in `DATA_COST`; a test checks this.
- Read-modify-write starts from `_base()`, not `get_video()`: YouTube serves stale reads for minutes after a write. It ends
  in `_update()`, which remembers the write even when its answer is lost.
- We do not retry an insert: without an answer it may have been done. (httplib2 still sends it once more when the
  connection breaks before the first byte of the answer.)
- A rollback puts back only what its edit changed (`Snapshot.restores`). A snapshot exists only for an edit that can be
  undone: not after a refusal, a Studio save, or a request that changed neither text nor visibility.
- A rollback takes a `snapshot_id` and nothing else. «Undo the last edit of this video» would guess, and a wrong guess
  reopens a hidden video.
- Studio steps verify each field and stop before Save on any difference. `rehearse` never saves.
- No tokens, channel IDs, real video IDs or Studio screenshots in the repository, tests included.
