"""Offline tests for the official-API adapter: every HTTP call is answered by a fake."""
import base64
import hashlib
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

import official_api as oa
import tidal_guard as tg


def track_res(id, title, isrc, album_id=None, artist_ids=(9,), dur="PT2M30S", availability=("STREAM", "DJ")):
    r = {"id": str(id), "type": "tracks",
         "attributes": {"title": title, "isrc": isrc, "duration": dur, "explicit": False,
                        "availability": list(availability)},
         "relationships": {"artists": {"data": [{"id": str(a), "type": "artists"} for a in artist_ids]}}}
    if album_id:
        r["relationships"]["albums"] = {"data": [{"id": str(album_id), "type": "albums"}]}
    return r


def album_res(id, title, n, rd="2026-11-01", availability=("STREAM",)):
    return {"id": str(id), "type": "albums",
            "attributes": {"title": title, "numberOfItems": n, "releaseDate": rd, "availability": list(availability)},
            "relationships": {"artists": {"data": [{"id": "9", "type": "artists"}]}}}


ARTIST = {"id": "9", "type": "artists", "attributes": {"name": "Nova"}}


class FakeHttp:
    """Routes GET by path; POST /oauth2/token returns tokens. Records every call."""

    def __init__(self):
        self.routes, self.calls, self.token_forms = {}, [], []
        self.token_reply = {"access_token": "AT1", "refresh_token": "RT1", "expires_in": 3600, "user_id": 42}
        self.queue = {}  # path -> list of (status, headers, body) served first

    def request(self, method, url, headers, body=None):
        self.calls.append((method, url, headers))
        if method == "POST":
            self.token_forms.append(dict(urllib.parse.parse_qsl(body.decode())))
            return 200, {}, json.dumps(self.token_reply).encode()
        u = urllib.parse.urlparse(url)
        path = u.path.removeprefix("/v2")
        q = dict(urllib.parse.parse_qsl(u.query))
        key = path + ("?page[cursor]=" + q["page[cursor]"] if "page[cursor]" in q else "")
        if self.queue.get(key):
            return self.queue[key].pop(0)
        if key not in self.routes:
            return 404, {}, b'{"errors":[{"status":"404"}]}'
        return 200, {}, json.dumps(self.routes[key]).encode()


def adapter(http, now=lambda: 1_000_000.0, logged_in=True):
    d = Path(tempfile.mkdtemp())
    t = oa.OfficialTidal(d / "tok.json", "CID", "https://localhost/tidal-callback", "", "TW",
                         http=http, sleep=lambda s: None, now=now)
    if logged_in:
        t.tok = {"access_token": "AT0", "refresh_token": "RT0", "expires_at": 2_000_000.0, "user_id": "42"}
    return t


