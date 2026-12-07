#!/usr/bin/env python3

"""Import iTunes/Apple XML playlists into OpenSubsonic-compatible servers."""

import argparse
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
import plistlib
import re
import secrets
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from difflib import SequenceMatcher
from pathlib import Path


COMMON_VERSION = "1.16.1"
CLIENT_NAME = "playlist_to_opensubsonic"
DEFAULT_CONFIG_PATH = Path("playlist_to_opensubsonic.json")
DEFAULT_CACHE_PAGE_SIZE = 10000
DEFAULT_BATCH_SIZE = 50


class OpenSubsonicError(RuntimeError):
    """Raised when playlist parsing or OpenSubsonic API operations fail."""

    pass


def normalize(value):
    """Normalize text for case-insensitive, punctuation-tolerant matching."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    return "".join(char for char in text if char.isalnum() or char.isspace()).strip()


def remove_year_remaster(value):
    """Remove year/remaster suffixes such as '(2011 Remaster)' from song titles."""
    if value is None:
        return ""
    text = str(value).strip()
    text = re.sub(r"\s*\(\s*\d{4}\s+Remaster(?:ed)?\s*\)\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*\[\s*\d{4}\s+Remaster(?:ed)?\s*\]\s*$", "", text, flags=re.IGNORECASE)
    return text.strip()


def similarity(left, right):
    left = normalize(left)
    right = normalize(right)
    """Return a normalized sequence similarity score from zero to one."""
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


def dict_key(dictionary, name):
    """Return a value from a dictionary using the exact or case-folded key."""
    return dictionary.get(name) or dictionary.get(name.casefold())


def parse_plist(path, playlist_name=None):
    """Parse an iTunes plist and return a source playlist name and track entries."""
    with path.open("rb") as source:
        library = plistlib.load(source)

    tracks = library.get("Tracks", {})
    playlists = library.get("Playlists", [])
    if not playlists:
        raise OpenSubsonicError("The XML file does not contain an iTunes/Apple playlist")

    if playlist_name:
        selected = next(
            (playlist for playlist in playlists if playlist.get("Name") == playlist_name),
            None,
        )
        if selected is None:
            names = ", ".join(str(item.get("Name", "")) for item in playlists)
            raise OpenSubsonicError(
                f"Playlist {playlist_name!r} was not found. Available playlists: {names}"
            )
    else:
        selected = playlists[0]

    entries = []
    seen_track_ids = set()
    for item in selected.get("Playlist Items", []):
        track_id = str(item.get("Track ID", "")).strip()
        if not track_id or track_id in seen_track_ids:
            continue
        seen_track_ids.add(track_id)
        track = tracks.get(track_id) or tracks.get(int(track_id)) if track_id.isdigit() else tracks.get(track_id)
        if track is None:
            entries.append({
                "Track ID": track_id,
                "Name": "",
                "Artist": "",
                "Album": "",
            })
        else:
            entries.append(dict(track))
    return selected.get("Name", ""), entries


def parse_subsonic_response(data):
    """Validate a JSON or XML OpenSubsonic response and return its contents."""
    if isinstance(data, dict):
        response = data.get("subsonic-response", data)
        if response.get("status") != "ok":
            error = response.get("error", {})
            message = error.get("message") if isinstance(error, dict) else error
            code = error.get("code") if isinstance(error, dict) else None
            raise OpenSubsonicError(
                f"OpenSubsonic API error{(' ' + str(code)) if code else ''}: "
                f"{message or 'unknown error'}"
            )
        return response

    root = ET.fromstring(data)
    if root.attrib.get("status") != "ok":
        error = root.find("error")
        message = error.attrib.get("message") if error is not None else "unknown error"
        code = error.attrib.get("code") if error is not None else None
        raise OpenSubsonicError(
            f"OpenSubsonic API error{(' ' + str(code)) if code else ''}: {message}"
        )
    return root


class OpenSubsonicClient:
    """Small OpenSubsonic client for searching songs and creating playlists."""

    def __init__(
        self,
        server,
        username=None,
        password=None,
        api_key=None,
        debug=False,
        cache_page_size=DEFAULT_CACHE_PAGE_SIZE,
    ):
        """Initialize an OpenSubsonic client and optional debug logging."""
        server = server.rstrip("/")
        self.base_url = server if server.endswith("/rest") else server + "/rest"
        self.username = username
        self.password = password
        self.api_key = api_key
        self.debug = debug
        self.cache_page_size = cache_page_size
        self.call_timings = []

    def log(self, message):
        """Write a diagnostic message when debug mode is enabled."""
        if self.debug:
            print(f"[debug] {message}", file=sys.stderr)

    def common_parameters(self):
        """Build common protocol parameters and authentication fields."""
        params = {
            "v": COMMON_VERSION,
            "c": CLIENT_NAME,
            "f": "json",
        }
        if self.api_key:
            params["apiKey"] = self.api_key
        elif self.username and self.password:
            salt = secrets.token_hex(8)
            params["u"] = self.username
            params["s"] = salt
            params["t"] = hashlib.md5((self.password + salt).encode("utf-8")).hexdigest()
        else:
            raise OpenSubsonicError("Provide an API key or both a username and password")
        return params

    def post(self, endpoint, params):
        """POST an encoded OpenSubsonic request and record its timing."""
        call_started = time.perf_counter()
        call_number = len(self.call_timings) + 1
        data = urllib.parse.urlencode(
            [(key, value) for key, value in params.items() if value is not None],
            doseq=True,
        ).encode("utf-8")
        safe_params = {}
        for key, value in params.items():
            if key in {"apiKey", "p", "t", "s"}:
                safe_params[key] = "[REDACTED]" if value else value
            elif key == "songId" and isinstance(value, list):
                safe_params[key] = f"[{len(value)} IDs]"
            else:
                safe_params[key] = value
        self.log(
            f"POST {self.base_url}/{endpoint}.view "
            f"parameters={json.dumps(safe_params, ensure_ascii=False, sort_keys=True)}"
        )
        request = urllib.request.Request(
            f"{self.base_url}/{endpoint}.view",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                status = getattr(response, "status", response.getcode())
                payload = response.read()
                elapsed = time.perf_counter() - call_started
                self.call_timings.append((call_number, endpoint, elapsed, "ok"))
                self.log(
                    f"Call {call_number}: {endpoint}.view completed in "
                    f"{elapsed:.3f}s; HTTP {status}, {len(payload)} bytes"
                )
        except urllib.error.HTTPError as exc:
            elapsed = time.perf_counter() - call_started
            self.call_timings.append((call_number, endpoint, elapsed, f"http-{exc.code}"))
            self.log(
                f"Call {call_number}: {endpoint}.view failed in "
                f"{elapsed:.3f}s; HTTP {exc.code}"
            )
            payload = exc.read()
            raise OpenSubsonicError(f"OpenSubsonic server returned HTTP {exc.code}: {payload.decode('utf-8', 'replace')}")
        except urllib.error.URLError as exc:
            elapsed = time.perf_counter() - call_started
            self.call_timings.append((call_number, endpoint, elapsed, "connection-error"))
            self.log(
                f"Call {call_number}: {endpoint}.view failed in "
                f"{elapsed:.3f}s; {exc.reason}"
            )
            raise OpenSubsonicError(f"Could not connect to the OpenSubsonic server: {exc.reason}")

        try:
            return parse_subsonic_response(json.loads(payload.decode("utf-8")))
        except json.JSONDecodeError:
            return parse_subsonic_response(payload)

    def search_song(self, track):
        """Search the OpenSubsonic server and return the ID of the strongest valid song match."""
        title = remove_year_remaster(track.get("Name", ""))
        artist = track.get("Artist") or track.get("Album Artist", "")
        album = track.get("Album", "")

        query = " ".join(part for part in (title, artist) if part)
        self.log(
            f"Searching title={title!r}, artist={artist!r}, album={album!r}, "
            f"query={query!r}"
        )
        params = self.common_parameters()
        params.update({
            "query": query,
            "artistCount": 0,
            "albumCount": 0,
            "songCount": 50,
        })
        response = self.post("search3", params)
        if isinstance(response, dict):
            search = response.get("searchResult3", {})
            candidates = search.get("song", [])
            if isinstance(candidates, dict):
                candidates = [candidates]
        else:
            search = response.find("searchResult3")
            candidates = []
            if search is not None:
                candidates = [
                    {
                        "id": item.attrib.get("id"),
                        "title": item.attrib.get("title"),
                        "artist": item.attrib.get("artist"),
                        "album": item.attrib.get("album"),
                        "duration": item.attrib.get("duration"),
                    }
                    for item in search.findall("song")
                ]

        self.log(f"Search returned {len(candidates)} song candidates")
        best = None
        best_score = -1.0
        for candidate in candidates:
            candidate_title = remove_year_remaster(candidate.get("title") or candidate.get("name", ""))
            candidate_artist = candidate.get("artist", "")
            candidate_album = candidate.get("album", "")

            title_score = similarity(title, candidate_title)
            artist_score = similarity(artist, candidate_artist)
            album_score = similarity(album, candidate_album)
            score = title_score * 0.55 + artist_score * 0.35 + album_score * 0.10
            if self.debug:
                print(
                    "[debug] Candidate "
                    f"id={candidate.get('id')!r}, title={candidate_title!r}, "
                    f"artist={candidate_artist!r}, album={candidate_album!r}, "
                    f"scores=title:{title_score:.2f}/artist:{artist_score:.2f}/"
                    f"album:{album_score:.2f}/combined:{score:.2f}",
                    file=sys.stderr,
                )

            if title_score >= 0.95 and artist_score >= 0.75 and score > best_score:
                best = candidate
                best_score = score

        if best is None:
            self.log("No candidate met the title/artist match thresholds")
            return None

        candidate_id = best.get("id")
        if not candidate_id:
            self.log("Best candidate did not include a song ID")
            return None
        self.log(
            f"Selected OpenSubsonic song ID {candidate_id!r} "
            f"with combined score {best_score:.2f}"
        )
        return str(candidate_id)

    def create_playlist(self, name, song_ids):
        """Create an OpenSubsonic playlist containing the supplied song IDs."""
        params = self.common_parameters()
        params["name"] = name
        if song_ids:
            params["songId"] = song_ids
        self.log(
            f"Creating playlist {name!r} with {len(song_ids)} matched song IDs "
            f"(or no songs when initializing)"
        )
        return self.post("createPlaylist", params)

    def get_playlists(self):
        """Return the playlists visible to the authenticated user."""
        params = self.common_parameters()
        response = self.post("getPlaylists", params)
        if isinstance(response, dict):
            playlists = response.get("playlists", {}).get("playlist", [])
            return playlists if isinstance(playlists, list) else [playlists]

        container = response.find("playlists")
        if container is None:
            return []
        return [
            {"id": item.attrib.get("id"), "name": item.attrib.get("name")}
            for item in container.findall("playlist")
        ]

    def get_playlist(self, playlist_id):
        """Return a playlist and its existing song entries by ID."""
        params = self.common_parameters()
        params["id"] = playlist_id
        response = self.post("getPlaylist", params)
        if isinstance(response, dict):
            return response.get("playlist", {})

        playlist = response.find("playlist")
        if playlist is None:
            return {}
        entries = [
            {"id": item.attrib.get("id")}
            for item in playlist.findall("entry")
        ]
        return {"id": playlist.attrib.get("id"), "name": playlist.attrib.get("name"), "entry": entries}

    def add_song(self, playlist_id, song_id):
        """Add one song immediately to an existing OpenSubsonic playlist."""
        params = self.common_parameters()
        params["playlistId"] = playlist_id
        params["songIdToAdd"] = song_id
        self.log(f"Adding OpenSubsonic song ID {song_id!r} to playlist ID {playlist_id!r}")
        return self.post("updatePlaylist", params)

    def add_songs(self, playlist_id, song_ids):
        """Add up to 50 songs in one updatePlaylist request."""
        if not song_ids:
            return None
        if len(song_ids) > 50:
            raise OpenSubsonicError("add_songs accepts at most 50 song IDs")
        params = self.common_parameters()
        params["playlistId"] = playlist_id
        params["songIdToAdd"] = list(song_ids)
        self.log(
            f"Adding {len(song_ids)} OpenSubsonic song IDs to playlist ID {playlist_id!r}"
        )
        return self.post("updatePlaylist", params)

    def update_song_cache(self):
        """Download all songs from the OpenSubsonic server for persistent local matching."""
        songs_by_id = {}
        page_size = self.cache_page_size
        offset = 0
        while True:
            params = self.common_parameters()
            params.update({
                "query": "",
                "artistCount": 0,
                "albumCount": 0,
                "songCount": page_size,
                "songOffset": offset,
            })
            try:
                response = self.post("search3", params)
            except OpenSubsonicError as exc:
                message = str(exc)
                limit_error = (
                    "HTTP 400" in message
                    or "HTTP 413" in message
                    or "HTTP 414" in message
                    or "too large" in message.casefold()
                    or "limit" in message.casefold()
                    or "maximum" in message.casefold()
                )
                if page_size > 1 and limit_error:
                    previous_size = page_size
                    page_size = max(1, page_size // 2)
                    self.log(
                        f"Server rejected songCount={previous_size}; "
                        f"backing off to {page_size}"
                    )
                    continue
                raise
            if isinstance(response, dict):
                search = response.get("searchResult3", {})
                candidates = search.get("song", [])
                if isinstance(candidates, dict):
                    candidates = [candidates]
            else:
                search = response.find("searchResult3")
                candidates = []
                if search is not None:
                    candidates = [
                        {
                            "id": item.attrib.get("id"),
                            "title": item.attrib.get("title"),
                            "artist": item.attrib.get("artist"),
                            "album": item.attrib.get("album"),
                        }
                        for item in search.findall("song")
                    ]

            for candidate in candidates:
                song_id = candidate.get("id")
                if song_id:
                    songs_by_id[str(song_id)] = {
                        "id": str(song_id),
                        "title": candidate.get("title") or candidate.get("name", ""),
                        "artist": candidate.get("artist", ""),
                        "album": candidate.get("album", ""),
                    }

            self.log(
                f"Cache page offset={offset} returned {len(candidates)} songs; "
                f"{len(songs_by_id)} unique songs cached"
            )
            if len(candidates) < page_size:
                if len(candidates) > 0:
                    previous_size = page_size
                    page_size = len(candidates)
                    self.log(
                        f"Server returned fewer songs than requested "
                        f"({len(candidates)} < {previous_size}); "
                        f"adopting detected maximum {page_size}"
                    )
                else:
                    break
            offset += len(candidates)
        return list(songs_by_id.values())


def default_missing_path(xml_path):
    """Build the default JSON path for tracks that could not be matched."""
    return xml_path.with_name(xml_path.stem + ".missing.json")


def json_safe(value):
    """Convert plist values into JSON-serializable Python values."""
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def load_song_cache(path, server_url):
    """Load a cache and ensure it belongs to the requested OpenSubsonic server."""
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8") as source:
            cache = json.load(source)
    except (json.JSONDecodeError, OSError) as exc:
        raise OpenSubsonicError(f"Could not read song cache {path}: {exc}")

    if cache.get("server") != server_url:
        raise OpenSubsonicError(
            f"Song cache {path} belongs to {cache.get('server')!r}, "
            f"not {server_url!r}; use --update-cache"
        )
    if not isinstance(cache.get("songs"), list):
        raise OpenSubsonicError(f"Song cache {path} has an invalid songs list")
    return cache


def save_song_cache(path, server_url, songs):
    """Persist a server-specific song cache as JSON."""
    cache = {
        "server": server_url,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "songs": songs,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as output:
        json.dump(cache, output, ensure_ascii=False, indent=2)
    return cache


def find_cached_song(track, songs):
    """Find the strongest cached song match using the existing scoring rules."""
    title = remove_year_remaster(track.get("Name", ""))
    artist = track.get("Artist") or track.get("Album Artist", "")
    album = track.get("Album", "")
    best = None
    best_score = -1.0
    for candidate in songs:
        candidate_title = remove_year_remaster(candidate.get("title") or candidate.get("name", ""))
        candidate_artist = candidate.get("artist", "")
        candidate_album = candidate.get("album", "")
        title_score = similarity(title, candidate_title)
        artist_score = similarity(artist, candidate_artist)
        album_score = similarity(album, candidate_album)
        score = title_score * 0.55 + artist_score * 0.35 + album_score * 0.10
        if title_score >= 0.95 and artist_score >= 0.75 and score > best_score:
            best = candidate
            best_score = score
    if best is None:
        return None
    return str(best["id"]) if best.get("id") else None


def build_song_cache_index(songs):
    """Build normalized title and artist indexes for fast cache lookups."""
    by_title = {}
    by_title_artist = {}
    for song in songs:
        title_key = normalize(remove_year_remaster(song.get("title") or song.get("name", "")))
        artist_key = normalize(song.get("artist", ""))
        if title_key:
            by_title.setdefault(title_key, []).append(song)
        if title_key and artist_key:
            by_title_artist.setdefault((title_key, artist_key), []).append(song)
    return {"by_title": by_title, "by_title_artist": by_title_artist}


def find_cached_song_index(track, index):
    """Find a cached match using indexed title/artist candidates."""
    title = remove_year_remaster(track.get("Name", ""))
    artist = track.get("Artist") or track.get("Album Artist", "")
    album = track.get("Album", "")
    title_key = normalize(title)
    artist_key = normalize(artist)

    exact = index["by_title_artist"].get((title_key, artist_key), [])
    candidate_count = len(exact)
    if len(exact) == 1:
        candidate = exact[0]
        return str(candidate["id"]) if candidate.get("id") else None, 1.0, candidate_count

    candidates = index["by_title"].get(title_key, [])
    candidate_count = len(candidates)
    best = None
    best_score = -1.0
    for candidate in candidates:
        candidate_title = remove_year_remaster(candidate.get("title") or candidate.get("name", ""))
        candidate_artist = candidate.get("artist", "")
        candidate_album = candidate.get("album", "")
        title_score = similarity(title, candidate_title)
        artist_score = similarity(artist, candidate_artist)
        album_score = similarity(album, candidate_album)
        score = title_score * 0.55 + artist_score * 0.35 + album_score * 0.10
        if title_score >= 0.95 and artist_score >= 0.75 and score > best_score:
            best = candidate
            best_score = score
    if best is None:
        return None, best_score, candidate_count
    return str(best["id"]) if best.get("id") else None, best_score, candidate_count


def ensure_song_cache(client, path, update=False):
    """Load an existing cache or build it automatically when it is missing."""
    if not update:
        cache = load_song_cache(path, client.base_url)
        if cache is not None:
            return cache, False

    songs = client.update_song_cache()
    cache = save_song_cache(path, client.base_url, songs)
    return cache, True


def colorize(text, enabled, style):
    """Wrap text in an ANSI style when command-line color is enabled."""
    if not enabled:
        return text
    colors = {
        "green": "32",
        "yellow": "33",
        "red": "31",
        "cyan": "36",
        "bold": "1",
    }
    code = colors.get(style)
    return f"\033[{code}m{text}\033[0m" if code else text


def build_parser():
    """Create the command-line argument parser."""
    parser = argparse.ArgumentParser(
        description="Create an OpenSubsonic playlist from an iTunes/Apple XML plist"
    )
    parser.add_argument("xml_file", nargs="?", type=Path, help="Path to the XML playlist file")
    parser.add_argument("--server", help="OpenSubsonic server URL (or OPENSUBSONIC_URL)")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to JSON config file (default: playlist_to_opensubsonic.json)",
    )
    parser.add_argument("--username", "--user", help="OpenSubsonic username (or OPENSUBSONIC_USERNAME)")
    parser.add_argument("--password", help="OpenSubsonic password (or OPENSUBSONIC_PASSWORD)")
    parser.add_argument("--api-key", help="OpenSubsonic API key (or OPENSUBSONIC_API_KEY)")
    parser.add_argument("--name", help="New playlist name (default: XML filename stem)")
    parser.add_argument(
        "--source-playlist",
        help="Name of the source playlist when the XML contains multiple playlists",
    )
    parser.add_argument(
        "--missing-file",
        type=Path,
        help="Output file for unmatched entries (default: <xml stem>.missing.json)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Search and report without creating a playlist")
    parser.add_argument("--debug", action="store_true", help="Print API and matching diagnostics")
    parser.add_argument("--color", action="store_true", help="Enable ANSI colors in command-line output")
    parser.add_argument(
        "--update-cache",
        action="store_true",
        help="Refresh the persistent OpenSubsonic song cache, then continue importing",
    )
    parser.add_argument(
        "--cache-file",
        type=Path,
        default=Path("opensubsonic-song-cache.json"),
        help="Persistent song cache file (default: opensubsonic-song-cache.json)",
    )
    parser.add_argument("--prompt-password", action="store_true", help="Prompt securely for the password")
    return parser


def load_config(path):
    """Load JSON configuration from disk when available."""
    if not path:
        return {}
    if not path.is_file():
        return {}
    try:
        with path.open("r", encoding="utf-8") as source:
            config = json.load(source)
    except (OSError, json.JSONDecodeError) as exc:
        raise OpenSubsonicError(f"Could not read config file {path}: {exc}")
    if not isinstance(config, dict):
        raise OpenSubsonicError(f"Config file {path} must contain a JSON object")
    return config


def parse_positive_int(value, label):
    """Convert a value into a positive integer or raise an OpenSubsonicError."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise OpenSubsonicError(f"{label} must be a positive integer")
    if parsed < 1:
        raise OpenSubsonicError(f"{label} must be a positive integer")
    return parsed


