# -*- coding: utf-8 -*-
"""Server-side storage and schema for read-only Liberator 2 Client Settings Profiles."""
import copy
import json
import time
from resources.lib.db_utils import db_connect
from resources.lib.log_utils import LOGERROR, LOGINFO, log

MENU_ICON_OPTIONS = [
    {"value": "lists", "label": "Lists"},
    {"value": "movies", "label": "Movies"},
    {"value": "tv", "label": "TV Shows"},
    {"value": "anime", "label": "Anime"},
    {"value": "trakt", "label": "Trakt"},
    {"value": "tmdb", "label": "TMDb"},
    {"value": "imdb", "label": "IMDb"},
    {"value": "folder", "label": "Folder"},
    {"value": "search", "label": "Search"},
    {"value": "settings", "label": "Settings"},
    {"value": "downloads", "label": "Downloads"},
    {"value": "trending", "label": "Trending / Recommendations"},
    {"value": "discover", "label": "Discover / External Index"},
    {"value": "box_office", "label": "Collections / Box Office"},
    {"value": "next_episodes", "label": "Next Episodes"},
    {"value": "genres", "label": "Genres"},
    {"value": "genre_family", "label": "People / Family"},
    {"value": "new", "label": "New / Plus"},
    {"value": "realdebrid", "label": "Real-Debrid"},
    {"value": "premiumize", "label": "Premiumize"},
    {"value": "torbox", "label": "TorBox"},
    {"value": "alldebrid", "label": "AllDebrid"},
    {"value": "offcloud", "label": "Offcloud"},
    {"value": "easydebrid", "label": "EasyDebrid"},
    {"value": "easynews", "label": "Easynews"},
]

_ALLOWED_MENU_ICONS = {opt["value"] for opt in MENU_ICON_OPTIONS}

DEFAULT_MAIN_MENU = [
    {"name": "My Library", "mode": "navigator.my_library", "icon": "lists", "is_folder": True},
    {"name": "Movies", "mode": "navigator.movies", "icon": "movies", "is_folder": True},
    {"name": "TV Shows", "mode": "navigator.tvshows", "icon": "tv", "is_folder": True},
    {"name": "Anime", "mode": "navigator.anime", "icon": "anime", "is_folder": True},
    {"name": "Lists Manager", "mode": "lists.manager_categories", "icon": "trakt", "is_folder": True},
    {"name": "Shortcut Folders", "mode": "shortcuts.folders", "icon": "folder", "is_folder": True},
    {"name": "Search", "mode": "navigator.search", "icon": "search", "is_folder": True},
    {"name": "My Services", "mode": "navigator.premium", "icon": "folder", "is_folder": True},
    {"name": "Tools & Settings", "mode": "navigator.tools", "icon": "settings", "is_folder": True},
]

