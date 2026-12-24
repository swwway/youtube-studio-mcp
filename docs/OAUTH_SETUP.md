# Google OAuth setup

You do this once, with the Google account that owns the channel. It is free. You create your own OAuth client, so nobody
else's application sees your channel.

## 1. Project and APIs

In the [Google Cloud console](https://console.cloud.google.com/):

1. Create a project.
2. Under **APIs & Services → Library** enable **YouTube Data API v3** and **YouTube Analytics API**.

## 2. Consent screen

- Audience: **External**. Add the channel owner's Google account as a **test user**.
- Scopes: `…/auth/youtube`, `…/auth/youtube.force-ssl`, `…/auth/yt-analytics.readonly`.

The publishing status decides how long the sign-in lasts:

| Status | Refresh token | Setting |
|---|---|---|
| Testing | expires 7 days after you consent | `YTS_OAUTH_APP_MODE=testing` (default); `get_quota_status` warns a day ahead |
| In production, unverified | does not expire on a timer | `YTS_OAUTH_APP_MODE=production`; Google shows a "hasn't verified this app" page when you sign in |

## 3. Client

**Credentials → Create credentials → OAuth client ID → Desktop app**, then download the JSON and run:

```bash
~/.venvs/youtube-studio-mcp/bin/youtube-studio-mcp auth-init --client-secret ~/Downloads/client_secret_XXXX.json
```

The command moves the file into `YTS_HOME` with mode 0600, **deletes the downloaded copy**, and prints a sign-in address.

## 4. Sign in

1. Open the address in a browser where the channel owner is signed in.
2. If Google asks which channel, pick the channel itself, not your personal profile.
3. Google redirects to `http://localhost:8765/?state=…&code=…`. The page does not load, and that is expected: nothing
   listens there. Copy the address from the address bar and run this in your own terminal:

```bash
YOUTUBE_CHANNEL_ID=UCxxxxxxxxxxxxxxxxxxxxxx ~/.venvs/youtube-studio-mcp/bin/youtube-studio-mcp auth-finish 'http://localhost:8765/?state=…&code=…'
```

The code works once and only for a few minutes. Do not paste it into a chat. `MISMATCH` means you picked another channel:
run `auth-init` again. After any new sign-in restart the MCP server: a running one keeps the sign-in it started with.

## Check and revoke

- `~/.venvs/youtube-studio-mcp/bin/youtube-studio-mcp status` shows the state without the network; the same command with
  `whoami` asks Google (1 quota unit).
- To revoke access, remove the app at <https://myaccount.google.com/permissions>, then delete `token.json` from `YTS_HOME`.
