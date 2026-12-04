# tidal-guard

Brings back TIDAL tracks and albums that disappear when an artist takes a release down and re-publishes it. For example, KATSEYE pulled *Wild* and re-uploaded it with "Unloveu" added, and every track from it fell out of people's favorites.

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
- It only protects what was in a snapshot, so things lost before the first run (like *Wild*) must be re-added by hand once.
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

## TIDAL's official API (optional, notify only)

`backend = "official"` reads the library through TIDAL's developer API instead of the unofficial `tidalapi` library. It needs a free app registration at developer.tidal.com, and it only supports `mode = "notify"`. See [docs/official-api.md](docs/official-api.md) for what it can do, the copy-paste login, and a 10-minute test of whether TIDAL lets the app sign in.
