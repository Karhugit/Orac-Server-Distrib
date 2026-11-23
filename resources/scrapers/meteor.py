# -*- coding: utf-8 -*-
import re
import threading
from json import loads as jsloads
from time import time

from resources.scrapers.modules import client
from resources.scrapers import source_utils
from resources.scrapers.thread_manager_opt import ConcurrentScraperBase
from resources.lib.log_utils import log, LOGERROR, LOGINFO, LOGWARNING, LOGDEBUG


class source(ConcurrentScraperBase):
	priority = 1
	pack_capable = True
	hasMovies = True
	hasEpisodes = True
	_INFO = re.compile(r'💾.*')
	_SIZE = re.compile(r'((?:\d+\,\d+\.\d+|\d+\.\d+|\d+\,\d+|\d+)\s*(?:GB|GiB|Gb|MB|MiB|Mb))')
	_SEEDERS = re.compile(r'👥\s*(\d+)')

	def __init__(self):
		super().__init__('meteor')
		self._results_lock = threading.Lock()
		self.language = ['en']
		self.base_link = "https://meteorfortheweebs.midnightignite.me"
		self.movieSearch_link = '/stream/movie/%s.json'
		self.tvSearch_link = '/stream/series/%s:%s:%s.json'
		self.min_seeders = 0
		self.timeout = 7
		self.reset_results()

	def reset_results(self):
		with self._results_lock:
			self.source_results = []
			self.item_totals = {'4K': 0, '1080p': 0, '720p': 0, 'SD': 0, 'CAM': 0}

	def _parse_stream_meta(self, file):
		raw_text = file.get('title') or file.get('description') or ''
		lines = raw_text.split('\n')
		if not lines:
			return None, '', 0
		info_lines = [x for x in lines if self._INFO.search(x)]
		file_info = info_lines[0] if info_lines else raw_text
		try:
			seeders = int(self._SEEDERS.search(file_info).group(1))
		except Exception:
			seeders = 0
		name = source_utils.clean_name(lines[0])
		return name, file_info, seeders

	def _make_item(self, file, name, name_info, file_info, seeders):
		info_hash = file.get('infoHash')
		if not info_hash:
			return None
		magnet_url = 'magnet:?xt=urn:btih:%s&dn=%s' % (info_hash, name)
		quality, info = source_utils.get_release_quality(name_info, magnet_url)
		try:
			size_match = self._SIZE.search(file_info)
			if size_match:
				dsize, isize = source_utils._size(size_match.group(0))
				info.insert(0, isize)
			else:
				dsize = 0
		except Exception:
			dsize = 0

		return {
			'provider': 'meteor',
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

	def _fetch_streams(self, url):
		try:
			results = client.request(url, timeout=self.timeout)
			if not results:
				return []
			parsed = jsloads(results)
			return parsed.get('streams', []) if isinstance(parsed, dict) else []
		except Exception as e:
			log(f"METEOR fetch error ({url}): {e}", LOGERROR)
			return []

	def sources(self, data, hostDict):
		self.reset_results()
		if not data:
			return self.source_results

		try:
			start_time = time()
			imdb = data.get('imdb')
			if not imdb:
				return self.source_results

			title = data.get('tvshowtitle') if 'tvshowtitle' in data else data.get('title')
			if not title:
				return self.source_results
			title = title.replace('&', 'and').replace('Special Victims Unit', 'SVU').replace('/', ' ').replace('$', 's')
			aliases = source_utils.aliases_to_array(data.get('aliases', []))
			episode_title = data.get('title') if 'tvshowtitle' in data else None
			year = data.get('year')

			if 'tvshowtitle' in data:
				season = data.get('season')
				episode = data.get('episode')
				hdlr = 'S%02dE%02d' % (int(season), int(episode))
				url = '%s%s' % (self.base_link, self.tvSearch_link % (imdb, season, episode))
			else:
				hdlr = year
				url = '%s%s' % (self.base_link, self.movieSearch_link % imdb)

			if 'timeout' in data:
				try:
					self.timeout = int(data['timeout'])
				except (ValueError, TypeError):
					pass

			files = self._fetch_streams(url)
			if not files:
				return self.source_results

			undesirables = source_utils.get_undesirables()
			check_foreign_audio = source_utils.check_foreign_audio()

			local_sources = []
			local_totals = {}
			seen = set()

			for file in files:
				try:
					info_hash = file.get('infoHash')
					if not info_hash or info_hash in seen:
						continue

					name, file_info, seeders = self._parse_stream_meta(file)
					if not name or self.min_seeders > seeders:
						continue

					if not source_utils.check_title(title, aliases, name, hdlr, year):
						continue
					name_info = source_utils.info_from_name(name, title, year, hdlr, episode_title)
					if source_utils.remove_lang(name_info, check_foreign_audio):
						continue
					if undesirables and source_utils.remove_undesirables(name_info, undesirables):
						continue

					item = self._make_item(file, name, name_info, file_info, seeders)
					if not item:
						continue

					seen.add(info_hash)
					local_sources.append(item)
					q = item['quality']
					local_totals[q] = local_totals.get(q, 0) + 1
				except Exception as e:
					log(f"METEOR error inside result loop: {e}", LOGDEBUG)
					continue

			self.add_sources_thread_safe(local_sources, local_totals)
			self.log_results_thread_safe(start_time)
			return self.source_results
		except Exception as e:
			log(f"METEOR error in sources: {e}", LOGERROR)
			return self.source_results

	def sources_packs(self, data, hostDict, search_series=False, total_seasons=None, bypass_filter=False):
		self.reset_results()
		if not data:
			return self.source_results

		try:
			start_time = time()
			imdb = data.get('imdb')
			tvshowtitle = data.get('tvshowtitle')
			if not imdb or not tvshowtitle:
				return self.source_results

			title = tvshowtitle.replace('&', 'and').replace('Special Victims Unit', 'SVU').replace('/', ' ').replace('$', 's')
			aliases = source_utils.aliases_to_array(data.get('aliases', []))
			year = data.get('year')
			season = data.get('season')
			episode = data.get('episode', 1)

			url = '%s%s' % (self.base_link, self.tvSearch_link % (imdb, season, episode))
			if 'timeout' in data:
				try:
					self.timeout = int(data['timeout'])
				except (ValueError, TypeError):
					pass

			files = self._fetch_streams(url)
			if not files:
				return self.source_results

			undesirables = source_utils.get_undesirables()
			check_foreign_audio = source_utils.check_foreign_audio()

			local_sources = []
			local_totals = {}
			seen = set()

			for file in files:
				try:
					info_hash = file.get('infoHash')
					if not info_hash or info_hash in seen:
						continue

					name, file_info, seeders = self._parse_stream_meta(file)
					if not name or self.min_seeders > seeders:
						continue

					episode_start, episode_end = 0, 0
					last_season = total_seasons
					if not search_series:
						if not bypass_filter:
							valid, episode_start, episode_end = source_utils.filter_season_pack(title, aliases, year, season, name)
							if not valid:
								continue
						package = 'season'
					else:
						if not bypass_filter:
							valid, last_season = source_utils.filter_show_pack(title, aliases, imdb, year, season, name, total_seasons)
							if not valid:
								continue
						package = 'show'

					name_info = source_utils.info_from_name(name, title, year, season=season, pack=package)
					if source_utils.remove_lang(name_info, check_foreign_audio):
						continue
					if undesirables and source_utils.remove_undesirables(name_info, undesirables):
						continue

					item = self._make_item(file, name, name_info, file_info, seeders)
					if not item:
						continue

					item['package'] = package
					if search_series:
						item.update({'last_season': last_season})
					elif episode_start:
						item.update({'episode_start': episode_start, 'episode_end': episode_end})

					seen.add(info_hash)
					local_sources.append(item)
					q = item['quality']
					local_totals[q] = local_totals.get(q, 0) + 1
				except Exception as e:
					log(f"METEOR error inside pack loop: {e}", LOGDEBUG)
					continue

			self.add_sources_thread_safe(local_sources, local_totals)
			self.log_results_thread_safe(start_time, suffix='(pack)')
			return self.source_results
		except Exception as e:
			log(f"METEOR pack error: {e}", LOGERROR)
			return self.source_results


class MeteorService(ConcurrentScraperBase):
	def __init__(self):
		super().__init__('meteor')
		self.scraper = source()

	def scrape_sources(self, data):
		return self.scraper.sources(data, hostDict={})

	def scrape_packs(self, data, search_series=False, total_seasons=None, bypass_filter=False):
		return self.scraper.sources_packs(data, hostDict={}, search_series=search_series, total_seasons=total_seasons, bypass_filter=bypass_filter)

	async def scrape_sources_async(self, data):
		return self.scrape_sources(data)

	async def scrape_packs_async(self, data, search_series=False, total_seasons=None, bypass_filter=False):
		return self.scrape_packs(data, search_series=search_series, total_seasons=total_seasons, bypass_filter=bypass_filter)
