import sqlite3
from resources.lib.db_utils import db_connect
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
from resources.lib.trakt_utils import get_trakt_watchlist
from datetime import datetime
from resources.lib.log_utils import log, LOGERROR, LOGINFO, LOGWARNING
from resources.lib.db_utils import add_tvshow, insert_tv_season
from resources.lib.db_init import ensure_lists_media_type_column
from resources.lib.tmdb_handler import parse_release_date_int
import json
#from resources.lib.tmdb_utils import update_show_images
import sqlite3
import threading
import time

# Database and threading setup
lock = threading.Lock()

def _add_movie_in_thread(movie_item, movies_static_db_path, movies_dynamic_db_path, tmdb_handler):
    """
    Worker function to be executed in a thread for adding a single movie.
    Opens its own database connections for thread safety.
    """
    static_conn_thread = None
    dynamic_conn_thread = None
    try:
        media_id = {"trakt": movie_item["ids"]["trakt"], "tmdb": movie_item["ids"].get("tmdb")}

        static_conn_thread = sqlite3.connect(movies_static_db_path, timeout=10)
        static_cursor_thread = static_conn_thread.cursor()
        
        dynamic_conn_thread = sqlite3.connect(movies_dynamic_db_path, timeout=10)
        dynamic_cursor_thread = dynamic_conn_thread.cursor()

        add_movie(
            static_cursor_thread,
            dynamic_cursor_thread,
            movie_item,
            media_id,
            tmdb_handler
        )
        
        static_conn_thread.commit()
        dynamic_conn_thread.commit()
        return True
    except Exception as e:
        log(f"Error adding movie '{movie_item.get('title', 'Unknown')}' in thread: {e}", level=LOGERROR)
        return False
    finally:
        if static_conn_thread: static_conn_thread.close()
        if dynamic_conn_thread: dynamic_conn_thread.close()

def _add_show_in_thread(show_item, tvshows_static_db_path, trakt_queue_path, trakt_auth, tmdb_handler):
    """
    Worker function to be executed in a thread for adding a single TV show.
    Opens its own database connections for thread safety.
    """
    static_conn_thread = None
    trakt_queue_conn_thread = None
    try:
        media_id = {"trakt": show_item["ids"]["trakt"], "tmdb": show_item["ids"].get("tmdb")}

        static_conn_thread = sqlite3.connect(tvshows_static_db_path, timeout=10)
        static_cursor_thread = static_conn_thread.cursor()
        
        trakt_queue_conn_thread = sqlite3.connect(trakt_queue_path, timeout=10)
        trakt_queue_cursor_thread = trakt_queue_conn_thread.cursor()

        add_tvshow(
            static_cursor_thread,
            None,  # dynamic_cursor is not used in add_tvshow
            trakt_queue_cursor_thread,
            media_id,
            trakt_auth,
            tmdb_handler,
            show_item
        )
        
        static_conn_thread.commit()
        trakt_queue_conn_thread.commit()
        return True
    except Exception as e:
        log(f"Error adding show '{show_item.get('title', 'Unknown')}' in thread: {e}", level=LOGERROR)
        return False
    finally:
        if static_conn_thread: static_conn_thread.close()
        if trakt_queue_conn_thread: trakt_queue_conn_thread.close()


