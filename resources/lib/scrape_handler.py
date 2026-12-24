import asyncio
import os
from urllib.parse import quote
from resources.lib.db_utils import db_connect
import json
import sqlite3
import math
import time
import re
from resources.lib.log_utils import log, LOGERROR, LOGINFO, LOGWARNING, LOGDEBUG
from resources.lib.config_handler import get_all_config
from resources.lib.debrid_resolver import check_all_debrids_parallel, rank_and_filter_cached_results

_RE_DV = re.compile(r'(?<![a-z0-9])(dolby[\s._-]?vision|dovi|dv)(?![a-z0-9])', re.IGNORECASE)
_RE_HDR_COMPAT = re.compile(r'(?<![a-z0-9])(hdr(?!ip)(?:[\s._-]?10(?:p|plus|\+)?)?|hlg)(?![a-z0-9])', re.IGNORECASE)


def is_dv_only_source(item):
    """Returns True when a source is tagged Dolby Vision without HDR/HDR10/HDR10+/HLG compatibility."""
    if not isinstance(item, dict):
        return False
    parts = [
        str(item.get(k) or "")
        for k in ("name", "display_name", "release_name", "extraInfo", "info")
    ]
    for path_key in ("local_path", "file_path"):
        raw_path = item.get(path_key)
        if raw_path:
            parts.append(os.path.basename(str(raw_path)))
    haystack = " ".join(parts)
    return bool(_RE_DV.search(haystack)) and not bool(_RE_HDR_COMPAT.search(haystack))


