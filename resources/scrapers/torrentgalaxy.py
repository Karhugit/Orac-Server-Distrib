# -*- coding: utf-8 -*-
"""TorrentGalaxy scraper ported from POV for Orac Server."""

import re
import threading
from time import time
from urllib.parse import quote_plus

import requests

from resources.lib.log_utils import LOGDEBUG, LOGERROR, LOGWARNING, log
from resources.scrapers import source_utils
from resources.scrapers.thread_manager_opt import ConcurrentScraperBase

_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
)


class source(ConcurrentScraperBase):
    """Orac Server TorrentGalaxy JSON API scraper (movies, episodes, season/show packs)."""

    PROVIDER_NAME = 'torrentgalaxy'
    BASE_LINK = 'https://torrentgalaxy.one'
    RESULTS_KEY = 'results'
    HASH_KEY = 'h'
    NAME_KEY = 'n'
    SIZE_KEY = 's'
    SEEDERS_KEY = 'se'
    priority = 2
    pack_capable = True
    hasMovies = True
    hasEpisodes = True

    def __init__(self):
        super().__init__(self.PROVIDER_NAME)
        self._results_lock = threading.Lock()
        self._seen_lock = threading.Lock()
        self._seen_hashes = set()
        self.language = ['en']
        self.base_link = self.BASE_LINK
        self.search_link = '/get-posts/format:json:keywords:%s'
        self.min_seeders = 0
        self.reset_results()

    def reset_results(self):
        """Resets the source results and item totals for a new scrape."""
        with self._results_lock:
            self.source_results = []
            self.item_totals = {'4K': 0, '1080p': 0, '720p': 0, 'SD': 0, 'CAM': 0}
        with self._seen_lock:
            self._seen_hashes.clear()

    def _claim_hash(self, info_hash):
        key = str(info_hash or '').lower()
        if not key:
            return False
        with self._seen_lock:
            if key in self._seen_hashes:
                return False
            self._seen_hashes.add(key)
            return True

    def _build_search_url(self, query, is_tv=False):
        return '%s%s' % (self.base_link, self.search_link % quote_plus(query.strip()))

    def _fetch_results(self, url):
        resp = requests.get(
            url,
            headers={'User-Agent': _USER_AGENT, 'Accept': 'application/json, text/plain, */*'},
            timeout=7,
        )
        if resp.status_code not in (200, 201):
            log(f'{self.PROVIDER_NAME.upper()}: HTTP {resp.status_code} for {url}', LOGWARNING)
            return []
        try:
            payload = resp.json()
        except ValueError:
            log(f'{self.PROVIDER_NAME.upper()}: Non-JSON response for {url}', LOGDEBUG)
            return []
        if not isinstance(payload, dict):
            return []
        files = payload.get(self.RESULTS_KEY) or []
        return files if isinstance(files, list) else []

    def _make_item(self, file_entry, name, name_info, seeders):
        info_hash = file_entry[self.HASH_KEY]
        magnet_url = 'magnet:?xt=urn:btih:%s&dn=%s' % (info_hash, name)
        quality, info = source_utils.get_release_quality(name_info, magnet_url)
        try:
            file_size_bytes = float(file_entry[self.SIZE_KEY])
            dsize, isize = source_utils.convert_size(file_size_bytes, to='GB')
            if isize:
                info.insert(0, isize)
        except Exception:
            dsize = 0

        return {
            'provider': self.PROVIDER_NAME,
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

    def _parse_seeders(self, file_entry):
        try:
            return int(file_entry.get(self.SEEDERS_KEY) or 0)
        except (TypeError, ValueError):
            return 0

    def sources(self, data, hostDict):
        """Scrapes TorrentGalaxy for single movie or episode sources."""
        self.reset_results()
        if not data:
            return self.source_results

        start_time = time()
        try:
            self.aliases = data.get('aliases') or []
            self.year = str(data.get('year') or '')
            self.imdb = data.get('imdb') or data.get('imdb_id')
            is_tv = 'tvshowtitle' in data

            if is_tv:
                self.title = self._normalize_title(data['tvshowtitle'])
                self.episode_title = data.get('title')
                self.hdlr = (
                    (data.get('date_hdlr') if data.get('is_daily') else None)
                    or data.get('anime_hdlr')
                    or ('S%02dE%02d' % (int(data['season']), int(data['episode'])))
                )
                self.years = None
            else:
                self.title = self._normalize_title(data.get('title'))
                self.episode_title = None
                self.hdlr = self.year
                try:
                    yr = int(self.year)
                    self.years = [str(yr - 1), str(yr), str(yr + 1)]
                except (TypeError, ValueError):
                    self.years = None

            query = '%s %s' % (re.sub(r'[^A-Za-z0-9\s\.-]+', '', self.title), self.hdlr)
            url = self._build_search_url(query, is_tv=is_tv)

            self.undesirables = source_utils.get_undesirables()
            self.check_foreign_audio = source_utils.check_foreign_audio()

            self.thread_manager.scrape_urls_optimized(
                urls=[url],
                scraping_function=self.get_sources_worker,
                timeout=15,
            )

            self.log_results_thread_safe(start_time, suffix='')
            return self.source_results
        except Exception:
            source_utils.scraper_error(self.PROVIDER_NAME.upper())
            return self.source_results

    def get_sources_worker(self, url):
        """Worker that fetches and filters single movie/episode results."""
        tag = self.PROVIDER_NAME.upper()
        try:
            files = self._fetch_results(url)
            if not files:
                log(f'{tag}: No results found for {url}', LOGDEBUG)
                return

            log(f'{tag}: Found {len(files)} potential results for {url}', LOGDEBUG)

            local_sources = []
            local_totals = {}
            ep_strings = (r'[.-]s\d{2}e\d{2}([.-]?)', r'[.-]s\d{2}([.-]?)', r'[.-]season[.-]?\d{1,2}[.-]?')

            for file_entry in files:
                try:
                    if not isinstance(file_entry, dict):
                        continue
                    raw_name = file_entry.get(self.NAME_KEY)
                    if not raw_name or not self._claim_hash(file_entry.get(self.HASH_KEY)):
                        continue

                    seeders = self._parse_seeders(file_entry)
                    if self.min_seeders > seeders:
                        continue

                    name = source_utils.clean_name(raw_name)
                    if not source_utils.check_title(self.title, self.aliases, name, self.hdlr, self.year, self.years):
                        continue

                    name_info = source_utils.info_from_name(name, self.title, self.year, self.hdlr, self.episode_title)
                    if source_utils.remove_lang(name_info, self.check_foreign_audio):
                        continue
                    if self.undesirables and source_utils.remove_undesirables(name_info, self.undesirables):
                        continue

                    if not self.episode_title:
                        name_lower = name.lower()
                        if any(re.search(pat, name_lower) for pat in ep_strings):
                            continue

                    item = self._make_item(file_entry, name, name_info, seeders)
                    local_sources.append(item)
                    quality = item['quality']
                    local_totals[quality] = local_totals.get(quality, 0) + 1
                except Exception:
                    source_utils.scraper_error(tag)

            self.add_sources_thread_safe(local_sources, local_totals)
            log(f'{tag}: Added {len(local_sources)} sources from {url}', LOGDEBUG)
        except Exception:
            source_utils.scraper_error(tag)

    def sources_packs(self, data, hostDict, search_series=False, total_seasons=None, bypass_filter=False):
        """Scrapes TorrentGalaxy for season packs or full-series packs."""
        self.reset_results()
        if not data:
            return self.source_results

        start_time = time()
        try:
            self.search_series = search_series
            self.total_seasons = total_seasons or data.get('total_seasons')
            self.bypass_filter = bypass_filter

            self.title = self._normalize_title(data['tvshowtitle'])
            self.aliases = data.get('aliases') or []
            self.imdb = data.get('imdb') or data.get('imdb_id')
            self.year = str(data.get('year') or '')
            self.season_x = str(data['season'])
            self.season_xx = self.season_x.zfill(2)
            self.undesirables = source_utils.get_undesirables()
            self.check_foreign_audio = source_utils.check_foreign_audio()

            query = re.sub(r'[^A-Za-z0-9\s\.-]+', '', self.title)
            if search_series:
                terms = (query + ' Season', query + ' Complete')
            else:
                terms = (query + ' S%s' % self.season_xx, query + ' Season %s' % self.season_x)

            links = [self._build_search_url(term, is_tv=True) for term in terms]
            self.thread_manager.scrape_urls_optimized(
                urls=links,
                scraping_function=self.get_sources_packs_worker,
                timeout=20,
            )

            self.log_results_thread_safe(start_time, suffix='(pack)')
            return self.source_results
        except Exception:
            source_utils.scraper_error(self.PROVIDER_NAME.upper())
            return self.source_results

    def get_sources_packs_worker(self, link):
        """Worker that fetches and filters season/show pack results."""
        tag = self.PROVIDER_NAME.upper()
        try:
            files = self._fetch_results(link)
            if not files:
                log(f'{tag}: No pack results found for {link}', LOGDEBUG)
                return

            log(f'{tag}: Found {len(files)} potential pack results for {link}', LOGDEBUG)

            local_sources = []
            local_totals = {}

            for file_entry in files:
                try:
                    if not isinstance(file_entry, dict):
                        continue
                    raw_name = file_entry.get(self.NAME_KEY)
                    if not raw_name or not self._claim_hash(file_entry.get(self.HASH_KEY)):
                        continue

                    seeders = self._parse_seeders(file_entry)
                    if self.min_seeders > seeders:
                        continue

                    name = source_utils.clean_name(raw_name)
                    episode_start, episode_end = 0, 0
                    if not self.search_series:
                        if not self.bypass_filter:
                            valid, episode_start, episode_end = source_utils.filter_season_pack(
                                self.title, self.aliases, self.year, self.season_x, name
                            )
                            if not valid:
                                continue
                        package = 'season'
                    else:
                        if not self.bypass_filter:
                            valid, last_season = source_utils.filter_show_pack(
                                self.title, self.aliases, self.imdb, self.year, self.season_x, name, self.total_seasons
                            )
                            if not valid:
                                continue
                        else:
                            last_season = self.total_seasons
                        package = 'show'

                    name_info = source_utils.info_from_name(
                        name, self.title, self.year, season=self.season_x, pack=package
                    )
                    if source_utils.remove_lang(name_info, self.check_foreign_audio):
                        continue
                    if self.undesirables and source_utils.remove_undesirables(name_info, self.undesirables):
                        continue

                    item = self._make_item(file_entry, name, name_info, seeders)
                    item['package'] = package
                    if self.search_series:
                        item['last_season'] = last_season
                    elif episode_start:
                        item.update({'episode_start': episode_start, 'episode_end': episode_end})

                    local_sources.append(item)
                    quality = item['quality']
                    local_totals[quality] = local_totals.get(quality, 0) + 1
                except Exception:
                    source_utils.scraper_error(tag)

            self.add_sources_thread_safe(local_sources, local_totals)
            log(f'{tag}: Added {len(local_sources)} pack sources from {link}', LOGDEBUG)
        except Exception:
            source_utils.scraper_error(tag)


class TorrentGalaxyService(ConcurrentScraperBase):
    """Wrapper class for TorrentGalaxy compatible with ScraperManager."""

    pack_capable = True

    def __init__(self):
        super().__init__('torrentgalaxy')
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
