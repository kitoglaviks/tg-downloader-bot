# Telegram Downloader Bot

Send a public YouTube, TikTok, or Instagram link in a private chat. Choose MP4 (up to 1080p) or MP3 (128, 192, or 320 kbps). The bot sends YouTube playlists one file at a time and TikTok photos separately from audio.

MP4 and MP3 captions include up to 100 chapters from the source metadata or timestamped descriptions. Longer lists continue in replies. Chapter titles keep their original language.

The bot uses Russian for Russian Telegram clients and English for other languages. If Telegram sends no language tag, it uses Russian. Use `/language` to save a preference or switch back to automatic selection.

Five downloads per day are free. Check your balance with `/limits` or try `/luck` for a bonus. When sales are enabled, `/buy` adds one download for one Telegram Star. Admins manage sales and promotions in `/admin`.

## YouTube search

| Search | Private chat | Any chat |
| --- | --- | --- |
| Videos | `Big Buck Bunny` or `/search Big Buck Bunny` | `@YourBot Big Buck Bunny` |
| Songs | `/music Mozart Lacrimosa` | `@YourBot music Mozart Lacrimosa` |

Selecting either type of inline result sends playable audio to the current chat. Use the private button above the list for MP4 or manual quality selection. Only a successful delivery counts against the sender's balance.

1. Enable `/setinline` in [BotFather](https://t.me/BotFather) and set a prompt such as `Search YouTube for audio`.
2. Set `/setinlinefeedback` to **100%** for automatic delivery. If feedback is missing, the sender can tap the button on the loading message.
3. By default, each user should start the bot privately once. To support first-time users, set `INLINE_CACHE_CHAT_ID` to a dedicated private channel ID such as `-1001234567890`. Use a channel without a discussion group and give the bot permission to post and delete messages.

On first use the bot prepares only the selected track. It preserves compatible AAC and MP3 streams when they fit, otherwise it encodes MP3 at the highest fitting preset (320, 192 or 128 kbps). Telegram requires an existing file ID to replace the loading message with a player. The bot silently uploads to the configured channel or the sender's private chat, then attempts to delete that temporary message. SQLite caches up to 2,000 Telegram file IDs for seven days. No external file server or YouTube API key is required.

## Kubernetes

Build and push the image using the root [Dockerfile](Dockerfile). Update `image` in [bot-k8s.yml](bot-k8s.yml). Set the PVC's `mountPath` to `/data` so SQLite can create the file `/data/bot.sqlite3`. Check the existing database location and volume permissions before upgrading.

Create these Secrets in the Deployment's namespace.

| Secret | Contents |
| --- | --- |
| `bot-token` | `BOT_TOKEN` from [BotFather](https://t.me/BotFather) |
| `admin-ids` | `ADMIN_IDS` as comma-separated Telegram user IDs |
| `registry-secret` | Image pull credentials for the registry |

```sh
kubectl apply -f bot-k8s.yml
kubectl rollout status deployment/videobot
```

Run one polling instance per token. Consider [`Recreate`](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/#recreate-deployment) for upgrades to avoid overlapping pods.

## Docker Compose

Copy [videobot/.env.example](videobot/.env.example) to `.env` in the repository root. Set `BOT_TOKEN` and optionally `ADMIN_IDS`. Keep `.env` out of Git.

```sh
docker compose up -d --build
```
