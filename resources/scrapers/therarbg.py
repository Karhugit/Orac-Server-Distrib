# -*- coding: utf-8 -*-
"""TheRARBG scraper ported from POV for Orac Server (shares get-posts JSON engine with TorrentGalaxy)."""

from resources.scrapers.torrentgalaxy import source as _TorrentGalaxySource
from resources.scrapers.thread_manager_opt import ConcurrentScraperBase


class source(_TorrentGalaxySource):
    """Orac Server TheRARBG JSON API scraper (movies, episodes, season/show packs)."""

    PROVIDER_NAME = 'therarbg'
    BASE_LINK = 'https://therarbg.to'


class TheRARBGService(ConcurrentScraperBase):
    """Wrapper class for TheRARBG compatible with ScraperManager."""

    pack_capable = True

    def __init__(self):
        super().__init__('therarbg')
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
