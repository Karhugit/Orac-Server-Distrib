import asyncio
from typing import Optional, Any
import time
import requests
from resources.lib.db_utils import db_connect
import json
import sqlite3
import threading
import os
from collections import deque
from contextlib import asynccontextmanager
from urllib.parse import urlparse, unquote
from concurrent.futures import ThreadPoolExecutor

import xbmc
from fastapi import FastAPI, Request, Response, HTTPException, Path, Query
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, FileResponse, HTMLResponse


class StreamingFileResponse(FileResponse):
    chunk_size = 512 * 1024  # 512 KB chunks for smooth HTTP media streaming
import secrets
import hashlib
import base64
from urllib.parse import quote
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from resources.lib.log_utils import log, LOGERROR, LOGDEBUG, LOGINFO, LOGWARNING
from resources.lib.sync_trakt_with_db import sync_trakt_list_metadata
from resources.lib.lists_handler import get_my_lists, get_generic_lists, get_add_options, get_remove_options, get_all_lists, update_list_library_status, delete_list_locally
from resources.lib.list_handler import handle_list_request, add_to_list, remove_from_list, get_web_list_items
from resources.lib.reload_handler import clear_databases
from resources.lib.queue_worker import UpdateQueueWorker
from resources.lib.trakt_maintenance_worker import TraktMaintenanceWorker
from resources.lib.stale_episode_refresh import StaleEpisodeRefreshWorker
from resources.lib.tvmaze_client import get_tvmaze_client
from resources.lib.db_sync_manager import sync_lists_and_items, sync_single_list_items, remove_single_list_items
from resources.lib.episodes_handler import get_next_episodes
from resources.lib.watched import update_next_episode, mark_movie_watched, mark_tvshow_watched, drop_tvshow, undrop_tvshow, scrobble_anime_playback
from resources.lib.anime_service import AnimeCoordinateService, upsert_custom_override, get_custom_overrides, delete_custom_override
from resources.lib.anilist_client import (
    fetch_anime_list, fetch_anime_details, fetch_viewer_info, fetch_user_profile,
    scrobble_anilist_episode, get_anilist_credentials
)
from resources.lib.migrate_database import migrate_database
from resources.lib.indexing import get_genres
from resources.scrapers.scraper_manager import ScraperManager
from resources.lib.scraper_db import ScraperDB

from .movies_handler import handle_movie_request
from .discover_handler import handle_discover_request
from .shows_handler import handle_show_request
from .search_handler import search_tmdb
from .config_handler import update_config_values, get_trakt_user, get_config_value, clear_trakt_config, get_all_config, get_trakt_client_id, get_trakt_client_secret, migrate_trakt_credentials, DEFAULT_TRAKT_CLIENT_ID
from .indexing import add_external_index, del_external_index
from .internal_indexing import add_internal_index, del_internal_index, get_internal_indexes, get_internal_index_contents, get_available_languages
from .scrape_handler import handle_scrape_request
from resources.lib.debrid_resolver import resolve_stream
from .tags_handler import get_all_tags, get_tags_for_item, add_tag_to_item, remove_tag_from_item, get_items_with_tag
from .collections_handler import handle_collections_request
from .providers_handler import init_watch_providers_db, sync_watch_providers, get_watch_providers
from .version import __version__
from .update_checker import check_for_update, get_update_state, perform_self_update, trigger_server_restart
from .simkl_api import get_simkl_params, get_simkl_headers, simkl_get, simkl_post

def _vacuum_database(db_path, db_manager=None):
    if not db_path:
        return
    try:
        log(f"[Orac] Attempting to VACUUM database: {db_path}", level=LOGINFO)
        if db_manager:
            with db_manager.connection(db_path) as conn:
                conn.execute("VACUUM")
        else:
            with db_connect(db_path) as conn:
                conn.execute("VACUUM")
        log(f"[Orac] Successfully VACUUMed database: {db_path}", level=LOGINFO)
    except sqlite3.Error as e:
        log(f"[Orac] Error vacuuming database {db_path}: {e}", level=LOGERROR)

def _schedule_vacuum(db_path, db_manager=None, interval=86400):
    def vacuum_timer():
        _vacuum_database(db_path, db_manager)
        _schedule_vacuum(db_path, db_manager, interval)
    if db_path:
        timer = threading.Timer(interval, vacuum_timer)
        timer.daemon = True
        timer.start()

