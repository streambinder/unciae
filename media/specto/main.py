#!/usr/bin/env python3
"""Queue new Trakt watchlist movies in Debridarr under a fixed release profile.

Candidates come from Debridarr discovery by IMDb ID and from a Prowlarr text
search by title and year, because public indexers often support text search
only and discovery by IMDb ID then returns nothing. The text search uses the
original Trakt title by default and the Trakt translation in the configured
language as a fallback, because localized releases often carry the localized
title only. The desired language comes from the environment, never from code.

Configuration comes only from environment variables. The first run records the
current watchlist as a baseline and queues nothing; later polls queue only
movies added after that baseline. A movie leaves the pending set only when a
release satisfies the profile and Debridarr accepts it, so removals from the
watchlist never cancel a pending or completed movie.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from guessit import guessit

TRAKT_API = "https://api.trakt.tv"
TRAKT_AUTH = "https://auth.trakt.tv"
HTTP_TIMEOUT = 30.0
TOKEN_REFRESH_MARGIN = 300.0
MAX_QUEUE_ATTEMPTS = 5
QUEUE_RETRY_DELAYS = (30.0, 60.0)

REQUIRED_ENV = (
    "TRAKT_CLIENT_ID",
    "TRAKT_REFRESH_TOKEN",
    "DEBRIDARR_URL",
    "DEBRIDARR_TOKEN",
    "PROWLARR_URL",
    "PROWLARR_API_KEY",
    "LANGUAGE",
)

ARTICLES = {"the", "a", "an"}

RESOLUTION_RANK = {"2160p": 3, "1080p": 2, "720p": 1}
SOURCE_RANK = {"Ultra HD Blu-ray": 4, "Blu-ray": 4, "Web": 3, "HDTV": 1}
EXCLUDED_SOURCES = {"Camera", "HD Camera", "Telesync"}


def log(message: str) -> None:
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", flush=True)


@dataclass(frozen=True)
class Config:
    trakt_client_id: str
    trakt_refresh_token: str
    debridarr_url: str
    debridarr_token: str
    prowlarr_url: str
    prowlarr_api_key: str
    language: str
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
    language = os.environ["LANGUAGE"].strip().lower()
    if not (2 <= len(language) <= 3 and language.isalpha()):
        raise SystemExit("error: LANGUAGE must be a two or three letter language code")
    return Config(
        trakt_client_id=os.environ["TRAKT_CLIENT_ID"],
        trakt_refresh_token=os.environ["TRAKT_REFRESH_TOKEN"],
        debridarr_url=os.environ["DEBRIDARR_URL"].rstrip("/"),
        debridarr_token=os.environ["DEBRIDARR_TOKEN"],
        prowlarr_url=os.environ["PROWLARR_URL"].rstrip("/"),
        prowlarr_api_key=os.environ["PROWLARR_API_KEY"],
        language=language,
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
                next_attempt REAL NOT NULL DEFAULT 0,
                year INTEGER,
                original_title TEXT,
                localized_title TEXT
            );
            """
        )
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(movies)")}
        if "year" not in columns:
            self.db.execute("ALTER TABLE movies ADD COLUMN year INTEGER")
        if "original_title" not in columns:
            self.db.execute("ALTER TABLE movies ADD COLUMN original_title TEXT")
        if "localized_title" not in columns:
            self.db.execute("ALTER TABLE movies ADD COLUMN localized_title TEXT")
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

    def add(
        self,
        imdb_id: str,
        title: str,
        status: str,
        year: int | None,
        original_title: str | None = None,
        localized_title: str | None = None,
    ) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO movies "
            "(imdb_id, title, status, year, original_title, localized_title) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (imdb_id, title, status, year, original_title, localized_title),
        )
        self.db.execute(
            "UPDATE movies SET year = ? WHERE imdb_id = ? AND year IS NULL",
            (year, imdb_id),
        )
        if original_title:
            self.set_original_title(imdb_id, original_title)
        if localized_title:
            self.set_localized_title(imdb_id, localized_title)
        self.db.commit()

    def set_original_title(self, imdb_id: str, original_title: str) -> None:
        self.db.execute(
            "UPDATE movies SET original_title = ? WHERE imdb_id = ? AND original_title IS NULL",
            (original_title, imdb_id),
        )
        self.db.commit()

    def set_localized_title(self, imdb_id: str, localized_title: str) -> None:
        self.db.execute(
            "UPDATE movies SET localized_title = ? WHERE imdb_id = ? AND localized_title IS NULL",
            (localized_title, imdb_id),
        )
        self.db.commit()

    def due_pending(
        self, now: float
    ) -> list[tuple[str, str, int, int | None, str | None, str | None]]:
        rows = self.db.execute(
            "SELECT imdb_id, title, attempts, year, original_title, localized_title "
            "FROM movies "
            "WHERE status = 'pending' AND next_attempt <= ? ORDER BY imdb_id",
            (now,),
        ).fetchall()
        return [
            (
                str(row[0]),
                str(row[1]),
                int(row[2]),
                int(row[3]) if row[3] else None,
                str(row[4]) if row[4] else None,
                str(row[5]) if row[5] else None,
            )
            for row in rows
        ]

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
            f"{TRAKT_AUTH}/oauth/token",
            {"Content-Type": "application/json"},
            {
                "refresh_token": refresh_token,
                "client_id": self.config.trakt_client_id,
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

    def _get(self, url: str) -> tuple[Any, dict[str, str]]:
        try:
            return http_json("GET", url, self._headers(self._access_token()))
        except urllib.error.HTTPError as error:
            if error.code != 401:
                raise
            return http_json("GET", url, self._headers(self._access_token(force_refresh=True)))

    def original_title(self, imdb_id: str) -> str | None:
        query = urllib.parse.urlencode({"extended": "full"})
        data, _ = self._get(f"{TRAKT_API}/movies/{imdb_id}?{query}")
        if isinstance(data, dict):
            title = str(data.get("original_title") or "").strip()
            if title:
                return title
        return None

    def localized_title(self, imdb_id: str) -> str | None:
        query = urllib.parse.urlencode({"language": self.config.language})
        data, _ = self._get(f"{TRAKT_API}/movies/{imdb_id}/translations?{query}")
        for item in data or []:
            if not isinstance(item, dict) or item.get("language") != self.config.language:
                continue
            title = str(item.get("title") or "").strip()
            if title:
                return title
        return None

    def watchlist_movies(self) -> list[tuple[str, str, int | None]]:
        movies: list[tuple[str, str, int | None]] = []
        page = 1
        while True:
            query = urllib.parse.urlencode({"page": page, "limit": 250})
            data, headers = self._get(f"{TRAKT_API}/sync/watchlist/movies?{query}")
            for item in data or []:
                movie = item.get("movie") or {}
                imdb_id = (movie.get("ids") or {}).get("imdb")
                title = str(movie.get("title") or imdb_id or "unknown")
                if imdb_id:
                    year = movie.get("year")
                    movies.append((str(imdb_id), title, int(year) if year else None))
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
    indexer: str
    source: dict[str, str]
    rank: tuple[int, int, int, int]


def _values(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value] if value else []


def normalize_title(title: str) -> str:
    # Release titles write a conjunction as "&", "and", "amp", or the HTML
    # entity "&amp;", while Trakt titles use one fixed form. Unescape first,
    # then map every form to "and" so the comparison keeps the conjunction
    # instead of dropping it: a title without one stays a different title.
    decomposed = unicodedata.normalize("NFKD", html.unescape(title))
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    words = "".join(
        char if char.isalnum() else " " for char in plain.lower().replace("&", " and ")
    ).split()
    words = ["and" if word == "amp" else word for word in words]
    if words and words[0] in ARTICLES:
        words = words[1:]
    return " ".join(words)


# Rejection reasons, in log order. A candidate can fail several profile
# checks at once and then counts under each reason it fails, so the reason
# counts can sum past the candidate total. Near misses are the exception:
# a near miss fails exactly one check, so the log names that one check.
REJECTION_REASONS = (
    "title mismatch",
    "year mismatch",
    "language",
    "size",
    "seeders",
    "excluded source",
    "no source",
)
NEAR_MISS_REASONS = {"title mismatch", "size", "seeders"}
MAX_NEAR_MISSES = 3


@dataclass(frozen=True)
class Candidate:
    item: dict[str, Any]
    # Discovery candidates arrive by IMDb ID and need no title check. Text
    # search candidates can be another movie, so the parsed title and year
    # must match the Trakt titles and year.
    check_title: bool


@dataclass
class Evaluation:
    releases: list[Release]
    counts: dict[str, int]
    near_misses: list[tuple[str, Release]]


def evaluate_candidates(
    candidates: list[Candidate], config: Config, titles: list[str], year: int | None
) -> Evaluation:
    wanted_titles = {normalize_title(title) for title in titles}
    counts = dict.fromkeys(REJECTION_REASONS, 0)
    releases: list[Release] = []
    near_misses: list[tuple[str, Release]] = []
    for candidate in candidates:
        item = candidate.item
        title = str(item.get("title") or "")
        size = int(item.get("size") or 0)
        seeders = int(item.get("seeders") or 0)
        indexer = str(item.get("indexer") or "unknown")
        guess = guessit(title)
        source_name = str(guess.get("source") or "")
        other = {str(value) for value in _values(guess.get("other"))}
        resolution = RESOLUTION_RANK.get(
            str(guess.get("screen_size") or ""),
            3 if source_name == "Ultra HD Blu-ray" else 0,
        )
        if "Remux" in other:
            quality = 5
        elif source_name == "Web" and "Rip" in other:
            quality = 2
        else:
            quality = SOURCE_RANK.get(source_name, 0)
        source: dict[str, str] = {}
        if item.get("magnetUrl"):
            source["magnet"] = str(item["magnetUrl"])
        elif item.get("infoHash"):
            source["infoHash"] = str(item["infoHash"])
        elif item.get("downloadUrl"):
            source["downloadUrl"] = str(item["downloadUrl"])
        release = Release(
            title, size, seeders, indexer, source, (resolution, quality, size, seeders)
        )
        reasons: list[str] = []
        if candidate.check_title:
            if normalize_title(str(guess.get("title") or "")) not in wanted_titles:
                reasons.append("title mismatch")
            guess_year = guess.get("year")
            if year is not None and guess_year and int(guess_year) != year:
                reasons.append("year mismatch")
        if config.language not in {str(language) for language in _values(guess.get("language"))}:
            reasons.append("language")
        if not (0 < size <= config.max_size_bytes):
            reasons.append("size")
        if seeders < config.min_seeders:
            reasons.append("seeders")
        if source_name in EXCLUDED_SOURCES:
            reasons.append("excluded source")
        if not source:
            reasons.append("no source")
        if not reasons:
            releases.append(release)
            continue
        for reason in reasons:
            counts[reason] += 1
        # A near miss has the configured language and fails one check only,
        # and that check is title, size, or seeders: the three failures a
        # profile change could rescue. The log shows the best seeded ones.
        if len(reasons) == 1 and reasons[0] in NEAR_MISS_REASONS:
            near_misses.append((reasons[0], release))
    near_misses.sort(key=lambda entry: (entry[1].seeders, -entry[1].size), reverse=True)
    return Evaluation(
        sorted(releases, key=lambda release: release.rank, reverse=True),
        counts,
        near_misses[:MAX_NEAR_MISSES],
    )


def log_rejections(imdb_id: str, total: int, duplicates: int, evaluation: Evaluation) -> None:
    # One summary line plus at most MAX_NEAR_MISSES examples, never one line
    # per rejected release: a popular title returns hundreds of candidates
    # and the counts carry the diagnosis.
    summary = ", ".join(f"{reason} {evaluation.counts[reason]}" for reason in REJECTION_REASONS)
    log(f"no candidate {imdb_id}: {total} candidates, {duplicates} duplicates, {summary}")
    for reason, release in evaluation.near_misses:
        log(
            f"near miss {imdb_id}: {release.title} "
            f"({release.size} bytes, {release.seeders} seeders, {release.indexer}) "
            f"rejected: {reason}"
        )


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
            "GET",
            f"{self.config.debridarr_url}/api/v1/discover?{query}",
            self._headers(),
        )
        releases = (data or {}).get("releases") or []
        return [item for item in releases if isinstance(item, dict)]

    def queue(self, imdb_id: str, release: Release) -> None:
        # Send every field the transfer schema accepts and specto knows:
        # exactly one source, the release name, the media identity, and
        # queue so a full active-download cap persists the transfer as
        # queued instead of failing it. The schema has no size, seeders,
        # or indexer field, and cachedOnly would reject uncached releases,
        # so none of those go in the payload. Debridarr rejects a name
        # over 300 characters or with control characters, so the release
        # title is cleaned to that shape first.
        name = "".join(char if char.isprintable() else " " for char in release.title).strip()[:300]
        payload: dict[str, Any] = {
            **release.source,
            "name": name,
            "media": {"imdbId": imdb_id, "type": "movie"},
            "queue": True,
        }
        # The key names the candidate, not only the movie: a failed queue
        # can leave a partial transfer behind, and the next candidate must
        # not collide with that partial transfer. A retry of the same
        # candidate keeps the same key and stays idempotent.
        candidate = hashlib.sha256(next(iter(release.source.values())).encode()).hexdigest()[:16]
        headers = {**self._headers(), "Idempotency-Key": f"specto-{imdb_id}-{candidate}"}
        http_json("POST", f"{self.config.debridarr_url}/api/v1/transfers", headers, payload)