BUILTIN_MENU_ITEMS = [
    {"name": "My Library", "category": "Main Sections", "mode": "navigator.my_library", "icon": "lists", "is_folder": True},
    {"name": "Movies", "category": "Main Sections", "mode": "navigator.movies", "icon": "movies", "is_folder": True},
    {"name": "TV Shows", "category": "Main Sections", "mode": "navigator.tvshows", "icon": "tv", "is_folder": True},
    {"name": "Anime", "category": "Main Sections", "mode": "navigator.anime", "icon": "anime", "is_folder": True},
    {"name": "Lists Manager", "category": "Main Sections", "mode": "lists.manager_categories", "icon": "trakt", "is_folder": True},
    {"name": "Shortcut Folders", "category": "Main Sections", "mode": "shortcuts.folders", "icon": "folder", "is_folder": True},
    {"name": "Search", "category": "Main Sections", "mode": "navigator.search", "icon": "search", "is_folder": True},
    {"name": "My Services", "category": "Main Sections", "mode": "navigator.premium", "icon": "folder", "is_folder": True},
    {"name": "Tools & Settings", "category": "Main Sections", "mode": "navigator.tools", "icon": "settings", "is_folder": True},

    {"name": "My Movie Lists", "category": "Movies", "mode": "lists.get_lists", "icon": "trakt", "is_folder": True, "params": {"list_type": "my_lists", "item_type": "movie", "category_name": "My Movie Lists"}},
    {"name": "Generic Movie Lists", "category": "Movies", "mode": "lists.get_lists", "icon": "trakt", "is_folder": True, "params": {"list_type": "generic_lists", "item_type": "movie", "category_name": "Generic Movie Lists"}},
    {"name": "Movie Recommendations", "category": "Movies", "mode": "recommendations.movies", "icon": "trending", "is_folder": True, "params": {"category_name": "Movie Recommendations"}},
    {"name": "Movie Indexes", "category": "Movies", "mode": "indexer.internal", "icon": "lists", "is_folder": True, "params": {"item_type": "movie"}},
    {"name": "Movie Discover / External Indexes", "category": "Movies", "mode": "indexer.external", "icon": "discover", "is_folder": True, "params": {"media_type": "movie"}},
    {"name": "Collections", "category": "Movies", "mode": "movies.collections", "icon": "box_office", "is_folder": True},

    {"name": "My TV Lists", "category": "TV Shows", "mode": "lists.get_lists", "icon": "trakt", "is_folder": True, "params": {"list_type": "my_lists", "item_type": "tvshow", "category_name": "My TV Lists"}},
    {"name": "Generic TV Lists", "category": "TV Shows", "mode": "lists.get_lists", "icon": "trakt", "is_folder": True, "params": {"list_type": "generic_lists", "item_type": "tvshow", "category_name": "Generic TV Lists"}},
    {"name": "Next Episodes", "category": "TV Shows", "mode": "tv.next_episodes", "icon": "next_episodes", "is_folder": True, "params": {"category_name": "Next Episodes"}},
    {"name": "TV Show Indexes", "category": "TV Shows", "mode": "indexer.internal", "icon": "lists", "is_folder": True, "params": {"item_type": "tvshow"}},
    {"name": "Episode Indexes", "category": "TV Shows", "mode": "indexer.internal", "icon": "lists", "is_folder": True, "params": {"item_type": "episode"}},
    {"name": "TV Discover / External Indexes", "category": "TV Shows", "mode": "indexer.external", "icon": "discover", "is_folder": True, "params": {"media_type": "tvshow"}},

    {"name": "Trending Anime", "category": "Anime", "mode": "anime.list", "icon": "anime", "is_folder": True, "params": {"list_type": "trending", "name": "Trending Anime"}},
    {"name": "Popular Anime", "category": "Anime", "mode": "anime.list", "icon": "anime", "is_folder": True, "params": {"list_type": "popular", "name": "Popular Anime"}},
    {"name": "Currently Airing Anime", "category": "Anime", "mode": "anime.list", "icon": "anime", "is_folder": True, "params": {"list_type": "airing", "name": "Currently Airing"}},
    {"name": "Seasonal Anime", "category": "Anime", "mode": "anime.seasonal", "icon": "anime", "is_folder": True, "params": {"name": "Seasonal Anime"}},
    {"name": "Top Rated Anime", "category": "Anime", "mode": "anime.list", "icon": "anime", "is_folder": True, "params": {"list_type": "top_rated", "name": "Top Rated Anime"}},
    {"name": "Upcoming Anime", "category": "Anime", "mode": "anime.list", "icon": "anime", "is_folder": True, "params": {"list_type": "upcoming", "name": "Upcoming Anime"}},
    {"name": "Anime Movies", "category": "Anime", "mode": "anime.list", "icon": "movies", "is_folder": True, "params": {"list_type": "movies", "name": "Anime Movies"}},
    {"name": "My AniList", "category": "Anime", "mode": "anime.my_lists", "icon": "trakt", "is_folder": True, "params": {"name": "My AniList"}},
    {"name": "Search Anime", "category": "Anime", "mode": "anime.search", "icon": "search", "is_folder": False, "params": {"name": "Search Anime"}},

    {"name": "Search Movies", "category": "Search & Tools", "mode": "search.query", "icon": "search", "is_folder": False, "params": {"media_type": "movie"}},
    {"name": "Search TV Shows", "category": "Search & Tools", "mode": "search.query", "icon": "search", "is_folder": False, "params": {"media_type": "tvshow"}},
    {"name": "Search People", "category": "Search & Tools", "mode": "search.query", "icon": "genre_family", "is_folder": False, "params": {"media_type": "people"}},
    {"name": "Tag Manager", "category": "Search & Tools", "mode": "tags.menu", "icon": "settings", "is_folder": True},
    {"name": "Force Orac Resync", "category": "Search & Tools", "mode": "lists.force_sync", "icon": "settings", "is_folder": False},
    {"name": "Addon Settings", "category": "Search & Tools", "mode": "navigator.open_settings", "icon": "settings", "is_folder": False},
    {"name": "Download Monitor", "category": "Search & Tools", "mode": "downloads.monitor", "icon": "downloads", "is_folder": False},
    {"name": "Changelog & Log Utils", "category": "Search & Tools", "mode": "navigator.changelog_utils", "icon": "lists", "is_folder": True},
    {"name": "Kodi Log Viewer", "category": "Search & Tools", "mode": "log_utils.view_log", "icon": "lists", "is_folder": False, "params": {"old": "false"}},
    {"name": "Kodi Log Viewer (Old)", "category": "Search & Tools", "mode": "log_utils.view_log", "icon": "lists", "is_folder": False, "params": {"old": "true"}},
    {"name": "Upload Kodi Log to Pastebin", "category": "Search & Tools", "mode": "log_utils.upload_log", "icon": "lists", "is_folder": False},
    {"name": "Changelog", "category": "Search & Tools", "mode": "navigator.changelog", "icon": "lists", "is_folder": False},
]

