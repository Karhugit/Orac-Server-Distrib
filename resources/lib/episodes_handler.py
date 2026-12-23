import sqlite3
from resources.lib.db_utils import db_connect
import json
from resources.lib.log_utils import log, LOGERROR, LOGDEBUG, LOGINFO
from time import time

def _get_authorized_watchlist_providers(config_db_path):
    """
    Returns lowercase provider names for which the user currently has valid credentials
    and whose watchlists can supply TV shows (trakt, simkl, mdblist, punchplay, tmdb).
    """
    if not config_db_path:
        return []
    from resources.lib.config_handler import (
        get_authorized_watched_providers,
        get_tmdb_session_id,
        get_tmdb_user,
    )

    providers = [p.lower() for p in get_authorized_watched_providers(config_db_path)]
    tmdb_session = get_tmdb_session_id(config_db_path)
    tmdb_user = get_tmdb_user(config_db_path)
    if (
        tmdb_session
        and tmdb_user
        and tmdb_session not in ("empty_setting", "")
        and tmdb_user not in ("empty_setting", "")
        and "tmdb" not in providers
    ):
        providers.append("tmdb")
    return providers


def _get_watchlist_show_ids(lists_db_path, config_db_path):
    """
    Returns a deduplicated list of positive integer show TMDB IDs from watchlists
    belonging to the user's authorized providers.
    """
    if not lists_db_path or not config_db_path:
        return []

    providers = _get_authorized_watchlist_providers(config_db_path)
    if not providers:
        return []

    placeholders = ",".join("?" for _ in providers)
    query = f"""
        SELECT DISTINCT li.tmdb_id
        FROM list_items li
        JOIN lists l ON li.list_id = l.list_id
        WHERE li.media_type IN ('show', 'tvshow', 'tv')
          AND li.tmdb_id IS NOT NULL
          AND TRIM(li.tmdb_id) != ''
          AND LOWER(l.source) IN ({placeholders})
          AND (
              LOWER(l.list_id) IN ('trakt:personal:watchlist', 'simkl:watchlist', 'mdblist:watchlist', 'tmdb:official:watchlist')
              OR LOWER(l.slug) IN ('watchlist', 'simkl-watchlist', 'mdblist-watchlist')
              OR (l.owned_by_user = 1 AND LOWER(TRIM(l.name)) = 'watchlist')
          )
    """

    show_ids = []
    seen = set()
    try:
        with db_connect(lists_db_path) as conn:
            rows = conn.execute(query, providers).fetchall()
        for (raw_id,) in rows:
            val_str = str(raw_id).strip()
            if val_str.isdigit():
                val_int = int(val_str)
                if val_int > 0 and val_int not in seen:
                    seen.add(val_int)
                    show_ids.append(val_int)
    except Exception as exc:
        log(f"[Orac] Error querying watchlist show IDs: {exc}", level=LOGERROR)
        return []

    log(f"[Orac] Loaded {len(show_ids)} unique show ID(s) from watchlists (providers={providers}).", level=LOGDEBUG)
    return show_ids


