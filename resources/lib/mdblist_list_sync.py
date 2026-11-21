import re
import sqlite3
from resources.lib.db_utils import db_connect
import requests
import json
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from resources.lib.log_utils import log, LOGERROR, LOGINFO, LOGWARNING, LOGDEBUG
from resources.lib.config_handler import get_config_value


def get_mdblist_api_key(config_db_path):
    """Retrieve the configured MDBList API key, or None if missing/unset."""
    if not config_db_path:
        return None
    api_key = get_config_value("mdblist_api", config_db_path)
    if not api_key or api_key == "empty_setting":
        return None
    return api_key


def _extract_mdblist_item_ids(item):
    """Extract (tmdb_id, imdb_id) from an MDBList item object."""
    if not isinstance(item, dict):
        return None, None
    ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
    tmdb_id = item.get("tmdb_id") or ids.get("tmdb") or item.get("id")
    imdb_id = item.get("imdb_id") or ids.get("imdb")
    return tmdb_id, imdb_id


def fetch_mdblist_lists(config_db_path):
    api_key = get_mdblist_api_key(config_db_path)
    if not api_key:
        log("[Orac] Missing or empty MDBList API key. Skipping MDBList sync.", level=LOGINFO)
        return None

    try:
        url = f"https://api.mdblist.com/lists/user?apikey={api_key}&sort=ranked&unified=false"
        resp = requests.get(url, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []
    except Exception as e:
        log(f"[Orac] MDBList fetch error during list sync: {e}", level=LOGERROR)
        return None


def fetch_mdblist_liked_lists(config_db_path):
    """Fetch lists liked by the authenticated MDBList user across all pages."""
    api_key = get_mdblist_api_key(config_db_path)
    if not api_key:
        return None

    all_lists = []
    offset = 0
    limit = 100
    max_pages = 20

    for _ in range(max_pages):
        try:
            url = f"https://api.mdblist.com/lists/liked?apikey={api_key}&limit={limit}&offset={offset}"
            resp = requests.get(url, timeout=20)
            resp.raise_for_status()
            data = resp.json()

            if isinstance(data, dict):
                page_lists = data.get("lists", [])
                has_more = bool((data.get("pagination") or {}).get("has_more"))
            elif isinstance(data, list):
                page_lists = data
                has_more = False
            else:
                page_lists = []
                has_more = False

            if not isinstance(page_lists, list):
                page_lists = []

            all_lists.extend(page_lists)

            if not page_lists or not has_more:
                break
            offset += len(page_lists)
        except Exception as e:
            log(f"[Orac] MDBList fetch error during liked list sync: {e}", level=LOGERROR)
            if offset == 0:
                return None
            break

    return all_lists


def fetch_mdblist_watchlist(config_db_path, api_key):
    try:
        url = f"https://api.mdblist.com/watchlist/items/?apikey={api_key}"
        resp = requests.get(url, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        return data
    except Exception as e:
        log(f"[Orac] MDBList fetch error during watchlist sync: {e}", level=LOGERROR)
        return None


def fetch_mdblist_external_lists(config_db_path):
    api_key = get_mdblist_api_key(config_db_path)
    if not api_key:
        return None

    try:
        url = f"https://api.mdblist.com/external/lists/user?apikey={api_key}"
        resp = requests.get(url, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []
    except Exception as e:
        log(f"[Orac] MDBList fetch error during external list sync: {e}", level=LOGERROR)
        return None


def _parse_mdblist_item_entry(entry, media_type):
    tmdb_id, imdb_id = _extract_mdblist_item_ids(entry)
    return {
        "tmdb_id": tmdb_id,
        "imdb_id": imdb_id,
        "media_type": media_type,
        "title": entry.get("title"),
        "year": entry.get("release_year") or entry.get("year"),
        "release_date": entry.get("release_date"),
        "rank": entry.get("rank"),
    }


def _sort_items_by_rank(items):
    if any(item.get("rank") is not None for item in items):
        def _rank_key(item):
            rank = item.get("rank")
            if rank is None:
                return (1, 0)
            try:
                return (0, int(rank))
            except (ValueError, TypeError):
                return (1, 0)
        items.sort(key=_rank_key)
    return items


def fetch_mdblist_list_items(numeric_list_id, api_key, is_external=False):
    """Fetch items for a specific MDB list by its numeric ID.
    Returns a normalised list of {'tmdb_id', 'imdb_id', 'media_type', ...} dicts,
    or None if the initial page request failed.
    """
    base_url = (
        f"https://api.mdblist.com/external/lists/{numeric_list_id}/items"
        if is_external
        else f"https://api.mdblist.com/lists/{numeric_list_id}/items"
    )
    items = []
    limit = 1000
    offset = 0
    max_pages = 20

    for _ in range(max_pages):
        try:
            url = f"{base_url}?apikey={api_key}&limit={limit}&offset={offset}"
            resp = requests.get(url, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            log(
                f"[Orac] MDBList list {numeric_list_id} raw response keys: "
                f"{list(data.keys()) if isinstance(data, dict) else type(data).__name__}",
                level=LOGDEBUG,
            )

            page_items = []
            has_more = False

            if isinstance(data, dict):
                for movie in data.get("movies", []):
                    page_items.append(_parse_mdblist_item_entry(movie, "movie"))
                for show in data.get("shows", []):
                    page_items.append(_parse_mdblist_item_entry(show, "show"))

                if not page_items:
                    for entry in data.get("items", []):
                        media_type = entry.get("mediatype") or entry.get("media_type") or entry.get("type")
                        if media_type in ("movie", "show"):
                            page_items.append(_parse_mdblist_item_entry(entry, media_type))

                pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
                has_more = bool(pagination.get("has_more")) or (
                    resp.headers.get("X-Has-More", "").lower() == "true"
                )
            elif isinstance(data, list):
                for entry in data:
                    media_type = entry.get("mediatype") or entry.get("media_type") or entry.get("type")
                    if media_type in ("movie", "show"):
                        page_items.append(_parse_mdblist_item_entry(entry, media_type))
                has_more = resp.headers.get("X-Has-More", "").lower() == "true"

            items.extend(page_items)
            page_count = len(page_items)
            if not has_more or page_count == 0:
                break
            offset += page_count
        except Exception as e:
            log(f"[Orac] MDBList fetch error for list {numeric_list_id}: {e}", level=LOGERROR)
            if offset == 0:
                return None
            break

    _sort_items_by_rank(items)
    log(f"[Orac] MDBList list {numeric_list_id}: fetched {len(items)} items", level=LOGDEBUG)
    return items


def fetch_mdblist_watchlist_items(api_key):
    """Fetch items from the MDB watchlist (movies + shows).
    Returns a normalised list of {'tmdb_id', 'imdb_id', 'media_type', ...} dicts,
    or None if the initial page request failed.
    """
    items = []
    limit = 1000
    offset = 0
    max_pages = 20

    for _ in range(max_pages):
        try:
            url = f"https://api.mdblist.com/watchlist/items/?apikey={api_key}&limit={limit}&offset={offset}"
            resp = requests.get(url, timeout=30)
            resp.raise_for_status()
            data = resp.json()

            page_items = []
            has_more = False

            if isinstance(data, dict):
                for movie in data.get("movies", []):
                    page_items.append(_parse_mdblist_item_entry(movie, "movie"))
                for show in data.get("shows", []):
                    page_items.append(_parse_mdblist_item_entry(show, "show"))

                if not page_items:
                    for entry in data.get("items", []):
                        media_type = entry.get("mediatype") or entry.get("media_type") or entry.get("type")
                        if media_type in ("movie", "show"):
                            page_items.append(_parse_mdblist_item_entry(entry, media_type))

                pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
                has_more = bool(pagination.get("has_more")) or (
                    resp.headers.get("X-Has-More", "").lower() == "true"
                )
            elif isinstance(data, list):
                for entry in data:
                    media_type = entry.get("mediatype") or entry.get("media_type") or entry.get("type")
                    if media_type in ("movie", "show"):
                        page_items.append(_parse_mdblist_item_entry(entry, media_type))
                has_more = resp.headers.get("X-Has-More", "").lower() == "true"

            items.extend(page_items)
            page_count = len(page_items)
            if not has_more or page_count == 0:
                break
            offset += page_count
        except Exception as e:
            log(f"[Orac] MDBList fetch error for watchlist items: {e}", level=LOGERROR)
            if offset == 0:
                return None
            break

    _sort_items_by_rank(items)
    return items


def _normalise_mdblist_items(raw_items):
    """Convert pre-normalised MDB list items into a uniform list of dicts.
    Each dict has: tmdb_id (int|None), imdb_id (str|None), media_type ('movie'|'show'),
    plus optional metadata fields (title, year, release_date, rank).
    """
    if raw_items is None:
        return []
    normalised = []
    for item in raw_items:
        media_type = item.get("media_type") or item.get("mediatype") or item.get("type")
        if media_type not in ("movie", "show"):
            continue
        tmdb_id, imdb_id = _extract_mdblist_item_ids(item)
        if not tmdb_id and not imdb_id:
            continue
        try:
            tmdb_id = int(tmdb_id) if tmdb_id else None
        except (ValueError, TypeError):
            tmdb_id = None
        entry = {
            "tmdb_id": tmdb_id,
            "imdb_id": imdb_id,
            "media_type": media_type,
        }
        if item.get("title") is not None:
            entry["title"] = item.get("title")
        year = item.get("year") if item.get("year") is not None else item.get("release_year")
        if year is not None:
            entry["year"] = year
        if item.get("release_date") is not None:
            entry["release_date"] = item.get("release_date")
        if item.get("rank") is not None:
            entry["rank"] = item.get("rank")
        normalised.append(entry)
    return normalised


def _sync_items_to_list_items(list_id, normalised_items, lists_db_path, movies_static_db_path,
                              movies_dynamic_db_path, tvshows_static_db_path, tvshows_dynamic_db_path,
                              trakt_update_queue_path, trakt_handler, tmdb_handler, last_checked_ts=None):
    """Write the normalised items for a list into list_items and ensure metadata exists in static DBs."""
    # Step 1: resolve TMDB IDs for items that only have an IMDB ID
    for item in normalised_items:
        if not item["tmdb_id"] and item["imdb_id"] and tmdb_handler:
            try:
                result = tmdb_handler.find_by_external_id(item["imdb_id"], source="imdb_id")
                if result:
                    item["tmdb_id"] = result.get("id")
            except Exception as e:
                log(f"[Orac] MDBList: Could not resolve TMDB ID for {item['imdb_id']}: {e}", level=LOGWARNING)

    # Step 2: insert/update list_items for items we have a TMDB ID for, preserving rank order
    with db_connect(lists_db_path) as conn:
        cursor = conn.cursor()
        # Fetch current items for this list so we can compute diff
        cursor.execute("SELECT media_type, tmdb_id FROM list_items WHERE list_id = ?", (list_id,))
        existing = {(row[0], str(row[1])) for row in cursor.fetchall() if row[1] is not None}

        incoming_ordered = []
        seen_incoming = set()
        for item in normalised_items:
            if not item["tmdb_id"]:
                continue
            db_media_type = "movie" if item["media_type"] == "movie" else "show"
            pair = (db_media_type, str(item["tmdb_id"]))
            if pair not in seen_incoming:
                seen_incoming.add(pair)
                incoming_ordered.append(pair)

        to_add = [pair for pair in incoming_ordered if pair not in existing]
        to_remove = existing - seen_incoming

        for db_media_type, tmdb_id_str in to_add:
            cursor.execute(
                "INSERT OR IGNORE INTO list_items (list_id, media_type, trakt_id, tmdb_id) VALUES (?, ?, ?, ?)",
                (list_id, db_media_type, None, tmdb_id_str)
            )

        for db_media_type, tmdb_id_str in to_remove:
            cursor.execute(
                "DELETE FROM list_items WHERE list_id = ? AND media_type = ? AND tmdb_id = ?",
                (list_id, db_media_type, tmdb_id_str)
            )

        movie_count = sum(1 for mt, _ in incoming_ordered if mt == "movie")
        show_count = sum(1 for mt, _ in incoming_ordered if mt == "show")
        ts = last_checked_ts or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
        cursor.execute(
            "UPDATE lists SET item_count_movies = ?, item_count_shows = ?, last_checked = ? WHERE list_id = ?",
            (movie_count, show_count, ts, list_id)
        )

        conn.commit()

    if to_add:
        log(f"[Orac] MDBList: Added {len(to_add)} items to list_items for {list_id}", level=LOGDEBUG)
    if to_remove:
        log(f"[Orac] MDBList: Removed {len(to_remove)} stale items from list_items for {list_id}", level=LOGDEBUG)

    # Step 3: ensure metadata exists in static DBs for newly added items
    if not (to_add and (movies_static_db_path or tvshows_static_db_path)):
        return

    new_movies = [(db_mt, int(tid)) for db_mt, tid in to_add if db_mt == "movie"]
    new_shows = [(db_mt, int(tid)) for db_mt, tid in to_add if db_mt == "show"]

    # Check which movies are already in the static DB
    if new_movies and movies_static_db_path:
        tmdb_ids = [t for _, t in new_movies]
        placeholders = ",".join(["?"] * len(tmdb_ids))
        with db_connect(movies_static_db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT tmdb_id FROM movies WHERE tmdb_id IN ({placeholders})", tmdb_ids)
            already_present = {row[0] for row in cursor.fetchall()}
        missing_movies = [t for _, t in new_movies if t not in already_present]
    else:
        missing_movies = []

    if new_shows and tvshows_static_db_path:
        tmdb_ids = [t for _, t in new_shows]
        placeholders = ",".join(["?"] * len(tmdb_ids))
        with db_connect(tvshows_static_db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT show_tmdb_id FROM shows WHERE show_tmdb_id IN ({placeholders})", tmdb_ids)
            already_present = {row[0] for row in cursor.fetchall()}
        missing_shows = [t for _, t in new_shows if t not in already_present]
    else:
        missing_shows = []

    if not missing_movies and not missing_shows:
        return

    log(f"[Orac] MDBList: Fetching metadata for {len(missing_movies)} movies and {len(missing_shows)} shows", level=LOGINFO)

    # Fetch missing movie metadata via Trakt (search by TMDB ID), falling back to TMDB-only placeholder
    def _add_movie_by_tmdb(tmdb_id):
        try:
            movie_data = None
            if trakt_handler:
                resp = trakt_handler._get(f"/search/tmdb/{tmdb_id}?type=movie&extended=full")
                if resp and resp.status_code == 200:
                    results = resp.json()
                    if results:
                        movie_data = results[0].get("movie")
            if not movie_data:
                if not tmdb_handler:
                    return
                movie_data = {"ids": {"trakt": -tmdb_id, "tmdb": tmdb_id}, "title": f"Movie {tmdb_id}"}
            from resources.lib.trakt_list_sync import add_movie
            media_id = {"trakt": movie_data["ids"]["trakt"], "tmdb": tmdb_id}
            with sqlite3.connect(movies_static_db_path, timeout=15) as s_conn, \
                 sqlite3.connect(movies_dynamic_db_path, timeout=15) as d_conn:
                s_cur = s_conn.cursor()
                d_cur = d_conn.cursor()
                add_movie(s_cur, d_cur, movie_data, media_id, tmdb_handler)
                s_conn.commit()
                d_conn.commit()
        except Exception as e:
            log(f"[Orac] MDBList: Failed to add movie tmdb_id={tmdb_id}: {e}", level=LOGWARNING)

    def _add_show_by_tmdb(tmdb_id):
        try:
            show_data = None
            if trakt_handler:
                resp = trakt_handler._get(f"/search/tmdb/{tmdb_id}?type=show&extended=full")
                if resp and resp.status_code == 200:
                    results = resp.json()
                    if results:
                        show_data = results[0].get("show")
            if not show_data:
                if not tmdb_handler:
                    return
                show_data = {"ids": {"trakt": -tmdb_id, "tmdb": tmdb_id}, "title": f"Show {tmdb_id}"}
            from resources.lib.db_utils import add_tvshow
            media_id = {"trakt": show_data["ids"]["trakt"], "tmdb": tmdb_id}
            with sqlite3.connect(tvshows_static_db_path, timeout=15) as s_conn, \
                 sqlite3.connect(trakt_update_queue_path, timeout=15) as q_conn:
                s_cur = s_conn.cursor()
                q_cur = q_conn.cursor()
                add_tvshow(s_cur, None, q_cur, media_id, trakt_handler, tmdb_handler, show_data)
                s_conn.commit()
                q_conn.commit()
        except Exception as e:
            log(f"[Orac] MDBList: Failed to add show tmdb_id={tmdb_id}: {e}", level=LOGWARNING)

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = []
        for tmdb_id in missing_movies:
            futures.append(executor.submit(_add_movie_by_tmdb, tmdb_id))
        for tmdb_id in missing_shows:
            futures.append(executor.submit(_add_show_by_tmdb, tmdb_id))
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                log(f"[Orac] MDBList: metadata fetch thread error: {e}", level=LOGWARNING)


def _resolve_initial_counts(mediatype, total_items, existing_row):
    total = int(total_items or 0)
    if mediatype == "movie":
        return total, 0
    if mediatype == "show":
        return 0, total
    if existing_row and total > 0:
        prev_sum = (existing_row["item_count_movies"] or 0) + (existing_row["item_count_shows"] or 0)
        if prev_sum == total:
            return existing_row["item_count_movies"], existing_row["item_count_shows"]
    return total, 0


def _normalize_add_to_library(val):
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, int):
        return 1 if val else 0
    return 1 if str(val).strip().lower() in ("1", "true") else 0


async def mdblist_list_sync_task(config_db_path, lists_db_path,
                                  movies_static_db_path=None, movies_dynamic_db_path=None,
                                  tvshows_static_db_path=None, tvshows_dynamic_db_path=None,
                                  trakt_update_queue_path=None, trakt_handler=None, tmdb_handler=None):
    api_key = get_mdblist_api_key(config_db_path)
    if not api_key:
        log("[Orac] Missing or empty MDBList API key. Skipping MDBList sync.", level=LOGINFO)
        return

    try:
        # Fetch MDBList metadata across own, liked, external, and watchlist sources
        mdblist_data = await asyncio.to_thread(fetch_mdblist_lists, config_db_path)
        mdblist_liked_data = await asyncio.to_thread(fetch_mdblist_liked_lists, config_db_path)
        mdblist_external_data = await asyncio.to_thread(fetch_mdblist_external_lists, config_db_path)
        mdblist_watchlist_data = await asyncio.to_thread(fetch_mdblist_watchlist, config_db_path, api_key)

        with db_connect(lists_db_path) as conn:
            cursor = conn.cursor()

            # Fetch existing MDBList metadata & library flags so user toggles and last_checked are preserved
            existing_lists = {}
            cursor.execute(
                "SELECT list_id, add_to_library, last_checked, item_count_movies, item_count_shows "
                "FROM lists WHERE source = 'mdblist'"
            )
            for row in cursor.fetchall():
                existing_lists[row[0]] = {
                    "add_to_library": _normalize_add_to_library(row[1]),
                    "last_checked": row[2] or "",
                    "item_count_movies": row[3] or 0,
                    "item_count_shows": row[4] or 0,
                }

            cursor.execute(
                """
                SELECT li.list_id, COUNT(*)
                FROM list_items li
                JOIN lists l ON li.list_id = l.list_id
                WHERE l.source = 'mdblist'
                GROUP BY li.list_id
                """
            )
            existing_item_counts = {row[0]: row[1] for row in cursor.fetchall()}

            config_username = get_config_value("mdblist.user", config_db_path)
            if not config_username or config_username == "empty_setting":
                config_username = None

            seen_list_ids = set()
            lists_to_sync_items = []  # (list_id, numeric_id_or_None, kind, remote_updated, expected_total)
            lists_to_cleanup = []

            upsert_sql = """
                INSERT INTO lists
                (list_id, source, user, owned_by_user, slug, name, description, last_checked, item_count_movies, item_count_shows, add_to_library)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(list_id) DO UPDATE SET
                    source = excluded.source,
                    user = excluded.user,
                    owned_by_user = excluded.owned_by_user,
                    slug = excluded.slug,
                    name = excluded.name,
                    description = excluded.description,
                    item_count_movies = excluded.item_count_movies,
                    item_count_shows = excluded.item_count_shows
            """

            if mdblist_data:
                for lst in mdblist_data:
                    numeric_id = lst.get("id")
                    if not numeric_id:
                        continue
                    list_id = f"mdblist:{numeric_id}"
                    seen_list_ids.add(list_id)
                    existing_row = existing_lists.get(list_id)
                    user_name = config_username or lst.get("user_name") or "mdblist_user"
                    slug = lst.get("slug") or str(numeric_id)
                    name = lst.get("name") or f"MDBList {numeric_id}"
                    description = lst.get("description") or ""
                    total_items = int(lst.get("items") or 0)
                    item_count_movies, item_count_shows = _resolve_initial_counts(
                        lst.get("mediatype"), total_items, existing_row
                    )
                    add_to_library = existing_row["add_to_library"] if existing_row else 1
                    remote_updated = lst.get("last_updated_at") or lst.get("updated_at") or ""

                    cursor.execute(
                        upsert_sql,
                        (
                            list_id, "mdblist", user_name, 1, slug, name, description,
                            "1970-01-01T00:00:00.000Z", item_count_movies, item_count_shows, add_to_library,
                        ),
                    )

                    if add_to_library == 1:
                        lists_to_sync_items.append((list_id, numeric_id, "regular", remote_updated, total_items))
                    else:
                        lists_to_cleanup.append(list_id)

            if mdblist_liked_data:
                for lst in mdblist_liked_data:
                    numeric_id = lst.get("id")
                    if not numeric_id:
                        continue
                    list_id = f"mdblist:{numeric_id}"
                    if list_id in seen_list_ids:
                        continue
                    seen_list_ids.add(list_id)
                    existing_row = existing_lists.get(list_id)
                    user_name = lst.get("user_name") or "mdblist_user"
                    slug = lst.get("slug") or str(numeric_id)
                    name = lst.get("name") or f"MDBList {numeric_id}"
                    description = lst.get("description") or ""
                    total_items = int(lst.get("items") or 0)
                    item_count_movies, item_count_shows = _resolve_initial_counts(
                        lst.get("mediatype"), total_items, existing_row
                    )
                    add_to_library = existing_row["add_to_library"] if existing_row else 0
                    remote_updated = lst.get("last_updated_at") or lst.get("updated_at") or ""

                    cursor.execute(
                        upsert_sql,
                        (
                            list_id, "mdblist", user_name, 0, slug, name, description,
                            "1970-01-01T00:00:00.000Z", item_count_movies, item_count_shows, add_to_library,
                        ),
                    )

                    if add_to_library == 1:
                        lists_to_sync_items.append((list_id, numeric_id, "liked", remote_updated, total_items))
                    else:
                        lists_to_cleanup.append(list_id)

            if mdblist_external_data:
                for lst in mdblist_external_data:
                    numeric_id = lst.get("id")
                    if not numeric_id:
                        continue
                    list_id = f"mdblist:external:{numeric_id}"
                    seen_list_ids.add(list_id)
                    existing_row = existing_lists.get(list_id)
                    user_name = lst.get("user_name") or config_username or "mdblist_user"
                    name = lst.get("name") or f"MDBList External {numeric_id}"
                    slug = (
                        lst.get("slug")
                        or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
                        or f"external-{numeric_id}"
                    )
                    description = lst.get("url") or lst.get("description") or ""
                    item_count_movies = int(lst.get("movies") or 0)
                    item_count_shows = int(lst.get("shows") or 0)
                    total_items = int(lst.get("items") or (item_count_movies + item_count_shows))
                    if item_count_movies == 0 and item_count_shows == 0 and total_items > 0:
                        item_count_movies, item_count_shows = _resolve_initial_counts(
                            lst.get("mediatype"), total_items, existing_row
                        )
                    add_to_library = existing_row["add_to_library"] if existing_row else 0
                    remote_updated = lst.get("updated") or lst.get("last_updated_at") or ""

                    cursor.execute(
                        upsert_sql,
                        (
                            list_id, "mdblist", user_name, 0, slug, name, description,
                            "1970-01-01T00:00:00.000Z", item_count_movies, item_count_shows, add_to_library,
                        ),
                    )

                    if add_to_library == 1:
                        lists_to_sync_items.append((list_id, numeric_id, "external", remote_updated, total_items))
                    else:
                        lists_to_cleanup.append(list_id)

            if mdblist_watchlist_data:
                list_id = "mdblist:watchlist"
                seen_list_ids.add(list_id)
                existing_row = existing_lists.get(list_id)
                user_name = config_username or mdblist_watchlist_data.get("user_name") or "mdblist_user"
                slug = "mdblist-watchlist"
                name = "MDBList Watchlist"
                description = "Plan to Watch on MDBList"
                movies = mdblist_watchlist_data.get("movies", [])
                shows = mdblist_watchlist_data.get("shows", [])
                item_count_movies = len(movies)
                item_count_shows = len(shows)
                total_items = item_count_movies + item_count_shows
                add_to_library = existing_row["add_to_library"] if existing_row else 1

                cursor.execute(
                    upsert_sql,
                    (
                        list_id, "mdblist", user_name, 1, slug, name, description,
                        "1970-01-01T00:00:00.000Z", item_count_movies, item_count_shows, add_to_library,
                    ),
                )

                if add_to_library == 1:
                    lists_to_sync_items.append((list_id, None, "watchlist", "", total_items))
                else:
                    lists_to_cleanup.append(list_id)

            for cleanup_id in lists_to_cleanup:
                cursor.execute("DELETE FROM list_items WHERE list_id = ?", (cleanup_id,))

            # Remove stale MDBList lists only when all list-discovery fetches succeeded
            if mdblist_data is not None and mdblist_liked_data is not None and mdblist_external_data is not None:
                for existing_id in existing_lists:
                    if existing_id == "mdblist:watchlist" and mdblist_watchlist_data is None:
                        continue
                    if existing_id not in seen_list_ids:
                        log(f"[Orac] Removing deleted/unliked MDBList list from local DB: {existing_id}", level=LOGINFO)
                        cursor.execute("DELETE FROM list_items WHERE list_id = ?", (existing_id,))
                        cursor.execute("DELETE FROM lists WHERE list_id = ?", (existing_id,))

            conn.commit()

        count = len(seen_list_ids)
        log(f"[Orac] **SYNC** Updated {count} MDBList list metadata entries", level=LOGINFO)

        # --- Phase 2: Sync list *items* into list_items (only for add_to_library == 1) ---
        can_sync_items = bool(
            movies_static_db_path and movies_dynamic_db_path and
            tvshows_static_db_path and tvshows_dynamic_db_path and
            trakt_update_queue_path
        )

        if not can_sync_items:
            log("[Orac] MDBList: Skipping list item sync (static DB paths not provided).", level=LOGDEBUG)
            return

        total_items_synced = 0
        for list_id, numeric_id, kind, remote_updated, expected_total in lists_to_sync_items:
            try:
                existing_row = existing_lists.get(list_id)
                existing_last_checked = existing_row["last_checked"] if existing_row else ""
                existing_counts_sum = (
                    (existing_row["item_count_movies"] + existing_row["item_count_shows"])
                    if existing_row else -1
                )
                existing_db_item_count = existing_item_counts.get(list_id, 0)

                if (
                    kind != "watchlist"
                    and remote_updated
                    and existing_last_checked
                    and existing_last_checked != "1970-01-01T00:00:00.000Z"
                    and remote_updated <= existing_last_checked
                    and existing_counts_sum == expected_total
                    and existing_db_item_count == expected_total
                ):
                    log(
                        f"[Orac] MDBList list {list_id} unchanged since {existing_last_checked} — skipping item sync.",
                        level=LOGDEBUG,
                    )
                    continue

                if kind == "watchlist":
                    raw_items = await asyncio.to_thread(fetch_mdblist_watchlist_items, api_key)
                elif kind == "external":
                    raw_items = await asyncio.to_thread(fetch_mdblist_list_items, numeric_id, api_key, True)
                else:
                    raw_items = await asyncio.to_thread(fetch_mdblist_list_items, numeric_id, api_key, False)

                if raw_items is None:
                    log(f"[Orac] MDBList: Skipping item sync for {list_id} due to fetch error.", level=LOGWARNING)
                    continue

                normalised = _normalise_mdblist_items(raw_items)
                log(f"[Orac] MDBList: Syncing {len(normalised)} items for list {list_id}", level=LOGDEBUG)

                last_checked_ts = remote_updated or datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
                await asyncio.to_thread(
                    _sync_items_to_list_items,
                    list_id, normalised, lists_db_path,
                    movies_static_db_path, movies_dynamic_db_path,
                    tvshows_static_db_path, tvshows_dynamic_db_path,
                    trakt_update_queue_path, trakt_handler, tmdb_handler,
                    last_checked_ts,
                )
                total_items_synced += len(normalised)

            except Exception as e:
                log(f"[Orac] MDBList: Error syncing items for list {list_id}: {e}", level=LOGERROR)
                import traceback
                log(traceback.format_exc(), level=LOGERROR)

        log(
            f"[Orac] **SYNC** MDBList item sync complete. Processed {total_items_synced} items across {len(lists_to_sync_items)} lists.",
            level=LOGINFO,
        )

    except Exception as e:
        log(f"[Orac] Error in MDBList list sync task: {e}", level=LOGERROR)
        import traceback
        log(traceback.format_exc(), level=LOGERROR)