class Auth(unittest.TestCase):
    def test_authorize_url_uses_pkce_s256(self):
        t = adapter(FakeHttp(), logged_in=False)
        url, pending = t.authorize_url()
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        self.assertTrue(url.startswith("https://login.tidal.com/authorize?"))
        self.assertEqual(q["client_id"], "CID")
        self.assertEqual(q["redirect_uri"], "https://localhost/tidal-callback")
        self.assertEqual(q["code_challenge_method"], "S256")
        want = base64.urlsafe_b64encode(hashlib.sha256(pending["verifier"].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(q["code_challenge"], want)
        self.assertEqual(set(q["scope"].split()), {"user.read", "collection.read", "playlists.read", "search.read"})
        self.assertNotIn("%2B", url)  # spaces must be %20, not '+' turned into %2B

    def test_finish_login_exchanges_code(self):
        h = FakeHttp()
        t = adapter(h, logged_in=False)
        _, pending = t.authorize_url()
        t.finish_login(f"https://localhost/tidal-callback?code=ABC&state={pending['state']}", pending)
        form = h.token_forms[-1]
        self.assertEqual(form["grant_type"], "authorization_code")
        self.assertEqual(form["code"], "ABC")
        self.assertEqual(form["code_verifier"], pending["verifier"])
        self.assertNotIn("client_secret", form)
        self.assertEqual(t.tok["refresh_token"], "RT1")
        t.save()
        self.assertEqual(oct(t.token_file.stat().st_mode & 0o777), "0o600")

    def test_finish_login_rejects_bad_paste(self):
        t = adapter(FakeHttp(), logged_in=False)
        _, pending = t.authorize_url()
        with self.assertRaises(oa.AuthError):
            t.finish_login("https://localhost/tidal-callback?code=ABC&state=WRONG", pending)
        with self.assertRaises(oa.AuthError):
            t.finish_login("https://localhost/tidal-callback?error=access_denied&state=" + pending["state"], pending)

    def test_no_refresh_token_is_an_error(self):
        h = FakeHttp()
        h.token_reply = {"access_token": "AT1", "expires_in": 3600}
        t = adapter(h, logged_in=False)
        _, pending = t.authorize_url()
        with self.assertRaises(oa.AuthError):
            t.finish_login(f"?code=ABC&state={pending['state']}", pending)

    def test_expired_token_is_refreshed_and_kept_if_not_rotated(self):
        h = FakeHttp()
        h.token_reply = {"access_token": "AT2", "expires_in": 3600}
        h.routes["/tracks/1"] = {"data": track_res(1, "Daylight", "I1")}
        t = adapter(h)
        t.tok["expires_at"] = 0
        t.track_gone(1)
        self.assertEqual(h.token_forms[-1]["grant_type"], "refresh_token")
        self.assertEqual(h.token_forms[-1]["refresh_token"], "RT0")
        self.assertEqual(t.tok["access_token"], "AT2")
        self.assertEqual(t.tok["refresh_token"], "RT0")
        self.assertEqual(h.calls[-1][2]["Authorization"], "Bearer AT2")

    def test_client_secret_sent_when_configured(self):
        h = FakeHttp()
        t = adapter(h)
        t.client_secret, t.tok["expires_at"] = "SEC", 0
        t._ensure_token()
        self.assertEqual(h.token_forms[-1]["client_secret"], "SEC")


class Reads(unittest.TestCase):
    def test_iso_duration(self):
        self.assertEqual(oa.iso_duration("PT3M12S"), 192)
        self.assertEqual(oa.iso_duration("PT1H0M5.4S"), 3605)
        self.assertIsNone(oa.iso_duration(None))

    def test_favorites_paginate_and_mark_taken_down(self):
        h = FakeHttp()
        p = "/userCollectionTracks/me/relationships/items"
        h.routes[p] = {"data": [{"id": "1", "type": "tracks", "meta": {"addedAt": "x"}}],
                       "included": [track_res(1, "Daylight", "I1", album_id=10), album_res(10, "Horizon", 6), ARTIST],
                       "links": {"self": p, "next": p + "?page[cursor]=c2"}}
        h.routes[p + "?page[cursor]=c2"] = {
            "data": [{"id": "2", "type": "tracks"}, {"id": "7", "type": "videos"}],  # 2 not included = taken down
            "included": [], "links": {"self": p}}
        t = adapter(h)
        fav = t.favorite_tracks()
        self.assertEqual([x["id"] for x in fav], [1, 2])
        self.assertEqual(fav[0], {"id": 1, "title": "Daylight", "version": None, "artists": ["Nova"],
                                  "artist_ids": [9], "album": "Horizon", "album_id": 10, "album_tracks": 6,
                                  "isrc": "I1", "duration": 150, "explicit": False, "available": True})
        self.assertFalse(fav[1]["available"])
        first_q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(h.calls[0][1]).query))
        self.assertEqual(first_q["countryCode"], "TW")
        self.assertIn("items.albums", first_q["include"])

    def test_unstreamable_track_is_unavailable(self):
        h = FakeHttp()
        h.routes["/tracks/5"] = {"data": track_res(5, "X", "I5", availability=())}
        self.assertTrue(adapter(h).track_gone(5))
        self.assertTrue(adapter(h).track_gone(404404))  # 404 = gone

    def test_isrc_lookup(self):
        h = FakeHttp()
        h.routes["/tracks"] = {"data": [track_res(101, "Daylight", "I1", album_id=11)],
                               "included": [album_res(11, "Horizon", 7), ARTIST]}
        got = adapter(h).tracks_by_isrc("I1")
        self.assertEqual((got[0]["id"], got[0]["album"], got[0]["album_tracks"]), (101, "Horizon", 7))
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(h.calls[-1][1]).query))
        self.assertEqual(q["filter[isrc]"], "I1")

    def test_own_playlists_and_items(self):
        h = FakeHttp()
        h.routes["/playlists"] = {"data": [{"id": "pl1", "type": "playlists", "attributes": {"name": "Gym"}}]}
        h.routes["/playlists/pl1/relationships/items"] = {
            "data": [{"id": "3", "type": "tracks", "meta": {"itemId": "a"}}],
            "included": [track_res(3, "Other", "I3"), ARTIST]}
        t = adapter(h)
        self.assertEqual(t.own_playlists(), [{"id": "pl1", "name": "Gym"}])
        self.assertEqual(t.playlist_tracks("pl1")[0]["title"], "Other")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(h.calls[0][1]).query))
        self.assertEqual(q["filter[owners.id]"], "me")

    def test_429_waits_and_retries(self):
        h = FakeHttp()
        h.routes["/tracks/1"] = {"data": track_res(1, "Daylight", "I1")}
        h.queue["/tracks/1"] = [(429, {"Retry-After": "2"}, b"")]
        waits = []
        t = adapter(h)
        t.sleep = waits.append
        self.assertFalse(t.track_gone(1))
        self.assertEqual(waits, [2.0])

    def test_official_replacement(self):
        h = FakeHttp()
        h.routes["/tracks/1/relationships/replacement"] = {
            "data": {"id": "101", "type": "tracks"},
            "included": [track_res(101, "Daylight", "I1", album_id=11), album_res(11, "Horizon", 7), ARTIST]}
        t = adapter(h)
        self.assertEqual(t.official_replacement("fav_track", 1)["id"], 101)
        self.assertIsNone(t.official_replacement("fav_track", 2))  # 404 -> none

    def test_writes_are_refused(self):
        with self.assertRaises(NotImplementedError):
            adapter(FakeHttp()).fav_add_track(1)


