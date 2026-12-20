# Orac Server — Changelog

All notable changes are documented here.
The distrib repo is tagged with `vX.Y.Z` for each release so the
in-server update checker can compare against the running version.

## [1.6.15] - 2026-12-20

### Fixed
- **External Indexes in Lists Manager & Library Toggling (`lists_handler.py`)** — Updated `get_my_lists()` to reconcile `tmdb:index:` rows against `ext_indexes.db` first (attaching `item_type` for Movie/TV Show badges, using `ext_indexes.db` as the authoritative `add_to_library` status, and skipping orphaned rows), imported missing `LOGWARNING`, and updated `update_list_library_status()` to match external indexes by slug or case-insensitive ID (with media-type narrowing) and insert missing `tmdb:index:<slug>` rows into `lists_cache.db` when adding a newly created external index to the library from Kodi.

## [1.6.14] - 2026-12-20

### Added
- **Client Profile Main Menu Catalog (`client_profiles.py`)** — Added `Download Monitor`, `Changelog & Log Utils`, `Kodi Log Viewer`, `Kodi Log Viewer (Old)`, `Upload Kodi Log to Pastebin`, and `Changelog` to `BUILTIN_MENU_ITEMS`, and added `downloads` to `MENU_ICON_OPTIONS`.

### Fixed
- **Duplicate Episode Deduplication & Watched Sync (`db_utils.py`, `watched.py`, `http_server.py`)** — Prevented negative placeholder episodes from creating duplicate `(show_id, season, episode_number)` rows in `insert_episode_combined()` (migrating watched state and preserving `intro`/`outro` timestamps when replacing stale rows), added startup `dedupe_duplicate_episodes()` cleanup in `http_server.py`, and updated `watched.py:update_next_episode()` to prefer positive `tmdb_id` rows and update all matching rows if duplicates exist.

## [1.6.13] - 2026-12-19

### Fixed
- **Movie Recommendations Runtime Hydration & Startup Backfill (`recommendations_handler.py`, `tmdb_handler.py`, `http_server.py`)** — Added lightweight `get_movie_basic_details()` (`/movie/{id}`) lookup and concurrent runtime/metadata hydration (`asyncio.Semaphore(10)` + in-memory `runtime_cache`) in `VisualDiscoveryEngine` so recommended movies missing from `movies_static_cache.db` display runtimes, taglines, studios, countries, and IMDb IDs; self-heals `movies.runtime IS NULL` DB rows during hydration and via a startup `backfill_missing_movie_runtimes()` pass in `MovieMetadataBackfill` (leaving `runtime = 0` unreleased titles untouched).

## [1.6.12] - 2026-12-19

### Added
- **TMDb Discover 300-Item Pagination & Concurrent Fetching (`discover_handler.py`, `sync_trakt_with_db.py`)** — Increased external index batches from 100 to 300 items (15 TMDb pages), added `page`, `limit`, and `paginated` query parameters (preserving plain-list responses when `paginated` is omitted), fetched pages concurrently with `ThreadPoolExecutor(max_workers=5)` in strict order with deduplication, and extended `Add to Library` external index sync from 5 to 15 pages with early stopping.
- **TMDb Discover Noise Reduction (`discover_handler.py`, `sync_trakt_with_db.py`)** — Added `apply_discover_noise_filters()` supporting dynamic `release_filter` (`exclude_unreleased` and movie `digital_only` via `with_release_type=4|5|6`), stripping `vote_count.gte=0` for explicit no-minimum queries, and automatically applying a minimum vote floor (`50` movies, `25` TV shows) on rating-sorted (`vote_average.*`) queries without an explicit vote count.

### Fixed
- **Local Library Lists `UNIQUE constraint failed` (`local_library_watcher.py`, `download_manager.py`)** — Added `_dedupe_local_items()` to collapse duplicate `tmdb_id`/`trakt_id` rows (preferring positive Trakt IDs) with `INSERT OR IGNORE` in `LocalLibraryWatcher._sync_local_lists()`, and updated `DownloadManager._auto_index_local_file()` to write `-tmdb_id` for `trakt_id` instead of `None`.
- **Windows Launcher Python 3.9+ Discovery (`start_server.bat`)** — Replaced the first-match `where` lookup with version-aware probing of `py -3`, all `python3`, and all `python` entries on `PATH`, validating `venv` support, ignoring Microsoft Store stubs and older Python versions, and selecting the newest Python 3.9+ interpreter.

## [1.6.11] - 2026-12-16

### Fixed
- **Python 3.11 / Docker Compatibility for Local Folders (`local_folders_handler.py`)** — Removed a Python 3.12+ (PEP 701) backslash-in-f-string expression in `_detect_windows_drive()` that caused a `SyntaxError` on Python 3.11 (including the official `python:3.11-slim` Docker image), preventing `LocalLibraryWatcher`, `DownloadManager`, local-folder scraping, and `GET /api/local_folders/config` from loading and leaving the Services tab's **Local Folder Sources** pane blank.
- **Local Folders Endpoint & Web UI Resilience (`http_server.py`, `index.html`)** — Guarded per-slot `detect_slot_drive_type()` calls in `GET/POST /api/local_folders/config` with `try/except` fallbacks to `Unknown`, and updated `fetchLocalFoldersConfig()` in the Web UI to display an inline error notice with a **Retry** button instead of failing silently.
- **`HEAD /api/local_folders/stream` Support (`http_server.py`)** — Added `@app.head("/api/local_folders/stream")` so Kodi/player `HEAD` probes return `200 OK` instead of `405 Method Not Allowed`.

## [1.6.10] - 2026-12-15

