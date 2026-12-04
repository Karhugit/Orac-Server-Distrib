import re
import json
import time
import requests
from urllib.parse import unquote, urlencode
from concurrent.futures import ThreadPoolExecutor
from resources.lib.log_utils import log, LOGINFO, LOGERROR, LOGWARNING, LOGDEBUG

VIDEO_EXTENSIONS = ('.mkv', '.mp4', '.avi', '.mov', '.wmv', '.m4v', '.ts', '.m2ts', '.mpg', '.mpeg')
EXTRAS = ('sample', 'extra', 'deleted', 'trailer', 'featurette', 'short', 'preview')

DEFAULT_PRIORITIES = {
    'TorBox': 1,
    'Real-Debrid': 2,
    'Premiumize.me': 3,
    'AllDebrid': 4,
    'Offcloud': 5,
    'EasyDebrid': 6,
    'EasyNews': 7
}

QUALITY_RANKS = {
    '4K': 4,
    '2160p': 4,
    '1080p': 3,
    '720p': 2,
    'SD': 1
}

def get_quality_rank(q):
    if not q:
        return 1
    q_str = str(q).lower()
    if any(k in q_str for k in ('4k', '2160', 'uhd')):
        return 4
    if any(k in q_str for k in ('1080', 'fhd')):
        return 3
    if any(k in q_str for k in ('720', 'hd')):
        return 2
    return 1

def seas_ep_filter(season, episode, release_title, absolute_episode=None, air_date=None, show_number=None):
    """Filters release_title to check if it matches the specified season and episode (or anime absolute_episode, air_date, or show_number)."""
    if season is None or episode is None:
        return True

    title_clean = re.sub(r'[^A-Za-z0-9-]+', '.', unquote(release_title).replace("'", "")).lower()

    # 1. Date-based check (e.g. 2026.10.20, 2026-10-20, or 20261020)
    if air_date:
        m_date = re.search(r'(\d{4})[-./\s](\d{1,2})[-./\s](\d{1,2})', str(air_date))
        if m_date:
            y, m, d = m_date.group(1), m_date.group(2).zfill(2), m_date.group(3).zfill(2)
            if re.search(rf'(?:^|[.-]){y}[.-]{m}[.-]{d}(?:[.-]|$)', title_clean, re.I):
                return True
            if re.search(rf'(?:^|[.-]){y}{m}{d}(?:[.-]|$)', title_clean, re.I):
                return True

    # 2. Show/episode sequence number check (e.g. #9642 or show.9642)
    if show_number:
        num_str = re.sub(r'[^\d]', '', str(show_number))
        if num_str and len(num_str) >= 2:
            if re.search(rf'(?:^|[.-]|show|ep|episode)[.-]?#?0*{num_str}(?:[.-]|$)', title_clean, re.I):
                return True

    try:
        s_int, e_int = int(season), int(episode)
    except (ValueError, TypeError):
        return True

    str_season, str_episode = str(s_int), str(e_int)
    season_fill, episode_fill = str_season.zfill(2), str_episode.zfill(2)
    str_ep_plus_1, str_ep_minus_1 = str(e_int + 1), str(e_int - 1)

    patterns = [
        rf'(s{season_fill}[.-]?e[p]?{episode_fill}[.-])',
        rf'(s{str_season}[.-]?e[p]?{episode_fill}[.-])',
        rf'(s{season_fill}[.-]?e[p]?{str_episode}[.-])',
        rf'(s{str_season}[.-]?e[p]?{str_episode}[.-])',
        rf'(season[.-]?{season_fill}[.-]?episode[.-]?{episode_fill}[.-])|([s]?{season_fill}[x.]{episode_fill}[.-])',
        rf'(season[.-]?{str_season}[.-]?episode[.-]?{episode_fill}[.-])|([s]?{str_season}[x.]{episode_fill}[.-])',
        rf'(season[.-]?{season_fill}[.-]?episode[.-]?{str_episode}[.-])|([s]?{season_fill}[x.]{str_episode}[.-])',
        rf'(season[.-]?{str_season}[.-]?episode[.-]?{str_episode}[.-])|([s]?{str_season}[x.]{str_episode}[.-])',
        rf'(s{season_fill}e{str_ep_minus_1.zfill(2)}[.-]?e?{episode_fill}[.-])',
        rf'(s{season_fill}e{episode_fill}[.-]?e?{str_ep_plus_1.zfill(2)}[.-])',
        rf'([.-]{season_fill}[.-]?{episode_fill}[.-])',
        rf'([.-]{str_season}[.-]?{episode_fill}[.-])',
        rf'(episode[.-]?{str_episode}[.-])',
        rf'([.-]e[p]?{episode_fill}[.-])',
        rf'([.-]-?[.-]0*{str_episode}(?:v\d+)?[.-])',
        rf'(^(?=.*\.e?0*{episode_fill}\.)(?:(?!((?:s|season)[.-]?\d+[.-x]?(?:ep?|episode)[.-]?\d+)|\d+x\d+).)*$)'
    ]
    if absolute_episode is not None:
        try:
            abs_int = int(absolute_episode)
            abs_fill = str(abs_int).zfill(2)
            patterns.extend([
                rf'([.-]-?[.-]0*{abs_int}(?:v\d+)?[.-])',
                rf'([.-]e[p]?0*{abs_fill}[.-])',
                rf'(episode[.-]?0*{abs_int}[.-])',
            ])
        except (ValueError, TypeError):
            pass
    regex = re.compile('|'.join(patterns), re.IGNORECASE)
    return bool(regex.search(title_clean))


# =====================================================================
# CACHE CHECKERS
# =====================================================================

def check_torbox_cache(hash_list, token, timeout=4):
    if not token or token == 'empty_setting' or not hash_list:
        return set()
    try:
        url = 'https://api.torbox.app/v1/api/torrents/checkcached'
        res = requests.post(
            url,
            params={'format': 'list'},
            json={'hashes': [h.lower() for h in hash_list]},
            headers={'Authorization': f'Bearer {token}'},
            timeout=timeout
        )
        if res.status_code == 200:
            data = res.json().get('data', [])
            return set(item['hash'].lower() for item in data if 'hash' in item)
    except Exception as e:
        log(f"[DebridResolver] TorBox cache check error: {e}", level=LOGDEBUG)
    return set()

