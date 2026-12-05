# Giggles Reposter Bot

A local web dashboard that finds Instagram Reels from accounts you choose and reposts them to your Giggles account, either one at a time or automatically on a schedule.

Everything runs on your own computer. The dashboard only listens on `127.0.0.1`, and your Giggles login and Instagram session are stored in the local `data/` folder, which git ignores.

## Features

- **Paste a link to post it.** Drop any Instagram Reel URL into the composer and it is downloaded and published.
- **Account monitoring.** Add Instagram accounts. The bot checks them on an interval and queues new reels.
- **Allowance.** Set a total posting limit per cycle (for example, 10 posts every 6 hours) and a separate limit for each account.
- **Post now.** Post the next _N_ unposted reels from one account, with a cool-down between posts.
- **Queue.** Preview each video, edit its caption, and retry failed posts.
- **Light and dark themes.** Follows your system theme, or set it yourself with the button in the top bar.

## Requirements

| What | Why |
| --- | --- |
| Python 3.10+ | Runs the bot (`fastapi`, `uvicorn`, `requests`) |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp/releases/latest) | Downloads the reels |
| Google Chrome (recommended) | Used headlessly to list an account's reels |
| A Giggles account | Where the videos get posted |

## Setup

1. **Get the code**

   ```powershell
   git clone https://github.com/dixonsimon/giggles-reposter.git
   cd giggles-reposter/giggles-bot
   ```

2. **Install the Python packages**

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. **Add yt-dlp.** The bot doesn't ship with it.
   - Windows: download `yt-dlp.exe` from the [latest release](https://github.com/yt-dlp/yt-dlp/releases/latest) and put it in the `giggles-bot/` folder. Or run `winget install yt-dlp`.
   - macOS/Linux: `pip install yt-dlp` or `brew install yt-dlp`.

   The bot looks for `giggles-bot/yt-dlp.exe` first and then for `yt-dlp` on your `PATH`.

4. **Start the bot**

   ```powershell
   python app.py
   ```

   On Windows you can double-click `start_bot.bat` instead. The dashboard opens at <http://127.0.0.1:8462/>.

## First run

1. **Connect Giggles.** Click **Connect** and sign in with Google, using the account you use on Giggles. You are sent back to the dashboard.
2. **Add your Instagram session ID** under **Settings → Instagram sign-in → Session ID**. Instagram only shows reel lists to signed-in visitors, so the bot needs one. To get it:
   1. Sign in to instagram.com in your browser. A secondary account is the safer choice.
   2. Open DevTools (F12), go to **Application → Cookies → https://www.instagram.com**.
   3. Copy the value of the `sessionid` cookie and paste it into Settings.

   > Treat the session ID like a password. Anyone who has it is logged in as you. It is saved only in `giggles-bot/data/config.json` on your machine. Never share that file or commit it. If it leaks, log out of Instagram in the browser to revoke it.
3. **Add accounts** in the **Accounts** panel, by username (`@name`) or profile URL. You can set a per-account limit there.
4. **Post.** Either paste a reel link into the composer, use **Post now** on an account, or turn on **Post new reels automatically** under Automation (off by default).

## Configuration

All settings can be changed in the dashboard and are saved to `data/config.json`.

| Setting | Default | Meaning |
| --- | --- | --- |
| Posts per window | 10 | Total posts allowed in one window |
| Window length | 6 h | How often the allowance resets |
| Wait between posts | 3 min | Cool-down between automatic posts |
| Check accounts every | 15 min | How often monitored accounts are checked |
| Caption template | `{caption}` | `{caption}` is replaced with the original caption |
| Port | 8462 | Dashboard port |

Set the `GIGGLES_BROWSER` environment variable to a browser's full path if Chrome isn't found automatically.

## Troubleshooting

- **"Instagram blocked the scan"**: your session ID expired. Paste a fresh one in Settings.
- **"Sorry, this page isn't available"**: the account was renamed, made private, or removed.
- **Rate limited (429)**: Giggles is throttling uploads. The bot waits and retries, so lower your allowance if it keeps happening.
- **Port already in use**: on Windows the bot frees port 8462 on start. You can also change `port` in Settings.

## Files

| Path | What it is |
| --- | --- |
| `app.py` | FastAPI server and API routes |
| `reposter_bot.py` | Discovery, download and publishing logic |
| `instagram_service.py` | Reel listing (headless Chrome) and downloads (yt-dlp) |
| `giggles_client.py` | Giggles API client (OAuth, upload, post) |
| `database.py` | Local JSON storage for the queue and quota history |
| `config.py` | Paths, defaults and settings storage |
| `templates/` | Dashboard UI |
| `data/` | **Your private data**: tokens, session, queue. Git ignores it |
| `media/` | Downloaded videos. Git ignores it |

## Please use responsibly

Only repost content you have the rights or the creator's permission to share, and credit creators. Automating Instagram may break its Terms of Use and can get the account you use flagged. Use the tool at your own risk.