COLOR_PALETTE = [
    {"value": "FF4ADE80", "label": "Bright Green", "hex": "#4ADE80"},
    {"value": "FF22C55E", "label": "Forest Green", "hex": "#22C55E"},
    {"value": "FF2DD4BF", "label": "Mint Teal", "hex": "#2DD4BF"},
    {"value": "FF22D3EE", "label": "Bright Cyan", "hex": "#22D3EE"},
    {"value": "FF38BDF8", "label": "Sky Blue", "hex": "#38BDF8"},
    {"value": "FF60A5FA", "label": "Cobalt Blue", "hex": "#60A5FA"},
    {"value": "FF818CF8", "label": "Indigo", "hex": "#818CF8"},
    {"value": "FFA855F7", "label": "Electric Purple", "hex": "#A855F7"},
    {"value": "FFD946EF", "label": "Magenta", "hex": "#D946EF"},
    {"value": "FFF472B6", "label": "Rose Pink", "hex": "#F472B6"},
    {"value": "FFF87171", "label": "Crimson Red", "hex": "#F87171"},
    {"value": "FFFF6B35", "label": "Tangerine", "hex": "#FF6B35"},
    {"value": "FFFB923C", "label": "Warm Amber", "hex": "#FB923C"},
    {"value": "FFFACC15", "label": "Golden Yellow", "hex": "#FACC15"},
    {"value": "FFA3E635", "label": "Lime", "hex": "#A3E635"},
    {"value": "FFCBD5E1", "label": "Silver White", "hex": "#CBD5E1"},
]

_EPISODE_FORMAT_OPTIONS = [
    {"value": 0, "label": "Show: 01x01 - Episode"},
    {"value": 1, "label": "01x01 - Episode"},
    {"value": 2, "label": "Episode"},
    {"value": 3, "label": "Show: S01E01 - Episode"},
    {"value": 4, "label": "S01E01 - Episode"},
    {"value": 5, "label": "Show: Episode S01E01"},
]