async def handle_scrape_request(query, scraper_manager, movies_db, tvshows_db, tmdb_handler=None, results_limit=0, global_loop=None, config_db_path=None, anime_service=None):
    """
    Handles a scrape request, enriching metadata if needed and optionally using racing mode.
    Supports both standard TMDB scrape requests and native AniList anime scrape requests.
    """
    tmdb_id = query.get("tmdb_id", [None])[0]
    anilist_id_param = query.get("anilist_id", [None])[0]
    item_type = query.get("item_type", ["episode" if anilist_id_param else "movie"])[0]
    provider = query.get("provider", [None])[0] or query.get("scraper", [None])[0]
    search_type = query.get("search_type", ["sources"])[0]
    strict_dedupe = query.get("strict_dedupe", ["false"])[0].lower() == 'true'
    orac_scraping_pref = query.get("orac_scraping", ["true"])[0].lower() == 'true'
    check_debrid_pref = query.get("check_debrid", ["true"])[0].lower() == 'true'
    use_local = query.get("use_local", ["false"])[0].lower() == 'true'
    allow_dv_only = query.get("allow_dv_only", ["true"])[0].lower() not in ("false", "0", "no")
    filtered_dv_only_count = 0

    if anime_service is None:
        try:
            from resources.lib.anime_service import AnimeCoordinateService
            anime_service = AnimeCoordinateService()
        except Exception as e_as:
            log(f"[ScrapeHandler] Could not initialize AnimeCoordinateService: {e_as}", level=LOGDEBUG)

    anime_context = None
    anime_aliases_info = None
    resolved_abs_episode = None

    # 0. Native Anime Coordinate Resolution (when anilist_id is provided)
    if anilist_id_param:
        try:
            al_id = int(anilist_id_param)
            raw_ep = query.get("absolute_episode", query.get("episode", [None]))[0]
            resolved_abs_episode = int(raw_ep) if raw_ep is not None else 1
            if anime_service:
                anime_context = anime_service.resolve_anime_to_western(al_id, resolved_abs_episode)
                anime_aliases_info = anime_service.get_search_aliases({"anilist_id": al_id})
                if anime_context and anime_context.get("tmdb_id") and not tmdb_id:
                    tmdb_id = str(anime_context["tmdb_id"])
                    query["tmdb_id"] = [tmdb_id]
                if anime_context and anime_context.get("media_type") == "movie":
                    item_type = "movie"
                    query["item_type"] = ["movie"]
                elif anime_context and anime_context.get("season") is not None and anime_context.get("episode") is not None:
                    item_type = "episode"
                    query["item_type"] = ["episode"]
                    query["season"] = [str(anime_context["season"])]
                    query["episode"] = [str(anime_context["episode"])]
        except Exception as e_al:
            log(f"[ScrapeHandler] Error resolving anilist_id {anilist_id_param}: {e_al}", level=LOGWARNING)

    if not tmdb_id and not anilist_id_param:
        return 400, json.dumps({"success": False, "error": "tmdb_id or anilist_id is required"}), "application/json"

    # 1. Metadata Enrichment
    scrape_data = _flatten_query_params(query)
    
    # If missing title/year/imdb, OR if it's an episode and missing show title or show IMDB, try to fetch from local DB
    is_episode = (item_type == "episode")
    needs_enrichment = not scrape_data.get("title") or not scrape_data.get("year")
    if is_episode and (not scrape_data.get("tvshowtitle") or not scrape_data.get("show_imdb")):
        needs_enrichment = True

    if needs_enrichment and tmdb_id:
         # Try local DB first
         db_data = _get_metadata_from_db(
             tmdb_id, item_type, movies_db, tvshows_db,
             season=scrape_data.get("season"),
             episode=scrape_data.get("episode")
         )
         if db_data:
             log(f"[ScrapeHandler] Enriched metadata from DB for TMDB ID {tmdb_id}: {db_data.get('title') or db_data.get('tvshowtitle')}", level=LOGINFO)
             # Update scrape_data with db_data, prioritizing query params if they exist
             for k, v in db_data.items():
                 if not scrape_data.get(k):
                     scrape_data[k] = v
             # Special case for imdb_id: if we found a show IMDB, make sure it's in scrape_data['imdb']
             if db_data.get('imdb_id'):
                 scrape_data['show_imdb'] = db_data['imdb_id']
         
         # Fallback to TMDb API if still missing critical data and we have a handler
         if tmdb_handler:
             still_needs = not scrape_data.get("title") and not scrape_data.get("tvshowtitle")
             if is_episode and not scrape_data.get("air_date"): still_needs = True
             if is_episode and not scrape_data.get("show_imdb"): still_needs = True
             
             if still_needs:
                 log(f"[ScrapeHandler] Metadata still missing for {tmdb_id}, trying TMDb API fallback...", level=LOGINFO)
                 tmdb_data = _get_metadata_from_tmdb(
                     tmdb_id, item_type, tmdb_handler,
                     season=scrape_data.get("season"),
                     episode=scrape_data.get("episode")
                 )
                 if tmdb_data:
                     log(f"[ScrapeHandler] Enriched metadata from TMDb API for {tmdb_id}.", level=LOGINFO)
                     for k, v in tmdb_data.items():
                         if not scrape_data.get(k):
                             scrape_data[k] = v
                     if is_episode and tmdb_data.get('imdb_id'):
                         scrape_data['show_imdb'] = tmdb_data['imdb_id']

    # 1b. Date-Based & Daily Show Detection (e.g. Jeopardy, Wheel of Fortune, Late Night, News)
    air_date = scrape_data.get('air_date') or scrape_data.get('premiered')
    ep_title = scrape_data.get('title') or scrape_data.get('ep_name') or ''
    show_number = None

    if ep_title:
        m_num = re.search(r'(?:show|ep|episode)?[.-]?#?(\d{2,6})', ep_title, re.I)
        if m_num:
            show_number = m_num.group(1)

    if air_date:
        m_date = re.search(r'(\d{4})[-./\s](\d{1,2})[-./\s](\d{1,2})', str(air_date))
        if m_date:
            y, m, d = m_date.group(1), m_date.group(2).zfill(2), m_date.group(3).zfill(2)
            scrape_data['air_date'] = f"{y}-{m}-{d}"
            scrape_data['premiered'] = f"{y}-{m}-{d}"
            scrape_data['date_dot'] = f"{y}.{m}.{d}"
            scrape_data['date_hyphen'] = f"{y}-{m}-{d}"
            scrape_data['date_space'] = f"{y} {m} {d}"
            if show_number:
                scrape_data['show_number'] = show_number

            show_title_lower = (scrape_data.get('tvshowtitle') or '').lower()
            genres = scrape_data.get('genre') or scrape_data.get('genres') or []
            genre_names = [g.get('name', '').lower() if isinstance(g, dict) else str(g).lower() for g in genres]

            is_daily = False
            daily_keywords = [
                'jeopardy', 'wheel of fortune', 'the daily show', 'tonight show',
                'late night', 'jimmy kimmel', 'stephen colbert', 'seth meyers',
                'good morning', 'today show', 'wwe monday night raw',
                'wwe friday night smackdown', 'aew collision', 'aew dynamite'
            ]
            if any(dk in show_title_lower for dk in daily_keywords):
                is_daily = True
            elif any(gn in ['news', 'talk'] for gn in genre_names):
                is_daily = True
            elif int(scrape_data.get('season') or 0) >= 1900:
                # 4-digit year as season number indicates daily broadcast / syndication
                is_daily = True
            elif int(scrape_data.get('episode') or 0) >= 60:
                # 60+ episodes in a single season is characteristic of daily soap operas / daytime shows
                is_daily = True
            elif query.get('is_daily', ['false'])[0].lower() in ('true', '1'):
                is_daily = True

            scrape_data['is_daily'] = is_daily
            if is_daily:
                scrape_data['date_hdlr'] = scrape_data['date_dot']
                log(f"[ScrapeHandler] Daily show detected: '{scrape_data.get('tvshowtitle')}', air_date={scrape_data['air_date']}, date_hdlr={scrape_data['date_dot']}, show_number={show_number}", level=LOGINFO)

            existing_aliases = list(scrape_data.get('aliases') or [])
            clean_show = re.sub(r"[!?:,.-]+", " ", scrape_data.get("tvshowtitle") or "").replace("'", "").replace('"', "").strip()
            clean_show = re.sub(r'\s+', ' ', clean_show)

            date_aliases = [
                f"{scrape_data.get('tvshowtitle')} {scrape_data['date_dot']}",
                f"{clean_show} {scrape_data['date_dot']}",
                f"{clean_show} {y}-{m}-{d}",
                f"{clean_show} {y} {m} {d}"
            ]
            if show_number:
                date_aliases.append(f"{clean_show} #{show_number}")
                date_aliases.append(f"{clean_show} {show_number}")

            for da in date_aliases:
                existing_aliases.append({
                    'title': da,
                    'is_date': True,
                    'air_date': f"{y}-{m}-{d}",
                    'premiered': f"{y}-{m}-{d}",
                    'date_dot': f"{y}.{m}.{d}",
                    'show_number': show_number
                })
            scrape_data['aliases'] = existing_aliases

    # Check if a Western tmdb_id maps to an Anime entry so we can enrich with Romaji & absolute episode aliases
    if anime_service and not anime_aliases_info and tmdb_id:
        try:
            if is_episode and scrape_data.get("season") and scrape_data.get("episode"):
                w_to_a = anime_service.resolve_western_to_anime(
                    int(tmdb_id), int(scrape_data["season"]), int(scrape_data["episode"]), media_type="show"
                )
                if w_to_a and w_to_a.get("success") and w_to_a.get("anilist_id"):
                    anime_context = w_to_a
                    resolved_abs_episode = w_to_a.get("absolute_episode")
                    anime_aliases_info = anime_service.get_search_aliases(
                        {"anilist_id": w_to_a["anilist_id"], "tmdb_id": int(tmdb_id)},
                        episode_num=resolved_abs_episode,
                    )
            else:
                cand_aliases = anime_service.get_search_aliases({"tmdb_id": int(tmdb_id)})
                if cand_aliases and (cand_aliases.get("ids") or {}).get("anilist_id"):
                    anime_aliases_info = cand_aliases
        except Exception as e_wa:
            log(f"[ScrapeHandler] Western->Anime alias check error: {e_wa}", level=LOGDEBUG)

    # Apply Anime Romaji titles, synonyms, and absolute episode metadata to scrape_data
    if anime_aliases_info:
        ids_map = anime_aliases_info.get("ids") or {}
        romaji_list = anime_aliases_info.get("romaji") or []
        english_list = anime_aliases_info.get("english") or []
        all_titles = anime_aliases_info.get("all_titles") or []
        romaji_primary = romaji_list[0] if romaji_list else (all_titles[0] if all_titles else "")
        english_primary = english_list[0] if english_list else romaji_primary

        scrape_data["is_anime"] = True
        if ids_map.get("anilist_id"):
            scrape_data["anilist_id"] = ids_map["anilist_id"]
        if ids_map.get("mal_id"):
            scrape_data["mal_id"] = ids_map["mal_id"]
        if ids_map.get("imdb_id") and not scrape_data.get("imdb_id"):
            scrape_data["imdb_id"] = ids_map["imdb_id"]
            if is_episode and not scrape_data.get("show_imdb"):
                scrape_data["show_imdb"] = ids_map["imdb_id"]
        if romaji_primary:
            scrape_data["romaji_title"] = romaji_primary
        if resolved_abs_episode is not None:
            scrape_data["absolute_episode"] = int(resolved_abs_episode)

        # Fallback title/year/season/episode if TMDB enrichment was unavailable
        if is_episode:
            if not scrape_data.get("tvshowtitle") and (english_primary or romaji_primary):
                scrape_data["tvshowtitle"] = english_primary or romaji_primary
            if not scrape_data.get("season"):
                scrape_data["season"] = str((anime_context or {}).get("season") or 1)
            if not scrape_data.get("episode"):
                scrape_data["episode"] = str((anime_context or {}).get("episode") or resolved_abs_episode or 1)
        else:
            if not scrape_data.get("title") and (english_primary or romaji_primary):
                scrape_data["title"] = english_primary or romaji_primary

        if not scrape_data.get("year") and anime_aliases_info.get("season_year"):
            scrape_data["year"] = str(anime_aliases_info["season_year"])

        # Enrich scrape_data['aliases'] with all Romaji, English, and synonym variants + abs_ep marker
        existing_aliases = list(scrape_data.get("aliases") or [])
        seen_alias_titles = {
            (a.get("title") if isinstance(a, dict) else str(a)).lower()
            for a in existing_aliases
            if a
        }
        for t_var in all_titles:
            if not t_var:
                continue
            # Skip non-ASCII Kanji/Kana in ASCII-only torrent title matching unless needed
            if not any(ord(c) < 128 and c.isalnum() for c in t_var):
                continue
            if t_var.lower() not in seen_alias_titles:
                seen_alias_titles.add(t_var.lower())
                existing_aliases.append({
                    "title": t_var,
                    "country": "jp",
                    "is_anime": True,
                    "abs_ep": resolved_abs_episode,
                })
        scrape_data["aliases"] = existing_aliases
        scrape_data["anime_search_queries"] = anime_aliases_info.get("search_queries") or []
        log(
            f"[ScrapeHandler] Enriched anime scrape_data: anilist={scrape_data.get('anilist_id')}, "
            f"romaji='{romaji_primary}', abs_ep={resolved_abs_episode}, "
            f"S{scrape_data.get('season')}E{scrape_data.get('episode')}, aliases={len(existing_aliases)}",
            level=LOGINFO,
        )

    # Country-suffix and country code handling for TV shows & movies
    check_title_val = scrape_data.get("tvshowtitle") or scrape_data.get("title") or ""
    if check_title_val:
        existing_aliases = list(scrape_data.get("aliases") or [])
        seen_aliases = {
            (a.get("title") if isinstance(a, dict) else str(a)).strip().lower()
            for a in existing_aliases
            if a
        }
        if check_title_val.strip().lower():
            seen_aliases.add(check_title_val.strip().lower())

        # Check for country suffixes like "Survivor USA", "Survivor (US)", "Ghosts (UK)"
        m_c = re.search(r'[\s._\-\[\(]+(US|USA|UK|GB|AU|NZ|CA)[\s._\-\]\)]*$', check_title_val, re.I)
        if m_c:
            base = check_title_val[:m_c.start()].strip()
            c_code = m_c.group(1).upper()
            if base:
                if base.lower() not in seen_aliases:
                    seen_aliases.add(base.lower())
                    existing_aliases.append({"title": base, "country": ""})
                
                # Add country variants for this base title
                country_variants = [f"{base} {c_code}", f"{base} ({c_code})"]
                if c_code in ('US', 'USA'):
                    country_variants.extend([f"{base} US", f"{base} USA", f"{base} (US)", f"{base} (USA)"])
                elif c_code in ('UK', 'GB'):
                    country_variants.extend([f"{base} UK", f"{base} GB", f"{base} (UK)", f"{base} (GB)"])
                
                for var in country_variants:
                    if var.lower() not in seen_aliases:
                        seen_aliases.add(var.lower())
                        existing_aliases.append({"title": var, "country": ""})
                
                # Update tvshowtitle to clean base title so scrapers searching by text search the canonical show name
                if scrape_data.get("tvshowtitle"):
                    scrape_data["tvshowtitle"] = base

        # Also check country metadata (e.g. country = 'US' or origin_country has 'US')
        c_meta = scrape_data.get("country") or scrape_data.get("origin_country") or ""
        if isinstance(c_meta, list) and c_meta:
            c_meta = c_meta[0]
        c_code_meta = str(c_meta).upper().strip()
        if c_code_meta in ('US', 'USA', 'UK', 'GB', 'AU', 'NZ', 'CA'):
            curr_title = scrape_data.get("tvshowtitle") or scrape_data.get("title") or check_title_val
            variants = [f"{curr_title} {c_code_meta}", f"{curr_title} ({c_code_meta})"]
            if c_code_meta in ('US', 'USA'):
                variants.extend([f"{curr_title} US", f"{curr_title} USA", f"{curr_title} (US)", f"{curr_title} (USA)"])
            elif c_code_meta in ('UK', 'GB'):
                variants.extend([f"{curr_title} UK", f"{curr_title} GB", f"{curr_title} (UK)", f"{curr_title} (GB)"])
            for var in variants:
                if var.lower() not in seen_aliases:
                    seen_aliases.add(var.lower())
                    existing_aliases.append({"title": var, "country": ""})

        scrape_data["aliases"] = existing_aliases

    # Ensure 'imdb' and 'tmdb_id' keys exist for scrapers as strings.
    for key in ["imdb", "imdb_id", "tmdb_id", "episode_imdb", "show_imdb"]:
        val = scrape_data.get(key)
        if isinstance(val, list) and len(val) > 0:
            scrape_data[key] = str(val[0])
        elif val is not None:
            scrape_data[key] = str(val)

    if is_episode:
        # Priority for episode_imdb: scrape_data > query > None
        if not scrape_data.get("episode_imdb"):
            if scrape_data.get("imdb_id") and scrape_data.get("show_imdb") and scrape_data.get("imdb_id") != scrape_data.get("show_imdb"):
                scrape_data["episode_imdb"] = scrape_data["imdb_id"]
            else:
                scrape_data["episode_imdb"] = scrape_data.get("imdb_id") if not scrape_data.get("show_imdb") else None
            
        show_imdb = scrape_data.get("show_imdb") or scrape_data.get("imdb_id")
        scrape_data["show_imdb"] = show_imdb
        # Traditionally, many scrapers expect 'imdb' to be the Show ID for TV searches
        scrape_data["imdb"] = show_imdb
    elif scrape_data.get("imdb_id") and not scrape_data.get("imdb"):
        scrape_data["imdb"] = scrape_data["imdb_id"]

    if not scrape_data.get("title") and not scrape_data.get("tvshowtitle"):
        return 404, json.dumps({"success": False, "error": f"No media data found for tmdb_id {tmdb_id}"}), "application/json"

    cfg = get_all_config(config_db_path) if config_db_path else {}
    en_enabled = cfg.get('provider.easynews', 'false').lower() in ('true', '1')
    en_user = cfg.get('easynews_user')
    en_pwd = cfg.get('easynews_password')
    run_easynews = en_enabled and en_user and en_pwd and en_user != 'empty_setting' and en_pwd != 'empty_setting'

    # 2. Scraper Execution
    if provider:
        if provider.lower() == 'easynews':
            primary_providers = []
            background_providers = []
        else:
            primary_providers = [{"name": provider, "active": 1, "total_scrapes": 0}]
            background_providers = []
    else:
        # Get all scrapers ordered by score desc from DB
        all_scrapers = scraper_manager.db.get_all_scrapers()
        
        # Filter candidate scrapers according to client preferences
        candidate_scrapers = []
        for s in all_scrapers:
            if s.get('active', 1) != 1:
                continue
            if not orac_scraping_pref:
                continue
            candidate_scrapers.append(s)

        # For daily/syndicated shows, prioritize text-based scrapers over Stremio/IMDb-manifest proxies
        if scrape_data.get('is_daily'):
            stremio_only = {'comet', 'torz', 'torrentio', 'mediafusion', 'aiostreams', 'meteor'}
            text_scrapers = [s for s in candidate_scrapers if s.get('name') not in stremio_only]
            stremio_scrapers = [s for s in candidate_scrapers if s.get('name') in stremio_only]
            candidate_scrapers = text_scrapers + stremio_scrapers

        # For daily shows, select top 4 candidate scrapers so multiple text trackers run in primary
        num_primary = 4 if scrape_data.get('is_daily') else 2
        primary_providers = candidate_scrapers[:num_primary]
        background_providers = candidate_scrapers[2:] + [s for s in all_scrapers if s.get('active', 1) == 0]
    
    # Launch concurrent Easynews search task if enabled
    easynews_task = None
    if run_easynews and (not provider or provider.lower() == 'easynews'):
        from resources.lib.easynews_client import search_easynews
        easynews_task = asyncio.create_task(asyncio.to_thread(search_easynews, scrape_data, cfg, 8.0))

    # Launch concurrent local folder scan task if requested by client
    local_task = None
    if use_local and config_db_path:
        from resources.lib.local_folders_handler import scan_local_media_folders
        local_title = (
            scrape_data.get('title') if item_type == 'movie'
            else (scrape_data.get('tvshowtitle') or scrape_data.get('title'))
        ) or ''
        local_task = asyncio.create_task(asyncio.to_thread(
            scan_local_media_folders,
            config_db_path=config_db_path,
            folder_id='all',
            media_type='movie' if item_type == 'movie' else 'show',
            title=local_title,
            year=scrape_data.get('year'),
            season=scrape_data.get('season'),
            episode=scrape_data.get('episode'),
            aliases=scrape_data.get('aliases'),
        ))

    # Extract names for the stats keys
    primary_names = [p['name'] for p in primary_providers]
    log(f"[ScrapeHandler] Primary scrapers (top {len(primary_names)}): {primary_names}", level=LOGINFO)
    
    # phase 1: Primary (Exploit) - results returned to user
    results = []
    primary_stats = {p: {"results": [], "winner": False, "time_seconds": 1.0} for p in primary_names}
    
    try:
        if results_limit > 0 and len(primary_providers) > 1:
            log(f"[ScrapeHandler] Racing primary providers (limit {results_limit}): {primary_names}", level=LOGINFO)
            await asyncio.wait_for(
                _run_scrapers_racing_shared(scraper_manager, primary_providers, scrape_data, search_type, results_limit, query, results, primary_stats),
                timeout=15.0
            )
        elif primary_providers:
            log(f"[ScrapeHandler] Standard primary providers: {primary_names}", level=LOGINFO)
            await asyncio.wait_for(
                _run_scrapers_standard_shared(scraper_manager, primary_providers, scrape_data, search_type, query, results, primary_stats),
                timeout=10.0
            )
    except asyncio.TimeoutError:
        log(f"[ScrapeHandler] Primary scrape timeout reached (10s). Found {len(results)} results so far.", level=LOGWARNING)

    # Update scores for primary providers (if we have any stats)
    if primary_stats:
        _update_scraper_scores(scraper_manager.db, primary_stats, is_primary_batch=True)

    # Phase 2: Background (Explore) - fire and forget strictly in background to train scores
    if background_providers:
        log(f"[ScrapeHandler] Starting fire-and-forget background exploration for: {[p['name'] for p in background_providers]}", level=LOGDEBUG)
        asyncio.create_task(_run_exploration(scraper_manager, background_providers, scrape_data, search_type, query))

    # Await concurrent Easynews results if task was launched
    easynews_results = []
    if easynews_task:
        try:
            easynews_results = await easynews_task
        except Exception as e:
            log(f"[ScrapeHandler] Error in Easynews scraping: {e}", level=LOGERROR)

    if easynews_results:
        try:
            from resources.scrapers.modules import source_utils as _su
            undesirables = _su.get_undesirables()
            if undesirables:
                filtered_en = []
                for en_item in easynews_results:
                    raw_name = str(en_item.get('name') or en_item.get('display_name') or '').lower()
                    norm_name = re.sub(r'[\s_\-]+', '.', raw_name)
                    if _su.remove_undesirables(raw_name, undesirables) or _su.remove_undesirables(norm_name, undesirables):
                        continue
                    filtered_en.append(en_item)
                if len(filtered_en) != len(easynews_results):
                    log(
                        f"[ScrapeHandler] Filtered {len(easynews_results) - len(filtered_en)} undesirable Easynews result(s).",
                        level=LOGDEBUG,
                    )
                easynews_results = filtered_en
        except Exception as e:
            log(f"[ScrapeHandler] Easynews undesirables filter error: {e}", level=LOGDEBUG)

    # 3. Post-processing (Deduplicate and Sort)
    final_results = _process_results(results, strict_dedupe)

    if not allow_dv_only:
        if easynews_results:
            before_en = len(easynews_results)
            easynews_results = [item for item in easynews_results if not is_dv_only_source(item)]
            filtered_dv_only_count += before_en - len(easynews_results)
        if final_results:
            before_res = len(final_results)
            final_results = [item for item in final_results if not is_dv_only_source(item)]
            filtered_dv_only_count += before_res - len(final_results)

    debrid_checked = False
    if config_db_path and check_debrid_pref:
        try:
            debrid_keys = ['tb.token', 'pm.token', 'rd.token', 'oc.token', 'ed.token', 'ad.token']
            has_debrid = any(cfg.get(k) and cfg.get(k) != 'empty_setting' for k in debrid_keys)
            
            cache_map = {}
            if has_debrid and final_results:
                log(f"[ScrapeHandler] Checking debrid cache for {len(final_results)} scraped results...", level=LOGINFO)
                hashes = [item.get('hash') for item in final_results if item.get('hash')]
                if hashes:
                    cache_map = await asyncio.to_thread(check_all_debrids_parallel, hashes, cfg)
                    debrid_checked = True

            # Rank and filter cached torrents and merge with direct Easynews results
            if cache_map or easynews_results:
                final_results = await asyncio.to_thread(
                    rank_and_filter_cached_results,
                    final_results,
                    cache_map,
                    cfg,
                    search_info=scrape_data,
                    extra_direct_results=easynews_results,
                    pre_resolve_top=True
                )
                debrid_checked = True
                log(f"[ScrapeHandler] Cache & provider merge completed. {len(final_results)} playable streams available.", level=LOGINFO)
        except Exception as e:
            log(f"[ScrapeHandler] Error in debrid cache/resolve check: {e}", level=LOGERROR)
    elif easynews_results:
        final_results = await asyncio.to_thread(
            rank_and_filter_cached_results,
            final_results,
            {},
            cfg,
            search_info=scrape_data,
            extra_direct_results=easynews_results,
            pre_resolve_top=True
        )

    if local_task:
        local_results = []
        try:
            raw_local = await asyncio.wait_for(local_task, timeout=15.0) or []
            for rec in raw_local:
                fpath = rec.get('path') or ''
                if not fpath:
                    continue
                fname = rec.get('name') or os.path.basename(fpath)
                size_gb = float(rec.get('size_gb') or round((rec.get('size') or 0) / (1024 ** 3), 2))
                local_results.append({
                    'name': fname,
                    'display_name': fname,
                    'quality': rec.get('quality') or 'SD',
                    'size': size_gb,
                    'size_label': f'{size_gb:.2f} GB' if size_gb > 0 else 'N/A',
                    'extraInfo': rec.get('extraInfo') or 'LOCAL',
                    'provider': 'orac_local',
                    'debrid': 'local',
                    'cache_provider': 'Orac Local',
                    'scrape_provider': 'folders',
                    'is_local': True,
                    'is_platter': bool(rec.get('is_platter', False)),
                    'local_path': fpath,
                    'url': f'/api/local_folders/stream?file={quote(fpath)}',
                })
        except asyncio.TimeoutError:
            log("[ScrapeHandler] Local folder scan timed out after 15.0s; skipping slow local folders.", level=LOGWARNING)
        except Exception as e:
            log(f"[ScrapeHandler] Error in local folder scan: {e}", level=LOGERROR)
        if local_results:
            if not allow_dv_only:
                before_local = len(local_results)
                local_results = [item for item in local_results if not is_dv_only_source(item)]
                filtered_dv_only_count += before_local - len(local_results)
            if local_results:
                final_results = local_results + final_results

    if not allow_dv_only and filtered_dv_only_count > 0:
        log(f"[ScrapeHandler] Filtered out {filtered_dv_only_count} Dolby Vision-only source(s).", level=LOGINFO)

    if results_limit > 0:
        final_results = final_results[:results_limit]

    response_payload = {
        "success": True, 
        "results": final_results, 
        "count": len(final_results),
        "enriched": bool((tmdb_id or anilist_id_param) and not query.get("name")),
        "debrid_checked": debrid_checked,
        "filtered_dv_only": filtered_dv_only_count,
    }
    if anime_context:
        response_payload["anime_context"] = anime_context
    return 200, json.dumps(response_payload), "application/json"

