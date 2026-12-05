# Giggles Reposter

Tools for reposting Instagram Reels to [Giggles](https://usegiggles.com).

| Folder | What it is | Start here if… |
| --- | --- | --- |
| [`giggles-bot/`](giggles-bot/) | **The main app.** A local web dashboard (Python) with a posting queue, account monitoring, allowances and light and dark themes. | you want the full tool |
| [`giggles-reposter/`](giggles-reposter/) | A small command-line helper (Node.js) that prepares and publishes one reel at a time, and only when you pass `--confirm`. | you want something minimal |

## Quick start (dashboard)

```powershell
git clone https://github.com/dixonsimon/giggles-reposter.git
cd giggles-reposter/giggles-bot
python -m pip install -r requirements.txt
# put yt-dlp.exe in this folder (https://github.com/yt-dlp/yt-dlp/releases/latest)
python app.py
```

Then open <http://127.0.0.1:8462/>, click **Connect**, and add your Instagram session ID under Settings. See [giggles-bot/README.md](giggles-bot/README.md) for the full guide.

## Your data stays local

- Nothing personal is in this repository. Giggles tokens, your Instagram session ID, the queue and downloaded videos are written to `giggles-bot/data/` and `giggles-bot/media/`, and `.gitignore` excludes both.
- The dashboard binds to `127.0.0.1` only and rejects requests for other hostnames.
- The Supabase key in `config.py` is Giggles' **publishable** (public) client key, the same one the Giggles app ships. It is not a secret.
- If you fork this repo, check `git status` before committing so that `data/`, `config.json` and cookie files are never staged.

## Credits

The Giggles API notes this project builds on come from [englishmarshall9000/gigglesapi](https://github.com/englishmarshall9000/gigglesapi).

## Disclaimer

This is an unofficial tool, not affiliated with Giggles or Instagram. Only repost content you have permission to share, and credit the original creators. Automating Instagram may break its Terms of Use.