### Added
- **Platter / Sleeping Drive Support & Drive Type Auto-Detection (`local_folders_handler.py`, `local_library_watcher.py`, `download_manager.py`, `scrape_handler.py`, `http_server.py`, `index.html`)** — Added per-folder **Platter / Sleeping Drive** toggles, configurable **Watcher Scan** schedules (`Every 15 min`, `Every 6 hours` default for platter folders, `Daily (24h)`, and `Manual only`), per-slot **Scan Now** / **Sync All Now** controls, metadata-only drive type auto-detection (`GET /api/local_folders/detect_drive` using Win32 `IOCTL_STORAGE_QUERY_PROPERTY`, Linux sysfs `rotational`, macOS `diskutil`, and network share detection), and a dedicated `GET /api/local_folders/prepare` endpoint that spins up sleeping drives and warms the first/last 64 KB before streaming.

### Fixed
- **Disk-Free DB-First Local Scraping & Offline-Drive Safety (`local_folders_handler.py`, `local_library_watcher.py`, `download_manager.py`, `http_server.py`)** — Matched `local_media_library` rows in SQLite before any filesystem `stat()` checks, skipped live `os.walk()` / `os.path.isfile()` on platter slots during scrapes and prefetch/Next Episodes lookups, moved `/api/local_folders/stream` file checks off the async event loop, added a `15s` local-scrape timeout guard, and protected `local_media_library` rows from deletion when a drive/mount is temporarily offline or skipped.
- **Help & Diagnostics Default Port (`index.html`)** — Updated the **Connecting Liberator** documentation port references from `8000` to `5555`.

## [1.6.9] - 2026-12-14

### Fixed
- **Movie Release Date Storage & Automatic Backfill (`tmdb_handler.py`, `trakt_list_sync.py`, `http_server.py`)** — Added `parse_release_date_int()` (`YYYY-MM-DD` → `YYYYMMDD` integer) and populated `"released"` in `get_movie_details_from_tmdb()`, fixed `update_movie_static_data_from_tmdb()` and `trakt_list_sync.add_movie()` so movie release dates are stored as valid `YYYYMMDD` integers instead of `0`, and added a background startup backfill (`backfill_missing_movie_release_dates()`) to repair existing movies in `movies_static_cache.db`.

## [1.6.8] - 2026-12-12

### Added
- **7 New Torrent Scrapers Ported from POV (`torrentgalaxy.py`, `torrentsdb.py`, `therarbg.py`, `rutor.py`, `knaben.py`, `torlock.py`, `torrentfunk.py`, `scraper_manager.py`)** — Added TorrentGalaxy, TorrentsDB (with in-flight/TTL URL coalescing across single, season-pack, and show-pack passes), TheRARBG, Rutor, Knaben, TorLock (Torznab XML), and TorrentFunk scrapers supporting movies, episodes, and season/show packs.

### Fixed
- **Show & Season Pack Filter Crash Guards (`resources/scrapers/source_utils.py`, `resources/scrapers/modules/source_utils.py`)** — Safely handled missing/empty `total_seasons` and `year` values in `filter_show_pack()` and `filter_season_pack()` and returned valid fallback tuples (`(False, 0)` / `(False, 0, 0)`) from exception handlers to prevent cascading `PIRATEBAY - Exception:` unpacking crashes.

### Removed
- **Retired `torrentdownload` Scraper (`torrentdownload.py`, `scraper_manager.py`)** — Removed the broken Cloudflare-blocked `torrentdownload` scraper and unregistered it from `ScraperManager` (auto-pruned from `scrapers.db` on startup).

## [1.6.7] - 2026-12-11

### Added
- **Liberator 2 Client Settings Profiles & Main Menu Builder (`client_profiles.py`, `http_server.py`, `index.html`)** — Added server-stored Liberator 2 client settings profiles in `config.db` with revision-based polling (`GET /api/client_profiles/{name}?since_rev=`), a 4-sub-tab Web UI Profile Editor (**Browsing & UI**, **Playback**, **Source Appearance**, **Main Menu**), optional per-profile Main Menu management (`manage_menus` + `menu_items`), and live `/api/client_profiles/menu_catalog` picker for Built-in sections, Lists, Internal/External Indexes, and Tags.

### Fixed
- **AIOStreams Scraper Missing `total_seasons` Guard (`aiostreams.py`)** — Safely read `total_seasons` via `.get()` to prevent `KeyError` crashes when scraping TV episodes without total season counts.

## [1.6.6] - 2026-12-08

### Added
- **Episodes Internal Index — Next Episodes List (`internal_indexing.py`, `http_server.py`)** — Added `orac|next_episodes` support in `with_lists` for episode internal indexes (supporting intersection with genres, tags, or show lists, preserving `has_local_download`, `last_watched_at`, and Next Episodes order, and forwarding `include_unaired` / `include_watchlists`).
- **Prefetch Keep Copy in Debrid Cloud Toggle (`nextep_prefetcher.py`, `index.html`)** — Added a **Keep copy in Debrid cloud** (`keep_in_cloud`) checkbox to **Downloads → Next Episodes Auto-Prefetch** (persisted in `config.db`) so auto-prefetched episodes can optionally be removed from Debrid cloud storage once local downloads finish.

### Fixed
- **Debrid Cloud Cleanup After Download (`cloud_handler.py`, `download_manager.py`)** — Added `pm_delete()` and the unified `delete_cloud_item()` dispatcher in `cloud_handler.py` (TorBox, Real-Debrid, AllDebrid, Offcloud, Premiumize) and updated `DownloadManager._try_remove_from_cloud()` to pass `config_db_path` and verify deletion status.
- **Hide & Skip Unauthorised Simkl Lists (`config_handler.py`, `simkl_list_sync.py`, `lists_handler.py`, `http_server.py`, `index.html`)** — Added `is_simkl_authorized()`, skipped Simkl sync and purged stale Simkl rows when Simkl is not authorised (and on revoke), filtered Simkl lists out of list endpoints at query time, and hid the Web UI Simkl filter chip when no Simkl lists are present.

## [1.6.5] - 2026-12-06

### Added
- **Orac Local TV Shows Filtering & Download Tagging (`shows_handler.py`, `http_server.py`)** — Added `local_only=true` filtering and `has_local_download` tagging on `GET /show` so clients browsing **Orac Local → Local TV Shows** display only seasons and episodes with downloaded files.

