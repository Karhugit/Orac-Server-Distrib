from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import math
from .log_utils import log, LOGINFO, LOGERROR
from resources.lib.date_utils import parse_date_param
import json
from .db_utils import get_discover_params_from_db

TMDB_PAGE_SIZE = 20
TMDB_MAX_PAGE = 500
DEFAULT_DISCOVER_LIMIT = 300
MAX_DISCOVER_LIMIT = 500


def _first_scalar(val):
    if isinstance(val, list):
        return val[0] if val else None
    return val


def apply_discover_noise_filters(processed_params, item_type):
    """Expands high-level release filters and applies sensible vote_count defaults."""
    raw_rf = processed_params.pop('release_filter', None)
    raw_excl = processed_params.pop('exclude_unreleased', None)
    raw_dig = processed_params.pop('digital_only', None)

    release_filter = str(_first_scalar(raw_rf) or '').strip().lower()
    exclude_unreleased = str(_first_scalar(raw_excl) or '').strip().lower()
    digital_only = str(_first_scalar(raw_dig) or '').strip().lower()
    today = datetime.now().strftime('%Y-%m-%d')

    if item_type == 'movie' and (release_filter == 'digital_only' or digital_only in ('true', '1', 'yes')):
        processed_params.setdefault('with_release_type', '4|5|6')
        processed_params.setdefault('release_date.lte', today)
    elif release_filter == 'exclude_unreleased' or exclude_unreleased in ('true', '1', 'yes'):
        if item_type == 'movie':
            processed_params.setdefault('primary_release_date.lte', today)
        elif item_type == 'tv':
            processed_params.setdefault('first_air_date.lte', today)

    if 'vote_count.gte' in processed_params:
        vc_val = str(_first_scalar(processed_params.get('vote_count.gte')) or '').strip()
        if vc_val in ('', '0'):
            processed_params.pop('vote_count.gte', None)
    else:
        sort_by = str(_first_scalar(processed_params.get('sort_by')) or '').strip().lower()
        if sort_by.startswith('vote_average.'):
            processed_params['vote_count.gte'] = '25' if item_type == 'tv' else '50'

    return processed_params



