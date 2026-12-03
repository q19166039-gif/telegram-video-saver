# Telegram Video Saver

Forward a video to a Telegram bot, and it downloads the file, copies it into your SMB media library folder, and triggers a Jellyfin library scan — with live progress shown right in the chat.

> Built for self-hosted media libraries (Jellyfin / Emby). A local `telegram-bot-api` server lifts the official 20 MB bot download limit up to 2 GB.

## Why

- You spot a video in Telegram on your phone and want it in your home library, not stuck on the phone.
- The official Bot API caps `getFile` downloads at 20 MB, which is useless for real videos.
- You want to see the download actually progressing — percentage, speed, ETA — instead of guessing.

## How it works

```
Telegram client
   │  forward video
   ▼
your bot (this script, long-polling getUpdates)
   │  getFile
   ▼
local telegram-bot-api server (Docker, --local mode)
   │  pulls the file from a Telegram DC: temp/ first, then videos/
   ▼
this script polls container bytes → live progress
   │  on completion, streams it out with docker exec cat
   ▼
smbclient writes into the SMB share (media library folder)
   │
   ▼
Jellyfin API triggers a library scan
```

Design note: **downloads never go through the HTTP `/file` endpoint**. In `--local` mode `getFile` blocks until the file is actually on disk; hitting `/file` before that returns 404 or blocks for a long time. That is the single most common trap in this setup — see FAQ.

## Features

- Live progress with percentage, speed and ETA, refreshing a single message every 2.5 s
- Serial job queue, `/status` to inspect, `/cancel` to abort
- Filename sanitising (illegal characters, length) to keep SMB/Jellyfin happy
- Update offset persisted in `state.json`, so a restart does not reprocess old messages
- Accepts `video`, `animation`, and `document` with a video mime type
- 2 GB per-file limit (imposed by the local Bot API)

## Requirements

- Linux host (tested on Kali / Debian)
- Docker
- Python 3.8+ (standard library only, no third-party packages)
- `smbclient`
- A writable SMB share for the media directory
- Jellyfin (optional, for automatic scanning)

## Deployment

### 1. Get api_id / api_hash

Open <https://my.telegram.org> → API development tools, create an app, note `api_id` and `api_hash`.

### 2. Create a bot

Talk to [@BotFather](https://t.me/BotFather), send `/newbot`, keep the `BOT_TOKEN`.

### 3. Start the local Bot API server

```bash
mkdir -p ~/tgbotapi-data

docker run -d --name tgbotapi --restart unless-stopped \
  -e TELEGRAM_API_ID=<your api_id> \
  -e TELEGRAM_API_HASH=<your api_hash> \
  -e TELEGRAM_LOCAL=1 \
  -v ~/tgbotapi-data:/var/lib/telegram-bot-api \
  -p 127.0.0.1:8081:8081 \
  aiogram/telegram-bot-api:latest
```

Verify:

```bash
curl --noproxy '*' "http://127.0.0.1:8081/bot<YOUR_BOT_TOKEN>/getMe"
```

You should get `"ok":true`.

Two important points:

- **Mount the data directory onto the host.** Otherwise the files exist only inside the container and the script cannot reach them. Once mounted, the script reads them via `docker exec`, which sidesteps the 750/600 permissions the container user creates.
- Bind the port to `127.0.0.1` only.

### 4. Configure

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env`; at minimum set `BOT_TOKEN`, `SMB_HOST`, `SMB_AUTH`, `JF_PASS`.

### 5. Prepare the SMB share and library

Add a share on your file server (Samba example):

```ini
[telegram]
   path = /media/downloads/telegram
   valid users = media
   force user = media
   force group = media
   writable = yes
```

Create a Jellyfin library pointing at that host path. After each download the script calls `Library/Refresh`.

### 6. Run

```bash
python3 bot.py
```

For long-running use, a systemd unit:

```ini
[Unit]
Description=Telegram Video Saver
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/telegram-video-saver
ExecStart=/usr/bin/python3 -u bot.py
Restart=always
RestartSec=5
User=<your user>

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now telegram-video-saver
```

### 7. Usage

- **Forward** a video to the bot (private chat or a group it has been added to; it replies to the originating `chat_id`)
- `/status` shows progress, `/cancel` aborts the current job
- On success the bot replies "✅ saved" with elapsed time and the scan result

## Configuration

| Variable | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | yes | token from BotFather |
| `API_BASE` | no | local Bot API base, default `http://127.0.0.1:8081` |
| `CONTAINER` | no | container name, default `tgbotapi` |
| `DATA_DIR` | no | data dir inside the container, default `/var/lib/telegram-bot-api/<TOKEN>` |
| `TMP_DIR` | no | local staging dir, default `/tmp/telegram-dl` |
| `SMB_HOST` | yes | e.g. `//host/share` |
| `SMB_AUTH` | yes | e.g. `user%password` |
| `JF_URL` | no | Jellyfin base URL |
| `JF_USER` / `JF_PASS` | no | Jellyfin credentials; scanning is skipped if unset |

## FAQ

**`HTTP Error 404` or `timed out` on download**

Do not download from `http://127.0.0.1:8081/file/bot<TOKEN>/<file_path>`. In `--local` mode `getFile` itself blocks until the file is on disk; requesting `/file` earlier gives 404, and a long streaming read stalls and times out. Correct approach: run `getFile` in a background thread with a long timeout (30 min here), poll container bytes on the main thread for progress, then read the file out with `docker exec cat`.

**Progress stays at 0**

The container is Alpine/BusyBox and its `find` has no `-printf`. Use `find ... -exec stat -c %s {} +` to sum file sizes.

**`Permission denied` reading container files**

The image runs as user `telegram-bot-api` (uid 101); the data dir is 750 and files 600, so your host user cannot enter. Read through `docker exec` as container root instead.

**Videos over 2 GB**

That is the local Bot API ceiling. Larger files require a user account (MTProto, 4 GB) and are out of scope here.

**Downloads are slow**

Throughput depends on your link to the Telegram DC. This project guarantees "it downloads and you can see it", not speed.

## Security

- `.env` holds the bot token, api_hash, SMB and Jellyfin passwords, and is excluded by `.gitignore` — **never commit it**
- If a token leaks, revoke it with BotFather `/revoke`
- The Bot API server listens on loopback only

## License

MIT
