# -*- coding: utf-8 -*-
import re
import json
import base64
import unicodedata
import requests
from urllib.parse import quote, unquote
from resources.lib.log_utils import log, LOGERROR, LOGINFO, LOGWARNING, LOGDEBUG
from resources.lib.debrid_resolver import DEFAULT_PRIORITIES, QUALITY_RANKS, get_provider_priority, seas_ep_filter, EXTRAS

VIDEO_EXTENSIONS = (
    'm4v', '3g2', '3gp', 'nsv', 'tp', 'ts', 'ty', 'pls', 'rm', 'rmvb', 'mpd', 'ifo', 'mov', 'qt',
    'divx', 'xvid', 'bivx', 'vob', 'nrg', 'img', 'iso', 'udf', 'pva', 'wmv', 'asf', 'asx', 'ogm',
    'm2v', 'avi', 'bin', 'dat', 'mpg', 'mpeg', 'mp4', 'mkv', 'mk3d', 'avc', 'vp3', 'svq3', 'nuv',
    'viv', 'dv', 'fli', 'flv', 'wpl', 'xspf', 'vdr', 'dvr-ms', 'xsp', 'mts', 'm2t', 'm2ts', 'evo',
    'ogv', 'sdp', 'avs', 'rec', 'url', 'pxml', 'vc1', 'h264', 'rcv', 'rss', 'mpls', 'mpl', 'webm',
    'bdmv', 'bdm', 'wtv', 'trp', 'f4v', 'pvr', 'disc'
)
VIDEO_EXT_STR = ', '.join(VIDEO_EXTENSIONS)