def search_doc(kind, ids, included):
    return {"data": [{"id": "q", "type": "searchResults",
                      "relationships": {kind: {"data": [{"id": str(i), "type": kind} for i in ids]}}}],
            "included": included}


class Search(unittest.TestCase):
    def test_search_tracks_uses_filter_query(self):
        h = FakeHttp()
        h.routes["/searchResults"] = search_doc("tracks", [102, 101], [
            track_res(101, "Daylight", "I1", album_id=11), track_res(102, "Daylight (Live)", "I9"),
            album_res(11, "Horizon", 7), ARTIST])
        got = adapter(h).search_tracks("Nova Daylight")
        self.assertEqual([t["id"] for t in got], [102, 101])           # TIDAL's rank order kept
        self.assertEqual(got[1]["album"], "Horizon")
        u = urllib.parse.urlparse(h.calls[-1][1])
        q = dict(urllib.parse.parse_qsl(u.query))
        self.assertEqual(u.path, "/v2/searchResults")                    # not /searchResults/<query>/...
        self.assertEqual(q["filter[query]"], "Nova Daylight")
        self.assertEqual(q["include"], "tracks,tracks.artists,tracks.albums")

    def test_search_falls_back_when_nested_include_rejected(self):
        h = FakeHttp()
        h.routes["/searchResults"] = search_doc("tracks", [101], [track_res(101, "Daylight", "I1")])
        h.queue["/searchResults"] = [(400, {}, b'{"errors":[{"code":"INVALID_INCLUDE"}]}')]
        self.assertEqual([t["id"] for t in adapter(h).search_tracks("x")], [101])
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(h.calls[-1][1]).query))
        self.assertEqual(q["include"], "tracks")

    def test_search_albums(self):
        h = FakeHttp()
        h.routes["/searchResults"] = search_doc("albums", [11], [album_res(11, "Horizon", 7), ARTIST])
        got = adapter(h).search_albums("Nova Horizon")
        self.assertEqual((got[0]["id"], got[0]["num_tracks"], got[0]["artists"]), (11, 7, ["Nova"]))
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(h.calls[-1][1]).query))
        self.assertEqual(q["include"], "albums,albums.artists")

    def test_search_with_no_hits(self):
        h = FakeHttp()
        h.routes["/searchResults"] = {"data": [{"id": "q", "type": "searchResults", "relationships": {}}]}
        self.assertEqual(adapter(h).search_tracks("zzzz"), [])