### Fixed
- **Deferred Watched Prefetch Deletion (`download_manager.py`, `nextep_prefetcher.py`)** — Marked auto-prefetched files locked in use on Windows (`[WinError 32]`) as `status='pending_delete'` with a 15-second background retry loop so watched episodes are reliably deleted once playback releases the file handle.
- **Undesirables Keyword Extraction & Easynews Filtering (`http_server.py`, `scrape_handler.py`)** — Hardened `PUT /mark_undesirable` keyword extraction and applied user undesirable keywords to Easynews scrape results in addition to torrent results.
- **Easynews Strict Title & Year Matching (`easynews_client.py`)** — Enforced normalized title and year validation on Easynews search results (plus a `{show} {year} SxxExx` fallback query) to eliminate unrelated titles sharing a common keyword.
- **Orac Local TV Shows Auto-Indexing (`download_manager.py`, `local_library_watcher.py`, `local_folders_handler.py`)** — Indexed downloaded TV episodes under `media_type='show'` (with startup migration of legacy `episode` rows) so downloaded episodes appear cleanly under **Orac Local → Local TV Shows**.

## [1.6.4] - 2026-12-05

### Added
- **Next Episodes Auto-Prefetch Worker & Web UI (`nextep_prefetcher.py`, `download_manager.py`, `http_server.py`, `index.html`)** — Added background prefetching of upcoming Next Episodes ordered by recency with configurable minimum quality (no max cap), total GB storage cap, watched auto-deletion (`>= 80%` watched or show dropped/watched, strictly preserving manual downloads), and Web UI controls/status in the Downloads tab.
- **Instant Zero-Scrape Lookup & Next Episodes Download Tagging (`episodes_handler.py`, `http_server.py`, `download_manager.py`)** — Added `GET /api/local/prefetch_lookup`, `GET/POST /api/prefetch/config`, `POST /api/prefetch/run`, `POST /api/prefetch/clear`, `has_local_download` tagging on `GET /next_episodes`, `local_media_library` fallback checks, and `hidden_from_queue` archiving so clicking **Clear Finished** hides completed auto-prefetches from the queue without causing re-downloads or losing cap/cleanup tracking.

## [1.6.3] - 2026-12-05

### Fixed
- **TorBox Stream & Download Resolution (`debrid_resolver.py`)** — Switched `POST /v1/api/torrents/createtorrent` in `resolve_torbox()` and `_resolve_torbox_detailed()` from JSON to form data (`data={'magnet': ...}`) via a shared `_torbox_createtorrent()` helper, fixing TorBox resolve `404` failures.

### Improved
- **TorBox Resolver Diagnostic Logging (`debrid_resolver.py`)** — Added `WARNING` logs with TorBox's HTTP status, `error`, and `detail` whenever `createtorrent`, file matching (`mylist`), or `requestdl` fails.

## [1.6.2] - 2026-12-03

### Added
- **TVMaze Metadata Fallback & Episode Enrichment (`tvmaze_client.py`, `stale_episode_refresh.py`, `shows_handler.py`, `db_init.py`, `config_handler.py`, `http_server.py`, `index.html`)** — Added a zero-auth TVMaze client (default ON, toggleable in Web UI Platforms panel, plus `GET /sync_tvmaze`) that backfills missing episode air dates, runtimes, titles, overviews, ratings, and stills without overwriting existing TMDb/Trakt data.
- **Include Watchlists in Next Episodes (`episodes_handler.py`, `http_server.py`)** — Added `include_watchlists` query parameter to `GET /next_episodes` to include the first unwatched regular episode (`season > 0`) for shows on all authorized providers' watchlists (Trakt, Simkl, MDBList, PunchPlay, TMDb), deduplicated and excluding dropped or completed shows.

### Fixed
- **Generic Lists Media-Type Resolution (`lists_handler.py`)** — Updated `get_generic_lists()` to include canonical Trakt/TMDb/Simkl/PunchPlay generic movie and TV lists even when local DB counts are `0` (`add_to_library = 0`), and included `list_id` in each entry.

## [1.6.1] - 2026-11-24

### Added
- **Meteor Scraper (`resources/scrapers/meteor.py`)** — Added the Meteor Stremio-protocol torrent scraper (`meteorfortheweebs.midnightignite.me`) supporting movies, single TV episodes, and season/show packs, registered in `ScraperManager` and prioritized for daily shows in `scrape_handler.py`.

### Removed
- **Defunct LimeTorrents Scraper** — Removed `limetorrents.py` and all references in `scraper_manager.py` and `resources/scrapers/__init__.py`.

### Improved
- **Automatic Retired-Scraper Pruning (`scraper_db.py`)** — `register_scrapers()` now automatically removes retired scraper entries (such as `limetorrents`) from existing `scrapers.db` databases on startup.

## [1.6.0] - 2026-11-23

### Added
- **Web UI Download Manager (`download_manager.py`, `http_server.py`, `index.html`)** — Select any Movie or TV Show from List Manager, Discover Studio, or the Details modal to scrape sources, add to your Debrid cloud, and download directly to a local Orac library folder.
- **Interactive Scrape & Source Picker Modal (`index.html`)** — Includes a TV Season/Episode picker, quality filter chips (`All` / `4K` / `1080p` / `720p`) and release text filter, action selector (`Add to Cloud & Download Locally` or `Add to Debrid Cloud Only`), Local Folder slot (1–5) + custom Directory Browser destination selector, and a *Keep copy in Debrid cloud* toggle.
- **Downloads Queue Tab & REST API (`/api/downloads/*`)** — Added a live-polling Downloads tab with active-count nav badge, progress bars, transfer speed & ETA, Pause/Resume (`Range` resumable `.part` downloads), Retry, Cancel, Remove, and Clear Finished controls, backed by SQLite persistence (`downloads` table in `config.db`).
- **Auto-Indexing on Completion (`download_manager.py`)** — Completed local downloads are immediately inspected and indexed into `local_media_library` so Liberator 2 sees them as Local Orac sources right away.
- **Expanded Debrid Cloud & Download Resolvers (`debrid_resolver.py`)** — Added `resolve_for_download()` and `check_cloud_transfer_status()` supporting both instant cached and uncached cloud transfers across Premiumize.me, TorBox, Real-Debrid, AllDebrid, Offcloud, EasyDebrid, and EasyNews; wired Real-Debrid, AllDebrid, Offcloud, and EasyDebrid into `resolve_stream()`.

