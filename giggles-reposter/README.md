# Giggles repost helper

This is a deliberately small, manual-trigger tool for preparing the newest
authorised Reel from either configured Instagram account and, once Giggles
provides its supported publishing request, submitting it with a fixed caption.

## What it does

- Looks at the most recent Reel from each configured source.
- Chooses the newer Reel that has not already been handled.
- Downloads it locally with `yt-dlp` and records it in `data/state.json`.
- Uses `GIGGLES_ACCESS_TOKEN` only at run time; no token is saved in this
  project or printed to the console.
- Requires an explicit `--confirm` before a publish request can be sent.

## First-time setup

1. Install [yt-dlp](https://github.com/yt-dlp/yt-dlp) and make sure `yt-dlp`
   is available in your terminal. If it is in another location, set
   `YT_DLP_BIN` to its full path.
   If Instagram requests a login, sign in to Instagram in Chrome and set
   `YT_DLP_COOKIES_FROM_BROWSER=chrome` for that terminal. The session stays
   on this computer and is never written to this project.
2. Copy `config.example.json` to `config.json` and set the `publisher.postUrl`
   and field names only when Giggles gives you the supported upload schema.
   Do not commit `config.json` if it contains private values.
3. In PowerShell, set a fresh token for the current window only:

   ```powershell
   $env:GIGGLES_ACCESS_TOKEN = "paste-a-fresh-token-here"
   ```

## Use

Prepare the newest unhandled Reel:

```powershell
node src/giggles-reposter.mjs prepare
```

Inspect the prepared post ID shown by the command, then publish it only after
the Giggles endpoint and fields are configured:

```powershell
node src/giggles-reposter.mjs publish --id POST_ID --confirm
```

`publish` refuses to run without `--confirm`, without a fresh token, or when
the Giggles endpoint is not configured. A failed request is not marked as
posted, so it can be retried after the underlying error is corrected.

## Important limitation

The public Giggles reference repository supplies authentication and read-only
examples, but not a supported video-upload/post request. This project therefore
does not guess an endpoint. Configure `publisher.postUrl` only from Giggles'
current, approved documentation or direct developer guidance.
