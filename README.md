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

## YouTube verification

The bot starts anonymously. If YouTube asks the server to confirm it is human, the bot waits five seconds and retries the same video once. A repeated check or HTTP 429 pauses the playlist. Tap **Resume** later or use the link in the message to continue from that item. Only successful deliveries count against the daily allowance.

If verification persists on your server, you can optionally set `YOUTUBE_COOKIES_FILE` to a Netscape cookie file readable by the bot. Only the challenged YouTube video and its download use this session. The bot requires public video metadata on that path. Playlist listings, searches, TikTok and Instagram stay anonymous.

Treat cookies as credentials. Follow [yt-dlp's YouTube guidance](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies) and review the account suspension risk. Keep the file outside the repository and image. Never send it to the bot or paste it into logs. The bot uses temporary copies so the original can be mounted read-only. Sessions can expire, and YouTube may still reject a request.

### Optional session with Docker Compose

Make sure UID 10001 can read the file on the host. Use both Compose files for subsequent deployments with this option.

```sh
export YOUTUBE_COOKIES_SOURCE=/absolute/path/to/youtube-cookies.txt
docker compose -f compose.yaml -f deploy/compose.youtube.yaml up -d --build
```

### Optional session with Kubernetes

After deploying the updated image, run these commands in the bot's namespace. The patch targets the existing container named `videbot`. Reapply the patch when recreating the Deployment.

```sh
kubectl create secret generic videobot-youtube --from-file=cookies.txt=/absolute/path/to/youtube-cookies.txt
kubectl patch deployment videobot --type=strategic --patch-file deploy/youtube-session.patch.yaml
kubectl rollout status deployment/videobot
```

## Kubernetes

Build and push the image using the root [Dockerfile](Dockerfile). Update `image` in [bot-k8s.yml](k8s/bot-k8s.yml). Set the PVC's `mountPath` to `/data` so SQLite can create the file `/data/bot.sqlite3`. Check the existing database location and volume permissions before upgrading.

Create these Secrets in the Deployment's namespace.

| Secret | Contents |
| --- | --- |
| `bot-token` | `BOT_TOKEN` from [BotFather](https://t.me/BotFather) |
| `admin-ids` | `ADMIN_IDS` as comma-separated Telegram user IDs |
| `registry-secret` | Image pull credentials for the registry |

```sh
kubectl apply -f k8s/bot-k8s.yml
kubectl rollout status deployment/videobot
```

Run one polling instance per token. Consider [`Recreate`](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/#recreate-deployment) for upgrades to avoid overlapping pods.

## Docker Compose

Create `.env` in the repository root. Set `BOT_TOKEN` and optionally `ADMIN_IDS`. Keep `.env` out of Git.

```sh
docker compose up -d --build
```
