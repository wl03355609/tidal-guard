# tidal-guard

Brings back TIDAL tracks and albums that disappear when an artist takes a release down and re-publishes it. For example, an artist pulls an album and re-uploads it with a bonus track added; TIDAL gives every track a new ID, and the old ones quietly drop out of your favorites and playlists.

## How it works

1. Every 6 h it takes a **snapshot** of favorite tracks, favorite albums and your own playlists. The snapshot includes each track's **ISRC**, the industry code for a recording, which stays the same across re-releases.
2. It compares the new snapshot with the previous one. When an entry is missing, it checks whether TIDAL **took the track down**.
   - Track still on TIDAL → you unliked it yourself, so it's left alone.
   - Track gone or greyed out → it looks for the replacement.
3. **Finding the replacement**: same ISRC first. It prefers the re-released album over a single that happens to share the ISRC. If there's no ISRC, it falls back to a strict title + artist + length (±3 s) search. Albums are matched in the artist's discography, ignoring "(Deluxe)"-type tags.
4. **What happens next depends on `mode`**:

| mode | what happens |
|---|---|
| `ask` | Posts the list in a Discord channel. ✅ re-adds everything in that message, ❌ skips it, and it expires after 7 days. |
| `auto` | Re-adds immediately and posts what it did. |
| `notify` | Posts what was replaced, with a link to each new version. Changes nothing. |

In every mode, each item links to the new track or album on TIDAL; on a phone the link opens the TIDAL app. Items with no replacement yet get a TIDAL search link instead.

Playlist tracks go back **at the same position**. If no replacement exists yet (the re-upload can lag a few days), it keeps checking for 30 days and tells you once.

**Limits**
- It only protects what was in a snapshot, so tracks lost before the first run must be re-added by hand once.
- Re-added favorites show today's "date added".
- It uses `tidalapi`, an unofficial library. If TIDAL changes its API, run `pip install -U tidalapi` in the venv.

## Setup on a Linux server

### 1. Discord

**Bot** (needed for `ask`; also works for the other two modes):
1. Go to https://discord.com/developers/applications → **New Application** → **Bot** → **Reset Token** and copy it.
   - No privileged intents are needed.
2. Go to **OAuth2 → URL Generator**: scope `bot`, permissions **View Channel, Send Messages, Embed Links, Add Reactions, Read Message History**. Open the URL and add the bot to the server.
3. In Discord, turn on Settings → Advanced → **Developer Mode**. Then right-click the channel → *Copy Channel ID*, and right-click the TIDAL account owner → *Copy User ID*.

**Webhook only** (`auto`/`notify`, no approvals): Channel settings → Integrations → Webhooks → New Webhook → Copy URL.

### 2. Install

```bash
scp -r tidal-guard ubuntu@<your-server>:~/
```

```bash
ssh ubuntu@<your-server> 'cd ~/tidal-guard && sudo bash install.sh'
```

Then on the server:

```bash
sudo nano /etc/tidal-guard/config.toml   # mode, channel_id, approver_user_ids, mention_user_id
sudo nano /etc/tidal-guard/secrets.env   # DISCORD_BOT_TOKEN (or DISCORD_WEBHOOK_URL)
sudo /opt/tidal-guard/run test-discord
sudo /opt/tidal-guard/run login          # prints a login link: the TIDAL account owner opens it and approves
sudo /opt/tidal-guard/run scan           # first snapshot (baseline, changes nothing)
sudo systemctl enable --now tidal-guard.timer
```

Day to day:

```bash
sudo /opt/tidal-guard/run status
journalctl -u tidal-guard -n 50
```

If TIDAL ever logs it out, the bot posts **"TIDAL login expired"**. Fix it by running `login` again.

The TIDAL login is stored in `/var/lib/tidal-guard/` (`tidal-session.json` for tidalapi, `tidal-official-token.json` for the official API; mode 600, readable only by the `tidalguard` user). Nobody types a TIDAL password anywhere.

## Run with Docker

Instead of the systemd setup above, you can run the prebuilt image (`linux/amd64` and `linux/arm64`) from GitHub's container registry. Do the Discord step first.

1. In an empty folder, download the compose file and the example config:

   ```bash
   curl -LO https://raw.githubusercontent.com/wl03355609/tidal-guard/main/docker-compose.yml
   curl -L -o config.toml https://raw.githubusercontent.com/wl03355609/tidal-guard/main/config.example.toml
   ```

2. Edit `config.toml`: set `mode`, `backend` and the `[tidal]` / `[discord]` values. Leave `state_dir` alone; in Docker it is always `/data`.
3. Create `.env` next to it with your secrets (it is read by compose, never baked into the image):

   ```
   DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
   DISCORD_BOT_TOKEN=
   TIDAL_CLIENT_SECRET=
   ```

4. Test Discord, log in once, take the first snapshot, then start it:

   ```bash
   docker compose run --rm tidal-guard test-discord
   docker compose run --rm tidal-guard login
   docker compose run --rm tidal-guard scan
   docker compose up -d
   ```

   - `backend = "tidalapi"`: `login` prints a `link.tidal.com` code to approve.
   - `backend = "official"`: `login` prints a link; sign in, then paste the address your browser lands on (`https://localhost/...?code=...`) back into the terminal.

The container checks Discord every 10 minutes (`TIDAL_GUARD_INTERVAL`, in seconds) and scans the library every `scan_every_hours`. The TIDAL login and snapshot live in the `tidal-guard-data` volume, so `docker compose pull && docker compose up -d` upgrades without logging in again. Check on it with `docker compose logs -f` or `docker compose run --rm tidal-guard status`.

To build the image yourself instead, uncomment `build: .` in `docker-compose.yml` and run `docker compose build`.

## TIDAL's official API (optional, notify only)

`backend = "official"` reads the library through TIDAL's developer API instead of the unofficial `tidalapi` library. It needs a free app registration at developer.tidal.com, and it only supports `mode = "notify"`. See [docs/official-api.md](docs/official-api.md) for what it can do, the copy-paste login, and a 10-minute test of whether TIDAL lets the app sign in.
