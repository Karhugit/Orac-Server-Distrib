import os
import sqlite3
from resources.lib.db_utils import db_connect
import json
from resources.lib.log_utils import log, LOGERROR, LOGDEBUG, LOGINFO
from time import time

def _format_tmdb_show_details(show_details, tmdb_handler): 
    """Formats a raw TMDb show details object into the application's standard format."""
    first_aired = show_details.get('first_air_date', '')
    year = int(first_aired.split('-')[0]) if first_aired and first_aired.split('-')[0].isdigit() else None

    # Extract network, country, and external IDs from the TMDb response
    network = show_details.get('networks', [{}])[0].get('name') if show_details.get('networks') else None
    country = show_details.get('origin_country', [None])[0] if show_details.get('origin_country') else None
    external_ids = show_details.get('external_ids', {}) or {}
    imdb_id = external_ids.get('imdb_id')
    tvdb_id = external_ids.get('tvdb_id')

    show_images = tmdb_handler.get_show_images_from_data(show_details)

    show_result = {
        'show_tmdb_id': show_details.get('id'),
        'title': show_details.get('name'),
        'original_title': show_details.get('original_name'),
        'year': year,
        'first_aired': first_aired,
        'overview': show_details.get('overview'),
        'status': show_details.get('status'),
        'tagline': show_details.get('tagline'),
        'rating': show_details.get('vote_average'),
        'votes': show_details.get('vote_count'),
        'poster_path': show_images.get('poster'),
        'fanart_path': show_images.get('fanart'),
        'thumbnail_path': show_images.get('thumb'),
        'clearlogo_path': show_images.get('clearlogo'),
        'landscape_path': show_images.get('landscape'),
        'genres': [genre['name'] for genre in show_details.get('genres', [])],
        # Fields not available from TMDb in this call are set to default/null values
        'show_trakt_id': None, 'imdb_id': imdb_id, 'tvdb_id': tvdb_id, 'slug': None, 'last_updated': None, 'dropped': 0,
        'trailer': None, 'certification': None, 'network': network, 'country': country,
        'seasons': []
    }

    tmdb_seasons = tmdb_handler.get_seasons_and_episodes_from_full_data(show_details)
    for season_data in tmdb_seasons:
        season_images = tmdb_handler.get_season_images_from_data(season_data, show_details)
        formatted_season = {
            'season': season_data.get('season_number'),
            'title': season_data.get('name'),
            'overview': season_data.get('overview'),
            'air_date': season_data.get('air_date'),
            'episode_count': len(season_data.get('episodes', [])),
            'poster_path': season_images.get('poster'),
            'fanart_path': season_images.get('fanart'),
            'episodes': []
        }

        for episode_data in season_data.get('episodes', []):
            formatted_episode = dict(episode_data)
            formatted_episode['episode_title'] = episode_data.get('name')
            formatted_episode['episode_overview'] = episode_data.get('overview')

            # Get episode images
            episode_images = tmdb_handler.get_episode_images_from_data(episode_data, show_details)
            formatted_episode['episode_poster_path'] = episode_images.get('poster')
            formatted_episode['episode_fanart_path'] = episode_images.get('fanart')
            formatted_episode['episode_thumbnail_path'] = episode_images.get('thumb')
            formatted_episode['episode_landscape_path'] = episode_images.get('landscape')

            # Watched status is unknown for non-DB items
            formatted_episode['watched_at'] = None
            formatted_episode['percent_watched'] = 0
            formatted_episode['episode_trakt_id'] = None  # Not available from TMDb
            formatted_episode['tmdb_id'] = episode_data.get('id')
            formatted_episode['show_tmdb_id'] = show_details.get('id')
            formatted_episode['first_aired'] = episode_data.get('air_date')
            formatted_episode['rating'] = episode_data.get('vote_average')
            formatted_episode['votes'] = episode_data.get('vote_count')
            formatted_episode['episode_number'] = episode_data.get('episode_number')
            formatted_episode['season'] = episode_data.get('season_number')
            formatted_season['episodes'].append(formatted_episode)
        
        show_result['seasons'].append(formatted_season)

    return show_result