LIBERATOR2_SETTINGS_SCHEMA = [
    {
        "id": "browsing",
        "label": "Browsing & UI",
        "groups": [
            {
                "id": "lists",
                "label": "Lists & Pagination",
                "settings": [
                    {"id": "paginate.lists", "label": "Paginate Lists", "type": "bool", "default": True},
                    {"id": "paginate.limit_addon", "label": "Items Per Page (Addon)", "type": "int", "default": 20, "min": 10, "max": 100, "step": 5},
                    {"id": "paginate.limit_widgets", "label": "Items Per Page (Widgets)", "type": "int", "default": 20, "min": 5, "max": 50, "step": 5},
                    {"id": "widget_hide_watched", "label": "Hide Watched Items in Widgets", "type": "bool", "default": False},
                    {"id": "widget_hide_next_page", "label": "Hide Next Page in Widgets", "type": "bool", "default": False},
                ],
            },
            {
                "id": "tvshows",
                "label": "TV Shows & Episodes",
                "settings": [
                    {"id": "show_specials", "label": "Show Specials (Season 0)", "type": "bool", "default": False},
                    {
                        "id": "default_all_episodes",
                        "label": "Default All Episodes View",
                        "type": "select",
                        "value_type": "int",
                        "default": 0,
                        "options": [
                            {"value": 0, "label": "Never"},
                            {"value": 1, "label": "If Only One Season"},
                            {"value": 2, "label": "Always"},
                        ],
                    },
                    {"id": "nextep.include_unaired", "label": "Include Unaired in Next Episodes", "type": "bool", "default": False},
                    {"id": "nextep.include_watchlists", "label": "Include watchlist(s)", "type": "bool", "default": False},
                    {
                        "id": "nextep.sort_key",
                        "label": "Next Episodes Sort By",
                        "type": "select",
                        "value_type": "str",
                        "default": "last_played",
                        "options": [
                            {"value": "last_played", "label": "Last Played"},
                            {"value": "first_aired", "label": "First Aired"},
                            {"value": "name", "label": "Name"},
                        ],
                    },
                    {"id": "nextep.sort_descending", "label": "Next Episodes Sort Descending", "type": "bool", "default": True},
                    {
                        "id": "episode_display",
                        "label": "Episode Title Format (Season Lists)",
                        "type": "select",
                        "value_type": "int",
                        "default": 1,
                        "options": _EPISODE_FORMAT_OPTIONS,
                    },
                    {
                        "id": "single_ep_display",
                        "label": "Single Episode Title Format (Next Episodes)",
                        "type": "select",
                        "value_type": "int",
                        "default": 0,
                        "options": _EPISODE_FORMAT_OPTIONS,
                    },
                    {
                        "id": "single_ep_display_widget",
                        "label": "Single Episode Title Format (Widgets)",
                        "type": "select",
                        "value_type": "int",
                        "default": 1,
                        "options": _EPISODE_FORMAT_OPTIONS,
                    },
                ],
            },
            {
                "id": "open_action",
                "label": "Item Open Action & View Modes",
                "settings": [
                    {
                        "id": "media_open_action.movie",
                        "label": "Movies Open Action",
                        "type": "select",
                        "value_type": "int",
                        "default": 0,
                        "options": [
                            {"value": 0, "label": "Play"},
                            {"value": 1, "label": "Open Extras"},
                        ],
                    },
                    {
                        "id": "media_open_action.tvshow",
                        "label": "TV Shows Open Action",
                        "type": "select",
                        "value_type": "int",
                        "default": 0,
                        "options": [
                            {"value": 0, "label": "Browse Seasons"},
                            {"value": 1, "label": "Open Extras"},
                        ],
                    },
                    {"id": "use_viewtypes", "label": "Use Saved View Modes", "type": "bool", "default": False},
                ],
            },
        ],
    },
    {
        "id": "playback",
        "label": "Playback",
        "groups": [
            {
                "id": "general",
                "label": "General",
                "settings": [
                    {"id": "autoplay_movies", "label": "Autoplay Movies", "type": "bool", "default": False},
                    {"id": "autoplay_episodes", "label": "Autoplay Episodes", "type": "bool", "default": False},
                    {"id": "orac.strict_dedupe", "label": "Strict Source Deduplication", "type": "bool", "default": False},
                    {"id": "orac.use_local_files", "label": "Use Local Orac Files", "type": "bool", "default": True},
                    {"id": "orac.allow_dv_only", "label": "Support Dolby Vision Only Sources", "type": "bool", "default": True},
                    {"id": "orac.skip_intro", "label": "Auto-Skip Intros", "type": "bool", "default": False},
                    {"id": "nextep.auto_prompt", "label": "Show Next Episode Prompt", "type": "bool", "default": True},
                    {"id": "nextep.prompt_seconds", "label": "Next Episode Prompt Seconds Before End", "type": "int", "default": 30, "min": 10, "max": 120, "step": 5},
                ],
            },
        ],
    },
    {
        "id": "appearance",
        "label": "Source Appearance",
        "groups": [
            {
                "id": "highlight",
                "label": "Highlight Mode",
                "settings": [
                    {
                        "id": "sources.highlight_mode",
                        "label": "Highlight Sources By",
                        "type": "select",
                        "value_type": "str",
                        "default": "provider",
                        "options": [
                            {"value": "provider", "label": "Provider"},
                            {"value": "quality", "label": "Quality"},
                        ],
                    },
                ],
            },
            {
                "id": "provider_colors",
                "label": "Provider Colors",
                "settings": [
                    {"id": "color.provider.realdebrid", "label": "Real-Debrid", "type": "color", "default": "FF4ADE80"},
                    {"id": "color.provider.premiumize", "label": "Premiumize", "type": "color", "default": "FFFF6B35"},
                    {"id": "color.provider.torbox", "label": "TorBox", "type": "color", "default": "FFA855F7"},
                    {"id": "color.provider.alldebrid", "label": "AllDebrid", "type": "color", "default": "FFFACC15"},
                    {"id": "color.provider.offcloud", "label": "Offcloud", "type": "color", "default": "FF38BDF8"},
                    {"id": "color.provider.easydebrid", "label": "EasyDebrid", "type": "color", "default": "FFF472B6"},
                    {"id": "color.provider.easynews", "label": "Easynews", "type": "color", "default": "FF22D3EE"},
                    {"id": "color.provider.local", "label": "Orac Local", "type": "color", "default": "FF2DD4BF"},
                ],
            },
            {
                "id": "quality_colors",
                "label": "Quality Colors",
                "settings": [
                    {"id": "color.quality.4k", "label": "4K", "type": "color", "default": "FFD946EF"},
                    {"id": "color.quality.1080p", "label": "1080p", "type": "color", "default": "FF38BDF8"},
                    {"id": "color.quality.720p", "label": "720p", "type": "color", "default": "FF4ADE80"},
                    {"id": "color.quality.sd", "label": "SD", "type": "color", "default": "FFFB923C"},
                ],
            },
        ],
    },
]