## [1.5.10] - 2026-11-22

### Added
- **Unified Multi-Service Debrid / Cloud API (`cloud_handler.py`, `http_server.py`)** — Added `/api/debrid/services` and `/api/debrid/{service}/{cloud,downloads,unrestrict,delete,account_info}` endpoints covering Real-Debrid, Premiumize.me, TorBox, AllDebrid, Offcloud, EasyDebrid, and Easynews for Liberator 2's My Services view.
- **TMDb Person Proxy Endpoints (`http_server.py`)** — Added `GET /person/search` and `GET /person/{person_id}` using Orac's TMDb handler so clients require zero API keys.
- **Opt-In Local Media Scraping (`scrape_handler.py`)** — Added `use_local=true` query parameter on `/scrape` to scan Orac local folders concurrently and prepend local streamable results.

## [1.5.9] - 2026-11-16

### Added
- **Include Unaired Next Episodes Option** — Added `include_unaired` query parameter support to `/next_episodes` (`http_server.py` and `episodes_handler.py`). When enabled, `get_next_episodes` skips the `DATE(air_date) <= DATE('now')` filter while still excluding episodes with no air date (`NULL` or empty).

## [1.5.8] - 2026-11-14

### Fixed
- **Next Episodes `last_watched_at` Population** — Updated `get_next_episodes` in `episodes_handler.py` so `LastFullyWatched` carries over `MAX(watched_at)` into `NextEpisodeCandidates`, ensuring `last_watched_at` is populated for all next episodes (not only partially watched ones).
- **Unplayable Season Pack Filtering on Episode Scrapes** — Updated `rank_and_filter_cached_results` in `debrid_resolver.py` to drop unresolvable streams (such as ongoing season packs missing the target episode) during pre-resolution and advance to the next candidate until a playable stream is verified or none remain.

## [1.5.7] - 2026-11-13

### Fixed
- **LocalWatcher `'NoneType' object has no attribute 'get'` Crash** — Guarded against `None` returns from `inspect_media_file` in `local_library_watcher.py` (`_process_show_file` and `_process_movie_file`) and added `isinstance(..., dict)` checks on TMDb search results.
- **MKV Header Inspection & Filename Fallback** — Enhanced `parse_mkv_metadata` in `media_inspector.py` to resolve `SeekHead` pointers (`SeekID`/`SeekPosition`) and read up to 10MB when `Tracks` is located past initial headers. Added `parse_filename_media_info` so `inspect_media_file` always returns a valid metadata dictionary with filename-extracted resolution and codecs when container parsing fails or is incomplete.

### Improved
- **Local Media Directory Year Fallback** — Updated `parse_media_filename` to check parent and grandparent folder names for release years when missing from the filename.
- **Local Media Library Fast-Path** — Added a database fast-path query against `local_media_library` in `scan_local_media_folders` (`local_folders_handler.py`) to return indexed local matches instantly before falling back to directory traversal.

## [1.5.6] - 2026-11-05

### Added
- **Local Folders Source Management** — Added dedicated Local Folder Sources configuration panel in the Services tab supporting 5 configurable folder slots for Movies and TV Shows.
- **Interactive Directory Browser** — Added a responsive directory navigation modal supporting system drive enumeration (C:, D:, etc.), subdirectory drill-down, and direct manual entry of local or UNC network paths (e.g. \\server\share).
- **Media Scanning API** — Added /api/local_folders/scan endpoint allowing Liberator to query Orac Server for matching video files across configured server directories.
- **Direct Video Streaming Endpoint** — Added /api/local_folders/stream with native HTTP byte-range request support (HTTP 206 Partial Content) enabling seeking and audio track selection during playback in Kodi.

## [1.5.5] - 2026-10-30

### Added
- **Discover Studio Trakt Calendars Engine** — Added a dedicated Trakt Calendars discovery engine supporting 11 dynamic presets (My Shows, Premieres, New Shows, All Shows, Season Finales, My Movies, All Movies, DVD/Streaming Releases, Box Office, Anticipated, and Trending). Features configurable lookahead/lookback windows (up to 30 days) and automated bidirectional episode coordinate resolution.
- **Discover Studio Anime Hub Engine** — Integrated AniList-powered Anime discovery presets (Current Season Popular/Top, Next Season Upcoming, All Time Popular/Top Rated, Trending Anime, and Top Anime Movies) with interactive season/year selectors, genre filtering, minimum rating thresholds, and format filters.
- **External Index Sync for Discover Presets** — Enabled one-click syncing of Trakt calendar and Anime discover feeds into Liberator's external index database (`ext_indexes.db`), including automated cache warming, episode metadata caching, and Liberator `media_type` compatibility handling (`trakt_calendar` and `anime`).

### Improved
- **Periodic Update Optimization for Dropped Shows** — Enhanced background TV show maintenance in `sync_trakt_with_db.py`, `fanart_client.py`, and `introdb_client.py` to skip metadata refreshes, artwork sync, and skip-intro indexing for shows marked as dropped.

## [1.5.4] - 2026-10-26

