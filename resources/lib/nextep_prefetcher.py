"""
Background Next Episodes Auto-Prefetcher for Orac Server.

Monitors the user's Next Episodes queue, scrapes and caches qualifying Debrid
sources (>= configured min quality, no max quality cap), queues local downloads
within a configurable total GB storage cap, and deletes watched auto-prefetched
episodes cleanly without ever touching manual downloads (auto_prefetch=0).
"""
import asyncio
import gc
import json
import threading
import time
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from resources.lib.config_handler import (
    get_config_value,
    get_trakt_user,
    update_config_values,
)
from resources.lib.debrid_resolver import get_quality_rank
from resources.lib.episodes_handler import get_next_episodes
from resources.lib.log_utils import LOGDEBUG, LOGERROR, LOGINFO, LOGWARNING, log
from resources.lib.scrape_handler import handle_scrape_request, is_dv_only_source

PREFETCH_SWEEP_INTERVAL_SECONDS = 900  # 15 minutes
PREFETCH_STARTUP_DELAY_SECONDS = 15
PREFETCH_NO_MATCH_BACKOFF_SECONDS = (3600, 10800, 21600)  # 1h, 3h, 6h

MIN_QUALITY_CHOICES = {
    "any": 0,
    "720p": 2,
    "1080p": 3,
    "4k": 4,
}


def _min_quality_rank(min_quality: str) -> int:
    key = str(min_quality or "1080p").strip().lower()
    return MIN_QUALITY_CHOICES.get(key, 3)


def _normalize_min_quality(value: Any) -> str:
    key = str(value or "1080p").strip().lower()
    return key if key in MIN_QUALITY_CHOICES else "1080p"


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def get_prefetch_config(config_db_path: str) -> Dict[str, Any]:
    """Reads Next Episodes Auto-Prefetch settings from config.db."""
    enabled = _parse_bool(get_config_value("nextep_prefetch_enabled", config_db_path, "false"), False)
    min_quality = _normalize_min_quality(
        get_config_value("nextep_prefetch_min_quality", config_db_path, "1080p")
    )
    raw_cap = get_config_value("nextep_prefetch_max_gb", config_db_path, "50")
    try:
        max_gb = max(0.0, float(raw_cap))
    except (ValueError, TypeError):
        max_gb = 50.0
    auto_delete_watched = _parse_bool(
        get_config_value("nextep_prefetch_auto_delete_watched", config_db_path, "true"),
        True,
    )
    keep_in_cloud = _parse_bool(
        get_config_value("nextep_prefetch_keep_in_cloud", config_db_path, "true"),
        True,
    )
    allow_dv_only = _parse_bool(
        get_config_value("nextep_prefetch_allow_dv_only", config_db_path, "true"),
        True,
    )
    return {
        "enabled": enabled,
        "min_quality": min_quality,
        "max_gb": max_gb,
        "auto_delete_watched": auto_delete_watched,
        "keep_in_cloud": keep_in_cloud,
        "allow_dv_only": allow_dv_only,
    }