async def _run_scrapers_standard_shared(scraper_manager, providers, data, search_type, query, shared_results, shared_stats):
    tasks = []
    for p_data in providers:
        name = p_data['name']
        is_active = p_data.get('active', 1) == 1
        total_scrapes = p_data.get('total_scrapes', 0)


        async def timed_scrape(n):
            start = time.time()
            try:
                log(f"[ScrapeHandler] Actually starting network request for '{n}'", level=LOGDEBUG)
                # Per-scraper timeout of 5 seconds
                res = await asyncio.wait_for(
                    scraper_manager.scrape_async(
                        n, data, search_type=search_type,
                        total_seasons=query.get('total_seasons', [None])[0],
                        bypass_filter=query.get('bypass_filter', ['false'])[0].lower() == 'true'
                    ),
                    timeout=5.0
                )
                duration = time.time() - start
                if res:
                    shared_results.extend(res)
                shared_stats[n]["results"] = res
                shared_stats[n]["time_seconds"] = duration
                return True
            except asyncio.TimeoutError:
                log(f"[ScrapeHandler] Scraper '{n}' timed out after 5s", level=LOGWARNING)
                shared_stats[n]["time_seconds"] = 5.0
                return False
            except Exception as e:
                log(f"[ScrapeHandler] Scraper '{n}' error: {e}", level=LOGERROR)
                shared_stats[n]["time_seconds"] = time.time() - start
                return False

        shared_stats[name] = {"results": [], "winner": False, "time_seconds": 1.0}
        tasks.append(asyncio.create_task(timed_scrape(name)))
    
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

