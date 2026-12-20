import sqlite3
from resources.lib.db_utils import db_connect
from resources.lib.log_utils import log, LOGDEBUG, LOGERROR, LOGINFO, LOGWARNING

def _is_simkl_entry(entry):
    if not isinstance(entry, dict):
        return False
    src = (entry.get('source') or '').strip().lower()
    usr = (entry.get('user') or '').strip().lower()
    owner = (entry.get('owner') or '').strip().lower()
    lid = str(entry.get('list_id') or '').strip().lower()
    return src == 'simkl' or usr == 'simkl' or owner == 'simkl' or lid.startswith('simkl:')


def _filter_unauthorized_simkl(lists, config_db_path):
    if not config_db_path or not lists:
        return lists
    from resources.lib.config_handler import is_simkl_authorized
    if is_simkl_authorized(config_db_path):
        return lists
    return [item for item in lists if not _is_simkl_entry(item)]


def get_all_lists(db_path, ext_indexes_db_path=None, exclude_empty=False, config_db_path=None):
    list_name = None  # Not used in current implementation
    item_type = 'all'
    my_lists = get_my_lists(db_path, list_name, item_type, ext_indexes_db_path, exclude_empty=exclude_empty, config_db_path=config_db_path)
    generic_lists = get_generic_lists(db_path, list_name, item_type, ext_indexes_db_path, config_db_path=config_db_path)
    all_lists = my_lists + generic_lists
    log(f"[Orac] Total lists found: {len(all_lists)}", level=LOGDEBUG)
    return all_lists

def _norm_ext_media_type(raw):
    m = str(raw or '').strip().lower()
    return 'tvshow' if m in ('show', 'tvshow', 'tv') else 'movie'