_SETTING_SPECS = {}
for _cat in LIBERATOR2_SETTINGS_SCHEMA:
    for _grp in _cat["groups"]:
        for _spec in _grp["settings"]:
            _SETTING_SPECS[_spec["id"]] = _spec

_COLOR_VALUES = {c["value"] for c in COLOR_PALETTE}


def default_main_menu():
    """Returns a fresh copy of Liberator 2's default root menu."""
    return copy.deepcopy(DEFAULT_MAIN_MENU)


def sanitize_menu_items(raw_items):
    """Validates and normalizes a profile's Main Menu items, falling back to defaults if empty."""
    if not isinstance(raw_items, list):
        return default_main_menu()

    cleaned = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        name = " ".join(str(raw.get("name") or "").split()).strip()[:80]
        mode = str(raw.get("mode") or "").strip()[:80]
        if not name or not mode:
            continue

        raw_icon = str(raw.get("icon") or "folder").strip()
        if raw_icon.startswith(("http://", "https://")) or raw_icon in _ALLOWED_MENU_ICONS:
            icon = raw_icon
        else:
            icon = "folder"

        is_folder = _coerce_bool(raw.get("is_folder", True), True)
        entry = {
            "name": name,
            "mode": mode,
            "icon": icon,
            "is_folder": is_folder,
        }

        raw_params = raw.get("params")
        if isinstance(raw_params, dict):
            clean_params = {}
            for k, v in raw_params.items():
                ks = str(k or "").strip()
                if not ks or v is None:
                    continue
                if isinstance(v, bool):
                    vs = "true" if v else "false"
                else:
                    vs = str(v)
                clean_params[ks] = vs
            if clean_params:
                entry["params"] = clean_params

        cleaned.append(entry)

    return cleaned if cleaned else default_main_menu()


def get_settings_schema():
    """Returns the schema, color palette, and menu metadata used to render and validate client profiles."""
    return {
        "categories": LIBERATOR2_SETTINGS_SCHEMA,
        "colors": COLOR_PALETTE,
        "menu_icons": MENU_ICON_OPTIONS,
        "default_menu": default_main_menu(),
    }


def default_profile_settings():
    """Returns a fresh dict containing the default value for every managed setting."""
    return {sid: spec["default"] for sid, spec in _SETTING_SPECS.items()}


def _coerce_bool(raw, default):
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    if isinstance(raw, (int, float)):
        return bool(raw)
    s = str(raw).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return default


