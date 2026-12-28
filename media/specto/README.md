# specto

Specto queues new Trakt watchlist movies in Debridarr. Specto reads all configuration from
environment variables. Specto parses release names with GuessIt.

The first run records the current watchlist as a baseline. Specto queues nothing on the first
run. Later polls queue only movies that enter the watchlist after the baseline. A removal from
the watchlist never cancels a pending or completed movie.

For each new movie, Specto searches Debridarr discovery by IMDb ID and Prowlarr by title and
year text. Public indexers often support text search only, so discovery by IMDb ID alone can
return nothing. Specto searches with the original Trakt title by default and with the Trakt
translation in the configured `LANGUAGE` as a fallback, because localized releases often
carry the localized title only. If the first round selects nothing, Specto repeats each
Prowlarr search with the configured language code appended to the query. A Prowlarr candidate
counts only when the parsed title matches one of the two titles and the parsed year matches
the Trakt year or is absent. Specto queues the best release that satisfies the profile. The
profile requires audio in the configured language, a size at or below the
cap, and a minimum seeder count. Specto excludes camera and telesync releases. A 503 from
Debridarr can be a false failure: the download starts while Debridarr still waits for the
torrent metadata, so Specto retries the same candidate after 30 and 60 seconds before it
moves on, and a duplicate queue never starts. If Debridarr rejects a candidate otherwise,
Specto tries the next candidate in rank order, at most five candidates per poll. If no
release satisfies the profile, or every candidate fails, Specto retries with exponential
backoff. Specto never queues a fallback release. When no candidate passes, Specto logs one
summary line with the candidate total, the duplicate count, and a count for each rejection
reason: title mismatch, year mismatch, language, size, seeders, excluded source, and no
source. A candidate that fails several checks counts under each reason it fails. Specto then
logs at most three near misses: releases in the configured language that fail one check only,
title, size, or seeders, with title, size, seeders, and indexer. Each queue request carries every field the
Debridarr transfer schema accepts: one source, the release name, the media identity, and
`queue`, so a full download cap queues the transfer instead of failing it.

## Configuration

| Env key               | Required | Default       | Meaning                                  |
| --------------------- | -------- | ------------- | ---------------------------------------- |
| `TRAKT_CLIENT_ID`     | yes      |               | Trakt API application client ID          |
| `TRAKT_REFRESH_TOKEN` | yes      |               | Trakt refresh token seed, first run only |
| `DEBRIDARR_URL`       | yes      |               | Debridarr base URL                       |
| `DEBRIDARR_TOKEN`     | yes      |               | Debridarr API token, read and write      |
| `PROWLARR_URL`        | yes      |               | Prowlarr base URL                        |
| `PROWLARR_API_KEY`    | yes      |               | Prowlarr API key                         |
| `LANGUAGE`            | yes      |               | Desired language code, for example `it`  |
| `STATE_DIR`           | no       | `/data`       | Directory for the SQLite state           |
| `POLL_SECONDS`        | no       | `600`         | Seconds between watchlist polls          |
| `MAX_SIZE_BYTES`      | no       | `10000000000` | Maximum release size in bytes            |
| `MIN_SEEDERS`         | no       | `3`           | Minimum seeders for a candidate release  |
| `RETRY_BASE_SECONDS`  | no       | `21600`       | First retry delay in seconds             |
| `RETRY_MAX_SECONDS`   | no       | `86400`       | Maximum retry delay in seconds           |
| `DRY_RUN`             | no       | `false`       | Log the choice, queue nothing            |

Specto exits with an error if a required key is missing. The error names the missing keys.
The error never prints a value.

Trakt rotates the refresh token at every refresh. Access tokens expire in 24 hours. Specto
stores the current tokens in the state and refreshes them before expiry. The stored tokens win
over the environment. `TRAKT_REFRESH_TOKEN` seeds the first run only. Keep `STATE_DIR` on a
persistent volume, or the next start needs a fresh seed token and records a new baseline.

## Trakt seed token

Create a Trakt API application. New applications are public clients and have no client
secret. Get a refresh token seed with the device flow. Request a device code with only the
client ID:

```bash
curl -s -X POST https://auth.trakt.tv/oauth/device/code \
  -H 'Content-Type: application/json' \
  -d '{"client_id":"..."}'
```

Approve the returned user code at the verification URL. Then exchange the device code:

```bash
curl -s -X POST https://auth.trakt.tv/oauth/device/token \
  -H 'Content-Type: application/json' \
  -d '{"code":"...","client_id":"..."}'
```

Use the returned refresh token as `TRAKT_REFRESH_TOKEN`. Specto refreshes against
`auth.trakt.tv` with only the client ID and the current refresh token.

## Run

```bash
docker run -d \
  -e TRAKT_CLIENT_ID=... \
  -e TRAKT_REFRESH_TOKEN=... \
  -e DEBRIDARR_URL=http://debridarr.example:7000 \
  -e DEBRIDARR_TOKEN=... \
  -e PROWLARR_URL=http://prowlarr.example:9696 \
  -e PROWLARR_API_KEY=... \
  -e LANGUAGE=it \
  -v specto-state:/data \
  ghcr.io/streambinder/specto:latest
```