def _recover_anime_tmdb_id(dead_tmdb_id, tmdb_handler):
    """
    If a show TMDb ID was deleted or merged on TMDb (returning 404), checks anime_mappings.db
    for a cross-referenced TVDB ID and resolves the canonical TMDb ID via find_by_external_id.
    """
    if not dead_tmdb_id or not tmdb_handler or not hasattr(tmdb_handler, "find_by_external_id"):
        return None
    try:
        from resources.lib.config_loader import ConfigLoader
        cfg = ConfigLoader()
        anime_db = cfg.db_paths.get("anime_mappings", "anime_mappings.db")
        with db_connect(anime_db) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT tvdb_id, anilist_id FROM anime_identities WHERE tmdb_id = ? AND tvdb_id IS NOT NULL LIMIT 1",
                (int(dead_tmdb_id),),
            )
            r = cur.fetchone()
            if not r:
                cur.execute(
                    """
                    SELECT target_id FROM anime_episode_mappings
                    WHERE source_descriptor = ? AND target_provider = 'tvdb_show' AND target_id IS NOT NULL LIMIT 1
                    """,
                    (f"tmdb_show:{dead_tmdb_id}:s1",),
                )
                r2 = cur.fetchone()
                tvdb_id = r2[0] if r2 else None
            else:
                tvdb_id = r[0]

            if tvdb_id and str(tvdb_id).isdigit():
                res = tmdb_handler.find_by_external_id(str(tvdb_id), source="tvdb_id")
                if res and res.get("id"):
                    canonical_id = int(res["id"])
                    # Auto-heal the identity row so future lookups hit the canonical ID directly
                    cur.execute(
                        "UPDATE anime_identities SET tmdb_id = ? WHERE tmdb_id = ? OR tvdb_id = ?",
                        (canonical_id, int(dead_tmdb_id), int(tvdb_id)),
                    )
                    conn.commit()
                    log(f"[ShowHandler] Auto-healed dead TMDb ID {dead_tmdb_id} -> canonical ID {canonical_id} (via TVDB {tvdb_id})", LOGINFO)
                    return canonical_id
    except Exception as exc:
        log(f"[ShowHandler] Error in _recover_anime_tmdb_id: {exc}", LOGDEBUG)
    return None


def _get_local_episode_keys_for_show(show_tmdb_id, config_db_path):
    """Returns set of (season, episode) ints present on disk for a show."""
    keys = set()
    if not config_db_path or show_tmdb_id is None:
        return keys
    try:
        tid = int(show_tmdb_id)
    except (ValueError, TypeError):
        return keys

    try:
        with db_connect(config_db_path) as conn:
            try:
                lib_rows = conn.execute(
                    """
                    SELECT season, episode, path FROM local_media_library
                    WHERE media_type IN ('show', 'episode') AND tmdb_id = ?
                      AND season IS NOT NULL AND episode IS NOT NULL
                    """,
                    (tid,),
                ).fetchall()
                for s_num, e_num, path_val in lib_rows:
                    if path_val and os.path.isfile(path_val):
                        try:
                            keys.add((int(s_num), int(e_num)))
                        except (ValueError, TypeError):
                            pass
            except Exception:
                pass

            try:
                dl_rows = conn.execute(
                    """
                    SELECT season, episode, dest_path FROM downloads
                    WHERE media_type = 'episode' AND status = 'completed' AND tmdb_id = ?
                      AND season IS NOT NULL AND episode IS NOT NULL
                    """,
                    (tid,),
                ).fetchall()
                for s_num, e_num, path_val in dl_rows:
                    if path_val and os.path.isfile(path_val):
                        try:
                            keys.add((int(s_num), int(e_num)))
                        except (ValueError, TypeError):
                            pass
            except Exception:
                pass
    except Exception as exc:
        log(f"[ShowHandler] Local episode lookup error for TMDB {show_tmdb_id}: {exc}", level=LOGDEBUG)
    return keys


