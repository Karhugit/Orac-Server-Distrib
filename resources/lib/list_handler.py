
# handlers/list_handler.py
import sqlite3
from resources.lib.db_utils import db_connect
import json
import asyncio
from resources.lib.log_utils import log, LOGERROR, LOGINFO, LOGWARNING, LOGDEBUG
from collections import defaultdict
from resources.lib.tmdb_lists import TMDB_GENERIC_LISTS
from resources.lib.trakt_list_sync import add_movie
from resources.lib.db_utils import add_tvshow
from resources.lib.formatting_utils import format_movie, format_tvshow, format_image_url

def _get_list_movies(list_name, user, movies_static_db_path, movies_dynamic_db_path, lists_db_path, preserve_order=False, list_id=None):
    # Step 1: Get TMDB IDs for movies in the specified list from list_items + lists DB
    with db_connect(lists_db_path) as lists_conn:
        lists_cursor = lists_conn.cursor()
        if list_id:
            lists_cursor.execute("""
                SELECT tmdb_id
                FROM list_items
                WHERE list_id = ? AND media_type = 'movie'
                ORDER BY id ASC
            """, (list_id,))
        else:
            lists_cursor.execute("""
                SELECT li.tmdb_id
                FROM list_items li
                JOIN lists l ON li.list_id = l.list_id 
                WHERE (l.slug = ? OR LOWER(REPLACE(REPLACE(l.name, ' ', '-'), '_', '-')) = LOWER(?)) 
                  AND li.media_type = 'movie' 
                  AND (LOWER(l.user) = LOWER(?) OR l.user IN ('tmdb', 'external_index') OR l.list_id LIKE 'tmdb:index:%' OR l.list_id LIKE 'local:%' OR l.source = 'local')
                ORDER BY li.id ASC
            """, (list_name, list_name, user or '',))
        tmdb_ids = [row[0] for row in lists_cursor.fetchall() if row[0] and str(row[0]).lower() not in ('none', 'null', '')]
        log(f"[Orac] _get_list_movies: Found {len(tmdb_ids)} TMDB IDs for list '{list_id or list_name}': {tmdb_ids}", level=LOGDEBUG)

    if not tmdb_ids:
        return []

    # Step 2: Query movie details from the static DB using TMDB IDs
    placeholders = ",".join(["?"] * len(tmdb_ids))
    with db_connect(movies_static_db_path) as static_conn:
        static_cursor = static_conn.cursor()
        static_cursor.execute(f"""attach database '{movies_dynamic_db_path}' as dynamic;""")
        static_cursor.execute(f"""
            SELECT 
                m.tmdb_id, m.imdb_id, m.title, m.year, m.released, 
                m.tagline, m.overview, m.runtime, m.country, m.rating, 
                m.language, m.certification, m.original_title, m.trakt_id, 
                m.poster_path, m.fanart_path, m.thumbnail_path, 
                m.landscape_path, m.clearlogo_path, m.belongs_to_collection,
                m.studio, ms.watched, mg.genre
            FROM movies m
            LEFT JOIN movie_genres mg ON m.tmdb_id = mg.tmdb_id
            LEFT JOIN dynamic.movie_status ms ON m.tmdb_id = ms.tmdb_id
            WHERE m.tmdb_id IN ({placeholders})
            ORDER BY m.released DESC, m.tmdb_id, mg.genre
        """, tmdb_ids)
        rows = static_cursor.fetchall()
        log(f"[Orac] _get_list_movies: Query returned {len(rows)} rows for {len(tmdb_ids)} IDs.", level=LOGDEBUG)
        static_cursor.execute("detach database dynamic;")

    movies_dict = defaultdict(lambda: {
        "tmdb_id": None, "imdb_id": None, "title": None, "year": None, "released": None,
        "tagline": None, "overview": None, "runtime": None, "country": None,
        "rating": None, "language": None, "certification": None, "original_title": None,
        "trakt_id": None, "poster_path": None, "fanart_path": None, "thumbnail_path": None,
        "landscape_path": None, "clearlogo_path": None, "belongs_to_collection": None,
        "studio": None, "watched": None, "genres": [], "media_type": "movie"
    })

    for row in rows:
        tmdb_id = row[0]
        # Use TMDB ID as key because Trakt ID can be None for web-sourced items
        if movies_dict[tmdb_id]["tmdb_id"] is None:
            movies_dict[tmdb_id].update({
                "tmdb_id": tmdb_id, "imdb_id": row[1], "title": row[2], "year": row[3], "released": row[4],
                "tagline": row[5], "overview": row[6], "runtime": row[7], "country": row[8],
                "rating": row[9], "language": row[10], "certification": row[11], "original_title": row[12],
                "trakt_id": row[13], "poster_path": row[14], "fanart_path": row[15], "thumbnail_path": row[16],
                "landscape_path": row[17], "clearlogo_path": row[18],
                "belongs_to_collection": json.loads(row[19]) if row[19] else None,
                "studio": json.loads(row[20]) if row[20] else None,
                "watched": row[21] if row[21] is not None else 0
            })
        genre = row[22]
        if genre and genre not in movies_dict[tmdb_id]["genres"]:
            movies_dict[tmdb_id]["genres"].append(genre)

    movies = [format_movie(m, None) for m in list(movies_dict.values())]
    if preserve_order:
        id_to_index = {int(tmdb_id): idx for idx, tmdb_id in enumerate(tmdb_ids)}
        movies.sort(key=lambda x: id_to_index.get(x["tmdb_id"], 999))
    else:
        movies.sort(key=lambda x: str(x.get("released") or 0), reverse=True)
    return movies

def _get_list_shows(list_name, user, tvshows_static_db_path, tvshows_dynamic_db_path, lists_db_path, preserve_order=False, list_id=None):
    def get_total_seasons_and_episodes(show_tmdb_id, static_conn, dynamic_conn):
        static_cursor = static_conn.cursor()
        static_cursor.execute("SELECT COUNT(DISTINCT season) FROM episodes WHERE show_id = ?", (show_tmdb_id,))
        total_seasons = static_cursor.fetchone()[0]
        static_cursor.execute("SELECT COUNT(*) FROM episodes WHERE show_id = ?", (show_tmdb_id,))
        total_episodes = static_cursor.fetchone()[0]
        static_cursor.execute("""
            SELECT COUNT(DISTINCT E.tmdb_id)
            FROM episodes AS E
            JOIN dynamic_db.watched_episodes AS W ON E.tmdb_id = W.tmdb_id
            WHERE E.show_id = ?;""", (show_tmdb_id,))
        total_watched_episodes = static_cursor.fetchone()[0]
        static_cursor.execute("""
            SELECT COUNT(*) FROM episodes
            WHERE show_id = ? AND first_aired > strftime('%Y-%m-%d %H:%M:%S', 'now');
        """, (show_tmdb_id,))
        total_unaired_episodes = static_cursor.fetchone()[0]
        return total_seasons, total_episodes, total_watched_episodes, total_unaired_episodes

    with db_connect(lists_db_path) as lists_conn:
        lists_cursor = lists_conn.cursor()
        if list_id:
            lists_cursor.execute("""
                SELECT tmdb_id
                FROM list_items
                WHERE list_id = ? AND media_type = 'show'
                ORDER BY id ASC
            """, (list_id,))
        else:
            lists_cursor.execute("""
                SELECT li.tmdb_id
                FROM list_items li
                JOIN lists l ON li.list_id = l.list_id 
                WHERE (l.slug = ? OR LOWER(REPLACE(REPLACE(l.name, ' ', '-'), '_', '-')) = LOWER(?)) 
                  AND li.media_type = 'show' 
                  AND (LOWER(l.user) = LOWER(?) OR l.user IN ('tmdb', 'external_index') OR l.list_id LIKE 'tmdb:index:%' OR l.list_id LIKE 'local:%' OR l.source = 'local')
                ORDER BY li.id ASC
            """, (list_name, list_name, user or '',))
        show_ids = [row[0] for row in lists_cursor.fetchall() if row[0] and str(row[0]).lower() not in ('none', 'null', '')]

    if not show_ids:
        return []

    placeholders = ",".join(["?"] * len(show_ids))
    with db_connect(tvshows_dynamic_db_path) as dynamic_conn, \
         db_connect(tvshows_static_db_path) as static_conn:
        static_conn.execute(f"ATTACH DATABASE ? AS dynamic_db", (tvshows_dynamic_db_path,))
        static_cursor = static_conn.cursor()
        static_cursor.execute(f"""
            SELECT show_trakt_id, show_tmdb_id, imdb_id, title, year, slug, last_updated, first_aired, 
            poster_path, fanart_path, thumbnail_path, landscape_path, clearlogo_path,
            original_title, trailer, overview, tagline, status, certification, network, country, rating, votes,
            COALESCE(dropped, 0)
            FROM shows
            WHERE show_tmdb_id IN ({placeholders})
        """, show_ids)
        rows = static_cursor.fetchall()

        tmdb_ids = [show[1] for show in rows if show[1]]
        genres_dict = {}
        if tmdb_ids:
            tmdb_placeholders = ",".join(["?"] * len(tmdb_ids))
            static_cursor.execute(f"""
                SELECT tg.tmdb_id, g.name 
                FROM genres g
                JOIN tvshows_genres tg ON g.name = tg.genre
                WHERE tg.tmdb_id IN ({tmdb_placeholders})
            """, tmdb_ids)
            for tmdb_id, genre in static_cursor.fetchall():
                if tmdb_id not in genres_dict:
                    genres_dict[tmdb_id] = []
                genres_dict[tmdb_id].append(genre)

        shows = []
        from resources.lib.formatting_utils import format_image_url
        for show in rows:
            total_seasons, total_episodes, total_watched_episodes, total_unaired_episodes = get_total_seasons_and_episodes(show[1], static_conn, dynamic_conn)
            shows.append({
                "trakt_id": show[0], "tmdb_id": show[1], "imdb_id": show[2], "title": show[3], "year": show[4],
                "slug": show[5], "last_updated": show[6], "premiered": show[7],
                "poster_path": format_image_url(show[8], "w780"),
                "fanart_path": format_image_url(show[9], "w1280"),
                "thumbnail_path": format_image_url(show[10], "w780"),
                "landscape_path": format_image_url(show[11], "w1280"),
                "clearlogo_path": format_image_url(show[12], "w500"),
                "total_seasons": total_seasons, "total_episodes": total_episodes,
                "total_watched_episodes": total_watched_episodes, "total_unaired_episodes": total_unaired_episodes,
                "original_title": show[13], "trailer": show[14], "overview": show[15], "tagline": show[16],
                "genres": genres_dict.get(show[1], []), "status": show[17], "certification": show[18],
                "network": show[19], "country": show[20], "rating": show[21], "votes": show[22],
                "dropped": int(bool(show[23])), "media_type": "show"
            })
        if preserve_order:
            id_to_index = {int(show_id): idx for idx, show_id in enumerate(show_ids)}
            shows.sort(key=lambda x: id_to_index.get(x["tmdb_id"], 999))
    return shows