def check_premiumize_cache(hash_list, token, timeout=4):
    if not token or token == 'empty_setting' or not hash_list:
        return set()
    try:
        url = 'https://www.premiumize.me/api/cache/check'
        lowered = [h.lower() for h in hash_list]
        res = requests.post(
            url,
            data={'items[]': lowered},
            headers={'Authorization': f'Bearer {token}'},
            timeout=timeout
        )
        if res.status_code == 200:
            bools = res.json().get('response', [])
            cached = set()
            for h, is_cached in zip(lowered, bools):
                if is_cached is True:
                    cached.add(h)
            return cached
    except Exception as e:
        log(f"[DebridResolver] Premiumize cache check error: {e}", level=LOGDEBUG)
    return set()

def check_realdebrid_cache(hash_list, token, timeout=4):
    if not token or token == 'empty_setting' or not hash_list:
        return set()
    try:
        hash_str = '/'.join(h.lower() for h in hash_list[:100])
        url = f'https://api.real-debrid.com/rest/1.0/torrents/instantAvailability/{hash_str}'
        res = requests.get(url, headers={'Authorization': f'Bearer {token}'}, timeout=timeout)
        if res.status_code == 200:
            data = res.json()
            cached = set()
            for h, val in data.items():
                if isinstance(val, dict) and len(val.get('rd', [])) > 0:
                    cached.add(h.lower())
            return cached
    except Exception as e:
        log(f"[DebridResolver] Real-Debrid cache check error: {e}", level=LOGDEBUG)
    return set()

def check_offcloud_cache(hash_list, token, timeout=4):
    if not token or token == 'empty_setting' or not hash_list:
        return set()
    try:
        url = f'https://offcloud.com/api/torrent/check?key={token}'
        lowered = [h.lower() for h in hash_list]
        res = requests.post(url, json={'hashes': lowered}, timeout=timeout)
        if res.status_code == 200:
            cached_items = res.json().get('cachedItems', [])
            return set(h.lower() for h in cached_items)
    except Exception as e:
        log(f"[DebridResolver] Offcloud cache check error: {e}", level=LOGDEBUG)
    return set()

def check_easydebrid_cache(hash_list, token, timeout=4):
    if not token or token == 'empty_setting' or not hash_list:
        return set()
    try:
        url = 'https://easydebrid.com/api/v1/link/lookup'
        lowered = [h.lower() for h in hash_list]
        res = requests.post(url, json={'urls': lowered}, headers={'Authorization': f'Bearer {token}'}, timeout=timeout)
        if res.status_code == 200:
            cached_flags = res.json().get('cached', [])
            cached = set()
            for h, is_c in zip(lowered, cached_flags):
                if is_c:
                    cached.add(h)
            return cached
    except Exception as e:
        log(f"[DebridResolver] EasyDebrid cache check error: {e}", level=LOGDEBUG)
    return set()

def check_alldebrid_cache(hash_list, token, timeout=4):
    if not token or token == 'empty_setting' or not hash_list:
        return set()
    try:
        url = f'https://api.alldebrid.com/v4/magnet/instant?agent=Orac&apikey={token}'
        lowered = [h.lower() for h in hash_list]
        res = requests.post(url, data={'magnets[]': lowered}, timeout=timeout)
        if res.status_code == 200:
            magnets = res.json().get('data', {}).get('magnets', [])
            return set(m['hash'].lower() for m in magnets if m.get('instant') is True)
    except Exception as e:
        log(f"[DebridResolver] AllDebrid cache check error: {e}", level=LOGDEBUG)
    return set()


def check_all_debrids_parallel(hashes, cfg, timeout=4):
    """
    Checks cache status across all enabled Debrid services concurrently.
    Returns { hash: [provider1, provider2, ...] }
    """
    if not hashes:
        return {}

    unique_hashes = list(set(h.lower() for h in hashes if h))
    runners = []

    tb_tok = cfg.get('tb.token')
    if tb_tok and tb_tok != 'empty_setting' and cfg.get('tb.enabled', 'true').lower() in ('true', '1'):
        runners.append(('TorBox', lambda: check_torbox_cache(unique_hashes, tb_tok, timeout)))

    pm_tok = cfg.get('pm.token')
    if pm_tok and pm_tok != 'empty_setting' and cfg.get('pm.enabled', 'true').lower() in ('true', '1'):
        runners.append(('Premiumize.me', lambda: check_premiumize_cache(unique_hashes, pm_tok, timeout)))

    rd_tok = cfg.get('rd.token')
    if rd_tok and rd_tok != 'empty_setting' and cfg.get('rd.enabled', 'true').lower() in ('true', '1'):
        runners.append(('Real-Debrid', lambda: check_realdebrid_cache(unique_hashes, rd_tok, timeout)))

    oc_tok = cfg.get('oc.token')
    if oc_tok and oc_tok != 'empty_setting' and cfg.get('oc.enabled', 'true').lower() in ('true', '1'):
        runners.append(('Offcloud', lambda: check_offcloud_cache(unique_hashes, oc_tok, timeout)))

    ed_tok = cfg.get('ed.token')
    if ed_tok and ed_tok != 'empty_setting' and cfg.get('ed.enabled', 'true').lower() in ('true', '1'):
        runners.append(('EasyDebrid', lambda: check_easydebrid_cache(unique_hashes, ed_tok, timeout)))

    ad_tok = cfg.get('ad.token')
    if ad_tok and ad_tok != 'empty_setting' and cfg.get('ad.enabled', 'true').lower() in ('true', '1'):
        runners.append(('AllDebrid', lambda: check_alldebrid_cache(unique_hashes, ad_tok, timeout)))

    if not runners:
        return {}

    cache_map = {h: [] for h in unique_hashes}
    t0 = time.perf_counter()

    def run_check(r):
        name, fn = r
        try:
            return name, fn()
        except Exception as err:
            log(f"[DebridResolver] Check error for {name}: {err}", level=LOGWARNING)
            return name, set()

    with ThreadPoolExecutor(max_workers=len(runners)) as ex:
        results = list(ex.map(run_check, runners))

    for name, cached_set in results:
        for h in cached_set:
            if h in cache_map:
                cache_map[h].append(name)

    elapsed = round((time.perf_counter() - t0) * 1000)
    cached_count = sum(1 for v in cache_map.values() if v)
    log(f"[DebridResolver] Debrid cache check completed in {elapsed}ms: {cached_count}/{len(unique_hashes)} hashes cached.", level=LOGINFO)
    return cache_map