async def get_t_user(app: FastAPI):
    # 1. Trakt Username
    if app.state.trakt_handler and app.state.trakt_handler.username:
         return app.state.trakt_handler.username
    user = get_trakt_user(config_db_path=app.state.config_db_path)
    if user and user not in ("empty_setting", ""):
        if app.state.trakt_handler:
            app.state.trakt_handler.username = user
        return user
    if app.state.trakt_handler and hasattr(app.state.trakt_handler, 'fetch_username'):
        from .config_handler import get_trakt_access_token
        token = get_trakt_access_token(app.state.config_db_path)
        if token and token not in ("empty_setting", ""):
            try:
                user = await app.state.trakt_handler.fetch_username()
                if user and user not in ("empty_setting", ""):
                    return user
            except Exception:
                pass

    # 2. Simkl Username
    simkl_user = get_config_value("simkl.user", app.state.config_db_path) or get_config_value("simkl_user", app.state.config_db_path)
    if simkl_user and simkl_user not in ("empty_setting", ""):
        return simkl_user

    # 3. MDBList Username
    mdblist_user = get_config_value("mdblist.user", app.state.config_db_path) or get_config_value("mdblist_user", app.state.config_db_path)
    if mdblist_user and mdblist_user not in ("empty_setting", ""):
        return mdblist_user

    # 4. TMDB Username
    tmdb_user = get_config_value("tmdb_user", app.state.config_db_path)
    if tmdb_user and tmdb_user not in ("empty_setting", ""):
        return tmdb_user

    # 5. Stored user_id or existing user from watched_episodes database
    stored_user = get_config_value("user_id", app.state.config_db_path) or get_config_value("last_user", app.state.config_db_path)
    if stored_user and stored_user not in ("empty_setting", ""):
        return stored_user

    try:
        if app.state.tvshows_dynamic_db_path:
            with db_connect(app.state.tvshows_dynamic_db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT user FROM watched_episodes WHERE user IS NOT NULL AND user != '' LIMIT 1")
                row = cursor.fetchone()
                if row and row[0]:
                    return row[0]
    except Exception:
        pass

    # 6. Default local user profile fallback
    return "local_user"


def parse_qs_fastapi(request: Request):
    """Converts FastAPI query params to a dictionary of lists like parse_qs"""
    query = {}
    for k, v in request.query_params.multi_items():
        if k not in query:
            query[k] = []
        query[k].append(v)
    return query

def flat_qs(request: Request):
    """Converts query to simple dict"""
    return dict(request.query_params)

def app_factory(
    trakt_handler=None, tmdb_handler=None, port=5555, movies_static_db_path=None, movies_dynamic_db_path=None, lists_db_path=None, tvshows_static_db_path=None,
    tvshows_dynamic_db_path=None, trakt_update_queue_path=None, config_db_path=None, ext_indexes_db_path=None, tags_db_path=None, scrapers_dir=None,
    config_db_conn=None, db_manager=None, trakt_history_sync_db_path=None, anime_mappings_db_path=None
):

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        _vacuum_database(application.state.movies_static_db_path, application.state.db_manager)
        _vacuum_database(application.state.tvshows_static_db_path, application.state.db_manager)
        _vacuum_database(application.state.lists_db_path, application.state.db_manager)
        _schedule_vacuum(application.state.tvshows_static_db_path, application.state.db_manager)

        # Run database migrations
        migrate_database(application.state.tvshows_static_db_path, application.state.tvshows_dynamic_db_path)
        migrate_database(application.state.movies_static_db_path, application.state.movies_dynamic_db_path)
        try:
            migrate_trakt_credentials(application.state.config_db_path, os.path.join(os.getcwd(), "config.json"))
        except Exception as _e:
            log(f"[Orac] Error in migrate_trakt_credentials: {_e}", level=LOGWARNING)

        trakt_queue_worker = UpdateQueueWorker(
            application.state.trakt_update_queue_path, application.state.tvshows_static_db_path,
            application.state.trakt_handler, application.state.tmdb_handler, application.state.db_manager,
            application.state.config_db_path, application.state.movies_dynamic_db_path, application.state.tvshows_dynamic_db_path,
            lists_db_path=application.state.lists_db_path,
        )
        application.state.trakt_queue_worker = trakt_queue_worker
        trakt_queue_worker.start()
        log(f"[Orac] Update queue worker started...", level=LOGINFO)

        # Trakt history maintenance worker (90k ceiling + history sync)
        if application.state.trakt_history_sync_db_path:
            trakt_maintenance_worker = TraktMaintenanceWorker(
                trakt_auth=application.state.trakt_handler,
                movies_dynamic_db_path=application.state.movies_dynamic_db_path,
                tvshows_dynamic_db_path=application.state.tvshows_dynamic_db_path,
                update_queue_path=application.state.trakt_update_queue_path,
                history_sync_db_path=application.state.trakt_history_sync_db_path,
                db_manager=application.state.db_manager,
                sync_interval=300,
                maintenance_interval=3600,
                history_check_every=10,
            )
            application.state.trakt_maintenance_worker = trakt_maintenance_worker
            trakt_maintenance_worker.start()
            log("[Orac] Trakt maintenance worker started.", level=LOGINFO)
        else:
            application.state.trakt_maintenance_worker = None
            log("[Orac] Trakt maintenance worker skipped (no history_sync_db_path).", level=LOGWARNING)

        # Stale episode metadata refresh worker (with TVMaze enrichment fallback)
        tvmaze_client = get_tvmaze_client()
        application.state.tvmaze_client = tvmaze_client
        stale_refresh_worker = StaleEpisodeRefreshWorker(
            tmdb_handler=application.state.tmdb_handler,
            tvshows_static_db_path=application.state.tvshows_static_db_path,
            trakt_handler=application.state.trakt_handler,
            tvmaze_client=tvmaze_client,
            config_db_path=application.state.config_db_path,
            refresh_interval=86400,   # 24-hour cycle
            batch_size=100,
            startup_delay=120,        # wait 2 min after startup before first pass
        )
        application.state.stale_refresh_worker = stale_refresh_worker
        stale_refresh_worker.start()
        log("[Orac] Stale episode refresh worker started.", level=LOGINFO)

        # Watch-provider catalogue — init schema then do first sync (global, no region filter)
        init_watch_providers_db(application.state.config_db_path)
        import threading as _threading
        _prov_thread = _threading.Thread(
            target=sync_watch_providers,
            args=(application.state.tmdb_handler, application.state.config_db_path),
            daemon=True,
            name="ProviderSync",
        )
        _prov_thread.start()
        log("[Orac] Watch-provider sync started (global).", level=LOGINFO)

        # Startup update check — runs in background so it never delays startup
        import threading as _threading
        log(f"[Orac] Orac Server v{__version__} starting up.", level=LOGINFO)
        _threading.Thread(target=check_for_update, daemon=True, name="UpdateCheck").start()
        
        # Automatic poster cleanup for any legacy fanart.tv URLs
        from resources.lib.fanart_client import cleanup_broken_fanart_posters
        _threading.Thread(
            target=cleanup_broken_fanart_posters, 
            args=(application.state.config_db_path, application.state.tmdb_handler), 
            daemon=True, 
            name="PosterCleanup"
        ).start()

        # Deduplicate legacy duplicate (show_id, season, episode_number) episode rows
        try:
            from resources.lib.db_utils import dedupe_duplicate_episodes
            dedupe_duplicate_episodes(
                application.state.tvshows_static_db_path,
                application.state.tvshows_dynamic_db_path,
            )
        except Exception as _dedupe_exc:
            log(f"[Orac] Error deduplicating duplicate episodes on startup: {_dedupe_exc}", level=LOGERROR)

        if getattr(application.state, "tmdb_handler", None):
            def _run_movie_metadata_backfills():
                application.state.tmdb_handler.backfill_missing_movie_release_dates(
                    application.state.movies_static_db_path
                )
                application.state.tmdb_handler.backfill_missing_movie_runtimes(
                    application.state.movies_static_db_path
                )

            _threading.Thread(
                target=_run_movie_metadata_backfills,
                daemon=True,
                name="MovieMetadataBackfill",
            ).start()

        # Local media library watcher and auto-sync worker
        try:
            from resources.lib.local_library_watcher import LocalLibraryWatcher
            scan_int_str = get_config_value('local_library.scan_interval', application.state.config_db_path) or '900'
            try:
                scan_int = int(scan_int_str)
            except ValueError:
                scan_int = 900
            local_watcher = LocalLibraryWatcher(
                config_db_path=application.state.config_db_path,
                movies_static_db_path=application.state.movies_static_db_path,
                movies_dynamic_db_path=application.state.movies_dynamic_db_path,
                tvshows_static_db_path=application.state.tvshows_static_db_path,
                tvshows_dynamic_db_path=application.state.tvshows_dynamic_db_path,
                lists_db_path=application.state.lists_db_path,
                trakt_update_queue_path=application.state.trakt_update_queue_path,
                tmdb_handler=application.state.tmdb_handler,
                trakt_handler=application.state.trakt_handler,
                scan_interval=scan_int
            )
            application.state.local_library_watcher = local_watcher
            local_watcher.start()
            log('[Orac] Local library watcher started.', level=LOGINFO)
        except Exception as _e:
            log(f'[Orac] Error starting LocalLibraryWatcher: {_e}', level=LOGERROR)

        # Initialize Background Download Manager
        try:
            from resources.lib.download_manager import DownloadManager
            application.state.download_manager = DownloadManager(
                config_db_path=application.state.config_db_path,
                local_library_watcher=getattr(application.state, 'local_library_watcher', None),
            )
            try:
                from resources.lib.nextep_prefetcher import NextEpisodePrefetcher
                application.state.nextep_prefetcher = NextEpisodePrefetcher(application.state)
                application.state.nextep_prefetcher.start()
            except Exception as _pe:
                application.state.nextep_prefetcher = None
                log(f'[Orac] Error starting NextEpisodePrefetcher: {_pe}', level=LOGERROR)
        except Exception as _e:
            application.state.download_manager = None
            application.state.nextep_prefetcher = None
            log(f'[Orac] Error starting DownloadManager: {_e}', level=LOGERROR)

        # Startup Anime Dual-Indexing Bridge dataset sync (Manami + AniBridge + local overrides)
        if getattr(application.state, "anime_service", None):
            _threading.Thread(
                target=application.state.anime_service.ensure_synced,
                kwargs={"max_age_hours": 168},
                daemon=True,
                name="AnimeMappingsSync",
            ).start()
            log("[Orac] Anime Dual-Indexing Bridge background check started.", level=LOGINFO)

        # Background sync loop — runs every hour; also re-syncs providers and
        # checks for updates daily
        _provider_sync_counter = 0
        _update_check_counter = 0

        async def hourly_sync_loop():
            nonlocal _provider_sync_counter, _update_check_counter
            while True:
                try:
                    current_username = await asyncio.to_thread(get_trakt_user, config_db_path=application.state.config_db_path)

                    def _run_sync_in_thread(username):
                        asyncio.run(
                            sync_lists_and_items(
                                application.state.trakt_handler,
                                application.state.tmdb_handler,
                                application.state.movies_static_db_path,
                                application.state.movies_dynamic_db_path,
                                application.state.tvshows_static_db_path,
                                application.state.tvshows_dynamic_db_path,
                                application.state.lists_db_path,
                                application.state.trakt_update_queue_path,
                                application.state.trakt_queue_worker,
                                username,
                                external_indexes_db_path=application.state.ext_indexes_db_path,
                                config_db_path=application.state.config_db_path,
                                tags_db_path=application.state.tags_db_path,
                            )
                        )

                    await asyncio.to_thread(_run_sync_in_thread, current_username)
                except Exception as e:
                    log(f"[Orac] Error in hourly sync loop: {e}", level=LOGERROR)

                # Re-sync providers every 24 loops (~24 hours)
                _provider_sync_counter += 1
                if _provider_sync_counter >= 24:
                    _provider_sync_counter = 0
                    try:
                        await asyncio.to_thread(
                            sync_watch_providers,
                            application.state.tmdb_handler,
                            application.state.config_db_path,
                        )
                        if getattr(application.state, "anime_service", None):
                            _threading.Thread(
                                target=application.state.anime_service.ensure_synced,
                                kwargs={"max_age_hours": 168},
                                daemon=True,
                                name="AnimeMappingsPeriodicSync",
                            ).start()
                    except Exception as e:
                        log(f"[Orac] Provider re-sync error: {e}", level=LOGERROR)

                # Re-check for updates every 24 loops (~24 hours)
                _update_check_counter += 1
                if _update_check_counter >= 24:
                    _update_check_counter = 0
                    _threading.Thread(target=check_for_update, daemon=True, name="UpdateCheck").start()

                await asyncio.sleep(3600)

        
        async def fanart_sync_loop():
            # Wait 10 seconds before the first sync run
            await asyncio.sleep(10)
            while True:
                try:
                    from resources.lib.fanart_client import run_fanart_latest_sync
                    # Run in an executor/thread pool because requests is synchronous and blocking
                    await asyncio.get_event_loop().run_in_executor(
                        None, run_fanart_latest_sync, application.state.config_db_path, application.state.tmdb_handler
                    )
                except Exception as e:
                    log(f"[Orac] Error in fanart sync loop: {e}", level=LOGERROR)
                # Sleep for 30 minutes (1800 seconds)
                await asyncio.sleep(1800)

        sync_task = asyncio.create_task(hourly_sync_loop())
        fanart_sync_task = asyncio.create_task(fanart_sync_loop())
        yield
        sync_task.cancel()
        fanart_sync_task.cancel()
        if application.state.trakt_maintenance_worker:
            application.state.trakt_maintenance_worker.stop()
        if application.state.stale_refresh_worker:
            application.state.stale_refresh_worker.stop()
        if getattr(application.state, 'local_library_watcher', None):
            application.state.local_library_watcher.stop()
        if getattr(application.state, 'nextep_prefetcher', None):
            application.state.nextep_prefetcher.stop()
        if getattr(application.state, 'download_manager', None):
            application.state.download_manager.stop()
        if getattr(application.state, 'scraper_manager', None):
            application.state.scraper_manager.shutdown(wait=False)
        log("[Orac] Setup teardown complete", level=LOGINFO)

    app = FastAPI(lifespan=lifespan)
    
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.state.trakt_handler = trakt_handler
    app.state.tmdb_handler = tmdb_handler
    app.state.movies_static_db_path = movies_static_db_path
    app.state.movies_dynamic_db_path = movies_dynamic_db_path
    app.state.lists_db_path = lists_db_path
    app.state.tvshows_static_db_path = tvshows_static_db_path
    app.state.tvshows_dynamic_db_path = tvshows_dynamic_db_path
    app.state.trakt_update_queue_path = trakt_update_queue_path
    app.state.config_db_path = config_db_path
    app.state.config_db_conn = config_db_conn
    app.state.ext_indexes_db_path = ext_indexes_db_path
    app.state.tags_db_path = tags_db_path
    app.state.db_manager = db_manager
    app.state.trakt_history_sync_db_path = trakt_history_sync_db_path
    app.state.anime_mappings_db_path = anime_mappings_db_path
    try:
        app.state.anime_service = AnimeCoordinateService(anime_mappings_db_path)
    except Exception as e_as:
        log(f"[Orac] Warning: failed to initialize AnimeCoordinateService: {e_as}", level=LOGWARNING)
        app.state.anime_service = None
    if scrapers_dir:
        app.state.scraper_manager = ScraperManager(scrapers_dir)
    else:
        app.state.scraper_manager = ScraperManager()

    def apply_fanart_overrides_to_payload(data):
        try:
            from resources.lib.config_handler import get_fanart_config
            config = get_fanart_config(app.state.config_db_path)
            if not config["fanart_enabled"]:
                return data
                
            from resources.lib.formatting_utils import format_image_url
            
            is_list = isinstance(data, list)
            items = data if is_list else [data]
            
            movie_ids = []
            show_ids = []
            resolved_items = []
            
            for item in items:
                if not isinstance(item, dict):
                    resolved_items.append(None)
                    continue
                
                media_type = item.get("media_type")
                show_tmdb_id = item.get("show_tmdb_id") or item.get("show_id")
                tmdb_id = item.get("tmdb_id")
                
                is_movie = False
                if media_type == "movie":
                    is_movie = True
                elif media_type in ("tvshow", "tv", "show", "episode"):
                    is_movie = False
                else:
                    if "show_tmdb_id" in item or "show_id" in item or "seasons" in item:
                        is_movie = False
                    elif "title" in item and "seasons" not in item:
                        is_movie = True
                
                if is_movie:
                    lookup_id = tmdb_id
                    if lookup_id:
                        movie_ids.append(lookup_id)
                        resolved_items.append(("movie", lookup_id))
                    else:
                        resolved_items.append(None)
                else:
                    lookup_id = show_tmdb_id or tmdb_id
                    if lookup_id:
                        show_ids.append(lookup_id)
                        resolved_items.append(("show", lookup_id))
                    else:
                        resolved_items.append(None)
            
            movie_fanart_map = {}
            if movie_ids:
                with db_connect(app.state.movies_static_db_path) as conn:
                    cursor = conn.cursor()
                    placeholders = ",".join("?" for _ in movie_ids)
                    cursor.execute(f"SELECT tmdb_id, poster_path, fanart_path, clearlogo_path FROM movies WHERE tmdb_id IN ({placeholders})", movie_ids)
                    for row in cursor.fetchall():
                        movie_fanart_map[row[0]] = {
                            "poster": format_image_url(row[1], "w780", app.state.tmdb_handler),
                            "fanart": format_image_url(row[2], "w1280", app.state.tmdb_handler),
                            "clearlogo": format_image_url(row[3], "w500", app.state.tmdb_handler)
                        }
                        
            show_fanart_map = {}
            if show_ids:
                with db_connect(app.state.tvshows_static_db_path) as conn:
                    cursor = conn.cursor()
                    placeholders = ",".join("?" for _ in show_ids)
                    cursor.execute(f"SELECT show_tmdb_id, poster_path, fanart_path, clearlogo_path FROM shows WHERE show_tmdb_id IN ({placeholders})", show_ids)
                    for row in cursor.fetchall():
                        show_fanart_map[row[0]] = {
                            "poster": format_image_url(row[1], "w780", app.state.tmdb_handler),
                            "fanart": format_image_url(row[2], "w1280", app.state.tmdb_handler),
                            "clearlogo": format_image_url(row[3], "w500", app.state.tmdb_handler)
                        }
                        
            for idx, item in enumerate(items):
                if not isinstance(item, dict) or not resolved_items[idx]:
                    continue
                    
                media_type_resolved, lookup_id = resolved_items[idx]
                if media_type_resolved == "movie":
                    f_data = movie_fanart_map.get(lookup_id)
                    if f_data:
                        if f_data["poster"]:
                            item["poster_path"] = f_data["poster"]
                            item["thumbnail_path"] = f_data["poster"]
                        if f_data["fanart"]:
                            item["fanart_path"] = f_data["fanart"]
                            item["landscape_path"] = f_data["fanart"]
                        if f_data["clearlogo"]:
                            item["clearlogo_path"] = f_data["clearlogo"]
                else:
                    f_data = show_fanart_map.get(lookup_id)
                    if f_data:
                        # Override standard keys
                        if f_data["poster"]:
                            item["poster_path"] = f_data["poster"]
                            item["thumbnail_path"] = f_data["poster"]
                        if f_data["fanart"]:
                            item["fanart_path"] = f_data["fanart"]
                            item["landscape_path"] = f_data["fanart"]
                        if f_data["clearlogo"]:
                            item["clearlogo_path"] = f_data["clearlogo"]
                            
                        # Override show-specific/episode-specific keys
                        if f_data["poster"]:
                            if "show_poster_path" in item:
                                item["show_poster_path"] = f_data["poster"]
                            if "show_thumbnail_path" in item:
                                item["show_thumbnail_path"] = f_data["poster"]
                            if "episode_poster_path" in item:
                                item["episode_poster_path"] = f_data["poster"]
                        if f_data["fanart"]:
                            if "show_fanart_path" in item:
                                item["show_fanart_path"] = f_data["fanart"]
                            if "show_landscape_path" in item:
                                item["show_landscape_path"] = f_data["fanart"]
                            if "episode_fanart_path" in item:
                                item["episode_fanart_path"] = f_data["fanart"]
                            if "episode_landscape_path" in item:
                                item["episode_landscape_path"] = f_data["fanart"]
                        if f_data["clearlogo"]:
                            if "show_clearlogo_path" in item:
                                item["show_clearlogo_path"] = f_data["clearlogo"]
                            if "episode_clearlogo_path" in item:
                                item["episode_clearlogo_path"] = f_data["clearlogo"]
        except Exception as e:
            log(f"[Orac] Error applying fanart overrides in send_safe: {e}", level=LOGERROR)
        return data

    # Create responses safely
    def send_safe(status, body, content_type="application/json"):
        if content_type == "application/json":
            if isinstance(body, (dict, list)):
                body = apply_fanart_overrides_to_payload(body)
            elif isinstance(body, str):
                try:
                    data = json.loads(body)
                    data = apply_fanart_overrides_to_payload(data)
                    body = json.dumps(data)
                except Exception:
                    pass

        if isinstance(body, dict) or isinstance(body, list):
            return JSONResponse(status_code=status, content=body)
        if isinstance(body, bytes):
            return Response(content=body, status_code=status, media_type=content_type)
        if isinstance(body, str):
            return Response(content=body.encode("utf-8"), status_code=status, media_type=content_type)
        return Response(content=str(body), status_code=status, media_type=content_type)

    @app.get("/")
    async def root_redirect():
        return RedirectResponse(url="/web/")

    @app.get("/ping")
    async def ping():
        return PlainTextResponse("Yes, what do you want?")

    @app.get("/api/status")
    async def api_status():
        try:
            with db_connect(app.state.config_db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT key, value FROM config 
                    WHERE key IN (
                        'trakt_user', 'trakt_token', 'trakt_refresh', 'trakt_expires',
                        'simkl.user', 'simkl_user', 'simkl.token',
                        'punchplay.user', 'punchplay.token',
                        'anilist.user', 'anilist_user', 'anilist.token', 'anilist_token',
                        'mal.token', 'mal_token',
                        'tmdb_user', 'tmdb.user', 'tmdb_session_id',
                        'mdblist_api',
                        'rd.token', 'rd.enabled', 'rd.refresh', 'rd.account_id',
                        'pm.token', 'pm.enabled', 'pm.account_id',
                        'oc.token', 'oc.enabled',
                        'ed.token', 'ed.enabled',
                        'tb.token', 'tb.enabled', 'tb.account_id',
                        'easynews_user', 'easynews_password', 'provider.easynews'
                    )
                """)
                rows = cursor.fetchall()
                data = {row[0]: row[1] for row in rows}
                
                # Default missing keys to 'empty_setting'
                trakt_user = data.get('trakt_user') or 'empty_setting'
                trakt_token = data.get('trakt_token') or 'empty_setting'
                trakt_refresh = data.get('trakt_refresh') or 'empty_setting'
                trakt_expires = data.get('trakt_expires') or 'empty_setting'
                
                simkl_user = data.get('simkl.user') or data.get('simkl_user') or 'empty_setting'
                simkl_token = data.get('simkl.token') or 'empty_setting'
                
                punchplay_user = data.get('punchplay.user') or 'empty_setting'
                punchplay_token = data.get('punchplay.token') or 'empty_setting'

                anilist_user = data.get('anilist.user') or data.get('anilist_user') or 'empty_setting'
                anilist_token = data.get('anilist.token') or data.get('anilist_token') or 'empty_setting'
                mal_token = data.get('mal.token') or data.get('mal_token') or 'empty_setting'
                
                tmdb_user = data.get('tmdb_user') or data.get('tmdb.user') or 'empty_setting'
                tmdb_session_id = data.get('tmdb_session_id') or 'empty_setting'
                
                mdblist_api = data.get('mdblist_api') or 'empty_setting'

                # Build debrid data with correct default values
                debrid_keys = {
                    'rd.token': 'empty_setting',
                    'rd.enabled': 'false',
                    'rd.refresh': 'empty_setting',
                    'rd.account_id': 'empty_setting',
                    'pm.token': 'empty_setting',
                    'pm.enabled': 'false',
                    'pm.account_id': 'empty_setting',
                    'oc.token': 'empty_setting',
                    'oc.enabled': 'false',
                    'ed.token': 'empty_setting',
                    'ed.enabled': 'false',
                    'tb.token': 'empty_setting',
                    'tb.enabled': 'false',
                    'tb.account_id': 'empty_setting',
                    'easynews_user': 'empty_setting',
                    'easynews_password': 'empty_setting',
                    'provider.easynews': 'false'
                }
                debrid_data = {k: data.get(k) if data.get(k) is not None else default for k, default in debrid_keys.items()}
                
                return JSONResponse(status_code=200, content={
                    "status": "online",
                    "trakt": {
                        "user": trakt_user,
                        "token": trakt_token,
                        "refresh": trakt_refresh,
                        "expires": trakt_expires
                    },
                    "simkl": {
                        "user": simkl_user,
                        "token": simkl_token
                    },
                    "punchplay": {
                        "user": punchplay_user,
                        "token": punchplay_token
                    },
                    "anilist": {
                        "user": anilist_user,
                        "token": anilist_token,
                        "mal_token": mal_token
                    },
                    "tmdb": {
                        "user": tmdb_user,
                        "session_id": tmdb_session_id
                    },
                    "mdblist": {
                        "api": mdblist_api
                    },
                    "debrid": debrid_data
                })
        except Exception as e:
            log(f"Error in api_status: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "error": str(e)})

    @app.get("/movie")
    async def movie(request: Request):
        query = parse_qs_fastapi(request)
        movie_tmdb_id = query.get("tmdb_id", [None])[0]
        if not movie_tmdb_id:
            return PlainTextResponse("Missing movie id", status_code=400)
        status, body, content_type = await asyncio.to_thread(
            handle_movie_request,
            movie_tmdb_id,
            app.state.movies_dynamic_db_path,
            app.state.movies_static_db_path,
            app.state.tmdb_handler,
        )
        return send_safe(status, body, content_type)

    @app.get("/show")
    async def show(request: Request):
        query = parse_qs_fastapi(request)
        show_tmdb_id = query.get("tmdb_id", [None])[0]
        user = query.get("user", [None])[0] or await get_t_user(app) or ""
        local_only = query.get("local_only", ["false"])[0].lower() == "true"
        if not show_tmdb_id:
            return PlainTextResponse("Missing show tmdb_id", status_code=400)
        status, body, content_type = await asyncio.to_thread(
            handle_show_request,
            show_tmdb_id,
            user,
            app.state.tvshows_static_db_path,
            app.state.tvshows_dynamic_db_path,
            app.state.tmdb_handler,
            config_db_path=app.state.config_db_path,
            local_only=local_only,
        )
        return send_safe(status, body, content_type)

    @app.get("/list")
    async def get_list(request: Request):
        query = parse_qs_fastapi(request)
        list_name = query.get("name", [None])[0]
        item_type = query.get("item_type", [None])[0]
        user = query.get("user", [None])[0] or await get_t_user(app)
        list_id = query.get("list_id", [None])[0] or None
        source = query.get("source", [None])[0] or None
        status, body, content_type = await handle_list_request(
            list_name, item_type, user, 
            app.state.movies_dynamic_db_path, app.state.movies_static_db_path, 
            app.state.tvshows_dynamic_db_path, app.state.tvshows_static_db_path, 
            app.state.lists_db_path,
            trakt_handler=app.state.trakt_handler,
            tmdb_handler=app.state.tmdb_handler,
            ext_indexes_db_path=app.state.ext_indexes_db_path,
            config_db_path=app.state.config_db_path,
            requested_list_id=list_id,
            requested_source=source,
        )
        return send_safe(status, body, content_type)

    @app.get("/lists")
    async def get_lists(request: Request):
        query = parse_qs_fastapi(request)
        list_name = query.get("name", ['my_lists'])[0]
        item_type = query.get("item_type", ['All'])[0]
        tmdb_id = query.get("tmdb_id", [None])[0]
        exclude_empty = query.get("exclude_empty", ['false'])[0] == 'true'
        
        result = []
        if list_name == 'my_lists':
            if item_type.lower() == 'all':
                result = await asyncio.to_thread(get_all_lists, app.state.lists_db_path, app.state.ext_indexes_db_path, exclude_empty=exclude_empty, config_db_path=app.state.config_db_path)
            else:
                result = await asyncio.to_thread(get_my_lists, app.state.lists_db_path, list_name, item_type, app.state.ext_indexes_db_path, exclude_empty=exclude_empty, config_db_path=app.state.config_db_path)
        elif list_name == 'add_list_options':
            trakt_user = await get_t_user(app)
            result = await asyncio.to_thread(get_add_options, app.state.lists_db_path, item_type, tmdb_id, app.state.movies_static_db_path, app.state.tvshows_static_db_path, trakt_user, app.state.tmdb_handler, config_db_path=app.state.config_db_path)
        elif list_name == 'remove_list_options':
            trakt_user = await get_t_user(app)
            result = await asyncio.to_thread(get_remove_options, app.state.lists_db_path, item_type, tmdb_id, app.state.movies_static_db_path, app.state.tvshows_static_db_path, trakt_user, app.state.tmdb_handler, config_db_path=app.state.config_db_path)
        elif list_name == 'generic_lists':
            result = await asyncio.to_thread(get_generic_lists, app.state.lists_db_path, list_name, item_type, app.state.ext_indexes_db_path, config_db_path=app.state.config_db_path)
        
        if result is not None:
            return JSONResponse(status_code=200, content=result)
        else:
            return PlainTextResponse("Error getting lists", status_code=500)

    @app.get("/next_episodes")
    async def next_episodes(request: Request):
        query = parse_qs_fastapi(request)
        user = query.get("user", [None])[0]
        include_unaired = query.get("include_unaired", ["false"])[0].lower() in ("true", "1", "yes")
        include_watchlists = query.get("include_watchlists", ["false"])[0].lower() in ("true", "1", "yes")
        result = await asyncio.to_thread(
            get_next_episodes,
            app.state.tvshows_dynamic_db_path,
            app.state.tvshows_static_db_path,
            user=user,
            include_unaired=include_unaired,
            include_watchlists=include_watchlists,
            lists_db_path=app.state.lists_db_path,
            config_db_path=app.state.config_db_path,
        )
        if result is not None:
            return send_safe(200, result)
        return PlainTextResponse("Error getting next episodes", status_code=500)

    @app.get("/search_tmdb")
    async def search_handler(request: Request):
        query = parse_qs_fastapi(request)
        query_str = query.get("name", [None])[0]
        item_type = query.get("item_type", ['multi'])[0]
        if not query_str:
            return PlainTextResponse("Missing search query", status_code=400)
        try:
            def _run_search():
                found = search_tmdb(query_str, app.state.tmdb_handler, item_type=item_type)
                from .formatting_utils import attach_show_dropped_flags
                attach_show_dropped_flags(found, app.state.tvshows_static_db_path)
                return found

            results = await asyncio.to_thread(_run_search)
            return JSONResponse(status_code=200, content=results)
        except Exception as e:
            return PlainTextResponse("Error searching TMDb", status_code=500)

    @app.get("/scrape")
    async def scrape(request: Request):
        query = parse_qs_fastapi(request)
        results_limit = 0
        if 'results_limit' in query:
             try:
                 results_limit = int(query['results_limit'][0])
             except ValueError:
                 results_limit = 0
        status, body, content_type = await handle_scrape_request(
            query, 
            app.state.scraper_manager, 
            app.state.movies_static_db_path, 
            app.state.tvshows_static_db_path,
            tmdb_handler=app.state.tmdb_handler,
            results_limit=results_limit,
            global_loop=asyncio.get_running_loop(),
            config_db_path=app.state.config_db_path,
            anime_service=getattr(app.state, 'anime_service', None)
        )
        return send_safe(status, body, content_type)

    @app.get("/fast_start_episode")
    async def fast_start_episode(request: Request):
        query = parse_qs_fastapi(request)
        query['results_limit'] = ['4']
        status, body, content_type = await handle_scrape_request(
            query, app.state.scraper_manager, app.state.movies_static_db_path, app.state.tvshows_static_db_path,
            tmdb_handler=app.state.tmdb_handler, results_limit=4, global_loop=asyncio.get_running_loop(),
            config_db_path=app.state.config_db_path,
            anime_service=getattr(app.state, 'anime_service', None)
        )
        return send_safe(status, body, content_type)

    @app.get("/resolve")
    async def resolve_endpoint(request: Request):
        query = parse_qs_fastapi(request)
        provider = query.get("provider", [None])[0] or query.get("debrid", [None])[0]
        magnet = query.get("magnet", [None])[0] or query.get("url", [None])[0]
        info_hash = query.get("hash", [None])[0]
        title = query.get("title", [""])[0]
        season = query.get("season", [None])[0]
        episode = query.get("episode", [None])[0]
        
        if not provider or not magnet:
            return JSONResponse(status_code=400, content={"success": False, "error": "provider and magnet are required"})
            
        cfg = get_all_config(app.state.config_db_path)
        stream_url = await asyncio.to_thread(resolve_stream, provider, magnet, info_hash, title, season, episode, cfg)
        if stream_url:
            return JSONResponse(status_code=200, content={"success": True, "stream_url": stream_url})
        else:
            return JSONResponse(status_code=404, content={"success": False, "error": "Could not resolve stream"})


    @app.get("/get_genres")
    async def get_genres_handler(request: Request):
        query = parse_qs_fastapi(request)
        item_type = query.get("item_type", [None])[0]
        if not item_type:
             return PlainTextResponse("Missing item_type", status_code=400)
        result = get_genres(app.state.movies_static_db_path, app.state.movies_dynamic_db_path, app.state.tvshows_static_db_path, app.state.tvshows_static_db_path, item_type)
        if result is not None:
            return JSONResponse(status_code=200, content=result)
        return PlainTextResponse("Error getting genres", status_code=500)

    @app.get("/get_external_indexes")
    async def get_external_indexes(request: Request):
        query = parse_qs_fastapi(request)
        media_type = query.get("item_type", [None])[0]
        try:
            with app.state.db_manager.connection(app.state.ext_indexes_db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                if media_type and media_type != 'all':
                    if media_type in ('tv', 'tvshow', 'show'):
                        cursor.execute("SELECT * FROM external_indexes WHERE media_type IN ('tv', 'tvshow', 'show', 'media') OR media_type IS NULL OR media_type = '' ORDER BY id")
                    elif media_type == 'movie':
                        cursor.execute("SELECT * FROM external_indexes WHERE media_type IN ('movie', 'media') OR media_type IS NULL OR media_type = '' ORDER BY id")
                    else:
                        cursor.execute("SELECT * FROM external_indexes WHERE media_type = ? OR media_type = 'media' OR media_type IS NULL OR media_type = '' ORDER BY id", (media_type,))
                else:
                    cursor.execute("SELECT * FROM external_indexes ORDER BY id")
                rows = cursor.fetchall()
                indexes = []
                for row in rows:
                    index_item = dict(row)
                    if 'parameters' in index_item and isinstance(index_item['parameters'], str):
                        try:
                            index_item['parameters'] = json.loads(index_item['parameters'])
                        except json.JSONDecodeError:
                            index_item['parameters'] = {}
                    indexes.append(index_item)
                return JSONResponse(status_code=200, content={"success": True, "indexes": indexes})
        except Exception as e:
            return JSONResponse(status_code=500, content={"success": False, "error": "Error fetching external indexes"})

    @app.get("/get_internal_indexes")
    async def get_int_indexes(request: Request):
        query = parse_qs_fastapi(request)
        media_type = query.get("item_type", [None])[0]
        try:
            indexes = get_internal_indexes(app.state.ext_indexes_db_path, media_type)
            return JSONResponse(status_code=200, content={"success": True, "indexes": indexes})
        except Exception as e:
            return JSONResponse(status_code=500, content={"success": False, "error": "Error fetching internal indexes"})

    @app.get("/internal_index_contents")
    async def int_idx_contents(request: Request):
        query = parse_qs_fastapi(request)
        index_id = query.get("index_id", [None])[0]
        media_type = query.get("item_type", [None])[0]
        if not index_id or not media_type:
            return JSONResponse(status_code=400, content={"success": False, "error": "Missing index_id or item_type"})
        try:
            if media_type == 'movie':
                static_db = app.state.movies_static_db_path
                dynamic_db = app.state.movies_dynamic_db_path
            elif media_type in ('tvshow', 'episode'):
                static_db = app.state.tvshows_static_db_path
                dynamic_db = app.state.tvshows_dynamic_db_path
            explicit_user = query.get("user", [None])[0]
            user = explicit_user or await get_t_user(app) or ""
            include_unaired = query.get("include_unaired", ["false"])[0].lower() in ("true", "1", "yes")
            include_watchlists = query.get("include_watchlists", ["false"])[0].lower() in ("true", "1", "yes")
            results = await asyncio.to_thread(
                get_internal_index_contents,
                app.state.ext_indexes_db_path,
                index_id,
                media_type,
                static_db,
                dynamic_db,
                user=user,
                tags_db_path=app.state.tags_db_path,
                lists_db_path=app.state.lists_db_path,
                config_db_path=app.state.config_db_path,
                include_unaired=include_unaired,
                include_watchlists=include_watchlists,
                next_ep_user=explicit_user,
                trakt_handler=app.state.trakt_handler,
                tmdb_handler=app.state.tmdb_handler,
                trakt_update_queue_path=app.state.trakt_update_queue_path,
            )
            return JSONResponse(status_code=200, content={"success": True, "results": results})
        except Exception as e:
            return JSONResponse(status_code=500, content={"success": False, "error": "Error fetching internal index contents"})

    @app.get("/get_available_languages")
    async def available_languages(request: Request):
        try:
            languages = get_available_languages(app.state.movies_static_db_path)
            return JSONResponse(status_code=200, content={"success": True, "languages": languages})
        except Exception as e:
            return JSONResponse(status_code=500, content={"success": False, "error": "Error fetching languages"})

    @app.get("/tmdb_keywords")
    async def tmdb_keywords(request: Request):
        query = parse_qs_fastapi(request)
        keyword = query.get("keyword", [None])[0]
        item_type = query.get("item_type", [None])[0]
        if not keyword or not item_type:
             return PlainTextResponse("Missing keyword or item_type", status_code=400)
        keywords = app.state.tmdb_handler.get_keywords(keyword, item_type)
        return JSONResponse(status_code=200, content={"success": True, "keywords": keywords})

    @app.get("/providers")
    async def providers_route(request: Request):
        """Returns the TMDB watch-provider catalogue stored in the config DB.

        Query params:
            media_type  — 'movie', 'tv', or omit for all providers
        """
        query = parse_qs_fastapi(request)
        media_type = query.get("media_type", [None])[0]
        providers = get_watch_providers(app.state.config_db_path, media_type)
        return JSONResponse(status_code=200, content={"success": True, "providers": providers})

    @app.get("/force_sync")
    async def force_sync(request: Request):
        asyncio.create_task(sync_lists_and_items(
            app.state.trakt_handler, app.state.tmdb_handler, app.state.movies_static_db_path, app.state.movies_dynamic_db_path,
            app.state.tvshows_static_db_path, app.state.tvshows_dynamic_db_path, app.state.lists_db_path, app.state.trakt_update_queue_path,
            app.state.trakt_queue_worker, username=await get_t_user(app), external_indexes_db_path=app.state.ext_indexes_db_path,
            config_db_path=app.state.config_db_path, tags_db_path=app.state.tags_db_path
        ))
        return JSONResponse(status_code=200, content={"status": "started", "message": "Force sync started"})

    @app.get("/sync_watched")
    async def sync_watched_route(request: Request):
        from resources.lib.sync_engine import sync_providers, bulk_sync_history
        async def _run_watched_sync():
            try:
                await sync_providers(
                    app.state.movies_dynamic_db_path,
                    app.state.tvshows_dynamic_db_path,
                    app.state.trakt_handler,
                    app.state.config_db_path,
                    tvshows_static_db=app.state.tvshows_static_db_path,
                    force=True,
                    tmdb_handler=app.state.tmdb_handler
                )
                bulk_sync_history(
                    app.state.movies_dynamic_db_path,
                    app.state.tvshows_dynamic_db_path,
                    app.state.trakt_handler,
                    app.state.config_db_path,
                    tvshows_static_db=app.state.tvshows_static_db_path
                )
            except Exception as e:
                log(f"[Orac] Error running manual watched sync: {e}", level=LOGERROR)
        asyncio.create_task(_run_watched_sync())
        return JSONResponse(status_code=200, content={"status": "started", "message": "Watched synchronization started"})

    @app.get("/sync_introdb")
    async def sync_introdb_route(request: Request):
        query = parse_qs_fastapi(request)
        limit_val = query.get("limit", [500])[0]
        try:
            max_episodes = int(limit_val)
        except (ValueError, TypeError):
            max_episodes = 500
        from resources.lib.introdb_client import sync_introdb_segments
        async def _run_introdb_sync():
            try:
                await asyncio.to_thread(
                    sync_introdb_segments,
                    app.state.tvshows_static_db_path,
                    tmdb_handler=app.state.tmdb_handler,
                    max_episodes=max_episodes,
                    dynamic_db_path=app.state.tvshows_dynamic_db_path
                )
            except Exception as e:
                log(f"[Orac] Error running on-demand IntroDB sync: {e}", level=LOGERROR)
        asyncio.create_task(_run_introdb_sync())
        return JSONResponse(status_code=200, content={"status": "started", "message": f"IntroDB segment sync started (limit={max_episodes})"})

    @app.get("/sync_tvmaze")
    async def sync_tvmaze_route():
        from resources.lib.config_handler import get_tvmaze_config
        if not get_tvmaze_config(app.state.config_db_path).get("tvmaze_enabled", True):
            return JSONResponse(
                status_code=200,
                content={"status": "disabled", "message": "TVMaze metadata fallback is currently disabled."},
            )
        worker = getattr(app.state, "stale_refresh_worker", None)
        if worker is None:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "message": "Stale episode refresh worker is not initialized."},
            )

        async def _run_tvmaze_sync():
            try:
                await asyncio.to_thread(worker.run_refresh_pass)
            except Exception as e:
                log(f"[Orac] Error running on-demand TVMaze refresh pass: {e}", level=LOGERROR)

        asyncio.create_task(_run_tvmaze_sync())
        return JSONResponse(
            status_code=200,
            content={"status": "started", "message": "TVMaze stale episode metadata refresh started"},
        )

    @app.get("/tags")
    async def get_tags_h(request: Request):
        query = parse_qs_fastapi(request)
        details = query.get("details", ['false'])[0] == 'true'
        from .tags_handler import get_all_tags, get_all_tags_with_counts
        if details:
            tags = get_all_tags_with_counts(app.state.tags_db_path)
        else:
            tags = get_all_tags(app.state.tags_db_path)
        return JSONResponse(status_code=200, content={"success": True, "tags": tags})

    @app.get("/tags/{tag_name}/items")
    async def get_tag_items_route(tag_name: str):
        user = await get_t_user(app) or ""

        def _load_tag_items():
            from .tags_handler import get_items_with_tag
            items = get_items_with_tag(app.state.tags_db_path, tag_name)
            enriched = []
            for item in items:
                m_type = item['media_type']
                m_id = item['tmdb_id']
                try:
                    if m_type == 'movie':
                        status, body, _ = handle_movie_request(m_id, app.state.movies_dynamic_db_path, app.state.movies_static_db_path, app.state.tmdb_handler)
                        if status == 200:
                            data = json.loads(body)
                            data.setdefault('tmdb_id', m_id)
                            data['media_type'] = m_type
                            enriched.append(data)
                    elif m_type in ('show', 'tvshow'):
                        status, body, _ = handle_show_request(
                            m_id,
                            user,
                            app.state.tvshows_static_db_path,
                            app.state.tvshows_dynamic_db_path,
                            app.state.tmdb_handler,
                            config_db_path=app.state.config_db_path,
                        )
                        if status == 200:
                            data = json.loads(body)
                            data.setdefault('tmdb_id', data.get('show_tmdb_id') or m_id)
                            data['media_type'] = m_type
                            enriched.append(data)
                except Exception:
                    continue
            return enriched

        enriched_items = await asyncio.to_thread(_load_tag_items)
        return JSONResponse(status_code=200, content={"success": True, "items": enriched_items})

    @app.get("/tags/{media_type}/{tmdb_id}")
    async def get_tags_for_item_route(media_type: str, tmdb_id: int):
        from .tags_handler import get_tags_for_item
        tags = get_tags_for_item(app.state.tags_db_path, media_type, tmdb_id)
        return JSONResponse(status_code=200, content={"success": True, "tags": tags})

    @app.get("/recommendations/movies")
    async def rec_movies(request: Request):
        query = parse_qs_fastapi(request)
        user = query.get("user", [None])[0] or await get_t_user(app) or ""
        from resources.lib.recommendations_handler import get_recommendations_async
        result = await get_recommendations_async(user, app.state.movies_dynamic_db_path, app.state.movies_static_db_path, app.state.tmdb_handler)
        return JSONResponse(status_code=200, content=result)

    @app.get("/recommendations/item")
    async def rec_item(request: Request):
        query = parse_qs_fastapi(request)
        media_type = query.get("media_type", ["movie"])[0]
        tmdb_id_raw = query.get("tmdb_id", [None])[0]
        if not tmdb_id_raw:
            return JSONResponse(status_code=400, content={"error": "Missing tmdb_id"})
        try:
            tmdb_id = int(tmdb_id_raw)
        except (ValueError, TypeError):
            return JSONResponse(status_code=400, content={"error": "Invalid tmdb_id"})
        try:
            page = max(1, int(query.get("page", ["1"])[0]))
        except (ValueError, TypeError):
            page = 1
        exclude_watched = str(query.get("exclude_watched", ["true"])[0]).strip().lower() not in ("false", "0", "no")
        from resources.lib.recommendations_handler import get_item_recommendations_async
        result = await get_item_recommendations_async(
            media_type=media_type,
            tmdb_id=tmdb_id,
            movies_dynamic_db_path=app.state.movies_dynamic_db_path,
            movies_static_db_path=app.state.movies_static_db_path,
            tvshows_dynamic_db_path=app.state.tvshows_dynamic_db_path,
            tvshows_static_db_path=app.state.tvshows_static_db_path,
            tmdb_handler=app.state.tmdb_handler,
            page=page,
            exclude_watched=exclude_watched,
        )
        return JSONResponse(status_code=200, content=result)

    @app.get("/collections/movies")
    async def collections_movies(request: Request):
        query = parse_qs_fastapi(request)
        user = query.get("user", [None])[0] or await get_t_user(app) or ""
        status, body, content_type = await asyncio.to_thread(
            handle_collections_request,
            app.state.movies_static_db_path,
            app.state.movies_dynamic_db_path,
            tmdb_handler=app.state.tmdb_handler,
            user=user,
        )
        return send_safe(status, body, content_type)

    @app.get("/reviews")
    async def reviews_route(request: Request):
        query = parse_qs_fastapi(request)
        tmdb_id = query.get('tmdb_id', [None])[0]
        if not tmdb_id:
            return JSONResponse(status_code=400, content={'success': False, 'error': 'Missing tmdb_id'})
        media_type = query.get('media_type', ['movie'])[0]
        try:
            max_reviews = int(query.get('max_reviews', ['20'])[0])
        except Exception:
            max_reviews = 20

        reviews = []
        if app.state.tmdb_handler:
            reviews = app.state.tmdb_handler.get_reviews(tmdb_id, media_type=media_type, max_reviews=max_reviews)
        else:
            try:
                from resources.lib.tmdb_handler import TMDbAPI
                from resources.lib.config_handler import get_config_value
                api_key = get_config_value('tmdb_api_key', app.state.config_db_path)
                if api_key:
                    handler = TMDbAPI(api_key=api_key, static_db_path=app.state.movies_static_db_path)
                    reviews = handler.get_reviews(tmdb_id, media_type=media_type, max_reviews=max_reviews)
            except Exception as e:
                log(f"[Orac] Error initializing TMDbAPI in reviews_route: {e}", level=LOGWARNING)
        if media_type == 'movie':
            try:
                with db_connect(app.state.movies_static_db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT title, year FROM movies WHERE tmdb_id = ?", (tmdb_id,))
                    row = cursor.fetchone()
                    if row:
                        title, year = row
                        from .metacritic_scraper import MetacriticScraper
                        mc = MetacriticScraper()
                        mc_reviews = mc.get_reviews(title, year)
                        if mc_reviews:
                            reviews = mc_reviews + reviews
            except Exception:
                pass
        return JSONResponse(status_code=200, content={'success': True, 'reviews': reviews})

    def _resolve_tmdb_handler():
        if app.state.tmdb_handler:
            return app.state.tmdb_handler
        try:
            from resources.lib.tmdb_handler import TMDbAPI
            from resources.lib.config_handler import get_config_value
            api_key = get_config_value('tmdb_api_key', app.state.config_db_path)
            if api_key:
                return TMDbAPI(api_key=api_key, static_db_path=app.state.movies_static_db_path)
        except Exception as e:
            log(f"[Orac] Error initializing TMDbAPI for person route: {e}", level=LOGWARNING)
        return None

    @app.get("/person/search")
    async def person_search_route(request: Request):
        query = parse_qs_fastapi(request)
        q = (query.get('query', [None])[0] or query.get('q', [None])[0] or '').strip()
        if not q:
            return JSONResponse(status_code=400, content={'success': False, 'error': 'Missing query'})
        try:
            page = int(query.get('page', ['1'])[0])
        except Exception:
            page = 1
        handler = _resolve_tmdb_handler()
        if not handler:
            return JSONResponse(status_code=503, content={'success': False, 'error': 'TMDB API key not configured in Orac'})
        data = await asyncio.to_thread(handler._get, "/search/person", params={"query": q, "language": "en", "page": page})
        return JSONResponse(status_code=200, content=data or {"results": []})

    @app.get("/person/{person_id}")
    async def person_details_route(person_id: int):
        handler = _resolve_tmdb_handler()
        if not handler:
            return JSONResponse(status_code=503, content={'success': False, 'error': 'TMDB API key not configured in Orac'})
        data = await asyncio.to_thread(
            handler._get,
            f"/person/{person_id}",
            params={"language": "en", "append_to_response": "external_ids,combined_credits"},
        )
        if not data:
            return JSONResponse(status_code=404, content={'success': False, 'error': 'Person not found'})
        return JSONResponse(status_code=200, content=data)

    @app.get("/discover/{item_type}")
    async def discover_route(item_type: str, request: Request):
        if item_type.lower() == 'anime':
            return await discover_anime_route(request)
        query = parse_qs_fastapi(request)

        def _run_discover():
            conn = None
            try:
                conn = app.state.db_manager.get_connection(app.state.ext_indexes_db_path)
                cursor = conn.cursor()
                return handle_discover_request(
                    item_type,
                    query,
                    app.state.tmdb_handler,
                    cursor,
                    trakt_handler=getattr(app.state, 'trakt_handler', None),
                    tvshows_static_db_path=app.state.tvshows_static_db_path,
                )
            finally:
                if conn:
                    conn.close()

        try:
            status, body, content_type = await asyncio.to_thread(_run_discover)
            return send_safe(status, body, content_type)
        except Exception:
            return PlainTextResponse("Database error", status_code=500)

    @app.get("/discover/trakt")
    @app.get("/api/web/discover/trakt")
    async def discover_trakt_route(request: Request):
        query = parse_qs_fastapi(request)

        def _run_discover_trakt():
            conn = None
            try:
                conn = app.state.db_manager.get_connection(app.state.ext_indexes_db_path)
                cursor = conn.cursor()
                from .trakt_calendar_handler import handle_trakt_calendar_request
                return handle_trakt_calendar_request(
                    query, getattr(app.state, 'trakt_handler', None), cursor
                )
            finally:
                if conn:
                    conn.close()

        try:
            status, body, content_type = await asyncio.to_thread(_run_discover_trakt)
            return send_safe(status, body, content_type)
        except Exception as e:
            log(f"Error in discover_trakt_route: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"error": str(e)})

    @app.get("/discover/anime")
    @app.get("/api/web/discover/anime")
    async def discover_anime_route(request: Request):
        query = parse_qs_fastapi(request)
        svc = _get_anime_service()
        creds = get_anilist_credentials(app.state.config_db_path)

        list_type = query.get("preset", query.get("list_type", query.get("name", ["trending"])))[0]
        page = int(query.get("page", [1])[0] or 1)
        per_page = int(query.get("per_page", [50])[0] or 50)
        season = query.get("season", [None])[0]
        season_year_raw = query.get("season_year", query.get("year", [None]))[0]
        season_year = int(season_year_raw) if season_year_raw and str(season_year_raw).isdigit() else None
        search_q = query.get("search", query.get("q", [None]))[0]
        genre = query.get("genre", [None])[0]
        username = query.get("username", query.get("user", [None]))[0] or creds.get("user") or None

        min_rating_raw = query.get("min_rating", query.get("rating", query.get("vote_average.gte", [None])))[0]
        min_rating = float(min_rating_raw) if min_rating_raw and str(min_rating_raw).replace('.', '', 1).isdigit() else None
        year_gte_raw = query.get("year_gte", query.get("primary_release_date.gte", query.get("first_air_date.gte", [None])))[0]
        year_gte = int(str(year_gte_raw).split('-')[0]) if year_gte_raw and str(year_gte_raw).split('-')[0].isdigit() else None
        year_lte_raw = query.get("year_lte", query.get("primary_release_date.lte", query.get("first_air_date.lte", [None])))[0]
        year_lte = int(str(year_lte_raw).split('-')[0]) if year_lte_raw and str(year_lte_raw).split('-')[0].isdigit() else None

        res = await asyncio.to_thread(
            fetch_anime_list,
            list_type=list_type,
            page=page,
            per_page=per_page,
            season=season,
            season_year=season_year,
            search=search_q,
            genre=genre,
            username=username,
            token=creds.get("token") or None,
            anime_service=svc,
            min_rating=min_rating,
            year_gte=year_gte,
            year_lte=year_lte,
        )
        items = res.get("results", []) if res.get("success") else []
        return JSONResponse(status_code=200, content=items)

    @app.get("/api/web/trakt/genres")
    async def trakt_genres_api():
        try:
            from .trakt_calendar_handler import get_trakt_genres
            genres = get_trakt_genres(getattr(app.state, 'trakt_handler', None))
            return JSONResponse(status_code=200, content={"success": True, "genres": genres})
        except Exception as e:
            log(f"Error fetching Trakt genres: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/system/restart")
    async def web_system_restart():
        """Restarts the Orac Server process."""
        try:
            trigger_server_restart(1.0)
            return JSONResponse(status_code=200, content={"success": True, "message": "Server restarting..."})
        except Exception as e:
            log(f"[Orac] Error in /api/web/system/restart: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # --- WEB DASHBOARD ROUTES ---
    @app.get("/api/web/scrapers")
    async def web_scrapers_api():
        try:
            # Assuming scrapers.db is in the CWD (where run_server.py is running from)
            scraper_db = ScraperDB('scrapers.db')
            metrics = scraper_db.get_all_scrapers()
            return JSONResponse(status_code=200, content={"success": True, "scrapers": metrics})
        except Exception as e:
            log(f"Error fetching scraper metrics for dashboard: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/api/web/platforms")
    async def web_platforms_api():
        try:
            with db_connect(app.state.config_db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT key, value FROM config")
                rows = cursor.fetchall()
                
                # Normalize keys slightly in case of duplicates or variants
                data = {row[0]: row[1] for row in rows}
                
                platforms = []
                
                trakt_user = data.get('trakt_user') or data.get('trakt.user')
                trakt_token = data.get('trakt_token') or data.get('trakt.token')
                is_trakt_auth = bool(trakt_user and trakt_token and trakt_user not in ('empty_setting', '') and trakt_token not in ('empty_setting', ''))
                # Trakt is static - always present in the platforms list
                trakt_reauth = (data.get('trakt_reauth_required') == 'true')
                platforms.append({
                    "name": "Trakt",
                    "id": "trakt",
                    "username": (trakt_user if is_trakt_auth else ""),
                    "authenticated": is_trakt_auth,
                    "can_auth": True,
                    "reauth_required": trakt_reauth
                })
                
                simkl_user = data.get('simkl.user') or data.get('simkl_user')
                simkl_token = data.get('simkl.token') or data.get('simkl_token')
                is_simkl_auth = bool(simkl_user and simkl_token and simkl_user not in ('empty_setting', '') and simkl_token not in ('empty_setting', ''))
                # Simkl is static - always present in the platforms list
                platforms.append({
                    "name": "Simkl",
                    "id": "simkl",
                    "username": (simkl_user if is_simkl_auth else ""),
                    "authenticated": is_simkl_auth,
                    "can_auth": True
                })

                punchplay_user = data.get('punchplay.user')
                punchplay_token = data.get('punchplay.token')
                is_punchplay_auth = bool(punchplay_user and punchplay_token and punchplay_user not in ('empty_setting', '') and punchplay_token not in ('empty_setting', ''))
                # PunchPlay is static - always present in the platforms list
                platforms.append({
                    "name": "PunchPlay",
                    "id": "punchplay",
                    "username": (punchplay_user if is_punchplay_auth else ""),
                    "authenticated": is_punchplay_auth,
                    "can_auth": True
                })

                anilist_user = data.get('anilist.user') or data.get('anilist_user')
                anilist_token = data.get('anilist.token') or data.get('anilist_token')
                is_anilist_auth = bool(
                    (anilist_user and anilist_user not in ('empty_setting', '')) or
                    (anilist_token and anilist_token not in ('empty_setting', ''))
                )
                platforms.append({
                    "name": "AniList",
                    "id": "anilist",
                    "username": (anilist_user if (anilist_user and anilist_user not in ('empty_setting', '')) else ("Authorised" if is_anilist_auth else "")),
                    "authenticated": is_anilist_auth,
                    "can_auth": True
                })


                tmdb_user = data.get('tmdb_user') or data.get('tmdb.user')
                is_tmdb_auth = bool(tmdb_user and tmdb_user not in ('empty_setting', ''))
                # TMDb is static - always present in the platforms list
                platforms.append({
                    "name": "TMDb",
                    "id": "tmdb",
                    "username": (tmdb_user if is_tmdb_auth else ""),
                    "authenticated": is_tmdb_auth,
                    "can_auth": True
                })
                
                mdblist_api = data.get('mdblist_api')
                mdblist_user = data.get('mdblist.user') or data.get('mdblist_user')
                is_mdblist_auth = bool(mdblist_api and mdblist_api not in ('empty_setting', ''))
                
                # MDBList is static - always present in the platforms list
                platforms.append({
                    "name": "MDBList",
                    "id": "mdblist",
                    "username": (mdblist_user if (mdblist_user and mdblist_user not in ('empty_setting', '')) else ("Authorised" if is_mdblist_auth else "")),
                    "authenticated": is_mdblist_auth,
                    "can_auth": True
                })
                
                fanart_api = data.get('fanart_api_key')
                fanart_storage_mode = data.get('fanart_storage_mode') or 'URL'
                is_fanart_auth = bool(fanart_api and fanart_api not in ('empty_setting', ''))
                
                # Fanart is static - always present in the platforms list
                platforms.append({
                    "name": "Fanart",
                    "id": "fanart",
                    "username": ("Authorised" if is_fanart_auth else ""),
                    "authenticated": is_fanart_auth,
                    "storage_mode": fanart_storage_mode,
                    "can_auth": True
                })

                aio_user = data.get('aio.username')
                aio_pass = data.get('aio.password')
                aio_instance = data.get('aiostreams_instance') or "0"
                aio_custom_url = data.get('aio.custom_url')
                is_aio_auth = bool(
                    aio_user and aio_user not in ('empty_setting', '') and
                    aio_pass and aio_pass not in ('empty_setting', '') and
                    (aio_instance != "1" or (aio_custom_url and aio_custom_url not in ('empty_setting', '')))
                )
                
                # AIOStreams is static - always present in the platforms list
                platforms.append({
                    "name": "AIOStreams",
                    "id": "aiostreams",
                    "username": (aio_user if is_aio_auth else ""),
                    "password": (aio_pass if (is_aio_auth and aio_pass != 'empty_setting') else ""),
                    "authenticated": is_aio_auth,
                    "instance": aio_instance,
                    "custom_url": aio_custom_url if (aio_custom_url and aio_custom_url != 'empty_setting') else '',
                    "can_auth": True
                })
                
                trakt_to_mdblist_sync_enabled = (data.get('trakt_to_mdblist_sync') == 'true')
                tvmaze_enabled = (str(data.get('tvmaze_enabled', 'true')).strip().lower() == 'true')
                    
                return JSONResponse(status_code=200, content={
                    "success": True, 
                    "platforms": platforms,
                    "fanart_storage_mode": fanart_storage_mode,
                    "trakt_to_mdblist_sync": trakt_to_mdblist_sync_enabled,
                    "tvmaze_enabled": tvmaze_enabled
                })
        except Exception as e:
            log(f"Error fetching platform tokens from config DB: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/trakt_to_mdblist_sync")
    async def update_trakt_to_mdblist_sync_api(request: Request):
        try:
            body = await request.json()
            enabled = bool(body.get("enabled", False))
            val_str = "true" if enabled else "false"
            success = update_config_values({"trakt_to_mdblist_sync": val_str}, app.state.config_db_path)
            log(f"[Orac] Updated Trakt -> MDBList sync toggle to: {val_str}", level=LOGINFO)
            return JSONResponse(status_code=200 if success else 500, content={"success": success, "enabled": enabled})
        except Exception as e:
            log(f"Error updating Trakt -> MDBList sync setting: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/tvmaze_enrichment")
    async def update_tvmaze_enrichment_api(request: Request):
        try:
            body = await request.json()
            enabled = bool(body.get("enabled", True))
            val_str = "true" if enabled else "false"
            success = update_config_values({"tvmaze_enabled": val_str}, app.state.config_db_path)
            log(f"[TVMaze] Updated TVMaze metadata enrichment toggle to: {val_str}", level=LOGINFO)
            return JSONResponse(status_code=200 if success else 500, content={"success": success, "enabled": enabled})
        except Exception as e:
            log(f"Error updating TVMaze metadata enrichment setting: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # In-memory store for PKCE sessions
    _pkce_sessions = {}
    _pkce_lock = threading.Lock()

    def _cleanup_pkce_sessions():
        now = time.time()
        with _pkce_lock:
            expired = [k for k, v in _pkce_sessions.items() if now - v.get("created_at", 0) > 900]
            for k in expired:
                _pkce_sessions.pop(k, None)

    @app.post("/api/web/platforms/trakt/start_auth")
    async def web_trakt_start_auth_api(request: Request):
        try:
            _cleanup_pkce_sessions()
            client_id = get_trakt_client_id(app.state.config_db_path)
            redirect_uri = get_config_value("trakt_redirect_uri", app.state.config_db_path) or "http://localhost:5555/api/web/platforms/trakt/callback"

            # 1. Generate PKCE pair
            code_verifier = secrets.token_urlsafe(64)
            digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
            code_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
            state = secrets.token_urlsafe(16)

            with _pkce_lock:
                _pkce_sessions[state] = {
                    "code_verifier": code_verifier,
                    "redirect_uri": redirect_uri,
                    "created_at": time.time(),
                    "completed": False,
                    "username": None
                }

            auth_url = (
                f"https://trakt.tv/oauth/authorize"
                f"?response_type=code"
                f"&client_id={client_id}"
                f"&redirect_uri={quote(redirect_uri, safe='')}"
                f"&code_challenge={code_challenge}"
                f"&code_challenge_method=S256"
                f"&state={state}"
            )

            # 2. Also fetch device code as secondary option
            device_code = None
            user_code = None
            verification_url = "https://auth.trakt.tv/activate"
            expires_in = 600
            interval = 5

            try:
                dev_url = "https://api.trakt.tv/oauth/device/code"
                dev_headers = {
                    "Content-Type": "application/json",
                    "trakt-api-version": "2",
                    "trakt-api-key": client_id
                }
                dev_resp = requests.post(dev_url, json={"client_id": client_id}, headers=dev_headers, timeout=5)
                if dev_resp.status_code == 200:
                    dev_data = dev_resp.json()
                    device_code = dev_data.get("device_code")
                    user_code = dev_data.get("user_code")
                    verification_url = dev_data.get("verification_url") or "https://auth.trakt.tv/activate"
                    expires_in = dev_data.get("expires_in", 600)
                    interval = dev_data.get("interval", 5)
            except Exception as dev_err:
                log(f"[Trakt] Device code fetch error (non-fatal): {dev_err}", level=LOGWARNING)

            return JSONResponse(status_code=200, content={
                "success": True,
                "auth_url": auth_url,
                "state": state,
                "redirect_uri": redirect_uri,
                "device_code": device_code,
                "user_code": user_code,
                "verification_url": verification_url,
                "expires_in": expires_in,
                "interval": interval
            })
        except Exception as e:
            log(f"Error starting Trakt authentication: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/api/web/platforms/trakt/callback", response_class=HTMLResponse)
    async def web_trakt_callback_api(
        code: str = None,
        state: str = None,
        error: str = None,
        error_description: str = None
    ):
        if error:
            log(f"[Trakt] OAuth error callback: {error} - {error_description}", level=LOGWARNING)
            return HTMLResponse(
                f"""<!DOCTYPE html><html><head><title>Trakt Error</title>
                <style>body{{background:#0f172a;color:#f87171;font-family:system-ui,-apple-system,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;}}
                .card{{background:#1e293b;padding:2.5rem;border-radius:1rem;text-align:center;max-width:440px;border:1px solid #334155;}}
                h2{{margin:0 0 1rem;color:#f87171;}}p{{color:#94a3b8;font-size:0.95rem;}}
                a{{display:inline-block;margin-top:1.5rem;background:#475569;color:#fff;padding:0.6rem 1.25rem;border-radius:0.5rem;text-decoration:none;font-weight:500;}}
                </style></head><body><div class="card"><h2>Authorization Failed</h2><p>{error_description or error}</p><a href="/#services">Return to Dashboard</a></div></body></html>""",
                status_code=400
            )

        if not code or not state:
            return HTMLResponse("<h3>Missing code or state parameter</h3>", status_code=400)

        with _pkce_lock:
            session = _pkce_sessions.get(state)

        if not session:
            return HTMLResponse(
                """<!DOCTYPE html><html><head><title>Session Expired</title>
                <style>body{background:#0f172a;color:#fff;font-family:system-ui,-apple-system,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;}
                .card{background:#1e293b;padding:2.5rem;border-radius:1rem;text-align:center;max-width:440px;border:1px solid #334155;}
                a{display:inline-block;margin-top:1.5rem;background:#6366f1;color:#fff;padding:0.6rem 1.25rem;border-radius:0.5rem;text-decoration:none;font-weight:500;}
                </style></head><body><div class="card"><h2 style="color:#fbbf24;">Session Expired</h2><p style="color:#94a3b8;">This authorization session has expired. Please try connecting Trakt again from the Orac Services tab.</p><a href="/#services">Return to Dashboard</a></div></body></html>""",
                status_code=400
            )

        client_id = get_trakt_client_id(app.state.config_db_path)
        redirect_uri = session.get("redirect_uri") or "http://localhost:5555/api/web/platforms/trakt/callback"
        code_verifier = session.get("code_verifier")

        # Exchange authorization code + code_verifier for tokens
        token_url = "https://api.trakt.tv/oauth/token"
        headers = {
            "Content-Type": "application/json",
            "trakt-api-version": "2",
            "trakt-api-key": client_id
        }
        payload = {
            "code": code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier
        }

        try:
            resp = requests.post(token_url, json=payload, headers=headers, timeout=12)
            if resp.status_code != 200:
                log(f"[Trakt] Token exchange failed ({resp.status_code}): {resp.text}", level=LOGERROR)
                return HTMLResponse(
                    f"""<!DOCTYPE html><html><head><title>Token Error</title>
                    <style>body{{background:#0f172a;color:#f87171;font-family:system-ui,-apple-system,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;}}
                    .card{{background:#1e293b;padding:2.5rem;border-radius:1rem;text-align:center;max-width:440px;border:1px solid #334155;}}
                    a{{display:inline-block;margin-top:1.5rem;background:#475569;color:#fff;padding:0.6rem 1.25rem;border-radius:0.5rem;text-decoration:none;font-weight:500;}}
                    </style></head><body><div class="card"><h2>Token Exchange Failed</h2><p style="color:#94a3b8;">Trakt returned HTTP {resp.status_code}.</p><a href="/#services">Try Again</a></div></body></html>""",
                    status_code=400
                )

            data = resp.json()
            access_token = data.get("access_token")
            refresh_token = data.get("refresh_token")
            expires_in = data.get("expires_in", 7776000)

            user_headers = {
                "Content-Type": "application/json",
                "trakt-api-version": "2",
                "trakt-api-key": client_id,
                "Authorization": f"Bearer {access_token}"
            }
            user_resp = requests.get("https://api.trakt.tv/users/me", headers=user_headers, timeout=10)
            username = "trakt_user"
            if user_resp.status_code == 200:
                user_data = user_resp.json()
                username = user_data.get("username") or user_data.get("ids", {}).get("slug") or "trakt_user"

            expires_at = str(time.time() + expires_in)
            update_config_values({
                "trakt_user": username,
                "trakt.user": username,
                "trakt_token": access_token,
                "trakt.token": access_token,
                "trakt_refresh": refresh_token,
                "trakt.refresh": refresh_token,
                "trakt_expires": expires_at,
                "client_id": client_id,
                "client_secret": "",
                "trakt_token_refreshed": str(int(time.time())),
                "trakt_reauth_required": "false"
            }, app.state.config_db_path)

            with _pkce_lock:
                session["completed"] = True
                session["username"] = username

            if hasattr(app.state, 'trakt_auth') and app.state.trakt_auth:
                app.state.trakt_auth.reload_credentials()

            log(f"[Trakt] PKCE authorization successful for user: {username}", level=LOGINFO)

            return HTMLResponse(
                f"""<!DOCTYPE html><html><head><title>Trakt Connected</title>
                <style>
                  body{{background:#0f172a;color:#f8fafc;font-family:system-ui,-apple-system,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;}}
                  .card{{background:#1e293b;padding:2.5rem;border-radius:1rem;text-align:center;max-width:440px;box-shadow:0 20px 25px -5px rgba(0,0,0,0.4);border:1px solid rgba(51,65,85,0.7);}}
                  .icon{{width:64px;height:64px;margin:0 auto 1.25rem;border-radius:50%;background:rgba(16,185,129,0.15);display:flex;align-items:center;justify-content:center;color:#34d399;font-size:2rem;font-weight:bold;}}
                  h2{{margin:0 0 0.5rem;font-size:1.5rem;}}
                  p{{color:#94a3b8;font-size:0.95rem;margin:0 0 1.5rem;line-height:1.5;}}
                  .badge{{display:inline-block;padding:0.35rem 0.85rem;background:rgba(99,102,241,0.2);color:#818cf8;border-radius:9999px;font-weight:600;font-size:0.9rem;margin-bottom:1.5rem;}}
                  a{{display:inline-block;background:#6366f1;color:#fff;padding:0.75rem 1.5rem;border-radius:0.5rem;text-decoration:none;font-weight:600;transition:background 0.2s;}}
                  a:hover{{background:#4f46e5;}}
                </style>
                <script>
                  if (window.opener) {{
                    try {{ window.opener.postMessage({{ type: 'trakt_auth_complete', username: '{username}' }}, '*'); }} catch(e) {{}}
                    setTimeout(function() {{ window.close(); }}, 1800);
                  }} else {{
                    setTimeout(function() {{ window.location.href = '/#services'; }}, 2000);
                  }}
                </script>
                </head><body>
                <div class="card">
                  <div class="icon">✓</div>
                  <h2>Trakt Connected!</h2>
                  <div class="badge">@{username}</div>
                  <p>Your Trakt account has been successfully linked to Orac. This window will close automatically.</p>
                  <a href="/#services">Return to Orac</a>
                </div>
                </body></html>"""
            )
        except Exception as e:
            log(f"[Trakt] Error during token exchange: {e}", level=LOGERROR)
            return HTMLResponse(f"<h3>Internal error during token exchange: {e}</h3>", status_code=500)

    @app.post("/api/web/platforms/trakt/check_auth")
    async def web_trakt_check_auth_api(request: Request):
        try:
            body = await request.json()
            state = (body.get("state") or "").strip()
            device_code = (body.get("device_code") or "").strip()

            # 1. Check if PKCE session completed
            if state:
                with _pkce_lock:
                    session = _pkce_sessions.get(state)
                    if session and session.get("completed"):
                        username = session.get("username") or "trakt_user"
                        return JSONResponse(status_code=200, content={"success": True, "username": username})

            # 2. Check Device Code flow
            if not device_code:
                return JSONResponse(status_code=200, content={"success": False, "status": "pending", "error": "Approval pending"})

            client_id = get_trakt_client_id(app.state.config_db_path)
            client_secret = get_trakt_client_secret(app.state.config_db_path)

            url = "https://api.trakt.tv/oauth/device/token"
            headers = {
                "Content-Type": "application/json",
                "trakt-api-version": "2",
                "trakt-api-key": client_id
            }
            payload = {
                "code": device_code,
                "client_id": client_id
            }
            if client_secret and client_secret not in ('empty_setting', ''):
                payload["client_secret"] = client_secret

            resp = requests.post(url, json=payload, headers=headers, timeout=10)
            if resp.status_code == 400:
                return JSONResponse(status_code=200, content={"success": False, "status": "pending", "error": "Approval pending"})
            elif resp.status_code != 200:
                return JSONResponse(status_code=200, content={"success": False, "status": "pending", "error": f"Trakt response {resp.status_code}"})

            data = resp.json()
            access_token = data.get("access_token")
            refresh_token = data.get("refresh_token")
            expires_in = data.get("expires_in", 7776000)

            if not access_token:
                return JSONResponse(status_code=200, content={"success": False, "status": "pending", "error": "No access token returned"})

            # Fetch username from /users/me
            user_headers = {
                "Content-Type": "application/json",
                "trakt-api-version": "2",
                "trakt-api-key": client_id,
                "Authorization": f"Bearer {access_token}"
            }
            user_resp = requests.get("https://api.trakt.tv/users/me", headers=user_headers, timeout=10)
            username = "trakt_user"
            if user_resp.status_code == 200:
                user_data = user_resp.json()
                username = user_data.get("username") or user_data.get("ids", {}).get("slug") or "trakt_user"

            expires_at = str(time.time() + expires_in)
            success = update_config_values({
                "trakt_user": username,
                "trakt.user": username,
                "trakt_token": access_token,
                "trakt.token": access_token,
                "trakt_refresh": refresh_token,
                "trakt.refresh": refresh_token,
                "trakt_expires": expires_at,
                "client_id": client_id,
                "client_secret": (client_secret or ""),
                "trakt_token_refreshed": str(int(time.time())),
                "trakt_reauth_required": "false"
            }, app.state.config_db_path)

            if hasattr(app.state, 'trakt_auth') and app.state.trakt_auth:
                app.state.trakt_auth.reload_credentials()

            if success:
                log(f"[Trakt] Successfully authorised as user: {username}", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True, "username": username})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to save Trakt tokens in config database"})
        except Exception as e:
            log(f"Error checking Trakt authentication: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/trakt/revoke")
    async def web_trakt_revoke_api():
        try:
            token = get_config_value("trakt_token", app.state.config_db_path) or get_config_value("trakt.token", app.state.config_db_path)
            client_id = get_trakt_client_id(app.state.config_db_path)
            client_secret = get_trakt_client_secret(app.state.config_db_path)
            if token and token not in ('empty_setting', ''):
                try:
                    headers = {"Content-Type": "application/json", "trakt-api-version": "2", "trakt-api-key": client_id}
                    revoke_data = {"token": token, "client_id": client_id}
                    if client_secret and client_secret not in ('empty_setting', ''):
                        revoke_data["client_secret"] = client_secret
                    requests.post("https://api.trakt.tv/oauth/revoke", json=revoke_data, headers=headers, timeout=5)
                except Exception:
                    pass

            clear_trakt_config(app.state.config_db_path)
            update_config_values({
                "trakt_user": "empty_setting",
                "trakt.user": "empty_setting",
                "trakt_token": "empty_setting",
                "trakt.token": "empty_setting",
                "trakt_refresh": "empty_setting",
                "trakt.refresh": "empty_setting",
                "trakt_expires": "empty_setting"
            }, app.state.config_db_path)

            if hasattr(app.state, 'trakt_auth') and app.state.trakt_auth:
                app.state.trakt_auth.reload_credentials()

            log(f"[Trakt] Successfully revoked Trakt authorisation", level=LOGINFO)
            return JSONResponse(status_code=200, content={"success": True})
        except Exception as e:
            log(f"Error revoking Trakt authorisation: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/simkl/start_auth")
    async def web_simkl_start_auth_api():
        try:
            from resources.lib.simkl_api import (
                get_effective_simkl_client_id,
                simkl_post,
                SIMKL_APP_NAME
            )
            from resources.lib.version import __version__

            client_id = get_effective_simkl_client_id(app.state.config_db_path)

            url = "https://api.simkl.com/oauth2/device"
            headers = {
                "User-Agent": f"{SIMKL_APP_NAME}/{__version__}",
                "Content-Type": "application/x-www-form-urlencoded"
            }
            data = {
                "client_id": client_id,
                "scope": "media:read media:write"
            }
            resp = simkl_post(url, headers=headers, data=data, timeout=10)
            if resp.status_code != 200:
                err_text = resp.text.strip()
                log(f"[Simkl] Error starting V2 auth ({resp.status_code}): {err_text}", level=LOGERROR)
                return JSONResponse(status_code=400, content={"success": False, "error": f"Simkl error ({resp.status_code}): {err_text or 'Failed to get device PIN'}"})

            data = resp.json()
            device_code = data.get("device_code")
            user_code = data.get("user_code")
            verification_url = data.get("verification_uri_complete") or f"https://simkl.com/pin?user_code={user_code}"
            expires_in = data.get("expires_in", 900)
            interval = data.get("interval", 5)

            if not hasattr(app.state, "_simkl_device_codes"):
                app.state._simkl_device_codes = {}
            if user_code:
                app.state._simkl_device_codes[user_code] = device_code

            return JSONResponse(status_code=200, content={
                "success": True,
                "user_code": user_code,
                "device_code": device_code,
                "verification_url": verification_url,
                "expires_in": expires_in,
                "interval": interval
            })
        except Exception as e:
            log(f"Error starting Simkl authentication: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/simkl/check_auth")
    async def web_simkl_check_auth_api(request: Request):
        try:
            from resources.lib.simkl_api import (
                get_effective_simkl_client_id,
                simkl_post,
                simkl_get,
                get_simkl_params,
                get_simkl_headers,
                SIMKL_APP_NAME
            )
            from resources.lib.version import __version__
            import time

            body = await request.json()
            user_code = (body.get("user_code") or "").strip()
            device_code = (body.get("device_code") or "").strip()

            if not device_code and hasattr(app.state, "_simkl_device_codes"):
                device_code = app.state._simkl_device_codes.get(user_code, "")

            if not device_code:
                return JSONResponse(status_code=400, content={"success": False, "error": "Missing device code"})

            client_id = get_effective_simkl_client_id(app.state.config_db_path)

            url = "https://api.simkl.com/oauth2/token"
            headers = {
                "User-Agent": f"{SIMKL_APP_NAME}/{__version__}",
                "Content-Type": "application/x-www-form-urlencoded"
            }
            data = {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": client_id,
                "device_code": device_code
            }

            resp = simkl_post(url, headers=headers, data=data, timeout=10)

            if resp.status_code == 200:
                token_data = resp.json()
                access_token = token_data.get("access_token")
                refresh_token = token_data.get("refresh_token") or ""
                expires_in = token_data.get("expires_in", 604800)
                expires_at = time.time() + expires_in

                # Fetch account settings to get username and user_id
                settings_url = "https://api.simkl.com/users/settings"
                headers_user = get_simkl_headers(token=access_token, client_id=client_id)
                user_resp = simkl_get(settings_url, params=get_simkl_params(client_id), headers=headers_user, timeout=10)
                username = "simkl_user"
                user_id = ""
                if user_resp.status_code == 200:
                    user_data = user_resp.json() if isinstance(user_resp.json(), dict) else {}
                    if "user" in user_data:
                        username = str(user_data["user"].get("name") or "simkl_user")
                    user_id = str(user_data.get("account", {}).get("id") or user_data.get("user", {}).get("id") or "")

                # Save in config.db
                cfg_updates = {
                    "simkl.user": username,
                    "simkl_user": username,
                    "simkl.token": access_token,
                    "simkl_token": access_token,
                    "simkl.refresh_token": refresh_token,
                    "simkl_refresh_token": refresh_token,
                    "simkl.expires_at": str(expires_at),
                    "simkl.client": client_id
                }
                if user_id:
                    cfg_updates["simkl.user_id"] = user_id
                    cfg_updates["simkl_user_id"] = user_id

                success = update_config_values(cfg_updates, app.state.config_db_path)

                if hasattr(app.state, "_simkl_device_codes") and user_code in app.state._simkl_device_codes:
                    del app.state._simkl_device_codes[user_code]

                if success:
                    log(f"[Simkl] Successfully authorised as user: {username} (AUTH V2)", level=LOGINFO)
                    return JSONResponse(status_code=200, content={"success": True, "username": username})
                else:
                    return JSONResponse(status_code=500, content={"success": False, "error": "Failed to save Simkl tokens in config database"})

            err_data = {}
            try:
                err_data = resp.json()
            except Exception:
                pass

            err = err_data.get("error", "")
            if err == "authorization_pending":
                return JSONResponse(status_code=200, content={"success": False, "status": "pending", "error": "Approval pending"})
            elif err == "slow_down":
                return JSONResponse(status_code=200, content={"success": False, "status": "slow_down", "error": "Polling too fast", "interval": 10})
            elif err == "expired_token":
                log(f"[Simkl] Device code expired during auth check", level=LOGWARNING)
                return JSONResponse(status_code=200, content={"success": False, "status": "expired", "error": "Device code expired. Please try again."})
            else:
                err_desc = err_data.get("error_description") or err or f"HTTP {resp.status_code}: {resp.text.strip()}"
                log(f"[Simkl] Error checking V2 auth ({resp.status_code}): {err_desc}", level=LOGERROR)
                return JSONResponse(status_code=200, content={"success": False, "status": "error", "error": err_desc})

        except Exception as e:
            log(f"Error checking Simkl authentication: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/simkl/revoke")
    async def web_simkl_revoke_api():
        try:
            from resources.lib.simkl_api import get_effective_simkl_client_id, simkl_post, SIMKL_APP_NAME
            from resources.lib.version import __version__

            token = get_config_value("simkl.token", app.state.config_db_path) or get_config_value("simkl_token", app.state.config_db_path)
            client_id = get_effective_simkl_client_id(app.state.config_db_path)

            if token and token != "empty_setting" and token.startswith("simkl_at_"):
                # Call Simkl V2 revocation endpoint
                url = "https://api.simkl.com/oauth2/revoke"
                headers = {
                    "User-Agent": f"{SIMKL_APP_NAME}/{__version__}",
                    "Content-Type": "application/x-www-form-urlencoded"
                }
                data = {
                    "client_id": client_id,
                    "token": token
                }
                try:
                    simkl_post(url, headers=headers, data=data, timeout=5)
                except Exception as e_rev:
                    log(f"[Simkl] Revoke endpoint error (ignored): {e_rev}", level=LOGDEBUG)

            success = update_config_values({
                "simkl.user": "empty_setting",
                "simkl_user": "empty_setting",
                "simkl.token": "empty_setting",
                "simkl_token": "empty_setting",
                "simkl.refresh_token": "empty_setting",
                "simkl_refresh_token": "empty_setting",
                "simkl.expires_at": "empty_setting"
            }, app.state.config_db_path)

            if success:
                try:
                    from resources.lib.simkl_list_sync import cleanup_simkl_lists
                    cleanup_simkl_lists(app.state.lists_db_path)
                except Exception as e_clean:
                    log(f"[Simkl] Error cleaning up Simkl lists on revoke: {e_clean}", level=LOGWARNING)
                log(f"[Simkl] Successfully revoked Simkl authorisation", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to clear Simkl configuration values"})
        except Exception as e:
            log(f"Error revoking Simkl authorisation: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/punchplay/start_auth")
    async def web_punchplay_start_auth_api():
        try:
            from resources.lib.punchplay_api import (
                PUNCHPLAY_CLIENT_ID,
                PUNCHPLAY_DEVICE_CODE_URL,
                PUNCHPLAY_SCOPES,
                punchplay_post,
            )

            resp = await asyncio.to_thread(
                punchplay_post,
                PUNCHPLAY_DEVICE_CODE_URL,
                json_body={
                    "client_id": PUNCHPLAY_CLIENT_ID,
                    "scope": PUNCHPLAY_SCOPES
                },
                timeout=15,
            )

            if resp.status_code != 200:
                err_text = resp.text.strip()
                log(f"[PunchPlay] Error starting device auth ({resp.status_code}): {err_text}", level=LOGERROR)
                return JSONResponse(status_code=400, content={"success": False, "error": f"PunchPlay error ({resp.status_code}): {err_text or 'Failed to get device code'}"})

            data = resp.json()
            device_code = data.get("device_code")
            user_code = data.get("user_code")
            verification_url = data.get("verification_uri_complete") or data.get("verification_uri", "https://punchplay.tv")
            verification_uri_qr = data.get("verification_uri_qr")
            expires_in = data.get("expires_in", 900)

            if not hasattr(app.state, "_punchplay_device_codes"):
                app.state._punchplay_device_codes = {}
            if user_code:
                app.state._punchplay_device_codes[user_code] = device_code
                while len(app.state._punchplay_device_codes) > 20:
                    app.state._punchplay_device_codes.pop(next(iter(app.state._punchplay_device_codes)))

            return JSONResponse(status_code=200, content={
                "success": True,
                "user_code": user_code,
                "device_code": device_code,
                "verification_url": verification_url,
                "verification_uri_qr": verification_uri_qr,
                "expires_in": expires_in,
                "interval": 5
            })
        except Exception as e:
            log(f"Error starting PunchPlay authentication: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/punchplay/check_auth")
    async def web_punchplay_check_auth_api(request: Request):
        try:
            from resources.lib.punchplay_api import (
                PUNCHPLAY_CLIENT_ID,
                PUNCHPLAY_DEVICE_TOKEN_URL,
                PUNCHPLAY_ME_URL,
                punchplay_post,
                punchplay_get,
            )
            import time as _time

            body = await request.json()
            user_code = (body.get("user_code") or "").strip()
            device_code = (body.get("device_code") or "").strip()

            if not device_code and hasattr(app.state, "_punchplay_device_codes"):
                device_code = app.state._punchplay_device_codes.get(user_code, "")

            if not device_code:
                return JSONResponse(status_code=400, content={"success": False, "error": "Missing device code"})

            if not hasattr(app.state, "_punchplay_check_locks"):
                app.state._punchplay_check_locks = {}
            if not hasattr(app.state, "_punchplay_completed_codes"):
                app.state._punchplay_completed_codes = {}

            # Prune expired completed-code records (> 120s)
            now_ts = _time.time()
            stale_completed = [
                k for k, (ts, _) in app.state._punchplay_completed_codes.items()
                if (now_ts - ts) > 120
            ]
            for k in stale_completed:
                app.state._punchplay_completed_codes.pop(k, None)

            if device_code not in app.state._punchplay_check_locks:
                while len(app.state._punchplay_check_locks) > 20:
                    oldest_key = next(iter(app.state._punchplay_check_locks))
                    if oldest_key == device_code or app.state._punchplay_check_locks[oldest_key].locked():
                        break
                    app.state._punchplay_check_locks.pop(oldest_key, None)
                app.state._punchplay_check_locks[device_code] = asyncio.Lock()

            code_lock = app.state._punchplay_check_locks[device_code]
            async with code_lock:
                completed_entry = app.state._punchplay_completed_codes.get(device_code)
                if completed_entry and (_time.time() - completed_entry[0]) <= 120:
                    return JSONResponse(status_code=200, content={"success": True, "username": completed_entry[1]})

                resp = await asyncio.to_thread(
                    punchplay_post,
                    PUNCHPLAY_DEVICE_TOKEN_URL,
                    json_body={
                        "client_id": PUNCHPLAY_CLIENT_ID,
                        "device_code": device_code,
                        "device_name": "Orac Server",
                        "device_id": "orac-server"
                    },
                    timeout=15,
                    max_retries=1,
                )

                if resp.status_code == 200:
                    token_data = resp.json()
                    access_token = token_data.get("access_token")
                    refresh_token = token_data.get("refresh_token") or ""
                    expires_in = token_data.get("expires_in", 3600)
                    expires_at = _time.time() + expires_in
                    username = token_data.get("username") or "punchplay_user"

                    # Fetch /me for canonical username if not in token response
                    if not token_data.get("username"):
                        try:
                            me_resp = await asyncio.to_thread(
                                punchplay_get,
                                PUNCHPLAY_ME_URL,
                                token=access_token,
                                timeout=10,
                            )
                            if me_resp.status_code == 200:
                                me_data = me_resp.json()
                                username = me_data.get("username") or me_data.get("name") or "punchplay_user"
                        except Exception:
                            pass

                    success = await asyncio.to_thread(
                        update_config_values,
                        {
                            "punchplay.user": username,
                            "punchplay.token": access_token,
                            "punchplay.refresh_token": refresh_token,
                            "punchplay.expires_at": str(expires_at),
                            "punchplay.client": PUNCHPLAY_CLIENT_ID
                        },
                        app.state.config_db_path,
                    )

                    if hasattr(app.state, "_punchplay_device_codes") and user_code in app.state._punchplay_device_codes:
                        del app.state._punchplay_device_codes[user_code]

                    if success:
                        app.state._punchplay_completed_codes[device_code] = (_time.time(), username)
                        log(f"[PunchPlay] Successfully authorised as user: {username}", level=LOGINFO)
                        return JSONResponse(status_code=200, content={"success": True, "username": username})
                    else:
                        return JSONResponse(status_code=500, content={"success": False, "error": "Failed to save PunchPlay tokens in config database"})

                err_data = {}
                try:
                    err_data = resp.json()
                except Exception:
                    pass

                err = str(err_data.get("error") or "").strip().lower()
                err_msg = str(err_data.get("message") or "").strip()
                if err == "authorization_pending":
                    return JSONResponse(status_code=200, content={"success": False, "status": "pending", "error": "Approval pending"})
                elif err == "slow_down":
                    return JSONResponse(status_code=200, content={"success": False, "status": "slow_down", "error": "Polling too fast", "interval": 10})
                elif err in ("expired_token", "expired_device_code") or "expired" in err or "expired" in err_msg.lower():
                    if hasattr(app.state, "_punchplay_device_codes") and user_code in app.state._punchplay_device_codes:
                        del app.state._punchplay_device_codes[user_code]
                    log("[PunchPlay] Device code expired during auth check", level=LOGWARNING)
                    return JSONResponse(status_code=200, content={"success": False, "status": "expired", "error": err_msg or "Device code expired. Please try again."})
                elif err == "access_denied":
                    if hasattr(app.state, "_punchplay_device_codes") and user_code in app.state._punchplay_device_codes:
                        del app.state._punchplay_device_codes[user_code]
                    log("[PunchPlay] Authorization denied by user", level=LOGWARNING)
                    return JSONResponse(status_code=200, content={"success": False, "status": "denied", "error": err_msg or "Authorization denied on PunchPlay."})
                else:
                    display_msg = err_msg or err or f"HTTP {resp.status_code}: {resp.text.strip()}"
                    log(f"[PunchPlay] Error checking auth ({resp.status_code}): {display_msg}", level=LOGERROR)
                    return JSONResponse(status_code=200, content={"success": False, "status": "error", "error": display_msg})

        except Exception as e:
            log(f"Error checking PunchPlay authentication: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/punchplay/revoke")
    async def web_punchplay_revoke_api():
        try:
            from resources.lib.punchplay_api import (
                PUNCHPLAY_CLIENT_ID,
                PUNCHPLAY_REVOKE_URL,
                punchplay_post,
            )

            token = get_config_value("punchplay.token", app.state.config_db_path)

            if token and token != "empty_setting":
                try:
                    await asyncio.to_thread(
                        punchplay_post,
                        PUNCHPLAY_REVOKE_URL,
                        json_body={
                            "client_id": PUNCHPLAY_CLIENT_ID,
                            "token": token
                        },
                        timeout=10,
                    )
                except Exception as e_rev:
                    log(f"[PunchPlay] Revoke endpoint error (ignored): {e_rev}", level=LOGDEBUG)

            if hasattr(app.state, "_punchplay_completed_codes"):
                app.state._punchplay_completed_codes.clear()
            if hasattr(app.state, "_punchplay_device_codes"):
                app.state._punchplay_device_codes.clear()

            success = await asyncio.to_thread(
                update_config_values,
                {
                    "punchplay.user": "empty_setting",
                    "punchplay.token": "empty_setting",
                    "punchplay.refresh_token": "empty_setting",
                    "punchplay.expires_at": "empty_setting",
                    "punchplay.client": "empty_setting"
                },
                app.state.config_db_path,
            )

            if success:
                log("[PunchPlay] Successfully revoked PunchPlay authorisation", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to clear PunchPlay configuration values"})
        except Exception as e:
            log(f"Error revoking PunchPlay authorisation: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/mdblist/auth")
    async def web_mdblist_auth_api(request: Request):
        try:
            body = await request.json()
            api_key = (body.get("api_key") or "").strip()
            if not api_key or api_key == "empty_setting":
                return JSONResponse(status_code=400, content={"success": False, "error": "API key cannot be empty"})

            # Validate key against MDBList API
            url = f"https://api.mdblist.com/user?apikey={api_key}"
            resp = requests.get(url, timeout=10)
            if resp.status_code != 200:
                return JSONResponse(status_code=400, content={"success": False, "error": f"MDBList API error ({resp.status_code}): Invalid API key"})
            
            data = resp.json()
            username = data.get("username") or data.get("name") or "mdblist_user"

            # Save in config DB
            success = update_config_values({
                "mdblist_api": api_key,
                "mdblist.user": username,
                "mdblist_user": username
            }, app.state.config_db_path)

            if success:
                log(f"[MDBList] Successfully authorised as user: {username}", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True, "username": username})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to update configuration database"})
        except Exception as e:
            log(f"Error authenticating MDBList API: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/mdblist/revoke")
    async def web_mdblist_revoke_api():
        try:
            success = update_config_values({
                "mdblist_api": "empty_setting",
                "mdblist.user": "empty_setting",
                "mdblist_user": "empty_setting"
            }, app.state.config_db_path)

            if success:
                log(f"[MDBList] Successfully revoked MDBList authorisation", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to clear configuration values"})
        except Exception as e:
            log(f"Error revoking MDBList authorisation: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/fanart/auth")
    async def web_fanart_auth_api(request: Request):
        try:
            body = await request.json()
            api_key = (body.get("api_key") or "").strip()
            storage_mode = body.get("storage_mode") or "URL"
            if storage_mode not in ("URL", "Local"):
                storage_mode = "URL"
            if not api_key or api_key == "empty_setting":
                return JSONResponse(status_code=400, content={"success": False, "error": "API key cannot be empty"})

            # Validate key against Fanart.tv API
            url = f"https://webservice.fanart.tv/v3/movies/11?api_key={api_key}"
            try:
                resp = requests.get(url, timeout=8)
                if resp.status_code == 401:
                    return JSONResponse(status_code=400, content={"success": False, "error": "Fanart.tv API error (401): Invalid API key"})
            except requests.RequestException as e:
                log(f"[Fanart] Warning: Fanart.tv validation network issue: {e}", level=LOGWARNING)

            # Save in config DB
            success = update_config_values({
                "fanart_api_key": api_key,
                "fanart_enabled": "true",
                "fanart_storage_mode": storage_mode
            }, app.state.config_db_path)

            if success:
                log(f"[Fanart] Successfully authorised Fanart.tv (Storage mode: {storage_mode})", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True, "storage_mode": storage_mode})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to update configuration database"})
        except Exception as e:
            log(f"Error authenticating Fanart.tv API: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/fanart/revoke")
    async def web_fanart_revoke_api():
        try:
            success = update_config_values({
                "fanart_api_key": "empty_setting",
                "fanart_enabled": "false"
            }, app.state.config_db_path)

            if success:
                log(f"[Fanart] Successfully revoked Fanart.tv authorisation", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to clear configuration values"})
        except Exception as e:
            log(f"Error revoking Fanart.tv authorisation: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/fanart/storage_mode")
    async def web_fanart_storage_mode_api(request: Request):
        try:
            body = await request.json()
            storage_mode = body.get("storage_mode")
            if storage_mode not in ("URL", "Local"):
                return JSONResponse(status_code=400, content={"success": False, "error": "Invalid storage mode (must be 'URL' or 'Local')"})
            success = update_config_values({
                "fanart_storage_mode": storage_mode
            }, app.state.config_db_path)
            if success:
                log(f"[Fanart] Updated Fanart storage mode to: {storage_mode}", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True, "storage_mode": storage_mode})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to update configuration database"})
        except Exception as e:
            log(f"Error updating Fanart storage mode: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/aiostreams/auth")
    async def web_aiostreams_auth_api(request: Request):
        try:
            body = await request.json()
            instance = str(body.get("instance", "0")).strip()
            custom_url = (body.get("custom_url") or "").strip()
            username = (body.get("username") or "").strip()
            password = (body.get("password") or "").strip()

            if not username or username == "empty_setting":
                return JSONResponse(status_code=400, content={"success": False, "error": "Username cannot be empty"})
            if not password or password == "empty_setting":
                return JSONResponse(status_code=400, content={"success": False, "error": "Password cannot be empty"})
            if instance == "1" and (not custom_url or custom_url == "empty_setting"):
                return JSONResponse(status_code=400, content={"success": False, "error": "Custom URL cannot be empty when Custom URL is selected"})

            public_instances = {
                "0": "https://aiostreams.stremio.ru",
                "2": "https://aiostreams.viren070.me",
                "3": "https://aiostreams.fortheweak.cloud",
                "4": "https://aiostreamsfortheweebsstable.midnightignite.me"
            }
            base_link = custom_url.rstrip('/') if instance == "1" else public_instances.get(instance, "https://aiostreams.stremio.ru")

            # Validate credentials against instance
            try:
                resp = requests.get(f"{base_link}/api/v1/search", auth=(username, password), timeout=6)
                if resp.status_code == 401:
                    return JSONResponse(status_code=400, content={"success": False, "error": "Invalid credentials (401 Unauthorized)"})
            except requests.RequestException as net_err:
                log(f"[AIOStreams Auth] Warning: could not reach {base_link}: {net_err}", level=LOGWARNING)

            # Update config DB
            success = update_config_values({
                "aio.username": username,
                "aio.password": password,
                "aiostreams_instance": instance,
                "aio.custom_url": custom_url if instance == "1" else "empty_setting"
            }, app.state.config_db_path)

            if success:
                try:
                    scraper_db = ScraperDB('scrapers.db')
                    scraper_db.set_active_status('aiostreams', True)
                except Exception as s_err:
                    log(f"Error activating aiostreams in scraper db: {s_err}", level=LOGERROR)

                log(f"[AIOStreams] Successfully authorised as user: {username}", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True, "username": username})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to update configuration database"})
        except Exception as e:
            log(f"Error authenticating AIOStreams: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/aiostreams/revoke")
    async def web_aiostreams_revoke_api():
        try:
            success = update_config_values({
                "aio.username": "empty_setting",
                "aio.password": "empty_setting",
                "aiostreams_instance": "0",
                "aio.custom_url": "empty_setting"
            }, app.state.config_db_path)

            if success:
                try:
                    scraper_db = ScraperDB('scrapers.db')
                    scraper_db.set_active_status('aiostreams', False)
                except Exception as s_err:
                    log(f"Error setting aiostreams inactive in scraper db: {s_err}", level=LOGERROR)

                log(f"[AIOStreams] Successfully revoked AIOStreams authorisation", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to clear AIOStreams configuration values"})
        except Exception as e:
            log(f"Error revoking AIOStreams authorisation: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # =========================================================================
    # PREMIUMIZE DEBRID WEB & CLOUD ENDPOINTS
    # =========================================================================
    @app.post("/api/web/debrid/premiumize/start_auth")
    async def web_premiumize_start_auth_api():
        try:
            client_id = "230973825"
            url = "https://www.premiumize.me/token"
            data = {"response_type": "device_code", "client_id": client_id}
            resp = requests.post(url, data=data, timeout=10)
            if resp.status_code == 200:
                res_data = resp.json()
                return JSONResponse(status_code=200, content={
                    "success": True,
                    "device_code": res_data.get("device_code"),
                    "user_code": res_data.get("user_code"),
                    "verification_url": res_data.get("verification_uri", "https://www.premiumize.me/device"),
                    "expires_in": res_data.get("expires_in", 900),
                    "interval": res_data.get("interval", 5)
                })
            else:
                return JSONResponse(status_code=400, content={"success": False, "error": f"Premiumize error: {resp.text}"})
        except Exception as e:
            log(f"Error starting Premiumize auth: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/debrid/premiumize/poll_auth")
    async def web_premiumize_poll_auth_api(request: Request):
        try:
            body = await request.json()
            device_code = body.get("device_code")
            if not device_code:
                return JSONResponse(status_code=400, content={"success": False, "error": "Missing device_code"})

            client_id = "230973825"
            client_secret = "qeac5k2pj3jbxmmuds"
            poll_url = "https://www.premiumize.me/token"
            data = {
                "grant_type": "device_code",
                "client_id": client_id,
                "client_secret": client_secret,
                "code": device_code
            }
            resp = requests.post(poll_url, data=data, timeout=10)
            res_data = resp.json()

            if "error" in res_data:
                err_val = res_data.get("error")
                return JSONResponse(status_code=200, content={
                    "success": False,
                    "error": err_val,
                    "pending": err_val in ("authorization_pending", "slow_down")
                })

            access_token = res_data.get("access_token")
            if access_token:
                customer_id = "empty_setting"
                try:
                    info_res = requests.get(
                        "https://www.premiumize.me/api/account/info",
                        headers={"Authorization": f"Bearer {access_token}"},
                        timeout=8
                    )
                    if info_res.status_code == 200:
                        info_data = info_res.json()
                        if info_data.get("status") == "success":
                            customer_id = str(info_data.get("customer_id") or "empty_setting")
                except Exception as acc_err:
                    log(f"Error fetching Premiumize account info after auth: {acc_err}", level=LOGWARNING)

                update_config_values({
                    "pm.token": str(access_token),
                    "pm.enabled": "true",
                    "pm.account_id": str(customer_id)
                }, app.state.config_db_path)

                log(f"[Premiumize] Successfully authorised account: {customer_id}", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True, "customer_id": customer_id})

            return JSONResponse(status_code=400, content={"success": False, "error": "No access token returned"})
        except Exception as e:
            log(f"Error polling Premiumize auth: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/debrid/premiumize/auth_token")
    async def web_premiumize_auth_token_api(request: Request):
        try:
            body = await request.json()
            token = (body.get("token") or "").strip()
            if not token or token == "empty_setting":
                return JSONResponse(status_code=400, content={"success": False, "error": "API Key / PIN cannot be empty"})

            info_res = requests.get(
                "https://www.premiumize.me/api/account/info",
                headers={"Authorization": f"Bearer {token}"},
                timeout=8
            )
            if info_res.status_code != 200:
                return JSONResponse(status_code=400, content={"success": False, "error": f"Failed to validate token (HTTP {info_res.status_code})"})

            info_data = info_res.json()
            if info_data.get("status") != "success":
                return JSONResponse(status_code=400, content={"success": False, "error": info_data.get("message", "Invalid Premiumize token")})

            customer_id = str(info_data.get("customer_id") or "empty_setting")
            update_config_values({
                "pm.token": token,
                "pm.enabled": "true",
                "pm.account_id": customer_id
            }, app.state.config_db_path)

            log(f"[Premiumize] Successfully authorised via token for account: {customer_id}", level=LOGINFO)
            return JSONResponse(status_code=200, content={"success": True, "customer_id": customer_id})
        except Exception as e:
            log(f"Error authorising Premiumize via token: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/debrid/premiumize/revoke")
    async def web_premiumize_revoke_api():
        try:
            update_config_values({
                "pm.token": "empty_setting",
                "pm.enabled": "false",
                "pm.account_id": "empty_setting"
            }, app.state.config_db_path)
            log("[Premiumize] Successfully revoked Premiumize authorisation", level=LOGINFO)
            return JSONResponse(status_code=200, content={"success": True})
        except Exception as e:
            log(f"Error revoking Premiumize: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # =========================================================================
    # TORBOX DEBRID AUTHORISATION ENDPOINTS
    # =========================================================================
    @app.post("/api/web/debrid/torbox/auth_token")
    async def web_torbox_auth_token_api(request: Request):
        try:
            body = await request.json()
            token = (body.get("token") or "").strip()
            if not token or token == "empty_setting":
                return JSONResponse(status_code=400, content={"success": False, "error": "API Key cannot be empty"})

            info_res = await asyncio.to_thread(
                requests.get,
                "https://api.torbox.app/v1/api/user/me",
                headers={"Authorization": f"Bearer {token}"},
                timeout=8
            )
            if info_res.status_code != 200:
                return JSONResponse(status_code=400, content={"success": False, "error": f"Failed to validate API Key (HTTP {info_res.status_code})"})

            info_data = info_res.json()
            if info_data.get("success") is not True:
                return JSONResponse(status_code=400, content={"success": False, "error": info_data.get("detail") or "Invalid TorBox API Key"})

            user = info_data.get("data") or {}
            account_id = str(user.get("email") or user.get("customer") or user.get("id") or "empty_setting")
            update_config_values({
                "tb.token": token,
                "tb.enabled": "true",
                "tb.account_id": account_id
            }, app.state.config_db_path)

            log(f"[TorBox] Successfully authorised account: {account_id}", level=LOGINFO)
            return JSONResponse(status_code=200, content={"success": True, "account_id": account_id})
        except Exception as e:
            log(f"Error authorising TorBox: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/debrid/torbox/revoke")
    async def web_torbox_revoke_api():
        try:
            update_config_values({
                "tb.token": "empty_setting",
                "tb.enabled": "false",
                "tb.account_id": "empty_setting"
            }, app.state.config_db_path)
            log("[TorBox] Successfully revoked TorBox authorisation", level=LOGINFO)
            return JSONResponse(status_code=200, content={"success": True})
        except Exception as e:
            log(f"Error revoking TorBox: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # =========================================================================
    # EASYNEWS AUTHORISATION ENDPOINTS
    # =========================================================================
    @app.post("/api/web/debrid/easynews/auth")
    async def web_easynews_auth_api(request: Request):
        try:
            body = await request.json()
            username = (body.get("username") or "").strip()
            password = (body.get("password") or "").strip()
            if not username or username == "empty_setting" or not password or password == "empty_setting":
                return JSONResponse(status_code=400, content={"success": False, "error": "Username and Password are required"})

            info_res = await asyncio.to_thread(
                requests.get,
                "https://account.easynews.com/editinfo.php",
                auth=(username, password),
                timeout=8
            )
            if info_res.status_code != 200:
                if info_res.status_code in (401, 403):
                    return JSONResponse(status_code=400, content={"success": False, "error": "Invalid EasyNews username or password"})
                return JSONResponse(status_code=400, content={"success": False, "error": f"Failed to validate EasyNews credentials (HTTP {info_res.status_code})"})

            update_config_values({
                "easynews_user": username,
                "easynews_password": password,
                "provider.easynews": "true"
            }, app.state.config_db_path)

            log(f"[EasyNews] Successfully authorised account: {username}", level=LOGINFO)
            return JSONResponse(status_code=200, content={"success": True, "account_id": username})
        except Exception as e:
            log(f"Error authorising EasyNews: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/debrid/easynews/revoke")
    async def web_easynews_revoke_api():
        try:
            update_config_values({
                "easynews_user": "empty_setting",
                "easynews_password": "empty_setting",
                "provider.easynews": "false"
            }, app.state.config_db_path)
            log("[EasyNews] Successfully revoked EasyNews authorisation", level=LOGINFO)
            return JSONResponse(status_code=200, content={"success": True})
        except Exception as e:
            log(f"Error revoking EasyNews: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # Premiumize Cloud Storage Operations (Live Fetch, No Caching)
    def _get_pm_token():
        tok = get_config_value("pm.token", app.state.config_db_path)
        if not tok or tok == "empty_setting":
            return None
        return tok

    @app.get("/api/debrid/premiumize/cloud")
    async def pm_cloud_api(folder_id: Optional[str] = None):
        tok = _get_pm_token()
        if not tok:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Premiumize not authorised"})
        url = "https://www.premiumize.me/api/folder/list"
        params = {"id": folder_id} if folder_id else {}
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": "Liberator-Orac"}
        try:
            resp = await asyncio.to_thread(requests.get, url, params=params, headers=headers, timeout=20)
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            log(f"[Premiumize Cloud] Error fetching folder/list: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    @app.get("/api/debrid/premiumize/transfers")
    async def pm_transfers_api():
        tok = _get_pm_token()
        if not tok:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Premiumize not authorised"})
        url = "https://www.premiumize.me/api/transfer/list"
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": "Liberator-Orac"}
        try:
            resp = await asyncio.to_thread(requests.get, url, headers=headers, timeout=20)
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            log(f"[Premiumize Cloud] Error fetching transfer/list: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    @app.get("/api/debrid/premiumize/account_info")
    async def pm_account_info_api():
        tok = _get_pm_token()
        if not tok:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Premiumize not authorised"})
        url = "https://www.premiumize.me/api/account/info"
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": "Liberator-Orac"}
        try:
            resp = await asyncio.to_thread(requests.get, url, headers=headers, timeout=20)
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            log(f"[Premiumize Cloud] Error fetching account/info: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    @app.post("/api/debrid/premiumize/rename")
    async def pm_rename_api(request: Request):
        tok = _get_pm_token()
        if not tok:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Premiumize not authorised"})
        try:
            body = await request.json()
            file_type = body.get("file_type", "item")
            endpoint = "folder/rename" if file_type == "folder" else "item/rename"
            url = f"https://www.premiumize.me/api/{endpoint}"
            data = {"id": body.get("id"), "name": body.get("name")}
            headers = {"Authorization": f"Bearer {tok}", "User-Agent": "Liberator-Orac"}
            resp = await asyncio.to_thread(requests.post, url, data=data, headers=headers, timeout=20)
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            log(f"[Premiumize Cloud] Error renaming {file_type}: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    @app.post("/api/debrid/premiumize/delete")
    async def pm_delete_api(request: Request):
        tok = _get_pm_token()
        if not tok:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Premiumize not authorised"})
        try:
            body = await request.json()
            file_type = body.get("file_type", "item")
            endpoint = "folder/delete" if file_type == "folder" else "item/delete"
            url = f"https://www.premiumize.me/api/{endpoint}"
            data = {"id": body.get("id")}
            headers = {"Authorization": f"Bearer {tok}", "User-Agent": "Liberator-Orac"}
            resp = await asyncio.to_thread(requests.post, url, data=data, headers=headers, timeout=20)
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            log(f"[Premiumize Cloud] Error deleting {file_type}: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    @app.get("/api/debrid/premiumize/item_details")
    async def pm_item_details_api(id: str):
        tok = _get_pm_token()
        if not tok:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Premiumize not authorised"})
        url = "https://www.premiumize.me/api/item/details"
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": "Liberator-Orac"}
        try:
            resp = await asyncio.to_thread(requests.post, url, data={"id": id}, headers=headers, timeout=20)
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            log(f"[Premiumize Cloud] Error fetching item details: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    @app.get("/api/debrid/premiumize/cloud_all")
    async def pm_cloud_all_api():
        tok = _get_pm_token()
        if not tok:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Premiumize not authorised"})
        url = "https://www.premiumize.me/api/item/listall"
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": "Liberator-Orac"}
        try:
            resp = await asyncio.to_thread(requests.get, url, headers=headers, timeout=20)
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            log(f"[Premiumize Cloud] Error fetching item/listall: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    # Unified Multi-Service Debrid / Cloud Endpoints (My Services)
    @app.get("/api/debrid/services")
    async def debrid_services_api():
        from resources.lib.cloud_handler import get_configured_services
        try:
            services = await asyncio.to_thread(get_configured_services, app.state.config_db_path)
            return JSONResponse(status_code=200, content={"status": "success", "services": services})
        except Exception as e:
            log(f"[Debrid Cloud] Error listing services: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    @app.get("/api/debrid/{service}/cloud")
    async def debrid_cloud_list_api(service: str, folder_id: Optional[str] = None):
        from resources.lib import cloud_handler as ch
        svc = service.lower()
        if svc == "realdebrid":
            status, payload = await asyncio.to_thread(ch.rd_cloud, app.state.config_db_path)
        elif svc == "torbox":
            status, payload = await asyncio.to_thread(ch.tb_cloud, app.state.config_db_path)
        elif svc == "alldebrid":
            status, payload = await asyncio.to_thread(ch.ad_cloud, app.state.config_db_path)
        elif svc == "offcloud":
            status, payload = await asyncio.to_thread(ch.oc_cloud, app.state.config_db_path)
        else:
            return JSONResponse(status_code=404, content={"status": "error", "message": f"Cloud listing not supported for {service}"})
        return JSONResponse(status_code=status, content=payload)

    @app.get("/api/debrid/{service}/cloud/{folder_id}")
    async def debrid_cloud_folder_api(service: str, folder_id: str, media_type: Optional[str] = "torrent"):
        from resources.lib import cloud_handler as ch
        svc = service.lower()
        if svc == "realdebrid":
            status, payload = await asyncio.to_thread(ch.rd_cloud_folder, folder_id, app.state.config_db_path)
        elif svc == "torbox":
            status, payload = await asyncio.to_thread(ch.tb_cloud_folder, folder_id, media_type or "torrent", app.state.config_db_path)
        elif svc == "alldebrid":
            status, payload = await asyncio.to_thread(ch.ad_cloud_folder, folder_id, app.state.config_db_path)
        elif svc == "offcloud":
            status, payload = await asyncio.to_thread(ch.oc_cloud_folder, folder_id, app.state.config_db_path)
        else:
            return JSONResponse(status_code=404, content={"status": "error", "message": f"Cloud browse not supported for {service}"})
        return JSONResponse(status_code=status, content=payload)

    @app.get("/api/debrid/{service}/downloads")
    async def debrid_downloads_api(service: str):
        from resources.lib import cloud_handler as ch
        svc = service.lower()
        if svc == "realdebrid":
            status, payload = await asyncio.to_thread(ch.rd_downloads, app.state.config_db_path)
        else:
            return JSONResponse(status_code=404, content={"status": "error", "message": f"Downloads history not supported for {service}"})
        return JSONResponse(status_code=status, content=payload)

    @app.post("/api/debrid/{service}/unrestrict")
    async def debrid_unrestrict_api(service: str, request: Request):
        from resources.lib import cloud_handler as ch
        svc = service.lower()
        body = await request.json()
        if svc == "realdebrid":
            status, payload = await asyncio.to_thread(ch.rd_unrestrict, body.get("link", ""), app.state.config_db_path)
        elif svc == "torbox":
            status, payload = await asyncio.to_thread(
                ch.tb_unrestrict, body.get("folder_id", ""), body.get("file_id", ""), body.get("media_type", "torrent"), app.state.config_db_path
            )
        elif svc == "alldebrid":
            status, payload = await asyncio.to_thread(ch.ad_unrestrict, body.get("link", ""), app.state.config_db_path)
        else:
            return JSONResponse(status_code=404, content={"status": "error", "message": f"Unrestrict not supported for {service}"})
        return JSONResponse(status_code=status, content=payload)

    @app.post("/api/debrid/{service}/delete")
    async def debrid_delete_api(service: str, request: Request):
        from resources.lib import cloud_handler as ch
        svc = service.lower()
        body = await request.json()
        item_id = body.get("id") or body.get("folder_id") or ""
        if svc == "realdebrid":
            status, payload = await asyncio.to_thread(ch.rd_delete, item_id, body.get("item_type", "torrent"), app.state.config_db_path)
        elif svc == "torbox":
            status, payload = await asyncio.to_thread(ch.tb_delete, item_id, body.get("media_type", "torrent"), app.state.config_db_path)
        elif svc == "alldebrid":
            status, payload = await asyncio.to_thread(ch.ad_delete, item_id, app.state.config_db_path)
        elif svc == "offcloud":
            status, payload = await asyncio.to_thread(ch.oc_delete, item_id, app.state.config_db_path)
        else:
            return JSONResponse(status_code=404, content={"status": "error", "message": f"Delete not supported for {service}"})
        return JSONResponse(status_code=status, content=payload)

    @app.get("/api/debrid/{service}/account_info")
    async def debrid_account_info_api(service: str):
        from resources.lib import cloud_handler as ch
        svc = service.lower()
        if svc == "realdebrid":
            status, payload = await asyncio.to_thread(ch.rd_account_info, app.state.config_db_path)
        elif svc == "torbox":
            status, payload = await asyncio.to_thread(ch.tb_account_info, app.state.config_db_path)
        elif svc == "alldebrid":
            status, payload = await asyncio.to_thread(ch.ad_account_info, app.state.config_db_path)
        elif svc == "offcloud":
            status, payload = await asyncio.to_thread(ch.oc_account_info, app.state.config_db_path)
        elif svc == "easydebrid":
            status, payload = await asyncio.to_thread(ch.ed_account_info, app.state.config_db_path)
        elif svc == "easynews":
            status, payload = await asyncio.to_thread(ch.en_account_info, app.state.config_db_path)
        else:
            return JSONResponse(status_code=404, content={"status": "error", "message": f"Account info not supported for {service}"})
        return JSONResponse(status_code=status, content=payload)

    @app.post("/api/web/platforms/tmdb/start_auth")
    async def web_tmdb_start_auth_api():
        try:
            tmdb_h = getattr(app.state, 'tmdb_handler', None)
            api_key = getattr(tmdb_h, 'api_key', None) if tmdb_h else None
            if not api_key or api_key in ('empty_setting', ''):
                stored_key = get_config_value("tmdb_api_key", app.state.config_db_path) or get_config_value("tmdb_api", app.state.config_db_path)
                api_key = stored_key if stored_key and stored_key not in ('empty_setting', '') else "872d408b3d926ebb32f84f5167764cc3"

            url = f"https://api.themoviedb.org/3/authentication/token/new?api_key={api_key}"
            resp = requests.get(url, timeout=10)
            if resp.status_code != 200:
                return JSONResponse(status_code=400, content={"success": False, "error": f"TMDb error ({resp.status_code}): Failed to get request token"})
            
            data = resp.json()
            request_token = data.get("request_token")
            if not request_token:
                return JSONResponse(status_code=500, content={"success": False, "error": "Invalid response from TMDb"})
            
            auth_url = f"https://www.themoviedb.org/authenticate/{request_token}"
            return JSONResponse(status_code=200, content={
                "success": True,
                "request_token": request_token,
                "auth_url": auth_url
            })
        except Exception as e:
            log(f"Error starting TMDb authentication: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/tmdb/check_auth")
    async def web_tmdb_check_auth_api(request: Request):
        try:
            body = await request.json()
            request_token = (body.get("request_token") or "").strip()
            if not request_token:
                return JSONResponse(status_code=400, content={"success": False, "error": "Missing request token"})

            tmdb_h = getattr(app.state, 'tmdb_handler', None)
            api_key = getattr(tmdb_h, 'api_key', None) if tmdb_h else None
            if not api_key or api_key in ('empty_setting', ''):
                stored_key = get_config_value("tmdb_api_key", app.state.config_db_path) or get_config_value("tmdb_api", app.state.config_db_path)
                api_key = stored_key if stored_key and stored_key not in ('empty_setting', '') else "872d408b3d926ebb32f84f5167764cc3"

            url = f"https://api.themoviedb.org/3/authentication/session/new?api_key={api_key}"
            resp = requests.post(url, json={"request_token": request_token}, timeout=10)
            
            if resp.status_code != 200:
                return JSONResponse(status_code=200, content={"success": False, "status": "pending", "error": "Not yet approved on TMDb"})

            session_data = resp.json()
            if not session_data.get("success") or not session_data.get("session_id"):
                return JSONResponse(status_code=200, content={"success": False, "status": "pending", "error": "Approval pending"})

            session_id = session_data["session_id"]

            # Fetch username
            account_url = f"https://api.themoviedb.org/3/account?api_key={api_key}&session_id={session_id}"
            acc_resp = requests.get(account_url, timeout=10)
            if acc_resp.status_code != 200:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to fetch account info from TMDb"})

            account_data = acc_resp.json()
            username = account_data.get("username") or "tmdb_user"

            # Save in config.db
            success = update_config_values({
                "tmdb_user": username,
                "tmdb.user": username,
                "tmdb_session_id": session_id,
                "tmdb.session_id": session_id,
                "tmdb_api_key": api_key
            }, app.state.config_db_path)

            if success:
                log(f"[TMDb] Successfully authorised as user: {username}", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True, "username": username})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to save TMDb tokens in config database"})
        except Exception as e:
            log(f"Error checking TMDb authentication: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/tmdb/revoke")
    async def web_tmdb_revoke_api():
        try:
            success = update_config_values({
                "tmdb_user": "empty_setting",
                "tmdb.user": "empty_setting",
                "tmdb_session_id": "empty_setting",
                "tmdb.session_id": "empty_setting"
            }, app.state.config_db_path)

            if success:
                log(f"[TMDb] Successfully revoked TMDb authorisation", level=LOGINFO)
                return JSONResponse(status_code=200, content={"success": True})
            else:
                return JSONResponse(status_code=500, content={"success": False, "error": "Failed to clear TMDb configuration values"})
        except Exception as e:
            log(f"Error revoking TMDb authorisation: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/api/web/library_lists")
    async def web_library_lists_api():
        try:
            from resources.lib.config_handler import is_simkl_authorized
            simkl_ok = is_simkl_authorized(app.state.config_db_path)
            with db_connect(app.state.lists_db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT list_id, name, source FROM lists WHERE add_to_library = 1 OR add_to_library = 'true' OR add_to_library = 'True' ORDER BY source ASC, name ASC")
                rows = cursor.fetchall()
                lists = [
                    {"list_id": row[0], "name": row[1], "source": row[2]}
                    for row in rows
                    if simkl_ok or not ((row[2] or "").lower() == "simkl" or str(row[0] or "").lower().startswith("simkl:"))
                ]
                return JSONResponse(status_code=200, content={"success": True, "lists": lists})
        except Exception as e:
            log(f"Error fetching library lists: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/api/web/my_lists")
    async def web_my_lists_api():
        try:
            lists = get_my_lists(app.state.lists_db_path, 'my_lists', 'all', app.state.ext_indexes_db_path, exclude_empty=False, config_db_path=app.state.config_db_path)
            return JSONResponse(status_code=200, content={"success": True, "lists": lists})
        except Exception as e:
            log(f"Error fetching my lists: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/lists/toggle_library")
    async def web_toggle_list_library_api(request: Request):
        try:
            data = await request.json()
            list_id = data.get("list_id")
            slug = data.get("slug") or ""
            name = data.get("name") or slug
            source = data.get("source") or "trakt"
            user = data.get("user") or source
            target_status = data.get("add_to_library")

            if not list_id and not slug:
                return JSONResponse(status_code=400, content={"success": False, "error": "Missing list_id or slug"})

            new_status = 1 if target_status in (1, True, "1", "true") else 0

            # 1. If this is an external index, also update external_indexes.db
            is_ext_index = (list_id and str(list_id).startswith("tmdb:index:")) or user == "External Index"
            if app.state.ext_indexes_db_path and (is_ext_index or source == "tmdb"):
                try:
                    idx_slug = str(list_id).replace("tmdb:index:", "") if is_ext_index and list_id else slug
                    with db_connect(app.state.ext_indexes_db_path) as ext_conn:
                        ext_cur = ext_conn.cursor()
                        ext_cur.execute(
                            "UPDATE external_indexes SET add_to_library = ? WHERE LOWER(REPLACE(REPLACE(id, ' ', '-'), '_', '-')) = ? OR LOWER(id) = LOWER(?)",
                            (new_status, idx_slug.lower(), name)
                        )
                        ext_conn.commit()
                except Exception as ext_err:
                    log(f"[Orac] Warning updating external_indexes for {list_id}: {ext_err}", level=LOGWARNING)

            # 2. Update lists table in lists_db_path
            with db_connect(app.state.lists_db_path) as conn:
                cursor = conn.cursor()
                updated = 0
                if list_id:
                    if new_status == 1:
                        cursor.execute(
                            "UPDATE lists SET add_to_library = ?, last_checked = '1970-01-01T00:00:00.000Z' WHERE list_id = ?",
                            (new_status, list_id)
                        )
                    else:
                        cursor.execute(
                            "UPDATE lists SET add_to_library = ? WHERE list_id = ?",
                            (new_status, list_id)
                        )
                    updated = cursor.rowcount

                if updated == 0 and slug:
                    if new_status == 1:
                        cursor.execute(
                            "UPDATE lists SET add_to_library = ?, last_checked = '1970-01-01T00:00:00.000Z' WHERE slug = ? AND source = ?",
                            (new_status, slug, source)
                        )
                    else:
                        cursor.execute(
                            "UPDATE lists SET add_to_library = ? WHERE slug = ? AND source = ?",
                            (new_status, slug, source)
                        )
                    updated = cursor.rowcount

                if updated == 0 and is_ext_index and list_id:
                    idx_slug = str(list_id).replace("tmdb:index:", "")
                    cursor.execute(
                        "INSERT OR REPLACE INTO lists (list_id, source, user, owned_by_user, slug, name, description, last_checked, item_count_movies, item_count_shows, add_to_library) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (list_id, "tmdb", "tmdb", 0, idx_slug, name, f"External Index: {name}", "1970-01-01T00:00:00.000Z", 0, 0, new_status)
                    )
                conn.commit()

            # 3. Targeted single-list action:
            #    - If added to library (new_status == 1): sync only this list's items into list_items & static/dynamic DBs.
            #    - If removed from library (new_status == 0): delete only this list's items from list_items.
            if new_status == 1:
                log(f"[Orac] Web UI added '{name}' ({list_id}) to library. Syncing items for this list only...", level=LOGINFO)
                trakt_user = await get_t_user(app)
                await sync_single_list_items(
                    list_id,
                    app.state.trakt_handler,
                    app.state.tmdb_handler,
                    app.state.movies_static_db_path,
                    app.state.movies_dynamic_db_path,
                    app.state.tvshows_static_db_path,
                    app.state.tvshows_dynamic_db_path,
                    app.state.lists_db_path,
                    app.state.trakt_update_queue_path,
                    username=trakt_user,
                    external_indexes_db_path=app.state.ext_indexes_db_path,
                    config_db_path=app.state.config_db_path
                )
            else:
                log(f"[Orac] Web UI removed '{name}' ({list_id}) from library. Removing list_items only...", level=LOGINFO)
                remove_single_list_items(app.state.lists_db_path, list_id)

            return JSONResponse(status_code=200, content={
                "success": True,
                "list_id": list_id,
                "add_to_library": new_status
            })
        except Exception as e:
            log(f"Error toggling list library status: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/api/web/list_items")
    async def web_list_items_api(list_id: str):
        try:
            result = await get_web_list_items(
                list_id,
                app.state.lists_db_path,
                app.state.movies_static_db_path,
                app.state.movies_dynamic_db_path,
                app.state.tvshows_static_db_path,
                app.state.tvshows_dynamic_db_path,
                trakt_handler=app.state.trakt_handler,
                tmdb_handler=app.state.tmdb_handler,
                ext_indexes_db_path=app.state.ext_indexes_db_path,
                config_db_path=app.state.config_db_path,
            )
            return JSONResponse(status_code=200, content={"success": True, **result})
        except Exception as e:
            log(f"Error fetching list items for {list_id}: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/api/web/index_items")
    async def web_index_items_api(index_id: str, item_type: str, index_type: str = "external"):
        try:
            items = []
            if index_type == "external":
                with db_connect(app.state.ext_indexes_db_path) as conn:
                    cursor = conn.cursor()
                    status, body, _ = handle_discover_request(item_type, {'name': [index_id]}, app.state.tmdb_handler, cursor, trakt_handler=getattr(app.state, 'trakt_handler', None))
                    if status == 200:
                        raw_results = json.loads(body)
                        from resources.lib.formatting_utils import format_image_url
                        for r in raw_results:
                            m_type = r.get("media_type") or (item_type if item_type != 'tv' else 'tvshow')
                            items.append({
                                "media_type": m_type, 
                                "tmdb_id": r.get("tmdb_id") or r.get("id"),
                                "trakt_id": r.get("trakt_id"),
                                "title": r.get("title") or r.get("name") or "Unknown",
                                "year": r.get("year") or (int(r.get("premiered", "0").split("-")[0]) if r.get("premiered") else 0),
                                "poster_path": format_image_url(r.get("poster_path"), "w780", app.state.tmdb_handler),
                                "rating": r.get("rating") or r.get("vote_average") or 0.0,
                                "overview": r.get("overview") or ""
                            })
                    else:
                        return JSONResponse(status_code=status, content={"success": False, "error": f"Discover query failed with status {status}"})
            elif index_type == "internal":
                if item_type == 'movie':
                    static_db = app.state.movies_static_db_path
                    dynamic_db = app.state.movies_dynamic_db_path
                elif item_type in ('tvshow', 'show', 'episode'):
                    static_db = app.state.tvshows_static_db_path
                    dynamic_db = app.state.tvshows_dynamic_db_path
                else:
                    static_db = app.state.movies_static_db_path
                    dynamic_db = app.state.movies_dynamic_db_path
                user = await get_t_user(app) or ""
                results = await asyncio.to_thread(
                    get_internal_index_contents,
                    app.state.ext_indexes_db_path,
                    index_id,
                    item_type,
                    static_db,
                    dynamic_db,
                    user=user,
                    tags_db_path=app.state.tags_db_path,
                    lists_db_path=app.state.lists_db_path,
                    config_db_path=app.state.config_db_path,
                    trakt_handler=app.state.trakt_handler,
                    tmdb_handler=app.state.tmdb_handler,
                    trakt_update_queue_path=app.state.trakt_update_queue_path,
                )
                from resources.lib.formatting_utils import format_image_url
                for r in results:
                    items.append({
                        "media_type": r.get("media_type") or item_type,
                        "tmdb_id": r.get("tmdb_id"),
                        "trakt_id": r.get("trakt_id"),
                        "title": r.get("title") or "Unknown",
                        "year": r.get("year") or 0,
                        "poster_path": format_image_url(r.get("poster_path"), "w780", app.state.tmdb_handler),
                        "rating": r.get("rating") or 0.0,
                        "overview": r.get("overview") or ""
                    })

            return JSONResponse(status_code=200, content={"success": True, "items": items, "index_id": index_id, "index_type": index_type})
        except Exception as e:
            log(f"Error executing index items for {index_id} ({index_type}): {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/list_items/remove")
    async def web_remove_list_item_api(request: Request):
        try:
            data = await request.json()
            list_id = data.get("list_id")
            media_type = data.get("media_type")
            trakt_id = data.get("trakt_id")
            tmdb_id = data.get("tmdb_id")

            if not list_id or not media_type or (not trakt_id and not tmdb_id):
                return JSONResponse(status_code=400, content={"success": False, "error": "Missing required fields"})

            list_row = None
            with db_connect(app.state.lists_db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute(
                    "SELECT list_id, source, user, slug, name, owned_by_user FROM lists WHERE list_id = ?",
                    (list_id,)
                )
                fetched = cur.fetchone()
                if fetched:
                    list_row = dict(fetched)

            src = str(list_row.get("source") or "").lower() if list_row else ""
            if (
                list_row
                and bool(list_row.get("owned_by_user"))
                and src in ("trakt", "tmdb", "simkl")
                and tmdb_id
            ):
                norm_item_type = "movie" if str(media_type).lower() == "movie" else "tvshow"
                rm_payload = {
                    "list_id": [list_id],
                    "list_name": [list_row.get("name") or list_row.get("slug") or list_id],
                    "user": [list_row.get("user") or src],
                    "slug": [list_row.get("slug") or ""],
                    "tmdb_id": [str(tmdb_id)],
                    "item_type": [norm_item_type],
                    "source": [src],
                }
                result = remove_from_list(
                    rm_payload,
                    app.state.trakt_handler,
                    app.state.tmdb_handler,
                    app.state.lists_db_path,
                    app.state.movies_static_db_path,
                    app.state.tvshows_static_db_path,
                    app.state.trakt_update_queue_path,
                )
                if result.get("status") == "success":
                    worker = getattr(app.state, "trakt_queue_worker", None)
                    if worker:
                        worker.trigger_queue_flush()
                    return JSONResponse(status_code=200, content={"success": True})
                return JSONResponse(status_code=400, content={"success": False, "error": result.get("message", "Failed to remove item")})

            with db_connect(app.state.lists_db_path) as conn:
                cursor = conn.cursor()
                if trakt_id and tmdb_id:
                    cursor.execute("""
                        DELETE FROM list_items 
                        WHERE list_id = ? AND media_type = ? AND (trakt_id = ? OR tmdb_id = ?)
                    """, (list_id, media_type, str(trakt_id), str(tmdb_id)))
                elif trakt_id:
                    cursor.execute("""
                        DELETE FROM list_items 
                        WHERE list_id = ? AND media_type = ? AND trakt_id = ?
                    """, (list_id, media_type, str(trakt_id)))
                else:
                    cursor.execute("""
                        DELETE FROM list_items 
                        WHERE list_id = ? AND media_type = ? AND tmdb_id = ?
                    """, (list_id, media_type, str(tmdb_id)))
                if cursor.rowcount > 0:
                    if str(media_type).lower() == "movie":
                        cursor.execute("UPDATE lists SET item_count_movies = item_count_movies - 1 WHERE list_id = ? AND item_count_movies > 0", (list_id,))
                    else:
                        cursor.execute("UPDATE lists SET item_count_shows = item_count_shows - 1 WHERE list_id = ? AND item_count_shows > 0", (list_id,))
                conn.commit()

            return JSONResponse(status_code=200, content={"success": True})
        except Exception as e:
            log(f"Error removing list item: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/api/web/logs")
    async def web_logs_api():
        try:
            log_path = os.environ.get("ORAC_LOG_PATH", "orac.log")
            if not os.path.exists(log_path):
                return JSONResponse(status_code=200, content={"success": True, "logs": []})
            
            with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
                # Read last 3000 lines efficiently, expecting enough matches
                lines = deque(f, 3000)
                
            filtered_logs = []
            for line in lines:
                line = line.strip()
                if '[INFO]' in line or '[WARNING]' in line or '[ERROR]' in line:
                    filtered_logs.append(line)
            
            # Return only the last 200 matching lines
            return JSONResponse(status_code=200, content={"success": True, "logs": filtered_logs[-200:]})
        except Exception as e:
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/api/web/genres")
    async def web_genres_api():
        """Returns standard TMDb genres for Movies and TV Shows."""
        movie_genres = [
            {"id": 28, "name": "Action"}, {"id": 12, "name": "Adventure"}, {"id": 16, "name": "Animation"},
            {"id": 35, "name": "Comedy"}, {"id": 80, "name": "Crime"}, {"id": 99, "name": "Documentary"},
            {"id": 18, "name": "Drama"}, {"id": 10751, "name": "Family"}, {"id": 14, "name": "Fantasy"},
            {"id": 36, "name": "History"}, {"id": 27, "name": "Horror"}, {"id": 10402, "name": "Music"},
            {"id": 9648, "name": "Mystery"}, {"id": 10749, "name": "Romance"}, {"id": 878, "name": "Science Fiction"},
            {"id": 10770, "name": "TV Movie"}, {"id": 53, "name": "Thriller"}, {"id": 10752, "name": "War"},
            {"id": 37, "name": "Western"}
        ]
        tv_genres = [
            {"id": 10759, "name": "Action & Adventure"}, {"id": 16, "name": "Animation"}, {"id": 35, "name": "Comedy"},
            {"id": 80, "name": "Crime"}, {"id": 99, "name": "Documentary"}, {"id": 18, "name": "Drama"},
            {"id": 10751, "name": "Family"}, {"id": 10762, "name": "Kids"}, {"id": 9648, "name": "Mystery"},
            {"id": 10763, "name": "News"}, {"id": 10764, "name": "Reality"}, {"id": 10765, "name": "Sci-Fi & Fantasy"},
            {"id": 10766, "name": "Soap"}, {"id": 10767, "name": "Talk"}, {"id": 10768, "name": "War & Politics"},
            {"id": 37, "name": "Western"}
        ]
        return JSONResponse(status_code=200, content={"success": True, "movie_genres": movie_genres, "tv_genres": tv_genres})

    @app.get("/api/web/diagnostics")
    async def web_diagnostics_api():
        """Returns deep system diagnostics, database health, token status, and external connectivity."""
        try:
            diag = {
                "timestamp": time.time(),
                "services": [],
                "connectivity": {},
                "databases": {},
                "platforms": {},
                "debrid": {},
                "summary": {}
            }

            # 1. Read config database
            with db_connect(app.state.config_db_path) as conn:
                cur = conn.cursor()
                cur.execute("SELECT key, value FROM config")
                cfg = {r[0]: r[1] for r in cur.fetchall()}

            # 2. Check each platform authorization status and prepare pings
            tmdb_k = cfg.get("tmdb_api_key")
            tmdb_u = cfg.get("tmdb_user") or cfg.get("tmdb.user")
            is_tmdb_auth = bool(tmdb_k and tmdb_k not in ('empty_setting', ''))

            trakt_u = cfg.get("trakt_user") or cfg.get("trakt.user")
            trakt_t = cfg.get("trakt_token") or cfg.get("trakt.token")
            is_trakt_auth = bool(trakt_u and trakt_t and trakt_t not in ('empty_setting', ''))

            simkl_u = cfg.get("simkl.user") or cfg.get("simkl_user")
            simkl_t = cfg.get("simkl.token") or cfg.get("simkl_token")
            is_simkl_auth = bool(simkl_t and simkl_t not in ('empty_setting', ''))

            punchplay_u = cfg.get("punchplay.user")
            punchplay_t = cfg.get("punchplay.token")
            is_punchplay_auth = bool(punchplay_t and punchplay_t not in ('empty_setting', ''))

            mdb_k = cfg.get("mdblist_api") or cfg.get("mdblist_api_key")
            is_mdb_auth = bool(mdb_k and mdb_k not in ('empty_setting', ''))

            fanart_k = cfg.get("fanart_api_key")
            is_fanart_auth = bool(fanart_k and fanart_k not in ('empty_setting', ''))

            ping_tasks = []

            if is_trakt_auth:
                t_cid = cfg.get("client_id") or "f986871799a140dc20a166adfa637c98c8fa474dc80757aabad8668b99e184de"
                def ping_trakt():
                    r = requests.get(
                        "https://api.trakt.tv/users/me",
                        headers={"trakt-api-version": "2", "trakt-api-key": t_cid, "Authorization": f"Bearer {trakt_t}"},
                        timeout=4
                    )
                    return r.status_code == 200, f"HTTP {r.status_code}"
                ping_tasks.append(({
                    "id": "trakt",
                    "name": "Trakt",
                    "authorized": True,
                    "username": trakt_u or "Authorised"
                }, ping_trakt))

            if is_tmdb_auth:
                def ping_tmdb():
                    r = requests.get(f"https://api.themoviedb.org/3/configuration?api_key={tmdb_k}", timeout=4)
                    return r.status_code == 200, f"HTTP {r.status_code}"
                ping_tasks.append(({
                    "id": "tmdb",
                    "name": "TMDb",
                    "authorized": True,
                    "username": tmdb_u or "API Active"
                }, ping_tmdb))

            if is_simkl_auth:
                from resources.lib.simkl_api import get_effective_simkl_client_id, ensure_valid_simkl_token
                s_cid = get_effective_simkl_client_id(app.state.config_db_path)
                valid_simkl_t = ensure_valid_simkl_token(app.state.config_db_path) or simkl_t
                def ping_simkl():
                    r = simkl_get(
                        "https://api.simkl.com/sync/activities",
                        params=get_simkl_params(s_cid),
                        headers=get_simkl_headers(token=valid_simkl_t, client_id=s_cid),
                        timeout=4
                    )
                    return r.status_code == 200, f"HTTP {r.status_code}"
                ping_tasks.append(({
                    "id": "simkl",
                    "name": "Simkl",
                    "authorized": True,
                    "username": simkl_u or "Authorised"
                }, ping_simkl))

            if is_punchplay_auth:
                from resources.lib.punchplay_api import ensure_valid_punchplay_token, punchplay_get, PUNCHPLAY_ME_URL
                valid_pp_t = ensure_valid_punchplay_token(app.state.config_db_path) or punchplay_t
                def ping_punchplay():
                    r = punchplay_get(PUNCHPLAY_ME_URL, token=valid_pp_t, timeout=4)
                    return r.status_code == 200, f"HTTP {r.status_code}"
                ping_tasks.append(({
                    "id": "punchplay",
                    "name": "PunchPlay",
                    "authorized": True,
                    "username": punchplay_u or "Authorised"
                }, ping_punchplay))


            if is_mdb_auth:
                def ping_mdblist():
                    r = requests.get(f"https://mdblist.com/api/user?apikey={mdb_k}", timeout=4)
                    return r.status_code == 200, f"HTTP {r.status_code}"
                ping_tasks.append(({
                    "id": "mdblist",
                    "name": "MDBList",
                    "authorized": True,
                    "username": "API Active"
                }, ping_mdblist))

            if is_fanart_auth:
                def ping_fanart():
                    r = requests.get(f"https://webservice.fanart.tv/v3/movies/11?api_key={fanart_k}", timeout=4)
                    return r.status_code == 200, f"HTTP {r.status_code}"
                ping_tasks.append(({
                    "id": "fanart",
                    "name": "Fanart.tv",
                    "authorized": True,
                    "username": "API Active"
                }, ping_fanart))

            aio_u = cfg.get("aio.username")
            aio_p = cfg.get("aio.password")
            aio_inst = cfg.get("aiostreams_instance") or "0"
            aio_c_url = cfg.get("aio.custom_url")
            is_aio_auth = bool(
                aio_u and aio_u not in ('empty_setting', '') and
                aio_p and aio_p not in ('empty_setting', '') and
                (aio_inst != "1" or (aio_c_url and aio_c_url not in ('empty_setting', '')))
            )
            if is_aio_auth:
                inst_map = {
                    "0": "https://aiostreams.stremio.ru",
                    "2": "https://aiostreams.viren070.me",
                    "3": "https://aiostreams.fortheweak.cloud",
                    "4": "https://aiostreamsfortheweebsstable.midnightignite.me"
                }
                aio_base = aio_c_url.rstrip('/') if aio_inst == "1" and aio_c_url else inst_map.get(aio_inst, "https://aiostreams.stremio.ru")
                def ping_aiostreams():
                    try:
                        r = requests.get(f"{aio_base}/api/v1/search", auth=(aio_u, aio_p), timeout=4)
                        return r.status_code in (200, 400), f"HTTP {r.status_code}"
                    except Exception as err:
                        return False, str(err)
                ping_tasks.append(({
                    "id": "aiostreams",
                    "name": "AIOStreams",
                    "authorized": True,
                    "username": aio_u or "Authorised"
                }, ping_aiostreams))

            # 3. Check authorized debrid services and prepare pings
            debrid_svcs = [
                ("Real-Debrid", "rd.token", "rd.enabled", "rd.priority", 2, "rd"),
                ("Premiumize", "pm.token", "pm.enabled", "pm.priority", 3, "pm"),
                ("TorBox", "tb.token", "tb.enabled", "tb.priority", 1, "tb"),
                ("OffCloud", "oc.token", "oc.enabled", "oc.priority", 5, "oc"),
                ("EasyDebrid", "ed.token", "ed.enabled", "ed.priority", 6, "ed"),
                ("EasyNews", "easynews_user", "provider.easynews", "en.priority", 7, "easynews")
            ]

            debrid_ping_tasks = []
            unconfigured_debrids = []
            for d_name, token_key, enabled_key, prio_key, def_prio, d_id in debrid_svcs:
                tok = cfg.get(token_key)
                en = cfg.get(enabled_key, "false").lower() in ("true", "1")
                if d_id == "easynews":
                    en_pwd = cfg.get("easynews_password")
                    has_tok = bool(tok and tok != "empty_setting" and en_pwd and en_pwd != "empty_setting")
                else:
                    has_tok = bool(tok and tok != "empty_setting")
                try:
                    prio_val = int(cfg.get(prio_key, def_prio))
                except (ValueError, TypeError):
                    prio_val = def_prio

                diag["debrid"][d_name] = {
                    "configured": has_tok,
                    "enabled": en and has_tok,
                    "priority": prio_val
                }

                acct_id = None
                if d_id == "pm":
                    acct_id = cfg.get("pm.account_id")
                    if acct_id == "empty_setting":
                        acct_id = None
                elif d_id == "rd":
                    acct_id = cfg.get("rd.account_id")
                    if acct_id == "empty_setting":
                        acct_id = None
                elif d_id == "tb":
                    acct_id = cfg.get("tb.account_id")
                    if acct_id == "empty_setting":
                        acct_id = None
                elif d_id == "easynews":
                    acct_id = cfg.get("easynews_user")
                    if acct_id == "empty_setting":
                        acct_id = None

                svc_info = {
                    "id": d_id,
                    "name": d_name,
                    "enabled": en and has_tok,
                    "priority": prio_val,
                    "configured": has_tok,
                    "account_id": acct_id
                }

                if not has_tok:
                    unconfigured_debrids.append({
                        **svc_info,
                        "online": False,
                        "status": "not_configured",
                        "latency_ms": None,
                        "detail": "Not authorised"
                    })
                    continue

                if d_name == "Real-Debrid":
                    def ping_rd(t=tok, info=svc_info):
                        r = requests.get("https://api.real-debrid.com/rest/1.0/user", headers={"Authorization": f"Bearer {t}"}, timeout=4)
                        return r.status_code == 200, f"HTTP {r.status_code}"
                    debrid_ping_tasks.append((svc_info, ping_rd))
                elif d_name == "Premiumize":
                    def ping_pm(t=tok, info=svc_info):
                        r = requests.get("https://www.premiumize.me/api/account/info", headers={"Authorization": f"Bearer {t}"}, timeout=4)
                        ok = r.status_code == 200 and r.json().get("status") == "success"
                        return ok, f"HTTP {r.status_code}"
                    debrid_ping_tasks.append((svc_info, ping_pm))
                elif d_name == "TorBox":
                    def ping_tb(t=tok, info=svc_info):
                        r = requests.get("https://api.torbox.app/v1/api/user/me", headers={"Authorization": f"Bearer {t}"}, timeout=4)
                        ok = r.status_code == 200 and r.json().get("success") is True
                        return ok, f"HTTP {r.status_code}"
                    debrid_ping_tasks.append((svc_info, ping_tb))
                elif d_name == "OffCloud":
                    def ping_oc(t=tok, info=svc_info):
                        r = requests.get(f"https://offcloud.com/api/remote/account?key={t}", timeout=4)
                        return r.status_code == 200, f"HTTP {r.status_code}"
                    debrid_ping_tasks.append((svc_info, ping_oc))
                elif d_name == "EasyDebrid":
                    def ping_ed(t=tok, info=svc_info):
                        r = requests.get("https://easydebrid.com/api/v1/user/details", headers={"Authorization": f"Bearer {t}"}, timeout=4)
                        return r.status_code == 200, f"HTTP {r.status_code}"
                    debrid_ping_tasks.append((svc_info, ping_ed))
                elif d_name == "EasyNews":
                    pwd = cfg.get("easynews_password")
                    def ping_en(u=tok, p=pwd, info=svc_info):
                        r = requests.get("https://account.easynews.com/editinfo.php", auth=(u, p), timeout=4)
                        return r.status_code == 200, f"HTTP {r.status_code}"
                    debrid_ping_tasks.append((svc_info, ping_en))

            def run_all_pings():
                def execute_one(item):
                    cat, (info, fn) = item
                    t0 = time.perf_counter()
                    try:
                        ok, detail = fn()
                        lat = round((time.perf_counter() - t0) * 1000)
                        return cat, {
                            **info,
                            "online": ok,
                            "status": "ok" if ok else "error",
                            "latency_ms": lat,
                            "detail": detail
                        }
                    except Exception as e:
                        return cat, {
                            **info,
                            "online": False,
                            "status": "unreachable",
                            "latency_ms": None,
                            "detail": str(e)
                        }

                tasks = [("service", t) for t in ping_tasks] + [("debrid", t) for t in debrid_ping_tasks]
                if not tasks:
                    return [], []

                with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
                    results = list(ex.map(execute_one, tasks))

                srv_res = [r[1] for r in results if r[0] == "service"]
                deb_res = [r[1] for r in results if r[0] == "debrid"]
                return srv_res, deb_res

            srv_results, deb_results = await asyncio.to_thread(run_all_pings)
            all_debrid = deb_results + unconfigured_debrids
            all_debrid.sort(key=lambda x: x.get("priority", 10))
            diag["services"] = srv_results
            diag["debrid_services"] = all_debrid

            for s in diag["services"]:
                diag["connectivity"][s["id"]] = {
                    "status": s["status"],
                    "latency_ms": s["latency_ms"]
                }

            # Database sizes & health
            db_paths = {
                "movies_static": getattr(app.state, 'movies_static_db_path', None),
                "movies_dynamic": getattr(app.state, 'movies_dynamic_db_path', None),
                "tvshows_static": getattr(app.state, 'tvshows_static_db_path', None),
                "tvshows_dynamic": getattr(app.state, 'tvshows_dynamic_db_path', None),
                "lists": getattr(app.state, 'lists_db_path', None),
                "ext_indexes": getattr(app.state, 'ext_indexes_db_path', None),
                "tags": getattr(app.state, 'tags_db_path', None),
                "config": getattr(app.state, 'config_db_path', None)
            }

            total_size_bytes = 0
            for name, path in db_paths.items():
                if not path:
                    continue
                db_info = {"exists": os.path.exists(path), "size_kb": 0, "wal_size_kb": 0, "integrity": "unknown", "row_count": 0}
                if os.path.exists(path):
                    size = os.path.getsize(path)
                    total_size_bytes += size
                    db_info["size_kb"] = round(size / 1024, 1)
                    wal_path = f"{path}-wal"
                    if os.path.exists(wal_path):
                        wal_size = os.path.getsize(wal_path)
                        total_size_bytes += wal_size
                        db_info["wal_size_kb"] = round(wal_size / 1024, 1)

                    try:
                        with db_connect(path) as conn:
                            cur = conn.cursor()
                            cur.execute("PRAGMA quick_check")
                            res = cur.fetchone()
                            db_info["integrity"] = res[0] if res else "ok"

                            if name == "movies_static":
                                cur.execute("SELECT COUNT(*) FROM movies")
                                db_info["row_count"] = cur.fetchone()[0]
                            elif name == "tvshows_static":
                                cur.execute("SELECT COUNT(*) FROM shows")
                                db_info["row_count"] = cur.fetchone()[0]
                            elif name == "lists":
                                cur.execute("SELECT COUNT(*) FROM lists")
                                db_info["row_count"] = cur.fetchone()[0]
                            elif name == "ext_indexes":
                                cur.execute("SELECT COUNT(*) FROM external_indexes")
                                ext_c = cur.fetchone()[0]
                                try:
                                    cur.execute("SELECT COUNT(*) FROM internal_indexes")
                                    int_c = cur.fetchone()[0]
                                except:
                                    int_c = 0
                                db_info["row_count"] = ext_c + int_c
                            elif name == "tags":
                                cur.execute("SELECT COUNT(*) FROM tags")
                                db_info["row_count"] = cur.fetchone()[0]
                    except Exception as err:
                        db_info["integrity"] = f"error: {err}"

                diag["databases"][name] = db_info

            diag["summary"]["total_db_size_mb"] = round(total_size_bytes / (1024 * 1024), 2)

            # Platform & Token status summary
            trakt_exp = cfg.get("trakt_expires")
            diag["platforms"]["trakt"] = {
                "authorized": is_trakt_auth,
                "username": trakt_u or "Not configured",
                "expires": trakt_exp if trakt_exp and trakt_exp != "empty_setting" else None
            }
            diag["platforms"]["simkl"] = {
                "authorized": is_simkl_auth,
                "username": simkl_u or "Not configured"
            }
            diag["platforms"]["punchplay"] = {
                "authorized": is_punchplay_auth,
                "username": punchplay_u or "Not configured"
            }
            diag["platforms"]["tmdb"] = {
                "authorized": is_tmdb_auth,
                "username": tmdb_u or "API Active"
            }
            diag["platforms"]["mdblist"] = {
                "authorized": is_mdb_auth,
                "has_api_key": is_mdb_auth
            }
            diag["platforms"]["fanart"] = {
                "authorized": is_fanart_auth,
                "has_api_key": is_fanart_auth
            }
            diag["platforms"]["aiostreams"] = {
                "authorized": is_aio_auth,
                "username": aio_u if is_aio_auth else "Not configured"
            }

            # Scraper DB Metrics
            try:
                scraper_db = ScraperDB('scrapers.db')
                metrics = scraper_db.get_all_scrapers()
                diag["scrapers"] = {
                    "total": len(metrics),
                    "active": len([m for m in metrics if m.get("active", True)]),
                    "total_scrapes": sum(m.get("scrapes", 0) for m in metrics)
                }
            except Exception:
                diag["scrapers"] = {"total": 0, "active": 0, "total_scrapes": 0}

            try:
                diag["results_sort_order"] = int(cfg.get("results.sort_order", "0"))
            except (ValueError, TypeError):
                diag["results_sort_order"] = 0

            return JSONResponse(status_code=200, content={"success": True, "diagnostics": diag})
        except Exception as e:
            log(f"Error generating system diagnostics: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/results_sort_order")
    async def set_results_sort_order(request: Request):
        try:
            body = await request.json()
            sort_order = body.get("sort_order")
            if sort_order is None:
                return JSONResponse(status_code=400, content={"status": "error", "error": "sort_order required"})
            sort_order = int(sort_order)
            if not (0 <= sort_order <= 5):
                return JSONResponse(status_code=400, content={"status": "error", "error": "sort_order must be 0-5"})
            update_config_values({"results.sort_order": str(sort_order)}, app.state.config_db_path)
            log(f"[ScrapeHandler] Updated results.sort_order to {sort_order}", level=LOGINFO)
            return JSONResponse(status_code=200, content={"status": "success", "sort_order": sort_order})
        except Exception as e:
            log(f"[ScrapeHandler] Error setting results sort order: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "error": str(e)})

    @app.post("/api/web/debrid_priority")
    async def set_debrid_priority(request: Request):
        try:
            body = await request.json()
            provider = body.get("provider")
            priority = body.get("priority")
            if not provider or priority is None:
                return JSONResponse(status_code=400, content={"status": "error", "error": "provider and priority required"})
            
            p_key = {
                'torbox': 'tb.priority',
                'real-debrid': 'rd.priority',
                'realdebrid': 'rd.priority',
                'premiumize': 'pm.priority',
                'premiumize.me': 'pm.priority',
                'alldebrid': 'ad.priority',
                'offcloud': 'oc.priority',
                'easydebrid': 'ed.priority',
                'easynews': 'en.priority'
            }.get(str(provider).lower().strip())
            
            if not p_key:
                return JSONResponse(status_code=400, content={"status": "error", "error": f"Unknown provider {provider}"})
                
            update_config_values({p_key: str(priority)}, app.state.config_db_path)
            log(f"[DebridResolver] Updated priority for {provider} ({p_key}) to {priority}", level=LOGINFO)
            return JSONResponse(status_code=200, content={"status": "success", "provider": provider, "priority": priority})
        except Exception as e:
            log(f"[DebridResolver] Error setting debrid priority: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"status": "error", "error": str(e)})

    @app.post("/api/web/vacuum")
    async def web_vacuum_api():
        """Performs database maintenance and VACUUM on all Orac SQLite databases."""
        try:
            db_paths = [
                getattr(app.state, 'movies_static_db_path', None),
                getattr(app.state, 'movies_dynamic_db_path', None),
                getattr(app.state, 'tvshows_static_db_path', None),
                getattr(app.state, 'tvshows_dynamic_db_path', None),
                getattr(app.state, 'lists_db_path', None),
                getattr(app.state, 'ext_indexes_db_path', None),
                getattr(app.state, 'tags_db_path', None),
                getattr(app.state, 'config_db_path', None),
                getattr(app.state, 'anime_mappings_db_path', None)
            ]
            if os.path.exists('scrapers.db'):
                db_paths.append('scrapers.db')

            def run_vacuums():
                results = []
                for p in db_paths:
                    if not p or not os.path.exists(p):
                        continue
                    initial_size = os.path.getsize(p)
                    try:
                        with db_connect(p) as conn:
                            conn.execute("VACUUM")
                            conn.execute("PRAGMA optimize")
                        new_size = os.path.getsize(p)
                        results.append({
                            "database": os.path.basename(p),
                            "status": "success",
                            "freed_kb": round((initial_size - new_size) / 1024, 1)
                        })
                    except Exception as err:
                        results.append({
                            "database": os.path.basename(p),
                            "status": "error",
                            "error": str(err)
                        })
                return results

            results = await asyncio.to_thread(run_vacuums)
            return JSONResponse(status_code=200, content={"success": True, "results": results})
        except Exception as e:
            log(f"Error during manual database vacuum: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # --- VERSION / UPDATE CHECK ROUTES ---
    @app.get("/api/version")
    async def api_version(refresh: bool = False):
        """Returns the running version and latest available version from GitHub."""
        if refresh:
            await asyncio.to_thread(check_for_update)
        return JSONResponse(status_code=200, content=get_update_state())

    @app.get("/api/web/version")
    async def web_version_api(refresh: bool = False):
        """Web-dashboard version endpoint — same data wrapped with success flag."""
        if refresh:
            await asyncio.to_thread(check_for_update)
        return JSONResponse(status_code=200, content={"success": True, **get_update_state()})

    @app.post("/api/web/system/update")
    async def web_system_update():
        """Downloads and applies the latest Orac Server release from GitHub, then restarts."""
        try:
            result = await asyncio.to_thread(perform_self_update)
            if result.get("success"):
                trigger_server_restart(1.5)
                return JSONResponse(status_code=200, content=result)
            return JSONResponse(status_code=500, content=result)
        except Exception as e:
            log(f"[AutoUpdater] Error in /api/web/system/update: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # --- PUT ROUTES ---

    @app.put("/watched")
    async def put_watched(request: Request):
        query = parse_qs_fastapi(request)
        watched_type = query.get("type", [None])[0]
        anilist_id_val = query.get("anilist_id", [None])[0]
        username = await get_t_user(app)

        if anilist_id_val or watched_type == "anime":
            if not anilist_id_val:
                return PlainTextResponse("Missing anilist_id", status_code=400)
            ep_val = query.get("absolute_episode", query.get("episode", [1]))[0]
            pw = query.get("percent_watched", [None])[0]
            percent = int(float(pw)) if pw else 100
            await asyncio.to_thread(
                scrobble_anime_playback,
                anilist_id=int(anilist_id_val),
                absolute_episode=int(ep_val or 1),
                percent_watched=percent,
                username=username,
                tvshows_static_db_path=app.state.tvshows_static_db_path,
                tvshows_dynamic_db_path=app.state.tvshows_dynamic_db_path,
                movies_static_db_path=app.state.movies_static_db_path,
                movies_dynamic_db_path=app.state.movies_dynamic_db_path,
                trakt_queue_path=app.state.trakt_update_queue_path,
                trakt_handler=app.state.trakt_handler,
                tmdb_handler=app.state.tmdb_handler,
                config_db_path=app.state.config_db_path,
                anime_service=getattr(app.state, 'anime_service', None),
            )
            return Response(status_code=204)
        
        if watched_type == "episode":
            season = query.get("season", [None])[0]
            episode = query.get("episode", [None])[0]
            watched_tmdb_id = query.get("tmdb_id", [None])[0]
            if not season or not episode or not watched_tmdb_id:
                return PlainTextResponse("Missing tmdb_id, season or episode number", status_code=400)
            
            show_trakt_id = int(query.get("show_trakt_id", [0])[0])
            pw = query.get("percent_watched", [None])[0]
            percent = int(float(pw)) if pw else 100
            def _mark_episode():
                update_next_episode(
                    app.state.tvshows_static_db_path, app.state.tvshows_dynamic_db_path, app.state.trakt_update_queue_path,
                    app.state.trakt_handler, app.state.tmdb_handler, watched_type, int(watched_tmdb_id), show_trakt_id, int(season), int(episode),
                    percent_watched=percent, username=username
                )
                prefetcher = getattr(app.state, 'nextep_prefetcher', None)
                if prefetcher:
                    prefetcher.on_episode_watched(int(watched_tmdb_id), int(season), int(episode), percent_watched=percent)

            await asyncio.to_thread(_mark_episode)
            return Response(status_code=204)
        elif watched_type == "movie":
            movie_tmdb_id = query.get("tmdb_id", [None])[0]
            if not movie_tmdb_id:
                return PlainTextResponse("Missing tmdb_id for movie", status_code=400)
            pw = query.get("percent_watched", [None])[0]
            percent = int(float(pw)) if pw else 100
            await asyncio.to_thread(
                mark_movie_watched,
                app.state.movies_static_db_path, app.state.movies_dynamic_db_path, app.state.trakt_update_queue_path, app.state.trakt_handler, app.state.tmdb_handler, int(movie_tmdb_id), percent_watched=percent, username=username
            )
            return Response(status_code=204)
        elif watched_type == "tvshow":
            watched_tmdb_id = query.get("tmdb_id", [None])[0]
            if not watched_tmdb_id:
                 return PlainTextResponse("Missing tmdb_id for tvshow", status_code=400)
            pw = query.get("percent_watched", [None])[0]
            percent = int(float(pw)) if pw else 100

            def _mark_show():
                mark_tvshow_watched(
                    app.state.tvshows_static_db_path, app.state.tvshows_dynamic_db_path, app.state.trakt_update_queue_path, app.state.trakt_handler, app.state.tmdb_handler, int(watched_tmdb_id), percent_watched=percent, username=username
                )
                prefetcher = getattr(app.state, 'nextep_prefetcher', None)
                if prefetcher:
                    prefetcher.on_show_dropped_or_watched(int(watched_tmdb_id))

            await asyncio.to_thread(_mark_show)
            return Response(status_code=204)
        return Response(status_code=400)

    @app.put("/drop_tvshow")
    async def drop_tv(request: Request):
        query = parse_qs_fastapi(request)
        watched_tmdb_id = query.get("tmdb_id", [None])[0]
        if not watched_tmdb_id:
            return PlainTextResponse("Missing tmdb_id", status_code=400)
        username = await get_t_user(app)

        def _do_drop():
            drop_tvshow(app.state.tvshows_static_db_path, app.state.tvshows_dynamic_db_path, app.state.trakt_update_queue_path, app.state.trakt_handler, int(watched_tmdb_id), username=username, config_db_path=getattr(app.state, 'config_db_path', None))
            prefetcher = getattr(app.state, 'nextep_prefetcher', None)
            if prefetcher:
                prefetcher.on_show_dropped_or_watched(int(watched_tmdb_id))

        await asyncio.to_thread(_do_drop)
        return Response(status_code=204)

    @app.put("/undrop_tvshow")
    async def undrop_tv(request: Request):
        query = parse_qs_fastapi(request)
        watched_tmdb_id = query.get("tmdb_id", [None])[0]
        if not watched_tmdb_id:
            return PlainTextResponse("Missing tmdb_id", status_code=400)
        username = await get_t_user(app)

        def _do_undrop():
            undrop_tvshow(app.state.tvshows_static_db_path, app.state.tvshows_dynamic_db_path, app.state.trakt_update_queue_path, app.state.trakt_handler, int(watched_tmdb_id), username=username, config_db_path=getattr(app.state, 'config_db_path', None))
            prefetcher = getattr(app.state, 'nextep_prefetcher', None)
            if prefetcher and hasattr(prefetcher, 'on_show_undropped'):
                prefetcher.on_show_undropped(int(watched_tmdb_id))

        await asyncio.to_thread(_do_undrop)
        return Response(status_code=204)

    @app.put("/add_to_list")
    async def p_add_to_list(request: Request):
        query = parse_qs_fastapi(request)
        result = await asyncio.to_thread(
            add_to_list,
            query,
            app.state.trakt_handler,
            app.state.tmdb_handler,
            app.state.lists_db_path,
            app.state.movies_static_db_path,
            app.state.tvshows_static_db_path,
            app.state.trakt_update_queue_path,
            movies_dynamic_db_path=app.state.movies_dynamic_db_path,
        )
        if result.get("status") == "success":
            worker = getattr(app.state, "trakt_queue_worker", None)
            if worker:
                worker.trigger_queue_flush()
        return JSONResponse(status_code=200 if result.get("status") == "success" else 400, content=result)

    @app.put("/remove_from_list")
    async def p_rm_from_list(request: Request):
        query = parse_qs_fastapi(request)
        result = await asyncio.to_thread(
            remove_from_list,
            query,
            app.state.trakt_handler,
            app.state.tmdb_handler,
            app.state.lists_db_path,
            app.state.movies_static_db_path,
            app.state.tvshows_static_db_path,
            app.state.trakt_update_queue_path,
        )
        if result.get("status") == "success":
            worker = getattr(app.state, "trakt_queue_worker", None)
            if worker:
                worker.trigger_queue_flush()
        return JSONResponse(status_code=200 if result.get("status") == "success" else 400, content=result)

    @app.put("/update_trakt_tokens")
    async def update_t_tokens(request: Request):
        params = flat_qs(request)
        trakt_token = params.get("trakt_token")
        if not trakt_token or trakt_token in ("empty_setting", ""):
            from .config_handler import clear_trakt_config
            clear_trakt_config(app.state.config_db_path)
            if app.state.trakt_handler:
                app.state.trakt_handler.reload_credentials()
            log("[Orac] Trakt tokens cleared / authorization revoked.", level=LOGINFO)
            return JSONResponse(status_code=200, content={"status": "success", "message": "Trakt tokens cleared"})

        result = update_config_values(params, app.state.config_db_path)
        if app.state.trakt_handler:
            app.state.trakt_handler.reload_credentials()
            await app.state.trakt_handler.fetch_username()
        return JSONResponse(status_code=200, content={"status": "success", "message": "Trakt tokens updated"})


    @app.put("/update_simkl_tokens")
    async def update_s_tokens(request: Request):
        result = update_config_values(flat_qs(request), app.state.config_db_path)
        return JSONResponse(status_code=200, content={"status": "success", "message": "Simkl tokens updated"})

    @app.put("/update_anilist_tokens")
    async def update_al_tokens(request: Request):
        params = flat_qs(request)
        token = (params.get("anilist.token") or params.get("anilist_token") or "").strip()
        if token and token not in ("empty_setting", ""):
            viewer = await asyncio.to_thread(fetch_viewer_info, token)
            if viewer and viewer.get("name"):
                params["anilist.user"] = viewer["name"]
                params["anilist_user"] = viewer["name"]
                params["anilist.user_id"] = str(viewer.get("id", ""))
                params["anilist.token"] = token
                params["anilist_token"] = token
        update_config_values(params, app.state.config_db_path)
        return JSONResponse(status_code=200, content={"status": "success", "message": "AniList tokens updated"})

    @app.post("/api/web/platforms/anilist/save")
    async def web_anilist_save_api(request: Request):
        try:
            body = await request.json()
            username = (body.get("username") or body.get("user") or body.get("anilist_user") or "").strip()
            token = (body.get("token") or body.get("anilist_token") or "").strip()
            mal_token = (body.get("mal_token") or "").strip()

            if not username and not token:
                return JSONResponse(status_code=400, content={"success": False, "error": "Please provide an AniList username or token"})

            user_id = ""
            if token and token != "empty_setting":
                viewer = await asyncio.to_thread(fetch_viewer_info, token)
                if not viewer:
                    return JSONResponse(status_code=400, content={"success": False, "error": "Invalid AniList access token"})
                username = viewer.get("name") or username
                user_id = str(viewer.get("id") or "")
            elif username and username != "empty_setting":
                profile = await asyncio.to_thread(fetch_user_profile, username)
                if not profile:
                    return JSONResponse(status_code=404, content={"success": False, "error": f"AniList user '{username}' not found"})
                username = profile.get("name") or username
                user_id = str(profile.get("id") or "")

            updates = {
                "anilist.user": username,
                "anilist_user": username,
                "anilist.user_id": user_id,
            }
            if token:
                updates["anilist.token"] = token
                updates["anilist_token"] = token
            if mal_token:
                updates["mal.token"] = mal_token
                updates["mal_token"] = mal_token

            update_config_values(updates, app.state.config_db_path)
            return JSONResponse(status_code=200, content={"success": True, "username": username, "user_id": user_id})
        except Exception as e:
            log(f"[AniList] Error saving AniList auth: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/api/web/platforms/anilist/revoke")
    async def web_anilist_revoke_api():
        try:
            update_config_values({
                "anilist.token": "empty_setting",
                "anilist_token": "empty_setting",
                "anilist.user": "empty_setting",
                "anilist_user": "empty_setting",
                "anilist.user_id": "empty_setting",
                "mal.token": "empty_setting",
                "mal_token": "empty_setting",
            }, app.state.config_db_path)
            return JSONResponse(status_code=200, content={"success": True})
        except Exception as e:
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    # =========================================================================
    # ANIME DUAL-INDEXING BRIDGE ENDPOINTS (Kodi Client & Web Hooks)
    # =========================================================================

    def _get_anime_service():
        svc = getattr(app.state, "anime_service", None)
        if svc is None:
            svc = AnimeCoordinateService(
                getattr(app.state, "anime_mappings_db_path", None),
                tmdb_handler=getattr(app.state, "tmdb_handler", None),
                tvshows_static_db_path=getattr(app.state, "tvshows_static_db_path", None),
            )
            app.state.anime_service = svc
        return svc

    @app.get("/anime/status")
    async def anime_status_route():
        try:
            svc = _get_anime_service()
            status_data = await asyncio.to_thread(svc.get_sync_status)
            creds = get_anilist_credentials(app.state.config_db_path)
            status_data["anilist_authenticated"] = bool(creds.get("token"))
            status_data["anilist_user"] = creds.get("user") or ""
            status_data["mal_authenticated"] = bool(creds.get("mal_token"))
            return JSONResponse(status_code=200, content={"success": True, **status_data})
        except Exception as e:
            log(f"[AnimeBridge] /anime/status error: {e}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.post("/anime/sync_mappings")
    async def anime_sync_mappings_route(request: Request):
        query = parse_qs_fastapi(request)
        wait_sync = query.get("wait", ["false"])[0].lower() == "true"
        svc = _get_anime_service()
        if wait_sync:
            res = await asyncio.to_thread(svc.sync_datasets)
            return JSONResponse(status_code=200, content=res)
        import threading
        threading.Thread(target=svc.sync_datasets, daemon=True, name="ManualAnimeMappingsSync").start()
        return JSONResponse(status_code=200, content={"success": True, "status": "started", "message": "Anime dataset ingestion started in background"})

    @app.get("/anime/resolve")
    async def anime_resolve_route(request: Request):
        """
        Bidirectional coordinate resolution endpoint:
        - Anime -> Western: ?anilist_id=154587&episode=1 (or &absolute_episode=1)
        - Western -> Anime: ?tmdb_id=209867&season=1&episode=1 (and optional &media_type=show|movie)
        """
        query = parse_qs_fastapi(request)
        svc = _get_anime_service()
        anilist_id_str = query.get("anilist_id", [None])[0]
        tmdb_id_str = query.get("tmdb_id", [None])[0]

        if anilist_id_str:
            ep_str = query.get("episode", query.get("absolute_episode", [1]))[0]
            try:
                res = await asyncio.to_thread(svc.resolve_anime_to_western, int(anilist_id_str), int(ep_str or 1))
                return JSONResponse(status_code=200, content=res)
            except Exception as e:
                return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

        if tmdb_id_str:
            season_str = query.get("season", [None])[0]
            ep_str = query.get("episode", [1])[0]
            media_type = query.get("media_type", ["show" if season_str is not None else "movie"])[0]
            try:
                s_val = int(season_str) if season_str is not None else None
                e_val = int(ep_str) if ep_str is not None else 1
                res = await asyncio.to_thread(svc.resolve_western_to_anime, int(tmdb_id_str), s_val, e_val, media_type)
                return JSONResponse(status_code=200, content=res)
            except Exception as e:
                return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

        return JSONResponse(status_code=400, content={"success": False, "error": "Provide anilist_id or tmdb_id"})

    @app.get("/anime/aliases")
    async def anime_aliases_route(request: Request):
        """
        Returns normalized Romaji, English, Native, and synonym titles plus scraper queries.
        Accepts: anilist_id, mal_id, anidb_id, kitsu_id, tmdb_id, tvdb_id, or q (title/id), and optional episode.
        """
        query = parse_qs_fastapi(request)
        svc = _get_anime_service()
        ep_str = query.get("episode", query.get("absolute_episode", [None]))[0]
        ep_num = int(ep_str) if ep_str and str(ep_str).isdigit() else None

        identifier = {}
        for k in ("anilist_id", "mal_id", "anidb_id", "kitsu_id", "simkl_id", "tmdb_id", "tvdb_id"):
            val = query.get(k, [None])[0]
            if val is not None:
                identifier[k] = val

        if not identifier:
            q_val = query.get("q", query.get("id", [None]))[0]
            if q_val is None:
                return JSONResponse(status_code=400, content={"success": False, "error": "Missing media identifier"})
            identifier = q_val

        res = await asyncio.to_thread(svc.get_search_aliases, identifier, ep_num)
        return JSONResponse(status_code=200, content=res)

    @app.get("/anime/list")
    async def anime_list_route(request: Request):
        """
        Kodi endpoint to browse native AniList anime menus/lists.
        Query params:
          - list_type: trending | popular | top_rated | seasonal | airing | upcoming | movies | search |
                       user_watching | user_planning | user_completed | user_dropped | user_paused
          - page: int (default 1)
          - per_page: int (default 50)
          - season: WINTER | SPRING | SUMMER | FALL (optional for seasonal)
          - year / season_year: int (optional for seasonal)
          - search / q: search query string
          - genre: optional genre filter
          - username: optional AniList username for user_* lists
        """
        query = parse_qs_fastapi(request)
        svc = _get_anime_service()
        creds = get_anilist_credentials(app.state.config_db_path)

        list_type = query.get("list_type", query.get("name", ["trending"]))[0]
        page = int(query.get("page", [1])[0] or 1)
        per_page = int(query.get("per_page", [50])[0] or 50)
        season = query.get("season", [None])[0]
        season_year_raw = query.get("season_year", query.get("year", [None]))[0]
        season_year = int(season_year_raw) if season_year_raw and str(season_year_raw).isdigit() else None
        search_q = query.get("search", query.get("q", [None]))[0]
        genre = query.get("genre", [None])[0]
        username = query.get("username", query.get("user", [None]))[0] or creds.get("user") or None

        min_rating_raw = query.get("min_rating", query.get("rating", query.get("vote_average.gte", [None])))[0]
        min_rating = float(min_rating_raw) if min_rating_raw and str(min_rating_raw).replace('.', '', 1).isdigit() else None
        year_gte_raw = query.get("year_gte", query.get("primary_release_date.gte", query.get("first_air_date.gte", [None])))[0]
        year_gte = int(str(year_gte_raw).split('-')[0]) if year_gte_raw and str(year_gte_raw).split('-')[0].isdigit() else None
        year_lte_raw = query.get("year_lte", query.get("primary_release_date.lte", query.get("first_air_date.lte", [None])))[0]
        year_lte = int(str(year_lte_raw).split('-')[0]) if year_lte_raw and str(year_lte_raw).split('-')[0].isdigit() else None

        res = await asyncio.to_thread(
            fetch_anime_list,
            list_type=list_type,
            page=page,
            per_page=per_page,
            season=season,
            season_year=season_year,
            search=search_q,
            genre=genre,
            username=username,
            token=creds.get("token") or None,
            anime_service=svc,
            min_rating=min_rating,
            year_gte=year_gte,
            year_lte=year_lte,
        )
        return JSONResponse(status_code=200 if res.get("success") else 502, content=res)

    @app.get("/anime/info/{anilist_id}")
    async def anime_info_path_route(anilist_id: int):
        svc = _get_anime_service()
        creds = get_anilist_credentials(app.state.config_db_path)
        details = await asyncio.to_thread(
            fetch_anime_details,
            int(anilist_id),
            token=creds.get("token") or None,
            anime_service=svc,
        )
        if not details:
            return JSONResponse(status_code=404, content={"success": False, "error": f"AniList ID {anilist_id} not found"})
        return JSONResponse(status_code=200, content={"success": True, **details})

    @app.get("/anime/info")
    async def anime_info_query_route(request: Request):
        query = parse_qs_fastapi(request)
        anilist_id = query.get("anilist_id", query.get("id", [None]))[0]
        if not anilist_id:
            return JSONResponse(status_code=400, content={"success": False, "error": "Missing anilist_id"})
        return await anime_info_path_route(int(anilist_id))

    @app.get("/anime/scrape")
    async def anime_scrape_route(request: Request):
        """
        Scrapes streams for an anime by anilist_id + episode (or absolute_episode),
        automatically translating coordinates to TMDB SxxExx AND injecting Romaji +
        absolute episode queries for indexers.
        """
        query = parse_qs_fastapi(request)
        if "item_type" not in query:
            query["item_type"] = ["episode"]
        results_limit = 0
        if "results_limit" in query:
            try:
                results_limit = int(query["results_limit"][0])
            except ValueError:
                results_limit = 0
        status, body, content_type = await handle_scrape_request(
            query,
            app.state.scraper_manager,
            app.state.movies_static_db_path,
            app.state.tvshows_static_db_path,
            tmdb_handler=app.state.tmdb_handler,
            results_limit=results_limit,
            global_loop=asyncio.get_running_loop(),
            config_db_path=app.state.config_db_path,
            anime_service=_get_anime_service(),
        )
        return send_safe(status, body, content_type)

    @app.put("/anime/watched")
    @app.post("/anime/watched")
    async def anime_watched_route(request: Request):
        """
        Bidirectional Scrobble Router endpoint for Anime playback on Kodi:
        Accepts query params or JSON body with:
          - anilist_id (int, required)
          - episode or absolute_episode (int, default 1)
          - percent_watched (int/float, default 100)
        Updates AniList/MAL directly, translates to Western SxxExx coordinates,
        and scrobbles to Trakt, Simkl, MDBList, and PunchPlay.
        """
        query = parse_qs_fastapi(request)
        body_data = {}
        try:
            body_data = await request.json()
        except Exception:
            pass

        anilist_id_val = body_data.get("anilist_id") or query.get("anilist_id", [None])[0]
        if not anilist_id_val:
            return JSONResponse(status_code=400, content={"success": False, "error": "anilist_id is required"})

        ep_val = (
            body_data.get("absolute_episode")
            or body_data.get("episode")
            or query.get("absolute_episode", query.get("episode", [1]))[0]
            or 1
        )
        pw_val = body_data.get("percent_watched") or query.get("percent_watched", [100])[0] or 100
        username = body_data.get("user") or query.get("user", [None])[0] or await get_t_user(app)

        res = await asyncio.to_thread(
            scrobble_anime_playback,
            anilist_id=int(anilist_id_val),
            absolute_episode=int(ep_val),
            percent_watched=int(float(pw_val)),
            username=username,
            tvshows_static_db_path=app.state.tvshows_static_db_path,
            tvshows_dynamic_db_path=app.state.tvshows_dynamic_db_path,
            movies_static_db_path=app.state.movies_static_db_path,
            movies_dynamic_db_path=app.state.movies_dynamic_db_path,
            trakt_queue_path=app.state.trakt_update_queue_path,
            trakt_handler=app.state.trakt_handler,
            tmdb_handler=app.state.tmdb_handler,
            config_db_path=app.state.config_db_path,
            anime_service=_get_anime_service(),
        )
        return JSONResponse(status_code=200, content=res)

    @app.get("/anime/overrides")
    async def get_anime_overrides_route():
        svc = _get_anime_service()
        overrides = await asyncio.to_thread(get_custom_overrides, svc.db_path)
        return JSONResponse(status_code=200, content={"success": True, "overrides": overrides})

    @app.post("/anime/overrides")
    async def post_anime_override_route(request: Request):
        try:
            body = await request.json()
            svc = _get_anime_service()
            res = await asyncio.to_thread(upsert_custom_override, body, svc.db_path)
            return JSONResponse(status_code=200 if res.get("success") else 400, content=res)
        except Exception as e:
            return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

    @app.delete("/anime/overrides")
    async def delete_anime_override_route(request: Request):
        query = parse_qs_fastapi(request)
        ov_id = query.get("id", [None])[0]
        if not ov_id:
            try:
                body = await request.json()
                ov_id = body.get("id")
            except Exception:
                pass
        if not ov_id:
            return JSONResponse(status_code=400, content={"success": False, "error": "Override id is required"})
        svc = _get_anime_service()
        deleted = await asyncio.to_thread(delete_custom_override, int(ov_id), svc.db_path)
        return JSONResponse(status_code=200 if deleted else 404, content={"success": deleted})

    @app.post("/sync_trakt_to_mdblist")
    async def trigger_trakt_to_mdblist_sync(request: Request):
        from resources.lib.trakt_to_mdblist_sync import sync_trakt_lists_to_mdblist_task
        asyncio.create_task(sync_trakt_lists_to_mdblist_task(
            app.state.config_db_path,
            app.state.trakt_handler,
            lists_db_path=app.state.lists_db_path,
            tmdb_handler=app.state.tmdb_handler
        ))
        return JSONResponse(status_code=200, content={"status": "success", "message": "Trakt to MDBList sync triggered"})

    @app.put("/update_mdblist_tokens")
    async def update_m_tokens(request: Request):
        success = update_config_values(flat_qs(request), app.state.config_db_path)
        return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})

    @app.put("/update_debrid_tokens")
    async def update_deb_tokens(request: Request):
        success = update_config_values(flat_qs(request), app.state.config_db_path)
        return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})

    @app.put("/update_aiostreams_settings")
    async def update_aio_settings(request: Request):
        params = flat_qs(request)
        # Mask password for logging
        log_params = {k: (v[:2] + '***' if k == 'aio.password' and v and v not in ('empty_setting', '') else v)
                      for k, v in params.items()}
        log(f"[AIOStreams] PUT /update_aiostreams_settings received: {log_params}", level=LOGINFO)
        success = update_config_values(params, app.state.config_db_path)
        log(f"[AIOStreams] update_config_values result: {success}", level=LOGINFO)
        if success:
            username = get_config_value("aio.username", app.state.config_db_path, "empty_setting")
            password = get_config_value("aio.password", app.state.config_db_path, "empty_setting")
            instance = get_config_value("aiostreams_instance", app.state.config_db_path, "0")
            custom_url = get_config_value("aio.custom_url", app.state.config_db_path, "empty_setting")
            masked_pw = (password[:2] + '***') if password and password not in ('empty_setting', '') else repr(password)
            log(f"[AIOStreams] Values now in config DB: username={repr(username)}, password={masked_pw}, instance={repr(instance)}, custom_url={repr(custom_url)}", level=LOGINFO)

            is_active = (
                username not in (None, "", "empty_setting") and
                password not in (None, "", "empty_setting") and
                (instance != "1" or custom_url not in (None, "", "empty_setting"))
            )
            if not is_active:
                log(f"[AIOStreams] is_active=False because: "
                    f"username_ok={username not in (None, '', 'empty_setting')}, "
                    f"password_ok={password not in (None, '', 'empty_setting')}, "
                    f"instance={repr(instance)}, "
                    f"custom_url_ok={custom_url not in (None, '', 'empty_setting')}", level=LOGINFO)
            else:
                log(f"[AIOStreams] is_active=True - scraper will be enabled", level=LOGINFO)
            scraper_db = ScraperDB('scrapers.db')
            scraper_db.set_active_status('aiostreams', is_active)
            log(f"[AIOStreams] Scraper active status set to: {is_active}", level=LOGINFO)
        return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})

    @app.put("/update_tmdb_tokens")
    async def update_tmdb(request: Request):
        params = flat_qs(request)
        success = update_config_values(params, app.state.config_db_path)
        if "tmdb_api_key" in params and app.state.tmdb_handler:
            app.state.tmdb_handler.api_key = params["tmdb_api_key"]
        return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})


    @app.put("/mark_undesirable")
    async def mark_und(request: Request):
        params = flat_qs(request)
        stream_name = params.get('stream_name') or ''
        keyword = (params.get('keyword') or '').strip().lower()
        if not keyword and not stream_name:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Missing 'stream_name' or 'keyword'"})
        if keyword:
            extracted = keyword
        else:
            import re as _re
            base = _re.sub(r'\.(mkv|mp4|avi|m4v|mov|ts|webm)$', '', stream_name.strip(), flags=_re.IGNORECASE)
            part = base.rsplit('-', 1)[-1] if '-' in base else base
            extracted = part.strip().strip('()[]{}').strip().lower()
        if not extracted:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Could not extract undesirable keyword"})
        from resources.scrapers.modules.undesirables import Undesirables
        undesirables_db = Undesirables()
        try:
            undesirables_db.check_database()
        except Exception:
            pass
        undesirables_db.set_many([(extracted, True, True)])
        return JSONResponse(status_code=200, content={"status": "success", "keyword": extracted, "message": f"Added '{extracted}' to undesirables"})

    @app.put("/add_ext_index")
    async def add_ext(request: Request):
        try:
            json_body = await request.json()
            success = add_external_index(json_body, app.state.ext_indexes_db_path)
            return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})
        except:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid body"})

    @app.put("/del_ext_index")
    async def del_ext(request: Request):
        params = flat_qs(request)
        success = del_external_index(params, app.state.ext_indexes_db_path)
        return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})

    @app.put("/add_internal_index")
    async def add_int(request: Request):
        try:
            json_body = await request.json()
            success = add_internal_index(json_body, app.state.ext_indexes_db_path)
            return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})
        except:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid body"})

    @app.put("/del_internal_index")
    async def del_int(request: Request):
        params = flat_qs(request)
        success = del_internal_index(params, app.state.ext_indexes_db_path)
        return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})

    @app.put("/update_list_library_status")
    async def up_list_stat(request: Request):
        params = flat_qs(request)
        success = update_list_library_status(params, app.state.lists_db_path, app.state.ext_indexes_db_path)
        if success and params.get("update") == "Add" and params.get("resolved_list_id"):
            trakt_user = await get_t_user(app)
            asyncio.create_task(sync_single_list_items(
                params["resolved_list_id"],
                app.state.trakt_handler,
                app.state.tmdb_handler,
                app.state.movies_static_db_path,
                app.state.movies_dynamic_db_path,
                app.state.tvshows_static_db_path,
                app.state.tvshows_dynamic_db_path,
                app.state.lists_db_path,
                app.state.trakt_update_queue_path,
                username=trakt_user,
                external_indexes_db_path=app.state.ext_indexes_db_path,
                config_db_path=app.state.config_db_path
            ))
        return JSONResponse(status_code=200 if success else 500, content={"status": "success" if success else "error"})

    @app.put("/unlike_trakt_list")
    async def unlike(request: Request):
        params = flat_qs(request)
        list_name = params.get("list_name")
        trakt_user = params.get("user") or await get_t_user(app)
        slug = params.get("slug")
        if not list_name or not trakt_user or not slug:
             return JSONResponse(status_code=400, content={"status": "error"})
        with db_connect(app.state.trakt_update_queue_path) as conn:
            cursor = conn.cursor()
            queue_payload = {"list_name": list_name, "item_type": 'list', "tmdb_id": None, "user": trakt_user, "slug": slug}
            cursor.execute("INSERT INTO trakt_update_queue (trakt_id, update_type, payload, status, media_type) VALUES (?, ?, ?, 'pending', ?)", (trakt_user, 'unlike_trakt_list', json.dumps(queue_payload), 'list'))
            conn.commit()
        list_id = None
        with db_connect(app.state.lists_db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT list_id FROM lists WHERE slug = ?", (slug,))
            row = cursor.fetchone()
            if row: list_id = row[0]
        if not list_id: list_id = f"{trakt_user}:{slug}"
        delete_list_locally(list_id, app.state.lists_db_path)
        return JSONResponse(status_code=200, content={"status": "success"})

    @app.put("/add_tag")
    async def add_tag(request: Request):
        try:
            json_body = await request.json()
            params = flat_qs(request)
            media_type = params.get('media_type')
            tmdb_id = int(params.get('tmdb_id'))
            tag_name = json_body.get('tag')

            def _do_add_tag():
                ok = add_tag_to_item(
                    app.state.tags_db_path,
                    media_type,
                    tmdb_id,
                    tag_name,
                    movies_static_db_path=app.state.movies_static_db_path,
                    tvshows_static_db_path=app.state.tvshows_static_db_path,
                )
                if ok:
                    from .tags_handler import ensure_tagged_item_in_static_db
                    ensure_tagged_item_in_static_db(
                        media_type,
                        tmdb_id,
                        movies_static_db_path=app.state.movies_static_db_path,
                        movies_dynamic_db_path=app.state.movies_dynamic_db_path,
                        tvshows_static_db_path=app.state.tvshows_static_db_path,
                        trakt_update_queue_path=app.state.trakt_update_queue_path,
                        trakt_handler=app.state.trakt_handler,
                        tmdb_handler=app.state.tmdb_handler,
                        tags_db_path=app.state.tags_db_path,
                    )
                return ok

            success = await asyncio.to_thread(_do_add_tag)
            return JSONResponse(status_code=200 if success else 500, content={"success": success})
        except:
            return JSONResponse(status_code=400, content={"success": False, "error": "Invalid request"})

    @app.put("/remove_tag")
    async def remove_tag(request: Request):
         params = flat_qs(request)
         success = remove_tag_from_item(app.state.tags_db_path, params.get('media_type'), int(params.get('tmdb_id')), params.get('tag'))
         return JSONResponse(status_code=200 if success else 500, content={"success": success})

    @app.post("/api/config/fanart")
    async def update_fanart_settings_endpoint(request: Request):
        try:
            data = await request.json()
            success = update_config_values(data, app.state.config_db_path)
            return JSONResponse(status_code=200 if success else 500, content={"success": success})
        except Exception as e:
            log(f"Error updating fanart settings: {e}", level=LOGERROR)
            return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

    @app.post("/api/sync/fanart/latest")
    async def force_fanart_latest_sync(request: Request):
        try:
            from resources.lib.fanart_client import run_fanart_latest_sync
            import threading
            threading.Thread(
                target=run_fanart_latest_sync,
                args=(app.state.config_db_path, app.state.tmdb_handler),
                daemon=True,
                name="ManualFanartSync"
            ).start()
            return JSONResponse(status_code=200, content={"success": True, "message": "Fanart latest sync triggered."})
        except Exception as e:
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    @app.get("/assets/images/{media_item}/{filename}")
    async def serve_asset_image(media_item: str, filename: str):
        assets_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "images")
        file_path = os.path.join(assets_dir, media_item, filename)

        # 1. If file exists on disk, serve it immediately
        if os.path.exists(file_path) and os.path.getsize(file_path) > 0:
            return FileResponse(file_path)

        # 2. Attempt on-demand download via Fanart if missing
        try:
            parts = media_item.split("_")
            if len(parts) >= 2:
                media_type = parts[0]  # "movie" or "show"
                item_id = int(parts[1])
                from resources.lib.fanart_client import sync_fanart_for_item
                await asyncio.to_thread(
                    sync_fanart_for_item,
                    item_id,
                    media_type,
                    app.state.tmdb_handler,
                    app.state.config_db_path,
                    force=True
                )
                if os.path.exists(file_path) and os.path.getsize(file_path) > 0:
                    return FileResponse(file_path)
        except Exception as e:
            log(f"[Orac] Error attempting on-demand fanart download for {media_item}/{filename}: {e}", level=LOGWARNING)

        # 3. Fallback: redirect to TMDB if file is still not on disk
        try:
            parts = media_item.split("_")
            if len(parts) >= 2:
                media_type = parts[0]
                item_id = int(parts[1])
                if app.state.tmdb_handler:
                    endpoint = f"/movie/{item_id}" if media_type == "movie" else f"/tv/{item_id}"
                    tmdb_data = await asyncio.to_thread(app.state.tmdb_handler._get, endpoint)
                    if tmdb_data:
                        if "poster" in filename:
                            p_path = tmdb_data.get("poster_path")
                            if p_path:
                                return RedirectResponse(f"https://image.tmdb.org/t/p/w780{p_path}")
                        elif "fanart" in filename or "landscape" in filename:
                            b_path = tmdb_data.get("backdrop_path")
                            if b_path:
                                return RedirectResponse(f"https://image.tmdb.org/t/p/w1280{b_path}")
        except Exception as e:
            log(f"[Orac] Error fetching TMDb fallback for {media_item}/{filename}: {e}", level=LOGWARNING)

        raise HTTPException(status_code=404, detail="Asset not found")

    # Local Folders & Directory Browsing Endpoints
    @app.get("/api/system/browse_dir")
    async def api_system_browse_dir(request: Request, path: Optional[str] = None):
        from resources.lib.local_folders_handler import browse_system_dir
        return browse_system_dir(path)

    @app.get("/api/local_folders/config")
    @app.get("/api/web/local_folders")
    async def api_get_local_folders_config(request: Request):
        from resources.lib.local_folders_handler import detect_slot_drive_type, get_local_folders_config
        cfg = get_local_folders_config(app.state.config_db_path)
        for slot_key, slot_cfg in cfg.items():
            try:
                slot_cfg["detected_drive"] = await asyncio.to_thread(detect_slot_drive_type, slot_cfg)
            except Exception as _exc:
                log(f"[Orac] Drive detection warning for folder slot {slot_key}: {_exc}", level=LOGWARNING)
                slot_cfg["detected_drive"] = {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}
        return {"success": True, "folders": cfg}

    @app.post("/api/local_folders/config")
    @app.post("/api/web/local_folders")
    async def api_save_local_folders_config(request: Request):
        from resources.lib.local_folders_handler import (
            detect_slot_drive_type,
            get_local_folders_config,
            save_local_folder_config,
        )
        body = await request.json()
        folder_id = body.get("folder_id")
        if not folder_id:
            raise HTTPException(status_code=400, detail="Missing folder_id")
        save_local_folder_config(app.state.config_db_path, folder_id, body)
        slot = str(folder_id).lower().replace("folder", "").strip()
        cfg = get_local_folders_config(app.state.config_db_path)
        slot_cfg = cfg.get(slot, {})
        if slot_cfg:
            try:
                slot_cfg["detected_drive"] = await asyncio.to_thread(detect_slot_drive_type, slot_cfg)
            except Exception as _exc:
                log(f"[Orac] Drive detection warning for folder slot {slot}: {_exc}", level=LOGWARNING)
                slot_cfg["detected_drive"] = {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}
        return {"success": True, "folder": slot_cfg}

    @app.get("/api/local_folders/detect_drive")
    async def api_local_folders_detect_drive(path: str = Query("")):
        from resources.lib.local_folders_handler import detect_drive_type
        info = await asyncio.to_thread(detect_drive_type, unquote(path))
        return {"success": True, **info}

    @app.get("/api/local_folders/prepare")
    async def api_local_folders_prepare(file: str = Query(...)):
        from resources.lib.local_folders_handler import prepare_local_file
        file_path = unquote(file)
        res = await asyncio.to_thread(prepare_local_file, file_path, app.state.config_db_path)
        if not res.get("permitted", True):
            raise HTTPException(status_code=403, detail="File format not permitted")
        if not res.get("ready"):
            status_code = 404 if not res.get("exists") else 500
            return JSONResponse(status_code=status_code, content={"success": False, **res})
        return JSONResponse(status_code=200, content={"success": True, **res})

    @app.get("/api/local_folders/scan")
    async def api_local_folders_scan(
        request: Request,
        folder_id: Optional[str] = None,
        media_type: str = "movie",
        title: str = "",
        year: Optional[Any] = None,
        season: Optional[Any] = None,
        episode: Optional[Any] = None,
        aliases: Optional[str] = None
    ):
        from resources.lib.local_folders_handler import scan_local_media_folders
        aliases_list = []
        if aliases:
            try:
                parsed = json.loads(aliases) if (isinstance(aliases, str) and aliases.strip().startswith("[")) else None
                if parsed and isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, dict):
                            t = item.get("title") or item.get("name") or ""
                            if t:
                                aliases_list.append(str(t).strip())
                        elif item:
                            aliases_list.append(str(item).strip())
                elif isinstance(aliases, str):
                    for a in aliases.split(","):
                        a = a.strip()
                        if a:
                            aliases_list.append(a)
                elif isinstance(aliases, list):
                    for item in aliases:
                        if isinstance(item, dict):
                            t = item.get("title") or item.get("name") or ""
                            if t:
                                aliases_list.append(str(t).strip())
                        elif item:
                            aliases_list.append(str(item).strip())
            except Exception as e:
                log(f"[Orac] Error parsing aliases in api_local_folders_scan: {e}", LOGWARNING)
                if isinstance(aliases, str):
                    aliases_list = [aliases.strip()]

        def _to_int(val):
            if val is None or val == "" or str(val).lower() == "none":
                return None
            try:
                return int(val)
            except (ValueError, TypeError):
                return None

        year_int = _to_int(year)
        season_int = _to_int(season)
        episode_int = _to_int(episode)

        results = scan_local_media_folders(
            config_db_path=app.state.config_db_path,
            folder_id=folder_id,
            media_type=media_type,
            title=title,
            year=year_int,
            season=season_int,
            episode=episode_int,
            aliases=aliases_list
        )
        return {"success": True, "results": results}
    @app.post("/api/local_folders/sync")
    @app.get("/api/local_folders/sync")
    async def api_local_folders_sync(sync: bool = False, slot: Optional[str] = None):
        watcher = getattr(app.state, 'local_library_watcher', None)
        if not watcher:
            return JSONResponse(status_code=503, content={"success": False, "error": "Local library watcher not initialized"})
        target_slots = [slot] if slot else None
        if sync:
            result = await asyncio.to_thread(watcher.run_scan, target_slots, True)
            return JSONResponse(status_code=200, content={"success": True, "stats": result})
        else:
            res = watcher.trigger_scan(synchronous=False, slots=target_slots, manual=True)
            return JSONResponse(status_code=200, content={"success": True, **res})

    @app.api_route("/api/local_folders/stream", methods=["GET", "HEAD"])
    async def api_local_folders_stream(request: Request, file: str = Query(...)):
        import mimetypes
        from resources.lib.local_folders_handler import SUPPORTED_VIDEO_EXTENSIONS
        file_path = unquote(file)
        file_exists = await asyncio.to_thread(lambda: os.path.exists(file_path) and os.path.isfile(file_path))
        if not file_exists:
            raise HTTPException(status_code=404, detail="Media file not found")
        ext = os.path.splitext(file_path)[-1].lower()
        if ext not in SUPPORTED_VIDEO_EXTENSIONS:
            raise HTTPException(status_code=403, detail="File format not permitted")
        mime_type, _ = mimetypes.guess_type(file_path)
        if not mime_type:
            if ext == '.mkv':
                mime_type = 'video/x-matroska'
            elif ext in ('.mp4', '.m4v'):
                mime_type = 'video/mp4'
            elif ext == '.avi':
                mime_type = 'video/x-msvideo'
            elif ext == '.ts':
                mime_type = 'video/mp2t'
            else:
                mime_type = 'video/mp4'
        return StreamingFileResponse(
            path=file_path,
            filename=os.path.basename(file_path),
            media_type=mime_type,
            headers={"Accept-Ranges": "bytes"}
        )

    # ------------------------------------------------------------------
    # DOWNLOAD MANAGER API
    # ------------------------------------------------------------------
    def _get_dm():
        dm = getattr(app.state, 'download_manager', None)
        if dm is None:
            from resources.lib.download_manager import DownloadManager
            dm = DownloadManager(
                config_db_path=app.state.config_db_path,
                local_library_watcher=getattr(app.state, 'local_library_watcher', None),
            )
            app.state.download_manager = dm
        return dm

    @app.get("/api/downloads")
    async def api_downloads_list():
        dm = _get_dm()
        items = await asyncio.to_thread(dm.list_downloads)
        active = sum(1 for d in items if d.get("status") in ("queued", "resolving", "cloud_pending", "downloading"))
        dests = await asyncio.to_thread(dm.get_destinations)
        return JSONResponse(status_code=200, content={
            "success": True,
            "downloads": items,
            "active_count": active,
            "destinations": dests,
        })

    @app.get("/api/downloads/destinations")
    async def api_downloads_destinations():
        dm = _get_dm()
        dests = await asyncio.to_thread(dm.get_destinations)
        return JSONResponse(status_code=200, content={"success": True, "destinations": dests})

    @app.post("/api/downloads/start")
    async def api_downloads_start(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"success": False, "error": "Invalid JSON body"})
        dm = _get_dm()
        res = await asyncio.to_thread(dm.start_download, body)
        code = 200 if res.get("success") else 400
        return JSONResponse(status_code=code, content=res)

    @app.post("/api/downloads/clear")
    async def api_downloads_clear():
        dm = _get_dm()
        removed = await asyncio.to_thread(dm.clear_completed)
        return JSONResponse(status_code=200, content={"success": True, "removed": removed})

    @app.post("/api/downloads/{job_id}/pause")
    async def api_downloads_pause(job_id: str):
        dm = _get_dm()
        res = await asyncio.to_thread(dm.pause_download, job_id)
        return JSONResponse(status_code=200 if res.get("success") else 400, content=res)

    @app.post("/api/downloads/{job_id}/resume")
    async def api_downloads_resume(job_id: str):
        dm = _get_dm()
        res = await asyncio.to_thread(dm.resume_download, job_id)
        return JSONResponse(status_code=200 if res.get("success") else 400, content=res)

    @app.post("/api/downloads/{job_id}/cancel")
    async def api_downloads_cancel(job_id: str):
        dm = _get_dm()
        res = await asyncio.to_thread(dm.cancel_download, job_id)
        return JSONResponse(status_code=200 if res.get("success") else 400, content=res)

    @app.post("/api/downloads/{job_id}/retry")
    async def api_downloads_retry(job_id: str):
        dm = _get_dm()
        res = await asyncio.to_thread(dm.retry_download, job_id)
        return JSONResponse(status_code=200 if res.get("success") else 400, content=res)

    @app.delete("/api/downloads/{job_id}")
    async def api_downloads_delete(job_id: str, delete_file: bool = Query(False)):
        dm = _get_dm()
        res = await asyncio.to_thread(dm.delete_download, job_id, delete_file)
        return JSONResponse(status_code=200 if res.get("success") else 404, content=res)

    @app.get("/api/local/prefetch_lookup")
    async def api_local_prefetch_lookup(
        tmdb_id: int = Query(...),
        season: int = Query(...),
        episode: int = Query(...),
    ):
        dm = getattr(app.state, "download_manager", None)
        if not dm:
            return JSONResponse(status_code=200, content={"found": False})
        res = await asyncio.to_thread(dm.get_completed_local_episode, tmdb_id, season, episode)
        return JSONResponse(status_code=200, content=res or {"found": False})

    @app.get("/api/prefetch/config")
    async def api_prefetch_get_config():
        prefetcher = getattr(app.state, "nextep_prefetcher", None)
        if prefetcher:
            return JSONResponse(status_code=200, content={"success": True, **prefetcher.get_status()})
        from resources.lib.nextep_prefetcher import get_prefetch_config
        cfg = get_prefetch_config(app.state.config_db_path)
        return JSONResponse(status_code=200, content={"success": True, "config": cfg, "used_bytes": 0, "used_gb": 0.0, "cap_gb": cfg["max_gb"], "running": False})

    @app.post("/api/prefetch/config")
    async def api_prefetch_save_config(request: Request):
        body = await request.json()
        from resources.lib.nextep_prefetcher import save_prefetch_config
        cfg = await asyncio.to_thread(save_prefetch_config, body if isinstance(body, dict) else {}, app.state.config_db_path)
        prefetcher = getattr(app.state, "nextep_prefetcher", None)
        if prefetcher and cfg.get("enabled"):
            prefetcher.trigger_sweep(delay_seconds=0.5)
        status = prefetcher.get_status() if prefetcher else {"config": cfg}
        return JSONResponse(status_code=200, content={"success": True, **status})

    @app.post("/api/prefetch/run")
    async def api_prefetch_run():
        prefetcher = getattr(app.state, "nextep_prefetcher", None)
        if not prefetcher:
            return JSONResponse(status_code=503, content={"success": False, "error": "Auto-prefetcher is not initialized"})
        if prefetcher._sweep_lock.locked():
            return JSONResponse(status_code=200, content={"success": True, "started": False, "message": "Prefetch sweep already running"})
        threading.Thread(
            target=prefetcher.run_sweep,
            kwargs={"force": True},
            daemon=True,
            name="ManualPrefetchSweep",
        ).start()
        return JSONResponse(status_code=200, content={"success": True, "started": True})

    @app.post("/api/prefetch/clear")
    async def api_prefetch_clear():
        dm = _get_dm()
        deleted = await asyncio.to_thread(dm.delete_all_prefetches)
        prefetcher = getattr(app.state, "nextep_prefetcher", None)
        status = prefetcher.get_status() if prefetcher else None
        return JSONResponse(status_code=200, content={"success": True, "deleted": deleted, "status": status})

    @app.get("/api/client_profiles/schema")
    async def api_client_profiles_schema():
        from resources.lib.client_profiles import get_settings_schema
        return JSONResponse(status_code=200, content={"success": True, "schema": get_settings_schema()})

    def _build_profile_menu_catalog():
        from resources.lib.client_profiles import BUILTIN_MENU_ITEMS, MENU_ICON_OPTIONS, default_main_menu
        from resources.lib.tags_handler import get_all_tags_with_counts

        list_items = []
        seen_lists = set()
        try:
            for list_type, loader in (("my_lists", get_my_lists), ("generic_lists", get_generic_lists)):
                for item_type in ("movie", "tvshow"):
                    entries = loader(
                        app.state.lists_db_path,
                        list_type,
                        item_type,
                        app.state.ext_indexes_db_path,
                        config_db_path=app.state.config_db_path,
                    ) or []
                    for entry in entries:
                        list_id = str(entry.get("list_id") or "")
                        if list_id.startswith("tmdb:index:"):
                            continue
                        raw_name = entry.get("name") or entry.get("slug") or "Unnamed List"
                        slug = entry.get("slug") or raw_name
                        owner = entry.get("owner") or entry.get("user") or ""
                        source = (entry.get("source") or "unknown").lower()
                        dedupe_key = (list_type, source, list_id, slug, item_type)
                        if dedupe_key in seen_lists:
                            continue
                        seen_lists.add(dedupe_key)
                        display_name = " ".join(w.capitalize() for w in str(raw_name).split())
                        type_label = "Movies" if item_type == "movie" else "TV Shows"
                        kind_label = "My Lists" if list_type == "my_lists" else "Generic"
                        subtitle_parts = [source.upper(), kind_label, type_label]
                        if owner and owner.lower() != source:
                            subtitle_parts.append(owner)
                        list_items.append({
                            "name": display_name,
                            "subtitle": " • ".join(subtitle_parts),
                            "source": source,
                            "list_type": list_type,
                            "item_type": item_type,
                            "mode": "lists.build_list",
                            "icon": source if source in ("trakt", "tmdb", "imdb") else "lists",
                            "is_folder": True,
                            "params": {
                                "list_type": list_type,
                                "list_name": raw_name,
                                "item_type": item_type,
                                "user": owner,
                                "slug": slug,
                                "list_id": list_id,
                                "source": source,
                            },
                        })
        except Exception as exc:
            log(f"[ClientProfiles] Error loading lists for menu catalog: {exc}", level=LOGERROR)

        internal_indexes = []
        try:
            for idx in get_internal_indexes(app.state.ext_indexes_db_path, None) or []:
                idx_id = idx.get("id") or "Unnamed Index"
                media_type = idx.get("media_type") or "movie"
                p_dict = idx.get("parameters") or {}
                if isinstance(p_dict, str):
                    try:
                        p_dict = json.loads(p_dict)
                    except (ValueError, TypeError):
                        p_dict = {}
                is_random = p_dict.get("sort_by") == "random" or p_dict.get("sort_by_tv") == "random"
                with_lists = [x.strip().lower() for x in str(p_dict.get("with_lists", "")).split(",") if x.strip()]
                has_next_ep = "orac|next_episodes" in with_lists
                internal_indexes.append({
                    "name": idx_id,
                    "subtitle": f"Internal Index • {media_type}",
                    "kind": "internal",
                    "media_type": media_type,
                    "mode": "indexer.internal_view",
                    "icon": "lists",
                    "is_folder": True,
                    "params": {
                        "index_id": idx_id,
                        "item_type": media_type,
                        "is_random": "true" if is_random else "false",
                        "no_cache": "true" if (is_random or has_next_ep) else "false",
                    },
                })
        except Exception as exc:
            log(f"[ClientProfiles] Error loading internal indexes for menu catalog: {exc}", level=LOGERROR)

        external_indexes = []
        try:
            with app.state.db_manager.connection(app.state.ext_indexes_db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT id, media_type, parameters FROM external_indexes ORDER BY id").fetchall()
                for row in rows:
                    row_id = row["id"] or "Unnamed Index"
                    raw_media = (row["media_type"] or "movie").lower()
                    media_type = "tvshow" if raw_media in ("tv", "tvshow", "show") else "movie"
                    raw_params = row["parameters"]
                    if isinstance(raw_params, (dict, list)):
                        param_str = json.dumps(raw_params)
                    else:
                        param_str = str(raw_params or "")
                    is_random = "[random]" in param_str
                    external_indexes.append({
                        "name": row_id,
                        "subtitle": f"External / Discover Index • {media_type}",
                        "kind": "external",
                        "media_type": media_type,
                        "mode": "indexer.external_discover",
                        "icon": "discover",
                        "is_folder": True,
                        "params": {
                            "media_type": media_type,
                            "name": row_id,
                            "is_random": "true" if is_random else "false",
                        },
                    })
        except Exception as exc:
            log(f"[ClientProfiles] Error loading external indexes for menu catalog: {exc}", level=LOGERROR)

        tag_items = []
        try:
            for tag in get_all_tags_with_counts(app.state.tags_db_path) or []:
                tag_name = tag.get("tag_name") or ""
                if not tag_name:
                    continue
                movies = int(tag.get("movie_count") or 0)
                shows = int(tag.get("show_count") or 0)
                tag_items.append({
                    "name": tag_name.capitalize(),
                    "subtitle": f"{movies} Movie{'s' if movies != 1 else ''}, {shows} Show{'s' if shows != 1 else ''}",
                    "mode": "tags.list",
                    "icon": "lists",
                    "is_folder": True,
                    "params": {"tag_name": tag_name},
                })
        except Exception as exc:
            log(f"[ClientProfiles] Error loading tags for menu catalog: {exc}", level=LOGERROR)

        return {
            "builtin": BUILTIN_MENU_ITEMS,
            "lists": list_items,
            "internal_indexes": internal_indexes,
            "external_indexes": external_indexes,
            "tags": tag_items,
            "icons": MENU_ICON_OPTIONS,
            "default_menu": default_main_menu(),
        }

    @app.get("/api/client_profiles/menu_catalog")
    async def api_client_profiles_menu_catalog():
        catalog = await asyncio.to_thread(_build_profile_menu_catalog)
        return JSONResponse(status_code=200, content={"success": True, "catalog": catalog})

    @app.get("/api/client_profiles")
    async def api_client_profiles_list():
        from resources.lib.client_profiles import list_profiles
        profiles = await asyncio.to_thread(list_profiles, app.state.config_db_path)
        return JSONResponse(status_code=200, content={"success": True, "profiles": profiles})

    @app.get("/api/client_profiles/{profile_name}")
    async def api_client_profiles_get(profile_name: str, request: Request):
        from resources.lib.client_profiles import get_profile
        profile = await asyncio.to_thread(get_profile, app.state.config_db_path, profile_name)
        if not profile:
            return JSONResponse(status_code=404, content={"success": False, "error": "Profile not found"})

        query = parse_qs_fastapi(request)
        raw_since = query.get("since_rev", [None])[0]
        if raw_since is not None:
            try:
                since_rev = int(raw_since)
                if int(profile["revision"]) <= since_rev:
                    return JSONResponse(
                        status_code=200,
                        content={
                            "success": True,
                            "changed": False,
                            "name": profile["name"],
                            "revision": profile["revision"],
                        },
                    )
            except (TypeError, ValueError):
                pass
        return JSONResponse(status_code=200, content={"success": True, "changed": True, "profile": profile})

    @app.post("/api/client_profiles")
    async def api_client_profiles_create(request: Request):
        from resources.lib.client_profiles import get_profile, save_profile
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"success": False, "error": "Invalid JSON body"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"success": False, "error": "Invalid payload"})

        name = body.get("name")
        clone_from = body.get("clone_from")
        settings = body.get("settings")
        description = body.get("description")
        manage_menus = body.get("manage_menus")
        menu_items = body.get("menu_items")

        existing = await asyncio.to_thread(get_profile, app.state.config_db_path, name or "")
        if existing:
            return JSONResponse(status_code=409, content={"success": False, "error": f"Profile '{existing['name']}' already exists"})

        if clone_from:
            src = await asyncio.to_thread(get_profile, app.state.config_db_path, clone_from)
            if not src:
                return JSONResponse(status_code=404, content={"success": False, "error": f"Source profile '{clone_from}' not found"})
            if settings is None:
                settings = src.get("settings")
            if manage_menus is None:
                manage_menus = src.get("manage_menus")
            if menu_items is None:
                menu_items = src.get("menu_items")

        try:
            saved = await asyncio.to_thread(
                save_profile,
                app.state.config_db_path,
                name,
                settings=settings,
                description=description,
                manage_menus=manage_menus,
                menu_items=menu_items,
            )
            return JSONResponse(status_code=200, content={"success": True, "profile": saved})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"success": False, "error": str(exc)})
        except Exception as exc:
            log(f"[ClientProfiles] Create failed: {exc}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(exc)})

    @app.put("/api/client_profiles/{profile_name}")
    async def api_client_profiles_update(profile_name: str, request: Request):
        from resources.lib.client_profiles import get_profile, save_profile
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"success": False, "error": "Invalid JSON body"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"success": False, "error": "Invalid payload"})

        new_name = (body.get("new_name") or "").strip()
        target_name = new_name or profile_name
        rename_from = profile_name if (new_name and new_name.lower() != profile_name.lower()) else None
        if rename_from is None:
            existing = await asyncio.to_thread(get_profile, app.state.config_db_path, profile_name)
            if not existing and not body.get("create_if_missing"):
                return JSONResponse(status_code=404, content={"success": False, "error": "Profile not found"})

        try:
            saved = await asyncio.to_thread(
                save_profile,
                app.state.config_db_path,
                target_name,
                settings=body.get("settings"),
                description=body.get("description"),
                rename_from=rename_from,
                manage_menus=body.get("manage_menus"),
                menu_items=body.get("menu_items"),
            )
            return JSONResponse(status_code=200, content={"success": True, "profile": saved})
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"success": False, "error": str(exc)})
        except FileExistsError as exc:
            return JSONResponse(status_code=409, content={"success": False, "error": str(exc)})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"success": False, "error": str(exc)})
        except Exception as exc:
            log(f"[ClientProfiles] Update failed: {exc}", level=LOGERROR)
            return JSONResponse(status_code=500, content={"success": False, "error": str(exc)})

    @app.delete("/api/client_profiles/{profile_name}")
    async def api_client_profiles_delete(profile_name: str):
        from resources.lib.client_profiles import delete_profile
        deleted = await asyncio.to_thread(delete_profile, app.state.config_db_path, profile_name)
        if not deleted:
            return JSONResponse(status_code=404, content={"success": False, "error": "Profile not found"})
        return JSONResponse(status_code=200, content={"success": True})

    @app.get("/api/debug/memory")
    async def api_debug_memory(
        gc_collect: bool = Query(False, alias="gc"),
        tracemalloc: Optional[str] = Query(None),
        top: int = Query(15, ge=1, le=50),
    ):
        from resources.lib.memory_diagnostics import collect_memory_diagnostics
        report = await asyncio.to_thread(
            collect_memory_diagnostics,
            app.state,
            run_gc=gc_collect,
            tracemalloc_action=tracemalloc,
            top_n=top,
        )
        return JSONResponse(status_code=200, content={"success": True, **report})

    # Serve static UI files at /web
    # The directory needs to exist to mount properly
    ui_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "web_ui")
    if os.path.exists(ui_dir):
        app.mount("/web", StaticFiles(directory=ui_dir, html=True), name="web")

    # Serve static downloaded image files at /assets/images
    assets_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "images")
    os.makedirs(assets_dir, exist_ok=True)
    app.mount("/assets/images", StaticFiles(directory=assets_dir), name="assets_images")

    return app

def start_http_server(**kwargs):
    import uvicorn
    app = app_factory(**kwargs)
    port = kwargs.get("port", 5555)
    config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level="info")
    server = uvicorn.Server(config)
    def run():
        # Uvicorn run loop
        asyncio.run(server.serve())
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return server