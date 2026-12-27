#!/usr/bin/env python3
"""Queue new Trakt watchlist movies in Debridarr under a fixed release profile.

Configuration comes only from environment variables. The first run records the
current watchlist as a baseline and queues nothing; later polls queue only
movies added after that baseline. A movie leaves the pending set only when a
release satisfies the profile and Debridarr accepts it, so removals from the
watchlist never cancel a pending or completed movie.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from guessit import guessit

TRAKT_API = "https://api.trakt.tv"
HTTP_TIMEOUT = 30.0
TOKEN_REFRESH_MARGIN = 300.0

REQUIRED_ENV = (
    "TRAKT_CLIENT_ID",
    "TRAKT_CLIENT_SECRET",
    "TRAKT_REFRESH_TOKEN",
    "DEBRIDARR_URL",
    "DEBRIDARR_TOKEN",
)

RESOLUTION_RANK = {"2160p": 3, "1080p": 2, "720p": 1}
SOURCE_RANK = {"Ultra HD Blu-ray": 4, "Blu-ray": 4, "Web": 3, "HDTV": 1}
EXCLUDED_SOURCES = {"Camera", "HD Camera", "Telesync"}


def log(message: str) -> None:
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", flush=True)


@dataclass(frozen=True)
class Config:
    trakt_client_id: str
    trakt_client_secret: str
    trakt_refresh_token: str
    debridarr_url: str
    debridarr_token: str
    state_dir: Path
    poll_seconds: float
    max_size_bytes: int
    min_seeders: int
    retry_base_seconds: float
    retry_max_seconds: float
    dry_run: bool


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"error: {name} must be an integer") from None


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise SystemExit(f"error: {name} must be a number") from None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    lowered = raw.strip().lower()
    if lowered in ("true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    raise SystemExit(f"error: {name} must be a boolean")


def load_config() -> Config:
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        raise SystemExit(f"error: missing required env keys: {', '.join(missing)}")
    return Config(
        trakt_client_id=os.environ["TRAKT_CLIENT_ID"],
        trakt_client_secret=os.environ["TRAKT_CLIENT_SECRET"],
        trakt_refresh_token=os.environ["TRAKT_REFRESH_TOKEN"],
        debridarr_url=os.environ["DEBRIDARR_URL"].rstrip("/"),
        debridarr_token=os.environ["DEBRIDARR_TOKEN"],
        state_dir=Path(os.environ.get("STATE_DIR") or "/data"),
        poll_seconds=_env_float("POLL_SECONDS", 600.0),
        max_size_bytes=_env_int("MAX_SIZE_BYTES", 10_000_000_000),
        min_seeders=_env_int("MIN_SEEDERS", 3),
        retry_base_seconds=_env_float("RETRY_BASE_SECONDS", 21_600.0),
        retry_max_seconds=_env_float("RETRY_MAX_SECONDS", 86_400.0),
        dry_run=_env_bool("DRY_RUN", False),
    )


class State:
    def __init__(self, state_dir: Path) -> None:
        state_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(state_dir / "specto.db")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS movies (
                imdb_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0
            );
            """
        )
        self.db.commit()

    def meta_get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else None

    def meta_set(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.db.commit()

    def known(self, imdb_id: str) -> bool:
        row = self.db.execute("SELECT 1 FROM movies WHERE imdb_id = ?", (imdb_id,)).fetchone()
        return row is not None

    def add(self, imdb_id: str, title: str, status: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO movies (imdb_id, title, status) VALUES (?, ?, ?)",
            (imdb_id, title, status),
        )
        self.db.commit()

    def due_pending(self, now: float) -> list[tuple[str, str, int]]:
        rows = self.db.execute(
            "SELECT imdb_id, title, attempts FROM movies "
            "WHERE status = 'pending' AND next_attempt <= ? ORDER BY imdb_id",
            (now,),
        ).fetchall()
        return [(str(row[0]), str(row[1]), int(row[2])) for row in rows]

    def complete(self, imdb_id: str) -> None:
        self.db.execute("UPDATE movies SET status = 'completed' WHERE imdb_id = ?", (imdb_id,))
        self.db.commit()

    def reschedule(self, imdb_id: str, attempts: int, next_attempt: float) -> None:
        self.db.execute(
            "UPDATE movies SET attempts = ?, next_attempt = ? WHERE imdb_id = ?",
            (attempts, next_attempt, imdb_id),
        )
        self.db.commit()


def http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, str]]:
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url,
        data=body,
        headers={"User-Agent": "specto", **headers},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
        raw = response.read()
        data = json.loads(raw) if raw else None
        return data, {key.lower(): value for key, value in response.headers.items()}