async def _run_scrapers_racing_shared(scraper_manager, providers, data, search_type, limit, query, shared_results, shared_stats):
    tasks = {}
    for p_data in providers:
        name = p_data['name']
        is_active = p_data.get('active', 1) == 1
        total_scrapes = p_data.get('total_scrapes', 0)


        async def timed_scrape(n):
            start = time.time()
            try:
                log(f"[ScrapeHandler] Actually starting network request for '{n}' (racing)", level=LOGDEBUG)
                res = await asyncio.wait_for(
                    scraper_manager.scrape_async(
                        n, data, search_type=search_type,
                        total_seasons=query.get('total_seasons', [None])[0],
                        bypass_filter=query.get('bypass_filter', ['false'])[0].lower() == 'true'
                    ),
                    timeout=5.0
                )
                return n, res, time.time() - start
            except asyncio.TimeoutError:
                return n, [], 5.0
            except Exception as e:
                return n, [], time.time() - start

        shared_stats[name] = {"results": [], "winner": False, "time_seconds": 1.0}
        tasks[name] = asyncio.create_task(timed_scrape(name))
    
    winner_found = False
    for task_future in asyncio.as_completed(tasks.values()):
        try:
            name, res, duration = await task_future
            shared_stats[name]["results"] = res
            shared_stats[name]["time_seconds"] = duration

            if res:
                shared_results.extend(res)
                if not winner_found:
                    shared_stats[name]["winner"] = True
                    winner_found = True

                if len(shared_results) >= limit:
                    log(f"[ScrapeHandler] Racing: reached limit of {limit} results.", level=LOGINFO)
                    for t in tasks.values():
                        if not t.done(): t.cancel()
                    break
        except Exception as e:
            log(f"[ScrapeHandler] Racing task error: {e}", level=LOGERROR)

