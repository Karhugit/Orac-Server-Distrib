# -*- coding: utf-8 -*-
"""Rutor HTML scraper ported from POV for Orac Server."""

import re
import threading
from time import time
from urllib.parse import quote_plus, unquote_plus

import requests

from resources.lib.log_utils import LOGDEBUG, LOGWARNING, log
from resources.scrapers import source_utils
from resources.scrapers.modules import client
from resources.scrapers.thread_manager_opt import ConcurrentScraperBase

_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
)


class source(ConcurrentScraperBase):
    """Orac Server Rutor HTML scraper (movies and season/show packs)."""

    priority = 3
    pack_capable = True
    hasMovies = True
    hasEpisodes = True

    def __init__(self):
        super().__init__('rutor')
        self._results_lock = threading.Lock()
        self._seen_lock = threading.Lock()
        self._seen_hashes = set()
        self.language = ['en']
        self.base_link = 'https://rutor.info'
        self.search_link = '/search/%s/%s'
        self.movie_params = '0/0/0/8'
        self.tvshow_params = '0/0/0/8'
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

    @staticmethod
    def _clean_rutor_name(raw_title):
        name = source_utils.clean_name(raw_title)
        for old, new in (
            ('2./.', ''),
            ('./.', ''),
            ('|.', ''),
            ('...', '.'),
            ('..', '.'),
            (',.', '.'),
            (':.', '.'),
        ):
            name = name.replace(old, new)
        return name

    @staticmethod
    def _normalize_title(raw_title):
        return (
            str(raw_title or '')
            .replace('&', 'and')
            .replace('Special Victims Unit', 'SVU')
            .replace('/', ' ')
            .replace('$', 's')
        )

    def _fetch_rows(self, url):
        resp = requests.get(
            url,
            headers={'User-Agent': _USER_AGENT},
            timeout=7,
        )
        if resp.status_code not in (200, 201):
            log(f'RUTOR: HTTP {resp.status_code} for {url}', LOGWARNING)
            return []

        html = resp.text
        if not html or '<div id="index">' not in html:
            return []

        table = client.parseDOM(html, 'div', attrs={'id': 'index'})
        rows = client.parseDOM(table, 'tr')
        files = []
        for row in rows:
            try:
                if 'magnet:' not in row:
                    continue
                columns = re.findall(r'<td.*?>(.*?)</td>', row, re.DOTALL)
                if len(columns) < 3:
                    continue

                magnet_match = re.search(r'href\s*=\s*["\'](magnet:.+?)["\']', columns[1], re.I)
                if not magnet_match:
                    continue
                magnet = unquote_plus(magnet_match.group(1)).replace('&amp;', '&').replace('&#x3D;', '=').split('&tr')[0]
                magnet = magnet.replace('&dn=rutor.info', '&dn=[rutor.info]')

                hash_match = re.search(r'btih:(.*?)(?:&|$)', magnet, re.I)
                title_match = re.search(r'/torrent/.+?["\']>(.+?)<', columns[1], re.I)
                if not hash_match or not title_match:
                    continue

                info_hash = hash_match.group(1)
                parsed_title = title_match.group(1)

                try:
                    seeders_dom = client.parseDOM(columns[-1], 'span', attrs={'class': 'green'})
                    seeders_raw = re.search(r'/>(.+)', seeders_dom[0], re.I).group(1).replace('&nbsp;', ' ').strip()
                    if 'K' in seeders_raw.upper():
                        seeders = int(float(seeders_raw.upper().rstrip('K').strip()) * 1000)
                    else:
                        seeders = int(float(seeders_raw))
                except Exception:
                    seeders = 0

                size = columns[-2].replace('&nbsp;', ' ').strip()
                files.append({
                    'hash': info_hash,
                    'title': parsed_title,
                    'seeders': seeders,
                    'size': size,
                })
            except Exception:
                continue
        return files

    def _make_item(self, file_entry, name, name_info, seeders):
        info_hash = file_entry['hash']
        magnet_url = 'magnet:?xt=urn:btih:%s&dn=%s' % (info_hash, name)
        quality, info = source_utils.get_release_quality(name_info, magnet_url)
        try:
            dsize, isize = source_utils._size(file_entry['size'])
            if isize:
                info.insert(0, isize)
        except Exception:
            dsize = 0

        return {
            'provider': 'rutor',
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

    def sources(self, data, hostDict):
        """Scrapes Rutor for movie sources (episodes are handled via sources_packs)."""
        self.reset_results()
        if not data or 'tvshowtitle' in data:
            return self.source_results

        start_time = time()
        try:
            self.aliases = source_utils.aliases_to_array(data.get('aliases') or [])
            self.year = str(data.get('year') or '')
            self.title = self._normalize_title(data.get('title'))
            if not self.title:
                return self.source_results

            self.episode_title = None
            self.hdlr = self.year
            try:
                yr = int(self.year)
                self.years = [str(yr - 1), str(yr), str(yr + 1)]
            except (TypeError, ValueError):
                self.years = None

            query = '%s %s' % (self.title, self.hdlr)
            query = re.sub(r'[^A-Za-z0-9\s\.-]+', '', query).strip()
            url = '%s%s' % (self.base_link, self.search_link % (self.movie_params, quote_plus(query)))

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
            source_utils.scraper_error('RUTOR')
            return self.source_results

    def get_sources_worker(self, url):
        """Worker that fetches and filters movie results from Rutor HTML."""
        try:
            files = self._fetch_rows(url)
            if not files:
                log(f'RUTOR: No results found for {url}', LOGDEBUG)
                return

            log(f'RUTOR: Found {len(files)} potential results for {url}', LOGDEBUG)

            local_sources = []
            local_totals = {}
            ep_strings = (r'[.-]s\d{2}e\d{2}([.-]?)', r'[.-]s\d{2}([.-]?)', r'[.-]season[.-]?\d{1,2}[.-]?')

            for file_entry in files:
                try:
                    if not self._claim_hash(file_entry.get('hash')):
                        continue

                    try:
                        seeders = int(file_entry.get('seeders') or 0)
                        if self.min_seeders > seeders:
                            continue
                    except (TypeError, ValueError):
                        seeders = 0

                    name = self._clean_rutor_name(file_entry['title'])
                    if not source_utils.check_title(self.title, self.aliases, name, self.hdlr, self.year, self.years):
                        continue

                    name_info = source_utils.info_from_name(name, self.title, self.year, self.hdlr, self.episode_title)
                    if source_utils.remove_lang(name_info, self.check_foreign_audio):
                        continue
                    if self.undesirables and source_utils.remove_undesirables(name_info, self.undesirables):
                        continue

                    name_lower = name.lower()
                    if any(re.search(pat, name_lower) for pat in ep_strings):
                        continue

                    item = self._make_item(file_entry, name, name_info, seeders)
                    local_sources.append(item)
                    quality = item['quality']
                    local_totals[quality] = local_totals.get(quality, 0) + 1
                except Exception:
                    source_utils.scraper_error('RUTOR')

            self.add_sources_thread_safe(local_sources, local_totals)
            log(f'RUTOR: Added {len(local_sources)} sources from {url}', LOGDEBUG)
        except Exception:
            source_utils.scraper_error('RUTOR')

    def sources_packs(self, data, hostDict, search_series=False, total_seasons=None, bypass_filter=False):
        """Scrapes Rutor for TV season packs or full-series packs."""
        self.reset_results()
        if not data:
            return self.source_results

        start_time = time()
        try:
            self.search_series = search_series
            self.total_seasons = total_seasons or data.get('total_seasons')
            self.bypass_filter = bypass_filter

            self.aliases = source_utils.aliases_to_array(data.get('aliases') or [])
            self.title = self._normalize_title(data.get('tvshowtitle'))
            if not self.title:
                return self.source_results

            self.imdb = data.get('imdb') or data.get('imdb_id')
            self.year = str(data.get('year') or '')
            self.season_x = str(data['season'])
            self.season_xx = self.season_x.zfill(2)
            self.undesirables = source_utils.get_undesirables()
            self.check_foreign_audio = source_utils.check_foreign_audio()

            query = re.sub(r'[^A-Za-z0-9\s\.-]+', '', self.title).strip()
            if search_series:
                queries = [
                    self.search_link % (self.tvshow_params, quote_plus(query + ' Season')),
                    self.search_link % (self.tvshow_params, quote_plus(query + ' Complete')),
                ]
            else:
                queries = [
                    self.search_link % (self.tvshow_params, quote_plus(query + ' S%s' % self.season_xx)),
                    self.search_link % (self.tvshow_params, quote_plus(query + ' Season %s' % self.season_x)),
                ]

            links = ['%s%s' % (self.base_link, path) for path in queries]
            self.thread_manager.scrape_urls_optimized(
                urls=links,
                scraping_function=self.get_sources_packs_worker,
                timeout=20,
            )

            self.log_results_thread_safe(start_time, suffix='(pack)')
            return self.source_results
        except Exception:
            source_utils.scraper_error('RUTOR')
            return self.source_results

    def get_sources_packs_worker(self, link):
        """Worker that fetches and filters season/show pack results from Rutor HTML."""
        try:
            files = self._fetch_rows(link)
            if not files:
                log(f'RUTOR: No pack results found for {link}', LOGDEBUG)
                return

            log(f'RUTOR: Found {len(files)} potential pack results for {link}', LOGDEBUG)

            local_sources = []
            local_totals = {}

            for file_entry in files:
                try:
                    if not self._claim_hash(file_entry.get('hash')):
                        continue

                    try:
                        seeders = int(file_entry.get('seeders') or 0)
                        if self.min_seeders > seeders:
                            continue
                    except (TypeError, ValueError):
                        seeders = 0

                    name = self._clean_rutor_name(file_entry['title'])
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
                    source_utils.scraper_error('RUTOR')

            self.add_sources_thread_safe(local_sources, local_totals)
            log(f'RUTOR: Added {len(local_sources)} pack sources from {link}', LOGDEBUG)
        except Exception:
            source_utils.scraper_error('RUTOR')


class RutorService(ConcurrentScraperBase):
    """Wrapper class for Rutor compatible with ScraperManager."""

    pack_capable = True

    def __init__(self):
        super().__init__('rutor')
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