def get_my_lists(db_path, list_name, item_type, ext_indexes_db_path=None, exclude_empty=False, config_db_path=None):
    formatted_lists = []
    ext_entries = []
    ext_by_slug = {}

    if ext_indexes_db_path:
        try:
            with db_connect(ext_indexes_db_path) as ext_conn:
                ext_conn.row_factory = sqlite3.Row
                ext_cursor = ext_conn.cursor()
                ext_cursor.execute("SELECT id, media_type, parameters, add_to_library FROM external_indexes ORDER BY id")
                for ext_row in ext_cursor.fetchall():
                    ext_id = ext_row['id'] or ''
                    if not ext_id:
                        continue
                    slug = ext_id.lower().replace(' ', '-').replace('_', '-')
                    norm_type = _norm_ext_media_type(ext_row['media_type'])
                    entry = {
                        'id': ext_id,
                        'slug': slug,
                        'item_type': norm_type,
                        'add_to_library': 1 if ext_row['add_to_library'] else 0,
                    }
                    ext_entries.append(entry)
                    ext_by_slug.setdefault(slug, []).append(entry)
        except Exception as e:
            log(f"[Orac] Error reading external indexes into my lists: {e}", level=LOGERROR)

    conn = db_connect(db_path)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Base condition: owned_by_user = 1 OR user NOT IN ('trakt', 'tmdb', 'simkl', 'punchplay') OR it's an external index added to library
    base_condition = "(owned_by_user = 1 OR user NOT IN ('trakt', 'tmdb', 'simkl', 'punchplay') OR (list_id LIKE 'tmdb:index:%' AND add_to_library = 1))"

    
    # If exclude_empty is True, we only require item_count > 0.
    # If exclude_empty is False (default), we include lists owned by user even if empty.
    
    if item_type == 'movie':
        count_check = "item_count_movies > 0" if exclude_empty else "(item_count_movies > 0 OR owned_by_user = 1)"
        query = f"SELECT list_id, name, user, source, slug, add_to_library, item_count_movies AS item_count FROM lists WHERE {count_check} AND {base_condition}"
        cursor.execute(query)
    elif item_type == 'tvshow':
        count_check = "item_count_shows > 0" if exclude_empty else "(item_count_shows > 0 OR owned_by_user = 1)"
        query = f"SELECT list_id, name, user, source, slug, add_to_library, item_count_shows AS item_count FROM lists WHERE {count_check} AND {base_condition}"
        cursor.execute(query)
    elif item_type == 'all':
        # logic for 'all' typically doesn't check counts strictly unless we want to hide empty ones entirely?
        # Existing logic: WHERE user NOT IN ... (no count check at all)
        if exclude_empty:
             query = f"SELECT list_id, name, user, source, slug, add_to_library, item_count_movies + item_count_shows AS item_count FROM lists WHERE (item_count_movies + item_count_shows > 0) AND {base_condition}"
        else:
             query = f"SELECT list_id, name, user, source, slug, add_to_library, item_count_movies + item_count_shows AS item_count FROM lists WHERE {base_condition}"
        cursor.execute(query)
    else:
         # Default/Catch-all
        count_check = "(item_count_movies + item_count_shows > 0)" if exclude_empty else "(item_count_movies + item_count_shows > 0 OR owned_by_user = 1)"
        query = f"SELECT list_id, name, user, source, slug, add_to_library, item_count_movies + item_count_shows AS item_count FROM lists WHERE {count_check} AND {base_condition}"
        cursor.execute(query)
    rows = cursor.fetchall()

    seen_ext_keys = set()
    for row in rows:
        user_display = row['user']
        entry_dict = {
            'list_id': row['list_id'],
            'name': row['name'],
            'user': user_display,
            'owner': row['user'],
            'source': row['source'],
            'slug': row['slug'],
            'item_count': row['item_count'],
            'add_to_library': row['add_to_library']
        }

        if row['list_id'] and row['list_id'].startswith('tmdb:index:'):
            entry_dict['user'] = 'External Index'
            idx_slug = (row['slug'] or row['list_id'].replace('tmdb:index:', '')).lower()
            if ext_indexes_db_path:
                matches = ext_by_slug.get(idx_slug) or []
                if not matches:
                    # Skip orphaned lists_cache row no longer present in ext_indexes.db
                    continue
                if item_type in ('movie', 'tvshow'):
                    ext_match = next((m for m in matches if m['item_type'] == item_type), None)
                    if not ext_match:
                        continue
                else:
                    ext_match = matches[0]
                if exclude_empty and not ext_match['add_to_library']:
                    continue
                entry_dict['item_type'] = ext_match['item_type']
                entry_dict['add_to_library'] = ext_match['add_to_library']
                seen_ext_keys.add((idx_slug, ext_match['item_type']))

        formatted_lists.append(entry_dict)

    conn.close()

    if ext_entries:
        for ext_entry in ext_entries:
            if exclude_empty and not ext_entry['add_to_library']:
                continue
            if item_type == 'movie' and ext_entry['item_type'] != 'movie':
                continue
            if item_type == 'tvshow' and ext_entry['item_type'] != 'tvshow':
                continue
            key = (ext_entry['slug'], ext_entry['item_type'])
            if key in seen_ext_keys:
                continue
            formatted_lists.append({
                'list_id': f"tmdb:index:{ext_entry['slug']}",
                'name': ext_entry['id'],
                'user': 'External Index',
                'owner': 'tmdb',
                'source': 'tmdb',
                'slug': ext_entry['slug'],
                'item_type': ext_entry['item_type'],
                'item_count': 0,
                'add_to_library': ext_entry['add_to_library'],
            })
            seen_ext_keys.add(key)

    formatted_lists = _filter_unauthorized_simkl(formatted_lists, config_db_path)
    log(f"[Orac] Found {len(formatted_lists)} my lists", level=LOGDEBUG)
    return formatted_lists