class Trakt:
    def __init__(self, config: Config, state: State) -> None:
        self.config = config
        self.state = state

    def _headers(self, access_token: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "trakt-api-version": "2",
            "trakt-api-key": self.config.trakt_client_id,
            "Authorization": f"Bearer {access_token}",
        }

    def _refresh(self) -> str:
        refresh_token = self.state.meta_get("trakt_refresh_token") or (
            self.config.trakt_refresh_token
        )
        data, _ = http_json(
            "POST",
            f"{TRAKT_API}/oauth/token",
            {"Content-Type": "application/json"},
            {
                "refresh_token": refresh_token,
                "client_id": self.config.trakt_client_id,
                "client_secret": self.config.trakt_client_secret,
                "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                "grant_type": "refresh_token",
            },
        )
        access_token = str(data["access_token"])
        # Trakt rotates the refresh token on every refresh and access tokens
        # expire in 24h: persist both at once, state wins over the env seed.
        self.state.meta_set("trakt_access_token", access_token)
        self.state.meta_set("trakt_refresh_token", str(data["refresh_token"]))
        expires_at = time.time() + float(data.get("expires_in", 86_400))
        self.state.meta_set("trakt_expires_at", str(expires_at))
        log("trakt token refreshed")
        return access_token

    def _access_token(self, force_refresh: bool = False) -> str:
        stored = self.state.meta_get("trakt_access_token")
        expires_raw = self.state.meta_get("trakt_expires_at")
        expires_at = float(expires_raw) if expires_raw else 0.0
        if stored and not force_refresh and expires_at - time.time() > TOKEN_REFRESH_MARGIN:
            return stored
        return self._refresh()

    def watchlist_movies(self) -> list[tuple[str, str]]:
        movies: list[tuple[str, str]] = []
        page = 1
        while True:
            query = urllib.parse.urlencode({"page": page, "limit": 250})
            url = f"{TRAKT_API}/sync/watchlist/movies?{query}"
            try:
                data, headers = http_json("GET", url, self._headers(self._access_token()))
            except urllib.error.HTTPError as error:
                if error.code != 401:
                    raise
                data, headers = http_json(
                    "GET", url, self._headers(self._access_token(force_refresh=True))
                )
            for item in data or []:
                movie = item.get("movie") or {}
                imdb_id = (movie.get("ids") or {}).get("imdb")
                title = str(movie.get("title") or imdb_id or "unknown")
                if imdb_id:
                    movies.append((str(imdb_id), title))
                else:
                    log(f"watchlist movie without imdb id skipped: {title}")
            page_count = int(headers.get("x-pagination-page-count", "1"))
            if page >= page_count:
                return movies
            page += 1


@dataclass(frozen=True)
class Release:
    title: str
    size: int
    seeders: int
    source: dict[str, str]
    rank: tuple[int, int, int, int]


def _values(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value] if value else []


def parse_release(item: dict[str, Any]) -> Release | None:
    source: dict[str, str] = {}
    if item.get("magnetUrl"):
        source["magnet"] = str(item["magnetUrl"])
    elif item.get("infoHash"):
        source["infoHash"] = str(item["infoHash"])
    elif item.get("downloadUrl"):
        source["downloadUrl"] = str(item["downloadUrl"])
    else:
        return None
    title = str(item.get("title") or "")
    guess = guessit(title)
    if "it" not in {str(language) for language in _values(guess.get("language"))}:
        return None
    source_name = str(guess.get("source") or "")
    if source_name in EXCLUDED_SOURCES:
        return None
    other = {str(value) for value in _values(guess.get("other"))}
    resolution = RESOLUTION_RANK.get(
        str(guess.get("screen_size") or ""), 3 if source_name == "Ultra HD Blu-ray" else 0
    )
    if "Remux" in other:
        quality = 5
    elif source_name == "Web" and "Rip" in other:
        quality = 2
    else:
        quality = SOURCE_RANK.get(source_name, 0)
    size = int(item.get("size") or 0)
    seeders = int(item.get("seeders") or 0)
    return Release(title, size, seeders, source, (resolution, quality, size, seeders))


