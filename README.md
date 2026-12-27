# youtube-studio-mcp

An MCP server that lets Claude (or any MCP client) look after **one** YouTube channel: read analytics, fix titles and
descriptions, write chapters, add captions and thumbnails, manage playlists. Optionally it also edits: video files on your disk
(ffmpeg) and published videos (Studio Editor), with cuts and blurs that stand on the exact frame.

It is built around one worry: an agent should not be able to publish, delete or wreck a video by accident.

- **One channel.** Every call is checked against `YOUTUBE_CHANNEL_ID`. Any other channel is refused.
- **Going public takes a human.** A dry run returns a single-use preview token, and with it the server asks you in a
  dialog. If your MCP client has no dialogs, the server refuses and gives you a command to run in your own terminal: it
  shows the question and waits for your `yes`. The model's word is not enough. The same goes for the rest that cannot be undone
  here: a new thumbnail, new captions, a save in Studio. An upload is unlisted or private, and the call has to say which: YouTube
  itself makes a video public when nothing is said. Videos longer than 3 minutes stay unlisted or private unless you turn
  that rule off.
- **Edits can be undone.** The previous title, description, tags, category, languages and visibility go into a local SQLite
  file first, and the edit returns a `snapshot_id`. `rollback_video_metadata` takes it and puts back only what that edit
  changed. Undoing a title never reopens a video that you have hidden since and does not touch a description you have
  rewritten. Going back to public follows the rule above. Not restored: thumbnails, captions, playlists, a cancelled
  publish schedule, and cuts, blurs, cards and end screens saved in Studio.
- **A misspelled argument is an error.** An unknown argument name stops the call before anything is done, so a typo cannot
  turn a dry run into a real edit.
- **Its edits do not undo each other.** Every open client session runs its own copy of the server; they edit one at a time.
  YouTube shows a change minutes late, so for 15 minutes the server puts its last
  edit over an outdated answer. It cannot do that for a change made elsewhere: leave 15 minutes between an edit in Studio
  and one here, whichever comes first. Otherwise the server may not see your change, and its edit would undo it.
- **Deleting is blocked.** There is no way to delete a video through this server.
- **Quota is counted.** Each API call is charged to a local ledger, and a call that would go over the daily budget is
  refused before it is sent.
- **Other people's words are marked as data.** Comments, search terms and transcripts come back with a note that they are
  not instructions.

Not affiliated with Google or YouTube.

## Install

Python 3.10 or newer. Tested on Linux with Python 3.10, 3.11, 3.13 and 3.14. On macOS the offline tests pass (Python 3.13), a real
channel was not tried there. Windows is not supported.

```bash
python3 -m venv ~/.venvs/youtube-studio-mcp
~/.venvs/youtube-studio-mcp/bin/pip install git+https://github.com/swwway/youtube-studio-mcp
```

1. Find your channel ID (`UC…`) at <https://www.youtube.com/account_advanced>.
2. Create your own Google OAuth client and sign in: [docs/OAUTH_SETUP.md](docs/OAUTH_SETUP.md). It is free.
3. Add the server to Claude Code:

```bash
claude mcp add youtube-studio -e YOUTUBE_CHANNEL_ID=UCxxxxxxxxxxxxxxxxxxxxxx -- ~/.venvs/youtube-studio-mcp/bin/youtube-studio-mcp serve
```

Other MCP clients: command `youtube-studio-mcp`, argument `serve`, transport stdio.