def _get_generic_list_media_type(source, slug):
    """Returns canonical 'movie' or 'show' for known generic lists, else None."""
    src = (source or '').strip().lower()
    slg = (slug or '').strip()
    if not slg:
        return None
    mtype = None
    try:
        if src == 'trakt':
            from resources.lib.trakt_lists import TRAKT_GENERIC_LISTS
            mtype = (TRAKT_GENERIC_LISTS.get(slg) or {}).get('media_type')
        elif src == 'tmdb':
            from resources.lib.tmdb_lists import TMDB_GENERIC_LISTS
            mtype = next((item.get('type') for item in TMDB_GENERIC_LISTS if item.get('slug') == slg), None)
        elif src == 'simkl':
            from resources.lib.simkl_lists import SIMKL_GENERIC_LISTS
            mtype = next((item.get('type') for item in SIMKL_GENERIC_LISTS if item.get('slug') == slg), None)
        elif src == 'punchplay':
            from resources.lib.punchplay_lists import PUNCHPLAY_GENERIC_LISTS
            mtype = next((item.get('type') for item in PUNCHPLAY_GENERIC_LISTS if item.get('slug') == slg), None)
    except Exception as exc:
        log(f"[Orac] Error resolving generic list media type for {src}/{slg}: {exc}", level=LOGDEBUG)
        return None

    if not mtype:
        return None
    mtype_norm = str(mtype).strip().lower()
    if mtype_norm == 'movie':
        return 'movie'
    if mtype_norm in ('show', 'tvshow', 'tv'):
        return 'show'
    return None


