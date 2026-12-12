# -*- coding: utf-8 -*-
"""TorrentsDB Stremio-protocol scraper ported from POV for Orac Server."""

import re
import threading
from time import time

import requests

from resources.lib.log_utils import LOGDEBUG, LOGERROR, LOGWARNING, log
from resources.scrapers import source_utils
from resources.scrapers.thread_manager_opt import ConcurrentScraperBase

_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
)


class source(ConcurrentScraperBase):
    """Orac Server TorrentsDB JSON API scraper (movies, episodes, season/show packs)."""

    timeout = 7
    priority = 1
    pack_capable = True
    hasMovies = True
    hasEpisodes = True

    _INFO = re.compile(r'💾.*')
    _SIZE = re.compile(r'((?:\d+\,\d+\.\d+|\d+\.\d+|\d+\,\d+|\d+)\s*(?:GB|GiB|Gb|MB|MiB|Mb))')
    _SEEDERS = re.compile(r'[👤👥]\s*(\d+)')

    _cache_lock = threading.Lock()
    _inflight = {}
    _response_cache = {}
    _CACHE_TTL = 15.0

    def __init__(self):
        super().__init__('torrentsdb')
        self._results_lock = threading.Lock()
        self.language = ['en']
        self.base_link = 'https://torrentsdb.com'
        self.movieSearch_link = '/stream/movie/%s.json'
        self.tvSearch_link = '/stream/series/%s:%s:%s.json'
        self.min_seeders = 0
        self.reset_results()

    def reset_results(self):
        """Resets the source results and item totals for a new scrape."""
        with self._results_lock:
            self.source_results = []
            self.item_totals = {'4K': 0, '1080p': 0, '720p': 0, 'SD': 0, 'CAM': 0}

    @classmethod
    def clear_cache(cls):
        """Clears the short-TTL stream response cache."""
        with cls._cache_lock:
            cls._response_cache.clear()
            cls._inflight.clear()

    def _fetch_streams(self, url):
        """Fetches stream list for url with in-flight coalescing and short-TTL caching."""
        now = time()
        owner = False
        event = None

        with self._cache_lock:
            expired = [k for k, (ts, _val) in self._response_cache.items() if now - ts > self._CACHE_TTL]
            for k in expired:
                self._response_cache.pop(k, None)

            cached = self._response_cache.get(url)
            if cached and (now - cached[0]) <= self._CACHE_TTL:
                return list(cached[1])

            if url in self._inflight:
                event = self._inflight[url]
            else:
                event = threading.Event()
                self._inflight[url] = event
                owner = True

        if not owner:
            event.wait(timeout=self.timeout + 2)
            with self._cache_lock:
                cached = self._response_cache.get(url)
                return list(cached[1]) if cached else []

        streams = []
        try:
            resp = requests.get(
                url,
                headers={'User-Agent': _USER_AGENT, 'Accept': 'application/json, text/plain, */*'},
                timeout=self.timeout,
            )
            if resp.status_code not in (200, 201):
                log(f'TORRENTSDB: HTTP {resp.status_code} for {url}', LOGWARNING)
            else:
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        raw_streams = payload.get('streams') or []
                        if isinstance(raw_streams, list):
                            streams = raw_streams
                except ValueError:
                    log(f'TORRENTSDB: Non-JSON response for {url}', LOGDEBUG)
        except Exception as exc:
            log(f'TORRENTSDB fetch error ({url}): {exc}', LOGWARNING)
        finally:
            with self._cache_lock:
                self._response_cache[url] = (time(), streams)
                ev = self._inflight.pop(url, None)
                if ev is not None:
                    ev.set()

        return list(streams)

    def _parse_stream_meta(self, file_entry):
        raw_text = file_entry.get('title') or file_entry.get('description') or ''
        lines = raw_text.split('\n')
        if not lines:
            return None, '', 0
        info_lines = [line for line in lines if self._INFO.search(line)]
        file_info = info_lines[0] if info_lines else raw_text
        try:
            seeders = int(self._SEEDERS.search(file_info).group(1))
        except Exception:
            seeders = 0
        name = source_utils.clean_name(lines[0])
        return name, file_info, seeders

    def _make_item(self, file_entry, name, name_info, file_info, seeders):
        info_hash = file_entry.get('infoHash')
        if not info_hash:
            return None
        magnet_url = 'magnet:?xt=urn:btih:%s&dn=%s' % (info_hash, name)
        quality, info = source_utils.get_release_quality(name_info, magnet_url)
        try:
            size_match = self._SIZE.search(file_info)
            if size_match:
                dsize, isize = source_utils._size(size_match.group(0))
                if isize:
                    info.insert(0, isize)
            else:
                dsize = 0
        except Exception:
            dsize = 0

        return {
            'provider': 'torrentsdb',
            'source': 'torrent',
            'seeders': seeders,
            'hash': info_hash,
            'name': name,
            'name_info': name_info,
            'quality': quality,
            'language': 'en',
            'url': magnet_url,
            'info': ' | '.join(info),
            'direct': False,
            'debridonly': True,
            'true_size': True,
            'size': dsize,
        }

    @staticmethod
    def _normalize_title(raw_title):
        return (
            str(raw_title or '')
            .replace('&', 'and')
            .replace('Special Victims Unit', 'SVU')
            .replace('/', ' ')
            .replace('$', 's')
        )

    def _apply_timeout(self, data):
        if 'timeout' in data:
            try:
                self.timeout = int(data['timeout'])
            except (TypeError, ValueError):
                pass

    def sources(self, data, hostDict):
        """Scrapes TorrentsDB for single movie or episode sources."""
        self.reset_results()
        if not data:
            return self.source_results

        start_time = time()
        try:
            imdb = data.get('imdb') or data.get('imdb_id')
            if not imdb:
                return self.source_results

            self._apply_timeout(data)
            aliases = source_utils.aliases_to_array(data.get('aliases') or [])
            year = str(data.get('year') or '')

            if 'tvshowtitle' in data:
                title = self._normalize_title(data['tvshowtitle'])
                episode_title = data.get('title')
                season = data['season']
                episode = data['episode']
                hdlr = (
                    (data.get('date_hdlr') if data.get('is_daily') else None)
                    or data.get('anime_hdlr')
                    or ('S%02dE%02d' % (int(season), int(episode)))
                )
                years = None
                url = '%s%s' % (self.base_link, self.tvSearch_link % (imdb, season, episode))
            else:
                title = self._normalize_title(data.get('title'))
                episode_title = None
                hdlr = year
                try:
                    yr = int(year)
                    years = [str(yr - 1), str(yr), str(yr + 1)]
                except (TypeError, ValueError):
                    years = None
                url = '%s%s' % (self.base_link, self.movieSearch_link % imdb)

            if not title:
                return self.source_results

            files = self._fetch_streams(url)
            if not files:
                return self.source_results

            undesirables = source_utils.get_undesirables()
            check_foreign_audio = source_utils.check_foreign_audio()

            local_sources = []
            local_totals = {}
            seen = set()

            for file_entry in files:
                try:
                    info_hash = file_entry.get('infoHash')
                    if not info_hash or info_hash in seen:
                        continue

                    name, file_info, seeders = self._parse_stream_meta(file_entry)
                    if not name or self.min_seeders > seeders:
                        continue

                    if not source_utils.check_title(title, aliases, name, hdlr, year, years):
                        continue

                    name_info = source_utils.info_from_name(name, title, year, hdlr, episode_title)
                    if source_utils.remove_lang(name_info, check_foreign_audio):
                        continue
                    if undesirables and source_utils.remove_undesirables(name_info, undesirables):
                        continue

                    item = self._make_item(file_entry, name, name_info, file_info, seeders)
                    if not item:
                        continue

                    seen.add(info_hash)
                    local_sources.append(item)
                    quality = item['quality']
                    local_totals[quality] = local_totals.get(quality, 0) + 1
                except Exception as exc:
                    log(f'TORRENTSDB result loop error: {exc}', LOGDEBUG)

            self.add_sources_thread_safe(local_sources, local_totals)
            self.log_results_thread_safe(start_time, suffix='')
            return self.source_results
        except Exception:
            source_utils.scraper_error('TORRENTSDB')
            return self.source_results

    def sources_packs(self, data, hostDict, search_series=False, total_seasons=None, bypass_filter=False):
        """Scrapes TorrentsDB for season packs or full-series packs."""
        self.reset_results()
        if not data:
            return self.source_results

        start_time = time()
        try:
            imdb = data.get('imdb') or data.get('imdb_id')
            tvshowtitle = data.get('tvshowtitle')
            if not imdb or not tvshowtitle:
                return self.source_results

            self._apply_timeout(data)
            total_seasons = total_seasons or data.get('total_seasons')
            title = self._normalize_title(tvshowtitle)
            aliases = source_utils.aliases_to_array(data.get('aliases') or [])
            year = str(data.get('year') or '')
            season = str(data['season'])
            episode = data.get('episode', 1)

            url = '%s%s' % (self.base_link, self.tvSearch_link % (imdb, season, episode))
            files = self._fetch_streams(url)
            if not files:
                return self.source_results

            undesirables = source_utils.get_undesirables()
            check_foreign_audio = source_utils.check_foreign_audio()

            local_sources = []
            local_totals = {}
            seen = set()

            for file_entry in files:
                try:
                    info_hash = file_entry.get('infoHash')
                    if not info_hash or info_hash in seen:
                        continue

                    name, file_info, seeders = self._parse_stream_meta(file_entry)
                    if not name or self.min_seeders > seeders:
                        continue

                    episode_start, episode_end = 0, 0
                    last_season = total_seasons
                    if not search_series:
                        if not bypass_filter:
                            valid, episode_start, episode_end = source_utils.filter_season_pack(
                                title, aliases, year, season, name
                            )
                            if not valid:
                                continue
                        package = 'season'
                    else:
                        if not bypass_filter:
                            valid, last_season = source_utils.filter_show_pack(
                                title, aliases, imdb, year, season, name, total_seasons
                            )
                            if not valid:
                                continue
                        package = 'show'

                    name_info = source_utils.info_from_name(name, title, year, season=season, pack=package)
                    if source_utils.remove_lang(name_info, check_foreign_audio):
                        continue
                    if undesirables and source_utils.remove_undesirables(name_info, undesirables):
                        continue

                    item = self._make_item(file_entry, name, name_info, file_info, seeders)
                    if not item:
                        continue

                    item['package'] = package
                    if search_series:
                        item['last_season'] = last_season
                    elif episode_start:
                        item.update({'episode_start': episode_start, 'episode_end': episode_end})

                    seen.add(info_hash)
                    local_sources.append(item)
                    quality = item['quality']
                    local_totals[quality] = local_totals.get(quality, 0) + 1
                except Exception as exc:
                    log(f'TORRENTSDB pack loop error: {exc}', LOGDEBUG)

            self.add_sources_thread_safe(local_sources, local_totals)
            self.log_results_thread_safe(start_time, suffix='(pack)')
            return self.source_results
        except Exception:
            source_utils.scraper_error('TORRENTSDB')
            return self.source_results


class TorrentsDBService(ConcurrentScraperBase):
    """Wrapper class for TorrentsDB compatible with ScraperManager."""

    pack_capable = True

    def __init__(self):
        super().__init__('torrentsdb')
        self.scraper = source()

    def scrape_sources(self, data):
        return source().sources(data, hostDict={})

    def scrape_packs(self, data, search_series=False, total_seasons=None, bypass_filter=False):
        return source().sources_packs(
            data,
            hostDict={},
            search_series=search_series,
            total_seasons=total_seasons,
            bypass_filter=bypass_filter,
        )

    async def scrape_sources_async(self, data):
        return self.scrape_sources(data)

    async def scrape_packs_async(self, data, search_series=False, total_seasons=None, bypass_filter=False):
        return self.scrape_packs(
            data,
            search_series=search_series,
            total_seasons=total_seasons,
            bypass_filter=bypass_filter,
        )
