import json
from resources.lib.log_utils import log, LOGDEBUG

def get_lan_ip():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def get_asset_url(path_value):
    if not path_value:
        return None
    if path_value.startswith(('http://', 'https://')):
        return path_value
    from resources.lib.config_loader import ConfigLoader
    port = ConfigLoader().server_config.get("port", 5555)
    ip = get_lan_ip()
    clean_path = path_value.replace('\\', '/')
    return f"http://{ip}:{port}/assets/images/{clean_path}"


def format_image_url(path, size='w500', tmdb_handler=None):
    if not path:
        return None
    if path.startswith(('http://', 'https://')):
        return path
    if not path.startswith('/'):
        return get_asset_url(path)
    if tmdb_handler:
        return tmdb_handler._build_url(path, size)
    return f"https://image.tmdb.org/t/p/{size}{path}"

movie_genres = [
    {'id': 28, 'name': 'Action'}, {'id': 12, 'name': 'Adventure'}, {'id': 16, 'name': 'Animation'},
    {'id': 35, 'name': 'Comedy'}, {'id': 80, 'name': 'Crime'}, {'id': 99, 'name': 'Documentary'},
    {'id': 18, 'name': 'Drama'}, {'id': 10751, 'name': 'Family'}, {'id': 14, 'name': 'Fantasy'},
    {'id': 36, 'name': 'History'}, {'id': 27, 'name': 'Horror'}, {'id': 10402, 'name': 'Music'},
    {'id': 9648, 'name': 'Mystery'}, {'id': 10749, 'name': 'Romance'}, {'id': 878, 'name': 'Science Fiction'},
    {'id': 10770, 'name': 'TV Movie'}, {'id': 53, 'name': 'Thriller'}, {'id': 10752, 'name': 'War'},
    {'id': 37, 'name': 'Western'}
]

MOVIE_GENRE_MAP = {genre['id']: genre['name'] for genre in movie_genres}

def format_movie(item, tmdb_handler, media_type='movie'):
    """
    Standardizes movie data into a common Orac schema.
    Works for raw TMDb API results AND local DB rows (if passed as dict).
    """
    # Extract IDs
    tmdb_id = item.get("tmdb_id") or item.get("id")
    # If item is from TMDb search results, it has 'id'. If it's from DB, it might have 'tmdb_id'.
    
    # Handle external IDs if available (Search results don't have this by default)
    imdb_id = item.get("imdb_id")
    if not imdb_id and "external_ids" in item:
        imdb_id = item["external_ids"].get("imdb_id")
    
    # Genres handling
    genre_names = []
    if "genres" in item and isinstance(item["genres"], list):
        # Already formatted genres
        if item["genres"] and isinstance(item["genres"][0], str):
            genre_names = item["genres"]
        else:
            # TMDb details format: [{'id': 12, 'name': 'Adventure'}, ...]
            genre_names = [g['name'] for g in item["genres"] if 'name' in g]
    elif "genre_ids" in item:
        # TMDb search format: [12, 18, ...]
        genre_names = [MOVIE_GENRE_MAP.get(gid) for gid in item["genre_ids"] if MOVIE_GENRE_MAP.get(gid)]

    # Release Date & Year
    release_date = item.get("release_date") or item.get("released") or ""
    
    # Ensure release_date is a formatted string YYYY-MM-DD
    if isinstance(release_date, int):
        # Convert YYYYMMDD integer to "YYYY-MM-DD"
        rd_str = str(release_date)
        if len(rd_str) == 8:
            release_date = f"{rd_str[:4]}-{rd_str[4:6]}-{rd_str[6:]}"
        else:
            # Fallback if weird integer
            release_date = str(release_date)
    elif isinstance(release_date, str):
        # Convert YYYYMMDD string to "YYYY-MM-DD" if needed
        if len(release_date) == 8 and release_date.isdigit():
             release_date = f"{release_date[:4]}-{release_date[4:6]}-{release_date[6:]}"
            
    year = item.get("year")
    if not year and release_date:
        try:
            year = int(str(release_date)[:4])
        except (ValueError, IndexError):
            year = None

    # Studio/Production Companies
    studio = item.get("studio")
    if not studio and "production_companies" in item:
        studio = [company['name'] for company in item['production_companies']]
    elif isinstance(studio, str):
        try:
            studio = json.loads(studio)
        except:
            pass

    # Belongs to collection
    belongs_to_collection = item.get("belongs_to_collection")
    if isinstance(belongs_to_collection, str):
        try:
            belongs_to_collection = json.loads(belongs_to_collection)
        except:
            pass

    # Image URL construction helper
    def get_url(path, size='w500'):
        return format_image_url(path, size, tmdb_handler)

    # Standardized response object
    formatted = {
        "tmdb_id": tmdb_id,
        "imdb_id": imdb_id,
        "trakt_id": item.get("trakt_id"),
        "title": item.get("title") or item.get("original_title") or item.get("name"),
        "original_title": item.get("original_title") or item.get("title") or item.get("original_name"),
        "year": year,
        "released": release_date,
        "overview": item.get("overview"),
        "runtime": item.get("runtime"),
        "tagline": item.get("tagline"),
        "country": item.get("country") or (item.get("production_countries", [{}])[0].get("iso_3166_1") if item.get("production_countries") else None),
        "rating": item.get("rating") or item.get("vote_average") or 0.0,
        "votes": item.get("votes") or item.get("vote_count") or 0,
        "language": item.get("language") or item.get("original_language"),
        "certification": item.get("certification"),
        "poster_path": get_url(item.get("poster_path"), "w780"),
        "fanart_path": get_url(item.get("fanart_path") or item.get("backdrop_path"), "w1280"),
        "thumbnail_path": get_url(item.get("thumbnail_path"), "w780") or get_url(item.get("poster_path"), "w780"),
        "landscape_path": get_url(item.get("landscape_path"), "w1280") or get_url(item.get("fanart_path") or item.get("backdrop_path"), "w1280"),
        "clearlogo_path": get_url(item.get("clearlogo_path"), "w500"),
        "belongs_to_collection": belongs_to_collection,
        "studio": studio,
        "genres": genre_names,
        "media_type": media_type,
        "watched": item.get("watched", 0),
        "watched_status": item.get("watched_status", 0),
        "trailer": item.get("trailer", "")
    }
    return formatted