class Prowlarr:
    def __init__(self, config: Config) -> None:
        self.config = config

    def search(self, query: str) -> list[dict[str, Any]]:
        params = urllib.parse.urlencode({"query": query, "type": "search", "categories": 2000})
        data, _ = http_json(
            "GET",
            f"{self.config.prowlarr_url}/api/v1/search?{params}",
            {"X-Api-Key": self.config.prowlarr_api_key},
        )
        return [item for item in data or [] if isinstance(item, dict)]


def find_releases(
    config: Config,
    debridarr: Debridarr,
    prowlarr: Prowlarr,
    imdb_id: str,
    titles: list[str],
    year: int | None,
) -> list[Release]:
    candidates: list[Candidate] = []
    seen: set[str] = set()
    duplicates = 0

    def collect(items: list[dict[str, Any]], check_title: bool) -> None:
        nonlocal duplicates
        for item in items:
            key = str(
                item.get("infoHash")
                or item.get("magnetUrl")
                or item.get("downloadUrl")
                or f"{item.get('title')}:{item.get('size')}"
            ).lower()
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            candidates.append(Candidate(item, check_title))

    errors: list[Exception] = []
    try:
        collect(debridarr.discover(imdb_id), check_title=False)
    except Exception as error:  # noqa: BLE001 - the other source may still succeed
        errors.append(error)
    evaluation = evaluate_candidates(candidates, config, titles, year)
    if evaluation.releases:
        return evaluation.releases
    unique_titles = list({normalize_title(title): title for title in titles if title}.values())
    base_queries = [f"{title} {year}" if year else title for title in unique_titles]
    # A second round with the configured language code runs only when the
    # first round selects nothing: it surfaces localized releases that rank
    # below the generic results. The token is the env code uppercased, with
    # no language-specific mapping in code.
    rescue = config.language.upper()
    for query in (*base_queries, *(f"{base} {rescue}" for base in base_queries)):
        try:
            found = prowlarr.search(query)
        except Exception as error:  # noqa: BLE001 - pending backoff handles it
            errors.append(error)
            break
        collect(found, check_title=True)
        evaluation = evaluate_candidates(candidates, config, unique_titles, year)
        if evaluation.releases:
            return evaluation.releases
    # No candidate passed: one summary line says which profile check killed
    # the field, with near-miss examples, before the pending backoff line.
    log_rejections(imdb_id, len(candidates), duplicates, evaluation)
    if errors:
        raise errors[0]
    return []


