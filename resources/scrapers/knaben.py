# -*- coding: utf-8 -*-
"""Knaben API v2 scraper ported from POV for Orac Server."""

from urllib.parse import quote_plus

from resources.scrapers.torrentgalaxy import source as _TorrentGalaxySource
from resources.scrapers.thread_manager_opt import ConcurrentScraperBase


class source(_TorrentGalaxySource):
    """Orac Server Knaben JSON API scraper (movies, episodes, season/show packs)."""

    PROVIDER_NAME = 'knaben'
    BASE_LINK = 'https://api.knaben.org'
    RESULTS_KEY = 'hits'
    HASH_KEY = 'hash'
    NAME_KEY = 'title'
    SIZE_KEY = 'bytes'
    SEEDERS_KEY = 'seeders'

    def _build_search_url(self, query, is_tv=False):
        category = '2000000' if is_tv else '3000000'
        return '%s/v2/search?dead&o=date&c=%s&q=%s' % (self.base_link, category, quote_plus(query.strip()))


class KnabenService(ConcurrentScraperBase):
    """Wrapper class for Knaben compatible with ScraperManager."""

    pack_capable = True

    def __init__(self):
        super().__init__('knaben')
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