async def handle_list_request(list_name, item_type, user, movies_dynamic_db_path, movies_static_db_path, tvshows_dynamic_db_path, tvshows_static_db_path, lists_db_path, trakt_handler=None, tmdb_handler=None, ext_indexes_db_path=None, config_db_path=None, requested_list_id=None, requested_source=None):
    if not list_name and not requested_list_id:
        return 400, "Missing list name", "text/plain"
    if not item_type:
        return 400, "Missing item type", "text/plain"

    try:
        # Step 1: Check list metadata to see if it's in the library
        add_to_library = 0
        source = requested_source or 'trakt' # Default
        slug = list_name
        list_user = user
        list_id = requested_list_id
        resolved_db_list_id = None
        
        with db_connect(lists_db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            row = None

            # Priority 0: Exact list_id match when explicitly supplied
            if requested_list_id:
                cursor.execute(
                    "SELECT list_id, source, user, slug, add_to_library FROM lists WHERE list_id = ?",
                    (requested_list_id,)
                )
                row = cursor.fetchone()

            # Priority 1: Exact slug + requested source + user/external index match
            if not row and requested_source:
                cursor.execute(
                    "SELECT list_id, source, user, slug, add_to_library FROM lists WHERE (slug = ? OR LOWER(REPLACE(REPLACE(name, ' ', '-'), '_', '-')) = LOWER(?)) AND LOWER(source) = LOWER(?) AND (LOWER(user) = LOWER(?) OR list_id LIKE 'tmdb:index:%' OR list_id LIKE 'local:%' OR source = 'local')",
                    (list_name, list_name, requested_source, user or '')
                )
                row = cursor.fetchone()

            # Priority 2: Exact slug and user/external index match
            if not row:
                cursor.execute(
                    "SELECT list_id, source, user, slug, add_to_library FROM lists WHERE (slug = ? OR LOWER(REPLACE(REPLACE(name, ' ', '-'), '_', '-')) = LOWER(?)) AND (LOWER(user) = LOWER(?) OR list_id LIKE 'tmdb:index:%' OR list_id LIKE 'local:%' OR source = 'local')",
                    (list_name, list_name, user or '')
                )
                row = cursor.fetchone()
            
            # Priority 3: Fallback to case-insensitive name match
            if not row:
                 cursor.execute("SELECT list_id, source, user, slug, add_to_library FROM lists WHERE name = ? COLLATE NOCASE AND (LOWER(user) = LOWER(?) OR list_id LIKE 'tmdb:index:%' OR list_id LIKE 'local:%' OR source = 'local')", (list_name, user or ''))
                 row = cursor.fetchone()

            if row:
                list_id = row['list_id']
                resolved_db_list_id = list_id
                add_to_library = 1 if str(row['add_to_library']).lower() in ('1', 'true') else 0
                source = row['source']
                slug = row['slug']
                list_user = row['user']
                if (list_id and list_id.startswith('tmdb:index:')) or (user and user.lower().replace(' ', '_') == 'external_index'):
                    list_user = 'external_index'
                    source = 'tmdb'
            else:
                # If not found locally, we assume it's external.
                # Construct a temporary fallback ID if needed for logging, but we mainly need source/add_to_library
                list_id = requested_list_id or f"{user}:{list_name}" # Legacy fallback for logging
                log(f"[Orac] List '{list_name}' not found in DB. Treating as external.", level=LOGDEBUG)

                is_ext_index = False
                if user and user.lower().replace(' ', '_') == 'external_index':
                    is_ext_index = True

                if ext_indexes_db_path:
                    try:
                        with db_connect(ext_indexes_db_path) as ext_conn:
                            ext_conn.row_factory = sqlite3.Row
                            ext_cursor = ext_conn.cursor()
                            ext_cursor.execute(
                                "SELECT id, add_to_library FROM external_indexes WHERE id = ? OR LOWER(id) = LOWER(?) OR LOWER(REPLACE(REPLACE(id, ' ', '-'), '_', '-')) = LOWER(?)",
                                (list_name, list_name, (list_name or '').replace('-', ' '))
                            )
                            ext_row = ext_cursor.fetchone()
                            if ext_row:
                                is_ext_index = True
                                if ext_row['add_to_library']:
                                    add_to_library = 1
                    except Exception as e:
                        log(f"[Orac] Error checking external_indexes DB: {e}", level=LOGERROR)

                if is_ext_index:
                    source = 'tmdb'
                    list_user = 'external_index'
                    log(f"[Orac] List '{list_name}' recognized as External Index (add_to_library={add_to_library}).", level=LOGDEBUG)
                else:
                    # Check if this is a known TMDB generic list even if not in DB (e.g. fresh install)
                    from resources.lib.tmdb_lists import TMDB_GENERIC_LISTS
                    _tmdb_slugs = {l['slug'] for l in TMDB_GENERIC_LISTS}
                    if list_name in _tmdb_slugs:
                        source = 'tmdb'
                        log(f"[Orac] List '{list_name}' recognised as TMDB generic list.", level=LOGDEBUG)
                    else:
                        from resources.lib.simkl_lists import SIMKL_GENERIC_LISTS
                        _simkl_slugs = {l['slug'] for l in SIMKL_GENERIC_LISTS}
                        if list_name in _simkl_slugs:
                            source = 'simkl'
                            list_user = 'simkl'
                            log(f"[Orac] List '{list_name}' recognised as Simkl generic list.", level=LOGDEBUG)
                        else:
                            from resources.lib.punchplay_lists import PUNCHPLAY_GENERIC_LISTS
                            _punchplay_slugs = {l['slug'] for l in PUNCHPLAY_GENERIC_LISTS}
                            if list_name in _punchplay_slugs:
                                source = 'punchplay'
                                list_user = 'punchplay'
                                log(f"[Orac] List '{list_name}' recognised as PunchPlay generic list.", level=LOGDEBUG)

        # Step 2: If add_to_library is 1, or source is web, fetch from local DB
        # (Web-sourced lists always have items synced locally, so we serve from DB regardless of add_to_library)
        if add_to_library == 1 or source == 'web':
            results = []
            if source == 'web':
                 log(f"[Orac] List {list_name} is web-sourced. Serving from local database.", level=LOGDEBUG)
            
            # If list source is in ('web', 'mdblist', 'simkl', 'punchplay', 'tmdb') or external_index, we want to preserve insertion/rank order
            preserve = source in ('web', 'mdblist', 'simkl', 'punchplay', 'tmdb') or list_user == 'external_index' or (list_id and str(list_id).startswith('tmdb:index:'))

            
            if item_type in ["movie", "all"]:
                results.extend(_get_list_movies(list_name, user, movies_static_db_path, movies_dynamic_db_path, lists_db_path, preserve_order=preserve, list_id=resolved_db_list_id))
            if item_type in ["tvshow", "all"]:
                results.extend(_get_list_shows(list_name, user, tvshows_static_db_path, tvshows_dynamic_db_path, lists_db_path, preserve_order=preserve, list_id=resolved_db_list_id))
            
            if not results and item_type not in ["movie", "tvshow", "all"]:
                return 400, f"Unsupported item type: {item_type}", "text/plain"

            if not preserve:
                # Sort combined results by date
                def get_date(item):
                    return str(item.get("released") or item.get("premiered") or 0)
                results.sort(key=get_date, reverse=True)
                
            return 200, json.dumps(results), "application/json"

        # Step 3: If add_to_library is 0, fetch externally
        log(f"[Orac] List {list_name} not in library (add_to_library=0). Fetching from {source}...", level=LOGINFO)
        
        if source == 'trakt':
            results = await _fetch_trakt_list_external(trakt_handler, tmdb_handler, list_user, slug, item_type, movies_static_db_path, tvshows_static_db_path)
        elif source == 'tmdb':
            # Distinguish between External Index (Saved Query) and Static List
            if list_user and list_user.lower().replace(' ', '_') == 'external_index':
               results = await _fetch_tmdb_discover_external(tmdb_handler, slug, item_type, ext_indexes_db_path)
            else:
               results = await _fetch_tmdb_list_external(tmdb_handler, slug, item_type)
        elif source == 'simkl':
            results = await _fetch_simkl_list_external(
                slug,
                item_type,
                tmdb_handler,
                movies_static_db_path,
                tvshows_static_db_path,
                lists_db_path=lists_db_path,
                trakt_handler=trakt_handler,
                list_id=list_id,
                config_db_path=config_db_path,
            )
        elif source == 'punchplay':
            results = await _fetch_punchplay_list_external(slug, item_type, tmdb_handler, movies_static_db_path, tvshows_static_db_path)
        elif source == 'mdblist':
            results = await _fetch_mdblist_list_external(
                list_id,
                item_type,
                tmdb_handler,
                movies_static_db_path,
                tvshows_static_db_path,
                config_db_path=config_db_path or getattr(trakt_handler, "config_db_path", None),
            )
        else:
            log(f"[Orac] Unknown source '{source}' for list {list_name}", level=LOGWARNING)
            results = []

        # Enrich external results with watched/in-progress status from the local database
        results = _enrich_external_results_watched_status(results, user, movies_dynamic_db_path, tvshows_dynamic_db_path, tvshows_static_db_path)

        return 200, json.dumps(results), "application/json"

    except Exception as e:
        log(f"[Orac] Error in handle_list_request: {e}", level=LOGERROR)
        import traceback
        log(traceback.format_exc(), LOGERROR)
        return 500, "Error getting list", "text/plain"

async def _fetch_all_trakt_items(trakt_handler, base_path, page_size=250):
    """Fetches all items from a Trakt list handling pagination headers."""
    all_items = []
    page = 1
    max_pages = 50
    
    while page <= max_pages:
        sep = "&" if "?" in base_path else "?"
        path = f"{base_path}{sep}limit={page_size}&page={page}"
        log(f"[Orac] Fetching Trakt page {page} from path: {path}", level=LOGINFO)
        resp = await trakt_handler.get(path)
        
        if not resp:
            log(f"[Orac] No response from Trakt handler for page {page}", level=LOGERROR)
            break
        if resp.status_code != 200:
            log(f"[Orac] Failed to fetch Trakt page {page}: status {resp.status_code}", level=LOGWARNING)
            break
            
        page_items = resp.json()
        if not page_items:
            break
            
        all_items.extend(page_items)
        
        try:
            total_pages = int(resp.headers.get("X-Pagination-Page-Count", 1))
        except:
            total_pages = 1
            
        if page >= total_pages:
            break
        page += 1
        
    return all_items

async def _fetch_trakt_list_external(trakt_handler, tmdb_handler, user, slug, item_type, movies_static_db_path, tvshows_static_db_path):
    """Fetches list items directly from Trakt API."""
    if not trakt_handler:
        log("[Orac] Trakt handler not available for external fetch", level=LOGERROR)
        return []

    try:
        from resources.lib.trakt_lists import is_generic_list, get_list_config
        
        is_generic = False
        if slug == "watchlist":
            base_path = "/users/me/watchlist?extended=full"
        elif slug == "favorites":
            base_path = "/users/me/favorites?extended=full"
        elif slug == "collection-movies":
            base_path = "/users/me/collection/movies?extended=full"
        elif slug == "collection-tvshows":
            base_path = "/users/me/collection/shows?extended=full"
        elif is_generic_list(slug):
            is_generic = True
            config = get_list_config(slug)
            base_path = config["endpoint"]
        else:
            # Custom lists
            if not user or user == 'None':
                log(f"[Orac] Custom list '{slug}' requested without a valid user. Attempting to use 'me' as fallback.", level=LOGWARNING)
                user = "me"
            base_path = f"/users/{user}/lists/{slug}/items?extended=full"

        if is_generic:
            log(f"[Orac] Fetching Trakt items from external path: {base_path}", level=LOGINFO)
            resp = await trakt_handler.get(base_path, authenticated=config.get("requires_auth", False))
            if not resp or resp.status_code != 200:
                log(f"[Orac] Failed to fetch Trakt generic list {slug} from path {base_path}", level=LOGWARNING)
                return []
            data = resp.json()
        else:
            data = await _fetch_all_trakt_items(trakt_handler, base_path)
        items = []
        
        for item in data:
            media_type = item.get("type")
            if not media_type:
                if "movie" in item: media_type = "movie"
                elif "show" in item: media_type = "show"
                elif is_generic_list(slug):
                    media_type = get_list_config(slug).get("media_type")
                elif slug.startswith("collection-"):
                    media_type = "movie" if "movie" in slug else "show"
            
            if media_type == "movie" and item_type in ["movie", "all"]:
                movie = item.get("movie") or item
                items.append({
                    "trakt_id": movie.get("ids", {}).get("trakt"),
                    "tmdb_id": movie.get("ids", {}).get("tmdb"),
                    "imdb_id": movie.get("ids", {}).get("imdb"),
                    "title": movie.get("title"),
                    "year": movie.get("year"),
                    "released": movie.get("released"),
                    "overview": movie.get("overview"),
                    "media_type": "movie"
                })
            elif (media_type == "show" or media_type == "tvshow") and item_type in ["tvshow", "all"]:
                show = item.get("show") or item
                items.append({
                    "trakt_id": show.get("ids", {}).get("trakt"),
                    "tmdb_id": show.get("ids", {}).get("tmdb"),
                    "imdb_id": show.get("ids", {}).get("imdb"),
                    "title": show.get("title"),
                    "year": show.get("year"),
                    "premiered": show.get("first_aired"),
                    "overview": show.get("overview"),
                    "media_type": "show"
                })

        # Enrich items with images and extra metadata
        enriched_items = await _enrich_items_with_metadata(items, tmdb_handler, movies_static_db_path, tvshows_static_db_path)
        # Final formatting pass
        return [format_movie(item, tmdb_handler) if item.get('media_type') == 'movie' else format_tvshow(item, tmdb_handler) for item in enriched_items]

    except Exception as e:
        log(f"[Orac] Error fetching Trakt list {slug} externally: {e}", level=LOGERROR)
        import traceback
        log(traceback.format_exc(), LOGERROR)
        return []

async def _enrich_items_with_metadata(items, tmdb_handler, movies_static_db_path, tvshows_static_db_path):
    """Enriches list items with images and metadata from local DB and TMDb."""
    if not items:
        return []

    try:
        # 1. Gather local metadata first
        with db_connect(movies_static_db_path) as m_conn, db_connect(tvshows_static_db_path) as s_conn:
            m_conn.row_factory = sqlite3.Row
            s_conn.row_factory = sqlite3.Row
            m_cursor = m_conn.cursor()
            s_cursor = s_conn.cursor()

            for item in items:
                trakt_id = item.get("trakt_id")
                tmdb_id = item.get("tmdb_id")
                
                if item["media_type"] == "movie":
                    m_cursor.execute("SELECT overview, poster_path, fanart_path, thumbnail_path, landscape_path, tagline, runtime, rating, studio FROM movies WHERE trakt_id = ? OR tmdb_id = ?", (trakt_id, tmdb_id))
                    row = m_cursor.fetchone()
                    if row:
                        for k, v in dict(row).items():
                            if v is not None and (v != "" or not item.get(k)):
                                item[k] = v
                else:
                    s_cursor.execute("SELECT overview, poster_path, fanart_path, thumbnail_path, landscape_path, status, rating, network FROM shows WHERE show_trakt_id = ? OR show_tmdb_id = ?", (trakt_id, tmdb_id))
                    row = s_cursor.fetchone()
                    if row:
                        for k, v in dict(row).items():
                            if v is not None and (v != "" or not item.get(k)):
                                item[k] = v

        # 2. Identify items missing images and fetch from TMDb concurrently (bounded)
        missing_image_items = [item for item in items if not item.get("poster_path")]
        log(f"[Orac] Enrichment: {len(items)} items total, {len(missing_image_items)} missing images.", level=LOGINFO)
        
        if missing_image_items and tmdb_handler:
            log(f"[Orac] Fetching missing images for {len(missing_image_items)} items from TMDb...", level=LOGINFO)
            
            sem = asyncio.Semaphore(10)

            async def _bounded_fetch(item_obj, tid, mtype):
                async with sem:
                    await _fetch_single_tmdb_poster(
                        tmdb_handler, tid, mtype, item_obj, movies_static_db_path, tvshows_static_db_path
                    )

            tasks = []
            for item in missing_image_items:
                tmdb_id = item.get("tmdb_id")
                if tmdb_id:
                    media_type = 'movie' if item['media_type'] == 'movie' else 'tv'
                    tasks.append(_bounded_fetch(item, tmdb_id, media_type))
            
            if tasks:
                await asyncio.gather(*tasks)

        return items
    except Exception as e:
        log(f"[Orac] Error enriching metadata: {e}", level=LOGERROR)
        return items

async def _fetch_single_tmdb_poster(tmdb_handler, tmdb_id, media_type, item, movies_static_db_path, tvshows_static_db_path):
    """Helper to fetch a single poster path from TMDb asynchronously and cache in local DB."""
    try:
        # Wrap the blocking TMDbAPI calls in a thread
        def _get_tmdb_data():
            path = f"/{media_type}/{tmdb_id}"
            return tmdb_handler._get(path)
        
        data = await asyncio.to_thread(_get_tmdb_data)
        if data:
            poster_path = tmdb_handler._build_url(data.get("poster_path"), 'w780')
            fanart_path = tmdb_handler._build_url(data.get("backdrop_path"), 'w1280')
            overview = data.get("overview")
            item["poster_path"] = poster_path
            item["fanart_path"] = fanart_path
            item["thumbnail_path"] = item.get("thumbnail_path") or poster_path
            item["landscape_path"] = item.get("landscape_path") or fanart_path
            item["overview"] = item.get("overview") or overview
            
            if media_type == 'movie':
                tagline = data.get("tagline")
                runtime = data.get("runtime")
                rating = data.get("vote_average")
                item["tagline"] = tagline
                item["runtime"] = runtime
                item["rating"] = rating
                
                # Cache in DB asynchronously
                def _write_to_db():
                    with db_connect(movies_static_db_path) as conn:
                        cursor = conn.cursor()
                        try:
                            cursor.execute("""
                                INSERT INTO movies (tmdb_id, trakt_id, title, year, overview, poster_path, fanart_path, tagline, runtime, rating)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (
                                tmdb_id, item.get("trakt_id"), item.get("title"), item.get("year"), overview,
                                poster_path, fanart_path, tagline, runtime, rating
                            ))
                        except sqlite3.IntegrityError:
                            cursor.execute("""
                                UPDATE movies SET 
                                    overview = COALESCE(overview, ?),
                                    poster_path = COALESCE(poster_path, ?), 
                                    fanart_path = COALESCE(fanart_path, ?),
                                    tagline = COALESCE(tagline, ?),
                                    runtime = COALESCE(runtime, ?),
                                    rating = COALESCE(rating, ?)
                                WHERE tmdb_id = ?
                            """, (overview, poster_path, fanart_path, tagline, runtime, rating, tmdb_id))
                        conn.commit()
                await asyncio.to_thread(_write_to_db)
            else:
                status = data.get("status")
                rating = data.get("vote_average")
                item["status"] = status
                item["rating"] = rating
                
                # Cache in DB asynchronously
                def _write_to_db():
                    with db_connect(tvshows_static_db_path) as conn:
                        cursor = conn.cursor()
                        try:
                            cursor.execute("""
                                INSERT INTO shows (show_tmdb_id, show_trakt_id, title, year, overview, poster_path, fanart_path, status, rating)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (
                                tmdb_id, item.get("trakt_id"), item.get("title"), item.get("year"), overview,
                                poster_path, fanart_path, status, rating
                            ))
                        except sqlite3.IntegrityError:
                            cursor.execute("""
                                UPDATE shows SET 
                                    overview = COALESCE(overview, ?),
                                    poster_path = COALESCE(poster_path, ?), 
                                    fanart_path = COALESCE(fanart_path, ?),
                                    status = COALESCE(status, ?),
                                    rating = COALESCE(rating, ?)
                                WHERE show_tmdb_id = ?
                            """, (overview, poster_path, fanart_path, status, rating, tmdb_id))
                        conn.commit()
                await asyncio.to_thread(_write_to_db)
    except Exception as e:
        log(f"[Orac] Error fetching TMDb data for {media_type} {tmdb_id}: {e}", level=LOGWARNING)

async def _fetch_tmdb_discover_external(tmdb_handler, slug, item_type, ext_indexes_db_path):
    """Fetches items using TMDb Discover API based on stored parameters."""
    if not tmdb_handler or not ext_indexes_db_path:
        log("[Orac] TMDb handler or indexes DB path not available", level=LOGERROR)
        return []

    try:
        from resources.lib.db_utils import get_discover_params_and_type_from_db
        from resources.lib.date_utils import parse_date_param
        
        with db_connect(ext_indexes_db_path) as conn:
            cursor = conn.cursor()
            params, db_media_type = get_discover_params_and_type_from_db(cursor, slug, item_type)
            
            if not params:
                log(f"[Orac] No discover parameters found for {slug}", level=LOGWARNING)
                return []

        effective_media_type = db_media_type or item_type
        tmdb_media_type = 'tv' if effective_media_type in ['show', 'tvshow', 'tv'] else 'movie'

        processed_params = {}
        for k, v in params.items():
            if ('.gte' in k or '.lte' in k) and isinstance(v, str):
                parsed = parse_date_param(v)
                processed_params[k] = parsed if parsed is not None else v
            else:
                processed_params[k] = v

        data = tmdb_handler.discover_media(tmdb_media_type, processed_params)
        
        if not data or 'results' not in data:
            return []

        results = data['results']
        formatted_results = []
        
        for item in results:
            if tmdb_media_type == 'movie' and item_type in ['movie', 'all']:
                formatted_results.append(format_movie(item, tmdb_handler))
            elif tmdb_media_type != 'movie' and item_type in ['tvshow', 'all']:
                formatted_results.append(format_tvshow(item, tmdb_handler))

        return formatted_results

    except Exception as e:
        log(f"[Orac] Error fetching TMDb discover list {slug} externally: {e}", level=LOGERROR)
        return []

async def _fetch_tmdb_list_external(tmdb_handler, slug, item_type):
    """Fetches items from a static TMDb list."""
    if not tmdb_handler:
        log("[Orac] TMDb handler not available", level=LOGERROR)
        return []

    try:
        # 1. Fetch the list details from TMDb
        # Support both integer IDs (legacy v3 lists) and string IDs (v4 lists) though v3 is most common.
        # tmdb_handler._get handles building the full URL.
        # Check if it's a generic list
        generic_list = next((l for l in TMDB_GENERIC_LISTS if l['slug'] == slug), None)
        data = None  # Ensure data is always defined

        if generic_list:
            method_name = generic_list['api_method']
            if hasattr(tmdb_handler, method_name):
                # Fetch multiple pages to get more results (TMDB returns 20 per page)
                all_results = []
                max_pages = 5
                for page_num in range(1, max_pages + 1):
                    raw_data = await asyncio.to_thread(getattr(tmdb_handler, method_name), page_num)
                    if raw_data and 'results' in raw_data:
                        all_results.extend(raw_data['results'])
                        total_pages = raw_data.get('total_pages', 1)
                        if page_num >= total_pages:
                            break
                    else:
                        break
                data = {'items': all_results}
            else:
                log(f"[Orac] TMDB Handler missing method {method_name} for generic list {slug}", level=LOGERROR)
        
        else:
            # Standard List
            # Support both integer IDs (legacy v3 lists) and string IDs (v4 lists) though v3 is most common.
            # tmdb_handler._get handles building the full URL.
            data = await asyncio.to_thread(tmdb_handler._get, f"/list/{slug}")
        
        if not data or 'items' not in data:
            log(f"[Orac] Failed to fetch valid data for TMDb list {slug}", level=LOGWARNING)
            return []

        results = data['items']
        formatted_results = []

        default_media_type = 'movie'
        if generic_list:
            default_media_type = 'movie' if generic_list['type'] == 'movie' else 'tv'

        for item in results:
            media_type = item.get('media_type') or default_media_type
             # TMDb lists can contain both movies and TV shows
            
            if media_type == 'movie' and item_type in ['movie', 'all']:
                formatted_results.append(format_movie(item, tmdb_handler))
            elif media_type in ['tv', 'show', 'tvshow'] and item_type in ['tvshow', 'all']:
                formatted_results.append(format_tvshow(item, tmdb_handler))

        return formatted_results

    except Exception as e:
        log(f"[Orac] Error fetching TMDb list {slug} externally: {e}", level=LOGERROR)
        return []


def _build_external_simkl_items(raw_items, item_type):
    """Formats normalized Simkl items (watchlist/custom list) for external list rendering."""
    formatted_items = []
    for item in raw_items:
        m_type = item.get("type")
        inner = item.get(m_type, {})
        ids = inner.get("ids", {})
        tmdb_id = ids.get("tmdb")
        if not tmdb_id:
            continue
        if m_type == "movie" and item_type in ["movie", "all"]:
            formatted_items.append({
                "tmdb_id": int(tmdb_id),
                "imdb_id": ids.get("imdb"),
                "title": inner.get("title"),
                "year": inner.get("year"),
                "released": None,
                "overview": None,
                "poster_path": None,
                "media_type": "movie"
            })
        elif m_type == "show" and item_type in ["tvshow", "all"]:
            formatted_items.append({
                "tmdb_id": int(tmdb_id),
                "imdb_id": ids.get("imdb"),
                "title": inner.get("title"),
                "year": inner.get("year"),
                "premiered": None,
                "overview": None,
                "poster_path": None,
                "media_type": "show"
            })
    return formatted_items


async def _fetch_simkl_list_external(slug, item_type, tmdb_handler, movies_static_db_path, tvshows_static_db_path, lists_db_path=None, trakt_handler=None, list_id=None, config_db_path=None):
    """Fetches a Simkl list (generic trending/popular, watchlist, or user custom list) on the fly."""
    try:
        from resources.lib.simkl_lists import get_simkl_generic_list
        from resources.lib.simkl_api import get_effective_simkl_client_id, SIMKL_APP_NAME, fetch_simkl_custom_list_items
        from resources.lib.version import __version__
        import requests

        effective_config_db_path = config_db_path or getattr(trakt_handler, "config_db_path", None)
        list_def = get_simkl_generic_list(slug)
        if not list_def:
            if (list_id == "simkl:watchlist" or slug == "simkl-watchlist") and effective_config_db_path:
                from resources.lib.simkl_list_sync import fetch_simkl_plantowatch
                res = await asyncio.to_thread(fetch_simkl_plantowatch, effective_config_db_path)
                if res and "items" in res:
                    formatted_items = _build_external_simkl_items(res["items"], item_type)
                    enriched = await _enrich_items_with_metadata(formatted_items, tmdb_handler, movies_static_db_path, tvshows_static_db_path)
                    return [format_movie(item, tmdb_handler) if item.get('media_type') == 'movie' else format_tvshow(item, tmdb_handler) for item in enriched]
                return []

            # Check if this is a Simkl custom list
            simkl_list_id = None
            if list_id and str(list_id).startswith("simkl:custom:"):
                simkl_list_id = str(list_id).replace("simkl:custom:", "", 1)
            elif lists_db_path:
                with db_connect(lists_db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        "SELECT list_id, name, slug FROM lists WHERE source = 'simkl' AND (slug = ? OR list_id = ? OR LOWER(REPLACE(REPLACE(name, ' ', '-'), '_', '-')) = LOWER(?))",
                        (slug, slug, slug)
                    )
                    row = cursor.fetchone()
                    if row and str(row[0]).startswith("simkl:custom:"):
                        simkl_list_id = str(row[0]).replace("simkl:custom:", "", 1)

            if simkl_list_id and effective_config_db_path:
                res = await asyncio.to_thread(fetch_simkl_custom_list_items, effective_config_db_path, simkl_list_id, 500, tmdb_handler)
                if res and not res.get("error") and "items" in res:
                    formatted_items = _build_external_simkl_items(res["items"], item_type)
                    enriched = await _enrich_items_with_metadata(formatted_items, tmdb_handler, movies_static_db_path, tvshows_static_db_path)
                    return [format_movie(item, tmdb_handler) if item.get('media_type') == 'movie' else format_tvshow(item, tmdb_handler) for item in enriched]

            log(f"[Orac] Unknown Simkl list slug/id: {slug} ({list_id})", level=LOGWARNING)
            return []

        client_id = get_effective_simkl_client_id()
        url = f"https://data.simkl.in/{list_def['endpoint']}?client_id={client_id}&app-name={SIMKL_APP_NAME}&app-version={__version__}"
        headers = {"User-Agent": f"{SIMKL_APP_NAME}/{__version__}"}

        def _do_fetch():
            return requests.get(url, headers=headers, timeout=15)

        resp = await asyncio.to_thread(_do_fetch)
        if resp.status_code != 200:
            log(f"[Orac] Failed to fetch Simkl list {slug} from CDN: {resp.status_code}", level=LOGWARNING)
            return []

        raw_items = resp.json()
        if not isinstance(raw_items, list):
            return []

        formatted_items = []
        for raw in raw_items:
            ids = raw.get("ids", {})
            tmdb_id = ids.get("tmdb")
            if not tmdb_id:
                continue

            import re
            imdb_id = ids.get("imdb")
            media_type = list_def["type"]
            release_date = raw.get("release_date")
            year_match = re.search(r'\b(19\d\d|20\d\d)\b', str(release_date or ''))
            year = int(year_match.group(1)) if year_match else None

            if media_type == "movie" and item_type in ["movie", "all"]:
                formatted_items.append({
                    "tmdb_id": int(tmdb_id),
                    "imdb_id": imdb_id,
                    "title": raw.get("title"),
                    "year": year,
                    "released": release_date,
                    "overview": raw.get("overview"),
                    "poster_path": None,
                    "media_type": "movie"
                })
            elif media_type == "show" and item_type in ["tvshow", "all"]:
                formatted_items.append({
                    "tmdb_id": int(tmdb_id),
                    "imdb_id": imdb_id,
                    "title": raw.get("title"),
                    "year": year,
                    "premiered": release_date,
                    "overview": raw.get("overview"),
                    "poster_path": None,
                    "media_type": "show"
                })

        enriched = await _enrich_items_with_metadata(formatted_items, tmdb_handler, movies_static_db_path, tvshows_static_db_path)
        return [format_movie(item, tmdb_handler) if item.get('media_type') == 'movie' else format_tvshow(item, tmdb_handler) for item in enriched]

    except Exception as e:
        log(f"[Orac] Error fetching Simkl list {slug} externally: {e}", level=LOGERROR)
        return []


async def _fetch_punchplay_list_external(slug, item_type, tmdb_handler, movies_static_db_path, tvshows_static_db_path):
    """Fetches a PunchPlay generic list (trending movies/shows/anime) on the fly from the public catalog API."""
    try:
        from resources.lib.punchplay_lists import get_punchplay_generic_list
        from resources.lib.punchplay_api import PUNCHPLAY_TRENDING_URL
        import requests as _requests
        import re

        list_def = get_punchplay_generic_list(slug)
        if not list_def:
            log(f"[Orac] Unknown PunchPlay generic list slug: {slug}", level=LOGWARNING)
            return []

        api_type = list_def["api_type"]   # 'movie', 'show', or 'anime'
        media_type = list_def["type"]      # 'movie' or 'show'

        def _do_fetch():
            return _requests.get(
                PUNCHPLAY_TRENDING_URL,
                params={"type": api_type},
                headers={"Accept": "application/json"},
                timeout=15
            )

        resp = await asyncio.to_thread(_do_fetch)
        if resp.status_code != 200:
            log(f"[Orac] Failed to fetch PunchPlay list {slug}: {resp.status_code}", level=LOGWARNING)
            return []

        data = resp.json()
        raw_items = data.get("items", [])
        if not isinstance(raw_items, list):
            return []

        formatted_items = []
        for raw in raw_items:
            tmdb_id = raw.get("tmdbId")
            if not tmdb_id:
                continue

            item_kind = raw.get("type", media_type)  # 'movie' or 'show' (anime returns 'show')
            year = raw.get("year")
            overview = raw.get("overview", "")
            poster_url = raw.get("posterUrl")

            if item_kind == "movie" and item_type in ["movie", "all"]:
                formatted_items.append({
                    "tmdb_id": int(tmdb_id),
                    "title": raw.get("name"),
                    "year": year,
                    "released": str(year) if year else None,
                    "overview": overview,
                    "poster_path": poster_url,
                    "media_type": "movie"
                })
            elif item_kind == "show" and item_type in ["tvshow", "all"]:
                formatted_items.append({
                    "tmdb_id": int(tmdb_id),
                    "title": raw.get("name"),
                    "year": year,
                    "premiered": str(year) if year else None,
                    "overview": overview,
                    "poster_path": poster_url,
                    "media_type": "show"
                })

        enriched = await _enrich_items_with_metadata(formatted_items, tmdb_handler, movies_static_db_path, tvshows_static_db_path)
        return [format_movie(item, tmdb_handler) if item.get('media_type') == 'movie' else format_tvshow(item, tmdb_handler) for item in enriched]

    except Exception as e:
        log(f"[Orac] Error fetching PunchPlay list {slug} externally: {e}", level=LOGERROR)
        return []


async def _fetch_mdblist_list_external(list_id, item_type, tmdb_handler, movies_static_db_path, tvshows_static_db_path, config_db_path=None):
    """Fetches an MDBList list (regular, liked, external, or watchlist) on the fly when not in library."""
    try:
        from resources.lib.mdblist_list_sync import (
            get_mdblist_api_key,
            fetch_mdblist_watchlist_items,
            fetch_mdblist_list_items,
            _normalise_mdblist_items,
        )

        api_key = get_mdblist_api_key(config_db_path)
        if not api_key:
            log(f"[Orac] Missing MDBList API key for external fetch of {list_id}", level=LOGWARNING)
            return []

        list_id_str = str(list_id or "")
        if list_id_str == "mdblist:watchlist":
            raw_items = await asyncio.to_thread(fetch_mdblist_watchlist_items, api_key)
        elif list_id_str.startswith("mdblist:external:"):
            numeric_id = list_id_str.replace("mdblist:external:", "", 1)
            raw_items = await asyncio.to_thread(fetch_mdblist_list_items, numeric_id, api_key, True)
        elif list_id_str.startswith("mdblist:"):
            numeric_id = list_id_str.replace("mdblist:", "", 1)
            raw_items = await asyncio.to_thread(fetch_mdblist_list_items, numeric_id, api_key, False)
        elif list_id_str.isdigit():
            raw_items = await asyncio.to_thread(fetch_mdblist_list_items, list_id_str, api_key, False)
        else:
            log(f"[Orac] Unrecognised MDBList list_id for external fetch: {list_id}", level=LOGWARNING)
            return []

        if not raw_items:
            return []

        normalised = _normalise_mdblist_items(raw_items)
        formatted_items = []
        for item in normalised:
            tmdb_id = item.get("tmdb_id")
            if not tmdb_id and item.get("imdb_id") and tmdb_handler:
                try:
                    res = await asyncio.to_thread(tmdb_handler.find_by_external_id, item["imdb_id"], "imdb_id")
                    if res:
                        tmdb_id = res.get("id")
                except Exception as resolve_err:
                    log(f"[Orac] MDBList external resolve error for {item.get('imdb_id')}: {resolve_err}", level=LOGWARNING)
            if not tmdb_id:
                continue

            media_type = item.get("media_type")
            if media_type == "movie" and item_type in ["movie", "all"]:
                formatted_items.append({
                    "tmdb_id": int(tmdb_id),
                    "imdb_id": item.get("imdb_id"),
                    "title": item.get("title"),
                    "year": item.get("year"),
                    "released": item.get("release_date"),
                    "overview": None,
                    "poster_path": None,
                    "media_type": "movie",
                })
            elif media_type == "show" and item_type in ["tvshow", "all"]:
                formatted_items.append({
                    "tmdb_id": int(tmdb_id),
                    "imdb_id": item.get("imdb_id"),
                    "title": item.get("title"),
                    "year": item.get("year"),
                    "premiered": item.get("release_date"),
                    "overview": None,
                    "poster_path": None,
                    "media_type": "show",
                })

        if not formatted_items:
            return []

        enriched = await _enrich_items_with_metadata(formatted_items, tmdb_handler, movies_static_db_path, tvshows_static_db_path)
        return [
            format_movie(item, tmdb_handler) if item.get("media_type") == "movie" else format_tvshow(item, tmdb_handler)
            for item in enriched
        ]
    except Exception as e:
        log(f"[Orac] Error fetching MDBList list {list_id} externally: {e}", level=LOGERROR)
        return []


def _lookup_static_item_ids(item_type, tmdb_id, movies_static_db_path, tvshows_static_db_path):
    """Returns (trakt_id, imdb_id) from local static DBs, guarding optional imdb_id column."""
    trakt_id = None
    imdb_id = None
    try:
        db_path = movies_static_db_path if item_type == 'movie' else tvshows_static_db_path
        if not db_path:
            return None, None
        id_col = "tmdb_id" if item_type == 'movie' else "show_tmdb_id"
        trakt_col = "trakt_id" if item_type == 'movie' else "show_trakt_id"
        table_name = "movies" if item_type == 'movie' else "shows"
        with db_connect(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(f"PRAGMA table_info({table_name})")
            cols = {r[1] for r in cursor.fetchall()}
            if "imdb_id" in cols:
                cursor.execute(f"SELECT {trakt_col}, imdb_id FROM {table_name} WHERE {id_col} = ?", (tmdb_id,))
                row = cursor.fetchone()
                if row:
                    trakt_id, imdb_id = row[0], row[1]
            else:
                cursor.execute(f"SELECT {trakt_col} FROM {table_name} WHERE {id_col} = ?", (tmdb_id,))
                row = cursor.fetchone()
                if row:
                    trakt_id = row[0]
    except Exception:
        pass
    return trakt_id, imdb_id


def _resolve_list_metadata_for_write(lists_db_path, requested_list_id, requested_source, slug, user):
    """
    Resolves (list_id, provider, resolved_slug, list_media_type, owned_by_user) from lists DB
    using explicit list_id first, then source+slug+user disambiguation.
    """
    provider = requested_source or 'trakt'
    list_id = None
    resolved_slug = slug
    list_media_type = None
    owned_by_user = None

    with db_connect(lists_db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(lists)")
        cols = {r[1] for r in cursor.fetchall()}
        media_col = "media_type" if "media_type" in cols else "NULL AS media_type"
        owned_col = "owned_by_user" if "owned_by_user" in cols else "1 AS owned_by_user"

        row = None
        matched_by_id = False

        if requested_list_id:
            cursor.execute(
                f"SELECT list_id, source, slug, {media_col}, {owned_col} FROM lists WHERE list_id = ?",
                (requested_list_id,)
            )
            row = cursor.fetchone()
            if row:
                matched_by_id = True

        if not row and requested_source and slug:
            cursor.execute(
                f"SELECT list_id, source, slug, {media_col}, {owned_col} FROM lists WHERE slug = ? AND LOWER(source) = LOWER(?) AND LOWER(user) = LOWER(?)",
                (slug, requested_source, user or '')
            )
            row = cursor.fetchone()
            if not row:
                cursor.execute(
                    f"SELECT list_id, source, slug, {media_col}, {owned_col} FROM lists WHERE slug = ? AND LOWER(source) = LOWER(?)",
                    (slug, requested_source)
                )
                row = cursor.fetchone()

        if not row and slug:
            cursor.execute(
                f"SELECT list_id, source, slug, {media_col}, {owned_col} FROM lists WHERE slug = ? AND LOWER(user) = LOWER(?)",
                (slug, user or '')
            )
            row = cursor.fetchone()
            if not row:
                cursor.execute(
                    f"SELECT list_id, source, slug, {media_col}, {owned_col} FROM lists WHERE slug = ? AND LOWER(source) = LOWER(?)",
                    (slug, provider)
                )
                row = cursor.fetchone()

        if row:
            list_id = row[0]
            if matched_by_id or not requested_source:
                provider = row[1] or provider
            if row[2]:
                resolved_slug = row[2]
            list_media_type = row[3]
            owned_by_user = row[4]

    if not list_id:
        list_id = requested_list_id or f"{provider}:personal:{slug}"
        log(f"[Orac] List '{slug}' not found locally for list write. Using fallback ID: {list_id}", level=LOGWARNING)

    return list_id, provider, resolved_slug, list_media_type, owned_by_user


def _validate_simkl_list_write(provider, list_id, list_name, list_owned_by_user, list_media_type, item_type, check_media_type=True):
    """Validates write permissions and single-type compatibility for Simkl custom lists."""
    if provider != 'simkl' or not str(list_id).startswith('simkl:custom:'):
        return None
    if list_owned_by_user is not None and int(list_owned_by_user) == 0:
        return {'status': 'error', 'message': 'This Simkl list is read-only and cannot be modified'}
    if check_media_type:
        norm_list_mt = str(list_media_type or '').lower()
        if norm_list_mt in ('movie', 'movies') and item_type != 'movie':
            return {'status': 'error', 'message': f"List '{list_name}' only accepts movies"}
        if norm_list_mt in ('show', 'tv', 'tvshow', 'shows') and item_type != 'tvshow':
            return {'status': 'error', 'message': f"List '{list_name}' only accepts TV shows"}
    return None


def add_to_list(payload, trakt_handler, tmdb_handler, lists_db_path, movies_static_db_path, tvshows_static_db_path, trakt_update_queue_path, movies_dynamic_db_path=None):
    list_name = payload.get("list_name", [None])[0]
    user = payload.get("user", [None])[0]
    slug = payload.get("slug", [None])[0]
    tmdb_id_str = payload.get("tmdb_id", [None])[0]
    raw_item_type = payload.get("item_type", [None])[0]  # 'movie', 'tvshow', 'tv', or 'show'
    requested_source = payload.get("source", [None])[0]  # explicit source from caller (e.g. 'tmdb', 'trakt', 'simkl')
    requested_list_id = payload.get("list_id", [None])[0]

    if not list_name or not user or not tmdb_id_str or not raw_item_type:
        return {'status': 'error', 'message': 'Missing name, type, or tmdb_id'}

    item_type = 'movie' if str(raw_item_type).lower() == 'movie' else 'tvshow'

    try:
        tmdb_id = int(tmdb_id_str)
    except ValueError:
        return {'status': 'error', 'message': 'Invalid tmdb_id format'}

    # Step 1: Ensure the item exists in the static DB, add it in background if not.
    try:
        trakt_id, imdb_id = _lookup_static_item_ids(item_type, tmdb_id, movies_static_db_path, tvshows_static_db_path)

        if trakt_id is None:
            if item_type == 'movie':
                log(f"Movie with TMDb ID {tmdb_id} not in DB. Fetching from Trakt/TMDb.", LOGINFO)
                movie_data = None
                if trakt_handler:
                    try:
                        response = trakt_handler._get(f"/search/tmdb/{tmdb_id}?type=movie&extended=full")
                        if response and response.status_code == 200 and response.json():
                            movie_data = response.json()[0].get('movie')
                            if movie_data:
                                trakt_id = movie_data.get('ids', {}).get('trakt')
                                imdb_id = imdb_id or movie_data.get('ids', {}).get('imdb')
                    except Exception:
                        pass
                if not trakt_id:
                    trakt_id = -tmdb_id
                if not movie_data:
                    movie_data = {"ids": {"trakt": trakt_id, "tmdb": tmdb_id}, "title": f"Movie {tmdb_id}"}
                if movies_dynamic_db_path and tmdb_handler:
                    import threading
                    from resources.lib.trakt_list_sync import _add_movie_in_thread
                    threading.Thread(
                        target=_add_movie_in_thread,
                        args=(movie_data, movies_static_db_path, movies_dynamic_db_path, tmdb_handler),
                        daemon=True
                    ).start()
            elif item_type == 'tvshow':
                log(f"Show with TMDb ID {tmdb_id} not in DB. Fetching from Trakt/TMDb.", LOGINFO)
                show_data = None
                if trakt_handler:
                    try:
                        response = trakt_handler._get(f"/search/tmdb/{tmdb_id}?type=show&extended=full")
                        if response and response.status_code == 200 and response.json():
                            show_data = response.json()[0].get('show')
                            if show_data:
                                trakt_id = show_data.get('ids', {}).get('trakt')
                                imdb_id = imdb_id or show_data.get('ids', {}).get('imdb')
                    except Exception:
                        pass
                if not trakt_id:
                    trakt_id = -tmdb_id
                if not show_data:
                    show_data = {"ids": {"trakt": trakt_id, "tmdb": tmdb_id}, "title": f"Show {tmdb_id}"}
                if tmdb_handler:
                    import threading
                    from resources.lib.trakt_list_sync import _add_show_in_thread
                    threading.Thread(
                        target=_add_show_in_thread,
                        args=(show_data, tvshows_static_db_path, trakt_update_queue_path, trakt_handler, tmdb_handler),
                        daemon=True
                    ).start()

        # Resolve target list row and validate Simkl custom list constraints
        list_id, provider, resolved_slug, list_media_type, list_owned_by_user = _resolve_list_metadata_for_write(
            lists_db_path, requested_list_id, requested_source, slug, user
        )
        validation_err = _validate_simkl_list_write(
            provider, list_id, list_name, list_owned_by_user, list_media_type, item_type, check_media_type=True
        )
        if validation_err:
            return validation_err

        # Step 2: Add item to the list_items table and update list count
        with db_connect(lists_db_path) as conn:
            cursor = conn.cursor()
            db_item_type = 'show' if item_type == 'tvshow' else 'movie'

            t_id_val = str(trakt_id) if (trakt_id is not None and str(trakt_id).lower() not in ('none', 'null', '')) else None
            tmdb_id_val = str(tmdb_id) if (tmdb_id is not None and str(tmdb_id).lower() not in ('none', 'null', '')) else None

            cursor.execute("INSERT OR IGNORE INTO list_items (list_id, media_type, trakt_id, tmdb_id) VALUES (?, ?, ?, ?);",
                           (list_id, db_item_type, t_id_val, tmdb_id_val))

            # Only update the count if a new row was inserted
            if cursor.rowcount > 0:
                log(f"Item {tmdb_id} added to list {list_id}. Updating count.", LOGINFO)
                if db_item_type == 'movie':
                    cursor.execute("UPDATE lists SET item_count_movies = item_count_movies + 1 WHERE list_id = ?;", (list_id,))
                elif db_item_type == 'show':
                    cursor.execute("UPDATE lists SET item_count_shows = item_count_shows + 1 WHERE list_id = ?;", (list_id,))
            conn.commit()

        # Step 3: Queue the update
        with db_connect(trakt_update_queue_path) as conn:
            cursor = conn.cursor()
            queue_payload = {
                "list_name": list_name,
                "list_id": list_id,
                "list_media_type": list_media_type,
                "item_type": item_type,
                "tmdb_id": tmdb_id,
                "imdb_id": imdb_id,
                "slug": resolved_slug,
                "source": provider
            }
            cursor.execute("""
                INSERT INTO update_queue (trakt_id, update_type, payload, status, media_type, provider)
                VALUES (?, ?, ?, 'pending', ?, ?)
            """, (user, 'add_to_list', json.dumps(queue_payload), item_type, provider))
            conn.commit()

        log(f"Successfully added item {tmdb_id} to list '{list_name}' ({provider}) locally and queued for sync.", LOGINFO)
        return {'status': 'success', 'message': 'Item added to list and task queued'}

    except Exception as e:
        log(f"[Orac] Failed to add item to list: {e}", level=LOGERROR)
        import traceback
        log(traceback.format_exc(), LOGERROR)
        return {'status': 'error', 'message': f'Failed to add item to list: {e}'}

# Remove from list function
def remove_from_list(payload, trakt_handler, tmdb_handler, lists_db_path, movies_static_db_path, tvshows_static_db_path, trakt_update_queue_path):
    list_name = payload.get("list_name", [None])[0]
    user = payload.get("user", [None])[0]
    slug = payload.get("slug", [None])[0]
    tmdb_id_str = payload.get("tmdb_id", [None])[0]
    raw_item_type = payload.get("item_type", [None])[0]  # 'movie', 'tvshow', 'tv', or 'show'
    requested_source = payload.get("source", [None])[0]  # explicit source from caller
    requested_list_id = payload.get("list_id", [None])[0]

    if not list_name or not user or not tmdb_id_str or not raw_item_type:
        return {'status': 'error', 'message': 'Missing name, type, or tmdb_id'}

    item_type = 'movie' if str(raw_item_type).lower() == 'movie' else 'tvshow'

    try:
        tmdb_id = int(tmdb_id_str)
    except ValueError:
        return {'status': 'error', 'message': 'Invalid tmdb_id format'}

    try:
        trakt_id, imdb_id = _lookup_static_item_ids(item_type, tmdb_id, movies_static_db_path, tvshows_static_db_path)
        trakt_id_str = str(trakt_id) if trakt_id else '0'

        list_id, provider, resolved_slug, list_media_type, list_owned_by_user = _resolve_list_metadata_for_write(
            lists_db_path, requested_list_id, requested_source, slug, user
        )
        validation_err = _validate_simkl_list_write(
            provider, list_id, list_name, list_owned_by_user, list_media_type, item_type, check_media_type=False
        )
        if validation_err:
            return validation_err

        # Step 2: Remove item from the list_items table and update list count
        if list_id:
            with db_connect(lists_db_path) as conn:
                cursor = conn.cursor()
                db_item_type = 'show' if item_type == 'tvshow' else 'movie'

                cursor.execute("""
                    DELETE FROM list_items
                    WHERE list_id = ? AND media_type = ? AND (tmdb_id = ? OR (? != '0' AND trakt_id = ?));
                """, (list_id, db_item_type, str(tmdb_id), trakt_id_str, trakt_id_str))

                # Only update the count if a row was deleted
                if cursor.rowcount > 0:
                    log(f"Item {tmdb_id} removed from list {list_id}. Updating count.", LOGINFO)
                    if db_item_type == 'movie':
                        cursor.execute("UPDATE lists SET item_count_movies = item_count_movies - 1 WHERE list_id = ? AND item_count_movies > 0;", (list_id,))
                    elif db_item_type == 'show':
                        cursor.execute("UPDATE lists SET item_count_shows = item_count_shows - 1 WHERE list_id = ? AND item_count_shows > 0;", (list_id,))
                conn.commit()

        # Step 3: Queue the update
        with db_connect(trakt_update_queue_path) as conn:
            cursor = conn.cursor()
            queue_payload = {
                "list_name": list_name,
                "list_id": list_id,
                "list_media_type": list_media_type,
                "item_type": item_type,
                "tmdb_id": tmdb_id,
                "imdb_id": imdb_id,
                "slug": resolved_slug,
                "source": provider
            }
            cursor.execute("""
                INSERT INTO update_queue (trakt_id, update_type, payload, status, media_type, provider)
                VALUES (?, ?, ?, 'pending', ?, ?)
            """, (user, 'remove_from_list', json.dumps(queue_payload), item_type, provider))
            conn.commit()
        log(f"Successfully removed item {tmdb_id} from list '{list_name}' ({provider}) locally and queued for sync.", LOGINFO)
        return {'status': 'success', 'message': 'Item removed from list and task queued'}

    except Exception as e:
        log(f"[Orac] Failed to remove item from list: {e}", level=LOGERROR)
        import traceback
        log(traceback.format_exc(), LOGERROR)
        return {'status': 'error', 'message': f'Failed to remove item from list: {e}'}

def _enrich_external_results_watched_status(results, user, movies_dynamic_db_path, tvshows_dynamic_db_path, tvshows_static_db_path):
    if not results:
        return results

    # 1. Separate movies and shows
    movies = [item for item in results if item.get('media_type') == 'movie']
    shows = [item for item in results if item.get('media_type') == 'show']
    user_val = user or ''

    # 2. Enrich movies
    movie_ids = [m['tmdb_id'] for m in movies if m.get('tmdb_id') is not None]
    if movie_ids:
        try:
            placeholders = ",".join(["?"] * len(movie_ids))
            with db_connect(movies_dynamic_db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(f"""
                    SELECT tmdb_id, watched, watched_status 
                    FROM movie_status 
                    WHERE tmdb_id IN ({placeholders})
                """, movie_ids)
                rows = cursor.fetchall()
                movie_status_map = {row['tmdb_id']: (row['watched'], row['watched_status']) for row in rows}
                
                for m in movies:
                    tmdb_id = m['tmdb_id']
                    if tmdb_id in movie_status_map:
                        watched, watched_status = movie_status_map[tmdb_id]
                        m['watched'] = watched
                        m['watched_status'] = watched_status
        except Exception as e:
            log(f"[Orac] Error enriching external movie results: {e}", level=LOGERROR)

    # 3. Enrich shows
    show_ids = [s['tmdb_id'] for s in shows if s.get('tmdb_id') is not None]
    if show_ids:
        try:
            placeholders = ",".join(["?"] * len(show_ids))
            
            seasons_map = {}
            episodes_map = {}
            watched_map = {}
            unaired_map = {}
            
            with db_connect(tvshows_static_db_path) as static_conn:
                static_conn.execute("ATTACH DATABASE ? AS dynamic_db", (tvshows_dynamic_db_path,))
                cursor = static_conn.cursor()
                
                # Query 1: Total seasons
                cursor.execute(f"""
                    SELECT show_id, COUNT(DISTINCT season) 
                    FROM episodes 
                    WHERE show_id IN ({placeholders}) 
                    GROUP BY show_id
                """, show_ids)
                seasons_map = {row[0]: row[1] for row in cursor.fetchall()}
                
                # Query 2: Total episodes
                cursor.execute(f"""
                    SELECT show_id, COUNT(*) 
                    FROM episodes 
                    WHERE show_id IN ({placeholders}) 
                    GROUP BY show_id
                """, show_ids)
                episodes_map = {row[0]: row[1] for row in cursor.fetchall()}
                
                # Query 3: Total watched episodes
                cursor.execute(f"""
                    SELECT E.show_id, COUNT(DISTINCT E.tmdb_id)
                    FROM episodes AS E
                    JOIN dynamic_db.watched_episodes AS W ON E.tmdb_id = W.tmdb_id
                    WHERE E.show_id IN ({placeholders}) AND W.user = ? COLLATE NOCASE
                    GROUP BY E.show_id
                """, (*show_ids, user_val))
                watched_map = {row[0]: row[1] for row in cursor.fetchall()}
                
                # Query 4: Total unaired episodes
                cursor.execute(f"""
                    SELECT show_id, COUNT(*) 
                    FROM episodes 
                    WHERE show_id IN ({placeholders}) AND first_aired > strftime('%Y-%m-%d %H:%M:%S', 'now')
                    GROUP BY show_id
                """, show_ids)
                unaired_map = {row[0]: row[1] for row in cursor.fetchall()}

                # Query 5: Dropped status
                dropped_map = {}
                try:
                    cursor.execute(f"""
                        SELECT show_tmdb_id, COALESCE(dropped, 0)
                        FROM shows
                        WHERE show_tmdb_id IN ({placeholders})
                    """, show_ids)
                    dropped_map = {row[0]: int(bool(row[1])) for row in cursor.fetchall()}
                except Exception as drop_err:
                    log(f"[Orac] Error fetching dropped status for external shows: {drop_err}", level=LOGDEBUG)
                
                static_conn.execute("DETACH DATABASE dynamic_db")
                
            # Apply to shows
            for s in shows:
                show_id = s['tmdb_id']
                s['total_seasons'] = seasons_map.get(show_id, 0)
                s['total_episodes'] = episodes_map.get(show_id, 0)
                s['total_watched_episodes'] = watched_map.get(show_id, 0)
                s['total_unaired_episodes'] = unaired_map.get(show_id, 0)
                s['dropped'] = dropped_map.get(show_id, 0)
                
        except Exception as e:
            log(f"[Orac] Error enriching external show results: {e}", level=LOGERROR)

    return results


async def get_web_list_items(
    list_id,
    lists_db_path,
    movies_static_db_path,
    movies_dynamic_db_path,
    tvshows_static_db_path,
    tvshows_dynamic_db_path,
    trakt_handler=None,
    tmdb_handler=None,
    ext_indexes_db_path=None,
    config_db_path=None,
):
    """Returns formatted items for the Web UI list modal, falling back to live external fetch when not in library."""
    items = []
    list_meta = None
    list_rows = []

    with db_connect(lists_db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(
            "SELECT list_id, source, user, owned_by_user, slug, name, add_to_library FROM lists WHERE list_id = ?",
            (list_id,),
        )
        row = cursor.fetchone()
        if row:
            list_meta = dict(row)

        cursor.execute(
            """
            SELECT media_type, tmdb_id, trakt_id
            FROM list_items
            WHERE list_id = ?
            ORDER BY id ASC
            """,
            (list_id,),
        )
        list_rows = [dict(r) for r in cursor.fetchall()]

    owned_by_user = bool(list_meta["owned_by_user"]) if list_meta else False
    in_library = (str(list_meta["add_to_library"]).lower() in ("1", "true")) if list_meta else False

    if list_rows:
        movies_conn = db_connect(movies_static_db_path)
        movies_conn.row_factory = sqlite3.Row
        movies_cur = movies_conn.cursor()

        tvshows_conn = db_connect(tvshows_static_db_path)
        tvshows_conn.row_factory = sqlite3.Row
        tvshows_cur = tvshows_conn.cursor()

        try:
            for row in list_rows:
                media_type = row["media_type"]
                tmdb_id = row["tmdb_id"]
                trakt_id = row["trakt_id"]

                item_details = {
                    "media_type": media_type,
                    "tmdb_id": tmdb_id,
                    "trakt_id": trakt_id,
                    "title": "Unknown",
                    "year": 0,
                    "poster_path": None,
                    "rating": 0.0,
                    "overview": "",
                }

                if media_type == "movie":
                    if tmdb_id:
                        movies_cur.execute(
                            """
                            SELECT title, year, poster_path, rating, overview
                            FROM movies
                            WHERE tmdb_id = ?
                            """,
                            (tmdb_id,),
                        )
                    elif trakt_id:
                        movies_cur.execute(
                            """
                            SELECT title, year, poster_path, rating, overview
                            FROM movies
                            WHERE trakt_id = ?
                            """,
                            (trakt_id,),
                        )
                    else:
                        movies_cur.execute("SELECT 1 WHERE 0")

                    m_row = movies_cur.fetchone()
                    if m_row:
                        item_details.update({
                            "title": m_row["title"],
                            "year": m_row["year"],
                            "poster_path": format_image_url(m_row["poster_path"], "w780", tmdb_handler),
                            "rating": m_row["rating"] or 0.0,
                            "overview": m_row["overview"] or "",
                        })
                    elif tmdb_id and tmdb_handler:
                        try:
                            tmdb_data = await asyncio.to_thread(tmdb_handler.get_movie_details, int(tmdb_id))
                            if tmdb_data:
                                item_details.update({
                                    "title": tmdb_data.get("title") or "Unknown",
                                    "year": int((tmdb_data.get("release_date") or "0")[:4]) if tmdb_data.get("release_date") else 0,
                                    "poster_path": format_image_url(tmdb_data.get("poster_path"), "w780", tmdb_handler),
                                    "rating": tmdb_data.get("vote_average") or 0.0,
                                    "overview": tmdb_data.get("overview") or "",
                                })
                        except Exception:
                            pass
                elif media_type == "show":
                    if tmdb_id:
                        tvshows_cur.execute(
                            """
                            SELECT title, year, poster_path, rating, overview
                            FROM shows
                            WHERE show_tmdb_id = ?
                            """,
                            (tmdb_id,),
                        )
                    elif trakt_id:
                        tvshows_cur.execute(
                            """
                            SELECT title, year, poster_path, rating, overview
                            FROM shows
                            WHERE show_trakt_id = ?
                            """,
                            (trakt_id,),
                        )
                    else:
                        tvshows_cur.execute("SELECT 1 WHERE 0")

                    s_row = tvshows_cur.fetchone()
                    if s_row:
                        item_details.update({
                            "title": s_row["title"],
                            "year": s_row["year"],
                            "poster_path": format_image_url(s_row["poster_path"], "w780", tmdb_handler),
                            "rating": s_row["rating"] or 0.0,
                            "overview": s_row["overview"] or "",
                        })
                    elif tmdb_id and tmdb_handler:
                        try:
                            tmdb_data = await asyncio.to_thread(tmdb_handler.get_show_details, int(tmdb_id))
                            if tmdb_data:
                                item_details.update({
                                    "title": tmdb_data.get("name") or "Unknown",
                                    "year": int((tmdb_data.get("first_air_date") or "0")[:4]) if tmdb_data.get("first_air_date") else 0,
                                    "poster_path": format_image_url(tmdb_data.get("poster_path"), "w780", tmdb_handler),
                                    "rating": tmdb_data.get("vote_average") or 0.0,
                                    "overview": tmdb_data.get("overview") or "",
                                })
                        except Exception:
                            pass

                items.append(item_details)
        finally:
            movies_conn.close()
            tvshows_conn.close()

    elif (list_meta and not in_library) or str(list_id).startswith("tmdb:index:"):
        if list_meta:
            req_name = list_meta["slug"] or list_meta["name"] or list_id
            req_user = list_meta["user"] or ""
            req_source = list_meta["source"]
        else:
            req_name = str(list_id).replace("tmdb:index:", "", 1)
            req_user = "external_index"
            req_source = "tmdb"

        status, body, _ = await handle_list_request(
            req_name,
            "all",
            req_user,
            movies_dynamic_db_path,
            movies_static_db_path,
            tvshows_dynamic_db_path,
            tvshows_static_db_path,
            lists_db_path,
            trakt_handler=trakt_handler,
            tmdb_handler=tmdb_handler,
            ext_indexes_db_path=ext_indexes_db_path,
            config_db_path=config_db_path,
            requested_list_id=list_id,
            requested_source=req_source,
        )
        if status == 200 and body:
            raw_results = json.loads(body)
            for r in raw_results:
                items.append({
                    "media_type": "movie" if (r.get("media_type") or "movie") == "movie" else "show",
                    "tmdb_id": r.get("tmdb_id") or r.get("id"),
                    "trakt_id": r.get("trakt_id"),
                    "title": r.get("title") or r.get("name") or "Unknown",
                    "year": r.get("year") or 0,
                    "poster_path": format_image_url(r.get("poster_path"), "w780", tmdb_handler),
                    "rating": r.get("rating") or r.get("vote_average") or 0.0,
                    "overview": r.get("overview") or "",
                })

    return {
        "items": items,
        "owned_by_user": owned_by_user,
        "in_library": in_library,
    }
