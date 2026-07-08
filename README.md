# Telegram Channel Forwarder Bot

A resilient, resumable bot that forwards messages between Telegram channels at scale (built and tested against ~179 source channels), using Google Sheets as a lightweight state store so you can run it from anywhere — including a phone (Termux) — without a database or server.

## What it does

- Reads a list of **source → target channel pairs** from a Google Sheet.
- Copies every message (text, photos, videos, documents, long captions split into parts) from each source channel to its mapped target channel, in order.
- Tracks the **last forwarded message ID** per channel pair in the sheet, so if the script stops (phone sleeps, network drops, you close Termux), it picks up exactly where it left off — no duplicates, no re-scanning from scratch.
- Skips content it can't forward (stickers, giveaways, paid media, dice/game messages) instead of crashing.
- Retries automatically on Telegram flood waits and connection drops, with exponential backoff.
- Sends a detailed error report to a dedicated Telegram "log channel" if a channel pair hits an unrecoverable error, then halts *that pair only* and moves on to the next.
- Writes status (`In Progress`, `Completed`, `Halted`, `Error`) and a reason back into the sheet, so you have an at-a-glance dashboard of every channel pair's health.

## How it works

1. **State lives in Google Sheets**, not a local file or database. One row per channel pair with columns: `channel_id`, `target_id`, `last_message_id`, `status`, etc. This means you can inspect or manually edit progress from your phone's browser, and it survives reinstalls.
2. **Telethon** (MTProto client library) logs in as your personal Telegram account (not a bot account — this matters because bots can't read channel history the same way) and streams messages with `iter_messages`, oldest-first, starting from `last_message_id`.
3. Every message is classified and forwarded via `send_file` / `send_message` (not Telegram's native "forward" so that the target channel doesn't show a "Forwarded from" tag).
4. Progress is saved to the sheet every 20 messages (configurable), not after every single one, to stay under Google Sheets' API rate limits.
5. If an error happens mid-channel, it's logged to your error channel with a direct message link, then that pair is marked `Halted` and the loop moves to the next pair — one bad channel doesn't stop the whole run.

## Google Sheet format (required)

The sheet is the bot's entire database — every source→target pair you want forwarded must be a row here. Column **order matters** because the code writes progress back using fixed column letters (E–H), so don't rearrange them.

| Column | Letter | Header name       | Required? | Filled in by | Example              |
|--------|--------|--------------------|-----------|---------------|----------------------|
| 1      | A      | `channel_id`       | **Yes — you fill this in** | You | `-1001234567890` |
| 2      | B      | `target_id`        | **Yes — you fill this in** | You | `-1009876543210` |
| 3      | C      | `source_name`      | Optional (for your own reference only, not read by the code) | You | `News Channel A` |
| 4      | D      | `target_name`      | Optional (for your own reference only, not read by the code) | You | `My Mirror Channel` |
| 5      | E      | `last_message_id`  | Leave blank on first run | Bot | `4831` |
| 6      | F      | `last_updated`     | Leave blank on first run | Bot | `2026-07-08 14:32:01` |
| 7      | G      | `status`           | Leave blank on first run | Bot | `Completed` |
| 8      | H      | `status_reason`    | Leave blank on first run | Bot | `Done — Sent: 210, Skipped: 4` |

**Example sheet, header row + two channel pairs:**

| channel_id | target_id | source_name | target_name | last_message_id | last_updated | status | status_reason |
|---|---|---|---|---|---|---|---|
| -1001234567890 | -1009876543210 | Tech News Source | My Tech Mirror | | | | |
| -1005556667778 | -1002223334445 | Meme Dump | Meme Mirror | | | | |

Notes on filling this in:
- **`channel_id`** is the *source* channel you're reading from, **`target_id`** is where messages get copied *to*. Both must be numeric Telegram channel IDs (they look like `-100xxxxxxxxxx`) — usernames like `@channelname` also work if the code path in `get_channel_entity` matches, but numeric IDs are more reliable for private channels.
- **How to get a channel's numeric ID**: forward any message from that channel to [@userinfobot](https://t.me/userinfobot) or [@RawDataBot](https://t.me/RawDataBot) on Telegram, or use Telethon's `get_entity` in a quick throwaway script — the `id` will need a `-100` prefix for channels/supergroups.
- Your account must already be a **member of the source channel** (to read it) and have **posting permission in the target channel** (to write to it).
- Leave `last_message_id`, `last_updated`, `status`, and `status_reason` **blank** for a brand-new pair — the bot treats a blank/missing value as "start from the very beginning of the channel" and fills these columns in automatically as it runs.
- To **re-sync a channel from scratch**, manually clear its `last_message_id` cell back to blank or `0`.
- To **remove a pair**, delete its row entirely — an empty `target_id` will cause the bot to fail to resolve the channel and log an error instead of skipping cleanly.

## Requirements


- **Python 3.9+**
- A **Telegram account** (your personal account, used to read source channels)
- **Telegram API credentials** — get `api_id` and `api_hash` free from https://my.telegram.org (log in → API Development Tools → create an app)
- A **Google Cloud service account** with access to Google Sheets + Drive APIs, and a Google Sheet formatted with these columns (in this order): `channel_id`, `target_id`, `?`, `?`, `last_message_id`, `last_updated`, `status`, `status_reason` (columns E–H are written to automatically — adjust the column letters in `save_progress` if your sheet layout differs)
- A Telegram channel to use as the **error log channel** (create one, add your account, get its ID)

## Setup

**1. Clone the repo**
```bash
git clone https://github.com/Mukesh-P2/tg-forwarder.git
cd tg-forwarder
```

**2. Install dependencies**
```bash
pip install -r requirements.txt
```
(On Termux: `pip install -r requirements.txt` works the same way once you have `python` and `build-essential`-equivalent packages installed via `pkg`.)

**3. Get your Telegram API credentials**
- Go to https://my.telegram.org → log in → **API development tools**
- Create an app, copy the `api_id` and `api_hash`

**4. Set up your Google service account**
- In Google Cloud Console, create a project → enable **Google Sheets API** and **Google Drive API**
- Create a service account → generate a JSON key → save it as `credentials.json` in the project root
- Open your Google Sheet and **share it** with the service account's email (found in the JSON file as `client_email`), giving it Editor access
- Copy the Sheet ID from its URL: `https://docs.google.com/spreadsheets/d/THIS_PART_IS_THE_ID/edit`

**5. Configure environment variables**
```bash
cp .env.example .env
```
Edit `.env` and fill in:
```
TG_API_ID=your_api_id
TG_API_HASH=your_api_hash
ERROR_LOG_CHANNEL=-100xxxxxxxxxx
SHEET_ID=your_sheet_id
CREDENTIALS_FILE=credentials.json
```

**6. First run — log in to Telegram**
```bash
python forwarder.py
```
On first launch, Telethon will prompt for your phone number, a login code sent via Telegram, and (if enabled) your 2FA password. This creates a `forwarder_session` file so you won't be asked again.

## Usage

Just run:
```bash
python forwarder.py
```

The bot will:
1. Load all channel pairs and their last-forwarded message ID from your sheet.
2. Go through each pair in order, forwarding any new messages.
3. Update the sheet as it goes.
4. Exit once every pair has been processed (or stay running if you wrap it in a loop / cron job for continuous syncing).

**To run it continuously** (e.g. every few hours), wrap it in a shell loop or use `cron` / Termux's `termux-job-scheduler`:
```bash
while true; do python forwarder.py; sleep 3600; done
```

**To add a new channel pair**, just add a new row to the Google Sheet with `channel_id` and `target_id` filled in — no code changes needed.

## Security notes

- This bot uses your **personal account**, not a bot token — forwarding content you don't have rights to may violate Telegram's Terms of Service or copyright law depending on what you're forwarding. Use it for content you own or have permission to redistribute.

## Project structure

```
.
├── forwarder.py        # main bot logic
├── requirements.txt     # Python dependencies
├── .env.example         # template for required environment variables
├── .gitignore           # keeps secrets and session files out of git
└── credentials.json     # (you provide this — not committed)
```
