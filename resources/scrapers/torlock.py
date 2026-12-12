# -*- coding: utf-8 -*-
"""TorLock Torznab XML scraper ported from POV for Orac Server."""

from urllib.parse import quote_plus
import xml.etree.ElementTree as ET

import requests

from resources.lib.log_utils import LOGDEBUG, LOGWARNING, log
from resources.scrapers.torrentgalaxy import _USER_AGENT, source as _TorrentGalaxySource
from resources.scrapers.thread_manager_opt import ConcurrentScraperBase

_TORZNAB_NS = {'torznab': 'http://torznab.com/schemas/2015/feed'}


class source(_TorrentGalaxySource):
    """Orac Server TorLock Torznab XML scraper (movies, episodes, season/show packs)."""

    PROVIDER_NAME = 'torlock'
    BASE_LINK = 'https://www.torlock.com'
    HASH_KEY = 'infohash'
    NAME_KEY = 'title'
    SIZE_KEY = 'size'
    SEEDERS_KEY = 'seeders'

    def _build_search_url(self, query, is_tv=False):
        category = 'tvsearch' if is_tv else 'movie-search'
        return '%s/torznab/api?t=%s&q=%s' % (self.base_link, category, quote_plus(query.strip()))

    def _fetch_results(self, url):
        resp = requests.get(
            url,
            headers={'User-Agent': _USER_AGENT},
            timeout=7,
        )
        if resp.status_code not in (200, 201):
            log(f'TORLOCK: HTTP {resp.status_code} for {url}', LOGWARNING)
            return []

        raw_xml = resp.text
        if not raw_xml:
            return []

        try:
            root = ET.fromstring(raw_xml)
        except ET.ParseError:
            log(f'TORLOCK: Invalid XML response for {url}', LOGDEBUG)
            return []

        files = []
        for item in root.iter('item'):
            try:
                title = item.findtext('title')
                if not title:
                    continue
                size_val = item.findtext('size')
                if size_val is None:
                    enc = item.find('enclosure')
                    if enc is not None:
                        size_val = enc.get('length')

                attr_dict = {'title': title, 'size': size_val}
                for attr in item.findall('torznab:attr', _TORZNAB_NS):
                    key, val = attr.get('name'), attr.get('value')
                    if key:
                        attr_dict[key] = val
                files.append(attr_dict)
            except Exception:
                continue
        return files


class TorLockService(ConcurrentScraperBase):
    """Wrapper class for TorLock compatible with ScraperManager."""

    pack_capable = True

    def __init__(self):
        super().__init__('torlock')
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
