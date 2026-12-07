import json
import plistlib
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

import playlist_to_opensubsonic as tool


class ColorTests(unittest.TestCase):
    def test_color_disabled_returns_plain_text(self):
        self.assertEqual(tool.colorize("matched", False, "green"), "matched")

    def test_color_enabled_returns_ansi_text(self):
        colored = tool.colorize("matched", True, "green")
        self.assertTrue(colored.startswith("\033[32m"))
        self.assertTrue(colored.endswith("\033[0m"))


class TitleMatchingTests(unittest.TestCase):
    def test_removes_parenthesized_year_remaster(self):
        self.assertEqual(
            tool.remove_year_remaster("Heroes (2017 Remaster)"),
            "Heroes",
        )

    def test_removes_bracketed_year_remastered_variant(self):
        self.assertEqual(
            tool.remove_year_remaster("Heroes [2017 Remastered]"),
            "Heroes",
        )

    def test_remaster_suffix_matches_cached_title(self):
        songs = [
            {"id": "42", "title": "Heroes", "artist": "David Bowie", "album": "Heroes"}
        ]
        index = tool.build_song_cache_index(songs)
        song_id, score, candidates = tool.find_cached_song_index(
            {"Name": "Heroes (2017 Remaster)", "Artist": "David Bowie", "Album": "Heroes"},
            index,
        )
        self.assertEqual(song_id, "42")
        self.assertEqual(score, 1.0)
        self.assertEqual(candidates, 1)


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
            with self.assertRaises(tool.OpenSubsonicError):
                tool.parse_plist(path, "Missing")


class MatchingTests(unittest.TestCase):
    def test_similarity_normalizes_case_and_punctuation(self):
        self.assertGreaterEqual(
            tool.similarity("What's on Your Mind?", "Whats on Your Mind"),
            0.95,
        )

    def test_search_accepts_exact_title_and_artist(self):
        client = tool.OpenSubsonicClient("https://music.example.com", "alice", "secret")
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

        client = tool.OpenSubsonicClient("https://music.example.com", "alice", "secret")
        with patch("urllib.request.urlopen", return_value=FakeResponse()):
            client.post("ping", client.common_parameters())

        self.assertEqual(len(client.call_timings), 1)
        call_number, endpoint, elapsed, status = client.call_timings[0]
        self.assertEqual(call_number, 1)
        self.assertEqual(endpoint, "ping")
        self.assertGreaterEqual(elapsed, 0)
        self.assertEqual(status, "ok")

    def test_add_song_updates_one_playlist_song(self):
        client = tool.OpenSubsonicClient("https://music.example.com", "alice", "secret")
        with patch.object(client, "post", return_value={"status": "ok"}) as post:
            client.add_song("8000", "3000")

        endpoint, params = post.call_args.args
        self.assertEqual(endpoint, "updatePlaylist")
        self.assertEqual(params["playlistId"], "8000")
        self.assertEqual(params["songIdToAdd"], "3000")

    def test_add_songs_batches_playlist_ids(self):
        client = tool.OpenSubsonicClient("https://music.example.com", "alice", "secret")
        song_ids = [str(index) for index in range(50)]
        with patch.object(client, "post", return_value={"status": "ok"}) as post:
            client.add_songs("8000", song_ids)

        endpoint, params = post.call_args.args
        self.assertEqual(endpoint, "updatePlaylist")
        self.assertEqual(params["playlistId"], "8000")
        self.assertEqual(params["songIdToAdd"], song_ids)