def save_prefetch_config(data: Dict[str, Any], config_db_path: str) -> Dict[str, Any]:
    """Validates and persists Next Episodes Auto-Prefetch settings to config.db."""
    current = get_prefetch_config(config_db_path)
    enabled = _parse_bool(data.get("enabled"), current["enabled"]) if "enabled" in data else current["enabled"]
    min_quality = (
        _normalize_min_quality(data.get("min_quality"))
        if "min_quality" in data
        else current["min_quality"]
    )
    if "max_gb" in data:
        try:
            max_gb = max(0.0, float(data["max_gb"]))
        except (ValueError, TypeError):
            max_gb = current["max_gb"]
    else:
        max_gb = current["max_gb"]
    auto_delete_watched = (
        _parse_bool(data.get("auto_delete_watched"), current["auto_delete_watched"])
        if "auto_delete_watched" in data
        else current["auto_delete_watched"]
    )
    keep_in_cloud = (
        _parse_bool(data.get("keep_in_cloud"), current["keep_in_cloud"])
        if "keep_in_cloud" in data
        else current["keep_in_cloud"]
    )
    allow_dv_only = (
        _parse_bool(data.get("allow_dv_only"), current["allow_dv_only"])
        if "allow_dv_only" in data
        else current["allow_dv_only"]
    )

    updates = {
        "nextep_prefetch_enabled": "true" if enabled else "false",
        "nextep_prefetch_min_quality": min_quality,
        "nextep_prefetch_max_gb": str(round(max_gb, 2)).rstrip("0").rstrip(".") if max_gb > 0 else "0",
        "nextep_prefetch_auto_delete_watched": "true" if auto_delete_watched else "false",
        "nextep_prefetch_keep_in_cloud": "true" if keep_in_cloud else "false",
        "nextep_prefetch_allow_dv_only": "true" if allow_dv_only else "false",
    }
    update_config_values(updates, config_db_path)
    return get_prefetch_config(config_db_path)


def _estimate_size_bytes(source: Dict[str, Any]) -> int:
    raw = source.get("size")
    try:
        val = float(raw or 0)
    except (ValueError, TypeError):
        return 0
    if val <= 0:
        return 0
    # Scrapers report torrent size in GB (e.g. 2.45 GB); guard against raw byte counts
    if val < 100000:
        return int(val * (1024 ** 3))
    return int(val)


def _is_future_air_date(air_date: Any) -> bool:
    if not air_date:
        return False
    try:
        parsed = date.fromisoformat(str(air_date).strip()[:10])
        return parsed > date.today()
    except (ValueError, TypeError):
        return False