def queue_candidates(
    debridarr: Debridarr,
    imdb_id: str,
    releases: list[Release],
    sleep: Callable[[float], None] = time.sleep,
    heartbeat: Path | None = None,
) -> Release:
    """Queue the first candidate Debridarr accepts.

    A 503 from the transfer endpoint can be a false failure: Debridarr
    submits the torrent, checks for metadata at once, and answers 503
    when the metadata has not arrived yet, while the download starts and
    recovery completes it in the background. Moving to the next candidate
    then queues a duplicate of the same movie, so a 503 retries the same
    candidate after QUEUE_RETRY_DELAYS, with the same idempotency key,
    before the queue moves on. Other failures say nothing about the next
    candidate, so the queue tries candidates in rank order at once, at
    most MAX_QUEUE_ATTEMPTS per poll, and only then gives up to backoff.

    The worst case blocks one poll for the sum of the delays times the
    candidate cap, 450 seconds with the current constants. The loop is
    single threaded, so polls never overlap and the next poll only starts
    late. The heartbeat is touched before each wait, so the healthcheck
    does not expire while the queue waits.
    """
    last_error: Exception | None = None
    for release in releases[:MAX_QUEUE_ATTEMPTS]:
        log(
            f"queueing {imdb_id}: {release.title} "
            f"({release.size} bytes, {release.seeders} seeders, {release.indexer})"
        )
        for attempt, delay in enumerate((*QUEUE_RETRY_DELAYS, None), start=1):
            try:
                debridarr.queue(imdb_id, release)
            except Exception as error:  # noqa: BLE001 - retry or next candidate
                last_error = error
                status = (
                    f"HTTP {error.code}"
                    if isinstance(error, urllib.error.HTTPError)
                    else str(error)
                )
                if (
                    delay is not None
                    and isinstance(error, urllib.error.HTTPError)
                    and error.code == 503
                ):
                    log(
                        f"queue retry {imdb_id}: {release.title}: {status}, "
                        f"same candidate in {int(delay)}s "
                        f"(attempt {attempt} of {len(QUEUE_RETRY_DELAYS) + 1})"
                    )
                    if heartbeat is not None:
                        heartbeat.touch()
                    sleep(delay)
                    continue
                log(f"queue failed {imdb_id}: {release.title}: {status}")
                break
            else:
                return release
    raise last_error or LookupError("no release satisfies the profile")


