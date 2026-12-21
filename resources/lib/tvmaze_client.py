# -*- coding: utf-8 -*-
from __future__ import annotations

"""
tvmaze_client.py
================
Zero-auth REST client for the public TVMaze API (https://api.tvmaze.com).
Used as a supplementary metadata & air-date fallback provider for Orac Server
when TMDb / Trakt omit episode air dates, runtimes, overviews, titles, or stills.
"""

import html
import re
import sqlite3
import threading
import time
from collections import deque
from typing import Any

import requests

from resources.lib.log_utils import log, LOGDEBUG, LOGINFO, LOGWARNING
from resources.lib.db_utils import db_connect

TVMAZE_API_BASE = "https://api.tvmaze.com"
_RATE_LIMIT_MAX_REQUESTS = 18
_RATE_LIMIT_WINDOW_SECONDS = 10.0
_CACHE_TTL_SECONDS = 3600.0
_MAX_ID_CACHE_ENTRIES = 500
_MAX_EPISODES_CACHE_ENTRIES = 100
_MAX_CACHED_EPISODES_PER_SHOW = 500
_RE_BR_OR_P = re.compile(r"</p>\s*<p[^>]*>|<br\s*/?>", re.IGNORECASE)
_RE_HTML_TAGS = re.compile(r"<[^>]+>")
_RE_WHITESPACE = re.compile(r"\s+")

_client_lock = threading.Lock()
_singleton_client: TVMazeClient | None = None


def strip_html(text: str | None) -> str:
    """Strips HTML tags from TVMaze summaries and normalizes whitespace."""
    if not text or not isinstance(text, str):
        return ""
    cleaned = _RE_BR_OR_P.sub(" ", text)
    cleaned = _RE_HTML_TAGS.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = _RE_WHITESPACE.sub(" ", cleaned).strip()
    return cleaned


