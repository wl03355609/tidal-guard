#!/usr/bin/env python3
"""tidal-guard: put back TIDAL tracks/albums that vanish when a release is re-published.

When a label takes an album down and re-uploads it (e.g. to add a bonus track),
TIDAL gives every track a new ID and the old favorites/playlist entries disappear.
This tool snapshots the library, spots entries that were taken down, finds the
re-released version (by ISRC first, then by title/artist), and re-adds it.

Modes (config `mode`):
  auto    re-add right away, then post what was done to Discord
  ask     post the proposals to Discord; apply only after a ✅ reaction (❌ = skip)
  notify  only report, never change the library

Commands:
  login         one-time TIDAL device login (open the printed link on any device)
  run           what the timer calls: poll Discord approvals, scan if due
  loop          run forever, every TIDAL_GUARD_INTERVAL seconds (default 600); for Docker
  scan          force a scan now
  status        show snapshot / pending / unresolved counts
  test-discord  send a test message
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("tidal-guard")

DEFAULT_CONFIG = {
    "mode": "ask",
    "state_dir": "/var/lib/tidal-guard",
    "scan_every_hours": 6,
    "watch_favorite_tracks": True,
    "watch_favorite_albums": True,
    "watch_playlists": "own",  # "own", "none", or a list of playlist UUIDs
    "ask_expire_days": 7,
    "give_up_after_days": 30,
    # "tidalapi" = unofficial library (all modes); "official" = TIDAL developer API (notify only)
    "backend": "tidalapi",
    "tidal": {
        "client_id": "",        # from developer.tidal.com dashboard
        "redirect_uri": "",     # must match the dashboard byte for byte
        "country_code": "",     # optional; default = the account's country
    },
    "discord": {
        "channel_id": "",
        "approver_user_ids": [],  # empty = anyone who isn't the bot
        "mention_user_id": "",  # optional: ping this user on new proposals
    },
}

YES, NO = "✅", "❌"
UNSURE = object()  # a lookup failed; don't decide either way
EDITION_WORDS = (
    "deluxe", "edition", "version", "remaster", "remastered", "expanded",
    "bonus", "anniversary", "special", "complete", "extended", "reissue",
)


# ---------------------------------------------------------------- matching ---

def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").casefold()
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip()


def norm_title(s: str) -> str:
    """Title for exact comparison: case/width/quote-insensitive, punctuation-light."""
    return re.sub(r"[^\w\s()\[\]'-]", "", _fold(s)).strip()


def norm_base(s: str) -> str:
    """Album/release title with edition tags removed: 'Horizon (Deluxe Edition)' -> 'horizon'."""
    s = _fold(s)
    words = "|".join(EDITION_WORDS)
    s = re.sub(rf"[\(\[][^\)\]]*\b({words})\b[^\)\]]*[\)\]]", "", s)
    s = re.sub(rf"\s+-\s+.*\b({words})\b.*$", "", s)
    return re.sub(r"[^\w]+", " ", s).strip()


def full_title(t: dict) -> str:
    v = t.get("version")
    return f"{t['title']} ({v})" if v and v.casefold() not in t["title"].casefold() else t["title"]


def tidal_url(kind: str, id) -> str:
    """Web link that opens the TIDAL app on Android/iOS (falls back to the web player)."""
    return f"https://tidal.com/browse/{kind}/{id}"


def search_url(query: str) -> str:
    return "https://listen.tidal.com/search?q=" + urllib.parse.quote(query)


def md_link(text: str, url: str) -> str:
    text = (text or "?").replace("[", "(").replace("]", ")").replace("*", "")
    return f"[{text}]({url})"


def same_artist(a: dict, b: dict) -> bool:
    if a.get("artist_ids") and b.get("artist_ids") and set(a["artist_ids"]) & set(b["artist_ids"]):
        return True
    return bool({_fold(x) for x in a.get("artists", [])} & {_fold(x) for x in b.get("artists", [])})


def pick_track_replacement(old: dict, candidates: list[dict], by_isrc: bool) -> dict | None:
    """Choose the best available track for `old` among `candidates`."""
    good = []
    for c in candidates:
        if not c.get("available") or c["id"] == old["id"]:
            continue
        if not by_isrc:
            # title/artist search: be strict, a wrong song is worse than no song
            if norm_title(full_title(c)) != norm_title(full_title(old)):
                continue
            if not same_artist(c, old):
                continue
            if old.get("duration") and c.get("duration") and abs(c["duration"] - old["duration"]) > 3:
                continue
        score = 0
        if norm_base(c.get("album", "")) == norm_base(old.get("album", "")):
            score += 4  # same record re-released
        if c.get("explicit") == old.get("explicit"):
            score += 2
        if same_artist(c, old):
            score += 1
        good.append((score, c.get("album_tracks") or 0, c["id"], c))
    if not good:
        return None
    good.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return good[0][3]


def pick_album_replacement(old: dict, candidates: list[dict]) -> dict | None:
    good = [
        c for c in candidates
        if c.get("available") and c["id"] != old["id"]
        and norm_base(c["title"]) == norm_base(old["title"])
    ]
    if not good:
        return None
    good.sort(key=lambda c: (c.get("num_tracks") or 0, c.get("release_date") or "", c["id"]), reverse=True)
    return good[0]


# ------------------------------------------------------------ TIDAL adapter ---

class Tidal:
    """Thin wrapper turning tidalapi objects into plain dicts (easy to fake in tests)."""

    def __init__(self, session_file: Path):
        import tidalapi  # imported lazily so tests don't need it

        self._tidalapi = tidalapi
        self.session_file = session_file
        self.s = tidalapi.Session()

    # -- auth
    def login_interactive(self) -> None:
        self.s.login_oauth_simple(fn_print=lambda m: print(m, flush=True))
        if not self.s.check_login():
            raise SystemExit("TIDAL login failed")
        self.save()

    def load(self) -> bool:
        if not self.session_file.exists():
            return False
        self.s.load_session_from_file(self.session_file)
        return self.s.check_login()

    def save(self) -> None:
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.session_file.with_suffix(".tmp")
        self.s.save_session_to_file(tmp)
        os.chmod(tmp, 0o600)
        tmp.replace(self.session_file)

    # -- conversions
    @staticmethod
    def _track(t) -> dict:
        album = getattr(t, "album", None)
        artists = getattr(t, "artists", None) or []
        return {
            "id": int(t.id),
            "title": t.title or "",
            "version": getattr(t, "version", None),
            "artists": [a.name for a in artists if getattr(a, "name", None)],
            "artist_ids": [int(a.id) for a in artists if getattr(a, "id", None)],
            "album": getattr(album, "name", "") or "",
            "album_id": int(album.id) if album is not None and album.id else None,
            "album_tracks": getattr(album, "num_tracks", None),
            "isrc": getattr(t, "isrc", None),
            "duration": getattr(t, "duration", None),
            "explicit": getattr(t, "explicit", None),
            "available": bool(getattr(t, "available", False)),
        }

    @staticmethod
    def _album(a) -> dict:
        artists = getattr(a, "artists", None) or []
        rd = getattr(a, "release_date", None)
        return {
            "id": int(a.id),
            "title": a.name or "",
            "artists": [x.name for x in artists if getattr(x, "name", None)],
            "artist_ids": [int(x.id) for x in artists if getattr(x, "id", None)],
            "num_tracks": getattr(a, "num_tracks", None),
            "release_date": rd.isoformat() if rd else None,
            "available": bool(getattr(a, "available", False)),
        }

    @staticmethod
    def _pages(fetch, total: int, page: int = 100):
        """Read every page up to `total`.

        TIDAL often returns fewer items than `limit` even mid-list (it hides
        taken-down tracks), so a short page does NOT mean the end. Pages can
        also shift while reading, so duplicates are dropped by id.
        """
        out, seen, offset = [], set(), 0
        while offset < total:
            for item in fetch(limit=page, offset=offset):
                if item.id not in seen:
                    seen.add(item.id)
                    out.append(item)
            offset += page
        return out

    # -- reads
    def favorite_tracks(self) -> list[dict]:
        fav = self.s.user.favorites
        return [self._track(t) for t in self._pages(fav.tracks, fav.get_tracks_count())]

    def favorite_albums(self) -> list[dict]:
        fav = self.s.user.favorites
        return [self._album(a) for a in self._pages(fav.albums, fav.get_albums_count())]

    def own_playlists(self) -> list[dict]:
        uid = self.s.user.id
        out = []
        for p in self.s.user.playlists():
            creator = getattr(p, "creator", None)
            if creator is not None and getattr(creator, "id", uid) not in (uid, None, 0):
                continue
            out.append({"id": p.id, "name": p.name})
        return out

    def playlist(self, pid: str) -> dict:
        p = self.s.playlist(pid)
        return {"id": p.id, "name": p.name}

    def playlist_tracks(self, pid: str) -> list[dict]:
        p = self.s.playlist(pid)
        return [self._track(t) for t in self._pages(p.tracks, p.num_tracks or 0)]

    def track_gone(self, tid: int) -> bool:
        """True if the track was taken down (not found or no longer streamable)."""
        try:
            return not self.s.track(tid).available
        except self._tidalapi.exceptions.ObjectNotFound:
            return True

    def album_gone(self, aid: int) -> bool:
        try:
            return not self.s.album(aid).available
        except self._tidalapi.exceptions.ObjectNotFound:
            return True

    def tracks_by_isrc(self, isrc: str) -> list[dict]:
        try:
            return [self._track(t) for t in self.s.get_tracks_by_isrc(isrc)]
        except self._tidalapi.exceptions.ObjectNotFound:
            return []

    def search_tracks(self, query: str) -> list[dict]:
        res = self.s.search(query, models=[self._tidalapi.media.Track], limit=25)
        return [self._track(t) for t in res.get("tracks", [])]

    def artist_albums(self, artist_id: int) -> list[dict]:
        a = self.s.artist(artist_id)
        out = []
        for fn in (a.get_albums, getattr(a, "get_ep_singles", None)):
            if fn is None:
                continue
            try:
                out.extend(self._album(x) for x in fn())
            except Exception as e:  # noqa: BLE001 - one missing list shouldn't stop us
                log.debug("artist %s list failed: %s", artist_id, e)
        return out

    def search_albums(self, query: str) -> list[dict]:
        res = self.s.search(query, models=[self._tidalapi.album.Album], limit=25)
        return [self._album(a) for a in res.get("albums", [])]

    # -- writes
    def fav_add_track(self, tid: int) -> bool:
        return self.s.user.favorites.add_track(str(tid))

    def fav_remove_track(self, tid: int) -> bool:
        return self.s.user.favorites.remove_track(str(tid))

    def fav_add_album(self, aid: int) -> bool:
        return self.s.user.favorites.add_album(str(aid))

    def fav_remove_album(self, aid: int) -> bool:
        return self.s.user.favorites.remove_album(str(aid))

    def playlist_replace(self, pid: str, old_id: int, new_id: int, index: int | None) -> bool:
        p = self.s.playlist(pid)
        p.tracks(limit=1)  # loads the etag the write needs
        added = p.add([str(new_id)], position=index if index is not None else -1)
        if not added:
            return False
        try:
            current = {int(t.id) for t in self._pages(p.tracks, p.num_tracks or 0)}
            if old_id in current:
                p.remove_by_id(str(old_id))
        except Exception as e:  # noqa: BLE001 - leaving a dead entry is harmless
            log.warning("could not remove dead entry %s from %s: %s", old_id, pid, e)
        return True


# ----------------------------------------------------------------- Discord ---

class Discord:
    API = "https://discord.com/api/v10"
    UA = "DiscordBot (https://github.com/wl03355609/tidal-guard, 1.0)"

    def __init__(self, bot_token: str = "", webhook_url: str = "", channel_id: str = ""):
        self.bot_token = bot_token
        self.webhook_url = webhook_url
        self.channel_id = str(channel_id or "")
        self._me = None

    @property
    def can_send(self) -> bool:
        return bool(self.webhook_url or (self.bot_token and self.channel_id))

    @property
    def can_ask(self) -> bool:
        return bool(self.bot_token and self.channel_id)

    def _req(self, method: str, url: str, body=None, bot=True, _retry=3):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"User-Agent": self.UA}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if bot:
            headers["Authorization"] = f"Bot {self.bot_token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 429 and _retry:
                wait = float(json.loads(e.read() or b"{}").get("retry_after", 2))
                time.sleep(min(wait, 30) + 0.2)
                return self._req(method, url, body, bot, _retry - 1)
            raise RuntimeError(f"Discord {method} {url.split('?')[0].rsplit('/', 2)[-2:]} -> {e.code} {e.read()[:200]!r}") from None

    def me(self) -> str:
        if self._me is None:
            self._me = self._req("GET", f"{self.API}/users/@me")["id"]
        return self._me

    def send(self, content: str = "", embed: dict | None = None) -> str | None:
        body = {"content": content[:2000], "allowed_mentions": {"parse": ["users"]}}
        if embed:
            body["embeds"] = [embed]
        if self.bot_token and self.channel_id:
            return self._req("POST", f"{self.API}/channels/{self.channel_id}/messages", body)["id"]
        if self.webhook_url:
            sep = "&" if "?" in self.webhook_url else "?"
            msg = self._req("POST", f"{self.webhook_url}{sep}wait=true", body, bot=False)
            return msg and msg.get("id")
        log.info("Discord not configured; message was:\n%s\n%s", content, (embed or {}).get("description", ""))
        return None

    def react(self, message_id: str, emoji: str) -> None:
        e = urllib.parse.quote(emoji)
        self._req("PUT", f"{self.API}/channels/{self.channel_id}/messages/{message_id}/reactions/{e}/@me")
        time.sleep(0.3)

    def reactors(self, message_id: str, emoji: str) -> set[str] | None:
        """User ids who reacted with `emoji`; None if the message no longer exists."""
        e = urllib.parse.quote(emoji)
        try:
            users = self._req("GET", f"{self.API}/channels/{self.channel_id}/messages/{message_id}/reactions/{e}?limit=100")
        except RuntimeError as err:
            if "-> 404" in str(err):
                return None
            raise
        return {u["id"] for u in users or [] if not u.get("bot")}


# ------------------------------------------------------------------- state ---

class State:
    def __init__(self, d: Path):
        self.dir = d
        d.mkdir(parents=True, exist_ok=True)
        self.path = d / "state.json"
        self.data = {"snapshot": None, "last_scan": 0, "pending": {}, "unresolved": {}, "done": {}}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text()))

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1))
        tmp.replace(self.path)

    def busy_keys(self) -> set[str]:
        keys = {it["key"] for msg in self.data["pending"].values() for it in msg["items"]}
        return keys | set(self.data["done"])


def item_key(kind: str, container: str, old_id) -> str:
    return f"{kind}:{container}:{old_id}"


# ------------------------------------------------------------------ engine ---

class Guard:
    def __init__(self, cfg: dict, tidal, discord: Discord, state: State, now=time.time):
        self.cfg, self.t, self.d, self.st, self.now = cfg, tidal, discord, state, now
        self._recheck: list = []

    # --- snapshot
    def take_snapshot(self) -> dict:
        snap = {"taken_at": int(self.now()), "fav_tracks": [], "fav_albums": [], "playlists": {}}
        if self.cfg["watch_favorite_tracks"]:
            snap["fav_tracks"] = self.t.favorite_tracks()
        if self.cfg["watch_favorite_albums"]:
            snap["fav_albums"] = self.t.favorite_albums()
        wp = self.cfg["watch_playlists"]
        pls = [] if wp == "none" else self.t.own_playlists() if wp == "own" else [self.t.playlist(p) for p in wp]
        for p in pls:
            snap["playlists"][p["id"]] = {"name": p["name"], "tracks": self.t.playlist_tracks(p["id"])}
        return snap

    # --- detection
    def _listed_dead(self, rec: dict) -> bool:
        """Is an entry that is still listed actually dead?

        tidalapi's per-track "can stream" flag matches the app. The official API's
        availability data does not always: a track can be reported as not
        streamable in the user's country yet still play in the app. For that
        backend, only an entry TIDAL no longer describes at all counts as dead.
        """
        if rec["available"]:
            return False
        if getattr(self.t, "availability_reliable", True):
            return True
        return not rec.get("title")

    def _lost_tracks(self, prev: list[dict], cur: list[dict]) -> list[tuple[dict, int | None, bool]]:
        """Return (old_track, old_index, still_listed) for entries that were taken down."""
        cur_ids = {t["id"] for t in cur}
        out = []
        for i, t in enumerate(prev):
            if t["id"] in cur_ids:
                continue
            gone = self._try(f"availability of track {t['id']}", lambda: self.t.track_gone(t["id"]), UNSURE)
            if gone is UNSURE:  # couldn't tell: keep it in the snapshot and ask again next scan
                self._recheck.append((cur, i, t))
            elif gone:
                out.append((t, i, False))
            # not gone -> the user removed it on purpose; leave it alone
        for i, t in enumerate(cur):
            if self._listed_dead(t):
                prev_rec = next((p for p in prev if p["id"] == t["id"]), None)
                merged = {**t, **{k: v for k, v in (prev_rec or {}).items() if v and k != "available"}}
                out.append((merged, i, True))
        return out

    def detect(self, prev: dict, cur: dict) -> list[dict]:
        found = []
        if prev:
            cur_fav = {t["id"] for t in cur["fav_tracks"]}
            for old, _, listed in self._lost_tracks(prev["fav_tracks"], cur["fav_tracks"]):
                found.append({"kind": "fav_track", "container": "favorites", "container_name": "Favorite tracks",
                              "old": old, "index": None, "listed": listed, "_present": cur_fav})
            cur_alb = {a["id"] for a in cur["fav_albums"]}
            for a in prev["fav_albums"]:
                if a["id"] in cur_alb:
                    continue
                gone = self._try(f"availability of album {a['id']}", lambda: self.t.album_gone(a["id"]), UNSURE)
                if gone is UNSURE:
                    self._recheck.append((cur["fav_albums"], len(cur["fav_albums"]), a))
                elif gone:
                    found.append({"kind": "fav_album", "container": "favorites", "container_name": "Favorite albums",
                                  "old": a, "index": None, "listed": False, "_present": cur_alb})
            for a in cur["fav_albums"]:
                if self._listed_dead(a):
                    found.append({"kind": "fav_album", "container": "favorites", "container_name": "Favorite albums",
                                  "old": a, "index": None, "listed": True, "_present": cur_alb})
            for pid, pl in cur["playlists"].items():
                before = prev["playlists"].get(pid, {"tracks": []})["tracks"]
                present = {t["id"] for t in pl["tracks"]}
                for old, idx, listed in self._lost_tracks(before, pl["tracks"]):
                    found.append({"kind": "pl_track", "container": pid, "container_name": pl["name"],
                                  "old": old, "index": idx, "listed": listed, "_present": present})
        else:
            # first run: nothing to diff against, but dead entries still listed can be fixed
            for i, t in enumerate(cur["fav_tracks"]):
                if self._listed_dead(t):
                    found.append({"kind": "fav_track", "container": "favorites", "container_name": "Favorite tracks",
                                  "old": t, "index": None, "listed": True, "_present": set()})
            for pid, pl in cur["playlists"].items():
                for i, t in enumerate(pl["tracks"]):
                    if self._listed_dead(t):
                        found.append({"kind": "pl_track", "container": pid, "container_name": pl["name"],
                                      "old": t, "index": i, "listed": True, "_present": set()})
        return found

    # --- matching
    def _try(self, what: str, fn, default):
        """Run one TIDAL lookup; a failure is logged and treated as 'no result'."""
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - one bad item must never stop a scan
            log.warning("%s failed: %s", what, e)
            return default

    def find_replacement(self, item: dict) -> tuple[dict | None, str]:
        old = item["old"]
        # the official API can name TIDAL's own replacement for a taken-down item
        hook = getattr(self.t, "official_replacement", None)
        if hook:
            rep = self._try(f"replacement link for {old['id']}", lambda: hook(item["kind"], old["id"]), None)
            if rep and rep["id"] != old["id"]:
                return rep, "TIDAL's replacement link"
        if item["kind"] == "fav_album":
            cands = []
            for aid in old.get("artist_ids", [])[:1]:
                cands += self._try(f"albums of artist {aid}", lambda: self.t.artist_albums(aid), [])
            best = pick_album_replacement(old, cands)
            if not best and old.get("title"):
                q = f"{(old.get('artists') or [''])[0]} {norm_base(old['title'])}".strip()
                found = self._try(f"album search {q!r}", lambda: self.t.search_albums(q), [])
                best = pick_album_replacement(old, [c for c in found if same_artist(c, old)])
            return best, "artist discography"
        if old.get("isrc"):
            found = self._try(f"ISRC lookup {old['isrc']}", lambda: self.t.tracks_by_isrc(old["isrc"]), [])
            best = pick_track_replacement(old, found, by_isrc=True)
            if best:
                return best, "ISRC"
        if not old.get("title"):  # nothing to search for (TIDAL no longer describes it)
            return None, "title + artist"
        q = f"{(old.get('artists') or [''])[0]} {old['title']}".strip()
        found = self._try(f"track search {q!r}", lambda: self.t.search_tracks(q), [])
        return pick_track_replacement(old, found, by_isrc=False), "title + artist"

    # --- apply
    def apply(self, it: dict) -> bool:
        new_id, old_id = it["new"]["id"], it["old"]["id"]
        if it["kind"] == "fav_track":
            ok = self.t.fav_add_track(new_id)
            if ok and it.get("listed"):
                self.t.fav_remove_track(old_id)
        elif it["kind"] == "fav_album":
            ok = self.t.fav_add_album(new_id)
            if ok and it.get("listed"):
                self.t.fav_remove_album(old_id)
        else:
            ok = self.t.playlist_replace(it["container"], old_id, new_id, it.get("index"))
        if ok:
            self.st.data["done"][it["key"]] = {"new_id": new_id, "at": int(self.now())}
        return ok

    # --- messages
    @staticmethod
    def line(it: dict) -> str:
        o, n = it["old"], it["new"]
        who = ", ".join(o.get("artists", [])[:2]) or "?"
        if it["kind"] == "fav_album":
            link = md_link(n["title"], tidal_url("album", n["id"]))
            return f"💿 **{o['title']}** — {who}\n  → {link} ({n.get('num_tracks') or '?'} tracks)"
        where = "♥ Favorites" if it["kind"] == "fav_track" else f"📃 {it['container_name']}"
        link = md_link(full_title(n), tidal_url("track", n["id"]))
        album = f" on *{n['album']}*" if n.get("album") else ""
        if not o.get("title"):  # official API: a hidden favorite TIDAL no longer describes
            who = ", ".join(n.get("artists", [])[:2]) or "?"
        return (f"🎵 **{full_title(o) if o.get('title') else full_title(n)}** — {who}  ·  {where}\n"
                f"  → {link}{album} (matched by {it['how']})")

    def _send_items(self, title: str, items: list[dict], color: int, footer: str = "") -> None:
        for i in range(0, len(items), 10):
            part = f" ({i // 10 + 1}/{(len(items) + 9) // 10})" if len(items) > 10 else ""
            self.d.send(embed=self._embed(title + part, items[i:i + 10], color, footer))

    def _embed(self, title: str, items: list[dict], color: int, footer: str = "") -> dict:
        desc = "\n".join(self.line(i) for i in items)
        e = {"title": title, "description": desc[:4000], "color": color}
        if footer:
            e["footer"] = {"text": footer}
        return e

    # --- main steps
    def scan(self) -> dict:
        prev = self.st.data["snapshot"]
        cur = self.take_snapshot()
        busy = self.st.busy_keys()
        self._recheck = []
        proposals, unresolved_new = [], []
        for item in self.detect(prev, cur):
            key = item_key(item["kind"], item["container"], item["old"]["id"])
            if key in busy:
                continue
            new, how = self._try(f"matching {item['kind']} {item['old']['id']}",
                                 lambda: self.find_replacement(item), (None, ""))
            if new and new["id"] in item.pop("_present"):
                self.st.data["done"][key] = {"new_id": new["id"], "at": int(self.now()), "note": "already there"}
                self.st.data["unresolved"].pop(key, None)
                continue
            item.pop("_present", None)
            if new:
                proposals.append({**item, "key": key, "new": new, "how": how})
                self.st.data["unresolved"].pop(key, None)
            elif key not in self.st.data["unresolved"]:
                self.st.data["unresolved"][key] = {**item, "key": key, "since": int(self.now()), "notified": False}
                unresolved_new.append(key)

        # retry earlier unresolved ones (the re-release may show up days later)
        give_up = self.cfg["give_up_after_days"] * 86400
        for key, item in list(self.st.data["unresolved"].items()):
            if key in unresolved_new or key in busy:
                continue
            new, how = self._try(f"matching {item['kind']} {item['old']['id']}",
                                 lambda: self.find_replacement(item), (None, ""))
            if new:
                proposals.append({**{k: v for k, v in item.items() if k not in ("since", "notified")},
                                  "new": new, "how": how})
                del self.st.data["unresolved"][key]
            elif self.now() - item["since"] > give_up:
                del self.st.data["unresolved"][key]
                self.st.data["done"][key] = {"new_id": None, "at": int(self.now()), "note": "gave up"}

        for lst, i, rec in self._recheck:  # lookups that failed: re-ask on the next scan
            lst.insert(min(i, len(lst)), rec)
        self.st.data["snapshot"] = self._carry_forward(prev, cur)
        self.st.data["last_scan"] = int(self.now())
        self.handle(proposals)
        self.report_unresolved()
        self.st.save()
        return {"proposals": len(proposals), "unresolved": len(self.st.data["unresolved"])}

    @staticmethod
    def _carry_forward(prev, cur):
        # keep ISRC / metadata learned earlier for tracks that turned unavailable
        if not prev:
            return cur
        known = {t["id"]: t for t in prev["fav_tracks"]}
        for pl in prev["playlists"].values():
            known.update({t["id"]: t for t in pl["tracks"]})
        def fix(lst):
            return [({**t, **{k: v for k, v in known.get(t["id"], {}).items() if v and k != "available"}}
                     if not t["available"] else t) for t in lst]
        cur["fav_tracks"] = fix(cur["fav_tracks"])
        for pl in cur["playlists"].values():
            pl["tracks"] = fix(pl["tracks"])
        return cur

    def handle(self, proposals: list[dict]) -> None:
        if not proposals:
            return
        mode = self.cfg["mode"]
        if mode == "auto":
            ok, bad = [], []
            for it in proposals:
                try:
                    (ok if self.apply(it) else bad).append(it)
                except Exception as e:  # noqa: BLE001
                    log.error("apply failed for %s: %s", it["key"], e)
                    bad.append(it)
            if ok:
                self._send_items(f"Put back {len(ok)} item(s) TIDAL replaced", ok, 0x2ECC71)
            if bad:
                self._send_items(f"Couldn't re-add {len(bad)} item(s)", bad, 0xE74C3C,
                                 "Will try again on the next scan.")
                for it in bad:
                    self.st.data["unresolved"][it["key"]] = {**it, "since": int(self.now()), "notified": True}
        elif mode == "notify":
            self._send_items(f"{len(proposals)} item(s) were replaced on TIDAL", proposals, 0x3498DB,
                             "notify mode: nothing was changed. Tap a link to open the new version.")
            for it in proposals:
                self.st.data["done"][it["key"]] = {"new_id": it["new"]["id"], "at": int(self.now()), "note": "notified"}
        else:  # ask
            if not self.d.can_ask:
                raise SystemExit("mode = 'ask' needs DISCORD_BOT_TOKEN and discord.channel_id")
            ping = self.cfg["discord"].get("mention_user_id")
            for i in range(0, len(proposals), 10):
                batch = proposals[i:i + 10]
                mid = self.d.send(
                    content=f"<@{ping}>" if ping else "",
                    embed=self._embed(f"TIDAL replaced {len(batch)} item(s) — re-add?", batch, 0xF1C40F,
                                      f"React {YES} to re-add all, {NO} to skip. "
                                      f"Expires in {self.cfg['ask_expire_days']} days."))
                self.d.react(mid, YES)
                self.d.react(mid, NO)
                self.st.data["pending"][mid] = {"items": batch, "at": int(self.now())}

    def report_unresolved(self) -> None:
        fresh = [v for v in self.st.data["unresolved"].values() if not v.get("notified")]
        if not fresh:
            return
        groups = {
            True: (f"still in your library, but TIDAL marks it unplayable in your region — no playable version found yet",
                   []),
            False: ("disappeared, no replacement found yet", []),
        }
        for v in fresh:
            kind = "album" if v["kind"] == "fav_album" else "track"
            name = full_title(v["old"]) if kind == "track" else v["old"]["title"]
            listed = bool(v.get("listed"))
            if not name:  # TIDAL no longer gives any details, so there's nothing to search for
                groups[listed][1].append(f"• *A removed {kind} TIDAL no longer shows details for* "
                                         f"(id {v['old']['id']})  ·  {v['container_name']}")
                continue
            who = ", ".join(v["old"].get("artists", [])[:2])
            parts = [f"• **{name}** — {who}", v["container_name"]]
            if listed:
                parts.append(md_link("this version", tidal_url(kind, v["old"]["id"])))
            parts.append(md_link("search TIDAL", search_url(f"{who} {name}".strip())))
            groups[listed][1].append("  ·  ".join(parts))
        for listed in (True, False):
            what, lines = groups[listed]
            for i in range(0, len(lines), 15):
                self.d.send(embed={"title": f"{len(lines)} item(s) {what}",
                                   "description": "\n".join(lines[i:i + 15])[:4000], "color": 0x95A5A6,
                                   "footer": {"text": f"I'll keep checking for {self.cfg['give_up_after_days']} days."}})
        for v in fresh:
            v["notified"] = True

    def poll(self) -> int:
        """Check ✅/❌ on pending proposals. Returns number of items applied."""
        pend = self.st.data["pending"]
        if not pend or not self.d.can_ask:
            return 0
        approvers = {str(x) for x in self.cfg["discord"].get("approver_user_ids", [])}
        me = self.d.me()
        applied = 0
        for mid, msg in list(pend.items()):
            yes = self.d.reactors(mid, YES)
            if yes is None:  # message deleted = treat as skip
                del pend[mid]
                continue
            no = self.d.reactors(mid, NO) or set()
            yes, no = yes - {me}, no - {me}
            if approvers:
                yes, no = yes & approvers, no & approvers
            if yes:
                ok = [it for it in msg["items"] if self._safe_apply(it)]
                applied += len(ok)
                self.d.send(embed=self._embed(f"{YES} Re-added {len(ok)}/{len(msg['items'])}", ok or msg["items"], 0x2ECC71))
                del pend[mid]
            elif no:
                for it in msg["items"]:
                    self.st.data["done"][it["key"]] = {"new_id": None, "at": int(self.now()), "note": "skipped"}
                del pend[mid]
            elif self.now() - msg["at"] > self.cfg["ask_expire_days"] * 86400:
                for it in msg["items"]:
                    self.st.data["done"][it["key"]] = {"new_id": None, "at": int(self.now()), "note": "expired"}
                del pend[mid]
        self.st.save()
        return applied

    def _safe_apply(self, it) -> bool:
        try:
            return self.apply(it)
        except Exception as e:  # noqa: BLE001
            log.error("apply failed for %s: %s", it["key"], e)
            return False


# --------------------------------------------------------------------- CLI ---

def load_config(path: Path) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.exists():
        user = tomllib.loads(path.read_text())
        disc = user.pop("discord", {})
        tid = user.pop("tidal", {})
        cfg.update(user)
        cfg["discord"].update(disc)
        cfg["tidal"].update(tid)
    if os.environ.get("TIDAL_GUARD_STATE_DIR"):
        cfg["state_dir"] = os.environ["TIDAL_GUARD_STATE_DIR"]
    if cfg["mode"] not in ("auto", "ask", "notify"):
        raise SystemExit(f"mode must be auto, ask or notify (got {cfg['mode']!r})")
    if cfg["backend"] not in ("tidalapi", "official"):
        raise SystemExit(f"backend must be tidalapi or official (got {cfg['backend']!r})")
    if cfg["backend"] == "official":
        if cfg["mode"] != "notify":
            raise SystemExit('backend = "official" is read-only: set mode = "notify"')
        if not (cfg["tidal"]["client_id"] and cfg["tidal"]["redirect_uri"]):
            raise SystemExit('backend = "official" needs [tidal] client_id and redirect_uri')
    return cfg


def make_tidal(cfg: dict):
    sd = Path(cfg["state_dir"])
    if cfg["backend"] == "official":
        from official_api import OfficialTidal
        t = cfg["tidal"]
        return OfficialTidal(sd / "tidal-official-token.json", t["client_id"], t["redirect_uri"],
                             os.environ.get("TIDAL_CLIENT_SECRET", ""), t.get("country_code", ""))
    return Tidal(sd / "tidal-session.json")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["login", "run", "scan", "loop", "status", "test-discord"])
    ap.add_argument("-c", "--config", default=os.environ.get("TIDAL_GUARD_CONFIG", "/etc/tidal-guard/config.toml"))
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("tidalapi").setLevel(logging.WARNING)

    cfg = load_config(Path(a.config))
    state = State(Path(cfg["state_dir"]))
    discord = Discord(os.environ.get("DISCORD_BOT_TOKEN", ""), os.environ.get("DISCORD_WEBHOOK_URL", ""),
                      cfg["discord"].get("channel_id", ""))

    if a.command == "test-discord":
        mid = discord.send(embed={"title": "tidal-guard is connected", "description": f"mode: **{cfg['mode']}**",
                                  "color": 0x2ECC71})
        print("sent" if mid else "not sent (Discord not configured)")
        return 0
    if a.command == "status":
        snap = state.data["snapshot"] or {}
        print(json.dumps({
            "mode": cfg["mode"],
            "last_scan": time.strftime("%Y-%m-%d %H:%M", time.localtime(state.data["last_scan"])) if state.data["last_scan"] else None,
            "fav_tracks": len(snap.get("fav_tracks", [])), "fav_albums": len(snap.get("fav_albums", [])),
            "playlists": len(snap.get("playlists", {})),
            "pending_messages": len(state.data["pending"]), "unresolved": len(state.data["unresolved"]),
            "handled": len(state.data["done"]),
        }, indent=1))
        return 0

    if a.command == "login":
        make_tidal(cfg).login_interactive()
        print("Logged in to TIDAL. Session saved.")
        return 0
    if a.command == "loop":
        return loop(cfg, discord)
    return run_once(cfg, discord, force_scan=a.command == "scan")


LOGIN_HINT = os.environ.get("TIDAL_GUARD_LOGIN_HINT", "sudo /opt/tidal-guard/run login")


def run_once(cfg: dict, discord: "Discord", force_scan: bool = False) -> int:
    """One pass: check Discord approvals, then scan if due. 0 = ok, 2 = not logged in."""
    state = State(Path(cfg["state_dir"]))
    tidal = make_tidal(cfg)
    flag = Path(cfg["state_dir"]) / "login-expired-notified"
    if not tidal.load():
        if not flag.exists():
            discord.send(embed={"title": "tidal-guard: TIDAL login expired",
                                "description": f"Run `{LOGIN_HINT}` to log in again.",
                                "color": 0xE74C3C})
            flag.touch()
        log.error("not logged in; run the login command")
        return 2
    flag.unlink(missing_ok=True)

    g = Guard(cfg, tidal, discord, state)
    try:
        applied = g.poll()
        if applied:
            log.info("applied %d approved item(s)", applied)
        due = time.time() - state.data["last_scan"] >= cfg["scan_every_hours"] * 3600
        if force_scan or due:
            log.info("scan result: %s", g.scan())
    finally:
        tidal.save()  # persist refreshed tokens
    return 0


def loop(cfg: dict, discord: "Discord", interval: float | None = None, stop=None) -> int:
    """Run forever (Docker's replacement for the systemd timer). Stops cleanly on SIGTERM/SIGINT."""
    import signal
    import threading

    interval = interval or float(os.environ.get("TIDAL_GUARD_INTERVAL", "600"))
    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
    log.info("tidal-guard loop: every %ds, mode %s, backend %s", interval, cfg["mode"], cfg["backend"])
    while not stop.is_set():
        try:
            run_once(cfg, discord)
        except Exception:  # noqa: BLE001 - one bad pass must not kill the container
            log.exception("pass failed; will retry next interval")
        stop.wait(interval)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