def get_next_episodes(
    tvshows_dynamic_db_path,
    tvshows_static_db_path,
    user=None,
    include_unaired=False,
    include_watchlists=False,
    lists_db_path=None,
    config_db_path=None,
):
    """
    Returns enriched next episode data (including show and episode info)
    excluding dropped shows. If user is None, calculates next episodes for
    all watched shows in the database regardless of username.
    If include_unaired is True, skips the air_date <= today filter.
    If include_watchlists is True, also includes the first unwatched regular
    episode (season > 0) for shows present on authorized providers' watchlists.
    """
    try:
        starttime = time()
        watchlist_show_ids = []
        if include_watchlists and lists_db_path and config_db_path:
            watchlist_show_ids = _get_watchlist_show_ids(lists_db_path, config_db_path)

        with db_connect(tvshows_dynamic_db_path) as dynamic_conn, \
             db_connect(tvshows_static_db_path) as static_conn:

            if user in ("empty_setting", ""):
                user = None

            # Attach the dynamic DB to the static connection for JOINs
            static_conn.execute(f"ATTACH DATABASE ? AS dynamic_db", (tvshows_dynamic_db_path,))
            cursor = static_conn.cursor()

            watchlist_cte = ""
            watchlist_union = ""
            if watchlist_show_ids:
                wl_placeholders = ",".join("?" for _ in watchlist_show_ids)
                watchlist_cte = f""",
                WatchlistFirstUnwatched AS (
                    SELECT show_id, tmdb_id, NULL AS watched_at
                    FROM (
                        SELECT
                            ae.show_id,
                            ae.tmdb_id,
                            ROW_NUMBER() OVER(PARTITION BY ae.show_id ORDER BY ae.season, ae.episode_number) AS w_rn
                        FROM AllEpisodes ae
                        WHERE ae.show_id IN ({wl_placeholders})
                          AND ae.season > 0
                          AND ae.show_id NOT IN (SELECT show_id FROM PartiallyWatched)
                          AND ae.show_id NOT IN (
                              SELECT lfw.show_id
                              FROM LastFullyWatched lfw
                              JOIN AllEpisodes ae2 ON lfw.show_id = ae2.show_id AND ae2.rn = lfw.last_watched_rn + 1
                          )
                          AND ae.tmdb_id NOT IN (
                              SELECT tmdb_id FROM UserWatchedEpisodes
                              WHERE percent_watched >= 80 OR watched_status = 2
                          )
                    )
                    WHERE w_rn = 1
                )"""
                watchlist_union = """
                    UNION
                    SELECT show_id, tmdb_id, watched_at FROM WatchlistFirstUnwatched"""

            # This query calculates the next episode to watch on the fly.
            # It prioritizes partially watched episodes, then the next unwatched episode after the last watched one.
            query = f"""
                WITH AllEpisodes AS (
                    SELECT
                        show_id,
                        season,
                        episode_number,
                        tmdb_id,
                        ROW_NUMBER() OVER(PARTITION BY show_id ORDER BY season, episode_number) as rn
                    FROM episodes
                    WHERE air_date IS NOT NULL
                      AND TRIM(air_date) != ''
                      AND (? = 1 OR DATE(air_date) <= DATE('now'))
                ),
                UserWatchedEpisodes AS (
                    SELECT
                        ae.show_id,
                        ae.season,
                        ae.episode_number,
                        ae.tmdb_id,
                        ae.rn,
                        MAX(we.percent_watched) AS percent_watched,
                        MAX(we.watched_at) AS watched_at,
                        MAX(we.watched_status) AS watched_status
                    FROM AllEpisodes ae
                    JOIN dynamic_db.watched_episodes we ON ae.tmdb_id = we.tmdb_id
                    WHERE (? IS NULL OR we.user = ? COLLATE NOCASE)
                    GROUP BY ae.show_id, ae.season, ae.episode_number, ae.tmdb_id, ae.rn
                ),
                PartiallyWatched AS (
                    SELECT
                        show_id,
                        tmdb_id,
                        watched_at
                    FROM UserWatchedEpisodes
                    WHERE (percent_watched > 0 AND percent_watched < 80) OR watched_status = 1
                ),
                LastFullyWatched AS (
                    SELECT
                        show_id,
                        MAX(rn) as last_watched_rn,
                        MAX(watched_at) as last_watched_at
                    FROM UserWatchedEpisodes
                    WHERE percent_watched >= 80 OR watched_status = 2
                    GROUP BY show_id
                ){watchlist_cte},
                NextEpisodeCandidates AS (
                    SELECT show_id, tmdb_id, watched_at FROM PartiallyWatched
                    UNION
                    SELECT
                        lfw.show_id,
                        ae.tmdb_id,
                        lfw.last_watched_at as watched_at
                    FROM LastFullyWatched lfw
                    JOIN AllEpisodes ae ON lfw.show_id = ae.show_id AND ae.rn = lfw.last_watched_rn + 1
                    WHERE lfw.show_id NOT IN (SELECT show_id FROM PartiallyWatched){watchlist_union}
                )
                SELECT
                    e.episode_trakt_id,
                    s.title,
                    s.year AS show_year,
                    s.overview AS show_overview,
                    s.show_trakt_id,
                    s.show_tmdb_id,
                    s.network,
                    s.imdb_id AS show_imdb_id,
                    s.poster_path AS show_poster_path,
                    s.fanart_path AS show_fanart_path,
                    s.thumbnail_path AS show_thumbnail_path,
                    s.clearlogo_path AS show_clearlogo_path,
                    s.landscape_path AS show_landscape_path,
                    e.season,
                    e.episode_number,
                    e.episode_title,
                    COALESCE(NULLIF(e.episode_overview, ''), s.overview) AS episode_overview,
                    e.tmdb_id,
                    e.imdb_id,
                    e.tvdb_id,
                    e.air_date,
                    e.runtime,
                    e.episode_type,
                    e.original_title,
                    e.rating AS episode_rating,
                    e.episode_poster_path,
                    e.episode_fanart_path,
                    e.episode_clearlogo_path,
                    e.episode_landscape_path,
                    e.episode_thumbnail_path,
                    e.intro,
                    e.outro,
                    COALESCE(nec.watched_at, we.watched_at) AS last_watched_at,
                    COALESCE(we.percent_watched, 0) AS percent_watched
                FROM NextEpisodeCandidates nec
                JOIN episodes AS e ON nec.tmdb_id = e.tmdb_id
                JOIN shows AS s ON nec.show_id = s.show_tmdb_id
                LEFT JOIN (
                    SELECT tmdb_id, MAX(watched_at) AS watched_at, MAX(percent_watched) AS percent_watched
                    FROM dynamic_db.watched_episodes
                    WHERE (? IS NULL OR user = ? COLLATE NOCASE)
                    GROUP BY tmdb_id
                ) AS we ON e.tmdb_id = we.tmdb_id
                WHERE (s.dropped IS NULL OR s.dropped = 0)
                ORDER BY last_watched_at DESC, s.title ASC;
            """

            query_params = [1 if include_unaired else 0, user, user]
            if watchlist_show_ids:
                query_params.extend(watchlist_show_ids)
            query_params.extend([user, user])

            cursor.execute(query, query_params)
            rows = cursor.fetchall()
            columns = [desc[0] for desc in cursor.description]
            results = [dict(zip(columns, row)) for row in rows]
            log(f"[Orac] Retrieved {len(results)} next episodes (user filter: {repr(user)}) in {time() - starttime:.2f} seconds", level=LOGDEBUG)


            # Format show and episode artwork paths and parse segments
            from resources.lib.formatting_utils import format_image_url
            for r in results:
                for seg_key in ('intro', 'outro'):
                    val = r.get(seg_key)
                    if val and isinstance(val, str):
                        try:
                            r[seg_key] = json.loads(val)
                        except Exception:
                            pass
                    elif val == '':
                        r[seg_key] = None
                # Show artwork
                r["show_poster_path"] = format_image_url(r.get("show_poster_path"), "w780")
                r["show_fanart_path"] = format_image_url(r.get("show_fanart_path"), "w1280")
                r["show_thumbnail_path"] = format_image_url(r.get("show_thumbnail_path"), "w780")
                r["show_clearlogo_path"] = format_image_url(r.get("show_clearlogo_path"), "w500")
                r["show_landscape_path"] = format_image_url(r.get("show_landscape_path"), "w1280")
                # Episode artwork
                r["episode_poster_path"] = format_image_url(r.get("episode_poster_path"), "w780")
                r["episode_fanart_path"] = format_image_url(r.get("episode_fanart_path"), "w1280")
                r["episode_clearlogo_path"] = format_image_url(r.get("episode_clearlogo_path"), "w500")
                r["episode_landscape_path"] = format_image_url(r.get("episode_landscape_path"), "w1280")
                r["episode_thumbnail_path"] = format_image_url(r.get("episode_thumbnail_path"), "w780")

            if results:
                local_media_map = {}
                if config_db_path:
                    try:
                        import os as _os
                        from resources.lib.media_inspector import (
                            normalize_video_dimensions,
                            parse_filename_media_info,
                        )
                        with db_connect(config_db_path) as cfg_conn:
                            dl_rows = cfg_conn.execute(
                                """
                                SELECT tmdb_id, season, episode, dest_path, quality, release_name FROM downloads
                                WHERE media_type = 'episode' AND status = 'completed'
                                  AND tmdb_id IS NOT NULL AND season IS NOT NULL AND episode IS NOT NULL
                                """
                            ).fetchall()
                            for t_id, s_num, e_num, d_path, d_quality, d_release in dl_rows:
                                if d_path and _os.path.isfile(d_path):
                                    try:
                                        key = (int(t_id), int(s_num), int(e_num))
                                    except (ValueError, TypeError):
                                        continue
                                    fn_meta = parse_filename_media_info(d_release or d_path) or {}
                                    raw_q = (d_quality or "").strip() or fn_meta.get("quality") or ""
                                    w, h, q = normalize_video_dimensions(
                                        fn_meta.get("width", 0),
                                        fn_meta.get("height", 0),
                                        raw_q,
                                    )
                                    local_media_map[key] = {
                                        "quality": q or "",
                                        "width": w,
                                        "height": h,
                                        "video_codec": fn_meta.get("video_codec") or "",
                                        "audio_codec": fn_meta.get("audio_codec") or "",
                                    }
                            try:
                                lib_rows = cfg_conn.execute(
                                    """
                                    SELECT tmdb_id, season, episode, path, resolution, width, height, video_codec, audio_codec
                                    FROM local_media_library
                                    WHERE media_type IN ('episode', 'show')
                                      AND tmdb_id IS NOT NULL AND season IS NOT NULL AND episode IS NOT NULL
                                    """
                                ).fetchall()
                                for t_id, s_num, e_num, l_path, l_res, l_w, l_h, l_vc, l_ac in lib_rows:
                                    if l_path and _os.path.isfile(l_path):
                                        try:
                                            key = (int(t_id), int(s_num), int(e_num))
                                        except (ValueError, TypeError):
                                            continue
                                        existing = local_media_map.get(key) or {}
                                        fn_meta = parse_filename_media_info(l_path) or {}
                                        raw_q = (
                                            (l_res or "").strip()
                                            or existing.get("quality")
                                            or fn_meta.get("quality")
                                            or ""
                                        )
                                        w, h, q = normalize_video_dimensions(l_w, l_h, raw_q)
                                        local_media_map[key] = {
                                            "quality": q or existing.get("quality") or "",
                                            "width": w or existing.get("width") or 0,
                                            "height": h or existing.get("height") or 0,
                                            "video_codec": (l_vc or "").strip() or existing.get("video_codec") or fn_meta.get("video_codec") or "",
                                            "audio_codec": (l_ac or "").strip() or existing.get("audio_codec") or fn_meta.get("audio_codec") or "",
                                        }
                            except Exception:
                                pass
                    except Exception as _e:
                        log(f"[Orac] Next episodes local download lookup failed: {_e}", level=LOGDEBUG)
                for r in results:
                    try:
                        key = (
                            int(r.get("show_tmdb_id") or r.get("tmdb_id") or 0),
                            int(r.get("season") or 0),
                            int(r.get("episode_number") or 0),
                        )
                        media_meta = local_media_map.get(key)
                        r["has_local_download"] = media_meta is not None
                        if media_meta is not None:
                            r["local_media"] = media_meta
                    except (ValueError, TypeError):
                        r["has_local_download"] = False

            return results

    except Exception as e:
        log(f"[Orac] Error retrieving next episodes: {e}", level=LOGERROR)
        return []