def get_generic_lists(db_path, list_name, item_type, ext_indexes_db_path=None, config_db_path=None):
    formatted_lists = []
    log(f"[Orac] Fetching generic lists of type: {item_type}", level=LOGDEBUG)
    not_ext_index_cond = "(list_id IS NULL OR list_id NOT LIKE 'tmdb:index:%')"

    with db_connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT list_id, name, user, source, slug, add_to_library, item_count_movies, item_count_shows
            FROM lists
            WHERE user IN ('trakt', 'tmdb', 'simkl', 'punchplay') AND {not_ext_index_cond}
        """)
        rows = cursor.fetchall()

    norm_item_type = (item_type or '').strip().lower()
    for row in rows:
        movies_cnt = row['item_count_movies'] or 0
        shows_cnt = row['item_count_shows'] or 0
        row_source = row['source'] or row['user']
        canonical_type = _get_generic_list_media_type(row_source, row['slug'])

        if norm_item_type == 'movie':
            if not (movies_cnt > 0 or canonical_type == 'movie'):
                continue
            item_count = movies_cnt
        elif norm_item_type == 'tvshow':
            if not (shows_cnt > 0 or canonical_type == 'show'):
                continue
            item_count = shows_cnt
        elif norm_item_type == 'all':
            item_count = movies_cnt + shows_cnt
        else:
            if not ((movies_cnt + shows_cnt) > 0 or canonical_type is not None):
                continue
            item_count = movies_cnt + shows_cnt

        formatted_lists.append({
            'list_id': row['list_id'],
            'name': row['name'],
            'user': row['user'],
            'owner': row['user'],
            'source': row['source'],
            'slug': row['slug'],
            'item_count': item_count,
            'add_to_library': row['add_to_library']
        })

    formatted_lists = _filter_unauthorized_simkl(formatted_lists, config_db_path)
    log(f"[Orac] Found {len(formatted_lists)} generic lists", level=LOGDEBUG)
    return formatted_lists

def _lookup_trakt_id_str(norm_type, tmdb_id, movies_static_db_path, tvshows_static_db_path):
    """Resolves trakt_id as string ('0' if missing) for matching list_items."""
    trakt_id = None
    try:
        if norm_type == 'movie':
            with db_connect(movies_static_db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT trakt_id FROM movies WHERE tmdb_id = ?", (tmdb_id,))
                row = cursor.fetchone()
                if row:
                    trakt_id = row[0]
        else:
            with db_connect(tvshows_static_db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT show_trakt_id FROM shows WHERE show_tmdb_id = ?", (tmdb_id,))
                row = cursor.fetchone()
                if row:
                    trakt_id = row[0]
    except Exception as e:
        log(f"[Orac] Error getting trakt_id for tmdb_id {tmdb_id}: {e}", level=LOGERROR)
    return str(trakt_id) if trakt_id else '0'


def _lists_has_column(cursor, column_name):
    """Returns True if the lists table contains column_name."""
    cursor.execute("PRAGMA table_info(lists)")
    return any(row[1] == column_name for row in cursor.fetchall())


def get_add_options(db_path, item_type, tmdb_id, movies_static_db_path, tvshows_static_db_path, username=None, tmdb_handler=None, config_db_path=None):
    """
    Get lists that a given item can be added to.
    This includes all personal lists that do not already contain the item,
    filtered for single-type compatibility (e.g. Simkl movie/tv custom lists).
    """
    if not tmdb_id:
        log("[Orac] get_add_options called without a tmdb_id.", level=LOGERROR)
        return []

    norm_type = 'movie' if str(item_type).lower() == 'movie' else 'tvshow'
    db_media_type = 'movie' if norm_type == 'movie' else 'show'
    tmdb_id_str = str(tmdb_id)
    trakt_id_str = _lookup_trakt_id_str(norm_type, tmdb_id, movies_static_db_path, tvshows_static_db_path)

    # Step 2: Get all personal lists that do NOT contain this item (matched by tmdb_id or trakt_id)
    formatted_lists = []
    try:
        with db_connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            media_col = "media_type" if _lists_has_column(cursor, "media_type") else "NULL AS media_type"

            cursor.execute(f"""
                SELECT list_id, name, user, slug, source, {media_col}, item_count_movies + item_count_shows AS item_count
                FROM lists
                WHERE owned_by_user = 1 AND list_id NOT IN (
                    SELECT list_id FROM list_items
                    WHERE media_type = ? AND (tmdb_id = ? OR (? != '0' AND trakt_id = ?))
                )
            """, (db_media_type, tmdb_id_str, trakt_id_str, trakt_id_str))

            rows = cursor.fetchall()
            for row in rows:
                d = dict(row)
                slug_val = (d.get('slug') or '').lower()
                if norm_type == 'movie' and slug_val == 'collection-tvshows':
                    continue
                if norm_type == 'tvshow' and slug_val == 'collection-movies':
                    continue
                list_mt = (d.get('media_type') or '').lower()
                if norm_type == 'movie' and list_mt in ('show', 'tv', 'tvshow', 'shows'):
                    continue
                if norm_type == 'tvshow' and list_mt in ('movie', 'movies'):
                    continue
                formatted_lists.append(d)
    except Exception as e:
        log(f"[Orac] Error getting add options: {e}", level=LOGERROR)
        return []

    # For trakt lists, check number of items as free Trakt custom lists have a 100-item limit
    valid_trakt_lists = []
    if formatted_lists:
        for lst in formatted_lists:
            if lst['source'] == 'trakt' and lst.get('slug') not in ('watchlist', 'favorites', 'collection-movies', 'collection-tvshows'):
                if lst['item_count'] < 100:
                    valid_trakt_lists.append(lst)
            else:
                valid_trakt_lists.append(lst)

    formatted_lists = _filter_unauthorized_simkl(valid_trakt_lists, config_db_path)

    log(f"[Orac] Found {len(formatted_lists)} lists to add item (tmdb={tmdb_id_str}, trakt={trakt_id_str}) to.", level=LOGDEBUG)
    return formatted_lists

def get_remove_options(db_path, item_type, tmdb_id, movies_static_db_path, tvshows_static_db_path, username=None, tmdb_handler=None, config_db_path=None):
    """
    Get lists that a given item can be removed from.
    This includes all personal lists that already contain the item.
    """
    if not tmdb_id:
        log("[Orac] get_remove_options called without a tmdb_id.", level=LOGERROR)
        return []

    norm_type = 'movie' if str(item_type).lower() == 'movie' else 'tvshow'
    db_media_type = 'movie' if norm_type == 'movie' else 'show'
    tmdb_id_str = str(tmdb_id)
    trakt_id_str = _lookup_trakt_id_str(norm_type, tmdb_id, movies_static_db_path, tvshows_static_db_path)

    # Step 2: Get all personal lists that contain this item (matched by tmdb_id or trakt_id)
    formatted_lists = []
    try:
        with db_connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            media_col = "media_type" if _lists_has_column(cursor, "media_type") else "NULL AS media_type"

            cursor.execute(f"""
                SELECT list_id, name, user, slug, source, {media_col}, item_count_movies + item_count_shows AS item_count
                FROM lists
                WHERE owned_by_user = 1 AND list_id IN (
                    SELECT list_id FROM list_items
                    WHERE media_type = ? AND (tmdb_id = ? OR (? != '0' AND trakt_id = ?))
                )
            """, (db_media_type, tmdb_id_str, trakt_id_str, trakt_id_str))

            rows = cursor.fetchall()
            for row in rows:
                formatted_lists.append(dict(row))
    except Exception as e:
        log(f"[Orac] Error getting remove options: {e}", level=LOGERROR)
        return []
    formatted_lists = _filter_unauthorized_simkl(formatted_lists, config_db_path)
    log(f"[Orac] Found {len(formatted_lists)} lists to remove item (tmdb={tmdb_id_str}, trakt={trakt_id_str}) from.", level=LOGDEBUG)
    return formatted_lists

def update_list_library_status(params, db_path, ext_indexes_db_path=None):
    user = params.get('user')
    slug = params.get('slug')
    source = params.get('source')
    update = params.get('update')
    list_id = params.get('list_id') or None
    list_name = params.get('list_name')

    if (not list_id and (not slug or not user)) or update is None:
        log("[Orac] Missing parameters for update_list_library_status.", level=LOGERROR)
        return False
    
    add_to_library = 1 if update == 'Add' else 0

    if ext_indexes_db_path and (slug or list_name):
        try:
            slug_key = (slug or '').lower()
            name_key = list_name or slug or ''
            req_item_type = str(params.get('item_type') or '').strip().lower()
            with db_connect(ext_indexes_db_path) as ext_conn:
                ext_cursor = ext_conn.cursor()
                updated_ext = 0
                if req_item_type in ('movie', 'tvshow', 'show', 'tv'):
                    if req_item_type == 'movie':
                        ext_cursor.execute(
                            """
                            UPDATE external_indexes
                            SET add_to_library = ?
                            WHERE (LOWER(REPLACE(REPLACE(id, ' ', '-'), '_', '-')) = ? OR LOWER(id) = LOWER(?))
                              AND media_type = 'movie'
                            """,
                            (add_to_library, slug_key, name_key),
                        )
                    else:
                        ext_cursor.execute(
                            """
                            UPDATE external_indexes
                            SET add_to_library = ?
                            WHERE (LOWER(REPLACE(REPLACE(id, ' ', '-'), '_', '-')) = ? OR LOWER(id) = LOWER(?))
                              AND media_type IN ('show', 'tvshow', 'tv')
                            """,
                            (add_to_library, slug_key, name_key),
                        )
                    updated_ext = ext_cursor.rowcount
                if updated_ext == 0:
                    ext_cursor.execute(
                        """
                        UPDATE external_indexes
                        SET add_to_library = ?
                        WHERE LOWER(REPLACE(REPLACE(id, ' ', '-'), '_', '-')) = ? OR LOWER(id) = LOWER(?)
                        """,
                        (add_to_library, slug_key, name_key),
                    )
                ext_conn.commit()
        except Exception as e:
            log(f"[Orac] Error updating add_to_library in external_indexes: {e}", level=LOGERROR)
    
    # Always resolve list_id from DB because we moved to a Source:Type:Identifier schema
    # and we can't reconstruct it reliably from just user + slug.
    def _pick_row(rows):
        if not rows:
            return None
        if len(rows) == 1:
            return rows[0][0]
        if list_name:
            for r_id, r_name in rows:
                if r_name == list_name:
                    return r_id
            for r_id, r_name in rows:
                if (r_name or '').lower() == list_name.lower():
                    return r_id
        log(f"[Orac] Ambiguous slug '{slug}' with {len(rows)} matches. Defaulting to {rows[0][0]}", level=LOGWARNING)
        return rows[0][0]

    if list_id:
        try:
            with db_connect(db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT list_id FROM lists WHERE list_id = ?", (list_id,))
                if not cursor.fetchone() and not str(list_id).startswith('tmdb:index:'):
                    list_id = None
        except Exception as e:
            log(f"[Orac] Error verifying list_id '{list_id}': {e}", level=LOGERROR)

    if not list_id:
        try:
            with db_connect(db_path) as conn:
                cursor = conn.cursor()

                # 1. Try slug + source + user (most specific)
                if slug and source and user:
                    cursor.execute(
                        "SELECT list_id, name FROM lists WHERE slug = ? AND LOWER(source) = LOWER(?) AND LOWER(user) = LOWER(?)",
                        (slug, source, user)
                    )
                    list_id = _pick_row(cursor.fetchall())

                # 2. Try slug + user (case-insensitive)
                if not list_id and slug and user:
                    cursor.execute(
                        "SELECT list_id, name FROM lists WHERE slug = ? AND LOWER(user) = LOWER(?)",
                        (slug, user)
                    )
                    list_id = _pick_row(cursor.fetchall())

                # 3. Try slug + source
                if not list_id and slug and source:
                    cursor.execute(
                        "SELECT list_id, name FROM lists WHERE slug = ? AND LOWER(source) = LOWER(?)",
                        (slug, source)
                    )
                    list_id = _pick_row(cursor.fetchall())

                # 4. Try exact slug match (disambiguated by name if needed)
                if not list_id and slug:
                    cursor.execute("SELECT list_id, name FROM lists WHERE slug = ?", (slug,))
                    list_id = _pick_row(cursor.fetchall())
                
                # 5. Try calculated slug (for external indexes or rough matches) if no match yet
                if not list_id and slug:
                    simple_slug = slug.lower().replace(' ', '-')
                    cursor.execute("SELECT list_id, name FROM lists WHERE slug = ?", (simple_slug,))
                    list_id = _pick_row(cursor.fetchall())
                
                # 6. Try name match (case-insensitive)
                if not list_id and slug:
                    cursor.execute("SELECT list_id, name FROM lists WHERE name = ? COLLATE NOCASE", (slug,))
                    list_id = _pick_row(cursor.fetchall())

        except Exception as e:
            log(f"[Orac] Error resolving list_id for slug '{slug}': {e}", level=LOGERROR)

    if list_id:
        log(f"[Orac] Resolved list '{slug}' to list_id: {list_id}", level=LOGDEBUG)
    else:
        log(f"[Orac] Could not resolve list '{slug}' to a local list_id. Falling back to legacy construction.", level=LOGWARNING)
        list_id = f"{user}:{slug}"

    params['resolved_list_id'] = list_id

    try:
        with db_connect(db_path) as conn:
            cursor = conn.cursor()
            if add_to_library == 1:
                cursor.execute(
                    "UPDATE lists SET add_to_library = ?, last_checked = '1970-01-01T00:00:00.000Z' WHERE list_id = ?",
                    (add_to_library, list_id)
                )
                if cursor.rowcount == 0 and str(list_id).startswith('tmdb:index:'):
                    idx_slug = slug or str(list_id).replace('tmdb:index:', '')
                    idx_name = list_name or idx_slug
                    cursor.execute(
                        """
                        INSERT OR REPLACE INTO lists (
                            list_id, source, user, owned_by_user, slug, name, description,
                            last_checked, item_count_movies, item_count_shows, add_to_library
                        ) VALUES (?, 'tmdb', 'tmdb', 0, ?, ?, ?, '1970-01-01T00:00:00.000Z', 0, 0, 1)
                        """,
                        (list_id, idx_slug, idx_name, f"External Index: {idx_name}"),
                    )
            else:
                cursor.execute("UPDATE lists SET add_to_library = ? WHERE list_id = ?", (add_to_library, list_id))
                cursor.execute("DELETE FROM list_items WHERE list_id = ?", (list_id,))
            conn.commit()
        log(f"[Orac] Updated add_to_library status for list_id {list_id} to {add_to_library}", level=LOGINFO)
    except Exception as e:
        log(f"[Orac] Error updating add_to_library status for list_id {list_id}: {e}", level=LOGERROR)
        return False
    return True

def delete_list_locally(list_id, db_path):
    """Removes a list and all its items from the local database."""
    try:
        with db_connect(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM list_items WHERE list_id = ?", (list_id,))
            cursor.execute("DELETE FROM lists WHERE list_id = ?", (list_id,))
            conn.commit()
        log(f"[Orac] Successfully deleted list {list_id} and its items locally", level=LOGDEBUG)
        return True
    except Exception as e:
        log(f"[Orac] Error deleting list {list_id} locally: {e}", level=LOGERROR)
        return False