def sanitize_settings(raw_settings):
    """Validates/coerces incoming settings against LIBERATOR2_SETTINGS_SCHEMA and fills defaults."""
    clean = default_profile_settings()
    if not isinstance(raw_settings, dict):
        return clean

    for sid, spec in _SETTING_SPECS.items():
        if sid not in raw_settings:
            continue
        raw_val = raw_settings[sid]
        stype = spec["type"]
        default_val = spec["default"]

        if stype == "bool":
            clean[sid] = _coerce_bool(raw_val, default_val)
        elif stype == "int":
            try:
                num = int(float(raw_val))
            except (TypeError, ValueError):
                num = default_val
            min_v = spec.get("min")
            max_v = spec.get("max")
            if min_v is not None:
                num = max(min_v, num)
            if max_v is not None:
                num = min(max_v, num)
            clean[sid] = num
        elif stype == "select":
            allowed = {opt["value"] for opt in spec.get("options", [])}
            val_type = spec.get("value_type", "str")
            if val_type == "int":
                try:
                    parsed = int(float(raw_val))
                except (TypeError, ValueError):
                    parsed = default_val
                clean[sid] = parsed if parsed in allowed else default_val
            else:
                parsed = str(raw_val).strip()
                clean[sid] = parsed if parsed in allowed else default_val
        elif stype == "color":
            parsed = str(raw_val or "").strip().upper()
            clean[sid] = parsed if parsed in _COLOR_VALUES else default_val

    return clean


def _normalize_profile_name(name):
    cleaned = " ".join(str(name or "").split()).strip()
    if not cleaned:
        raise ValueError("Profile name cannot be empty.")
    if len(cleaned) > 64:
        raise ValueError("Profile name must be 64 characters or fewer.")
    return cleaned