def _apply_local_download_metadata(show_result, show_tmdb_id, config_db_path, local_only=False):
    """Tags episodes with has_local_download and optionally filters seasons/episodes to local files only."""
    if not isinstance(show_result, dict):
        return
    local_keys = _get_local_episode_keys_for_show(show_tmdb_id, config_db_path)
    filtered_seasons = []

    for s_obj in show_result.get("seasons") or []:
        if not isinstance(s_obj, dict):
            continue
        raw_eps = s_obj.get("episodes") or []
        kept_eps = []
        for ep in raw_eps:
            if not isinstance(ep, dict):
                continue
            raw_s = ep.get("season") if ep.get("season") is not None else s_obj.get("season", 1)
            raw_e = ep.get("episode_number") if ep.get("episode_number") is not None else ep.get("episode")
            try:
                ep_key = (int(raw_s), int(raw_e))
            except (ValueError, TypeError):
                ep_key = None
            has_dl = bool(ep_key and ep_key in local_keys)
            ep["has_local_download"] = has_dl
            if not local_only or has_dl:
                kept_eps.append(ep)

        if local_only:
            if not kept_eps:
                continue
            s_obj["episodes"] = kept_eps
            s_obj["episode_count"] = len(kept_eps)
            s_obj["watched_episodes"] = sum(
                1
                for ep in kept_eps
                if ep.get("watched")
                or ep.get("watched_status") == 2
                or float(ep.get("percent_watched") or 0) >= 90
            )
        filtered_seasons.append(s_obj)

    if local_only:
        show_result["seasons"] = filtered_seasons
        show_result["total_seasons"] = len(filtered_seasons)