# =====================================================================
# STREAM RESOLVERS
# =====================================================================

def _torbox_createtorrent(magnet_url, token, timeout=15):
    """Posts a magnet to TorBox /createtorrent as form data and returns (torrent_id, error_msg)."""
    headers = {'Authorization': f'Bearer {token}'}
    add_res = requests.post(
        'https://api.torbox.app/v1/api/torrents/createtorrent',
        data={'magnet': magnet_url},
        headers=headers,
        timeout=timeout,
    )
    try:
        data = add_res.json()
    except ValueError:
        err = f"TorBox createtorrent HTTP {add_res.status_code}: non-JSON response ({add_res.text[:200]})"
        log(f"[DebridResolver] {err}", level=LOGWARNING)
        return None, err

    if add_res.status_code >= 400 or not data.get('success'):
        detail = data.get('detail') or data.get('error') or 'TorBox add failed'
        log(
            f"[DebridResolver] TorBox createtorrent failed (HTTP {add_res.status_code}): "
            f"error={data.get('error')}, detail={data.get('detail')}",
            level=LOGWARNING,
        )
        return None, detail

    torrent_id = (data.get('data') or {}).get('torrent_id')
    if not torrent_id:
        log(
            f"[DebridResolver] TorBox createtorrent returned no torrent_id (HTTP {add_res.status_code}): "
            f"detail={data.get('detail')}",
            level=LOGWARNING,
        )
        return None, 'TorBox returned no torrent_id'

    return torrent_id, None


def resolve_torbox(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None):
    """Unrestricts a magnet on TorBox and returns direct streaming URL."""
    try:
        torrent_id, _ = _torbox_createtorrent(magnet_url, token, timeout=timeout)
        if not torrent_id:
            return None

        headers = {'Authorization': f'Bearer {token}'}
        info_res = requests.get(f'https://api.torbox.app/v1/api/torrents/mylist?id={torrent_id}', headers=headers, timeout=timeout)
        info_data = info_res.json().get('data', {})
        files = info_data.get('files', []) if isinstance(info_data, dict) else (info_data[0].get('files', []) if info_data else [])

        candidates = [f for f in files if f.get('short_name', '').lower().endswith(VIDEO_EXTENSIONS)]
        if not candidates:
            log(
                f"[DebridResolver] TorBox resolve failed for torrent_id={torrent_id}: "
                f"no video files found (total_files={len(files)})",
                level=LOGWARNING,
            )
            return None

        if season is not None and episode is not None:
            candidates = [f for f in candidates if seas_ep_filter(season, episode, f.get('short_name', ''), air_date=air_date, show_number=show_number)]
        else:
            candidates.sort(key=lambda x: x.get('size', 0), reverse=True)

        if not candidates:
            log(
                f"[DebridResolver] TorBox resolve failed for torrent_id={torrent_id}: "
                f"no video file matched S{season}E{episode}",
                level=LOGWARNING,
            )
            return None

        file_id = candidates[0]['id']
        down_res = requests.get(
            f'https://api.torbox.app/v1/api/torrents/requestdl?token={token}&torrent_id={torrent_id}&file_id={file_id}',
            timeout=timeout
        )
        down_data = down_res.json()
        stream_url = down_data.get('data') if isinstance(down_data, dict) else None
        if not stream_url or (isinstance(down_data, dict) and down_data.get('success') is False):
            log(
                f"[DebridResolver] TorBox requestdl failed (HTTP {down_res.status_code}) for torrent_id={torrent_id}, "
                f"file_id={file_id}: error={down_data.get('error') if isinstance(down_data, dict) else None}, "
                f"detail={down_data.get('detail') if isinstance(down_data, dict) else down_data}",
                level=LOGWARNING,
            )
            return None
        return stream_url
    except Exception as e:
        log(f"[DebridResolver] TorBox resolve error: {e}", level=LOGERROR)
        return None

def resolve_premiumize(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None):
    """Unrestricts a magnet on Premiumize and returns direct streaming URL."""
    try:
        headers = {'Authorization': f'Bearer {token}'}
        res = requests.post('https://www.premiumize.me/api/transfer/directdl', data={'src': magnet_url}, headers=headers, timeout=timeout)
        data = res.json()
        if data.get('status') != 'success':
            return None

        contents = data.get('content', [])
        valid_files = [f for f in contents if f.get('path', '').lower().endswith(VIDEO_EXTENSIONS) and f.get('link')]
        if not valid_files:
            return None

        if season is not None and episode is not None:
            valid_files = [f for f in valid_files if seas_ep_filter(season, episode, f.get('path', ''), air_date=air_date, show_number=show_number)]
        else:
            valid_files.sort(key=lambda x: int(x.get('size', 0)), reverse=True)

        if not valid_files:
            return None

        return valid_files[0]['link']
    except Exception as e:
        log(f"[DebridResolver] Premiumize resolve error: {e}", level=LOGERROR)
        return None

def resolve_realdebrid(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None):
    """Unrestricts a magnet on Real-Debrid and returns direct streaming URL."""
    res = _resolve_realdebrid_detailed(magnet_url, info_hash, token, title, season, episode, timeout, air_date, show_number)
    return res.get('stream_url') if res.get('success') and res.get('status') == 'ready' else None