def _process_results(results, strict_dedupe=False):
    """Deduplicates and sorts results."""
    unique_sources = []
    seen_hashes = set()
    
    # Strict Dedupe Setup
    canonical_seen = set()
    
    for source in results:
        # Initial Hash-based dedupe (always on)
        if isinstance(source, dict) and 'hash' in source:
            if source['hash'] in seen_hashes:
                continue
            seen_hashes.add(source['hash'])
            
            # Strict Dedupe Logic
            if strict_dedupe and 'name' in source:
                try:
                    # 1. Lowercase
                    name = source['name'].lower()
                    
                    # 2. Strip suffixes
                    suffixes = ['.eztv', '.rarbg', '.jff', '.flux', '.rawr', '.fenix', '.mkv', '.mp4', '.avi']
                    for suffix in suffixes:
                        if name.endswith(suffix):
                            name = name[:-len(suffix)]
                            
                    # 3. Normalize punctuation
                    # Replace multiple dots with single dot
                    name = re.sub(r'\.+', '.', name)
                    # Replace . - or .- with -
                    name = name.replace('. -', '-').replace('.-', '-')
                    # Replace _ with .
                    name = name.replace('_', '.')
                    
                    # 4. Identify release group (last token after hyphen)
                    if '-' in name:
                        parts = name.rsplit('-', 1)
                        base_name = parts[0]
                        group = parts[1]
                    else:
                        base_name = name
                        group = "unknown"
                        
                    # 5. Construct canonical key
                    # canonical = f"{show}.{season_episode}.{quality}.{source}.{codec}-{group}"
                    # We accept that different trackers might have the same release. We want to dedupe identical releases.
                    # Actually, if we want to dedupe the SAME release from DIFFERENT sources/trackers, we need a key that describes the RELEASE itself.
                    # The user's requested key format: canonical = f"{show}.{season_episode}.{quality}.{source}.{codec}-{group}"
                    # BUT we don't have parsed fields for all of these reliably in 'source' dict at this stage without re-parsing.
                    # The user's instructions say:
                    # "Step 5 — Extract the “base name”. The base name is everything up to the release group: the.curse.of.oak.island.s13e11.1080p.web.h264"
                    # "Step 6 — Construct a canonical key: canonical = f"{show}.{season_episode}.{quality}.{source}.{codec}-{group}""
                    # Wait, if step 5 extracts the base name, then step 6 seems to IMPLY that the base name CONTAINS those parts.
                    # So essentially, Key = BaseName + Group.
                    
                    canonical_key = f"{base_name}-{group}-{source.get('quality', 'unknown')}"
                    
                    if canonical_key in canonical_seen:
                        continue # Skip duplicate
                    
                    canonical_seen.add(canonical_key)
                    
                except Exception as e:
                    # Logic failure shouldn't stop scraping
                    pass

        unique_sources.append(source)

    quality_order = {'4K': 0, '1080p': 1, '720p': 2, 'SD': 3, 'SCR': 4, 'CAM': 5}
    sorted_sources = sorted(
        unique_sources,
        key=lambda s: (
            quality_order.get(s.get('quality'), 99), 
            -s.get('seeders', 0)
        ) if isinstance(s, dict) else (99, 0)
    )
    return sorted_sources

