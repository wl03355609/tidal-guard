"""Read-only TIDAL adapter on TIDAL's official developer API (openapi.tidal.com/v2).

Drop-in for `tidal_guard.Tidal` in notify mode: same read methods, same dicts.
Auth is OAuth 2.1 Authorization Code + PKCE (TIDAL's device-code login is only
offered to TIDAL's own apps), so a headless server logs in by copy-paste:

  1. `login` prints an authorize URL; open it on any device and sign in.
  2. TIDAL redirects to the registered redirect URI. That page may not even load
     (e.g. https://localhost/...): just copy the full URL from the address bar.
  3. Paste it back; the code is exchanged for access + refresh tokens.

Writes are deliberately not implemented: notify mode never changes the library.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://openapi.tidal.com/v2"
log_debug = __import__("logging").getLogger("tidal-guard").debug
AUTHORIZE_URL = "https://login.tidal.com/authorize"
TOKEN_URL = "https://auth.tidal.com/v1/oauth2/token"
SCOPES = ["user.read", "collection.read", "playlists.read", "search.read"]
UA = "tidal-guard/1.0 (+https://github.com/wl03355609/tidal-guard)"


class NotFound(Exception):
    pass


class AuthError(Exception):
    pass


class BadRequest(Exception):
    pass


def iso_duration(s: str | None) -> int | None:
    """'PT3M12S' -> 192 (seconds)."""
    if not s:
        return None
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?", s)
    if not m:
        return None
    d, h, mi, se = (float(x) if x else 0 for x in m.groups())
    return int(round(d * 86400 + h * 3600 + mi * 60 + se))


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Http:
    """Tiny urllib wrapper; swapped for a fake in tests."""

    def request(self, method: str, url: str, headers: dict, body: bytes | None = None) -> tuple[int, dict, bytes]:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers or {}), e.read()


class OfficialTidal:
    # availability/usageRules can say "not streamable here" for tracks that do play
    # in the app (seen on a real album), so Guard must not flag listed
    # entries on that alone; only entries TIDAL no longer describes count as dead.
    availability_reliable = False

    def __init__(self, token_file: Path, client_id: str, redirect_uri: str,
                 client_secret: str = "", country_code: str = "", http: Http | None = None,
                 sleep=time.sleep, now=time.time):
        self.token_file = token_file
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.country = country_code
        self.http = http or Http()
        self.sleep, self.now = sleep, now
        self.tok: dict = {}

    # ------------------------------------------------------------- auth ---
    def authorize_url(self) -> tuple[str, dict]:
        """Start a login. Returns (url, pending) — keep `pending` for finish_login."""
        verifier = _b64url(secrets.token_bytes(48))
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        state = _b64url(secrets.token_bytes(12))
        q = {
            "response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
            "scope": " ".join(SCOPES), "code_challenge": challenge, "code_challenge_method": "S256",
            "state": state,
        }
        return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(q, quote_via=urllib.parse.quote)}", \
            {"verifier": verifier, "state": state}

    def finish_login(self, pasted: str, pending: dict) -> None:
        """`pasted` is the full redirect URL (or just its query string)."""
        query = urllib.parse.urlparse(pasted.strip()).query or pasted.strip().lstrip("?")
        params = dict(urllib.parse.parse_qsl(query))
        if "error" in params:
            raise AuthError(f"TIDAL refused the login: {params.get('error')} {params.get('error_description', '')}")
        if params.get("state") != pending["state"]:
            raise AuthError("state mismatch: paste the URL from this login attempt")
        if "code" not in params:
            raise AuthError("no ?code= in the pasted URL")
        self._token_call({
            "grant_type": "authorization_code", "code": params["code"],
            "code_verifier": pending["verifier"], "redirect_uri": self.redirect_uri,
            "scope": " ".join(SCOPES),
        })
        if not self.tok.get("refresh_token"):
            raise AuthError("TIDAL returned no refresh token; the server could only run for the next hours")

    def login_interactive(self) -> None:
        url, pending = self.authorize_url()
        print("1. Open this link on any device and sign in to TIDAL:\n\n" + url + "\n")
        print("2. After approving, you land on the redirect page (it may show an error; that's fine).")
        pasted = input("3. Paste the full address from the browser's address bar here:\n> ")
        self.finish_login(pasted, pending)
        self.save()

    def _token_call(self, form: dict) -> None:
        form = {"client_id": self.client_id, **form}
        if self.client_secret:
            form["client_secret"] = self.client_secret
        status, _, body = self.http.request(
            "POST", TOKEN_URL,
            {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA},
            urllib.parse.urlencode(form).encode())
        if status != 200:
            raise AuthError(f"token endpoint -> {status}: {body[:200]!r}")
        j = json.loads(body)
        self.tok = {
            "access_token": j["access_token"],
            # TIDAL may or may not rotate the refresh token; keep the old one if absent
            "refresh_token": j.get("refresh_token") or self.tok.get("refresh_token"),
            "expires_at": self.now() + int(j.get("expires_in", 3600)) - 60,
            "user_id": str(j.get("user_id") or (j.get("user") or {}).get("userId") or self.tok.get("user_id") or ""),
        }

    def load(self) -> bool:
        if not self.token_file.exists():
            return False
        self.tok = json.loads(self.token_file.read_text())
        try:
            self._ensure_token()
            if not self.country:
                self.country = self._user_country()
            return True
        except AuthError:
            return False

    def save(self) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.tok))
        os.chmod(tmp, 0o600)
        tmp.replace(self.token_file)

    def _ensure_token(self) -> None:
        if self.tok.get("access_token") and self.now() < self.tok.get("expires_at", 0):
            return
        if not self.tok.get("refresh_token"):
            raise AuthError("not logged in")
        self._token_call({"grant_type": "refresh_token", "refresh_token": self.tok["refresh_token"],
                          "scope": " ".join(SCOPES)})
        self.save()

    def _user_country(self) -> str:
        doc = self.get("/users/me", country=False)
        return (doc.get("data", {}).get("attributes", {}) or {}).get("country", "") or "US"

    # ------------------------------------------------------------- HTTP ---
    def get(self, path: str, params: dict | None = None, country=True, _tries=4) -> dict:
        self._ensure_token()
        params = dict(params or {})
        if country and self.country:
            params.setdefault("countryCode", self.country)
        url = path if path.startswith("http") else API + (path if path.startswith("/") else "/" + path)
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        headers = {"Authorization": f"Bearer {self.tok['access_token']}",
                   "Accept": "application/vnd.api+json", "User-Agent": UA}
        status, hdrs, body = self.http.request("GET", url, headers)
        if status == 401 and _tries:
            self.tok["expires_at"] = 0
            return self.get(path, params, country, _tries - 1)
        if status == 429 and _tries:
            wait = float({k.lower(): v for k, v in hdrs.items()}.get("retry-after", 5) or 5)
            self.sleep(min(wait, 60))
            return self.get(path, params, country, _tries - 1)
        if status == 404:
            raise NotFound(path)
        if status == 400:
            raise BadRequest(f"TIDAL API GET {path} -> 400: {body[:300]!r}")
        if status >= 400:
            raise RuntimeError(f"TIDAL API GET {path} -> {status}: {body[:300]!r}")
        return json.loads(body) if body else {}

    def _pages(self, path: str, params: dict) -> tuple[list, dict]:
        """Follow JSON:API `links.next`. Returns (data identifiers, included by (type,id))."""
        data, inc, seen = [], {}, set()
        doc = self.get(path, params)
        while True:
            d = doc.get("data", [])
            for x in (d if isinstance(d, list) else [d]):
                # cursor paging: stop only when `next` is gone, never on a short page;
                # dedupe in case an item shifts between pages while we read
                k = (x.get("type"), str(x.get("id")), (x.get("meta") or {}).get("itemId"))
                if k not in seen:
                    seen.add(k)
                    data.append(x)
            for r in doc.get("included", []):
                inc[(r["type"], str(r["id"]))] = r
            nxt = (doc.get("links") or {}).get("next")
            if not nxt:
                return data, inc
            # `next` is relative to the API root and already carries the query
            doc = self.get(nxt if nxt.startswith("http") else API + nxt, country=False)

    # ------------------------------------------------------ conversions ---
    @staticmethod
    def _rel_ids(res: dict, rel: str) -> list[str]:
        d = ((res.get("relationships") or {}).get(rel) or {}).get("data") or []
        return [str(x["id"]) for x in (d if isinstance(d, list) else [d])]

    @staticmethod
    def _playable(attrs: dict) -> bool:
        av = attrs.get("availability")
        return True if av is None else "STREAM" in av

    def _track(self, res: dict | None, inc: dict, tid=None) -> dict:
        if res is None:  # listed in the collection but TIDAL no longer serves it
            return {"id": int(tid), "title": "", "version": None, "artists": [], "artist_ids": [],
                    "album": "", "album_id": None, "album_tracks": None, "isrc": None,
                    "duration": None, "explicit": None, "available": False}
        a = res.get("attributes") or {}
        artists = [inc.get(("artists", i)) for i in self._rel_ids(res, "artists")]
        album_id = (self._rel_ids(res, "albums") or [None])[0]
        album = inc.get(("albums", album_id)) if album_id else None
        aa = (album or {}).get("attributes") or {}
        return {
            "id": int(res["id"]), "title": a.get("title", ""), "version": a.get("version"),
            "artists": [x["attributes"]["name"] for x in artists if x and x.get("attributes")],
            "artist_ids": [int(x["id"]) for x in artists if x],
            "album": aa.get("title", ""), "album_id": int(album_id) if album_id else None,
            "album_tracks": aa.get("numberOfItems"), "isrc": a.get("isrc"),
            "duration": iso_duration(a.get("duration")), "explicit": a.get("explicit"),
            "available": self._playable(a),
        }

    def _album(self, res: dict | None, inc: dict, aid=None) -> dict:
        if res is None:
            return {"id": int(aid), "title": "", "artists": [], "artist_ids": [], "num_tracks": None,
                    "release_date": None, "available": False}
        a = res.get("attributes") or {}
        artists = [inc.get(("artists", i)) for i in self._rel_ids(res, "artists")]
        return {
            "id": int(res["id"]), "title": a.get("title", ""),
            "artists": [x["attributes"]["name"] for x in artists if x and x.get("attributes")],
            "artist_ids": [int(x["id"]) for x in artists if x],
            "num_tracks": a.get("numberOfItems"), "release_date": a.get("releaseDate"),
            "available": self._playable(a),
        }

    def _track_list(self, path: str, extra: dict | None = None) -> list[dict]:
        data, inc = self._pages(path, {"include": "items,items.artists,items.albums", **(extra or {})})
        return [self._track(inc.get(("tracks", str(d["id"]))), inc, d["id"])
                for d in data if d.get("type") == "tracks"]

    # ------------------------------------------------------------ reads ---
    def favorite_tracks(self) -> list[dict]:
        return self._track_list("/userCollectionTracks/me/relationships/items", {"sort": "-addedAt"})

    def favorite_albums(self) -> list[dict]:
        data, inc = self._pages("/userCollectionAlbums/me/relationships/items",
                                {"include": "items,items.artists", "sort": "-addedAt"})
        return [self._album(inc.get(("albums", str(d["id"]))), inc, d["id"])
                for d in data if d.get("type") == "albums"]

    def own_playlists(self) -> list[dict]:
        data, _ = self._pages("/playlists", {"filter[owners.id]": "me"})
        return [{"id": str(p["id"]), "name": (p.get("attributes") or {}).get("name", "")} for p in data]

    def playlist(self, pid: str) -> dict:
        p = self.get(f"/playlists/{pid}")["data"]
        return {"id": str(p["id"]), "name": (p.get("attributes") or {}).get("name", "")}

    def playlist_tracks(self, pid: str) -> list[dict]:
        return self._track_list(f"/playlists/{pid}/relationships/items")

    def track_gone(self, tid: int) -> bool:
        try:
            res = self.get(f"/tracks/{tid}")["data"]
        except NotFound:
            return True
        return not self._playable(res.get("attributes") or {})

    def album_gone(self, aid: int) -> bool:
        try:
            res = self.get(f"/albums/{aid}")["data"]
        except NotFound:
            return True
        return not self._playable(res.get("attributes") or {})

    def tracks_by_isrc(self, isrc: str) -> list[dict]:
        data, inc = self._pages("/tracks", {"filter[isrc]": isrc, "include": "albums,artists"})
        return [self._track(r, inc) for r in data]

    def _search(self, kind: str, query: str) -> tuple[list[str], dict]:
        """GET /searchResults?filter[query]=… returns ONE searchResults resource whose
        `kind` relationship lists the hits in rank order; details come in `included`.
        (The `/searchResults/{id}/…` routes take an opaque id, not the query text.)"""
        nested = [f"{kind}.artists"] + ([f"{kind}.albums"] if kind == "tracks" else [])
        for include in (",".join([kind] + nested), kind):
            try:
                doc = self.get("/searchResults", {"filter[query]": query[:256], "include": include})
                break
            except BadRequest:
                if include == kind:
                    raise
                log_debug(f"search include {include!r} rejected; retrying with {kind!r}")
            except NotFound:
                return [], {}
        data = doc.get("data") or []
        res = data[0] if isinstance(data, list) and data else data if isinstance(data, dict) else {}
        ids = self._rel_ids(res, kind)
        inc = {(r["type"], str(r["id"])): r for r in doc.get("included", [])}
        return ids, inc

    def search_tracks(self, query: str) -> list[dict]:
        ids, inc = self._search("tracks", query)
        return [self._track(inc[("tracks", i)], inc) for i in ids if ("tracks", i) in inc][:25]

    def artist_albums(self, artist_id: int) -> list[dict]:
        data, inc = self._pages(f"/artists/{artist_id}/relationships/albums", {"include": "albums,albums.artists"})
        return [self._album(inc.get(("albums", str(d["id"]))), inc, d["id"]) for d in data
                if ("albums", str(d["id"])) in inc]

    def search_albums(self, query: str) -> list[dict]:
        ids, inc = self._search("albums", query)
        return [self._album(inc[("albums", i)], inc) for i in ids if ("albums", i) in inc][:25]

    # --- TIDAL's own replacement pointer (official API only) ---
    def official_replacement(self, kind: str, old_id: int) -> dict | None:
        """TIDAL's suggested replacement for a taken-down track/album, if it names one."""
        coll = "tracks" if kind != "fav_album" else "albums"
        inc_rel = "replacement,replacement.artists,replacement.albums" if coll == "tracks" else "replacement,replacement.artists"
        try:
            doc = self.get(f"/{coll}/{old_id}/relationships/replacement", {"include": inc_rel})
        except NotFound:
            return None
        d = doc.get("data")
        if not d:
            return None
        inc = {(r["type"], str(r["id"])): r for r in doc.get("included", [])}
        res = inc.get((d["type"], str(d["id"])))
        if res is None:
            return None
        out = self._track(res, inc) if coll == "tracks" else self._album(res, inc)
        return out if out["available"] else None

    # ----------------------------------------------------------- writes ---
    def _no_writes(self, *_a, **_k):
        raise NotImplementedError("the official-API backend is read-only: use mode = \"notify\"")

    fav_add_track = fav_remove_track = fav_add_album = fav_remove_album = playlist_replace = _no_writes
