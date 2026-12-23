import asyncio
from resources.lib.db_utils import db_connect
import time
import json
import sqlite3
import random
from collections import defaultdict, Counter
from resources.lib.log_utils import log, LOGERROR, LOGINFO, LOGWARNING

class VisualDiscoveryEngine:
    MAX_USER_CACHE_ENTRIES = 20
    MAX_RUNTIME_CACHE_ENTRIES = 1000

    def __init__(self, movies_dynamic_db_path, movies_static_db_path, tmdb_handler):
        self.movies_dynamic_db_path = movies_dynamic_db_path
        self.movies_static_db_path = movies_static_db_path
        self.tmdb_handler = tmdb_handler
        # Ensure tmdb_handler has get_movie_details or uses consistent naming
        if not hasattr(self.tmdb_handler, 'get_movie_details') and hasattr(self.tmdb_handler, 'get_movie_details_from_tmdb'):
            self.tmdb_handler.get_movie_details = self.tmdb_handler.get_movie_details_from_tmdb
        self.cache = {}  # Simple in-memory cache: {user_key: (timestamp, data)}
        self.CACHE_TTL = 86400  # 24 hours in seconds
        self.runtime_cache = {}  # {tmdb_id: {'runtime': int, 'tagline': str, ...}}

    def _set_runtime_cache(self, mid, info):
        """Stores movie runtime metadata in a bounded FIFO cache."""
        if mid not in self.runtime_cache and len(self.runtime_cache) >= self.MAX_RUNTIME_CACHE_ENTRIES:
            self.runtime_cache.pop(next(iter(self.runtime_cache)))
        self.runtime_cache[mid] = info

    def _set_user_cache(self, user, output, now=None):
        """Prunes expired entries and stores user recommendations within MAX_USER_CACHE_ENTRIES."""
        if now is None:
            now = time.time()
        expired_users = [k for k, (ts, _) in self.cache.items() if (now - ts) >= self.CACHE_TTL]
        for k in expired_users:
            self.cache.pop(k, None)
        if user not in self.cache and len(self.cache) >= self.MAX_USER_CACHE_ENTRIES:
            oldest_user = min(self.cache.items(), key=lambda item: item[1][0])[0]
            self.cache.pop(oldest_user, None)
        self.cache[user] = (now, output)

    def _get_db_connection(self, db_path):
        conn = db_connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _get_user_history(self, user):
        """
        Fetches user's watched movie history.
        Returns a list of dicts: [{'tmdb_id': 123, 'rating': 8, 'timestamp': 123456789}]
        """
        history = []
        try:
            with self._get_db_connection(self.movies_dynamic_db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT tmdb_id, user_rating, last_updated 
                    FROM movie_status 
                    WHERE watched_status > 0
                """)
                rows = cursor.fetchall()
                for row in rows:
                    history.append({
                        'tmdb_id': row['tmdb_id'],
                        'rating': row['user_rating'] or 0,
                        'timestamp': row['last_updated'] or 0
                    })
        except Exception as e:
            log(f"[DiscoveryEngine] Error fetching history: {e}", level=LOGERROR)
        return history

    def _get_movie_genres(self, tmdb_ids):
        """
        Fetches genres for a list of movie IDs from the static DB.
        Returns a dict: {tmdb_id: [genre1, genre2]}
        """
        movie_genres = defaultdict(list)
        if not tmdb_ids:
            return movie_genres
            
        try:
            with self._get_db_connection(self.movies_static_db_path) as conn:
                cursor = conn.cursor()
                placeholders = ','.join(['?'] * len(tmdb_ids))
                cursor.execute(f"SELECT tmdb_id, genre FROM movie_genres WHERE tmdb_id IN ({placeholders})", tmdb_ids)
                for row in cursor.fetchall():
                    movie_genres[row['tmdb_id']].append(row['genre'])
        except Exception as e:
            log(f"[DiscoveryEngine] Error fetching genres: {e}", level=LOGERROR)
        return movie_genres

    def _calculate_preferences(self, history):
        """
        Builds a genre weight profile and selects seed movies.
        """
        genre_weights = Counter()
        tmdb_ids = [h['tmdb_id'] for h in history]
        movie_genres = self._get_movie_genres(tmdb_ids)
        
        now = time.time()
        thirty_days = 30 * 24 * 3600
        
        seed_candidates = []

        for item in history:
            tmdb_id = item['tmdb_id']
            rating = item['rating']
            timestamp = item['timestamp']
            
            # Simple rating threshold
            if rating > 0 and rating < 4: # Assuming 1-10 scale, skip low rated? Or 1-5?
                 # If rating is 10-based (Trakt), < 7 might be 'meh'.
                 # If rating is 0 (unrated), assume neutral/positive if watched fully?
                 # Let's assume watched items are positive signals unless rated low.
                 pass

            genres = movie_genres.get(tmdb_id, [])
            
            weight = 1.0
            # Recency boost
            try:
                if now - float(timestamp) < thirty_days:
                    weight = 1.5
            except (ValueError, TypeError):
                # If timestamp is invalid, ignore recency boost
                pass
            
            for genre in genres:
                genre_weights[genre] += weight
                
            # Seed candidates: high rated or recently watched
            # We want 5 most recently watched "highly rated" movies.
            # If no rating, treat as high if recent.
            try:
                score = float(timestamp)
            except (ValueError, TypeError):
                score = 0.0

            if rating >= 7: # High rating bonus for seed selection
                score += thirty_days 
            
            seed_candidates.append({'tmdb_id': tmdb_id, 'score': score})
            
        # Select Seeds
        seed_candidates.sort(key=lambda x: x['score'], reverse=True)
        # Use more seeds for hydration/discovery to get a better genre spread
        seeds = [s['tmdb_id'] for s in seed_candidates[:20]]
        
        # Select Top Genres
        top_genres = [g for g, count in genre_weights.most_common()]
        
        # Map genre names to IDs if TMDB needs IDs? 
        # TMDB discover uses genre IDs. We store genre IDs?
        # db_init says: 'genre' in movie_genres is TEXT. Is it Name or ID?
        # Table 'genres' has 'name TEXT PRIMARY KEY'. So we store names.
        # We need a mapping from Name to TMDB Genre ID.
        # Hardcoding common ones or fetching? 
        # Better to fetch from TMDB /genre/movie/list if we don't have it, or mapped manually.
        # For this implementation, let's assume we can get IDs from a helper or fetch parameters.
        # Wait, the prompt says "genre_id: weight". 
        # If our DB stores Names, we need to convert.
        # Let's make an async call to get genre list from TMDB to map names to IDs.
        
        return genre_weights, top_genres, seeds

    async def _get_tmdb_genre_map(self):
        # Helper to get Name -> ID map
        # Ideally cached.
        data = self.tmdb_handler._get("/genre/movie/list")
        if data and 'genres' in data:
            # unique map, slug keys for matching DB format (science-fiction)
            return {g['name'].lower().replace(" ", "-"): g['id'] for g in data['genres']}
        return {}

    async def generate_recommendations(self, user):
        # Check Cache
        if user in self.cache:
            ts, cached_data = self.cache[user]
            if time.time() - ts < self.CACHE_TTL:
                log(f"[DiscoveryEngine] Returning cached recommendations for {user}", level=LOGINFO)
                return cached_data

        log(f"[DiscoveryEngine] Generating new recommendations for {user}", level=LOGINFO)
        
        history = self._get_user_history(user)
        if not history:
            # Cold start? Return generic trending?
            log("[DiscoveryEngine] No history found, returning trending.", level=LOGWARNING)
            trending = self.tmdb_handler.get_trending_movies()
            return {'top_picks': trending.get('results', [])[:10], 'genre_shelves': []}

        genre_weights, top_genres, seeds = self._calculate_preferences(history)
        
        # Map Genre Names to IDs
        genre_map = await self._get_tmdb_genre_map()
        
        # Hydration: If we have seeds but no top_genres (missing local metadata), fetch details for seeds
        if not top_genres and seeds:
            log("[DiscoveryEngine] Missing local metadata for genres. Hydrating from seeds...", level=LOGINFO)
            hydration_tasks = []
            for tmdb_id in seeds:
                hydration_tasks.append(self._fetch_wrapper(self.tmdb_handler.get_movie_details_from_tmdb, tmdb_id))
            
            hydration_results = await asyncio.gather(*hydration_tasks)
            
            hydrated_genre_counts = Counter()
            for res in hydration_results:
                if not res or not res.get('data'): continue
                success, movie_details = res.get('data')
                if not success or not movie_details: continue
                
                for g in movie_details.get('genres', []):
                    # g is {'id': 12, 'name': 'Adventure'}
                    slug = g['name'].lower().replace(" ", "-")
                    hydrated_genre_counts[slug] += 1
                    # Ensure genre_map has this genre
                    if slug not in genre_map:
                        genre_map[slug] = g['id']
            
            top_genres = [g for g, count in hydrated_genre_counts.most_common(3)]
            log(f"[DiscoveryEngine] Hydrated top genres: {top_genres}", level=LOGINFO)

        top_genre_ids = [genre_map.get(g.lower()) for g in top_genres if g.lower() in genre_map]
        
        log(f"[DiscoveryEngine] Top Genres: {top_genres} -> IDs: {top_genre_ids}", level=LOGINFO)
        log(f"[DiscoveryEngine] Seeds (TMDB IDs): {seeds}", level=LOGINFO)

        tasks = []
        
        # 1. Broad Discovery (Top 3 Genres)
        for gid in top_genre_ids:
            params = {
                'vote_count.gte': 150,
                'include_adult': 'true',
                'with_genres': gid,
                'sort_by': 'popularity.desc'
            }
            log(f"[DiscoveryEngine] Discovering for Genre ID {gid} with params: {params}", level=LOGINFO)
            tasks.append(self._fetch_wrapper(self.tmdb_handler.discover_media, 'movie', params, context={'type': 'genre', 'id': gid}))
            
        # 2. Deep Similarity (Seeds)
        for tmdb_id in seeds:
            tasks.append(self._fetch_wrapper(self.tmdb_handler.get_recommendations, 'movie', tmdb_id, context={'type': 'seed', 'id': tmdb_id}))

        results = await asyncio.gather(*tasks)
        
        # Processing & Scoring
        pool = {} # {tmdb_id: {'score': 0, 'data': movie_data}}
        watched_ids = {h['tmdb_id'] for h in history}
        
        for res in results:
            if not res: continue
            data = res.get('data', {}).get('results', [])
            context = res.get('context')
            
            for movie in data:
                tmdb_id = movie.get('id')
                if not tmdb_id: continue
                # Strict Filter: Watched
                if tmdb_id in watched_ids:
                    continue
                
                if tmdb_id not in pool:
                    pool[tmdb_id] = {'score': 0, 'data': movie, 'sources': []}
                
                # Base Logic
                pool[tmdb_id]['score'] += 1.0 # Base existence
                pool[tmdb_id]['sources'].append(context)
                
                # Occurrence Bonus
                # If already in pool (checked above, but technically we iterate), add bonus?
                # Actually we just added it or updated it. 
                # If len(sources) > 1, it means it appeared multiple times.
                
        # Calculate final scores
        final_list = []
        for tmdb_id, item in pool.items():
            score = item['score']
            movie = item['data']
            
            # Occurrence Bonus
            if len(item['sources']) > 1:
                score += 2.0 * (len(item['sources']) - 1)
            
            # Genre Alignment
            movie_genre_ids = movie.get('genre_ids', [])
            for mgid in movie_genre_ids:
                # Find name
                # Reverse lookup or just check if it matches top preference?
                pass
                # Simplified: if matches Top Genres, bonus
                if mgid in top_genre_ids:
                     score += 1.5

            item['final_score'] = score
            final_list.append(item)
            
        # Sort by Score
        final_list.sort(key=lambda x: x['final_score'], reverse=True)
        final_list = final_list[:200]
        
        # Hydrate runtime from local database first
        local_runtimes = {}
        db_null_runtime_ids = set()
        try:
            with self._get_db_connection(self.movies_static_db_path) as conn:
                cursor = conn.cursor()
                pool_ids = [int(item['data'].get('id')) for item in final_list if item['data'].get('id')]
                if pool_ids:
                    placeholders = ','.join(['?'] * len(pool_ids))
                    cursor.execute(f"SELECT tmdb_id, runtime FROM movies WHERE tmdb_id IN ({placeholders})", pool_ids)
                    for row in cursor.fetchall():
                        mid = int(row['tmdb_id'])
                        rt = row['runtime']
                        if rt is None:
                            db_null_runtime_ids.add(mid)
                        elif rt > 0:
                            local_runtimes[mid] = rt
        except Exception as e:
            log(f"[DiscoveryEngine] Error fetching local runtimes: {e}", level=LOGERROR)

        # Build top_picks and genre_shelves first so we only hydrate items that are actually returned
        top_picks = [x['data'] for x in final_list[:100]]
        genre_shelves_raw = []
        for genre_name in top_genres:
            gid = genre_map.get(genre_name)
            if not gid:
                continue
            shelf_items = [item['data'] for item in final_list if gid in item['data'].get('genre_ids', [])]
            if shelf_items:
                display_title = genre_name.replace("-", " ").title()
                genre_shelves_raw.append({
                    'title': display_title,
                    'items': shelf_items[:100],
                })

        # Deduplicate movies to be returned across top_picks and all shelves
        returned_movies = {}
        for movie in top_picks:
            mid = movie.get('id')
            if mid:
                returned_movies[int(mid)] = movie
        for shelf in genre_shelves_raw:
            for movie in shelf['items']:
                mid = movie.get('id')
                if mid:
                    returned_movies[int(mid)] = movie

        def _apply_cached_details(movie_dict, info):
            rt_val = info.get('runtime')
            if rt_val and rt_val > 0:
                movie_dict['runtime'] = rt_val
            if info.get('tagline') and not movie_dict.get('tagline'):
                movie_dict['tagline'] = info['tagline']
            if info.get('imdb_id') and not movie_dict.get('imdb_id'):
                movie_dict['imdb_id'] = info['imdb_id']
            if info.get('production_companies') and not movie_dict.get('production_companies'):
                movie_dict['production_companies'] = info['production_companies']
            if info.get('production_countries') and not movie_dict.get('production_countries'):
                movie_dict['production_countries'] = info['production_countries']

        # Apply local DB runtimes and in-memory detail cache; collect misses for TMDb lookup
        missing_ids = []
        for mid, movie in returned_movies.items():
            if mid in local_runtimes:
                movie['runtime'] = local_runtimes[mid]
            elif mid in self.runtime_cache:
                _apply_cached_details(movie, self.runtime_cache[mid])
            else:
                missing_ids.append(mid)

        # Hydrate missing runtimes concurrently from TMDb lightweight /movie/{id} endpoint
        if missing_ids and self.tmdb_handler:
            detail_fetcher = getattr(self.tmdb_handler, 'get_movie_basic_details', None)
            if detail_fetcher is None and hasattr(self.tmdb_handler, '_get'):
                detail_fetcher = lambda _mid: self.tmdb_handler._get(f"/movie/{_mid}")

            if detail_fetcher is not None:
                sem = asyncio.Semaphore(10)
                loop = asyncio.get_running_loop()

                async def _fetch_detail(mid):
                    async with sem:
                        try:
                            data = await loop.run_in_executor(None, detail_fetcher, mid)
                            return mid, data
                        except Exception as exc:
                            log(f"[DiscoveryEngine] Failed fetching runtime for TMDb ID {mid}: {exc}", level=LOGWARNING)
                            return mid, None

                fetched = await asyncio.gather(*[_fetch_detail(mid) for mid in missing_ids])
                hydrated_count = 0
                db_backfill_updates = []
                for mid, data in fetched:
                    if not isinstance(data, dict):
                        continue
                    raw_rt = data.get('runtime')
                    try:
                        rt_int = int(raw_rt) if raw_rt is not None else 0
                    except (TypeError, ValueError):
                        rt_int = 0
                    info = {
                        'runtime': max(0, rt_int),
                        'tagline': data.get('tagline') or '',
                        'imdb_id': data.get('imdb_id') or '',
                        'production_companies': data.get('production_companies') or [],
                        'production_countries': data.get('production_countries') or [],
                    }
                    self._set_runtime_cache(mid, info)
                    _apply_cached_details(returned_movies[mid], info)
                    if rt_int > 0:
                        hydrated_count += 1
                        if mid in db_null_runtime_ids:
                            db_backfill_updates.append((rt_int, mid))

                if db_backfill_updates:
                    try:
                        with self._get_db_connection(self.movies_static_db_path) as conn:
                            conn.executemany(
                                "UPDATE movies SET runtime = ? WHERE tmdb_id = ? AND runtime IS NULL",
                                db_backfill_updates,
                            )
                            conn.commit()
                    except Exception as exc:
                        log(f"[DiscoveryEngine] Error updating NULL runtimes in static DB: {exc}", level=LOGWARNING)

                log(
                    f"[DiscoveryEngine] Hydrated runtimes from TMDb for {hydrated_count}/{len(missing_ids)} missing recommendation movies.",
                    level=LOGINFO,
                )

        genre_shelves = genre_shelves_raw

        # Apply formatting after building shelves so we can access genre_ids properly
        from resources.lib.formatting_utils import format_movie
        if self.tmdb_handler:
            top_picks = [format_movie(movie, self.tmdb_handler) for movie in top_picks]
            for shelf in genre_shelves:
                shelf['items'] = [format_movie(movie, self.tmdb_handler) for movie in shelf['items']]

        output = {
            'top_picks': top_picks,
            'genre_shelves': genre_shelves
        }
        
        # Update Cache
        self._set_user_cache(user, output)
        
        return output

    async def _fetch_wrapper(self, func, *args, context=None, **kwargs):
        # Helper to run blocking requests in executor if needed, but tmdb_handler._get seems synchronous?
        # If tmdb_handler uses `requests` it is blocking.
        # We should run it in loop info executor.
        loop = asyncio.get_running_loop()
        try:
             # func might be bound method, pass *args
             # But run_in_executor needs a callable.
             # functools.partial?
            from functools import partial
            p = partial(func, *args, **kwargs)
            data = await loop.run_in_executor(None, p)
            return {'data': data, 'context': context}
        except Exception as e:
            log(f"[DiscoveryEngine] API Call failed: {e}", level=LOGWARNING)
            return None

def handle_movie_recommendations(user, movies_dynamic_db_path, movies_static_db_path, tmdb_handler):
    # This function is the entry point for http_server
    # Typically we might instantiate the engine globally or per request. 
    # For caching, global is better.
    # Where to store the engine instance? 
    # Can stick it on `http_server` instance if passed, or use a singleton pattern.
    pass
    # For now, let's create a singleton-like instance at module level (simple) or pass it around.
    # Since http_server imports this module, we can have a global instance here.
    
_engine_instance = None

async def get_recommendations_async(user, movies_dynamic_db_path, movies_static_db_path, tmdb_handler):
    global _engine_instance
    if _engine_instance is None:
        _engine_instance = VisualDiscoveryEngine(movies_dynamic_db_path, movies_static_db_path, tmdb_handler)
    
    return await _engine_instance.generate_recommendations(user)

def clear_user_cache(user):
    global _engine_instance
    if _engine_instance and user in _engine_instance.cache:
        del _engine_instance.cache[user]
        log(f"[DiscoveryEngine] Cleared recommendations cache for {user}", level=LOGINFO)


def _get_excluded_tmdb_ids(
    tmdb_type,
    seed_tmdb_id,
    movies_dynamic_db_path=None,
    tvshows_dynamic_db_path=None,
    tvshows_static_db_path=None,
):
    """Collects TMDb IDs to exclude from item recommendations (seed + watched/watching/dropped)."""
    excluded = {int(seed_tmdb_id)}

    if tmdb_type == "movie":
        if movies_dynamic_db_path:
            try:
                with db_connect(movies_dynamic_db_path) as conn:
                    rows = conn.execute(
                        "SELECT tmdb_id FROM movie_status WHERE (watched > 0 OR watched_status > 0) AND tmdb_id IS NOT NULL"
                    ).fetchall()
                    for row in rows:
                        try:
                            excluded.add(int(row[0]))
                        except (ValueError, TypeError):
                            pass
            except Exception as exc:
                log(f"[DiscoveryEngine] Error reading watched movies for exclusions: {exc}", level=LOGWARNING)
    else:
        if tvshows_dynamic_db_path:
            try:
                with db_connect(tvshows_dynamic_db_path) as conn:
                    try:
                        rows = conn.execute(
                            "SELECT show_tmdb_id FROM user_show_sync WHERE watched_status > 0 AND show_tmdb_id IS NOT NULL"
                        ).fetchall()
                        for row in rows:
                            try:
                                excluded.add(int(row[0]))
                            except (ValueError, TypeError):
                                pass
                    except Exception:
                        pass
                    try:
                        rows = conn.execute(
                            "SELECT DISTINCT show_tmdb_id FROM watched_history WHERE is_watched = 1 AND show_tmdb_id IS NOT NULL"
                        ).fetchall()
                        for row in rows:
                            try:
                                excluded.add(int(row[0]))
                            except (ValueError, TypeError):
                                pass
                    except Exception:
                        pass
            except Exception as exc:
                log(f"[DiscoveryEngine] Error reading watched shows for exclusions: {exc}", level=LOGWARNING)

        if tvshows_static_db_path:
            try:
                with db_connect(tvshows_static_db_path) as conn:
                    rows = conn.execute(
                        "SELECT show_tmdb_id FROM shows WHERE dropped = 1 AND show_tmdb_id IS NOT NULL"
                    ).fetchall()
                    for row in rows:
                        try:
                            excluded.add(int(row[0]))
                        except (ValueError, TypeError):
                            pass
            except Exception:
                pass

    return excluded


async def get_item_recommendations_async(
    media_type,
    tmdb_id,
    movies_dynamic_db_path,
    movies_static_db_path,
    tvshows_dynamic_db_path,
    tvshows_static_db_path,
    tmdb_handler,
    page=1,
    exclude_watched=True,
):
    """Fetches TMDb recommendations (with /similar fallback) for a specific movie or TV show."""
    raw_mt = str(media_type or "movie").strip().lower()
    tmdb_type = "movie" if raw_mt == "movie" else "tv"
    out_media_type = "movie" if tmdb_type == "movie" else "tvshow"
    seed_id = int(tmdb_id)
    page = max(1, int(page or 1))

    if exclude_watched:
        excluded_ids = await asyncio.to_thread(
            _get_excluded_tmdb_ids,
            tmdb_type,
            seed_id,
            movies_dynamic_db_path,
            tvshows_dynamic_db_path,
            tvshows_static_db_path,
        )
    else:
        excluded_ids = {seed_id}

    if not tmdb_handler:
        return {
            "items": [],
            "media_type": out_media_type,
            "tmdb_id": seed_id,
            "page": page,
            "total_pages": 1,
            "has_more": False,
        }

    rec_resp = await asyncio.to_thread(tmdb_handler.get_recommendations, tmdb_type, seed_id, page)
    rec_results = list((rec_resp or {}).get("results") or [])
    try:
        total_pages = max(1, int((rec_resp or {}).get("total_pages") or 1))
    except (ValueError, TypeError):
        total_pages = 1

    filtered = []
    seen_ids = set()
    for item in rec_results:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id") or item.get("tmdb_id")
        try:
            item_id = int(raw_id)
        except (ValueError, TypeError):
            continue
        if item_id in excluded_ids or item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        filtered.append(item)

    if page == 1 and len(filtered) < 6 and hasattr(tmdb_handler, "get_similar"):
        sim_resp = await asyncio.to_thread(tmdb_handler.get_similar, tmdb_type, seed_id, 1)
        for item in list((sim_resp or {}).get("results") or []):
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id") or item.get("tmdb_id")
            try:
                item_id = int(raw_id)
            except (ValueError, TypeError):
                continue
            if item_id in excluded_ids or item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            filtered.append(item)

    if tmdb_type == "movie" and movies_static_db_path and filtered:
        movie_ids = []
        for item in filtered:
            try:
                movie_ids.append(int(item.get("id") or item.get("tmdb_id")))
            except (ValueError, TypeError):
                pass
        if movie_ids:
            try:
                placeholders = ",".join("?" for _ in movie_ids)
                with db_connect(movies_static_db_path) as conn:
                    rows = conn.execute(
                        f"SELECT tmdb_id, runtime FROM movies WHERE tmdb_id IN ({placeholders}) AND runtime > 0",
                        movie_ids,
                    ).fetchall()
                    runtime_map = {int(r[0]): int(r[1]) for r in rows}
                for item in filtered:
                    try:
                        mid = int(item.get("id") or item.get("tmdb_id"))
                        if mid in runtime_map and not item.get("runtime"):
                            item["runtime"] = runtime_map[mid]
                    except (ValueError, TypeError):
                        pass
            except Exception as exc:
                log(f"[DiscoveryEngine] Error hydrating movie runtimes for item recs: {exc}", level=LOGWARNING)

    from resources.lib.formatting_utils import format_movie, format_tvshow
    if tmdb_type == "movie":
        formatted_items = [format_movie(item, tmdb_handler, media_type="movie") for item in filtered]
    else:
        formatted_items = [format_tvshow(item, tmdb_handler, media_type="tvshow") for item in filtered]

    return {
        "items": formatted_items,
        "media_type": out_media_type,
        "tmdb_id": seed_id,
        "page": page,
        "total_pages": total_pages,
        "has_more": page < total_pages,
    }