### Added
- **Trakt OAuth 2.0 PKCE Flow** — Upgraded Trakt authentication to PKCE (Proof Key for Code Exchange) compliant OAuth 2.0, supporting secure public client authorization without requiring a client secret. Added seamless one-click browser authorization via popup window (window.open + postMessage) and retained device code flow as a secondary fallback.
- **Automated Client ID Migration & Database Invalidation** — Added automated startup migration in config_handler.py that transparently updates legacy Trakt client credentials to the new public client ID (EfwA4IGG5EG2CsbH-uKDWCKAkRZ2HNxtPpbC1ExQZGM), clears outdated client secrets, resets existing tokens, and flags the database for re-authorization.
- **Web Dashboard Re-Authorization Notification** — Added a prominent amber banner and status badges to the Services tab in the Web Dashboard prompting users when Trakt re-authorization is required following client credential migration.
- **Secret-less Token Refresh & Revocation** — Updated token refresh and revocation handlers to operate without client_secret when running under PKCE.

## [1.5.3] - 2026-10-25

### Fixed
- **Static Cache Garbage Collection Dual-Identifier Tracking** — Upgraded static database garbage collection (`cleanup_static_databases`) in `db_sync_manager.py` to index active movies and TV shows across `list_items`, watch history, and tags using both `tmdb_id` and `trakt_id`. Previously, shows with resolved Trakt IDs differing from list placeholder IDs (e.g. negative TMDb IDs) were incorrectly classified as orphaned and purged from `tvshows_static_cache.db`.
- **List Items Trakt ID Backfill & Preservation** — Enhanced `trakt_list_sync.py` to evaluate both `tmdb_id` and `trakt_id` when checking for existing media in static caches, and to backfill resolved `trakt_id`s directly into `list_items` upon insertion.
- **Web UI Fallback Metadata Lookup** — Added on-the-fly TMDb metadata fetching to `/api/web/list_items` in `http_server.py` as a fallback safeguard, ensuring items in lists never display as `"Unknown"` even if static database records are pending or temporarily unavailable.

## [1.5.2] - 2026-10-24

### Fixed
- **Simkl Custom Lists Sync & User ID Resolution** — Fixed an issue where personal Simkl custom lists failed to sync due to a missing numeric account ID. The user settings parser now correctly extracts `account.id` rather than looking only at `user.id`, ensuring requests to `GET /lists/user/{userId}` succeed with HTTP 200.
- **SQLite Dict Parameter Sanitization** — Resolved a `ProgrammingError: Error binding parameter: type 'dict' is not supported` during list synchronization by unwrapping nested dictionary descriptions (`{"short": ..., "full": ...}`) from Simkl's V2 API into clean strings before database insertion.

## [1.5.1] - 2026-10-23