def handle_discover_request(item_type, query_params, tmdb_handler, ext_indexes_cursor, trakt_handler=None, tvshows_static_db_path=None):
    """
    Handles a discover request by forwarding it to TMDb or Trakt Calendar and formatting the response.
    """
    log(f"Discover handler received query_params: {query_params}", LOGINFO)
    if item_type not in ['tv', 'movie', 'tvshow', 'trakt', 'calendar', 'media']:
        return 400, f"Unsupported item_type for discover: {item_type}", "text/plain"

    # If item_type is 'trakt' or 'calendar', route directly to trakt calendar handler
    if item_type in ['trakt', 'calendar']:
        if trakt_handler:
            from .trakt_calendar_handler import handle_trakt_calendar_request
            return handle_trakt_calendar_request(query_params, trakt_handler, ext_indexes_cursor)
        return 500, json.dumps({'error': 'Trakt handler not available'}), "application/json"

    # TMDb API uses 'tv' for tv shows
    if item_type == 'tvshow':
        item_type = 'tv'

    processed_params = {}
    
    # First, try to get a query name from a 'name' parameter
    query_name = query_params.get('name', [None])[0]
    
    # If not found, and there's only one param, use its key as the query name
    if not query_name and len(query_params) == 1:
        query_name = list(query_params.keys())[0]

    log(f"Extracted query_name: '{query_name}'", LOGINFO)

    # Parse pagination parameters (chunk_page is 1-based batch index of size `limit`)
    raw_page = query_params.get('page', ['1'])[0]
    try:
        chunk_page = max(1, int(raw_page))
    except (TypeError, ValueError):
        chunk_page = 1

    raw_limit = query_params.get('limit', [str(DEFAULT_DISCOVER_LIMIT)])[0]
    try:
        limit = max(TMDB_PAGE_SIZE, min(MAX_DISCOVER_LIMIT, int(raw_limit)))
    except (TypeError, ValueError):
        limit = DEFAULT_DISCOVER_LIMIT

    raw_paginated = str(query_params.get('paginated', ['false'])[0]).strip().lower()
    paginated = raw_paginated in ('true', '1', 'yes')

    db_params = None
    if query_name:
        db_params = get_discover_params_from_db(ext_indexes_cursor, query_name, item_type)
        if not db_params:
            db_params = get_discover_params_from_db(ext_indexes_cursor, query_name, 'media')
        if not db_params:
            db_params = get_discover_params_from_db(ext_indexes_cursor, query_name, None)

    # If the stored index is a Trakt calendar query, delegate to trakt_calendar_handler
    if db_params and (db_params.get('source') == 'trakt' or 'preset' in db_params or 'calendar' in db_params):
        if trakt_handler:
            from .trakt_calendar_handler import handle_trakt_calendar_request
            return handle_trakt_calendar_request(query_params, trakt_handler, ext_indexes_cursor, target_media_type=item_type)
        return 500, json.dumps({'error': 'Trakt handler not available'}), "application/json" 

    if db_params:
        processed_params.update(db_params)
        log(f"Using stored discover query '{query_name}' with params: {processed_params}", LOGINFO)
        # Date parsing for params from DB
        for key, value in processed_params.items():
            if '.gte' in key or '.lte' in key:
                parsed_date = parse_date_param(value)
                if parsed_date:
                    processed_params[key] = parsed_date
    else:
        # Whitelist of valid TMDb discover parameters to avoid sending invalid ones.
        valid_tmdb_params = [
            'sort_by', 'with_genres', 'primary_release_date.gte', 'primary_release_date.lte',
            'release_date.gte', 'release_date.lte', 'with_release_type', 'region',
            'air_date.gte', 'air_date.lte', 'first_air_date.gte', 'first_air_date.lte',
            'vote_average.gte', 'vote_average.lte', 'with_keywords', 'with_original_language',
            'with_networks', 'without_genres', 'with_status',
            'with_watch_providers', 'watch_region',   # provider-filtered indexes
            'with_cast', 'with_origin_country', 'language',
            'vote_count.gte', 'include_adult', 'certification', 'certification.lte',
            'certification_country', 'release_filter', 'exclude_unreleased', 'digital_only',
        ]
        for key, value in query_params.items():
            if key in ('name', 'page', 'limit', 'paginated'):
                continue
            if key in valid_tmdb_params:
                parsed_date = parse_date_param(value)
                if parsed_date:
                    processed_params[key] = parsed_date
            else:
                # This will log any parameters that are not being passed to TMDb.
                log(f"Skipping unknown or invalid discover parameter: {key}", LOGINFO)

    apply_discover_noise_filters(processed_params, item_type)

    # Set default language to en-US if with_original_language is not specified
    if 'language' not in processed_params and 'language' not in query_params:
        processed_params['language'] = 'en-US'

    log(f"Discovering '{item_type}' with params: {processed_params}", LOGINFO)

    try:
        pages_per_batch = max(1, math.ceil(limit / TMDB_PAGE_SIZE))
        start_tmdb_page = (chunk_page - 1) * pages_per_batch + 1
        final_results = []
        tmdb_total_pages = 0
        tmdb_total_results = 0
        last_page_to_fetch = start_tmdb_page - 1

        if start_tmdb_page <= TMDB_MAX_PAGE:
            first_params = processed_params.copy()
            first_params['page'] = start_tmdb_page
            first_data = tmdb_handler.discover_media(item_type, first_params)

            if not first_data:
                log(f"Failed to fetch data from TMDb for page {start_tmdb_page}", LOGERROR)
            else:
                page_results = {start_tmdb_page: first_data.get('results') or []}
                try:
                    raw_total_pages = int(first_data.get('total_pages') or 1)
                except (TypeError, ValueError):
                    raw_total_pages = 1
                try:
                    tmdb_total_results = int(first_data.get('total_results') or 0)
                except (TypeError, ValueError):
                    tmdb_total_results = 0

                tmdb_total_pages = min(max(1, raw_total_pages), TMDB_MAX_PAGE)
                last_page_to_fetch = min(start_tmdb_page + pages_per_batch - 1, tmdb_total_pages)

                remaining_pages = list(range(start_tmdb_page + 1, last_page_to_fetch + 1))
                if remaining_pages:
                    def _fetch_page(page_num):
                        p = processed_params.copy()
                        p['page'] = page_num
                        data = tmdb_handler.discover_media(item_type, p)
                        if not data:
                            log(f"Failed to fetch data from TMDb for page {page_num}", LOGERROR)
                            return page_num, []
                        return page_num, data.get('results') or []

                    with ThreadPoolExecutor(max_workers=5) as executor:
                        for p_num, p_items in executor.map(_fetch_page, remaining_pages):
                            page_results[p_num] = p_items

                seen_ids = set()
                for p_num in range(start_tmdb_page, last_page_to_fetch + 1):
                    for item in page_results.get(p_num, []):
                        item_id = item.get('id') if isinstance(item, dict) else None
                        if item_id is not None:
                            if item_id in seen_ids:
                                continue
                            seen_ids.add(item_id)
                        final_results.append(item)
                        if len(final_results) >= limit:
                            break
                    if len(final_results) >= limit:
                        break

        # Format the results to be consistent with other handlers
        formatted_results = []
        if item_type == 'tv':
            for show in final_results:
                first_aired = show.get('first_air_date', '')
                year = int(first_aired.split('-')[0]) if first_aired else None
                formatted_results.append({
                    'tmdb_id': show.get('id'),
                    'title': show.get('name'),
                    'original_title': show.get('original_name'),
                    'year': year,
                    'premiered': first_aired,
                    'overview': show.get('overview'),
                    'poster_path': tmdb_handler._build_url(show.get('poster_path'), 'w780'),
                    'fanart_path': tmdb_handler._build_url(show.get('backdrop_path'), 'w1280'),
                    'rating': show.get('vote_average'),
                    'votes': show.get('vote_count'),
                    'genre_ids': show.get('genre_ids', [])
                })
        elif item_type == 'movie':
            for movie in final_results:
                release_date = movie.get('release_date', '')
                year = int(release_date.split('-')[0]) if release_date else None
                formatted_results.append({
                    'tmdb_id': movie.get('id'),
                    'title': movie.get('title'),
                    'original_title': movie.get('original_title'),
                    'year': year,
                    'premiered': release_date,
                    'overview': movie.get('overview'),
                    'poster_path': tmdb_handler._build_url(movie.get('poster_path'), 'w780'),
                    'fanart_path': tmdb_handler._build_url(movie.get('backdrop_path'), 'w1280'),
                    'rating': movie.get('vote_average'),
                    'votes': movie.get('vote_count'),
                    'genre_ids': movie.get('genre_ids', [])
                })

        if item_type == 'tv' and tvshows_static_db_path:
            from .formatting_utils import attach_show_dropped_flags
            attach_show_dropped_flags(formatted_results, tvshows_static_db_path)

        if paginated:
            total_chunk_pages = max(1, math.ceil(tmdb_total_pages / pages_per_batch)) if tmdb_total_pages > 0 else 1
            has_next = (last_page_to_fetch < tmdb_total_pages) and (len(formatted_results) > 0)
            payload = {
                'results': formatted_results,
                'page': chunk_page,
                'limit': limit,
                'has_next': has_next,
                'total_pages': total_chunk_pages,
                'total_results': min(tmdb_total_results, TMDB_MAX_PAGE * TMDB_PAGE_SIZE),
            }
            return 200, json.dumps(payload), "application/json"

        return 200, json.dumps(formatted_results), "application/json"

    except Exception as e:
        log(f"Error handling discover request: {e}", LOGERROR)
        return 500, "Internal server error during discover", "text/plain"