# Security

## Reporting

Please report vulnerabilities privately through **Security → Report a vulnerability** in this repository, not in a public
issue. Never attach `client_secret.json`, `token.json`, screenshots of your Studio or the database.

## What protects your channel

- The policy gate (`core/policy_gate.py`) decides on every change: one channel, no deletion, going public only with a
  preview token and a confirmation.
- Preview tokens are single use, live 30 minutes and are tied to the video, the action and its parameters.
- What the server cannot take back asks the human in a dialog (MCP elicitation): a video going public, a Studio save, a new
  thumbnail, new captions. A no, a closed dialog or a failed one stops the change, and the answer is not a tool argument, so
  the model cannot fill it in. A yes to a thumbnail or captions is for the file that was shown, by its checksum, and for one upload.
- If the client has no dialogs, the change is refused with a command for you: `youtube-studio-mcp approve TOKEN`. It shows the
  same question, takes a `yes` typed in a terminal only, and counts for that one change with those exact parameters.
- Unknown argument names are errors, and nothing is done.
- `upload_video` has no default for the privacy and takes unlisted or private only. The request to YouTube always carries it, and the
  answer is checked against what YouTube shows.
- `youtube-studio-mcp call` follows the same rules. Its question takes a `yes` typed in a terminal only, and it has no option that
  answers for you.
- Servers of several client sessions take turns: a file lock in `YTS_HOME` keeps a read and the write that follows it
  together.
- Tokens and the client secret are written with mode 0600 into a 0700 directory. No tool returns them.
- The server refuses to upload files from its own credentials directory, also through a symlink.
- With file editing on, ffmpeg reads only local files: playlists and network addresses are refused. Sources are never changed and
  an existing file is never overwritten.
- stdio transport only, no listening port. The Chrome address must be loopback.

## What it does not protect from

- **An agent with a shell.** `approve` and `call` insist on a terminal, but a program that runs commands as you can open one, or call
  YouTube with your token directly. If your agent has a shell, keep command approval on. And read the question before you
  type `yes`: the model writes the titles in it.
- **Edits outside the dialog.** What can be put back does not ask: titles, descriptions, tags and chapters (a snapshot is kept for
  `rollback_video_metadata`), going back to unlisted or private (the answer names a publish schedule that this cancels). Neither
  does what only adds: a new playlist, a video in a playlist, an unlisted or private upload. Keep tool approval on in your
  client if you want to see each one first.
- **Prompt injection.** Comments, transcripts and search terms are marked as untrusted, but a model can still be misled.
- **Which file gets uploaded.** `upload_thumbnail`, `upload_caption`, `upload_video` and `studio_upload_video` take any image, caption or
  video file you can read. The dialog of the first two names the file, not its folder, and the two video uploads do
  not ask, so keep tool approval on for them. With file editing on, `file_render` takes any video, picture or sound you can read and writes an `.mp4` to any folder you can write to.
- **Other programs under your user account.** They can read `YTS_HOME` and use an open Chrome debugging port.
- **The OAuth scope is broader than the tools.** Google has no narrower scope for editing metadata, so a stolen token can
  do more than this server does. Revoke it at <https://myaccount.google.com/permissions>.