def _get_metadata_from_db(tmdb_id, item_type, movies_db, tvshows_db, season=None, episode=None):
    """Fetches title/year/imdb and episode details from local DB."""
    try:
        if item_type == 'movie':
            with db_connect(movies_db) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT title, year, imdb_id FROM movies WHERE tmdb_id = ?", (tmdb_id,))
                row = cursor.fetchone()
                if row:
                    return {"title": row["title"], "year": str(row["year"]), "imdb_id": row["imdb_id"], "aliases": []}
        elif item_type == 'episode':
            with db_connect(tvshows_db) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                
                # 1. Try finding as a Show ID first
                cursor.execute("""
                    SELECT s.title as tvshowtitle, s.year, s.imdb_id, s.show_trakt_id
                    FROM shows s
                    WHERE s.show_tmdb_id = ?
                """, (tmdb_id,))
                row = cursor.fetchone()
                
                if row:
                    data = dict(row)
                    data['aliases'] = []
                    if 'show_imdb' not in data and 'imdb_id' in data: data['show_imdb'] = data['imdb_id']
                    if season is not None and episode is not None and row['show_trakt_id']:
                        try:
                            cursor.execute("""
                                SELECT e.air_date, e.first_aired, e.episode_title, e.imdb_id as episode_imdb
                                FROM episodes e
                                WHERE e.show_id = ? AND e.season = ? AND e.episode_number = ?
                            """, (row['show_trakt_id'], int(season), int(episode)))
                            ep_row = cursor.fetchone()
                            if ep_row:
                                if ep_row['air_date']:
                                    data['air_date'] = ep_row['air_date']
                                    data['premiered'] = ep_row['air_date']
                                elif ep_row['first_aired']:
                                    data['air_date'] = str(ep_row['first_aired'])[:10]
                                    data['premiered'] = data['air_date']
                                if ep_row['episode_title'] and not data.get('title'):
                                    data['title'] = ep_row['episode_title']
                                if ep_row['episode_imdb'] and not data.get('episode_imdb'):
                                    data['episode_imdb'] = ep_row['episode_imdb']
                        except Exception:
                            pass
                    return data

                # 2. If not found, check if it's an Episode ID and get the parent show details
                cursor.execute("""
                    SELECT s.title as tvshowtitle, s.year, s.imdb_id as show_imdb, s.show_trakt_id, 
                           e.season, e.episode_number, e.episode_title as title, e.imdb_id as episode_imdb,
                           e.air_date, e.first_aired
                    FROM episodes e
                    JOIN shows s ON e.show_id = s.show_trakt_id
                    WHERE e.tmdb_id = ?
                """, (tmdb_id,))
                row = cursor.fetchone()
                
                if row:
                    data = dict(row)
                    data['aliases'] = []
                    if 'title' not in data: data['title'] = ""
                    if 'show_imdb' not in data and 'imdb_id' in data: data['show_imdb'] = data['imdb_id']
                    if 'episode_imdb' not in data: data['episode_imdb'] = ""
                    if row['air_date']:
                        data['air_date'] = row['air_date']
                        data['premiered'] = row['air_date']
                    elif row['first_aired']:
                        data['air_date'] = str(row['first_aired'])[:10]
                        data['premiered'] = data['air_date']
                    # Convert season/episode to strings if they were found via episode lookup
                    if 'season' in data: data['season'] = str(data['season'])
                    if 'episode_number' in data: 
                        data['episode'] = str(data['episode_number'])
                        del data['episode_number']
                    return data
    except Exception as e:
        log(f"[ScrapeHandler] DB metadata fetch failed: {e}", level=LOGERROR)
    return None