def clean_file_name(title):
    """Normalizes title for clean search and display."""
    if not title:
        return ""
    t = unquote(title)
    # Replace common entities and punctuation
    t = t.replace('&amp;', '&').replace('&#x27;', "'").replace('&', 'and')
    t = re.sub(r'[\.:/?\\*|<>"!;,()_]+', ' ', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


_EP_SPLIT_RE = re.compile(
    r'(?:^|[.\s_\-\(\[])(?:'
    r's\d{1,4}[\s._-]?ep?\d{1,4}|'
    r'\d{1,2}x\d{1,4}|'
    r'season[\s._-]?\d+|'
    r'(?:19|20)\d{2}[\s._-]\d{1,2}[\s._-]\d{1,2}|'
    r'(?:19|20)\d{6}|'
    r'ep?[\s._-]?\d{2,4}(?:$|[.\s_\-\)\]])|'
    r'#\d{2,5}'
    r')',
    re.IGNORECASE,
)
_QUAL_SPLIT_RE = re.compile(
    r'(?:^|[.\s_\-\(\[])(?:'
    r'2160p|4k|uhd|1080p|fhd|720p|480p|hdtv|remux|'
    r'web[\s._-]?(?:dl|rip)|bluray|blu[\s._-]?ray|bdrip|brrip|'
    r'x264|x265|h264|h265|hevc'
    r')(?=$|[.\s_\-\)\]])',
    re.IGNORECASE,
)
_MOVIE_YEAR_RE = re.compile(r'(?<![a-z0-9])((?:19|20)\d{2})(?![a-z0-9])')
_TRAILING_YEAR_RE = re.compile(r'(?:[\s._\-]+|\()((?:19|20)\d{2})\)?[\s._\-]*$')
_COUNTRY_SUFFIX_RE = re.compile(r'(?:[\s._\-]+|\()(?:us|uk|au|ca|nz)\)?$', re.IGNORECASE)
_EXT_STRIP_RE = re.compile(r'\.(?:' + '|'.join(VIDEO_EXTENSIONS) + r')$', re.IGNORECASE)


def _normalize_title(text):
    """Normalizes title text to lowercase ASCII alphanumerics for exact matching."""
    if not text:
        return ""
    s = unquote(str(text))
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode('ascii')
    s = s.lower().replace('&amp;', 'and').replace('&', 'and')
    s = s.replace("'", "").replace("\u2019", "")
    return re.sub(r'[^a-z0-9]+', '', s)


def _parse_year(value):
    try:
        y = int(str(value).strip()[:4])
        return y if 1880 <= y <= 2100 else None
    except (ValueError, TypeError):
        return None


def _build_expected_titles(title, scrape_data, target_year):
    """Collects normalized forms of primary title, original_title, and aliases."""
    raw_candidates = []
    if title:
        raw_candidates.append(str(title))
    if isinstance(scrape_data, dict):
        orig = scrape_data.get('original_title')
        if orig:
            raw_candidates.append(str(orig))
        aliases = scrape_data.get('aliases') or []
        if isinstance(aliases, str):
            try:
                aliases = json.loads(aliases)
            except Exception:
                aliases = [aliases]
        if isinstance(aliases, (list, tuple)):
            for alias in aliases:
                if isinstance(alias, dict):
                    a_val = alias.get('title') or alias.get('name')
                    if a_val:
                        raw_candidates.append(str(a_val))
                elif isinstance(alias, str) and alias:
                    raw_candidates.append(alias)

    expected = set()
    for cand in raw_candidates:
        norm = _normalize_title(cand)
        if norm:
            expected.add(norm)
        if target_year is not None:
            stripped = re.sub(rf'\(?\b{target_year}\b\)?', '', cand)
            norm_s = _normalize_title(stripped)
            if norm_s:
                expected.add(norm_s)
    return expected


def _strip_leading_decorators(text):
    s = _EXT_STRIP_RE.sub('', text.strip())
    while True:
        prev = s
        s = re.sub(r'^\s*\[[^\]]+\]\s*', '', s)
        s = re.sub(r'^\s*(?:https?://|www\.)\S+\s*[-–—|:]\s*', '', s, flags=re.IGNORECASE)
        if s == prev:
            break
    return s.strip()


def _matches_prefix(prefix, expected_titles):
    norm = _normalize_title(prefix)
    if norm and norm in expected_titles:
        return True
    no_country = _COUNTRY_SUFFIX_RE.sub('', prefix).strip()
    norm_nc = _normalize_title(no_country)
    return bool(norm_nc and norm_nc in expected_titles)


def easynews_title_matches(post_title, title, scrape_data, is_episode, year=None):
    """Validates that an Easynews release title prefix (and movie/prefix year) matches requested media."""
    target_year = _parse_year(year)
    expected_titles = _build_expected_titles(title, scrape_data, target_year)
    if not expected_titles:
        return True

    cleaned = _strip_leading_decorators(unquote(str(post_title or '')))
    if not cleaned:
        return False

    if is_episode:
        ep_match = _EP_SPLIT_RE.search(cleaned)
        if ep_match:
            prefix = cleaned[:ep_match.start()]
        else:
            q_match = _QUAL_SPLIT_RE.search(cleaned)
            prefix = cleaned[:q_match.start()] if q_match else cleaned

        # Accept verbatim match first (handles numeric show titles like "1883" or "1923")
        if _matches_prefix(prefix, expected_titles):
            return True

        yr_match = _TRAILING_YEAR_RE.search(prefix)
        if yr_match:
            found_year = int(yr_match.group(1))
            if target_year is not None and abs(found_year - target_year) > 1:
                return False
            prefix_no_year = prefix[:yr_match.start()].strip()
            return _matches_prefix(prefix_no_year, expected_titles)
        return False

    # Movies: require matching year token after index 0 when target_year is known
    if target_year is not None:
        for ym in _MOVIE_YEAR_RE.finditer(cleaned):
            if ym.start() == 0:
                continue
            found_year = int(ym.group(1))
            if abs(found_year - target_year) <= 1:
                prefix = cleaned[:ym.start()]
                if _normalize_title(prefix) in expected_titles:
                    return True
        return False

    q_match = _QUAL_SPLIT_RE.search(cleaned)
    prefix = cleaned[:q_match.start()] if q_match else cleaned
    return _normalize_title(prefix) in expected_titles

def estimate_quality(width, filename):
    """Estimates quality from video width and filename tags."""
    f_lower = filename.lower()
    if any(tag in f_lower for tag in ('.4k', '4k', '2160', '2160p', 'uhd')):
        return '4K'
    if any(tag in f_lower for tag in ('1080', '1080p', 'fhd')):
        return '1080p'
    if any(tag in f_lower for tag in ('720', '720p', 'hd.')):
        return '720p'
    
    if width > 1920:
        return '4K'
    elif 1280 < width <= 1920:
        return '1080p'
    elif 720 < width <= 1280:
        return '720p'
    return 'SD'

def extract_extra_info(filename):
    """Extracts codec, audio, and visual details from release name."""
    f_upper = filename.upper()
    info = []
    if '2160P' in f_upper or '4K' in f_upper: info.append('4K')
    elif '1080P' in f_upper: info.append('1080p')
    elif '720P' in f_upper: info.append('720p')

    if 'HDR' in f_upper: info.append('HDR')
    if 'DV' in f_upper or 'DOVI' in f_upper or 'DOLBY VISION' in f_upper: info.append('Dovi')
    if 'REMUX' in f_upper: info.append('REMUX')
    if 'HEVC' in f_upper or 'H.265' in f_upper or 'X265' in f_upper: info.append('HEVC')
    elif 'H.264' in f_upper or 'X264' in f_upper or 'AVC' in f_upper: info.append('H.264')

    if 'ATMOS' in f_upper: info.append('ATMOS')
    if 'TRUEHD' in f_upper: info.append('TRUEHD')
    if 'DTS-HD' in f_upper or 'DTSHD' in f_upper: info.append('DTS-HD')
    elif 'DTS' in f_upper: info.append('DTS')
    if 'DDP' in f_upper or 'EAC3' in f_upper: info.append('DDP')
    elif 'AC3' in f_upper or 'DD5.1' in f_upper: info.append('DD5.1')

    return ' | '.join(info)

def search_easynews(scrape_data, cfg, timeout=7):
    """
    Queries Easynews Solr API and formats streams to match Orac's unified cached streams format.
    """
    username = cfg.get('easynews_user')
    password = cfg.get('easynews_password')
    if not username or not password or username == 'empty_setting' or password == 'empty_setting':
        return []

    is_enabled = cfg.get('provider.easynews', 'false').lower() in ('true', '1')
    if not is_enabled:
        return []

    is_episode = (scrape_data.get('item_type') == 'episode' or bool(scrape_data.get('season') and scrape_data.get('episode')))
    title = scrape_data.get('tvshowtitle') if is_episode else (scrape_data.get('title') or '')
    if not title:
        title = scrape_data.get('name') or ''

    year = scrape_data.get('year') or ''
    season = scrape_data.get('season')
    episode = scrape_data.get('episode')

    search_title = clean_file_name(title)
    air_date = scrape_data.get('air_date') or scrape_data.get('premiered')
    show_number = scrape_data.get('show_number')
    is_daily = scrape_data.get('is_daily', False)
    date_space = scrape_data.get('date_space')
    date_dot = scrape_data.get('date_dot')

    queries_to_try = []
    if is_episode and is_daily and air_date and (date_space or date_dot):
        queries_to_try.append(f"{search_title} {date_space or date_dot}")
        if show_number:
            queries_to_try.append(f"{search_title} {show_number}")
        if season is not None and episode is not None:
            try:
                queries_to_try.append(f"{search_title} S{int(season):02d}E{int(episode):02d}")
            except (ValueError, TypeError):
                pass
    elif is_episode and season is not None and episode is not None:
        try:
            s_int, e_int = int(season), int(episode)
            queries_to_try.append(f"{search_title} S{s_int:02d}E{e_int:02d}")
            parsed_y = _parse_year(year)
            if parsed_y:
                queries_to_try.append(f"{search_title} {parsed_y} S{s_int:02d}E{e_int:02d}")
        except (ValueError, TypeError):
            queries_to_try.append(f"{search_title}")
        if air_date and (date_space or date_dot):
            queries_to_try.append(f"{search_title} {date_space or date_dot}")
    else:
        queries_to_try.append(f"{search_title} {year}".strip())

    user_info = f"{username}:{password}".encode('utf-8')
    auth_header = 'Basic ' + base64.b64encode(user_info).decode('utf-8')
    url = 'https://members.easynews.com/2.0/search/solr-search/advanced'
    headers = {
        'Authorization': auth_header,
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
    }

    provider_rank = get_provider_priority('EasyNews', cfg)
    results = []

    for candidate_query in queries_to_try:
        log(f"[EasyNews] Querying Solr search for: '{candidate_query}'", level=LOGINFO)
        params = {
            'st': 'adv',
            'sb': 1,
            'fex': VIDEO_EXT_STR,
            'fty[]': 'VIDEO',
            'spamf': 1,
            'u': 1,
            'gx': 1,
            'pno': 1,
            'sS': 3,
            's1': 'relevance',
            's1d': '-',
            'pby': 1000,
            'safeO': 0,
            'gps': candidate_query
        }

        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
            if resp.status_code != 200:
                log(f"[EasyNews] HTTP {resp.status_code} for '{candidate_query}'", level=LOGWARNING)
                continue
            data = resp.json()
            dl_farm = data.get('dlFarm')
            dl_port = data.get('dlPort')
            files = data.get('data', [])
            if not files or not dl_farm or not dl_port:
                continue

            log(f"[EasyNews] Found {len(files)} raw files for query '{candidate_query}'", level=LOGINFO)
            filtered = _filter_easynews_files(
                files=files,
                title=title,
                scrape_data=scrape_data,
                is_episode=is_episode,
                season=season,
                episode=episode,
                air_date=air_date,
                show_number=show_number,
                year=year,
                username=username,
                password=password,
                dl_farm=dl_farm,
                dl_port=dl_port,
                provider_rank=provider_rank,
            )
            if filtered:
                log(
                    f"[EasyNews] Found {len(filtered)} valid video streams for '{candidate_query}' "
                    f"(from {len(files)} raw, Rank {provider_rank})",
                    level=LOGINFO,
                )
                return filtered
            log(f"[EasyNews] All {len(files)} raw files rejected by title/episode filter for '{candidate_query}'", level=LOGINFO)
        except Exception as e:
            log(f"[EasyNews] Search exception for '{candidate_query}': {e}", level=LOGERROR)
            continue

    log(f"[EasyNews] No matching results returned for queries: {queries_to_try}", level=LOGINFO)
    return results


def _filter_easynews_files(
    files,
    title,
    scrape_data,
    is_episode,
    season,
    episode,
    air_date,
    show_number,
    year,
    username,
    password,
    dl_farm,
    dl_port,
    provider_rank,
):
    streaming_base = f"https://{quote(username)}:{quote(password)}@members.easynews.com/dl"
    results = []

    for item in files:
        try:
            if item.get('virus'):
                continue
            if item.get('type') and item['type'].upper() != 'VIDEO':
                continue

            duration = str(item.get('14', ''))
            if re.match(r'^\d+s', duration) or re.match(r'^[0-5]m', duration):
                continue

            post_hash = item.get('0')
            raw_size = int(item.get('rawSize') or 0)
            post_title = item.get('10') or ''
            ext = item.get('11') or ''
            width = int(item.get('width') or 0)

            if not post_hash or not post_title or raw_size <= 0:
                continue

            post_title_lower = post_title.lower()
            if any(ex in post_title_lower for ex in EXTRAS):
                continue

            if not easynews_title_matches(post_title, title, scrape_data, is_episode=is_episode, year=year):
                continue

            if is_episode and season is not None and episode is not None:
                if not seas_ep_filter(season, episode, post_title, air_date=air_date, show_number=show_number):
                    continue

            quality = estimate_quality(width, post_title)
            quality_rank = QUALITY_RANKS.get(quality, 1)
            size_gb = round(float(raw_size) / (1024 ** 3), 2)

            url_add = quote(f"/{dl_farm}/{dl_port}/{post_hash}{ext}/{post_title}{ext}")
            stream_url = streaming_base + url_add

            display_name = clean_file_name(post_title).replace('html', ' ').replace('+', ' ').replace('-', ' ')
            extra_info = extract_extra_info(post_title)

            results.append({
                'name': post_title,
                'display_name': display_name,
                'quality': quality,
                'quality_rank': quality_rank,
                'size': size_gb,
                'size_label': f"{size_gb:.2f} GB",
                'url': stream_url,
                'url_dl': stream_url,
                'hash': post_hash,
                'source': 'easynews',
                'scrape_provider': 'external',
                'debrid': 'EasyNews',
                'cache_provider': 'EasyNews',
                'provider_rank': provider_rank,
                'direct': True,
                'seeders': 100,
                'extraInfo': extra_info
            })
        except Exception as err:
            log(f"[EasyNews] Error processing item: {err}", level=LOGDEBUG)

    return results

def resolve_easynews(stream_url, cfg=None, timeout=10):
    """
    Resolves an Easynews streaming URL.
    Easynews URLs constructed from search results (https://user:pass@members.easynews.com/dl/...)
    are already direct, authenticated streaming links that Kodi plays natively.
    Returning the direct stream URL avoids slow/hanging HTTP redirects and timeout delays.
    """
    if not stream_url:
        return None
    return stream_url