class Paging(unittest.TestCase):
    def test_short_pages_do_not_stop_reading(self):
        h = FakeHttp()
        p = "/userCollectionTracks/me/relationships/items"
        h.routes[p] = {"data": [{"id": "1", "type": "tracks"}],  # 1 item on a "full" page: keep going
                       "included": [track_res(1, "A", "I1")], "links": {"next": p + "?page[cursor]=c2"}}
        h.routes[p + "?page[cursor]=c2"] = {"data": [{"id": "1", "type": "tracks"}, {"id": "2", "type": "tracks"}],
                                           "included": [track_res(2, "B", "I2")], "links": {"next": p + "?page[cursor]=c3"}}
        h.routes[p + "?page[cursor]=c3"] = {"data": [{"id": "3", "type": "tracks"}], "included": [track_res(3, "C", "I3")]}
        self.assertEqual([t["id"] for t in adapter(h).favorite_tracks()], [1, 2, 3])  # all pages, no duplicate

    def test_hidden_favorites_recovered_on_first_run(self):
        """Taken-down favorites are still stored ids; TIDAL's replacement link points to the re-release."""
        h = FakeHttp()
        h.routes["/userCollectionTracks/me/relationships/items"] = {
            "data": [{"id": "1", "type": "tracks"}, {"id": "50", "type": "tracks"}],
            "included": [track_res(50, "Fine", "I50")]}               # 1 = old Horizon track, not served any more
        h.routes["/userCollectionAlbums/me/relationships/items"] = {"data": []}
        h.routes["/playlists"] = {"data": []}
        h.routes["/tracks/1/relationships/replacement"] = {
            "data": {"id": "101", "type": "tracks"},
            "included": [track_res(101, "Daylight", "I1", album_id=11), album_res(11, "Horizon", 7), ARTIST]}
        d = tempfile.mkdtemp()
        cfg = tg.load_config(Path(d) / "none.toml")
        cfg.update(mode="notify", state_dir=d)
        sent = []

        class D(tg.Discord):
            def send(self, content="", embed=None):
                sent.append(embed)
                return "1"

        g = tg.Guard(cfg, adapter(h), D(), tg.State(Path(d)))
        self.assertEqual(g.scan()["proposals"], 1)                  # no baseline needed
        self.assertIn("https://tidal.com/browse/track/101", sent[-1]["description"])
        self.assertIn("**Daylight** — Nova", sent[-1]["description"])  # named after the re-release


class Wiring(unittest.TestCase):
    def cfg(self, **kw):
        d = Path(tempfile.mkdtemp())
        p = d / "c.toml"
        p.write_text("\n".join(f'{k} = "{v}"' for k, v in kw.items()) +
                     '\n[tidal]\nclient_id = "CID"\nredirect_uri = "https://localhost/cb"\n')
        return p

    def test_official_backend_requires_notify(self):
        with self.assertRaises(SystemExit):
            tg.load_config(self.cfg(backend="official", mode="ask"))
        cfg = tg.load_config(self.cfg(backend="official", mode="notify", state_dir="/tmp/x"))
        self.assertEqual(cfg["tidal"]["client_id"], "CID")
        self.assertIsInstance(tg.make_tidal(cfg), oa.OfficialTidal)

    def test_guard_prefers_tidals_replacement_link(self):
        h = FakeHttp()
        p = "/userCollectionTracks/me/relationships/items"
        h.routes[p] = {"data": [{"id": "1", "type": "tracks"}],
                       "included": [track_res(1, "Daylight", "I1", album_id=10), album_res(10, "Horizon", 6), ARTIST]}
        h.routes["/userCollectionAlbums/me/relationships/items"] = {"data": []}
        h.routes["/playlists"] = {"data": []}
        t = adapter(h)
        d = tempfile.mkdtemp()
        cfg = tg.load_config(Path(d) / "none.toml")
        cfg.update(mode="notify", state_dir=d)
        sent = []

        class D(tg.Discord):
            def send(self, content="", embed=None):
                sent.append(embed)
                return "1"

        g = tg.Guard(cfg, t, D(), tg.State(Path(d)))
        g.scan()                                   # baseline
        h.routes[p] = {"data": [], "included": []}  # Horizon taken down: Daylight vanishes
        h.routes["/tracks/1/relationships/replacement"] = {
            "data": {"id": "101", "type": "tracks"},
            "included": [track_res(101, "Daylight", "I1", album_id=11), album_res(11, "Horizon", 7), ARTIST]}
        self.assertEqual(g.scan()["proposals"], 1)
        self.assertIn("[Daylight](https://tidal.com/browse/track/101)", sent[-1]["description"])
        self.assertIn("TIDAL's replacement link", sent[-1]["description"])
        self.assertFalse([c for c in h.calls if c[0] != "GET" and "oauth2" not in c[1]])  # read-only


if __name__ == "__main__":
    unittest.main()
