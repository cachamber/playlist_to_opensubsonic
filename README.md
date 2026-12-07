# playlist-to-opensubsonic

A dependency-free command line utility that imports an iTunes/Apple XML playlist into any server that supports the OpenSubsonic API.

## Install

Python 3.8 or newer is required.

```bash
chmod +x playlist_to_opensubsonic.py
```

## Usage

```bash
./playlist_to_opensubsonic.py "My-Playlist.xml" \
  --server https://music.example.com \
  --username alice \
  --prompt-password
```

By default:

- the new OpenSubsonic playlist is named from the XML filename stem
- the first Apple playlist in the file is imported
- unmatched tracks are written to `My-Playlist.missing.json`

Use `--name` to choose another playlist name, `--source-playlist` to select a named source playlist, and `--missing-file` to choose the unmatched output file.

Use `--debug` to show detailed parsing, authentication, API request, response, and song-matching diagnostics. Debug output is written to stderr. API keys, passwords, salts, and authentication tokens are redacted.

Use `--color` to enable ANSI colors for progress, match status, unmatched entries, timing, and final results.

The normal output includes elapsed time for each track search and a timing summary for XML parsing, searches, unmatched-file writing, and the complete run. With `--debug`, each API call is also listed with its HTTP round-trip duration and status.

```bash
./playlist_to_opensubsonic.py "My-Playlist.xml" \
  --server https://music.example.com \
  --api-key "$OPENSUBSONIC_API_KEY" \
  --name "My OpenSubsonic Playlist" \
  --source-playlist "My Source Playlist" \
  --missing-file unmatched.json
```

For password authentication, `--password` is supported, but `--prompt-password` is safer because it avoids shell history.

The utility can also read these environment variables:

- `OPENSUBSONIC_URL`
- `OPENSUBSONIC_USERNAME`
- `OPENSUBSONIC_PASSWORD`
- `OPENSUBSONIC_API_KEY`
- `OPENSUBSONIC_DEBUG=true`

## Configuration file

By default, the tool reads `playlist_to_opensubsonic.json` when it exists (override with `--config`).
CLI arguments take priority over environment variables, and environment variables take priority over config file values.

Supported config keys include:

- `server`
- `username`
- `password`
- `api_key`
- `debug`
- `page_size` (initial cache page size for `search3` when building/updating the song cache)
- `batch_size` (songs per `updatePlaylist` request while importing; default `50`)

Example:

```json
{
  "server": "https://music.example.com",
  "api_key": "your-api-key",
  "page_size": 5000,
  "batch_size": 50
}
```

## Matching

The utility searches the OpenSubsonic server using the track title and artist, then requires close title and artist matches. Unmatched entries are saved as JSON with their original iTunes track fields.

When matching, year/remaster suffixes such as `(2017 Remaster)` or `[2017 Remastered]` are removed from titles. The original title remains unchanged in unmatched JSON output.

Before importing, the utility looks for an existing OpenSubsonic playlist with the destination name. If found, it loads its current songs and skips XML entries that resolve to a song already in that playlist. Otherwise, it creates an empty destination playlist. Newly matched songs are submitted in batches using `batch_size` (default `50`) with `updatePlaylist`.

Normal imports use `opensubsonic-song-cache.json` for matching and do not make a search call for each track. If the cache is missing, the utility builds it automatically on the first run. Refresh the server cache explicitly:

Cache pagination starts with `songCount=page_size` from config (default `10000`). When the server returns fewer songs than requested or rejects a page as too large, the utility lowers the page size and continues.

```bash
./playlist_to_opensubsonic.py "My-Playlist.xml" \
  --server https://music.example.com \
  --username alice \
  --prompt-password \
  --update-cache
```

To refresh the cache without parsing or importing a playlist, omit the XML file:

```bash
./playlist_to_opensubsonic.py \
  --server https://music.example.com \
  --username alice \
  --prompt-password \
  --update-cache
```

Use `--cache-file` to store or select a different cache. The cache is server-specific; it must belong to the configured OpenSubsonic URL.

`--debug` reports cache-index build time, each cache lookup's duration and candidate count, and the duration of every API call. This separates local matching cost from playlist lookup and update round trips.