def _select_best_prefetch_source(
    results: List[Dict[str, Any]],
    min_quality: str,
    remaining_bytes: Optional[int] = None,
    allow_dv_only: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Selects the highest-ranked cached Debrid (or direct) source whose quality
    meets or exceeds `min_quality` (no max quality cap) and fits in `remaining_bytes`.
    """
    if not results:
        return None
    min_rank = _min_quality_rank(min_quality)

    for item in results:
        if not isinstance(item, dict):
            continue
        if item.get("is_local") or item.get("provider") == "orac_local":
            continue
        if not allow_dv_only and is_dv_only_source(item):
            continue

        debrid_provider = item.get("debrid") or item.get("cache_provider")
        has_direct_url = bool(item.get("stream_url"))
        if not has_direct_url:
            if not debrid_provider or str(debrid_provider).strip().lower() == "uncached":
                continue
            if not (item.get("url") or item.get("magnet") or item.get("hash")):
                continue

        q_rank = item.get("quality_rank")
        if q_rank is None:
            q_rank = get_quality_rank(item.get("quality"))
        try:
            q_rank = int(q_rank)
        except (ValueError, TypeError):
            q_rank = 1

        if q_rank < min_rank:
            continue

        est_bytes = _estimate_size_bytes(item)
        if remaining_bytes is not None and est_bytes > 0 and est_bytes > remaining_bytes:
            continue

        return item

    return None


class NextEpisodePrefetcher:
    """Periodic & event-driven worker that prefetches upcoming Next Episodes."""

    def __init__(self, app_state: Any):
        self.app_state = app_state
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._sweep_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._debounce_timer: Optional[threading.Timer] = None
        self._thread: Optional[threading.Thread] = None
        self._state: Dict[str, Any] = {
            "running": False,
            "last_run_at": None,
            "last_result": None,
            "last_error": None,
        }
        self._no_match_backoff: Dict[Tuple[int, int, int], Tuple[float, int]] = {}
        self._last_backoff_cfg: Optional[Tuple[str, int]] = None

    def _clear_backoff_for_show(self, tmdb_id: int):
        """Removes cached no-match backoff entries for a watched or dropped show."""
        target_id = int(tmdb_id)
        with self._status_lock:
            stale_keys = [k for k in self._no_match_backoff if k[0] == target_id]
            for k in stale_keys:
                self._no_match_backoff.pop(k, None)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="NextEpisodePrefetcher")
        self._thread.start()
        log("[Prefetch] NextEpisodePrefetcher background worker started.", level=LOGINFO)

    def stop(self):
        self._stop_event.set()
        self._wake_event.set()
        if self._debounce_timer:
            try:
                self._debounce_timer.cancel()
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        log("[Prefetch] NextEpisodePrefetcher stopped.", level=LOGINFO)

    def trigger_sweep(self, delay_seconds: float = 0.0):
        """Schedules a background sweep immediately or after a short debounce delay."""
        if self._stop_event.is_set():
            return
        if delay_seconds and delay_seconds > 0:
            if self._debounce_timer:
                try:
                    self._debounce_timer.cancel()
                except Exception:
                    pass
            timer = threading.Timer(delay_seconds, self._wake_event.set)
            timer.daemon = True
            self._debounce_timer = timer
            timer.start()
        else:
            self._wake_event.set()

    def _run_loop(self):
        if self._stop_event.wait(PREFETCH_STARTUP_DELAY_SECONDS):
            return
        while not self._stop_event.is_set():
            try:
                cfg = get_prefetch_config(self.app_state.config_db_path)
                if cfg["enabled"]:
                    self.run_sweep(force=False)
            except Exception as e:
                log(f"[Prefetch] Loop error: {e}", level=LOGERROR)
                with self._status_lock:
                    self._state["last_error"] = str(e)
            self._wake_event.wait(timeout=PREFETCH_SWEEP_INTERVAL_SECONDS)
            self._wake_event.clear()

    def get_status(self) -> Dict[str, Any]:
        config_db_path = getattr(self.app_state, "config_db_path", None)
        dm = getattr(self.app_state, "download_manager", None)
        cfg = get_prefetch_config(config_db_path) if config_db_path else {
            "enabled": False,
            "min_quality": "1080p",
            "max_gb": 50.0,
            "auto_delete_watched": True,
            "keep_in_cloud": True,
        }
        used_bytes = dm.get_prefetch_storage_bytes() if dm else 0
        cap_bytes = int(round(float(cfg.get("max_gb", 50.0)) * (1024 ** 3)))
        prefetched_count = 0
        if dm:
            try:
                prefetched_count = dm.get_prefetch_active_or_completed_count()
            except Exception:
                prefetched_count = 0

        with self._status_lock:
            state_copy = dict(self._state)

        return {
            "config": cfg,
            "used_bytes": used_bytes,
            "used_gb": round(used_bytes / (1024 ** 3), 2),
            "cap_bytes": cap_bytes,
            "cap_gb": round(float(cfg.get("max_gb", 50.0)), 2),
            "prefetched_count": prefetched_count,
            "running": state_copy["running"],
            "last_run_at": state_copy["last_run_at"],
            "last_result": state_copy["last_result"],
            "last_error": state_copy["last_error"],
        }

    def on_episode_watched(
        self,
        tmdb_id: int,
        season: int,
        episode: int,
        percent_watched: int = 100,
    ):
        """Cleans up watched auto-prefetch files (when percent >= 80) and triggers a follow-up sweep."""
        if int(percent_watched or 0) < 80:
            return
        self._clear_backoff_for_show(int(tmdb_id))
        config_db_path = getattr(self.app_state, "config_db_path", None)
        dm = getattr(self.app_state, "download_manager", None)
        if not config_db_path:
            return
        try:
            cfg = get_prefetch_config(config_db_path)
            if cfg["auto_delete_watched"] and dm:
                deleted = dm.delete_prefetch_for_episode(int(tmdb_id), int(season), int(episode))
                if deleted > 0:
                    log(
                        f"[Prefetch] Auto-deleted {deleted} watched prefetch download(s) for "
                        f"TMDB {tmdb_id} S{int(season):02d}E{int(episode):02d}.",
                        level=LOGINFO,
                    )
            if cfg["enabled"]:
                self.trigger_sweep(delay_seconds=2.0)
        except Exception as e:
            log(f"[Prefetch] Error in on_episode_watched: {e}", level=LOGERROR)

    def on_show_dropped_or_watched(self, tmdb_id: int):
        """Cleans up all auto-prefetch files for a show marked fully watched or dropped."""
        self._clear_backoff_for_show(int(tmdb_id))
        config_db_path = getattr(self.app_state, "config_db_path", None)
        dm = getattr(self.app_state, "download_manager", None)
        if not config_db_path:
            return
        try:
            cfg = get_prefetch_config(config_db_path)
            if cfg["auto_delete_watched"] and dm:
                deleted = dm.delete_prefetch_for_show(int(tmdb_id))
                if deleted > 0:
                    log(
                        f"[Prefetch] Auto-deleted {deleted} show prefetch download(s) for TMDB {tmdb_id}.",
                        level=LOGINFO,
                    )
            if cfg["enabled"]:
                self.trigger_sweep(delay_seconds=2.0)
        except Exception as e:
            log(f"[Prefetch] Error in on_show_dropped_or_watched: {e}", level=LOGERROR)

    def on_show_undropped(self, tmdb_id: int):
        """Clears backoff and triggers a sweep when a show is undropped."""
        self._clear_backoff_for_show(int(tmdb_id))
        config_db_path = getattr(self.app_state, "config_db_path", None)
        if not config_db_path:
            return
        try:
            cfg = get_prefetch_config(config_db_path)
            if cfg["enabled"]:
                self.trigger_sweep(delay_seconds=2.0)
        except Exception as e:
            log(f"[Prefetch] Error in on_show_undropped: {e}", level=LOGERROR)

    def _scrape_episode_sync(self, ep: Dict[str, Any], allow_dv_only: bool = True) -> List[Dict[str, Any]]:
        show_tmdb_id = ep.get("show_tmdb_id") or ep.get("tmdb_id")
        season = ep.get("season")
        episode_num = ep.get("episode_number") if ep.get("episode_number") is not None else ep.get("episode")
        query = {
            "tmdb_id": [str(show_tmdb_id)],
            "item_type": ["episode"],
            "season": [str(season)],
            "episode": [str(episode_num)],
            "title": [str(ep.get("episode_title") or "")],
            "tvshowtitle": [str(ep.get("title") or "")],
            "year": [str(ep.get("show_year") or "")],
            "imdb_id": [str(ep.get("imdb_id") or "")],
            "show_imdb": [str(ep.get("show_imdb_id") or "")],
            "air_date": [str(ep.get("air_date") or "")],
            "use_local": ["false"],
            "orac_scraping": ["true"],
            "check_debrid": ["true"],
            "allow_dv_only": ["true" if allow_dv_only else "false"],
        }

        async def _run():
            return await handle_scrape_request(
                query,
                self.app_state.scraper_manager,
                self.app_state.movies_static_db_path,
                self.app_state.tvshows_static_db_path,
                tmdb_handler=getattr(self.app_state, "tmdb_handler", None),
                results_limit=0,
                global_loop=asyncio.get_running_loop(),
                config_db_path=self.app_state.config_db_path,
                anime_service=getattr(self.app_state, "anime_service", None),
            )

        status, body, _ = asyncio.run(_run())
        if status != 200:
            return []
        payload = json.loads(body) if isinstance(body, str) else body
        return payload.get("results") or []

    def run_sweep(self, force: bool = False) -> Dict[str, Any]:
        """Scans Next Episodes in recency order and queues missing downloads within cap."""
        if not self._sweep_lock.acquire(blocking=False):
            return {"success": False, "started": False, "reason": "Sweep already in progress"}

        with self._status_lock:
            self._state["running"] = True
            self._state["last_error"] = None

        summary = {
            "success": True,
            "checked": 0,
            "queued": 0,
            "skipped_existing": 0,
            "skipped_unaired": 0,
            "skipped_cooldown": 0,
            "skipped_no_match": 0,
            "stopped_reason": None,
        }

        try:
            config_db_path = self.app_state.config_db_path
            dm = getattr(self.app_state, "download_manager", None)
            scraper_manager = getattr(self.app_state, "scraper_manager", None)

            cfg = get_prefetch_config(config_db_path)
            if not cfg["enabled"] and not force:
                summary["stopped_reason"] = "disabled"
                return summary

            if not dm:
                raise RuntimeError("DownloadManager is unavailable")
            if not scraper_manager:
                raise RuntimeError("ScraperManager is unavailable")

            try:
                dm.process_pending_deletes()
            except Exception as _pde:
                log(f"[Prefetch] Pending delete cleanup error: {_pde}", level=LOGDEBUG)

            has_tv_dest = any(d.get("tv_shows_directory") for d in dm.get_destinations())
            if not has_tv_dest:
                raise RuntimeError("No TV Shows Local Folder destination is configured in Services")

            cap_bytes = int(round(float(cfg["max_gb"]) * (1024 ** 3)))
            if cap_bytes <= 0:
                summary["stopped_reason"] = "storage_cap_zero"
                return summary

            current_backoff_cfg = (cfg["min_quality"], cap_bytes, cfg["allow_dv_only"])
            with self._status_lock:
                if self._last_backoff_cfg != current_backoff_cfg:
                    self._no_match_backoff.clear()
                    self._last_backoff_cfg = current_backoff_cfg

            username = get_trakt_user(config_db_path)
            next_eps = get_next_episodes(
                self.app_state.tvshows_dynamic_db_path,
                self.app_state.tvshows_static_db_path,
                user=username,
                include_unaired=False,
                include_watchlists=False,
                lists_db_path=getattr(self.app_state, "lists_db_path", None),
                config_db_path=config_db_path,
            )

            active_keys = set()
            for ep in next_eps:
                s_id = ep.get("show_tmdb_id") or ep.get("tmdb_id")
                s_num = ep.get("season")
                e_num = ep.get("episode_number") if ep.get("episode_number") is not None else ep.get("episode")
                if s_id is None or s_num is None or e_num is None:
                    continue
                try:
                    active_keys.add((int(s_id), int(s_num), int(e_num)))
                except (ValueError, TypeError):
                    continue
            with self._status_lock:
                stale_keys = [k for k in self._no_match_backoff if k not in active_keys]
                for k in stale_keys:
                    self._no_match_backoff.pop(k, None)

            log(
                f"[Prefetch] Starting sweep over {len(next_eps)} next episode(s) "
                f"(min_quality={cfg['min_quality']}, cap={cfg['max_gb']} GB, allow_dv_only={cfg['allow_dv_only']}).",
                level=LOGINFO,
            )

            for ep in next_eps:
                if self._stop_event.is_set():
                    summary["stopped_reason"] = "stopped"
                    break

                show_tmdb_id = ep.get("show_tmdb_id") or ep.get("tmdb_id")
                season = ep.get("season")
                episode_num = ep.get("episode_number") if ep.get("episode_number") is not None else ep.get("episode")
                if show_tmdb_id is None or season is None or episode_num is None:
                    continue

                try:
                    show_tmdb_id_int = int(show_tmdb_id)
                    season_int = int(season)
                    episode_int = int(episode_num)
                except (ValueError, TypeError):
                    continue

                if _is_future_air_date(ep.get("air_date")):
                    summary["skipped_unaired"] += 1
                    continue

                if dm.has_active_or_completed_episode(show_tmdb_id_int, season_int, episode_int):
                    summary["skipped_existing"] += 1
                    continue

                ep_key = (show_tmdb_id_int, season_int, episode_int)
                if not force:
                    with self._status_lock:
                        backoff_entry = self._no_match_backoff.get(ep_key)
                    if backoff_entry and time.monotonic() < backoff_entry[0]:
                        summary["skipped_cooldown"] += 1
                        continue

                used_bytes = dm.get_prefetch_storage_bytes()
                remaining_bytes = cap_bytes - used_bytes
                if remaining_bytes <= 0:
                    summary["stopped_reason"] = "storage_cap_reached"
                    log("[Prefetch] Storage cap reached; stopping sweep.", level=LOGINFO)
                    break

                summary["checked"] += 1
                results = self._scrape_episode_sync(ep, allow_dv_only=cfg["allow_dv_only"])
                chosen = _select_best_prefetch_source(
                    results,
                    min_quality=cfg["min_quality"],
                    remaining_bytes=remaining_bytes,
                    allow_dv_only=cfg["allow_dv_only"],
                )
                if not chosen:
                    summary["skipped_no_match"] += 1
                    with self._status_lock:
                        prev_misses = self._no_match_backoff.get(ep_key, (0.0, 0))[1]
                        miss_count = prev_misses + 1
                        delay_s = PREFETCH_NO_MATCH_BACKOFF_SECONDS[
                            min(miss_count - 1, len(PREFETCH_NO_MATCH_BACKOFF_SECONDS) - 1)
                        ]
                        self._no_match_backoff[ep_key] = (time.monotonic() + delay_s, miss_count)
                    log(
                        f"[Prefetch] No qualifying cached source (>= {cfg['min_quality']}, "
                        f"fits remaining {remaining_bytes / (1024 ** 3):.2f} GB) for "
                        f"{ep.get('title')} S{season_int:02d}E{episode_int:02d} "
                        f"(backoff {delay_s // 3600}h, miss #{miss_count}).",
                        level=LOGDEBUG,
                    )
                    continue

                with self._status_lock:
                    self._no_match_backoff.pop(ep_key, None)

                provider = chosen.get("debrid") or chosen.get("cache_provider") or chosen.get("provider") or "Direct"
                show_title = ep.get("title") or ep.get("original_title") or f"TMDB {show_tmdb_id_int}"
                release_name = chosen.get("name") or f"{show_title} S{season_int:02d}E{episode_int:02d}"
                res = dm.start_download({
                    "title": show_title,
                    "year": ep.get("show_year"),
                    "media_type": "episode",
                    "tmdb_id": show_tmdb_id_int,
                    "season": season_int,
                    "episode": episode_int,
                    "provider": provider,
                    "release_name": release_name,
                    "quality": chosen.get("quality") or "",
                    "magnet": chosen.get("url") or chosen.get("magnet") or "",
                    "info_hash": chosen.get("hash") or "",
                    "stream_url": chosen.get("stream_url") or "",
                    "mode": "cloud_and_local",
                    "keep_in_cloud": bool(cfg.get("keep_in_cloud", True)),
                    "auto_prefetch": 1,
                    "estimated_bytes": _estimate_size_bytes(chosen),
                })
                if res.get("success"):
                    summary["queued"] += 1
                    log(
                        f"[Prefetch] Queued {show_title} S{season_int:02d}E{episode_int:02d} "
                        f"({chosen.get('quality')}, {provider}).",
                        level=LOGINFO,
                    )
                else:
                    log(
                        f"[Prefetch] Failed to queue {show_title} S{season_int:02d}E{episode_int:02d}: "
                        f"{res.get('error')}",
                        level=LOGWARNING,
                    )

                if self._stop_event.wait(1.0):
                    summary["stopped_reason"] = "stopped"
                    break

            with self._status_lock:
                self._state["last_run_at"] = time.time()
                self._state["last_result"] = summary
            return summary

        except Exception as e:
            log(f"[Prefetch] Sweep failed: {e}", level=LOGERROR)
            with self._status_lock:
                self._state["last_run_at"] = time.time()
                self._state["last_error"] = str(e)
            return {"success": False, "error": str(e)}
        finally:
            if summary.get("checked", 0) > 0:
                gc.collect()
            with self._status_lock:
                self._state["running"] = False
            self._sweep_lock.release()