class CacheTests(unittest.TestCase):
    def test_song_cache_round_trip_and_server_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            tool.save_song_cache(
                path,
                "https://music.example.com/rest",
                [{"id": "42", "title": "Loser", "artist": "Beck", "album": "Mellow Gold"}],
            )
            cache = tool.load_song_cache(path, "https://music.example.com/rest")
        self.assertEqual(len(cache["songs"]), 1)
        self.assertEqual(cache["songs"][0]["id"], "42")

    def test_cache_rejects_different_server(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            tool.save_song_cache(path, "https://one.example.com/rest", [])
            with self.assertRaises(tool.OpenSubsonicError):
                tool.load_song_cache(path, "https://two.example.com/rest")

    def test_find_cached_song_matches_track(self):
        songs = [
            {"id": "42", "title": "Loser", "artist": "Beck", "album": "Mellow Gold"}
        ]
        song_id = tool.find_cached_song(
            {"Name": "Loser", "Artist": "Beck", "Album": "Mellow Gold"},
            songs,
        )
        self.assertEqual(song_id, "42")

    def test_cached_index_match_is_fast_and_deterministic(self):
        songs = [
            {"id": "42", "title": "Loser", "artist": "Beck", "album": "Mellow Gold"}
        ]
        index = tool.build_song_cache_index(songs)
        song_id, score, candidates = tool.find_cached_song_index(
            {"Name": "Loser", "Artist": "Beck", "Album": "Mellow Gold"},
            index,
        )
        self.assertEqual(song_id, "42")
        self.assertEqual(score, 1.0)
        self.assertEqual(candidates, 1)

    def test_missing_cache_is_built_automatically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            client = tool.OpenSubsonicClient("https://music.example.com", "alice", "secret")
            songs = [{"id": "42", "title": "Loser", "artist": "Beck", "album": "Mellow Gold"}]
            with patch.object(client, "update_song_cache", return_value=songs):
                cache, was_built = tool.ensure_song_cache(client, path)

            self.assertTrue(was_built)
            self.assertEqual(cache["songs"], songs)
            self.assertTrue(path.is_file())

    def test_standalone_cache_update_exits_without_xml(self):
        cache = {"server": "https://music.example.com/rest", "songs": [{"id": "42"}]}
        output = StringIO()
        with patch.object(
            tool,
            "ensure_song_cache",
            return_value=(cache, True),
        ):
            with redirect_stdout(output):
                exit_code = tool.main([
                    "--server", "https://music.example.com",
                    "--api-key", "test-key",
                    "--update-cache",
                ])

        self.assertEqual(exit_code, 0)
        self.assertIn("Updated cache", output.getvalue())

    def test_cache_update_starts_at_ten_thousand(self):
        client = tool.OpenSubsonicClient("https://music.example.com", "alice", "secret")
        song_counts = []

        def fake_post(endpoint, params):
            song_counts.append(params["songCount"])
            return {
                "status": "ok",
                "searchResult3": {
                    "song": [],
                },
            }

        with patch.object(client, "post", side_effect=fake_post):
            songs = client.update_song_cache()

        self.assertEqual(songs, [])
        self.assertEqual(song_counts, [10000])

    def test_cache_update_uses_configured_page_size(self):
        client = tool.OpenSubsonicClient(
            "https://music.example.com",
            "alice",
            "secret",
            cache_page_size=2500,
        )
        song_counts = []

        def fake_post(endpoint, params):
            song_counts.append(params["songCount"])
            return {
                "status": "ok",
                "searchResult3": {
                    "song": [],
                },
            }

        with patch.object(client, "post", side_effect=fake_post):
            songs = client.update_song_cache()

        self.assertEqual(songs, [])
        self.assertEqual(song_counts, [2500])

    def test_main_reads_api_key_and_page_size_from_config_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            with config_path.open("w", encoding="utf-8") as output:
                json.dump(
                    {
                        "server": "https://music.example.com",
                        "api_key": "test-key",
                        "page_size": 2500,
                    },
                    output,
                )
            cache = {"server": "https://music.example.com/rest", "songs": [{"id": "42"}]}
            with patch.object(
                tool,
                "ensure_song_cache",
                return_value=(cache, True),
            ) as ensure_song_cache:
                exit_code = tool.main([
                    "--config", str(config_path),
                    "--update-cache",
                ])

        self.assertEqual(exit_code, 0)
        client = ensure_song_cache.call_args.args[0]
        self.assertEqual(client.api_key, "test-key")
        self.assertEqual(client.cache_page_size, 2500)

    def test_main_reads_batch_size_from_config_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            xml_path = Path(directory) / "playlist.xml"
            with config_path.open("w", encoding="utf-8") as output:
                json.dump(
                    {
                        "server": "https://music.example.com",
                        "api_key": "test-key",
                        "batch_size": 2,
                    },
                    output,
                )
            library = {
                "Tracks": {
                    "1": {"Name": "Song One", "Artist": "Artist", "Album": "Album"},
                    "2": {"Name": "Song Two", "Artist": "Artist", "Album": "Album"},
                    "3": {"Name": "Song Three", "Artist": "Artist", "Album": "Album"},
                },
                "Playlists": [
                    {
                        "Name": "Favorites",
                        "Playlist Items": [{"Track ID": 1}, {"Track ID": 2}, {"Track ID": 3}],
                    }
                ],
            }
            with xml_path.open("wb") as output:
                plistlib.dump(library, output)

            cache = {
                "server": "https://music.example.com/rest",
                "songs": [
                    {"id": "101", "title": "Song One", "artist": "Artist", "album": "Album"},
                    {"id": "102", "title": "Song Two", "artist": "Artist", "album": "Album"},
                    {"id": "103", "title": "Song Three", "artist": "Artist", "album": "Album"},
                ],
            }
            added_batches = []

            def fake_add_songs(self, playlist_id, song_ids):
                added_batches.append(list(song_ids))
                return {"status": "ok"}

            with patch.object(tool, "ensure_song_cache", return_value=(cache, False)):
                with patch.object(tool.OpenSubsonicClient, "get_playlists", return_value=[]):
                    with patch.object(
                        tool.OpenSubsonicClient,
                        "create_playlist",
                        return_value={"playlist": {"id": "pl1"}},
                    ):
                        with patch.object(
                            tool.OpenSubsonicClient,
                            "add_songs",
                            autospec=True,
                            side_effect=fake_add_songs,
                        ):
                            exit_code = tool.main([
                                str(xml_path),
                                "--config", str(config_path),
                            ])

        self.assertEqual(exit_code, 0)
        self.assertEqual([len(batch) for batch in added_batches], [2, 1])


if __name__ == "__main__":
    unittest.main()