def _pick_best_video_entry(entries, name_key='path', size_key='size', season=None, episode=None, air_date=None, show_number=None):
    """Selects the best video file entry from a list of dicts."""
    valid = [
        e for e in entries
        if str(e.get(name_key) or '').lower().endswith(VIDEO_EXTENSIONS)
        and not any(ex in str(e.get(name_key) or '').lower().split('/')[-1] for ex in EXTRAS)
    ]
    if not valid:
        valid = [e for e in entries if str(e.get(name_key) or '').lower().endswith(VIDEO_EXTENSIONS)]
    if not valid:
        return None
    if season is not None and episode is not None:
        matched = [e for e in valid if seas_ep_filter(season, episode, str(e.get(name_key) or ''), air_date=air_date, show_number=show_number)]
        if matched:
            matched.sort(key=lambda x: int(x.get(size_key, 0) or 0), reverse=True)
            return matched[0]
    valid.sort(key=lambda x: int(x.get(size_key, 0) or 0), reverse=True)
    return valid[0]


def _resolve_torbox_detailed(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None):
    if not token or token == 'empty_setting':
        return {'success': False, 'error': 'TorBox token not configured'}
    try:
        torrent_id, err = _torbox_createtorrent(magnet_url, token, timeout=timeout)
        if not torrent_id:
            return {'success': False, 'error': err or 'TorBox add failed'}
        return _check_torbox_status(str(torrent_id), token, season=season, episode=episode, timeout=timeout, air_date=air_date, show_number=show_number)
    except Exception as e:
        log(f"[DebridResolver] TorBox download resolve error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _check_torbox_status(torrent_id, token, season=None, episode=None, timeout=15, air_date=None, show_number=None):
    try:
        headers = {'Authorization': f'Bearer {token}'}
        info_res = requests.get(f'https://api.torbox.app/v1/api/torrents/mylist?id={torrent_id}', headers=headers, timeout=timeout)
        raw = info_res.json().get('data', {})
        info_data = raw[0] if isinstance(raw, list) and raw else (raw if isinstance(raw, dict) else {})
        if not info_data:
            return {'success': False, 'error': 'TorBox torrent not found'}

        files = info_data.get('files', []) or []
        progress = float(info_data.get('progress', 0) or 0)
        if progress <= 1.0:
            progress_pct = round(progress * 100.0, 1)
        else:
            progress_pct = round(progress, 1)

        ready = bool(info_data.get('download_finished') or info_data.get('download_present') or progress_pct >= 100.0)
        if not ready or not files:
            return {
                'success': True,
                'status': 'cloud_pending',
                'cloud_id': str(torrent_id),
                'cloud_progress': min(progress_pct, 99.9),
                'provider': 'TorBox',
            }

        best = _pick_best_video_entry(files, name_key='short_name', size_key='size', season=season, episode=episode, air_date=air_date, show_number=show_number)
        if not best:
            return {'success': False, 'error': 'No matching video file in TorBox torrent'}

        file_id = best['id']
        down_res = requests.get(
            f'https://api.torbox.app/v1/api/torrents/requestdl?token={token}&torrent_id={torrent_id}&file_id={file_id}',
            timeout=timeout
        )
        stream_url = down_res.json().get('data')
        if not stream_url:
            return {'success': False, 'error': 'TorBox requestdl returned no URL'}
        return {
            'success': True,
            'status': 'ready',
            'stream_url': stream_url,
            'filename': best.get('short_name') or best.get('name') or '',
            'cloud_id': str(torrent_id),
            'cloud_progress': 100.0,
            'provider': 'TorBox',
        }
    except Exception as e:
        log(f"[DebridResolver] TorBox status check error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _resolve_premiumize_detailed(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None, keep_in_cloud=True):
    if not token or token == 'empty_setting':
        return {'success': False, 'error': 'Premiumize token not configured'}
    try:
        headers = {'Authorization': f'Bearer {token}'}
        cloud_id = None

        # Always add to cloud when keep_in_cloud is True (so user gets a copy in Premiumize Cloud)
        if keep_in_cloud:
            try:
                tr_res = requests.post('https://www.premiumize.me/api/transfer/create', data={'src': magnet_url}, headers=headers, timeout=timeout)
                tr_data = tr_res.json()
                if tr_data.get('status') == 'success':
                    cloud_id = tr_data.get('id')
            except Exception as _te:
                log(f"[DebridResolver] Premiumize transfer/create warning: {_te}", level=LOGWARNING)

        # Try instant directdl first (works immediately for cached torrents)
        res = requests.post('https://www.premiumize.me/api/transfer/directdl', data={'src': magnet_url}, headers=headers, timeout=timeout)
        data = res.json()
        if data.get('status') == 'success':
            contents = [f for f in (data.get('content', []) or []) if f.get('link')]
            best = _pick_best_video_entry(contents, name_key='path', size_key='size', season=season, episode=episode, air_date=air_date, show_number=show_number)
            if best:
                fname = str(best.get('path') or '').split('/')[-1]
                return {
                    'success': True,
                    'status': 'ready',
                    'stream_url': best['link'],
                    'filename': fname,
                    'cloud_id': str(cloud_id) if cloud_id else None,
                    'cloud_progress': 100.0,
                    'provider': 'Premiumize.me',
                }

        # Not instantly cached: ensure a transfer exists and return cloud_pending
        if not cloud_id:
            tr_res = requests.post('https://www.premiumize.me/api/transfer/create', data={'src': magnet_url}, headers=headers, timeout=timeout)
            tr_data = tr_res.json()
            if tr_data.get('status') != 'success':
                return {'success': False, 'error': tr_data.get('message') or 'Premiumize transfer failed'}
            cloud_id = tr_data.get('id')

        return {
            'success': True,
            'status': 'cloud_pending',
            'cloud_id': str(cloud_id),
            'cloud_progress': 0.0,
            'provider': 'Premiumize.me',
        }
    except Exception as e:
        log(f"[DebridResolver] Premiumize download resolve error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _check_premiumize_status(transfer_id, magnet_url, token, season=None, episode=None, timeout=15, air_date=None, show_number=None):
    try:
        headers = {'Authorization': f'Bearer {token}'}
        # First check transfer/list for progress
        tr_res = requests.get('https://www.premiumize.me/api/transfer/list', headers=headers, timeout=timeout)
        transfers = tr_res.json().get('transfers', []) if tr_res.status_code == 200 else []
        match = next((t for t in transfers if str(t.get('id')) == str(transfer_id)), None)

        if match:
            status = str(match.get('status', '')).lower()
            if status in ('error', 'timeout', 'banned', 'deleted'):
                return {'success': False, 'error': f"Premiumize transfer {status}: {match.get('message', '')}"}
            prog = float(match.get('progress') or 0)
            if prog <= 1.0:
                prog = round(prog * 100.0, 1)
            if status != 'finished':
                return {
                    'success': True,
                    'status': 'cloud_pending',
                    'cloud_id': str(transfer_id),
                    'cloud_progress': min(prog, 99.9),
                    'provider': 'Premiumize.me',
                }

        # Finished (or already cleared from transfer list) — resolve via directdl
        res = requests.post('https://www.premiumize.me/api/transfer/directdl', data={'src': magnet_url}, headers=headers, timeout=timeout)
        data = res.json()
        if data.get('status') == 'success':
            contents = [f for f in (data.get('content', []) or []) if f.get('link')]
            best = _pick_best_video_entry(contents, name_key='path', size_key='size', season=season, episode=episode, air_date=air_date, show_number=show_number)
            if best:
                return {
                    'success': True,
                    'status': 'ready',
                    'stream_url': best['link'],
                    'filename': str(best.get('path') or '').split('/')[-1],
                    'cloud_id': str(match.get('folder_id') or match.get('file_id') or transfer_id) if match else str(transfer_id),
                    'cloud_progress': 100.0,
                    'provider': 'Premiumize.me',
                }
        return {
            'success': True,
            'status': 'cloud_pending',
            'cloud_id': str(transfer_id),
            'cloud_progress': 95.0 if match else 0.0,
            'provider': 'Premiumize.me',
        }
    except Exception as e:
        log(f"[DebridResolver] Premiumize status check error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _resolve_realdebrid_detailed(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None):
    if not token or token == 'empty_setting':
        return {'success': False, 'error': 'Real-Debrid token not configured'}
    try:
        headers = {'Authorization': f'Bearer {token}'}
        add_res = requests.post('https://api.real-debrid.com/rest/1.0/torrents/addMagnet', data={'magnet': magnet_url}, headers=headers, timeout=timeout)
        data = add_res.json()
        torrent_id = data.get('id')
        if not torrent_id:
            return {'success': False, 'error': data.get('error') or 'Real-Debrid addMagnet failed'}

        requests.post(f'https://api.real-debrid.com/rest/1.0/torrents/selectFiles/{torrent_id}', data={'files': 'all'}, headers=headers, timeout=timeout)
        return _check_realdebrid_status(str(torrent_id), token, season=season, episode=episode, timeout=timeout, air_date=air_date, show_number=show_number)
    except Exception as e:
        log(f"[DebridResolver] Real-Debrid resolve error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _check_realdebrid_status(torrent_id, token, season=None, episode=None, timeout=15, air_date=None, show_number=None):
    try:
        headers = {'Authorization': f'Bearer {token}'}
        info_res = requests.get(f'https://api.real-debrid.com/rest/1.0/torrents/info/{torrent_id}', headers=headers, timeout=timeout)
        info = info_res.json()
        rd_status = str(info.get('status', '')).lower()
        if rd_status in ('magnet_error', 'error', 'virus', 'dead'):
            return {'success': False, 'error': f"Real-Debrid torrent error: {rd_status}"}

        links = info.get('links', []) or []
        if rd_status != 'downloaded' or not links:
            return {
                'success': True,
                'status': 'cloud_pending',
                'cloud_id': str(torrent_id),
                'cloud_progress': float(info.get('progress', 0) or 0),
                'provider': 'Real-Debrid',
            }

        # Map selected files to links
        selected_files = [f for f in (info.get('files', []) or []) if f.get('selected') == 1]
        chosen_link = links[0]
        if len(selected_files) == len(links) and selected_files:
            paired = []
            for f, lnk in zip(selected_files, links):
                paired.append({'path': f.get('path', ''), 'size': f.get('bytes', 0), 'link': lnk})
            best = _pick_best_video_entry(paired, name_key='path', size_key='size', season=season, episode=episode, air_date=air_date, show_number=show_number)
            if best:
                chosen_link = best['link']

        unres = requests.post('https://api.real-debrid.com/rest/1.0/unrestrict/link', data={'link': chosen_link}, headers=headers, timeout=timeout)
        u_data = unres.json()
        stream_url = u_data.get('download')
        if not stream_url:
            return {'success': False, 'error': u_data.get('error') or 'Real-Debrid unrestrict failed'}
        return {
            'success': True,
            'status': 'ready',
            'stream_url': stream_url,
            'filename': u_data.get('filename') or '',
            'cloud_id': str(torrent_id),
            'cloud_progress': 100.0,
            'provider': 'Real-Debrid',
        }
    except Exception as e:
        log(f"[DebridResolver] Real-Debrid status check error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _resolve_alldebrid_detailed(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None):
    if not token or token == 'empty_setting':
        return {'success': False, 'error': 'AllDebrid token not configured'}
    try:
        up_res = requests.post(
            f'https://api.alldebrid.com/v4/magnet/upload?agent=Orac&apikey={token}',
            data={'magnets[]': magnet_url},
            timeout=timeout
        )
        up_data = up_res.json()
        magnets = up_data.get('data', {}).get('magnets', [])
        if not magnets or magnets[0].get('error'):
            err = magnets[0].get('error', {}).get('message') if magnets else 'AllDebrid upload failed'
            return {'success': False, 'error': err}
        magnet_id = magnets[0].get('id')
        return _check_alldebrid_status(str(magnet_id), token, season=season, episode=episode, timeout=timeout, air_date=air_date, show_number=show_number)
    except Exception as e:
        log(f"[DebridResolver] AllDebrid resolve error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _check_alldebrid_status(magnet_id, token, season=None, episode=None, timeout=15, air_date=None, show_number=None):
    try:
        st_res = requests.get(f'https://api.alldebrid.com/v4/magnet/status?agent=Orac&apikey={token}&id={magnet_id}', timeout=timeout)
        m_data = st_res.json().get('data', {}).get('magnets', {})
        if isinstance(m_data, list):
            m_data = m_data[0] if m_data else {}
        code = int(m_data.get('statusCode', 0) or 0)
        if code >= 5:
            return {'success': False, 'error': f"AllDebrid magnet error: {m_data.get('status', code)}"}
        if code != 4:
            size = float(m_data.get('size', 0) or 0)
            downloaded = float(m_data.get('downloaded', 0) or 0)
            pct = round((downloaded / size) * 100.0, 1) if size > 0 else 0.0
            return {
                'success': True,
                'status': 'cloud_pending',
                'cloud_id': str(magnet_id),
                'cloud_progress': min(pct, 99.9),
                'provider': 'AllDebrid',
            }

        links = m_data.get('links', []) or []
        best = _pick_best_video_entry(links, name_key='filename', size_key='size', season=season, episode=episode, air_date=air_date, show_number=show_number)
        if not best or not best.get('link'):
            return {'success': False, 'error': 'No matching video file in AllDebrid magnet'}

        un_res = requests.get(
            f'https://api.alldebrid.com/v4/link/unlock?agent=Orac&apikey={token}',
            params={'link': best['link']},
            timeout=timeout
        )
        u_data = un_res.json().get('data', {})
        stream_url = u_data.get('link')
        if not stream_url:
            return {'success': False, 'error': 'AllDebrid unlock failed'}
        return {
            'success': True,
            'status': 'ready',
            'stream_url': stream_url,
            'filename': u_data.get('filename') or best.get('filename') or '',
            'cloud_id': str(magnet_id),
            'cloud_progress': 100.0,
            'provider': 'AllDebrid',
        }
    except Exception as e:
        log(f"[DebridResolver] AllDebrid status check error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _resolve_offcloud_detailed(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None):
    if not token or token == 'empty_setting':
        return {'success': False, 'error': 'Offcloud token not configured'}
    try:
        res = requests.post(f'https://offcloud.com/api/cloud?key={token}', json={'url': magnet_url}, timeout=timeout)
        data = res.json()
        req_id = data.get('requestId')
        if not req_id:
            return {'success': False, 'error': data.get('error') or 'Offcloud cloud add failed'}
        return _check_offcloud_status(str(req_id), token, season=season, episode=episode, timeout=timeout, air_date=air_date, show_number=show_number)
    except Exception as e:
        log(f"[DebridResolver] Offcloud resolve error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _check_offcloud_status(req_id, token, season=None, episode=None, timeout=15, air_date=None, show_number=None):
    try:
        res = requests.post(f'https://offcloud.com/api/cloud/status?key={token}', json={'requestIds': [req_id]}, timeout=timeout)
        requests_list = res.json().get('requests', [])
        item = requests_list[0] if requests_list else {}
        st = str(item.get('status', '')).lower()
        if st in ('error', 'canceled'):
            return {'success': False, 'error': f"Offcloud transfer {st}"}
        if st != 'downloaded':
            return {
                'success': True,
                'status': 'cloud_pending',
                'cloud_id': str(req_id),
                'cloud_progress': float(item.get('amount', 0) or 0),
                'provider': 'Offcloud',
            }
        # Explore directory or direct url
        exp_res = requests.get(f'https://offcloud.com/api/cloud/explore/{req_id}?key={token}', timeout=timeout)
        exp_urls = exp_res.json() if exp_res.status_code == 200 else []
        if isinstance(exp_urls, list) and exp_urls:
            entries = [{'path': u, 'size': 0, 'link': u} for u in exp_urls if isinstance(u, str)]
            best = _pick_best_video_entry(entries, name_key='path', size_key='size', season=season, episode=episode, air_date=air_date, show_number=show_number)
            if best:
                return {
                    'success': True,
                    'status': 'ready',
                    'stream_url': best['link'],
                    'filename': unquote(best['link'].split('/')[-1]),
                    'cloud_id': str(req_id),
                    'cloud_progress': 100.0,
                    'provider': 'Offcloud',
                }
        direct = item.get('url')
        if direct:
            return {
                'success': True,
                'status': 'ready',
                'stream_url': direct,
                'filename': item.get('fileName') or unquote(direct.split('/')[-1]),
                'cloud_id': str(req_id),
                'cloud_progress': 100.0,
                'provider': 'Offcloud',
            }
        return {'success': False, 'error': 'Offcloud returned no downloadable file'}
    except Exception as e:
        log(f"[DebridResolver] Offcloud status check error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def _resolve_easydebrid_detailed(magnet_url, info_hash, token, title="", season=None, episode=None, timeout=15, air_date=None, show_number=None):
    if not token or token == 'empty_setting':
        return {'success': False, 'error': 'EasyDebrid token not configured'}
    try:
        headers = {'Authorization': f'Bearer {token}'}
        res = requests.post('https://easydebrid.com/api/v1/link/generate', json={'url': magnet_url}, headers=headers, timeout=timeout)
        data = res.json()
        files = data.get('files', []) or []
        best = _pick_best_video_entry(files, name_key='filename', size_key='size', season=season, episode=episode, air_date=air_date, show_number=show_number)
        if not best or not best.get('url'):
            return {'success': False, 'error': data.get('error') or 'EasyDebrid generate failed'}
        return {
            'success': True,
            'status': 'ready',
            'stream_url': best['url'],
            'filename': best.get('filename') or '',
            'cloud_id': None,
            'cloud_progress': 100.0,
            'provider': 'EasyDebrid',
        }
    except Exception as e:
        log(f"[DebridResolver] EasyDebrid resolve error: {e}", level=LOGERROR)
        return {'success': False, 'error': str(e)}


def resolve_for_download(provider, magnet_url, info_hash=None, title="", season=None, episode=None, cfg=None, air_date=None, show_number=None, keep_in_cloud=True):
    """
    Adds a source to the Debrid cloud (if applicable) and resolves a direct download URL.
    Returns a dict: {success, status ('ready'|'cloud_pending'), stream_url, filename, cloud_id, cloud_progress, provider, error}.
    """
    if not cfg:
        cfg = {}
    p_lower = (provider or '').lower()
    if 'torbox' in p_lower or p_lower == 'tb':
        return _resolve_torbox_detailed(magnet_url, info_hash, cfg.get('tb.token'), title, season, episode, air_date=air_date, show_number=show_number)
    elif 'premiumize' in p_lower or p_lower == 'pm':
        return _resolve_premiumize_detailed(magnet_url, info_hash, cfg.get('pm.token'), title, season, episode, air_date=air_date, show_number=show_number, keep_in_cloud=keep_in_cloud)
    elif 'real-debrid' in p_lower or 'realdebrid' in p_lower or p_lower == 'rd':
        return _resolve_realdebrid_detailed(magnet_url, info_hash, cfg.get('rd.token'), title, season, episode, air_date=air_date, show_number=show_number)
    elif 'alldebrid' in p_lower or p_lower == 'ad':
        return _resolve_alldebrid_detailed(magnet_url, info_hash, cfg.get('ad.token'), title, season, episode, air_date=air_date, show_number=show_number)
    elif 'offcloud' in p_lower or p_lower == 'oc':
        return _resolve_offcloud_detailed(magnet_url, info_hash, cfg.get('oc.token'), title, season, episode, air_date=air_date, show_number=show_number)
    elif 'easydebrid' in p_lower or p_lower == 'ed':
        return _resolve_easydebrid_detailed(magnet_url, info_hash, cfg.get('ed.token'), title, season, episode, air_date=air_date, show_number=show_number)
    elif 'easynews' in p_lower or p_lower == 'en':
        from resources.lib.easynews_client import resolve_easynews
        url = resolve_easynews(magnet_url, cfg=cfg)
        if url:
            return {'success': True, 'status': 'ready', 'stream_url': url, 'filename': '', 'cloud_id': None, 'cloud_progress': 100.0, 'provider': 'EasyNews'}
        return {'success': False, 'error': 'EasyNews resolve failed'}
    else:
        return {'success': False, 'error': f'Unsupported provider: {provider}'}


def check_cloud_transfer_status(provider, cloud_id, magnet_url="", season=None, episode=None, cfg=None, air_date=None, show_number=None):
    """Polls an in-progress uncached transfer on the Debrid provider."""
    if not cfg:
        cfg = {}
    p_lower = (provider or '').lower()
    if 'torbox' in p_lower or p_lower == 'tb':
        return _check_torbox_status(cloud_id, cfg.get('tb.token'), season=season, episode=episode, air_date=air_date, show_number=show_number)
    elif 'premiumize' in p_lower or p_lower == 'pm':
        return _check_premiumize_status(cloud_id, magnet_url, cfg.get('pm.token'), season=season, episode=episode, air_date=air_date, show_number=show_number)
    elif 'real-debrid' in p_lower or 'realdebrid' in p_lower or p_lower == 'rd':
        return _check_realdebrid_status(cloud_id, cfg.get('rd.token'), season=season, episode=episode, air_date=air_date, show_number=show_number)
    elif 'alldebrid' in p_lower or p_lower == 'ad':
        return _check_alldebrid_status(cloud_id, cfg.get('ad.token'), season=season, episode=episode, air_date=air_date, show_number=show_number)
    elif 'offcloud' in p_lower or p_lower == 'oc':
        return _check_offcloud_status(cloud_id, cfg.get('oc.token'), season=season, episode=episode, air_date=air_date, show_number=show_number)
    return {'success': False, 'error': f'Cloud status polling not supported for {provider}'}


def resolve_stream(provider, magnet_url, info_hash, title="", season=None, episode=None, cfg=None, air_date=None, show_number=None):
    """
    Main dispatcher to resolve a magnet URL to a direct CDN stream link.
    """
    if not cfg:
        cfg = {}

    p_lower = (provider or '').lower()
    if 'torbox' in p_lower:
        return resolve_torbox(magnet_url, info_hash, cfg.get('tb.token'), title, season, episode, air_date=air_date, show_number=show_number)
    elif 'premiumize' in p_lower or 'pm' in p_lower:
        return resolve_premiumize(magnet_url, info_hash, cfg.get('pm.token'), title, season, episode, air_date=air_date, show_number=show_number)
    elif 'real-debrid' in p_lower or 'realdebrid' in p_lower or p_lower == 'rd':
        return resolve_realdebrid(magnet_url, info_hash, cfg.get('rd.token'), title, season, episode, air_date=air_date, show_number=show_number)
    elif 'alldebrid' in p_lower or p_lower == 'ad':
        res = _resolve_alldebrid_detailed(magnet_url, info_hash, cfg.get('ad.token'), title, season, episode, air_date=air_date, show_number=show_number)
        return res.get('stream_url') if res.get('success') and res.get('status') == 'ready' else None
    elif 'offcloud' in p_lower or p_lower == 'oc':
        res = _resolve_offcloud_detailed(magnet_url, info_hash, cfg.get('oc.token'), title, season, episode, air_date=air_date, show_number=show_number)
        return res.get('stream_url') if res.get('success') and res.get('status') == 'ready' else None
    elif 'easydebrid' in p_lower or p_lower == 'ed':
        res = _resolve_easydebrid_detailed(magnet_url, info_hash, cfg.get('ed.token'), title, season, episode, air_date=air_date, show_number=show_number)
        return res.get('stream_url') if res.get('success') and res.get('status') == 'ready' else None
    elif 'easynews' in p_lower or 'en' == p_lower:
        from resources.lib.easynews_client import resolve_easynews
        return resolve_easynews(magnet_url, cfg=cfg)
    else:
        log(f"[DebridResolver] Unsupported provider for direct resolve: {provider}", level=LOGWARNING)
        return None


# =====================================================================
# PRIORITY RANKING & PRE-RESOLVING
# =====================================================================

def get_provider_priority(provider_name, cfg):
    """Retrieves numeric priority rank for provider (lower = higher priority)."""
    p_key = {
        'TorBox': 'tb.priority',
        'Real-Debrid': 'rd.priority',
        'Premiumize.me': 'pm.priority',
        'AllDebrid': 'ad.priority',
        'Offcloud': 'oc.priority',
        'EasyDebrid': 'ed.priority',
        'EasyNews': 'en.priority'
    }.get(provider_name, f"{provider_name.lower()}.priority")

    default = DEFAULT_PRIORITIES.get(provider_name, 10)
    try:
        return int(cfg.get(p_key, str(default)))
    except (ValueError, TypeError):
        return default

def get_sort_key(item, sort_order=0):
    """
    Returns the sort tuple for an item based on sort_order:
    0: 'Quality, Provider, Size'
    1: 'Quality, Size, Provider'
    2: 'Provider, Quality, Size'
    3: 'Provider, Size, Quality'
    4: 'Size, Quality, Provider'
    5: 'Size, Provider, Quality'
    """
    q = -int(item.get('quality_rank', 1) or 1)
    p = int(item.get('provider_rank', 10) or 10)
    s = -float(item.get('size', 0) or 0)

    if sort_order == 1:
        return (q, s, p)
    elif sort_order == 2:
        return (p, q, s)
    elif sort_order == 3:
        return (p, s, q)
    elif sort_order == 4:
        return (s, q, p)
    elif sort_order == 5:
        return (s, p, q)
    else:
        return (q, p, s)

def rank_and_filter_cached_results(results, cache_map, cfg, search_info=None, extra_direct_results=None, pre_resolve_top=True):
    """
    Filters scraped results to only those cached on at least one Debrid provider,
    merges any extra direct stream results (e.g. Easynews),
    deduplicates multi-cached torrents to the highest priority provider,
    and sorts results according to the configured results.sort_order.
    Pre-resolves the #1 top-ranked stream and marks with is_resolved: True.
    """
    cached_results = []
    if results and cache_map:
        for item in results:
            h = item.get('hash', '').lower()
            cached_providers = cache_map.get(h, [])
            if not cached_providers:
                continue

            cached_providers.sort(key=lambda p: get_provider_priority(p, cfg))
            best_provider = cached_providers[0]

            enriched = dict(item)
            enriched['debrid'] = best_provider
            enriched['cache_provider'] = best_provider
            enriched['scrape_provider'] = 'external'
            enriched['provider_rank'] = get_provider_priority(best_provider, cfg)
            q_rank = get_quality_rank(item.get('quality'))
            enriched['quality_rank'] = q_rank
            if q_rank == 4: enriched['quality'] = '4K'
            elif q_rank == 3: enriched['quality'] = '1080p'
            elif q_rank == 2: enriched['quality'] = '720p'
            else: enriched['quality'] = item.get('quality') or 'SD'
            cached_results.append(enriched)

    if extra_direct_results:
        for extra in extra_direct_results:
            q_rank = get_quality_rank(extra.get('quality'))
            extra['quality_rank'] = q_rank
            if q_rank == 4: extra['quality'] = '4K'
            elif q_rank == 3: extra['quality'] = '1080p'
            elif q_rank == 2: extra['quality'] = '720p'
            else: extra['quality'] = extra.get('quality') or 'SD'
        cached_results.extend(extra_direct_results)

    if not cached_results:
        return []

    try:
        sort_order = int(cfg.get('results.sort_order', '0'))
    except (ValueError, TypeError):
        sort_order = 0

    log(f"[DebridResolver] Sorting {len(cached_results)} streams using results.sort_order={sort_order}", level=LOGINFO)
    cached_results.sort(key=lambda x: get_sort_key(x, sort_order))

    if pre_resolve_top:
        title = search_info.get('title', '') if search_info else ''
        season = search_info.get('season') if search_info else None
        episode = search_info.get('episode') if search_info else None
        air_date = (search_info.get('air_date') or search_info.get('premiered')) if search_info else None
        show_number = search_info.get('show_number') if search_info else None

        verified_results = []
        resolved_found = False
        max_attempts = 10
        attempts = 0

        for item in cached_results:
            if resolved_found:
                verified_results.append(item)
                continue

            if item.get('stream_url') or item.get('is_resolved'):
                item['is_resolved'] = True
                verified_results.append(item)
                resolved_found = True
                continue

            if attempts >= max_attempts:
                verified_results.append(item)
                continue

            attempts += 1
            log(f"[DebridResolver] Pre-resolving stream #{attempts}: {item.get('name')} on {item.get('debrid')}", level=LOGINFO)
            try:
                stream_url = resolve_stream(
                    item.get('debrid'),
                    item.get('url'),
                    item.get('hash'),
                    title=title,
                    season=season,
                    episode=episode,
                    cfg=cfg,
                    air_date=air_date,
                    show_number=show_number
                )
                if stream_url:
                    item['stream_url'] = stream_url
                    item['is_resolved'] = True
                    verified_results.append(item)
                    resolved_found = True
                    log(f"[DebridResolver] Stream successfully pre-resolved: {stream_url[:60]}...", level=LOGINFO)
                else:
                    log(f"[DebridResolver] Dropping unresolvable stream (missing target file/episode): {item.get('name')}", level=LOGINFO)
            except Exception as e:
                log(f"[DebridResolver] Failed to pre-resolve stream {item.get('name')}: {e}", level=LOGWARNING)

        cached_results = verified_results

    return cached_results