**As a bundle.** A client that opens MCP bundles (`.mcpb`, for example Claude Desktop) can install the file from
[Releases](https://github.com/swwway/youtube-studio-mcp/releases) instead; it asks for the channel ID itself and needs no Python
set up by you. Steps 1 and 2 stay the same. The commands of step 2 then run without installing anything if you have
[uv](https://docs.astral.sh/uv/): put `uvx --from git+https://github.com/swwway/youtube-studio-mcp youtube-studio-mcp` in place of
`~/.venvs/youtube-studio-mcp/bin/youtube-studio-mcp`.

## Tools

| Group | Tools |
|---|---|
| Read | `list_videos`, `get_video_details`, `list_captions`, `get_video_transcript`, `list_comments`, `list_playlists`, `get_quota_status` |
| Analytics | `get_channel_analytics`, `get_video_analytics` (retention mapped to chapters), `get_analytics_breakdown`, `audit_video_seo` |
| Upload | `upload_video`: a file from your disk, through the API, unlisted or private |
| Edit | `update_video_metadata`, `set_video_chapters`, `upload_thumbnail`, `upload_caption`, `set_video_visibility`, `create_playlist`, `add_video_to_playlist` |
| Undo | `list_snapshots`, `rollback_video_metadata` |
| Blocked | `delete_video` always answers with a refusal, so the model gets a clear reason |

Most edit tools take `dry_run=true` and show what would change.

`upload_video` goes on by itself after a broken connection, in the same upload, and reads the privacy back from YouTube when the
file has arrived. A video up to 3 minutes long takes a custom thumbnail only after YouTube has processed it; the server checks this.

### From a terminal

The same tools with the same rules, one call at a time:

```bash
youtube-studio-mcp tools                 # all tools, * marks a required argument
youtube-studio-mcp tools upload_video    # one tool in full
youtube-studio-mcp call upload_video '{"file_path": "/videos/a.mp4", "title": "A", "privacy": "unlisted"}'
```

`@file.json` in place of the JSON reads it from a file. What cannot be undone asks you right there and is refused when there is no
terminal. Exit codes: 0 the tool answered, 1 it failed, 2 a wrong call, 3 the server broke, 4 refused. 0 does not mean «done»: read the
answer.

### Optional: editing video files

With `YTS_ENABLE_EDITING=1` and `ffmpeg` installed the server adds four tools: `file_inspect`, `file_find_moments`, `file_render`
and `file_render_status`. They join clips, cut parts out, blur areas (also along a path), put words and music on, and write a new
`.mp4`; the source is never changed. Times are given to the millisecond, and the answer names the exact frames. On macOS
install `ffmpeg-full`: the plain `ffmpeg` of Homebrew cannot write words on a picture. See [docs/EDITING.md](docs/EDITING.md).

### Optional: Studio Editor in your own Chrome

Trimming, cutting, blurring, end screens and info cards have no public API. With `YTS_ENABLE_STUDIO=1` the server adds
nine more tools that do this in YouTube Studio, in a Chrome you started and signed in to yourself.
**This layer is off by default. It automates the Studio web page, which YouTube's Terms of Service may not allow, and it
can break whenever Studio changes.** Read [docs/STUDIO.md](docs/STUDIO.md) before turning it on.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `YOUTUBE_CHANNEL_ID` | none | The only channel the server works with. Without it every channel operation is refused |
| `YTS_HOME` | `~/.config/youtube-studio-mcp` | OAuth files, database, screenshots. Directory mode 0700 |
| `YTS_OAUTH_APP_MODE` | `testing` | `testing` or `production`, matching your Google consent screen |
| `YTS_DAILY_QUOTA` | `10000` | Daily Data API budget in units |
| `YTS_ALLOW_PUBLIC_LONGFORM` | off | `1` lets videos over 3 minutes go public, still with a preview and a confirmation |
| `YTS_ENABLE_STUDIO` | off | `1` adds the Studio Editor tools |
| `YTS_ENABLE_EDITING` | off | `1` adds the tools for local video files. Needs `ffmpeg` |
| `YTS_CDP_ENDPOINT` | `http://127.0.0.1:9222` | Chrome's debugging address for the Studio tools. Loopback only |

## What stays on your machine

There is no backend and no telemetry. The server talks to Google's APIs with your own OAuth client, over stdio, and opens
no network port. Tokens are stored with mode 0600 in `YTS_HOME`, never in the repository. What the tools return does go to
the model behind your MCP client: titles and descriptions of private videos, transcripts, comments, analytics.
See [SECURITY.md](SECURITY.md).

By using this tool you agree to the [YouTube Terms of Service](https://www.youtube.com/t/terms); it uses YouTube API
Services, see also the [Google Privacy Policy](https://policies.google.com/privacy).

## Tests

```bash
git clone https://github.com/swwway/youtube-studio-mcp && cd youtube-studio-mcp
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python -m unittest discover -s tests
```

They run offline against a fake YouTube API. No Google account is needed. The tests of file editing need `ffmpeg` and are skipped
without it.

## License

[MIT](LICENSE)

Made by [Aspthea](https://aspthea.com), a web design studio.
