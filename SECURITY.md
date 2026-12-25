# Security

## Reporting

Please report vulnerabilities privately through **Security → Report a vulnerability** in this repository, not in a public
issue. Never attach `client_secret.json`, `token.json`, screenshots of your Studio or the database.

## What protects your channel

- The policy gate (`core/policy_gate.py`) decides on every change: one channel, no deletion, going public only with a
  preview token and a confirmation.
- Preview tokens are single use, live 30 minutes and are tied to the video, the action and its parameters.
- If the client supports MCP elicitation, the server asks the human in a dialog before a video goes public and before a
  Studio save. A no, a closed dialog or a failed one stops the change, and the answer is not a tool argument, so the model
  cannot fill it in.
- Tokens and the client secret are written with mode 0600 into a 0700 directory. No tool returns them.
- The server refuses to upload files from its own credentials directory, also through a symlink.
- With file editing on, ffmpeg reads only local files: playlists and network addresses are refused. Sources are never changed and
  an existing file is never overwritten.
- stdio transport only, no listening port. The Chrome address must be loopback.

## What it does not protect from

- **A model that lies.** A client without elicitation passes `confirm_public=true` on the model's word. Keep tool approval
  on in your client for `set_video_visibility`, `rollback_video_metadata` and `studio_apply_editor_changes`.
- **Prompt injection.** Comments, transcripts and search terms are marked as untrusted, but a model can still be misled.
- **Which file gets uploaded.** `upload_thumbnail`, `upload_caption` and `studio_upload_video` take any image, caption or
  video file you can read, and a thumbnail is visible to viewers at once. Keep tool approval on for them too. With file editing
  on, `file_render` takes any video, picture or sound you can read and writes an `.mp4` to any folder you can write to.
- **Other programs under your user account.** They can read `YTS_HOME` and use an open Chrome debugging port.
- **The OAuth scope is broader than the tools.** Google has no narrower scope for editing metadata, so a stolen token can
  do more than this server does. Revoke it at <https://myaccount.google.com/permissions>.