def backoff_delay(config: Config, attempts: int) -> float:
    return min(
        config.retry_base_seconds * (2.0 ** max(attempts - 1, 0)),
        config.retry_max_seconds,
    )


def process_pending(
    config: Config, state: State, trakt: Trakt, debridarr: Debridarr, prowlarr: Prowlarr
) -> None:
    for (
        imdb_id,
        title,
        attempts,
        year,
        original_title,
        localized_title,
    ) in state.due_pending(time.time()):
        # The original title is the default search title and the localized
        # title in the configured language is the fallback. Pending rows
        # from before either existed, or a failed first fetch, retry the
        # lookups here. A failure degrades to the titles already known and
        # never blocks the search.
        if original_title is None:
            try:
                original_title = trakt.original_title(imdb_id)
            except Exception as error:  # noqa: BLE001 - degrade to known titles
                log(f"original title lookup failed {imdb_id} {title}: {error}")
            if original_title:
                state.set_original_title(imdb_id, original_title)
        if localized_title is None:
            try:
                localized_title = trakt.localized_title(imdb_id)
            except Exception as error:  # noqa: BLE001 - degrade to known titles
                log(f"localized title lookup failed {imdb_id} {title}: {error}")
            if localized_title:
                state.set_localized_title(imdb_id, localized_title)
        titles = [original_title or title]
        if localized_title:
            titles.append(localized_title)
        try:
            releases = find_releases(config, debridarr, prowlarr, imdb_id, titles, year)
            if not releases:
                raise LookupError("no release satisfies the profile")
            release = releases[0]
            if config.dry_run:
                log(
                    f"dry-run {imdb_id} {title}: would queue {release.title} "
                    f"({release.size} bytes, {release.seeders} seeders, {release.indexer})"
                )
                continue
            release = queue_candidates(
                debridarr, imdb_id, releases, heartbeat=config.state_dir / "heartbeat"
            )
        except Exception as error:  # noqa: BLE001 - one movie must not kill the loop
            attempts += 1
            delay = backoff_delay(config, attempts)
            state.reschedule(imdb_id, attempts, time.time() + delay)
            log(f"pending {imdb_id} {title}: {error}; retry in {int(delay)}s (attempt {attempts})")
        else:
            if not config.dry_run:
                state.complete(imdb_id)
                log(f"queued {imdb_id} {title}: {release.title}")


