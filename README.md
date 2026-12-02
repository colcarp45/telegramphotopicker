# Telegram Photo Picker & Points System

A web dashboard and Telegram bot for daily multi-select photo sending, clothing & verification uploads, weighted rarity rewards, diminishing-odds reward gambling, and one-click database backups.

## Deploy 24/7 on Railway with `thepack.space` (Recommended)

1. **Push to a private GitHub repository:** Unzip this folder, push it to a private GitHub repo (never commit `.env` or `data/`).
2. **Create a Railway project:** On [Railway](https://railway.com/), click **New Project → Deploy from GitHub Repo** and select your repo. Railway automatically reads `railway.json` and `Dockerfile`.
3. **Attach a Persistent Volume:** In your Railway service, open **Volumes → Add Volume**, and set the **Mount Path** to `/data`. This preserves `photos.db` and all uploaded pictures across every redeploy.
4. **Set Environment Variables:** In Railway's **Variables** tab, add:
   - `DATA_DIR` = `/data`
   - `TELEGRAM_BOT_TOKEN` = your `@BotFather` token
   - `WEB_PASSWORD` = a strong password for your web dashboard
   - `ADMIN_CHAT_ID` = your personal Telegram chat ID (send `/id` to your bot)
   - `TARGET_CHAT_ID` = recipient's or group's Telegram chat ID (send `/id` to your bot)
5. **Connect `thepack.space`:** Under **Settings → Public Networking → + Custom Domain**, add `thepack.space` (or `photos.thepack.space`), then add both the **CNAME** and **TXT** verification records Railway gives you at your DNS provider.

## Run Locally on Your Computer

1. **Install dependencies** (Python 3.10+):
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate   # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
2. **Configure `.env`:** Copy `.env.example` to `.env`, set `TELEGRAM_BOT_TOKEN`, `WEB_PASSWORD`, `ADMIN_CHAT_ID`, and `TARGET_CHAT_ID`.
3. **Start the server:**
   ```bash
   uvicorn app:app --reload
   ```
   Open http://127.0.0.1:8000 in your browser.

## Bot Commands
- `/menu` or `/points` — Open the interactive Points & Rewards menu (Upload Clothing, Upload Verification, Select a Reward, Points History).
- `/rewards` — View your 3 locked-in reward choices, gamble points to upgrade them, or re-roll.
- `/id` — Display the current chat's ID for `.env` / Railway setup.
- `/addreward <starting_cost> [basic|uncommon|rare] <Reward Name> | <Optional Description>` — Admin-only shortcut to add rewards from Telegram.
- `/listrewards` — Admin-only view of all rewards, rarities, and current vs. starting costs.