def _get_metadata_from_tmdb(tmdb_id, item_type, tmdb_handler, season=None, episode=None):
    """Fetches title/year/imdb and episode air_date from TMDb API."""
    try:
        if item_type == 'movie':
            success, details = tmdb_handler.get_movie_details_from_tmdb(tmdb_id)
            if success:
                return {
                    "title": details.get("title"),
                    "year": str(details.get("year")) if details.get("year") else "",
                    "imdb_id": details.get("imdb_id"),
                    "aliases": []
                }
        elif item_type == 'episode':
            # For episodes, we really need the SHOW details for scraping
            # tmdb_id might be show_id or episode_id
            # Try fetching as show first with external_ids appended
            show_data = tmdb_handler._get(f"/tv/{tmdb_id}", params={"append_to_response": "external_ids"})
            if show_data and "name" in show_data:
                show_imdb_id = show_data.get("external_ids", {}).get("imdb_id", "")
                ep_title = ""
                ep_air_date = ""
                ep_imdb = ""
                if season is not None and episode is not None:
                    try:
                        ep_data = tmdb_handler._get(f"/tv/{tmdb_id}/season/{season}/episode/{episode}")
                        if ep_data:
                            ep_title = ep_data.get("name", "")
                            ep_air_date = ep_data.get("air_date", "")
                            if ep_data.get("external_ids", {}).get("imdb_id"):
                                ep_imdb = ep_data["external_ids"]["imdb_id"]
                    except Exception:
                        pass
                return {
                    "tvshowtitle": show_data.get("name"),
                    "title": ep_title,
                    "air_date": ep_air_date,
                    "premiered": ep_air_date,
                    "year": show_data.get("first_air_date", "")[:4],
                    "imdb_id": show_imdb_id,
                    "show_imdb": show_imdb_id,
                    "episode_imdb": ep_imdb,
                    "genres": show_data.get("genres", []),
                    "type": show_data.get("type", ""),
                    "aliases": []
                }
            else:
                # Might be an episode ID, try fetching episode details
                # But TMDb needs show_id/season/episode to get episode details via /tv/{show_id}/season/{s}/episode/{e}
                # If we only have an episode's TMDB ID, we can use /find/{id}?external_source=tmdb_id
                # but /find only works for external IDs like IMDB.
                # For TMDB ID of an episode, we can try /episode/{id} but that's not a standard TMDb route.
                # Actually, there is NO direct way to get show_id from episode_tmdb_id without search or find
                # unless we have it in our DB.
                pass
                
    except Exception as e:
        log(f"[ScrapeHandler] TMDb API metadata fetch failed: {e}", level=LOGERROR)
    return None