tvshow_genres = [
    {'id': 10759, 'name': 'Action & Adventure'}, {'id': 16, 'name': 'Animation'}, {'id': 35, 'name': 'Comedy'},
    {'id': 80, 'name': 'Crime'}, {'id': 99, 'name': 'Documentary'}, {'id': 18, 'name': 'Drama'},
    {'id': 10751, 'name': 'Family'}, {'id': 10762, 'name': 'Kids'}, {'id': 9648, 'name': 'Mystery'},
    {'id': 10763, 'name': 'News'}, {'id': 10764, 'name': 'Reality'}, {'id': 10765, 'name': 'Sci-Fi & Fantasy'},
    {'id': 10766, 'name': 'Soap'}, {'id': 10767, 'name': 'Talk'}, {'id': 10768, 'name': 'War & Politics'},
    {'id': 37, 'name': 'Western'}
]

TV_GENRE_MAP = {genre['id']: genre['name'] for genre in tvshow_genres}

def format_tvshow(item, tmdb_handler, media_type='show'):
    """
    Standardizes TV show data into a common Orac schema.
    Works for raw TMDb API results AND local DB rows (if passed as dict).
    """
    tmdb_id = item.get("tmdb_id") or item.get("id") or item.get("show_tmdb_id")
    imdb_id = item.get("imdb_id") or item.get("show_imdb_id")
    if not imdb_id and "external_ids" in item:
        imdb_id = item["external_ids"].get("imdb_id")

    trakt_id = item.get("trakt_id") or item.get("show_trakt_id")

    # Genres handling
    genre_names = []
    if "genres" in item and isinstance(item["genres"], list):
        if item["genres"] and isinstance(item["genres"][0], str):
            genre_names = item["genres"]
        else:
            genre_names = [g['name'] for g in item["genres"] if isinstance(g, dict) and 'name' in g]
    elif "genre_ids" in item and isinstance(item["genre_ids"], list):
        genre_names = [TV_GENRE_MAP.get(gid) for gid in item["genre_ids"] if TV_GENRE_MAP.get(gid)]

    # Premiered & Year
    premiered = item.get("premiered") or item.get("first_air_date") or item.get("release_date") or ""
    if isinstance(premiered, int):
        rd_str = str(premiered)
        if len(rd_str) == 8:
            premiered = f"{rd_str[:4]}-{rd_str[4:6]}-{rd_str[6:]}"
        else:
            premiered = str(premiered)
    elif isinstance(premiered, str):
        if len(premiered) == 8 and premiered.isdigit():
            premiered = f"{premiered[:4]}-{premiered[4:6]}-{premiered[6:]}"

    year = item.get("year")
    if not year and premiered:
        try:
            year = int(str(premiered)[:4])
        except (ValueError, IndexError):
            year = None

    # Networks
    network = item.get("network")
    if not network and "networks" in item and isinstance(item["networks"], list):
        network = [n['name'] for n in item['networks'] if isinstance(n, dict) and 'name' in n]
    elif isinstance(network, str):
        try:
            network = json.loads(network)
        except Exception:
            pass

    # Countries
    country = item.get("country")
    if not country:
        if item.get("origin_country"):
            country = item.get("origin_country")
        elif item.get("production_countries"):
            country = [c.get("iso_3166_1") for c in item.get("production_countries", []) if isinstance(c, dict) and c.get("iso_3166_1")]

    def get_url(path, size='w500'):
        return format_image_url(path, size, tmdb_handler)

    fanart = get_url(item.get("fanart_path") or item.get("backdrop_path"), "w1280")
    poster = get_url(item.get("poster_path"), "w780")
    thumbnail = get_url(item.get("thumbnail_path"), "w780") or poster
    landscape = get_url(item.get("landscape_path"), "w1280") or fanart
    clearlogo = get_url(item.get("clearlogo_path"), "w500")

    formatted = {
        "tmdb_id": tmdb_id,
        "imdb_id": imdb_id,
        "trakt_id": trakt_id,
        "title": item.get("title") or item.get("name") or item.get("original_name") or item.get("original_title"),
        "original_title": item.get("original_name") or item.get("original_title") or item.get("title") or item.get("name"),
        "year": year,
        "premiered": premiered,
        "overview": item.get("overview"),
        "tagline": item.get("tagline"),
        "network": network,
        "country": country,
        "rating": item.get("rating") or item.get("vote_average") or 0.0,
        "votes": item.get("votes") or item.get("vote_count") or 0,
        "language": item.get("language") or item.get("original_language"),
        "certification": item.get("certification"),
        "status": item.get("status"),
        "poster_path": poster,
        "fanart_path": fanart,
        "thumbnail_path": thumbnail,
        "landscape_path": landscape,
        "clearlogo_path": clearlogo,
        "total_seasons": item.get("total_seasons") or 0,
        "total_episodes": item.get("total_episodes") or 0,
        "total_watched_episodes": item.get("total_watched_episodes") or 0,
        "total_unaired_episodes": item.get("total_unaired_episodes") or 0,
        "genres": genre_names,
        "media_type": media_type,
        "watched": item.get("watched", 0),
        "watched_status": item.get("watched_status", 0),
        "dropped": int(bool(item.get("dropped", 0))),
        "trailer": item.get("trailer", "")
    }
    return formatted


