# -*- coding: utf-8 -*-
"""TorrentFunk JSON API scraper ported from POV for Orac Server."""

from urllib.parse import quote_plus

from resources.scrapers.torrentgalaxy import source as _TorrentGalaxySource
from resources.scrapers.thread_manager_opt import ConcurrentScraperBase


class source(_TorrentGalaxySource):
    """Orac Server TorrentFunk JSON API scraper (movies, episodes, season/show packs)."""

    PROVIDER_NAME = 'torrentfunk'
    BASE_LINK = 'https://www.torrentfunk.com'
    RESULTS_KEY = 'results'
    HASH_KEY = 'infohash'
    NAME_KEY = 'name'
    SIZE_KEY = 'size_bytes'
    SEEDERS_KEY = 'seeds'

    def _build_search_url(self, query, is_tv=False):
        category = '3' if is_tv else '1'
        return '%s/api/search.json?limit=100&sort=added&category=%s&q=%s' % (
            self.base_link, category, quote_plus(query.strip())
        )


class TorrentFunkService(ConcurrentScraperBase):
    """Wrapper class for TorrentFunk compatible with ScraperManager."""

    pack_capable = True

    def __init__(self):
        super().__init__('torrentfunk')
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
