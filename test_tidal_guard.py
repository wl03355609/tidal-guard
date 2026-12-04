"""Offline tests: a fake TIDAL library where an album gets taken down and re-released."""
import copy
import tempfile
import unittest
from pathlib import Path

import tidal_guard as tg


def trk(id, title, album, isrc=None, available=True, artists=("Nova",), aids=(9,), dur=180, album_tracks=6):
    return {"id": id, "title": title, "version": None, "artists": list(artists), "artist_ids": list(aids),
            "album": album, "album_id": id // 100, "album_tracks": album_tracks, "isrc": isrc, "duration": dur,
            "explicit": False, "available": available}


def alb(id, title, n, available=True, rd="2026-01-01"):
    return {"id": id, "title": title, "artists": ["Nova"], "artist_ids": [9], "num_tracks": n,
            "release_date": rd, "available": available}


class FakeTidal:
    def __init__(self):
        self.fav_tracks = [trk(1, "Daylight", "Horizon", "ISRC1"), trk(2, "Echoes", "Horizon", "ISRC2"),
                           trk(3, "Other Song", "Something", "ISRC3", artists=("Someone",), aids=(5,))]
        self.fav_albums = [alb(10, "Horizon", 6)]
        self.playlists = {"pl1": {"name": "Gym", "tracks": [trk(3, "Other Song", "Something", "ISRC3"),
                                                              trk(1, "Daylight", "Horizon", "ISRC1")]}}
        self.gone_tracks, self.gone_albums = set(), set()
        self.catalog = {}  # isrc -> list
        self.search = []
        self.albums_by_artist = []
        self.writes = []

    def favorite_tracks(self): return copy.deepcopy(self.fav_tracks)
    def favorite_albums(self): return copy.deepcopy(self.fav_albums)
    def own_playlists(self): return [{"id": k, "name": v["name"]} for k, v in self.playlists.items()]
    def playlist(self, pid): return {"id": pid, "name": self.playlists[pid]["name"]}
    def playlist_tracks(self, pid): return copy.deepcopy(self.playlists[pid]["tracks"])
    def track_gone(self, tid): return tid in self.gone_tracks
    def album_gone(self, aid): return aid in self.gone_albums
    def tracks_by_isrc(self, isrc): return copy.deepcopy(self.catalog.get(isrc, []))
    def search_tracks(self, q): return copy.deepcopy(self.search)
    def artist_albums(self, aid): return copy.deepcopy(self.albums_by_artist)
    def search_albums(self, q): return []

    def fav_add_track(self, tid): self.writes.append(("fav+", tid)); return True
    def fav_remove_track(self, tid): self.writes.append(("fav-", tid)); return True
    def fav_add_album(self, aid): self.writes.append(("alb+", aid)); return True
    def fav_remove_album(self, aid): self.writes.append(("alb-", aid)); return True
    def playlist_replace(self, pid, o, n, i): self.writes.append(("pl", pid, o, n, i)); return True

    def take_down_album(self):
        """Nova re-releases Horizon with a new track: old IDs vanish everywhere."""
        self.fav_tracks = [t for t in self.fav_tracks if t["album"] != "Horizon"]
        self.fav_albums = []
        self.playlists["pl1"]["tracks"] = [t for t in self.playlists["pl1"]["tracks"] if t["id"] != 1]
        self.gone_tracks |= {1, 2}
        self.gone_albums |= {10}
        self.catalog = {"ISRC1": [trk(1, "Daylight", "Horizon", "ISRC1", available=False),
                                  trk(101, "Daylight", "Horizon", "ISRC1", album_tracks=7),
                                  trk(501, "Daylight", "Daylight", "ISRC1", album_tracks=1)],
                        "ISRC2": [trk(102, "Echoes", "Horizon", "ISRC2", album_tracks=7)]}
        self.albums_by_artist = [alb(11, "Horizon", 7, rd="2026-11-01"), alb(12, "Daylight", 1)]


class FakeDiscord(tg.Discord):
    def __init__(self, ask=True):
        super().__init__("tok" if ask else "", "", "chan" if ask else "")
        self.sent, self.reactions, self.n = [], {}, 0

    def send(self, content="", embed=None):
        self.n += 1
        self.sent.append((content, embed))
        return str(self.n)

    def react(self, mid, emoji): pass
    def me(self): return "BOT"

    def reactors(self, mid, emoji):
        return set(self.reactions.get((mid, emoji), set())) | {"BOT"} if mid in {str(i) for i in range(1, self.n + 1)} else None