def attach_show_dropped_flags(items, tvshows_static_db_path):
    """
    Attaches `dropped` (0/1) to TV show dicts in `items` by querying the local static shows DB.
    Leaves movie items untouched and fails silently on DB/schema issues.
    """
    if not items or not tvshows_static_db_path:
        return items

    tv_items = []
    tmdb_ids = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        mtype = str(item.get("media_type") or "").strip().lower()
        if mtype in ("", "show", "tvshow", "tv"):
            raw_id = item.get("tmdb_id") or item.get("show_tmdb_id")
            if raw_id is None:
                continue
            try:
                tid = int(raw_id)
            except (TypeError, ValueError):
                continue
            tv_items.append((item, tid))
            tmdb_ids.add(tid)

    if not tv_items:
        return items

    dropped_ids = set()
    try:
        from resources.lib.db_utils import db_connect
        id_list = sorted(tmdb_ids)
        with db_connect(tvshows_static_db_path) as conn:
            cursor = conn.cursor()
            for idx in range(0, len(id_list), 500):
                chunk = id_list[idx:idx + 500]
                placeholders = ",".join(["?"] * len(chunk))
                cursor.execute(
                    f"SELECT show_tmdb_id FROM shows WHERE dropped = 1 AND show_tmdb_id IN ({placeholders})",
                    chunk,
                )
                for (show_id,) in cursor.fetchall():
                    if show_id is not None:
                        dropped_ids.add(int(show_id))
    except Exception as e:
        log(f"[FormattingUtils] Could not attach dropped flags: {e}", level=LOGDEBUG)
        return items

    for item, tid in tv_items:
        item["dropped"] = 1 if tid in dropped_ids else 0

    return items