def poll_once(
    config: Config, state: State, trakt: Trakt, debridarr: Debridarr, prowlarr: Prowlarr
) -> None:
    movies = trakt.watchlist_movies()
    if state.meta_get("baseline_done") is None:
        for imdb_id, title, year in movies:
            state.add(imdb_id, title, "baseline", year)
        state.meta_set("baseline_done", datetime.now(UTC).isoformat())
        log(f"baseline recorded: {len(movies)} watchlist movies, nothing queued")
        return
    for imdb_id, title, year in movies:
        if not state.known(imdb_id):
            state.add(imdb_id, title, "pending", year)
            log(f"new watchlist movie {imdb_id} {title}")
        else:
            state.add(imdb_id, title, "pending", year)
    process_pending(config, state, trakt, debridarr, prowlarr)


def main() -> int:
    config = load_config()
    state = State(config.state_dir)
    trakt = Trakt(config, state)
    debridarr = Debridarr(config)
    prowlarr = Prowlarr(config)
    log(
        f"specto started: poll {int(config.poll_seconds)}s, "
        f"language {config.language}, max size {config.max_size_bytes}, "
        f"min seeders {config.min_seeders}, "
        f"dry-run {config.dry_run}"
    )
    while True:
        try:
            poll_once(config, state, trakt, debridarr, prowlarr)
        except Exception as error:  # noqa: BLE001 - network errors must not kill the loop
            log(f"poll failed: {error}")
        (config.state_dir / "heartbeat").touch()
        time.sleep(config.poll_seconds)


if __name__ == "__main__":
    sys.exit(main())