def make(mode, ask=True, approvers=()):
    d = tempfile.mkdtemp()
    cfg = tg.load_config(Path(d) / "none.toml")
    cfg.update(mode=mode, state_dir=d)
    cfg["discord"]["approver_user_ids"] = list(approvers)
    clock = [1_000_000.0]
    t, disc, st = FakeTidal(), FakeDiscord(ask), tg.State(Path(d))
    return tg.Guard(cfg, t, disc, st, now=lambda: clock[0]), t, disc, st, clock


class Normalise(unittest.TestCase):
    def test_base(self):
        self.assertEqual(tg.norm_base("Horizon (Deluxe Edition)"), "horizon")
        self.assertEqual(tg.norm_base("Horizon - 2026 Remaster"), "horizon")
        self.assertEqual(tg.norm_base("SIS (Soft Is Strong)"), "sis soft is strong")

    def test_search_fallback_is_strict(self):
        old = trk(1, "Daylight", "Horizon", dur=150)
        wrong_artist = trk(7, "Daylight", "Horizon", artists=("Cover Band",), aids=(77,), dur=150)
        wrong_len = trk(8, "Daylight", "Horizon", dur=200)
        right = trk(9, "DAYLIGHT", "Horizon", dur=151)
        self.assertEqual(tg.pick_track_replacement(old, [wrong_artist, wrong_len, right], by_isrc=False)["id"], 9)
        self.assertIsNone(tg.pick_track_replacement(old, [wrong_artist, wrong_len], by_isrc=False))


class Paging(unittest.TestCase):
    def test_short_pages_dont_stop_reading(self):
        """TIDAL returns e.g. 96 of 100 per page because it hides taken-down tracks."""
        from types import SimpleNamespace as NS
        library = [NS(id=i) for i in range(1626)]
        hidden = set(range(0, 1626, 28))          # ~58 hidden, spread over pages

        def fetch(limit, offset):
            return [t for t in library[offset:offset + limit] if t.id not in hidden]

        got = tg.Tidal._pages(fetch, total=1626)
        self.assertEqual(len(got), 1626 - len(hidden))
        self.assertEqual(len({t.id for t in got}), len(got))

    def test_shifted_pages_are_deduplicated(self):
        from types import SimpleNamespace as NS
        pages = {0: [NS(id=1), NS(id=2)], 2: [NS(id=2), NS(id=3)]}
        got = tg.Tidal._pages(lambda limit, offset: pages.get(offset, []), total=4, page=2)
        self.assertEqual([t.id for t in got], [1, 2, 3])


class Container(unittest.TestCase):
    def test_loop_survives_failures_and_stops(self):
        import threading
        from unittest import mock
        stop, calls = threading.Event(), []

        def fake_run_once(cfg, discord):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("TIDAL hiccup")   # first pass fails
            if len(calls) == 3:
                stop.set()                            # e.g. SIGTERM from `docker stop`

        with mock.patch.object(tg, "run_once", fake_run_once):
            rc = tg.loop({"mode": "notify", "backend": "official"}, None, interval=0.01, stop=stop)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)

    def test_state_dir_env_override(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"TIDAL_GUARD_STATE_DIR": "/data"}):
            self.assertEqual(tg.load_config(Path("/nonexistent.toml"))["state_dir"], "/data")