# Get last known update timestamp
def get_local_list_updated_at(db_path, list_id):
    with lock, db_connect(db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT last_checked FROM lists WHERE list_id=?", (list_id,))
        row = cur.fetchone()
        return row[0] if row else None

# New version
def update_list_in_db(db_path, list_meta, items, tmdb_handler=None):
    current_pairs = []
    
    # Use explicit list_id if provided (e.g. for official lists or pre-calculated IDs)
    if 'list_id' in list_meta:
        list_id = list_meta['list_id']
    else:
        # Default for personal lists fetched via Trakt API
        slug = list_meta['ids']['slug']
        list_id = f"trakt:personal:{slug}"

    with lock, db_connect(db_path) as conn:
        ensure_lists_media_type_column(conn)
        list_cur = conn.cursor()

        # 1. Upsert list metadata.
        # We use a two-step "upsert" to avoid overwriting user-configurable fields
        # like 'add_to_library' which are not present in the Trakt list metadata.

        # Step 1a: Ensure the list exists. INSERT OR IGNORE is perfect for this.
        # It will create a new row with default values if the list_id is new,
        # or do nothing if it already exists. For personal lists (owned_by_user = true),
        # we automatically set add_to_library to 1.
        is_owned = 1 if list_meta.get('owned_by_user', False) else 0
        add_to_library_default = 1 if is_owned else 0
        list_cur.execute("INSERT OR IGNORE INTO lists (list_id, add_to_library) VALUES (?, ?)", (list_id, add_to_library_default))

        # Step 1b: Update the metadata for the list. This approach ensures that
        # any columns not specified here (like 'add_to_library') retain their
        # existing values for lists that are already in the database.
        meta_desc = list_meta.get('description', '')
        if isinstance(meta_desc, dict):
            meta_desc_str = meta_desc.get('full') or meta_desc.get('short') or ''
        else:
            meta_desc_str = str(meta_desc or '')

        has_media_type = 'media_type' in list_meta
        update_sql = """
            UPDATE lists SET
                source = ?,
                user = ?,
                slug = ?,
                name = ?,
                description = ?,
                last_checked = ?,
                owned_by_user = ?,
                item_count_movies = ?,
                item_count_shows = ?
        """
        params = [
            list_meta.get('source', 'trakt'), list_meta['user']['ids']['slug'], list_meta['ids']['slug'],
            list_meta['name'], meta_desc_str, datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            1 if list_meta.get('owned_by_user', False) else 0,
            list_meta.get('item_count', {}).get('movies', 0),
            list_meta.get('item_count', {}).get('shows', 0),
        ]
        if has_media_type:
            update_sql += ", media_type = ?"
            params.append(list_meta.get('media_type'))
        update_sql += " WHERE list_id = ?"
        params.append(list_id)

        list_cur.execute(update_sql, tuple(params))

        # 2. Get current DB items for this list (keyed by trakt_id only, matching the UNIQUE constraint)
        list_cur.execute("SELECT media_type, trakt_id FROM list_items WHERE list_id=?", (list_id,))
        existing_items = set(list_cur.fetchall())
        existing_trakt_ids = {trakt_id for _, trakt_id in existing_items}

        # 3. Build ordered list of incoming items, deduplicating by trakt_id to match the DB UNIQUE constraint
        #    on (list_id, trakt_id). If the same trakt_id appears more than once (e.g. tagged as
        #    both 'movie' and 'show'), keep only the first occurrence.
        new_items_ordered = []
        new_items = set()
        seen_trakt_ids = set()
        incoming_items_by_key = {}
#        log(f"[Orac] Syncing list '{list_meta['name']}' with {len(items)} items", level=LOGINFO)
        for item in items:
            media_type = item['type']
            
            raw_trakt = item[media_type]['ids'].get('trakt')
            if raw_trakt is None or str(raw_trakt).lower() in ('none', 'null', ''):
                continue
            trakt_id = str(raw_trakt)
            
            raw_tmdb = item[media_type]['ids'].get('tmdb')
            if raw_tmdb is not None and str(raw_tmdb).lower() not in ('none', 'null', ''):
                tmdb_id = str(raw_tmdb)
            else:
                tmdb_id = None

            # Attempt to resolve missing TMDB ID using IMDb ID or TVDB ID via TMDB API
            if tmdb_id is None and tmdb_handler:
                raw_imdb = item[media_type]['ids'].get('imdb')
                raw_tvdb = item[media_type]['ids'].get('tvdb')
                resolved = None
                
                if raw_imdb and str(raw_imdb).lower() not in ('none', 'null', ''):
                    try:
                        resolved = tmdb_handler.find_by_external_id(raw_imdb, source="imdb_id")
                    except Exception as e:
                        log(f"[Orac] Failed to resolve TMDB ID by IMDb ID {raw_imdb}: {e}", level=LOGWARNING)
                        
                if not resolved and raw_tvdb and str(raw_tvdb).lower() not in ('none', 'null', ''):
                    try:
                        resolved = tmdb_handler.find_by_external_id(raw_tvdb, source="tvdb_id")
                    except Exception as e:
                        log(f"[Orac] Failed to resolve TMDB ID by TVDB ID {raw_tvdb}: {e}", level=LOGWARNING)
                        
                if resolved:
                    tmdb_id = str(resolved.get("id"))
                    item[media_type]['ids']['tmdb'] = tmdb_id
                    log(f"[Orac] Resolved missing TMDB ID {tmdb_id} for Trakt ID {trakt_id} ({media_type})", level=LOGINFO)

            # Skip duplicate trakt_ids within this batch
            if trakt_id in seen_trakt_ids:
                continue
            seen_trakt_ids.add(trakt_id)
            key = (media_type, trakt_id)
            new_items_ordered.append(key)
            new_items.add(key)
            incoming_items_by_key[key] = (item, tmdb_id)
            current_pairs.append((list_id, trakt_id))

        # 4. Determine differences — preserve incoming list order for additions and rewrite list_items in exact order
        items_to_add = [(mt, tid) for mt, tid in new_items_ordered if tid not in existing_trakt_ids]
        items_to_remove = existing_items - new_items

        # 5. Rewrite list_items for this list in the exact incoming order so ORDER BY id ASC matches source order
        list_cur.execute("DELETE FROM list_items WHERE list_id=?", (list_id,))
        for media_type, trakt_id in new_items_ordered:
            item, tmdb_id = incoming_items_by_key[(media_type, trakt_id)]
            list_cur.execute("""
                INSERT OR IGNORE INTO list_items (list_id, media_type, trakt_id, tmdb_id)
                VALUES (?, ?, ?, ?)
            """, (list_id, media_type, trakt_id, tmdb_id))

        conn.commit()

    # 7. Return media items to update in caches
    media_to_update = [
        incoming_items_by_key[(media_type, trakt_id)][0]  # Extract just the item, not tmdb_id
        for media_type, trakt_id in items_to_add
    ]

    return {
        "list_id": list_id,
        "added_items": len(items_to_add),
        "removed_items": len(items_to_remove),
        "current_pairs": current_pairs,
        "media_to_update": media_to_update
    }



# Remove items not present in any list
def remove_stale_list_items(db_path, valid_pairs):
    valid_list_ids = set(list_id for list_id, _ in valid_pairs)

    with lock, db_connect(db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT list_id, trakt_id FROM list_items")
        all_current = set(
            row for row in cur.fetchall()
            if row[0] in valid_list_ids  # Only consider current list
        )

        valid_set = set(valid_pairs)
        to_remove = all_current - valid_set

        for list_id, trakt_id in to_remove:
            cur.execute("DELETE FROM list_items WHERE list_id = ? AND trakt_id = ?", (list_id, trakt_id))

        conn.commit()
        return len(to_remove)


# Orchestrate full sync
async def run_list_sync(
    lists_db_path,
    user,
    list_data,
    slug,
    movies_static_db_path,
    movies_dynamic_db_path,
    tvshows_static_db_path,
    tvshows_dynamic_db_path,
    trakt_queue_path,
    trakt_auth,
    tmdb_handler,
    list_meta=None
):
    # Step 1: Build minimal list_meta if not provided
    if list_meta is None:
        movie_count = sum(1 for i in list_data if i["type"] == "movie")
        show_count  = sum(1 for i in list_data if i["type"] == "show")
        
        # Determine list ID for system lists
        if slug in ['watchlist', 'collection-movies', 'collection-tvshows']:
            list_id = f"trakt:personal:{slug}"
        else:
            list_id = f"trakt:personal:{slug}"

        list_meta = {
            "ids": {"slug": slug},
            "name": slug.replace("_", " ").title(),
            "description": f"Trakt {slug.replace('_', ' ').title()}",
            "updated_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "item_count": {
                "movies": movie_count,
                "shows": show_count
            },
            "user": {"ids": {"slug": user}},
            "owned_by_user": True,  # System lists like watchlist/collection are considered "owned"
            "list_id": list_id
        }

    # Step 2: Sync list to DB
    sync_result = update_list_in_db(lists_db_path, list_meta, list_data, tmdb_handler)

    removed = remove_stale_list_items(lists_db_path, sync_result["current_pairs"])

    # Step 3: Identify missing metadata for items in the list (checking both TMDb and Trakt IDs)
    all_incoming_items = list_data
    movies_to_check = [i["movie"] for i in all_incoming_items if i["type"] == "movie"]
    shows_to_check = [i["show"] for i in all_incoming_items if i["type"] == "show"]

    movies_to_add = []
    if movies_to_check:
        movie_trakt_ids = [str(m["ids"]["trakt"]) for m in movies_to_check if m.get("ids", {}).get("trakt")]
        movie_tmdb_ids = [str(m["ids"]["tmdb"]) for m in movies_to_check if m.get("ids", {}).get("tmdb")]
        with db_connect(movies_static_db_path) as conn:
            cursor = conn.cursor()
            existing_trakt = {str(r[0]) for r in cursor.execute(f"SELECT trakt_id FROM movies WHERE trakt_id IN ({','.join(['?']*len(movie_trakt_ids))})", movie_trakt_ids).fetchall()} if movie_trakt_ids else set()
            existing_tmdb = {str(r[0]) for r in cursor.execute(f"SELECT tmdb_id FROM movies WHERE tmdb_id IN ({','.join(['?']*len(movie_tmdb_ids))})", movie_tmdb_ids).fetchall()} if movie_tmdb_ids else set()
            movies_to_add = [
                m for m in movies_to_check
                if str(m.get("ids", {}).get("trakt")) not in existing_trakt
                and str(m.get("ids", {}).get("tmdb")) not in existing_tmdb
            ]

    shows_to_add = []
    if shows_to_check:
        show_trakt_ids = [str(s["ids"]["trakt"]) for s in shows_to_check if s.get("ids", {}).get("trakt")]
        show_tmdb_ids = [str(s["ids"]["tmdb"]) for s in shows_to_check if s.get("ids", {}).get("tmdb")]
        with db_connect(tvshows_static_db_path) as conn:
            cursor = conn.cursor()
            existing_trakt = {str(r[0]) for r in cursor.execute(f"SELECT show_trakt_id FROM shows WHERE show_trakt_id IN ({','.join(['?']*len(show_trakt_ids))})", show_trakt_ids).fetchall()} if show_trakt_ids else set()
            existing_tmdb = {str(r[0]) for r in cursor.execute(f"SELECT show_tmdb_id FROM shows WHERE show_tmdb_id IN ({','.join(['?']*len(show_tmdb_ids))})", show_tmdb_ids).fetchall()} if show_tmdb_ids else set()
            shows_to_add = [
                s for s in shows_to_check
                if str(s.get("ids", {}).get("trakt")) not in existing_trakt
                and str(s.get("ids", {}).get("tmdb")) not in existing_tmdb
            ]

    if movies_to_add or shows_to_add:
        log(f"[Orac] Missing metadata for {len(movies_to_add)} movies and {len(shows_to_add)} shows in list '{slug}'. Adding to worker queue...", level=LOGINFO)

    with ThreadPoolExecutor(max_workers=5) as executor:
        # Submit movie tasks
        movie_futures = [
            executor.submit(
                _add_movie_in_thread,
                movie_item,
                movies_static_db_path,
                movies_dynamic_db_path,
                tmdb_handler
            ) for movie_item in movies_to_add
        ]

        # Submit show tasks
        show_futures = [
            executor.submit(
                _add_show_in_thread,
                show_item,
                tvshows_static_db_path,
                trakt_queue_path,
                trakt_auth,
                tmdb_handler
            ) for show_item in shows_to_add
        ]

        # Wait for all futures to complete and handle exceptions
        for future in as_completed(movie_futures + show_futures):
            try:
                future.result()  # This will re-raise exceptions from threads
            except Exception as e:
                log(f"A media update task failed during list sync: {e}", level=LOGERROR)


    # Step 3b: Backfill resolved Trakt IDs into list_items
    try:
        with db_connect(lists_db_path) as l_conn:
            l_cur = l_conn.cursor()
            l_cur.execute(f"ATTACH DATABASE '{tvshows_static_db_path}' AS static_tv")
            l_cur.execute("""
                UPDATE list_items
                SET trakt_id = (SELECT s.show_trakt_id FROM static_tv.shows s WHERE s.show_tmdb_id = list_items.tmdb_id)
                WHERE media_type = 'show'
                  AND list_items.tmdb_id IS NOT NULL
                  AND list_items.tmdb_id IN (SELECT s.show_tmdb_id FROM static_tv.shows s WHERE s.show_trakt_id > 0)
            """)
            l_conn.commit()
            l_conn.execute("DETACH DATABASE static_tv")
    except Exception as e:
        log(f"[Orac] Notice: Could not backfill list_items trakt_id: {e}", level=LOGDEBUG)

    # Step 4: Build result summary
    result = {
        "synced_lists": 1,
        "added_items": sync_result["added_items"],
        "removed_items": sync_result["removed_items"],
        "removed_stale": removed
    }

#    log(f"[Orac] {slug.replace('_', ' ').title()} sync complete: {result}", level=LOGINFO)

 


    return result

def add_movie(movies_static_cursor, movies_dynamic_cursor, movie, media_id, tmdb_handler):

# Build movie metadata

        movie_id = media_id.get("trakt")
        title = movie.get("title", "Unknown Movie")
        year = movie.get("year", 0)
        tmdb_id = movie.get("ids", {}).get("tmdb")
        imdb_id = movie.get("ids", {}).get("imdb")
        
        # If TMDB ID is missing, try to resolve it via IMDB ID
        if not tmdb_id and imdb_id:
             result = tmdb_handler.find_by_external_id(imdb_id, source="imdb_id")
             if result:
                 tmdb_id = result.get("id")
                 log(f"[Orac] Resolved TMDB ID {tmdb_id} for movie '{title}' using IMDB ID {imdb_id}", level=LOGINFO)
        
        # If still missing, we cannot proceed safely
        if not tmdb_id:
            log(f"[Orac] Skipping movie '{title}' (Trakt: {movie_id}) due to missing TMDB ID.", level=LOGWARNING)
            return
            
        tagline = movie.get("tagline", "")
        overview = movie.get("overview", "")
        released = parse_release_date_int(movie.get("released"), fallback_year=year)
        runtime = movie.get("runtime", 0)
        country = movie.get("country", "")
        rating = movie.get("rating", None)
        language = movie.get("language", "")
        genres = movie.get("genres", [])
        certification = movie.get("certification", "")
        original_title = movie.get("original_title", "")

        # Insert movie into static database
        # Uses tmdb_id as Primary Key.
        # ON CONFLICT: backfill trakt_id/imdb_id/released if the row was previously inserted without them
        # (e.g. by an external index which only has a TMDB ID).
        movies_static_cursor.execute("""
            INSERT INTO movies (tmdb_id, trakt_id, title, year, imdb_id, tagline, overview, released, runtime, country,
            rating, language, certification, original_title)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tmdb_id) DO UPDATE SET
                trakt_id = COALESCE(trakt_id, excluded.trakt_id),
                imdb_id  = COALESCE(imdb_id,  excluded.imdb_id),
                released = CASE WHEN released IS NULL OR released = 0 THEN excluded.released ELSE released END
        """, (tmdb_id, movie_id, title, year, imdb_id, tagline, overview, released, runtime, country,
              rating, language, certification, original_title))

        # Insert movie into dynamic database
        movies_dynamic_cursor.execute("""
            INSERT OR IGNORE INTO movie_status (tmdb_id, trakt_id, watched, user_rating, last_updated)
            VALUES (?, ?, ?, ?, ?)
        """, (tmdb_id, movie_id, 0, rating, released))



        for genre in genres:
            # a) Ensure the genre exists
            movies_static_cursor.execute(
                "INSERT OR IGNORE INTO genres(name) VALUES(?)",
                (genre,)
            )
            # b) Link movie <→ genre
            movies_static_cursor.execute(
                "INSERT OR IGNORE INTO movie_genres(trakt_id, tmdb_id, genre) VALUES(?, ?, ?)",
                (movie_id, tmdb_id, genre)
            )

        log(f"Updating static data for movie", level=LOGINFO)
        tmdb_handler.update_movie_static_data_from_tmdb(movie_id, tmdb_id, movies_static_cursor)

        # Sync Fanart.tv if enabled
        try:
            from resources.lib.config_handler import get_fanart_config
            config = get_fanart_config()
            if config["fanart_enabled"]:
                import threading
                from resources.lib.fanart_client import sync_fanart_for_item
                threading.Thread(
                    target=sync_fanart_for_item,
                    args=(tmdb_id, "movie", tmdb_handler, None),
                    daemon=True,
                    name=f"FanartSyncMovie_{tmdb_id}"
                ).start()
        except Exception as e:
            log(f"[Fanart] Error triggering movie sync in add_movie: {e}", level=LOGERROR)