def _update_scraper_scores(db, stats, is_primary_batch=False):
    """
    Updates scraper scores using the user's weighted formula and moving average.
    Also manages 'active' status based on results.
    """
    for name, data in stats.items():
        time_seconds = data.get("time_seconds", 1.0)
        results = data.get("results", [])
        
        # Aggregate quality counts
        quality_counts = {'4k': 0, '1080': 0, '720': 0, 'sd': 0}
        for r in results:
            if not isinstance(r, dict): continue
            q = r.get("quality", "SD").lower()
            if '4k' in q: quality_counts['4k'] += 1
            elif '1080' in q: quality_counts['1080'] += 1
            elif '720' in q: quality_counts['720'] += 1
            else: quality_counts['sd'] += 1
            
        # 1. Calculate result score
        weights = {'4k': 10, '1080': 5, '720': 3, 'sd': 1}
        result_score = (
            quality_counts['4k'] * weights['4k'] +
            quality_counts['1080'] * weights['1080'] +
            quality_counts['720'] * weights['720'] +
            quality_counts['sd'] * weights['sd']
        )
        
        # 2. Check for zero results - assign zero score regardless of speed
        if len(results) == 0:
            session_score = 0
        else:
            # 3. Logarithmic time score (only for successful scrapes)
            time_score = 100 / math.log(1 + time_seconds)
            
            # 4. Weighted final session score
            session_score = (0.95 * result_score) + (0.05 * time_score)

            # 5. Low result penalty: halve the score if results < 4 (1, 2, or 3)
            if 0 < len(results) < 4:
                session_score *= 0.5
        
        # If it was skipped, increment count only to avoid tanking the score
        if data.get('skipped'):
            db.increment_scrape_count(name)
            log(f"[ScrapeHandler] {name} SKIPPED (Count Incremented)", level=LOGINFO)
            continue

        # Scraper Health Tracking:
        # 1. If any scraper returns results, ensure it's set to active.
        #    NOTE: set_active_status resets stats if transitioning from inactive to active.
        if len(results) > 0:
            db.set_active_status(name, True)

        # Update DB (uses moving average logic internally)
        db.update_score(name, session_score)
        
        # 2. If a primary scraper returns ZERO results, DEACTIVATE it.
        #    BUT only if ANY scraper in this batch found results.
        #    If everyone found nothing, we assume there are no torrents for this content.
        #    AND it wasn't cancelled (winner found elsewhere or global timeout)
        #    AND it wasn't skipped.
        batch_has_any_results = any(len(s.get("results", [])) > 0 for s in stats.values())
        if is_primary_batch and len(results) == 0 and not data.get('skipped') and batch_has_any_results:
            log(f"[ScrapeHandler] {name} returned 0 results (while others found some) as primary. Deactivating.", level=LOGWARNING)
            db.set_active_status(name, False)
        elif is_primary_batch and len(results) == 0 and not batch_has_any_results:
             log(f"[ScrapeHandler] {name} returned 0 results but no other scraper found results either. Keeping active.", level=LOGDEBUG)

        log(f"[ScrapeHandler] {name} Score: {session_score:.2f} (Time: {time_seconds:.2f}s, Results: {len(results)})", level=LOGINFO)

async def _run_exploration(scraper_manager, providers, data, search_type, query, shared_results=None):
    """Background task to update scores for non-primary scrapers. If shared_results is provided, they are enriched."""
    try:
        results = []
        provider_names = [p['name'] for p in providers]
        stats = {name: {"results": [], "winner": False, "time_seconds": 1.0} for name in provider_names}
        await _run_scrapers_standard_shared(scraper_manager, providers, data, search_type, query, results, stats)
        _update_scraper_scores(scraper_manager.db, stats, is_primary_batch=False)
        if shared_results is not None:
            shared_results.extend(results)
    except Exception as e:
        log(f"[ScrapeHandler] Background exploration failed: {e}", level=LOGERROR)

def _flatten_query_params(query):
    """Converts a query dict from parse_qs to a flat dict."""
    flat_params = {}
    # Map common fields
    mapping = {
        "name": "title",
        "tmdb_id": "tmdb_id",
        "item_type": "item_type",
        "season": "season",
        "episode": "episode",
        "imdb_id": "imdb_id",
        "tvshowtitle": "tvshowtitle"
    }
    
    for k, v in query.items():
        if not v: continue
        target_key = mapping.get(k, k)
        if target_key == 'aliases' and v[0]:
            try:
                aliases_raw = json.loads(v[0])
                if isinstance(aliases_raw, list):
                    flat_params[target_key] = [a.get('title', a) if isinstance(a, dict) else a for a in aliases_raw]
                else:
                    flat_params[target_key] = []
            except:
                flat_params[target_key] = []
        else:
            flat_params[target_key] = v[0]
            
    if 'aliases' not in flat_params:
        flat_params['aliases'] = []
    
    if 'title' not in flat_params:
        flat_params['title'] = "" # Guarantee title exists
            
    return flat_params
