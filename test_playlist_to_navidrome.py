import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import playlist_to_navidrome as tool


class ColorTests(unittest.TestCase):
    def test_color_disabled_returns_plain_text(self):
        self.assertEqual(tool.colorize("matched", False, "green"), "matched")

    def test_color_enabled_returns_ansi_text(self):
        colored = tool.colorize("matched", True, "green")
        self.assertTrue(colored.startswith("\033[32m"))
        self.assertTrue(colored.endswith("\033[0m"))


class PlistTests(unittest.TestCase):
    def test_parse_named_playlist_resolves_track_ids(self):
        library = {
            "Tracks": {
                "337": {"Name": "Loser", "Artist": "Beck", "Album": "Mellow Gold"},
                "670": {"Name": "Dark Necessities", "Artist": "Red Hot Chili Peppers"},
            },
            "Playlists": [
                {
                    "Name": "Favorites",
                    "Playlist Items": [
                        {"Track ID": 337},
                        {"Track ID": 670},
                    ],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "favorites.xml"
            with path.open("wb") as output:
                plistlib.dump(library, output)

            name, entries = tool.parse_plist(path, "Favorites")

        self.assertEqual(name, "Favorites")
        self.assertEqual([entry["Name"] for entry in entries], ["Loser", "Dark Necessities"])

    def test_parse_rejects_missing_named_playlist(self):
        library = {
            "Tracks": {},
            "Playlists": [{"Name": "Favorites", "Playlist Items": []}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "favorites.xml"
            with path.open("wb") as output:
                plistlib.dump(library, output)
            with self.assertRaises(tool.NavidromeError):
                tool.parse_plist(path, "Missing")


class MatchingTests(unittest.TestCase):
    def test_similarity_normalizes_case_and_punctuation(self):
        self.assertGreaterEqual(
            tool.similarity("What's on Your Mind?", "Whats on Your Mind"),
            0.95,
        )

    def test_search_accepts_exact_title_and_artist(self):
        client = tool.NavidromeClient("https://music.example.com", "alice", "secret")
        response = {
            "status": "ok",
            "searchResult3": {
                "song": [
                    {"id": "42", "title": "Loser", "artist": "Beck", "album": "Mellow Gold"}
                ]
            },
        }
        with patch.object(client, "post", return_value=response):
            song_id = client.search_song(
                {"Name": "Loser", "Artist": "Beck", "Album": "Mellow Gold"}
            )
        self.assertEqual(song_id, "42")

    def test_post_records_api_call_timing(self):
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def getcode(self):
                return 200

            def read(self):
                return json.dumps({
                    "subsonic-response": {
                        "status": "ok",
                    }
                }).encode("utf-8")

        client = tool.NavidromeClient("https://music.example.com", "alice", "secret")
        with patch("urllib.request.urlopen", return_value=FakeResponse()):
            client.post("ping", client.common_parameters())

        self.assertEqual(len(client.call_timings), 1)
        call_number, endpoint, elapsed, status = client.call_timings[0]
        self.assertEqual(call_number, 1)
        self.assertEqual(endpoint, "ping")
        self.assertGreaterEqual(elapsed, 0)
        self.assertEqual(status, "ok")

    def test_add_song_updates_one_playlist_song(self):
        client = tool.NavidromeClient("https://music.example.com", "alice", "secret")
        with patch.object(client, "post", return_value={"status": "ok"}) as post:
            client.add_song("8000", "3000")

        endpoint, params = post.call_args.args
        self.assertEqual(endpoint, "updatePlaylist")
        self.assertEqual(params["playlistId"], "8000")
        self.assertEqual(params["songIdToAdd"], "3000")


if __name__ == "__main__":
    unittest.main()