### Added
- **Date-Based Episode Scraping & Query Generation** — Added support for daily and syndicated TV shows (e.g. Jeopardy, daily talk shows) identified by air date (`YYYY-MM-DD`, `YYYY.MM.DD`, `YY.MM.DD`) rather than standard Season/Episode numbers. Scrapers now generate date-targeted query variants and filter titles against broadcast dates and episode numbers (#9642).
- **AniList Service Management in Dashboard** — Added AniList authorisation and account status cards to the Orac Web Dashboard Services tab, with username validation via AniList GraphQL and one-click token revocation.
- **Scraper Priority Optimization** — Prioritised full-text and cloud torrent scrapers for daily and date-based syndicated series.

## [1.5.0] - 2026-10-23

### Added
- **Anime Dual-Indexing Bridge** - Extended Orac with a two-layer mapping architecture:
  - **Layer 1 (Global Identity Mapping)**: Ingests weekly dumps from Manami Project (anime-offline-database.jsonl) into anime_identities and anime_aliases cross-referencing AniList, MAL, AniDB, Kitsu, Simkl, TMDb, TVDB, and IMDb.
  - **Layer 2 (Episode Coordinate Routing)**: Ingests AniBridge mapping rules (mappings.min.json v3 and legacy v2 schemas) into anime_episode_mappings to translate between absolute episode numbers and Western season/episode coordinates.
- **AnimeCoordinateService** - High-performance evaluation engine providing bidirectional coordinate resolution (resolve_anime_to_western, resolve_western_to_anime) and multi-language search alias extraction (Romaji, English, Japanese, and synonyms).
- **Custom Overrides Engine** - Support for user-defined local overrides via anime_overrides.json or /anime/override API, with guaranteed priority over upstream datasets.
- **Bidirectional Scrobble Router** - Integrated scrobbler routing:
  - Marking anime watched updates AniList/MAL directly with absolute progress, resolves coordinates to TMDb/TVDB SxxExx, and scrobbles to Trakt, Simkl, MDBList, and PunchPlay.
  - Reconciling Western watched items marks corresponding absolute episodes complete on AniList.
- **AniList & MAL Endpoints** - Added /anime/list, /anime/info, /anime/resolve, /anime/aliases, /anime/status, and /anime/sync endpoints.
- **Auto-Recovery for Deprecated/Merged TMDb IDs** - Automatically detects TMDb 404 errors for anime show IDs, resolves canonical TMDb IDs via TVDB cross-reference, and self-heals the mapping database.

## [1.4.5] — 2026-10-19

### Added
- **Discover Studio TMDb Presets & Relative Dates** — Replaced Movie presets and added dynamic TV Show presets (`Popular`, `Now Playing`, `Upcoming`, `Top Rated`, `New Digital Releases`, `Box Office`, `Airing Today`, `On The Air`, `New Shows`, `Returning Series`) powered by rolling `T`/`T-N`/`T+N` relative date support in `date_utils.py` and `discover_handler.py`. Highlighted the active preset chip with automatic reset when running custom filter queries.
- **Live Multi-Genre Result Refinement** — Included `genre_ids` in `/discover` responses so loaded preset/discover items display per-genre item counts in brackets and can be refined in-place by clicking one or more genre chips (with `Match: Any | All` toggle).
- **Searchable Streaming Services Dropdown** — Replaced the Watch Providers chip wall with a compact searchable multi-select dropdown (with major streaming services pinned at the top) and removable selected provider pills.
- **Hover Card Lists Manager** — Replaced the `Scrape` action on hovered media cards and the Item Details modal with a **Lists Manager** menu (`+ Add to List` / `- Remove from List`) backed by `/lists?name=add_list_options`, `/lists?name=remove_list_options`, `/add_to_list`, and `/remove_from_list` with full `tmdb_id` matching support for newly discovered items.
- **Simkl PIN Auth Link** — Added an explicit clickable `https://simkl.com/pin` link in the Simkl authorisation modal.

## [1.4.4] — 2026-10-17

### Fixed
- **External Index & Library List Ordering** — Fixed list item ordering in `update_list_in_db` (`trakt_list_sync.py`) and `GET /api/web/list_items` (`http_server.py`) so items in the List Manager and Kodi preserve their exact TMDb/source order instead of sorting negative placeholder `trakt_id`s to the top via SQLite index scan.
- **External Index Language & Sort Parameter Consistency** — Added consistent default `language=en-US` in `fetch_external_movies_index` and `fetch_external_shows_index`, enabled `preserve_order` for external indexes in `list_handler.py`, and sanitized legacy `&sort_by=` prefixes when saving external indexes.

## [1.4.3] — 2026-10-17

### Fixed
- **Update Modal Display** — Fixed `.modal-overlay.visible` class toggle on `#orac-update-modal` so clicking the golden **Update available** banner or version badge opens the update modal.

## [1.4.2] — 2026-10-17

### Changed
- **Targeted Single-List Library Sync & Removal** — Switching a list's library status in the List Manager tab no longer runs a full 5-minute server resync. Adding a list to the library now fetches and syncs only that list's items into `list_items` and the static/dynamic media databases (`sync_single_list_items`), while removing a list from the library immediately deletes only that list's rows from `list_items` (`remove_single_list_items`), leaving static cleanup to scheduled garbage collection.

## [1.4.1] — 2026-10-17

### Added
- **Interactive List Library Status Toggle & Auto-Resync** — Made the **In Library** / **Not in Lib** status badge in the List Manager tab clickable. Clicking a list's library status button switches its `add_to_library` status, resets its sync watermark when enabled, refreshes both List Manager panes immediately, and triggers a forced background library resync.

## [1.4.0] — 2026-10-17

### Added
- **One-Click Dashboard Self-Updater** — Added an interactive **Orac Server Software Update** modal in the Command Centre web dashboard (accessible by clicking the version badge or the golden update notification pill). Downloads the latest release from GitHub, updates server files in place while preserving all local databases, caches, API keys, and authorised accounts, and automatically restarts the server and reloads the dashboard.
- **Launcher Auto-Restart Loop** — Updated `start_server.bat` and `start_server.sh` to automatically restart `run_server.py` when a dashboard self-update completes (exit code `42`).

### Fixed
- **Update Notification Detection** — Enhanced `update_checker.py` to check `resources/lib/version.py` and `CHANGELOG.md` directly on the `main` branch of `Orac-Server-Distrib` in addition to the GitHub Releases API, ensuring new versions are always detected even when deployed without a manual GitHub Release object.

## [1.3.9] — 2026-10-17

### Added
- **TorBox & EasyNews Dashboard Authorisation** — Added centralised TorBox (API Key) and EasyNews (Username & Password) credential validation, authorisation, and revocation directly in the Services tab of the Command Centre web dashboard.
- **Simkl Custom Lists Synchronization** — Added full sync, display, and mutation support (`add`/`remove`) for user-created Simkl custom lists.

### Fixed
- **Watched History Sync & Static TV Show Population** — Populated missing static TV show records during provider watch history sync, guarded against NULL episode `tmdb_id` values during reconciliation, and fixed Simkl watermark boundary handling.
- **PunchPlay History Sync Throttle** — Fixed missing `time` import in queue processor bulk status sync.

## [1.3.8] — 2026-09-25

### Added
- **PunchPlay Platform Integration** — Added full platform integration for PunchPlay (`https://punchplay.tv`). Supports OAuth 2.0 device code flow with user PIN and QR code display in the Command Centre web dashboard, token lifecycle management (auto-refresh and revocation), and service connectivity diagnostics.
- **PunchPlay Generic & User Lists** — Added public catalog discovery feeds ("PunchPlay Trending Movies", "PunchPlay Trending Shows", and "PunchPlay Trending Anime") with rank preservation and automated background synchronization. Ingests user-created lists from PunchPlay into the local library.
- **Bidirectional Watched History Synchronization** — Integrated PunchPlay into the multi-provider watched history sync engine alongside Trakt, Simkl, and MDBList. Cursor-paginates inbound watch history (`/api/platform/v1/me/history`), flags provider-specific synced timestamps in `watched_history`, and pushes bulk watch events (`/api/platform/v1/sync/history`) using idempotency keys.
- **Rate Limit Handling & Backoff** — Added parsing for PunchPlay rate limit headers (`X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`, `Retry-After`). Implemented proactive threshold pausing, automatic 429 backoff, and chunk pacing during bulk history sync.

## [1.3.7] — 2026-09-20

### Added
- **IntroDB Episode Segment Timestamps** — Added migration v3 to store IntroDB intro and outro segment start/end timestamps in `tvshows_static_cache.db`. Added background hourly sync for active TV shows and exposed native `intro` (`{start, end}`) and `outro` dictionaries in `/show`, `/shows`, and `/next_episodes` API responses for player skip support in Liberator.
- **TMDb External IDs Resolution** — Added `get_show_external_ids` to `TMDbAPI` to robustly resolve and backfill IMDb and TVDB IDs for TV shows lacking them, maximizing IntroDB segment match rates.
- **Simkl API Conventions & Headers** — Standardized all Simkl API requests with required headers (`User-Agent`, `Content-Type`, `simkl-api-key`, `Authorization`) and query parameters (`client_id`, `app-name`, `app-version`) per official Simkl conventions.
- **Two-Phase Simkl Continuous Delta Sync** — Implemented Simkl continuous delta sync using `/sync/activities` change-detection and `date_from` timestamp watermarks, downloading only changed delta items rather than full history. Optimized dropped and plan-to-watch sync using scoped `ids_only` endpoints.

### Changed
- **Provider Sync Frequency Throttled** — Reduced background provider sync (Trakt, Simkl, MDBList inbound history and dropped checks) in `UpdateQueueWorker` from every 5 minutes to once every hour (3600s), while preserving the 5-minute loop for immediate local outbound queue processing.

## [1.3.6] — 2026-09-19

### Added
- **Bidirectional Dropped Show Synchronization** — Added full bidirectional sync of dropped TV show status across Trakt, Simkl, and MDBList, with the local database (`shows` table in `tvshows_static_cache.db`) serving as the source of truth.
- **Provider Dropped Status Ingestion** — Added `fetch_trakt_dropped`, `fetch_simkl_dropped`, and `fetch_mdblist_dropped` with delta sync change-detection via provider activity endpoints.
- **Bulk & Immediate Dropped Sync** — Added `bulk_sync_dropped` to push locally dropped shows to all authorized providers, executed immediately upon marking a show as dropped via `/drop_tvshow` and periodically during the queue worker cycle.

### Fixed
- **Queue Worker Drop Query Column** — Fixed query in `drop_show` to reference `show_tmdb_id` instead of the non-existent `tmdb_id` column, and delegated drop processing to the multi-provider sync engine.

## [1.3.5] — 2026-09-18

### Added
- **Dedicated Services Tab** — consolidated Authorized Platforms, Debrid Resolvers, and Service Diagnostics into a unified, responsive Services management tab in the Command Centre web dashboard.
- **AIOStreams Integration** — added full AIOStreams credential management and live connectivity diagnostics directly to the Authorised Platforms pane.
- **Centralized Premiumize Authorization & Live Cloud Storage** — migrated Premiumize.me OAuth device authorization and revocation to the web dashboard, with custom client credentials and live un-cached cloud file operations.
- **Multi-Provider Watched Synchronization** — established the local database (`watched_history`) as the single source of truth for watched data with bidirectional synchronization across Trakt, Simkl, and MDBList. Uses provider activity endpoints (`/sync/last_activities` and `/sync/activities`) for efficient delta syncing.
- **Season & Series Pack Scraping for TV Episodes** — added concurrent season pack and show pack scraping support for TV episodes, expanding source results and debrid cached resolution.
- **On-Demand Watched Sync Endpoint** — added `GET /sync_watched` to trigger immediate background multi-provider watched synchronization.

### Fixed
- **Debrid Resolvers Table Alignment** — center-justified Priority and Latency columns under their respective headers.
- **Simkl Episode History Ingestion** — resolved issue where Simkl episode items were omitted from sync queries due to missing extended parameter and status field mismatch.
- **MDBList Watched History Parsing** — updated payload parser to match MDBList sync response schema for movies and episodes.

## [1.3.4] — 2026-08-25

### Added
- **Central Account Authorization in Web Dashboard** — added full OAuth and PIN-based authorization workflows directly within the web dashboard for Trakt, Simkl, TMDb, and MDBList.
- **Static Platform Management** — Trakt, Simkl, TMDb, and MDBList permanently display in the Authorised Platforms dashboard with live connection status, PIN codes, QR codes, and instant revoke support.

## [1.3.3] — 2026-08-07

### Fixed
- **Database Locked Errors Fix** — introduced central `db_connect()` helper with 30s timeout, busy handling, and WAL journal mode across all SQLite connection points.
- **WAL Mode at Startup** — automatically enables WAL journal mode on all databases during server init.
- **Stale Episode Refresh Trakt Lookup** — skipped Trakt lookups when `show_trakt_id` is negative (synthetic placeholder).

## [1.3.1] — 2026-07-04

### Added
- **Database Migration Runner** — introduced a generic, version-based sequential database migration framework to safely upgrade users' databases.
- **TV Show Specials Watched Recalculation** — added a v1 migration to automatically recalculate stored TV show watched status values to exclude Season 0 specials, ensuring "In Progress" lists immediately reflect the fix introduced in 1.3.0.

## [1.3.0] — 2026-07-04

### Fixed
- **TV Show Watched Status Calculation** — excluded Specials (Season 0) when computing a show's overall tri-state `watched_status` (Unwatched/In Progress/Watched). This resolves issues where fully watched shows were incorrectly categorized as "In Progress" due to unwatched special episodes.

## [1.2.9] — 2026-06-30

### Fixed
- **Python 3.11 Startup Crash** — fixed `SyntaxError: f-string expression part cannot include a backslash` in `formatting_utils.py` by extracting path string replacement outside of the f-string, resolving startup crashes when running in Docker or older Python environments.

## [1.2.8] — 2026-06-29

### Added
- **Movie Trailer Support** — implemented backend database, scraper, and payload support to retrieve, save, and return YouTube movie trailers from TMDb.
- **Improved Distribution Packaging** — updated the distribution packaging script to exclude local testing image assets.

## [1.2.7] — 2026-06-23

### Added
- **Fanart.tv API (v3.2) Integration** — implemented frontend configuration options inside the Accounts settings tab of the Liberator addon (`fanart_enabled`, `fanart_api_key`, `fanart_storage_mode`) to sync and redirect artwork queries.
- **Background Latest Sync Worker** — created a delta sync runner that queries Fanart.tv's `/latest` movies and TV show changes endpoints and refreshes static databases selectively.
- **Local Asset Streaming** — added dynamic asset streaming by mounting the downloaded local images directory (`/assets/images`) statically via FastAPI, rewriting media endpoints on the fly using the host LAN address.
- **Database Schema Upgrades** — added `fanart_poster_path`, `fanart_fanart_path`, `fanart_clearlogo_path`, and `fanart_last_updated` columns, and integrated TVDB ID tracking to TV Show tables.

## [1.2.6] — 2026-06-14

### Added
- **Higher-resolution images** — upgraded all TMDb image size parameters: posters `w500→w780`, fanart/landscape `w780→w1280`, thumbnails/episode stills `w300→w780`, clear logos `w300→w500`.
- **Image resolution migration script** — added `migrate_image_resolution.py` to upgrade all existing stored image URLs in the database without requiring a full resync.
- **AIOStreams diagnostic logging** — added detailed INFO-level logging across the full settings pipeline (Liberator send → Orac receive/store → scraper credential load → header source) with masked passwords.

### Fixed
- **FlixPatrol title resolution** — extract year from URL slug (e.g. `/title/the-babysitter-1995/`) and pass it to TMDb search, fixing wrong-version matches like The Babysitter (2017 vs 1995).
- **FlixPatrol ranking order** — preserve scraped rank order for FlixPatrol/web/mdblist lists instead of resorting by release date. Fixed an int/string type mismatch in the `id_to_index` lookup that was silently defeating the sort.

---

## [1.2.5] — 2026-06-07

### Added
- **Torz Scraper** — registered a new scraper module wrapping StremThru aggregator providers with parallel querying and hash deduplication.
- **Library List Items Detail Modal** — implemented a landscape-optimized glassmorphic grid overlay to show all items (movies and TV shows) inside any selected library list.
- **Details & Reviews View** — added a detail overlay panel displaying poster, rating, type, overview, and user reviews from TMDb (with translation formatting for Kodi BBCode tags).
- **Manual Scrape Action** — added a scrape button inside the list detail view cards to run scraper queries manually and inspect parsed results.

### Fixed
- **Thread pool worker starvation** — fixed thread allocation limits to guarantee dynamically registered scrapers receive a full thread pool.
- **TMDb TV show fallback matching** — resolved a mapping error where show IMDb IDs were matched with episode IMDb IDs when enriching show cache fallbacks.
- **Simkl watchlist sync crash** — fixed a KeyError when synchronizing lists lacking titles/years by enriching them from the TMDb API.

---

## [1.2.4] — 2026-06-04

### Fixed
- **TMDB list v3 updates** — added the `"media_type"` parameter inside the request JSON payload body for custom list additions and removals, resolving the 403 Forbidden client error when adding or removing TV shows.

---

## [1.2.3] — 2026-06-02

### Added
- **Dynamic Scraper Modes** — implemented backend support for standalone AIOStreams mode, hybrid mode, and standard Orac scraper mode based on client setting preferences.
- **Provider Partitioning Filtering** — added query parameter extraction and dynamic filtering for primary/background providers during scrape requests.

---

## [1.2.2] — 2026-06-02

### Fixed
- **TMDB changes daily safety limit** — expanded the TMDB changes daily sync safety limit from 10 to 50 pages, allowing retrieval of up to 5,000 show updates per cycle so that no edits are lost on busy days where changes exceed 1,000.
- **ID Deduplication** — optimized the TMDB TV changes sync engine to deduplicate incoming show IDs using a set, avoiding redundant thread spawning and database writes.

---

## [1.2.1] — 2026-06-02

### Added
- **External Lists Watched Status Enrichment** — implemented automatic local database lookup and status injection (watched ticks and resume percentage points) for movies and TV shows fetched from external lists (TMDB, Trakt, Simkl, MDblist) that are not imported into the library.

---

## [1.2.0] — 2026-06-01

### Added
- **`/api/status` endpoint** — returns central authorization status and access tokens (Trakt, Simkl, TMDb, MDbList) to seamlessly synchronize credentials across multiple active Liberator addon instances.

### Fixed
- **TMDB custom list pagination** — implemented a pagination loop to aggregate all items across multiple pages (bypassing the 20-item v3 details API limit) when syncing user-created lists.

---

## [1.1.0] — 2026-05-29

### Added
- **Versioning system** — `version.py` is now the single source of truth for the
  server version number (`1.1.0`).
- **Automatic update notifications** — the server checks GitHub Releases once at
  startup and then every 24 hours. When a newer release is available:
  - An amber banner appears in the web dashboard linking to the release notes.
  - A `[WARNING]` log line is written at startup and on each daily check.
- **`/api/version` endpoint** — returns current version, latest version, whether
  an update is available, the release URL, and when the check last ran.
- **Dynamic TMDB watch providers** — new `providers_handler.py` syncs and serves
  the TMDB watch-provider catalogue; exposed via the `/providers` endpoint.
- **Stale episode metadata refresh** — new `stale_episode_refresh.py` background
  worker refreshes episode metadata that has gone stale (24-hour cycle).
- **`docker-entrypoint.sh`** — improved Docker entry-point script.

### Changed
- **Trakt watched history sync now paginated** — `sync_engine.py` loops through
  pages of `/sync/watched/movies` and `/sync/watched/shows` using a 250-item page
  size, ready for Trakt's June 2026 hard limit.
- **`last_activities` change detection** — `sync_providers()` now calls
  `/sync/last_activities` before fetching watched history. If neither movies nor
  episodes have changed since the last sync the paginated fetches are skipped
  entirely, saving significant API quota on idle hourly cycles.
- **Watchlist, favorites, and collection syncs paginated** — `trakt_utils.py` and
  `sync_trakt_with_db.py` now loop through pages for `/users/me/watchlist`,
  `/users/me/favorites`, `/users/me/collection/movies`, and
  `/users/me/collection/shows`.
- **Custom list page size** — `_fetch_all_list_items` default reduced from 1000 to
  250 to comply with the new Trakt limit (the pagination loop was already correct).
- **MDBList sync** — major rewrite of `mdblist_list_sync.py` with reliability fixes.

### Fixed
- **AIOStreams scraper** — switched from HTTP basic auth to the required
  `x-aiostreams-user-data` header; handles `{"data": null}` responses gracefully
  instead of raising an exception.

---

## [1.0.0] — 2026-05-01

- Initial public release.
