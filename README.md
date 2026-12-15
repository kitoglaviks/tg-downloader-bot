# Telegram Downloader Bot

Send a public YouTube, TikTok, or Instagram link in a private chat. Choose MP4 (up to 1080p) or MP3 (128, 192, or 320 kbps). The bot sends YouTube playlists one file at a time and TikTok photos separately from audio.

MP4 and MP3 captions include up to 100 chapters from the source metadata or timestamped descriptions. Longer lists continue in replies. Chapter titles keep their original language.

The bot uses Russian for Russian Telegram clients and English for other languages. If Telegram sends no language tag, it uses Russian. Use `/language` to save a preference or switch back to automatic selection.

Five downloads per day are free. Check your balance with `/limits` or try `/luck` for a bonus. When sales are enabled, `/buy` adds one download for one Telegram Star. Admins manage sales and promotions in `/admin`.

## Kubernetes

Build and push the image using the root [Dockerfile](Dockerfile). Update `image` in [bot-k8s.yml](bot-k8s.yml). The manifest requests an 8 GiB `local-path` volume for SQLite at `/data/bot.sqlite3`.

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