class Flow(unittest.TestCase):
    def test_first_scan_is_baseline_only(self):
        g, t, d, st, _ = make("auto")
        self.assertEqual(g.scan()["proposals"], 0)
        self.assertEqual(t.writes, [])

    def test_auto_puts_album_back(self):
        g, t, d, st, clock = make("auto")
        g.scan()
        t.take_down_album()
        clock[0] += 7 * 3600
        r = g.scan()
        self.assertEqual(r["proposals"], 4)  # 2 fav tracks, 1 album, 1 playlist entry
        self.assertIn(("fav+", 101), t.writes)   # prefers the re-released album, not the single
        self.assertIn(("fav+", 102), t.writes)
        self.assertIn(("alb+", 11), t.writes)
        self.assertIn(("pl", "pl1", 1, 101, 1), t.writes)  # same position in the playlist
        self.assertNotIn(("fav-", 1), t.writes)  # old one wasn't listed any more
        self.assertIn("Put back 4", d.sent[-1][1]["title"])
        # next scan: nothing new, nothing re-applied
        n = len(t.writes)
        clock[0] += 7 * 3600
        self.assertEqual(g.scan()["proposals"], 0)
        self.assertEqual(len(t.writes), n)

    def test_user_removed_track_is_left_alone(self):
        g, t, d, st, clock = make("auto")
        g.scan()
        t.fav_tracks = [x for x in t.fav_tracks if x["id"] != 3]  # still on TIDAL, user unliked it
        self.assertEqual(g.scan()["proposals"], 0)
        self.assertEqual(t.writes, [])

    def test_notify_changes_nothing(self):
        g, t, d, st, _ = make("notify", ask=False)
        g.scan(); t.take_down_album()
        self.assertEqual(g.scan()["proposals"], 4)
        self.assertEqual(t.writes, [])
        self.assertEqual(g.scan()["proposals"], 0)  # not re-announced

    def test_ask_waits_for_approval(self):
        g, t, d, st, clock = make("ask", approvers=["FRIEND"])
        g.scan(); t.take_down_album(); g.scan()
        self.assertEqual(t.writes, [])
        self.assertEqual(len(st.data["pending"]), 1)
        mid = next(iter(st.data["pending"]))
        self.assertEqual(g.poll(), 0)                    # only the bot's own reaction
        d.reactions[(mid, tg.YES)] = {"STRANGER"}
        self.assertEqual(g.poll(), 0)                    # not an approver
        d.reactions[(mid, tg.YES)] = {"FRIEND"}
        self.assertEqual(g.poll(), 4)
        self.assertEqual(st.data["pending"], {})
        self.assertIn(("alb+", 11), t.writes)
        self.assertEqual(g.scan()["proposals"], 0)

    def test_ask_skip_and_expire(self):
        g, t, d, st, clock = make("ask")
        g.scan(); t.take_down_album(); g.scan()
        mid = next(iter(st.data["pending"]))
        d.reactions[(mid, tg.NO)] = {"FRIEND"}
        g.poll()
        self.assertEqual(t.writes, [])
        self.assertEqual(g.scan()["proposals"], 0)       # skipped items aren't asked again

    def test_unresolved_then_found_later(self):
        g, t, d, st, clock = make("auto")
        g.scan()
        t.take_down_album()
        t.catalog, t.albums_by_artist = {}, []          # re-release not live yet
        r = g.scan()
        self.assertEqual(r["proposals"], 0)
        self.assertEqual(r["unresolved"], 4)
        self.assertIn("no replacement found yet", d.sent[-1][1]["title"])
        t.take_down_album()                               # now it's up
        clock[0] += 86400
        self.assertEqual(g.scan()["proposals"], 4)
        self.assertEqual(st.data["unresolved"], {})

    def test_dead_entry_still_listed(self):
        g, t, d, st, clock = make("auto")
        g.scan()
        t.fav_tracks[0] = {**t.fav_tracks[0], "available": False, "isrc": None}  # greyed out, no ISRC
        t.catalog = {"ISRC1": [trk(101, "Daylight", "Horizon", "ISRC1", album_tracks=7)]}
        g.scan()
        self.assertIn(("fav+", 101), t.writes)          # ISRC remembered from the earlier snapshot
        self.assertIn(("fav-", 1), t.writes)            # and the dead entry removed

    def test_notify_message_links_new_versions(self):
        g, t, d, st, _ = make("notify", ask=False)
        g.scan(); t.take_down_album(); g.scan()
        desc = d.sent[-1][1]["description"]
        self.assertIn("[Daylight](https://tidal.com/browse/track/101)", desc)
        self.assertIn("[Echoes](https://tidal.com/browse/track/102)", desc)
        self.assertIn("[Horizon](https://tidal.com/browse/album/11)", desc)
        self.assertIn("Tap a link", d.sent[-1][1]["footer"]["text"])

    def test_unresolved_has_search_link(self):
        g, t, d, st, _ = make("notify", ask=False)
        g.scan(); t.take_down_album(); t.catalog, t.albums_by_artist = {}, []
        g.scan()
        self.assertIn("(https://listen.tidal.com/search?q=Nova%20Daylight)", d.sent[-1][1]["description"])

    def test_undescribed_item_has_no_search_link(self):
        g, t, d, st, _ = make("notify", ask=False)
        st.data["unresolved"]["k"] = {"kind": "fav_track", "container": "favorites", "container_name": "Favorite tracks",
                                      "old": {"id": 512965200, "title": "", "artists": []}, "key": "k",
                                      "since": 0, "notified": False}
        g.report_unresolved()
        desc = d.sent[-1][1]["description"]
        self.assertIn("id 512965200", desc)
        self.assertNotIn("search", desc)

    def test_unplayable_but_listed_is_not_called_disappeared(self):
        g, t, d, st, _ = make("notify", ask=False)
        g.scan()
        t.fav_tracks[0] = {**t.fav_tracks[0], "available": False}   # still listed, region-locked
        t.catalog, t.search = {}, []
        g.scan()
        e = d.sent[-1][1]
        self.assertIn("still in your library", e["title"])
        self.assertNotIn("disappeared", e["title"])
        self.assertIn("[this version](https://tidal.com/browse/track/1)", e["description"])
        # and the saved snapshot must not claim it's playable
        rec = next(x for x in st.data["snapshot"]["fav_tracks"] if x["id"] == 1)
        self.assertFalse(rec["available"])
        self.assertEqual(rec["isrc"], "ISRC1")                     # metadata still carried over

    def test_official_backend_ignores_availability_for_listed_songs(self):
        g, t, d, st, _ = make("notify", ask=False)
        t.availability_reliable = False                    # like OfficialTidal
        g.scan()
        t.fav_tracks[0] = {**t.fav_tracks[0], "available": False}          # region flag, but it plays
        t.fav_tracks.append({**trk(9, "", ""), "available": False, "artists": [], "artist_ids": []})  # no details at all
        t.catalog, t.search = {}, []
        r = g.scan()
        flagged = set(st.data["unresolved"])
        self.assertNotIn("fav_track:favorites:1", flagged)
        self.assertIn("fav_track:favorites:9", flagged)
        self.assertEqual(r["proposals"], 0)

    def test_brackets_in_titles_dont_break_links(self):
        self.assertEqual(tg.md_link("Song [Live]", "u"), "[Song (Live)](u)")

    def test_long_lists_are_split(self):
        g, t, d, st, _ = make("notify", ask=False)
        items = [{"kind": "fav_track", "container": "favorites", "container_name": "Favorite tracks",
                  "old": trk(i, f"S{i}", "A"), "new": trk(1000 + i, f"S{i}", "A"), "how": "ISRC", "key": f"k{i}"}
                 for i in range(23)]
        g.handle(items)
        self.assertEqual(len(d.sent), 3)
        self.assertTrue(d.sent[0][1]["title"].endswith("(1/3)"))

    def test_one_failing_lookup_does_not_stop_the_scan(self):
        g, t, d, st, clock = make("auto")
        g.scan()
        t.take_down_album()

        def boom(*_a):
            raise RuntimeError("TIDAL API GET /searchResults -> 400")
        orig = t.tracks_by_isrc
        t.tracks_by_isrc = lambda isrc: boom() if isrc == "ISRC1" else orig(isrc)
        t.search_tracks = boom
        r = g.scan()                                        # must not raise
        self.assertIn(("fav+", 102), t.writes)              # Echoes still handled
        self.assertIn(("alb+", 11), t.writes)
        self.assertNotIn(("fav+", 101), t.writes)           # Daylight's lookups all failed
        self.assertIn("fav_track:favorites:1", st.data["unresolved"])
        self.assertGreaterEqual(r["unresolved"], 1)

    def test_failed_availability_check_is_retried_next_scan(self):
        g, t, d, st, clock = make("auto")
        g.scan()
        t.take_down_album()
        real = t.track_gone
        t.track_gone = lambda tid: (_ for _ in ()).throw(RuntimeError("503"))
        t.album_gone = lambda aid: (_ for _ in ()).throw(RuntimeError("503"))
        g.scan()
        self.assertEqual(t.writes, [])                      # couldn't tell, so nothing decided...
        ids = {x["id"] for x in st.data["snapshot"]["fav_tracks"]}
        self.assertTrue({1, 2} <= ids)                      # ...but they stay in the snapshot
        self.assertIn(10, {a["id"] for a in st.data["snapshot"]["fav_albums"]})
        t.track_gone = real
        t.album_gone = lambda aid: aid in t.gone_albums
        g.scan()                                            # TIDAL answers again
        self.assertIn(("fav+", 101), t.writes)
        self.assertIn(("alb+", 11), t.writes)

    def test_state_roundtrip(self):
        g, t, d, st, clock = make("ask")
        g.scan(); t.take_down_album(); g.scan()
        st2 = tg.State(st.dir)
        self.assertEqual(len(st2.data["pending"]), 1)


if __name__ == "__main__":
    unittest.main()