def init_client_profiles_db(config_db_path):
    """Ensures the client_profiles table exists, migrates new columns, and seeds Default if empty."""
    with db_connect(config_db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS client_profiles (
                name TEXT PRIMARY KEY,
                description TEXT DEFAULT '',
                settings_json TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                manage_menus INTEGER NOT NULL DEFAULT 0,
                menu_items_json TEXT
            )
            """
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(client_profiles)").fetchall()}
        if "manage_menus" not in cols:
            conn.execute("ALTER TABLE client_profiles ADD COLUMN manage_menus INTEGER NOT NULL DEFAULT 0")
        if "menu_items_json" not in cols:
            conn.execute("ALTER TABLE client_profiles ADD COLUMN menu_items_json TEXT")

        row = conn.execute("SELECT COUNT(*) FROM client_profiles").fetchone()
        if not row or row[0] == 0:
            now = time.time()
            conn.execute(
                """
                INSERT INTO client_profiles (
                    name, description, settings_json, revision, created_at, updated_at, manage_menus, menu_items_json
                )
                VALUES (?, ?, ?, 1, ?, ?, 0, ?)
                """,
                (
                    "Default",
                    "Default Liberator 2 settings profile",
                    json.dumps(default_profile_settings()),
                    now,
                    now,
                    json.dumps(default_main_menu()),
                ),
            )
        conn.commit()


def _parse_menu_items_json(raw_json):
    if not raw_json:
        return default_main_menu()
    try:
        parsed = json.loads(raw_json)
    except (ValueError, TypeError):
        return default_main_menu()
    return sanitize_menu_items(parsed)


def _row_to_profile(row, include_settings=True):
    manage_menus = bool(row[6]) if len(row) > 6 and row[6] is not None else False
    raw_menu_json = row[7] if len(row) > 7 else None
    menu_items = _parse_menu_items_json(raw_menu_json)
    profile = {
        "name": row[0],
        "description": row[1] or "",
        "revision": int(row[3] or 1),
        "created_at": row[4],
        "updated_at": row[5],
        "manage_menus": manage_menus,
        "menu_count": len(menu_items),
    }
    if include_settings:
        try:
            raw_settings = json.loads(row[2]) if row[2] else {}
        except (ValueError, TypeError):
            raw_settings = {}
        profile["settings"] = sanitize_settings(raw_settings)
        profile["menu_items"] = menu_items
    return profile


def list_profiles(config_db_path):
    """Returns metadata for all stored Liberator 2 client profiles."""
    init_client_profiles_db(config_db_path)
    with db_connect(config_db_path) as conn:
        rows = conn.execute(
            """
            SELECT name, description, settings_json, revision, created_at, updated_at, manage_menus, menu_items_json
            FROM client_profiles
            ORDER BY LOWER(name) ASC
            """
        ).fetchall()
    return [_row_to_profile(r, include_settings=False) for r in rows]


def get_profile(config_db_path, name):
    """Fetches a single client profile by name (case-insensitive exact match)."""
    init_client_profiles_db(config_db_path)
    target = str(name or "").strip()
    if not target:
        return None
    with db_connect(config_db_path) as conn:
        row = conn.execute(
            """
            SELECT name, description, settings_json, revision, created_at, updated_at, manage_menus, menu_items_json
            FROM client_profiles
            WHERE LOWER(name) = LOWER(?)
            LIMIT 1
            """,
            (target,),
        ).fetchone()
    if not row:
        return None
    return _row_to_profile(row, include_settings=True)


def save_profile(
    config_db_path,
    name,
    settings=None,
    description=None,
    rename_from=None,
    manage_menus=None,
    menu_items=None,
):
    """Creates or updates a client profile and increments revision on update."""
    init_client_profiles_db(config_db_path)
    clean_name = _normalize_profile_name(name)
    now = time.time()

    with db_connect(config_db_path) as conn:
        lookup_target = _normalize_profile_name(rename_from) if rename_from else clean_name
        existing_row = conn.execute(
            """
            SELECT name, description, settings_json, revision, created_at, updated_at, manage_menus, menu_items_json
            FROM client_profiles
            WHERE LOWER(name) = LOWER(?)
            LIMIT 1
            """,
            (lookup_target,),
        ).fetchone()

        if rename_from and not existing_row:
            raise KeyError(f"Profile '{rename_from}' not found.")

        if rename_from and existing_row and clean_name.lower() != existing_row[0].lower():
            collision = conn.execute(
                "SELECT 1 FROM client_profiles WHERE LOWER(name) = LOWER(?) LIMIT 1",
                (clean_name,),
            ).fetchone()
            if collision:
                raise FileExistsError(f"Profile '{clean_name}' already exists.")

        if existing_row:
            prev = _row_to_profile(existing_row, include_settings=True)
            merged_settings = sanitize_settings(settings if settings is not None else prev["settings"])
            next_desc = prev["description"] if description is None else str(description).strip()
            next_manage_menus = prev["manage_menus"] if manage_menus is None else _coerce_bool(manage_menus, prev["manage_menus"])
            next_menu_items = prev["menu_items"] if menu_items is None else sanitize_menu_items(menu_items)
            next_rev = int(prev["revision"]) + 1
            created_at = prev["created_at"]
            old_pk = prev["name"]
            conn.execute(
                """
                UPDATE client_profiles
                SET name = ?, description = ?, settings_json = ?, revision = ?, updated_at = ?, manage_menus = ?, menu_items_json = ?
                WHERE name = ?
                """,
                (
                    clean_name,
                    next_desc,
                    json.dumps(merged_settings),
                    next_rev,
                    now,
                    1 if next_manage_menus else 0,
                    json.dumps(next_menu_items),
                    old_pk,
                ),
            )
        else:
            merged_settings = sanitize_settings(settings)
            next_desc = "" if description is None else str(description).strip()
            next_manage_menus = _coerce_bool(manage_menus, False) if manage_menus is not None else False
            next_menu_items = sanitize_menu_items(menu_items) if menu_items is not None else default_main_menu()
            next_rev = 1
            created_at = now
            conn.execute(
                """
                INSERT INTO client_profiles (
                    name, description, settings_json, revision, created_at, updated_at, manage_menus, menu_items_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_name,
                    next_desc,
                    json.dumps(merged_settings),
                    next_rev,
                    created_at,
                    now,
                    1 if next_manage_menus else 0,
                    json.dumps(next_menu_items),
                ),
            )
        conn.commit()

    log(f"[ClientProfiles] Saved profile '{clean_name}' (rev={next_rev}, manage_menus={next_manage_menus}).", level=LOGINFO)
    return {
        "name": clean_name,
        "description": next_desc,
        "settings": merged_settings,
        "revision": next_rev,
        "created_at": created_at,
        "updated_at": now,
        "manage_menus": next_manage_menus,
        "menu_count": len(next_menu_items),
        "menu_items": next_menu_items,
    }


def delete_profile(config_db_path, name):
    """Deletes a client profile by name (case-insensitive). Returns True if deleted."""
    init_client_profiles_db(config_db_path)
    target = str(name or "").strip()
    if not target:
        return False
    try:
        with db_connect(config_db_path) as conn:
            cur = conn.execute(
                "DELETE FROM client_profiles WHERE LOWER(name) = LOWER(?)",
                (target,),
            )
            conn.commit()
            deleted = cur.rowcount > 0
        if deleted:
            log(f"[ClientProfiles] Deleted profile '{target}'.", level=LOGINFO)
        return deleted
    except Exception as exc:
        log(f"[ClientProfiles] Error deleting profile '{target}': {exc}", level=LOGERROR)
        return False
