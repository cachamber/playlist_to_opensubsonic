# playlist-to-navidrome

A dependency-free command line utility that imports an iTunes/Apple XML playlist into Navidrome through the OpenSubsonic API.

## Install

Python 3.8 or newer is required.

```bash
chmod +x playlist_to_navidrome.py
```

## Usage

```bash
./playlist_to_navidrome.py "Chambers Music-Playlist.xml" \
  --server https://music.example.com \
  --username alice \
  --prompt-password
```

By default:

- the new Navidrome playlist is named from the XML filename stem
- the first Apple playlist in the file is imported
- unmatched tracks are written to `Chambers Music-Playlist.missing.json`

Use `--name` to choose another playlist name, `--source-playlist` to select a named source playlist, and `--missing-file` to choose the unmatched output file.

Use `--debug` to show detailed parsing, authentication, API request, response, and song-matching diagnostics. Debug output is written to stderr. API keys, passwords, salts, and authentication tokens are redacted.

Use `--color` to enable ANSI colors for progress, match status, unmatched entries, timing, and final results.

The normal output includes elapsed time for each track search and a timing summary for XML parsing, searches, unmatched-file writing, and the complete run. With `--debug`, each API call is also listed with its HTTP round-trip duration and status.

```bash
./playlist_to_navidrome.py "Chambers Music-Playlist.xml" \
  --server https://music.example.com \
  --api-key "$NAVIDROME_API_KEY" \
  --name "Chambers Music" \
  --source-playlist "Chambers Music" \
  --missing-file unmatched.json
```

For password authentication, `--password` is supported, but `--prompt-password` is safer because it avoids shell history.

The utility can also read these environment variables:

- `NAVIDROME_URL`
- `NAVIDROME_USERNAME`
- `NAVIDROME_PASSWORD`
- `NAVIDROME_API_KEY`
- `NAVIDROME_DEBUG=true`

## Matching

The utility searches Navidrome using the track title and artist, then requires close title and artist matches. Unmatched entries are saved as JSON with their original iTunes track fields.

Before importing, the utility looks for an existing Navidrome playlist with the destination name. If found, it loads its current songs and skips XML entries that resolve to a song already in that playlist. Otherwise, it creates an empty destination playlist. Each newly matched song is added immediately with `updatePlaylist`; songs are not submitted as one large batch.