def handle_show_request(
    show_tmdb_id,
    user,
    tvshows_static_db_path,
    tvshows_dynamic_db_path,
    tmdb_handler,
    config_db_path=None,
    local_only=False,
):
    """
    Returns enriched show data (including seasons and episodes)
    for a given show TMDb ID and user.
    """
    try:
        starttime = time()
        with db_connect(tvshows_static_db_path) as static_conn:
            # Use row factory to get dict-like rows
            static_conn.row_factory = sqlite3.Row
            
            # Attach dynamic DB to static connection for joins
            static_conn.execute(f"ATTACH DATABASE ? AS dynamic_db", (tvshows_dynamic_db_path,))
            
            static_cursor = static_conn.cursor()

            # 1. Get Show Details
            static_cursor.execute("SELECT * FROM shows WHERE show_tmdb_id = ?", (show_tmdb_id,))
            show_data = static_cursor.fetchone()

            if not show_data:
                log(f"Show with TMDb ID {show_tmdb_id} not found in DB. Fetching from TMDb.", LOGINFO)
                show_details = tmdb_handler.get_full_show_details(show_tmdb_id)
                if not show_details:
                    canonical_id = _recover_anime_tmdb_id(show_tmdb_id, tmdb_handler)
                    if canonical_id and canonical_id != show_tmdb_id:
                        log(f"[ShowHandler] Retrying handle_show_request with recovered TMDb ID {canonical_id}", LOGINFO)
                        return handle_show_request(
                            canonical_id,
                            user,
                            tvshows_static_db_path,
                            tvshows_dynamic_db_path,
                            tmdb_handler,
                            config_db_path=config_db_path,
                            local_only=local_only,
                        )
                    return 404, "Show not found in local database or TMDb", "text/plain"
                
                formatted_show = _format_tmdb_show_details(show_details, tmdb_handler)
                try:
                    from resources.lib.config_handler import get_tvmaze_config
                    if get_tvmaze_config().get("tvmaze_enabled"):
                        from resources.lib.tvmaze_client import get_tvmaze_client
                        get_tvmaze_client().enrich_show_episodes_in_memory(formatted_show, db_path=None)
                except Exception as exc:
                    log(f"[ShowsHandler] TVMaze live fallback enrichment error: {exc}", level=LOGDEBUG)
                _apply_local_download_metadata(formatted_show, show_tmdb_id, config_db_path, local_only=local_only)
                return 200, json.dumps(formatted_show), "application/json"
            
            show_result = dict(show_data)
            show_result["dropped"] = int(bool(show_result.get("dropped")))
            # Debug logging to verify imdb_id is present in the database row
            log(f"[ShowHandler] Raw DB row keys for TMDb ID {show_tmdb_id}: {list(show_result.keys())}", LOGDEBUG)
            log(f"[ShowHandler] IMDB ID from DB: {show_result.get('imdb_id', 'NOT FOUND')}", LOGINFO)
            show_trakt_id = show_result['show_trakt_id']

            # 1a. Get Genres for the show
            static_cursor.execute("SELECT genre FROM tvshows_genres WHERE tmdb_id = ?", (show_tmdb_id,))
            genres = [row['genre'] for row in static_cursor.fetchall()]
            show_result['genres'] = genres

            # 2. Get all seasons for the show
            # DB Schema Update: seasons table now uses show_tmdb_id as Foreign Key linked to show_id
            static_cursor.execute("SELECT * FROM seasons WHERE show_id = ? ORDER BY season", (show_tmdb_id,))
            seasons_data = static_cursor.fetchall()
            
            seasons_dict = {s['season']: dict(s) for s in seasons_data}
            for season_num in seasons_dict:
                seasons_dict[season_num]['episodes'] = []

            # 3. Get all episodes for the show with watched status
            static_cursor.execute("""
                SELECT e.*, we.watched_at, COALESCE(we.percent_watched, 0) as percent_watched
                FROM episodes e
                LEFT JOIN dynamic_db.watched_episodes we ON e.tmdb_id = we.tmdb_id AND we.user = ? COLLATE NOCASE
                WHERE e.show_id = ?
                ORDER BY e.season, e.episode_number
            """, (user, show_tmdb_id))
            
            episodes_data = static_cursor.fetchall()
            for episode_row in episodes_data:
                episode_dict = dict(episode_row)
                for seg_key in ('intro', 'outro'):
                    val = episode_dict.get(seg_key)
                    if val and isinstance(val, str):
                        try:
                            episode_dict[seg_key] = json.loads(val)
                        except Exception:
                            pass
                    elif val == '':
                        episode_dict[seg_key] = None
                season_number = episode_dict['season']
                if season_number in seasons_dict:
                    seasons_dict[season_number]['episodes'].append(episode_dict)
            
            show_result['seasons'] = sorted(list(seasons_dict.values()), key=lambda s: s['season'])

            try:
                from resources.lib.config_handler import get_tvmaze_config
                if get_tvmaze_config().get("tvmaze_enabled"):
                    from resources.lib.tvmaze_client import get_tvmaze_client
                    get_tvmaze_client().enrich_show_episodes_in_memory(show_result, db_path=tvshows_static_db_path)
            except Exception as exc:
                log(f"[ShowsHandler] TVMaze DB fallback enrichment error: {exc}", level=LOGDEBUG)

            # Check if we need to fetch/sync fanart
            try:
                from resources.lib.config_handler import get_fanart_config
                config = get_fanart_config()
                if config["fanart_enabled"]:
                    if show_result.get("fanart_last_updated") is None:
                        log(f"[ShowsHandler] Fanart enabled but not populated for TV show TMDb ID {show_tmdb_id}, fetching on-the-fly...", LOGINFO)
                        from resources.lib.fanart_client import sync_fanart_for_item
                        sync_fanart_for_item(show_tmdb_id, "show", tmdb_handler, config_db_path=None, force=True)
                        # Re-read the database row to get updated values
                        static_cursor.execute("SELECT poster_path, fanart_path, clearlogo_path, thumbnail_path, landscape_path, fanart_last_updated FROM shows WHERE show_tmdb_id = ?", (show_tmdb_id,))
                        row2 = static_cursor.fetchone()
                        if row2:
                            show_result["poster_path"] = row2[0]
                            show_result["fanart_path"] = row2[1]
                            show_result["clearlogo_path"] = row2[2]
                            show_result["thumbnail_path"] = row2[3]
                            show_result["landscape_path"] = row2[4]
                            show_result["fanart_last_updated"] = row2[5]
            except Exception as e:
                log(f"[ShowsHandler] Error in fanart sync: {e}", LOGERROR)

            # Format all artwork keys using format_image_url to ensure absolute URLs
            from resources.lib.formatting_utils import format_image_url
            show_result["poster_path"] = format_image_url(show_result.get("poster_path"), "w780", tmdb_handler)
            show_result["fanart_path"] = format_image_url(show_result.get("fanart_path"), "w1280", tmdb_handler)
            show_result["thumbnail_path"] = format_image_url(show_result.get("thumbnail_path"), "w780", tmdb_handler)
            show_result["landscape_path"] = format_image_url(show_result.get("landscape_path"), "w1280", tmdb_handler)
            show_result["clearlogo_path"] = format_image_url(show_result.get("clearlogo_path"), "w500", tmdb_handler)

            static_conn.execute("DETACH DATABASE dynamic_db")

            _apply_local_download_metadata(show_result, show_tmdb_id, config_db_path, local_only=local_only)
            log(f"[Orac] handle_show_request took {time() - starttime:.2f} seconds for TMDb ID {show_tmdb_id}", level=LOGDEBUG)
            
            return 200, json.dumps(show_result), "application/json"

    except Exception as e:
        log(f"[Orac] Error in handle_show_request: {e}", level=LOGERROR)
        return 500, "Error getting show", "text/plain"