def parse_bool(value):
    """Convert common config booleans to True/False."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


def main(argv=None):
    """Run the playlist import workflow and return a process exit code."""
    workflow_started = time.perf_counter()
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        cache_page_size = parse_positive_int(
            config.get("page_size", DEFAULT_CACHE_PAGE_SIZE),
            "config page_size",
        )
        batch_size = parse_positive_int(
            config.get("batch_size", DEFAULT_BATCH_SIZE),
            "config batch_size",
        )
    except OpenSubsonicError as exc:
        parser.error(str(exc))

    server = args.server or os.getenv("OPENSUBSONIC_URL") or config.get("server")
    username = args.username or os.getenv("OPENSUBSONIC_USERNAME") or config.get("username")
    password = args.password or os.getenv("OPENSUBSONIC_PASSWORD") or config.get("password")
    api_key = args.api_key or os.getenv("OPENSUBSONIC_API_KEY") or config.get("api_key")
    debug = (
        args.debug
        or os.getenv("OPENSUBSONIC_DEBUG", "").lower() in {"1", "true", "yes"}
        or parse_bool(config.get("debug", False))
    )
    use_color = args.color

    if args.prompt_password:
        password = getpass.getpass("OpenSubsonic password: ")

    standalone_cache_update = args.update_cache and args.xml_file is None
    if standalone_cache_update:
        if not server:
            parser.error("--server or OPENSUBSONIC_URL is required")
        if not api_key and (not username or not password):
            parser.error("provide --api-key, or --username and --password")
        client = OpenSubsonicClient(
            server,
            username,
            password,
            api_key,
            debug=debug,
            cache_page_size=cache_page_size,
        )
        cache_started = time.perf_counter()
        cache, _ = ensure_song_cache(client, args.cache_file, update=True)
        cache_elapsed = time.perf_counter() - cache_started
        message = (
            f"Updated cache {args.cache_file} with {len(cache['songs'])} songs "
            f"in {cache_elapsed:.3f}s"
        )
        print(colorize(message, use_color, "green"))
        return 0

    if args.xml_file is None:
        parser.error("xml_file is required unless --update-cache is used")
    if not args.xml_file.is_file():
        parser.error(f"XML file not found: {args.xml_file}")

    if not args.dry_run:
        if not server:
            parser.error("--server or OPENSUBSONIC_URL is required")
        if not api_key and (not username or not password):
            parser.error("provide --api-key, or --username and --password")

    parse_started = time.perf_counter()
    try:
        selected_name, entries = parse_plist(args.xml_file, args.source_playlist)
    except (OpenSubsonicError, plistlib.InvalidFileException, ET.ParseError) as exc:
        parser.error(str(exc))
    parse_elapsed = time.perf_counter() - parse_started

    playlist_name = args.name or args.xml_file.stem
    missing_path = args.missing_file or default_missing_path(args.xml_file)
    if debug:
        print(
            f"[debug] Loaded {len(entries)} entries from source playlist "
            f"{selected_name!r} in {args.xml_file}",
            file=sys.stderr,
        )
        print(f"[debug] XML parse completed in {parse_elapsed:.3f}s", file=sys.stderr)
        print(
            f"[debug] Destination playlist={playlist_name!r}, "
            f"missing_file={str(missing_path)!r}",
            file=sys.stderr,
        )

    if args.dry_run:
        client = None
        if server and (api_key or (username and password)):
            client = OpenSubsonicClient(
                server,
                username,
                password,
                api_key,
                debug=debug,
                cache_page_size=cache_page_size,
            )
        if debug:
            auth_method = "API key" if api_key else "password token" if username and password else "not configured"
            print(f"[debug] Dry-run authentication method: {auth_method}", file=sys.stderr)
        print(colorize(f"Dry run: would create playlist {playlist_name!r}", use_color, "bold"))
        print(colorize(f"Source entries: {len(entries)}", use_color, "cyan"))
        print(colorize(f"Unmatched output: {missing_path}", use_color, "yellow"))
        print(colorize(
            f"Timing: XML {parse_elapsed:.3f}s; "
            f"total {time.perf_counter() - workflow_started:.3f}s",
            use_color,
            "cyan",
        ))
        return 0

    client = OpenSubsonicClient(
        server,
        username,
        password,
        api_key,
        debug=debug,
        cache_page_size=cache_page_size,
    )
    if debug:
        auth_method = "API key" if api_key else "password token"
        print(
            f"[debug] OpenSubsonic base URL={client.base_url!r}, "
            f"authentication={auth_method}",
            file=sys.stderr,
        )

    cache = None
    cache_started = time.perf_counter()
    cache, cache_was_built = ensure_song_cache(
        client,
        args.cache_file,
        update=args.update_cache,
    )
    if debug:
        action = "Updated" if cache_was_built else "Loaded"
        print(
            f"[debug] {action} persistent server song cache {args.cache_file}",
            file=sys.stderr,
        )
    cache_elapsed = time.perf_counter() - cache_started
    if debug:
        print(
            f"[debug] Cache contains {len(cache['songs'])} songs; "
            f"cache setup completed in {cache_elapsed:.3f}s",
            file=sys.stderr,
        )
    cache_index_started = time.perf_counter()
    cache_index = build_song_cache_index(cache["songs"])
    cache_index_elapsed = time.perf_counter() - cache_index_started
    if debug:
        print(
            f"[debug] Cache index built in {cache_index_elapsed:.3f}s "
            f"with {len(cache_index['by_title'])} normalized titles",
            file=sys.stderr,
        )

    song_ids = []
    unmatched = []
    added_count = 0
    already_present_count = 0
    search_elapsed = 0.0
    pending_song_ids = []
    existing_song_ids = set()
    playlist_id = None

    if debug:
        print("[debug] Looking up existing playlists", file=sys.stderr)
    for playlist in client.get_playlists():
        if playlist.get("name") == playlist_name:
            playlist_id = str(playlist.get("id"))
            break

    if playlist_id:
        if debug:
            print(
                f"[debug] Found existing playlist {playlist_name!r} "
                f"with ID {playlist_id!r}",
                file=sys.stderr,
            )
        existing_playlist = client.get_playlist(playlist_id)
        entries_in_playlist = existing_playlist.get("entry", [])
        if isinstance(entries_in_playlist, dict):
            entries_in_playlist = [entries_in_playlist]
        existing_song_ids = {
            str(entry.get("id"))
            for entry in entries_in_playlist
            if entry.get("id")
        }
        if debug:
            print(
                f"[debug] Existing playlist contains {len(existing_song_ids)} unique song IDs",
                file=sys.stderr,
            )
    else:
        create_response = client.create_playlist(playlist_name, [])
        if isinstance(create_response, dict):
            created_playlist = create_response.get("playlist", {})
            playlist_id = str(created_playlist.get("id")) if isinstance(created_playlist, dict) else None
        else:
            created_playlist = create_response.find("playlist")
            playlist_id = created_playlist.attrib.get("id") if created_playlist is not None else None
        if not playlist_id:
            raise OpenSubsonicError("The OpenSubsonic server did not return an ID for the newly created playlist")
        if debug:
            print(
                f"[debug] Created empty playlist {playlist_name!r} "
                f"with ID {playlist_id!r}",
                file=sys.stderr,
            )

    for index, track in enumerate(entries, start=1):
        title = track.get("Name", "")
        artist = track.get("Artist") or track.get("Album Artist", "")
        search_started = time.perf_counter()
        cache_lookup_started = time.perf_counter()
        song_id, match_score, candidate_count = find_cached_song_index(track, cache_index)
        cache_lookup_elapsed = time.perf_counter() - cache_lookup_started
        track_elapsed = time.perf_counter() - search_started
        search_elapsed += track_elapsed
        if debug:
            print(
                f"[debug] Track {index}/{len(entries)} cache lookup "
                f"{cache_lookup_elapsed:.6f}s; candidates={candidate_count}; "
                f"score={match_score:.3f}",
                file=sys.stderr,
            )
        if song_id:
            if song_id in existing_song_ids:
                song_ids.append(song_id)
                already_present_count += 1
                print(
                    colorize(
                        f"[{index}/{len(entries)} {track_elapsed:.3f}s] "
                        f"already in playlist: {artist} - {title}",
                        use_color,
                        "yellow",
                    )
                )
            else:
                existing_song_ids.add(song_id)
                song_ids.append(song_id)
                added_count += 1
                pending_song_ids.append(song_id)
                if len(pending_song_ids) == batch_size:
                    client.add_songs(playlist_id, pending_song_ids)
                    if debug:
                        print(
                            f"[debug] Flushed batch of {len(pending_song_ids)} songs",
                            file=sys.stderr,
                        )
                    pending_song_ids = []
                print(
                    colorize(
                        f"[{index}/{len(entries)} {track_elapsed:.3f}s] "
                        f"matched and added: {artist} - {title}",
                        use_color,
                        "green",
                    )
                )
        else:
            unmatched.append(track)
            print(
                colorize(
                    f"[{index}/{len(entries)} {track_elapsed:.3f}s] "
                    f"unmatched: {artist} - {title}",
                    use_color,
                    "red",
                ),
                file=sys.stderr,
            )

    if pending_song_ids:
        client.add_songs(playlist_id, pending_song_ids)
        if debug:
            print(
                f"[debug] Flushed final batch of {len(pending_song_ids)} songs",
                file=sys.stderr,
            )

    missing_write_started = time.perf_counter()
    with missing_path.open("w", encoding="utf-8") as output:
        json.dump(json_safe(unmatched), output, ensure_ascii=False, indent=2)
    missing_write_elapsed = time.perf_counter() - missing_write_started
    if debug:
        print(
            f"[debug] Wrote {len(unmatched)} unmatched entries to {missing_path}",
            file=sys.stderr,
        )
        print(
            f"[debug] Missing-file write completed in {missing_write_elapsed:.3f}s",
            file=sys.stderr,
        )

    print(
        colorize(
            f"Updated playlist {playlist_name!r}: added {added_count} songs, "
            f"skipped {already_present_count} already-present matches; "
            f"{len(unmatched)} unmatched entries written to {missing_path}",
            use_color,
            "green",
        )
    )
    workflow_elapsed = time.perf_counter() - workflow_started
    print(colorize(
        f"Timing: XML {parse_elapsed:.3f}s; searches {search_elapsed:.3f}s "
        f"(avg {search_elapsed / len(entries) if entries else 0:.3f}s); "
        f"cache {cache_elapsed:.3f}s; cache-index {cache_index_elapsed:.3f}s; "
        f"missing file {missing_write_elapsed:.3f}s; total {workflow_elapsed:.3f}s",
        use_color,
        "cyan",
    ))
    if debug:
        for call_number, endpoint, elapsed, status in client.call_timings:
            print(
                f"[debug] Timing call {call_number}: {endpoint}.view "
                f"{elapsed:.3f}s [{status}]",
                file=sys.stderr,
            )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except OpenSubsonicError as exc:
        message = f"Error: {exc}"
        print(
            colorize(message, "--color" in sys.argv, "red"),
            file=sys.stderr,
        )
        raise SystemExit(1)