def select_release(items: list[dict[str, Any]], config: Config) -> Release | None:
    candidates = []
    for item in items:
        release = parse_release(item)
        if release is None:
            continue
        if not (0 < release.size <= config.max_size_bytes):
            continue
        if release.seeders < config.min_seeders:
            continue
        candidates.append(release)
    if not candidates:
        return None
    return max(candidates, key=lambda release: release.rank)


class Debridarr:
    def __init__(self, config: Config) -> None:
        self.config = config

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.debridarr_token}",
        }

    def discover(self, imdb_id: str) -> list[dict[str, Any]]:
        query = urllib.parse.urlencode({"type": "movie", "imdbId": imdb_id, "limit": 100})
        data, _ = http_json(
            "GET", f"{self.config.debridarr_url}/api/v1/discover?{query}", self._headers()
        )
        releases = (data or {}).get("releases") or []
        return [item for item in releases if isinstance(item, dict)]

    def queue(self, imdb_id: str, release: Release) -> None:
        payload: dict[str, Any] = {
            **release.source,
            "media": {"imdbId": imdb_id, "type": "movie"},
        }
        headers = {**self._headers(), "Idempotency-Key": f"specto-{imdb_id}"}
        http_json("POST", f"{self.config.debridarr_url}/api/v1/transfers", headers, payload)


def backoff_delay(config: Config, attempts: int) -> float:
    return min(config.retry_base_seconds * (2.0 ** max(attempts - 1, 0)), config.retry_max_seconds)


def process_pending(config: Config, state: State, debridarr: Debridarr) -> None:
    for imdb_id, title, attempts in state.due_pending(time.time()):
        try:
            release = select_release(debridarr.discover(imdb_id), config)
            if release is None:
                raise LookupError("no release satisfies the profile")
            if config.dry_run:
                log(
                    f"dry-run {imdb_id} {title}: would queue {release.title} "
                    f"({release.size} bytes, {release.seeders} seeders)"
                )
                continue
            debridarr.queue(imdb_id, release)
        except Exception as error:  # noqa: BLE001 - one movie must not kill the loop
            attempts += 1
            delay = backoff_delay(config, attempts)
            state.reschedule(imdb_id, attempts, time.time() + delay)
            log(f"pending {imdb_id} {title}: {error}; retry in {int(delay)}s (attempt {attempts})")
        else:
            if not config.dry_run:
                state.complete(imdb_id)
                log(f"queued {imdb_id} {title}: {release.title}")


def poll_once(config: Config, state: State, trakt: Trakt, debridarr: Debridarr) -> None:
    movies = trakt.watchlist_movies()
    if state.meta_get("baseline_done") is None:
        for imdb_id, title in movies:
            state.add(imdb_id, title, "baseline")
        state.meta_set("baseline_done", datetime.now(UTC).isoformat())
        log(f"baseline recorded: {len(movies)} watchlist movies, nothing queued")
        return
    for imdb_id, title in movies:
        if not state.known(imdb_id):
            state.add(imdb_id, title, "pending")
            log(f"new watchlist movie {imdb_id} {title}")
    process_pending(config, state, debridarr)


def main() -> int:
    config = load_config()
    state = State(config.state_dir)
    trakt = Trakt(config, state)
    debridarr = Debridarr(config)
    log(
        f"specto started: poll {int(config.poll_seconds)}s, "
        f"max size {config.max_size_bytes}, min seeders {config.min_seeders}, "
        f"dry-run {config.dry_run}"
    )
    while True:
        try:
            poll_once(config, state, trakt, debridarr)
        except Exception as error:  # noqa: BLE001 - network errors must not kill the loop
            log(f"poll failed: {error}")
        (config.state_dir / "heartbeat").touch()
        time.sleep(config.poll_seconds)


if __name__ == "__main__":
    sys.exit(main())