def _is_missing(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    return not val


class TVMazeClient:
    """
    Thread-safe, rate-limited HTTP client for TVMaze with in-memory TTL caching.
    No API key is required for public endpoints.
    """

    def __init__(self, timeout: float = 8.0, cache_ttl: float = _CACHE_TTL_SECONDS):
        self.base_url = TVMAZE_API_BASE
        self.timeout = timeout
        self.cache_ttl = cache_ttl

        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "OracServer/TVMazeClient"})

        self._rate_lock = threading.Lock()
        self._request_times: deque[float] = deque()

        self._cache_lock = threading.Lock()
        self._id_cache: dict[tuple, tuple[float, int | None]] = {}
        self._episodes_cache: dict[int, tuple[float, dict[tuple[int, int], dict]]] = {}

    def _prune_cache(self, cache_dict: dict, max_entries: int, now: float) -> None:
        """Evicts expired entries and trims oldest items (caller must hold self._cache_lock)."""
        expired_keys = [k for k, (ts, _) in cache_dict.items() if (now - ts) >= self.cache_ttl]
        for k in expired_keys:
            cache_dict.pop(k, None)
        while len(cache_dict) >= max_entries:
            oldest_key = min(cache_dict.items(), key=lambda item: item[1][0])[0]
            cache_dict.pop(oldest_key, None)

    def clear_cache(self) -> dict[str, int]:
        """Clears in-memory ID and episode caches to release RAM after batch jobs."""
        with self._cache_lock:
            id_count = len(self._id_cache)
            ep_count = len(self._episodes_cache)
            self._id_cache.clear()
            self._episodes_cache.clear()
        return {"id_cache_cleared": id_count, "episodes_cache_cleared": ep_count}

    def _wait_for_rate_limit(self) -> None:
        """Enforces <= 18 requests per rolling 10-second window (TVMaze allows 20/10s)."""
        with self._rate_lock:
            while True:
                now = time.monotonic()
                cutoff = now - _RATE_LIMIT_WINDOW_SECONDS
                while self._request_times and self._request_times[0] <= cutoff:
                    self._request_times.popleft()

                if len(self._request_times) < _RATE_LIMIT_MAX_REQUESTS:
                    self._request_times.append(now)
                    return

                sleep_for = _RATE_LIMIT_WINDOW_SECONDS - (now - self._request_times[0]) + 0.05
                if sleep_for > 0:
                    time.sleep(sleep_for)

    def _get_json(self, path: str, params: dict | None = None) -> Any:
        """Executes a GET request with rate limiting and 429 retry handling."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        max_attempts = 3  # initial try + up to 2 retries on 429

        for attempt in range(max_attempts):
            self._wait_for_rate_limit()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                log(f"[TVMaze] Request failed for {path}: {exc}", level=LOGWARNING)
                return None

            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError as exc:
                    log(f"[TVMaze] Invalid JSON from {path}: {exc}", level=LOGWARNING)
                    return None

            if resp.status_code == 404:
                log(f"[TVMaze] Resource not found (404): {path} params={params}", level=LOGDEBUG)
                return None

            if resp.status_code == 429:
                if attempt < max_attempts - 1:
                    retry_after_raw = resp.headers.get("Retry-After")
                    try:
                        wait_s = max(0.5, float(retry_after_raw)) if retry_after_raw else 2.0
                    except (TypeError, ValueError):
                        wait_s = 2.0
                    log(
                        f"[TVMaze] Rate limited (429) on {path}; retrying in {wait_s:.1f}s "
                        f"(attempt {attempt + 1}/{max_attempts - 1}).",
                        level=LOGWARNING,
                    )
                    time.sleep(wait_s)
                    continue
                log(f"[TVMaze] Rate limited (429) on {path}; retries exhausted.", level=LOGWARNING)
                return None

            log(
                f"[TVMaze] Unexpected HTTP {resp.status_code} for {path}: {resp.text[:120]}",
                level=LOGDEBUG,
            )
            return None

        return None

    def resolve_show_id(
        self,
        imdb_id: str | None = None,
        tvdb_id: str | int | None = None,
        title: str | None = None,
        year: int | str | None = None,
    ) -> int | None:
        """
        Resolves a TVMaze show ID using IMDb ID -> TVDB ID -> title/year search.
        Results are cached in memory for `self.cache_ttl` seconds.
        """
        imdb_clean = str(imdb_id).strip() if imdb_id else None
        tvdb_clean = str(tvdb_id).strip() if tvdb_id else None
        title_clean = str(title).strip() if title else None
        try:
            year_int = int(year) if year else None
        except (TypeError, ValueError):
            year_int = None

        if not imdb_clean and not tvdb_clean and not title_clean:
            return None

        cache_key = (
            imdb_clean.lower() if imdb_clean else None,
            tvdb_clean,
            title_clean.lower() if title_clean else None,
            year_int,
        )
        now = time.monotonic()
        with self._cache_lock:
            cached = self._id_cache.get(cache_key)
            if cached and (now - cached[0]) < self.cache_ttl:
                return cached[1]

        resolved_id: int | None = None
        resolved_via: str | None = None

        if imdb_clean:
            data = self._get_json("/lookup/shows", params={"imdb": imdb_clean})
            if isinstance(data, dict) and data.get("id"):
                resolved_id = int(data["id"])
                resolved_via = f"imdb={imdb_clean}"

        if resolved_id is None and tvdb_clean:
            data = self._get_json("/lookup/shows", params={"thetvdb": tvdb_clean})
            if isinstance(data, dict) and data.get("id"):
                resolved_id = int(data["id"])
                resolved_via = f"tvdb={tvdb_clean}"

        if resolved_id is None and title_clean:
            data = self._get_json("/singlesearch/shows", params={"q": title_clean})
            if isinstance(data, dict) and data.get("id"):
                if year_int is not None:
                    premiered = (data.get("premiered") or "")[:4]
                    if premiered.isdigit() and abs(int(premiered) - year_int) <= 1:
                        resolved_id = int(data["id"])
                        resolved_via = f"singlesearch({title_clean}, {year_int})"
                else:
                    show_name = (data.get("name") or "").strip().lower()
                    if show_name == title_clean.lower():
                        resolved_id = int(data["id"])
                        resolved_via = f"singlesearch({title_clean})"

        if resolved_id is not None:
            log(
                f"[TVMaze] Resolved show '{title_clean or imdb_clean or tvdb_clean}' -> "
                f"tvmaze_id={resolved_id} (via {resolved_via}).",
                level=LOGINFO,
            )

        with self._cache_lock:
            now_ts = time.monotonic()
            self._prune_cache(self._id_cache, _MAX_ID_CACHE_ENTRIES, now_ts)
            self._id_cache[cache_key] = (now_ts, resolved_id)

        return resolved_id

    def get_show_episodes(self, tvmaze_id: int) -> dict[tuple[int, int], dict]:
        """
        Fetches all episodes for a TVMaze show in a single API call and returns
        a normalized mapping keyed by `(season, episode_number)`.
        """
        if not tvmaze_id or int(tvmaze_id) <= 0:
            return {}
        tvmaze_id = int(tvmaze_id)

        now = time.monotonic()
        with self._cache_lock:
            cached = self._episodes_cache.get(tvmaze_id)
            if cached and (now - cached[0]) < self.cache_ttl:
                return cached[1]

        raw_episodes = self._get_json(f"/shows/{tvmaze_id}/episodes")
        if not isinstance(raw_episodes, list):
            return {}

        episodes_map: dict[tuple[int, int], dict] = {}
        for ep in raw_episodes:
            if not isinstance(ep, dict):
                continue
            season = ep.get("season")
            number = ep.get("number")
            if season is None or number is None:
                continue
            try:
                season_int = int(season)
                number_int = int(number)
            except (TypeError, ValueError):
                continue

            image = ep.get("image") or {}
            thumb_url = image.get("original") or image.get("medium") or None

            rating_obj = ep.get("rating") or {}
            try:
                rating_val = float(rating_obj.get("average") or 0.0)
            except (TypeError, ValueError):
                rating_val = 0.0

            try:
                runtime_val = int(ep.get("runtime") or 0)
            except (TypeError, ValueError):
                runtime_val = 0

            episodes_map[(season_int, number_int)] = {
                "tvmaze_episode_id": ep.get("id"),
                "season": season_int,
                "episode_number": number_int,
                "episode_title": (ep.get("name") or "").strip(),
                "episode_overview": strip_html(ep.get("summary")),
                "air_date": (ep.get("airdate") or "")[:10],
                "runtime": runtime_val,
                "rating": rating_val,
                "episode_thumbnail_path": thumb_url,
            }

        if len(episodes_map) <= _MAX_CACHED_EPISODES_PER_SHOW:
            with self._cache_lock:
                now_ts = time.monotonic()
                self._prune_cache(self._episodes_cache, _MAX_EPISODES_CACHE_ENTRIES, now_ts)
                self._episodes_cache[tvmaze_id] = (now_ts, episodes_map)
            log(f"[TVMaze] Fetched {len(episodes_map)} episode(s) for tvmaze_id={tvmaze_id}.", level=LOGDEBUG)
        else:
            log(
                f"[TVMaze] Fetched {len(episodes_map)} episode(s) for tvmaze_id={tvmaze_id} "
                f"(exceeds {_MAX_CACHED_EPISODES_PER_SHOW}; not cached in RAM).",
                level=LOGDEBUG,
            )
        return episodes_map

    def _persist_show_tvmaze_id(self, db_path: str, show_tmdb_id: int, tvmaze_id: int) -> None:
        """Persists resolved TVMaze ID (or -1 miss marker) onto shows.tvmaze_id."""
        if not db_path or not show_tmdb_id:
            return
        try:
            with db_connect(db_path, timeout=15) as conn:
                conn.execute(
                    "UPDATE shows SET tvmaze_id = ? WHERE show_tmdb_id = ?",
                    (int(tvmaze_id), int(show_tmdb_id)),
                )
                conn.commit()
        except sqlite3.OperationalError:
            # Column may not exist on older/unmigrated DBs; ignore safely.
            pass
        except Exception as exc:
            log(f"[TVMaze] Failed to persist tvmaze_id={tvmaze_id} for show={show_tmdb_id}: {exc}", level=LOGDEBUG)

    def get_episode_for_show(
        self,
        show_tmdb_id: int | None,
        season: int,
        episode_number: int,
        imdb_id: str | None = None,
        tvdb_id: str | int | None = None,
        title: str | None = None,
        year: int | str | None = None,
        cached_tvmaze_id: int | None = None,
        db_path: str | None = None,
    ) -> dict | None:
        """
        Resolves the show on TVMaze (using `cached_tvmaze_id` when available) and returns
        the normalized episode dict for `(season, episode_number)`, or None.
        """
        if cached_tvmaze_id == -1:
            return None

        if cached_tvmaze_id and int(cached_tvmaze_id) > 0:
            tvmaze_id = int(cached_tvmaze_id)
        else:
            tvmaze_id = self.resolve_show_id(
                imdb_id=imdb_id,
                tvdb_id=tvdb_id,
                title=title,
                year=year,
            )
            if db_path and show_tmdb_id:
                self._persist_show_tvmaze_id(db_path, show_tmdb_id, tvmaze_id if tvmaze_id else -1)

        if not tvmaze_id:
            return None

        episodes_map = self.get_show_episodes(tvmaze_id)
        try:
            return episodes_map.get((int(season), int(episode_number)))
        except (TypeError, ValueError):
            return None

    def enrich_show_episodes_in_memory(
        self,
        show_result: dict,
        db_path: str | None = None,
    ) -> int:
        """
        Backfills missing episode fields (`air_date`, `runtime`, `episode_overview`,
        `episode_title`, `rating`, `episode_thumbnail_path`) in `show_result` in-place.
        Never overwrites existing non-empty values. When `db_path` is provided, persists
        resolved `shows.tvmaze_id` and backfilled episode fields back to SQLite.
        """
        if not isinstance(show_result, dict):
            return 0

        cached_tvmaze_id = show_result.get("tvmaze_id")
        if cached_tvmaze_id == -1:
            return 0

        seasons = show_result.get("seasons") or []
        has_gaps = False
        for season_dict in seasons:
            for ep in season_dict.get("episodes") or []:
                if (
                    _is_missing(ep.get("air_date"))
                    or _is_missing(ep.get("runtime"))
                    or _is_missing(ep.get("episode_overview"))
                    or _is_missing(ep.get("episode_title"))
                    or _is_missing(ep.get("episode_thumbnail_path"))
                ):
                    has_gaps = True
                    break
            if has_gaps:
                break

        if not has_gaps:
            return 0

        show_tmdb_id = show_result.get("show_tmdb_id")
        if cached_tvmaze_id and int(cached_tvmaze_id) > 0:
            tvmaze_id = int(cached_tvmaze_id)
        else:
            tvmaze_id = self.resolve_show_id(
                imdb_id=show_result.get("imdb_id"),
                tvdb_id=show_result.get("tvdb_id"),
                title=show_result.get("title"),
                year=show_result.get("year"),
            )
            marker = tvmaze_id if tvmaze_id else -1
            show_result["tvmaze_id"] = marker
            if db_path and show_tmdb_id:
                self._persist_show_tvmaze_id(db_path, show_tmdb_id, marker)

        if not tvmaze_id:
            return 0

        episodes_map = self.get_show_episodes(tvmaze_id)
        if not episodes_map:
            return 0

        enriched_count = 0
        db_updates: list[tuple] = []

        for season_dict in seasons:
            season_num_fallback = season_dict.get("season")
            for ep in season_dict.get("episodes") or []:
                s_val = ep.get("season") if ep.get("season") is not None else season_num_fallback
                e_val = ep.get("episode_number")
                if s_val is None or e_val is None:
                    continue
                try:
                    tvm_ep = episodes_map.get((int(s_val), int(e_val)))
                except (TypeError, ValueError):
                    continue
                if not tvm_ep:
                    continue

                ep_changed = False

                if _is_missing(ep.get("air_date")) and not _is_missing(tvm_ep.get("air_date")):
                    ep["air_date"] = tvm_ep["air_date"]
                    if _is_missing(ep.get("first_aired")):
                        ep["first_aired"] = tvm_ep["air_date"]
                    ep_changed = True

                if _is_missing(ep.get("runtime")) and not _is_missing(tvm_ep.get("runtime")):
                    ep["runtime"] = tvm_ep["runtime"]
                    ep_changed = True

                if _is_missing(ep.get("episode_overview")) and not _is_missing(tvm_ep.get("episode_overview")):
                    ep["episode_overview"] = tvm_ep["episode_overview"]
                    if "overview" in ep and _is_missing(ep.get("overview")):
                        ep["overview"] = tvm_ep["episode_overview"]
                    ep_changed = True

                if _is_missing(ep.get("episode_title")) and not _is_missing(tvm_ep.get("episode_title")):
                    ep["episode_title"] = tvm_ep["episode_title"]
                    if "name" in ep and _is_missing(ep.get("name")):
                        ep["name"] = tvm_ep["episode_title"]
                    ep_changed = True

                if _is_missing(ep.get("rating")) and not _is_missing(tvm_ep.get("rating")):
                    ep["rating"] = tvm_ep["rating"]
                    ep_changed = True

                if _is_missing(ep.get("episode_thumbnail_path")) and not _is_missing(tvm_ep.get("episode_thumbnail_path")):
                    ep["episode_thumbnail_path"] = tvm_ep["episode_thumbnail_path"]
                    ep_changed = True

                if ep_changed:
                    enriched_count += 1
                    ep_tmdb_id = ep.get("tmdb_id")
                    if db_path and ep_tmdb_id is not None:
                        try:
                            ep_tmdb_int = int(ep_tmdb_id)
                        except (TypeError, ValueError):
                            ep_tmdb_int = None
                        if ep_tmdb_int is not None:
                            db_updates.append((
                                ep.get("air_date") or "",
                                ep.get("first_aired") or ep.get("air_date") or "",
                                ep.get("runtime") or 0,
                                ep.get("episode_overview") or "",
                                ep.get("episode_title") or "",
                                ep.get("rating") or 0.0,
                                ep.get("episode_thumbnail_path"),
                                ep_tmdb_int,
                            ))

        if db_path and db_updates:
            try:
                with db_connect(db_path, timeout=15) as conn:
                    conn.executemany(
                        """
                        UPDATE episodes
                        SET
                            air_date               = ?,
                            first_aired            = ?,
                            runtime                = ?,
                            episode_overview       = ?,
                            episode_title          = ?,
                            rating                 = ?,
                            episode_thumbnail_path = ?
                        WHERE tmdb_id = ?
                        """,
                        db_updates,
                    )
                    conn.commit()
                log(
                    f"[TVMaze] Backfilled {len(db_updates)} episode(s) on show TMDb {show_tmdb_id} "
                    f"(tvmaze_id={tvmaze_id}).",
                    level=LOGINFO,
                )
            except Exception as exc:
                log(f"[TVMaze] Failed persisting enriched episodes for show={show_tmdb_id}: {exc}", level=LOGWARNING)

        elif enriched_count > 0:
            log(
                f"[TVMaze] Enriched {enriched_count} episode(s) in-memory for show TMDb {show_tmdb_id} "
                f"(tvmaze_id={tvmaze_id}).",
                level=LOGINFO,
            )

        return enriched_count


def get_tvmaze_client() -> TVMazeClient:
    """Returns the shared module-level TVMazeClient singleton."""
    global _singleton_client
    with _client_lock:
        if _singleton_client is None:
            _singleton_client = TVMazeClient()
        return _singleton_client
