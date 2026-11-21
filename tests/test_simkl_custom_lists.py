# -*- coding: utf-8 -*-
import asyncio
import gc
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from resources.lib.database_manager import DatabaseManager
from resources.lib.db_init import (
    init_config_db,
    init_dynamic_movie_db,
    init_dynamic_tvshows_db,
    init_lists_db,
    init_static_movie_db,
    init_static_tvshows_db,
    init_update_queue,
)
from resources.lib.list_handler import add_to_list, remove_from_list
from resources.lib.lists_handler import get_add_options, get_remove_options
from resources.lib.queue_worker import UpdateQueueWorker
from resources.lib.simkl_api import (
    DEFAULT_SIMKL_CLIENT_ID,
    add_item_to_simkl_custom_list,
    fetch_simkl_custom_list_items,
    fetch_simkl_user_custom_lists,
    get_simkl_user_info,
    remove_item_from_simkl_custom_list,
)
from resources.lib.simkl_list_sync import simkl_list_sync_task
from resources.lib.trakt_list_sync import update_list_in_db


def _mock_http_response(status_code=200, json_data=None, text=None):
    resp = MagicMock()
    resp.status_code = status_code
    if json_data is not None:
        resp.json.return_value = json_data
        resp.text = text if text is not None else json.dumps(json_data)
    else:
        resp.json.side_effect = ValueError("No JSON")
        resp.text = text or ""
    return resp


class TestSimklCustomLists(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_db = os.path.join(self.temp_dir.name, "config.db")
        self.lists_db = os.path.join(self.temp_dir.name, "lists.db")

        # Setup minimal config db with full columns
        with sqlite3.connect(self.config_db) as conn:
            conn.execute("""
                CREATE TABLE config (
                    key VARCHAR(255) PRIMARY KEY,
                    value TEXT,
                    user_id TEXT,
                    is_encrypted BOOLEAN DEFAULT false
                )
            """)
            conn.execute("INSERT INTO config (key, value) VALUES ('simkl.token', 'simkl_at_test_token')")
            conn.execute(f"INSERT INTO config (key, value) VALUES ('simkl.client', '{DEFAULT_SIMKL_CLIENT_ID}')")
            conn.execute("INSERT INTO config (key, value) VALUES ('simkl.user', 'Simon Miller')")
            conn.execute("INSERT INTO config (key, value) VALUES ('simkl.expires_at', ?)", (str(time.time() + 604800),))

        # Setup minimal lists db
        with sqlite3.connect(self.lists_db) as conn:
            conn.execute("""
                CREATE TABLE lists (
                    list_id TEXT PRIMARY KEY,
                    source TEXT,
                    user TEXT,
                    owned_by_user INTEGER,
                    slug TEXT,
                    name TEXT,
                    description TEXT,
                    last_checked TEXT,
                    item_count_movies INTEGER DEFAULT 0,
                    item_count_shows INTEGER DEFAULT 0,
                    add_to_library INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE list_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    list_id TEXT,
                    media_type TEXT,
                    trakt_id TEXT,
                    tmdb_id TEXT,
                    UNIQUE(list_id, trakt_id)
                )
            """)

    def tearDown(self):
        # Force garbage collection to close any SQLite handles on Windows
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            gc.collect()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass

    @patch("resources.lib.simkl_api.simkl_get")
    def test_get_simkl_user_info_numeric_account_id(self, mock_get):
        # Simkl API returns user name in user, and numeric ID in account
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "user": {"name": "Simon Miller"},
            "account": {"id": 5326556, "type": "pro"}
        }
        mock_get.return_value = mock_resp

        info = get_simkl_user_info(self.config_db)
        self.assertEqual(info["username"], "Simon Miller")
        self.assertEqual(info["user_id"], "5326556")

        # Verify stored in DB
        with sqlite3.connect(self.config_db) as conn:
            c = conn.cursor()
            c.execute("SELECT value FROM config WHERE key='simkl.user_id'")
            row = c.fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "5326556")

    @patch("resources.lib.simkl_api.simkl_get")
    def test_fetch_custom_lists_with_dict_description(self, mock_get):
        # Mock settings response then list response
        mock_resp_settings = MagicMock()
        mock_resp_settings.status_code = 200
        mock_resp_settings.json.return_value = {
            "user": {"name": "Simon Miller"},
            "account": {"id": 5326556, "type": "pro"}
        }

        mock_resp_lists = MagicMock()
        mock_resp_lists.status_code = 200
        mock_resp_lists.text = '{"lists": []}'
        mock_resp_lists.json.return_value = {
            "pagination": {"page": 1, "limit": 50, "total_items": 1, "total_pages": 1},
            "lists": [
                {
                    "id": 232374,
                    "name": "Simkl tv test list",
                    "slug": "simkl-tv-test-list",
                    "description": {"short": None, "full": "A great list"},
                    "media_type": "tv"
                }
            ]
        }
        mock_get.side_effect = [mock_resp_settings, mock_resp_lists]

        res = fetch_simkl_user_custom_lists(self.config_db)
        self.assertEqual(len(res["lists"]), 1)
        self.assertEqual(res["lists"][0]["name"], "Simkl tv test list")

    def test_update_list_in_db_handles_dict_description(self):
        # Ensure update_list_in_db does not crash with InterfaceError/ProgrammingError
        list_meta = {
            "list_id": "simkl:custom:232374",
            "source": "simkl",
            "name": "Simkl tv test list",
            "description": {"short": None, "full": "Detailed test list"},
            "ids": {"slug": "simkl-tv-test-list"},
            "user": {"ids": {"slug": "Simon Miller"}},
            "owned_by_user": True,
            "item_count": {"movies": 0, "shows": 1}
        }
        items = [
            {
                "type": "show",
                "show": {
                    "title": "Dark Matter",
                    "ids": {"tmdb": 196322, "trakt": -196322}
                }
            }
        ]

        result = update_list_in_db(self.lists_db, list_meta, items)
        self.assertEqual(result["list_id"], "simkl:custom:232374")
        self.assertEqual(result["added_items"], 1)

        with sqlite3.connect(self.lists_db) as conn:
            c = conn.cursor()
            c.execute("SELECT name, description FROM lists WHERE list_id='simkl:custom:232374'")
            row = c.fetchone()
            self.assertEqual(row[0], "Simkl tv test list")
            self.assertEqual(row[1], "Detailed test list")


class TestSimklCustomListsReadWrite(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_db = os.path.join(self.temp_dir.name, "config.db")
        self.lists_db = os.path.join(self.temp_dir.name, "lists_cache.db")
        self.movies_static_db = os.path.join(self.temp_dir.name, "movies_static_cache.db")
        self.movies_dynamic_db = os.path.join(self.temp_dir.name, "movies_dynamic_cache.db")
        self.tvshows_static_db = os.path.join(self.temp_dir.name, "tvshows_static_cache.db")
        self.tvshows_dynamic_db = os.path.join(self.temp_dir.name, "tvshows_dynamic_cache.db")
        self.update_queue_db = os.path.join(self.temp_dir.name, "update_queue.db")

        init_config_db(self.config_db)
        init_lists_db(self.lists_db)
        init_static_movie_db(self.movies_static_db)
        init_dynamic_movie_db(self.movies_dynamic_db)
        init_static_tvshows_db(self.tvshows_static_db)
        init_dynamic_tvshows_db(self.tvshows_dynamic_db)
        init_update_queue(self.update_queue_db)

        with sqlite3.connect(self.config_db) as conn:
            conn.execute("INSERT INTO config (key, value) VALUES ('simkl.token', 'simkl_at_test_token')")
            conn.execute("INSERT INTO config (key, value) VALUES ('simkl.refresh_token', 'simkl_rt_test_token')")
            conn.execute("INSERT INTO config (key, value) VALUES ('simkl.expires_at', ?)", (str(time.time() + 604800),))
            conn.execute(f"INSERT INTO config (key, value) VALUES ('simkl.client', '{DEFAULT_SIMKL_CLIENT_ID}')")
            conn.execute("INSERT INTO config (key, value) VALUES ('simkl.user', 'Simon Miller')")
            conn.execute("INSERT INTO config (key, value) VALUES ('simkl.user_id', '5326556')")
            conn.commit()

        with sqlite3.connect(self.movies_static_db) as conn:
            conn.execute(
                "INSERT INTO movies (tmdb_id, trakt_id, title, year, imdb_id) VALUES (680, 111, 'Pulp Fiction', 1994, 'tt0110912')"
            )
            conn.commit()

        with sqlite3.connect(self.tvshows_static_db) as conn:
            conn.execute(
                "INSERT INTO shows (show_tmdb_id, show_trakt_id, title, year, imdb_id) VALUES (196322, 222, 'Dark Matter', 2024, 'tt19231492')"
            )
            conn.commit()

    def tearDown(self):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            gc.collect()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass

    @patch("resources.lib.simkl_api.simkl_post")
    def test_add_item_to_custom_list_movie_show_anime_and_existing(self, mock_post):
        mock_post.return_value = _mock_http_response(
            201, {"added": 1, "updated": 0, "existing": 0, "not_found": [], "wrong_type": [], "list": {"id": 232374}}
        )
        res_movie = add_item_to_simkl_custom_list(self.config_db, 232374, 680, "movie", list_media_type="movie", imdb_id="tt0110912")
        self.assertTrue(res_movie["success"])
        self.assertFalse(res_movie["retryable"])
        self.assertEqual(mock_post.call_args.kwargs["json"], {"movies": [{"ids": {"tmdb": 680, "imdb": "tt0110912"}}]})
        self.assertEqual(mock_post.call_args.args[0], "https://api.simkl.com/lists/232374/items")

        res_show = add_item_to_simkl_custom_list(self.config_db, 232374, 196322, "show", list_media_type="show")
        self.assertTrue(res_show["success"])
        self.assertEqual(mock_post.call_args.kwargs["json"], {"shows": [{"ids": {"tmdb": 196322}}]})

        res_anime = add_item_to_simkl_custom_list(self.config_db, 232375, 196322, "show", list_media_type="anime")
        self.assertTrue(res_anime["success"])
        self.assertEqual(mock_post.call_args.kwargs["json"], {"anime": [{"ids": {"tmdb": 196322}}]})

        mock_post.return_value = _mock_http_response(
            200, {"added": 0, "updated": 0, "existing": 1, "not_found": [], "wrong_type": [], "list": {"id": 232374}}
        )
        res_existing = add_item_to_simkl_custom_list(self.config_db, 232374, 196322, "show")
        self.assertTrue(res_existing["success"])

    @patch("resources.lib.simkl_api.time.sleep")
    @patch("resources.lib.simkl_api.refresh_simkl_token", return_value="simkl_at_refreshed_token")
    @patch("resources.lib.simkl_api.simkl_post")
    def test_add_item_to_custom_list_error_and_retry_paths(self, mock_post, mock_refresh, mock_sleep):
        # 200 with wrong_type is permanent failure
        mock_post.return_value = _mock_http_response(
            200, {"added": 0, "updated": 0, "existing": 0, "not_found": [], "wrong_type": [{"ids": {"simkl": 17465}, "type": "tv"}]}
        )
        res = add_item_to_simkl_custom_list(self.config_db, 232374, 17465, "movie")
        self.assertFalse(res["success"])
        self.assertFalse(res["retryable"])
        self.assertEqual(res["error"], "wrong_type")

        # 400 rate_limit retries once after sleeping and succeeds
        mock_post.side_effect = [
            _mock_http_response(400, {"error": "rate_limit", "code": 400, "message": "Your lists are being updated"}),
            _mock_http_response(201, {"added": 1, "updated": 0, "existing": 0, "not_found": [], "wrong_type": []}),
        ]
        res_rl = add_item_to_simkl_custom_list(self.config_db, 232374, 196322, "show")
        self.assertTrue(res_rl["success"])
        mock_sleep.assert_called_once_with(3)

        # 401 invalid_token triggers refresh_simkl_token and retries once
        mock_post.side_effect = [
            _mock_http_response(401, {"error": "invalid_token", "code": 401}),
            _mock_http_response(201, {"added": 1, "updated": 0, "existing": 0, "not_found": [], "wrong_type": []}),
        ]
        res_401 = add_item_to_simkl_custom_list(self.config_db, 232374, 196322, "show")
        self.assertTrue(res_401["success"])
        mock_refresh.assert_called_once()

        # 403 premium_only and 400 list_error are non-retryable
        mock_post.side_effect = None
        mock_post.return_value = _mock_http_response(403, {"error": "premium_only", "code": 403})
        res_403 = add_item_to_simkl_custom_list(self.config_db, 232374, 196322, "show")
        self.assertFalse(res_403["success"])
        self.assertFalse(res_403["retryable"])
        self.assertEqual(res_403["error"], "premium_only")

        mock_post.return_value = _mock_http_response(400, {"error": "list_error", "code": 400})
        res_auto = add_item_to_simkl_custom_list(self.config_db, 232374, 196322, "show")
        self.assertFalse(res_auto["success"])
        self.assertFalse(res_auto["retryable"])
        self.assertEqual(res_auto["error"], "list_error")

    @patch("resources.lib.simkl_api.simkl_post")
    def test_remove_item_from_custom_list_success_and_forbidden(self, mock_post):
        mock_post.return_value = _mock_http_response(200, {"deleted": 1, "not_found": [], "list": {"id": 232374}})
        res_del = remove_item_from_simkl_custom_list(self.config_db, 232374, 196322, "show")
        self.assertTrue(res_del["success"])
        self.assertEqual(mock_post.call_args.args[0], "https://api.simkl.com/lists/232374/items/remove")

        # Already absent on remote still succeeds
        mock_post.return_value = _mock_http_response(200, {"deleted": 0, "not_found": [{"ids": {"tmdb": 196322}}]})
        res_nf = remove_item_from_simkl_custom_list(self.config_db, 232374, 196322, "show")
        self.assertTrue(res_nf["success"])

        # V1 OAuth token error is permanent failure
        mock_post.return_value = _mock_http_response(403, {"error": "oauth2_token_required", "code": 403})
        res_v1 = remove_item_from_simkl_custom_list(self.config_db, 232374, 196322, "show")
        self.assertFalse(res_v1["success"])
        self.assertFalse(res_v1["retryable"])
        self.assertEqual(res_v1["error"], "oauth2_token_required")

    def test_init_lists_db_migrates_media_type_preserving_rows(self):
        legacy_db = os.path.join(self.temp_dir.name, "legacy_lists.db")
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("""
                CREATE TABLE lists (
                    list_id TEXT PRIMARY KEY,
                    source TEXT,
                    user TEXT,
                    owned_by_user boolean DEFAULT false,
                    slug TEXT,
                    name TEXT,
                    description TEXT,
                    last_checked TEXT,
                    item_count_movies INTEGER,
                    item_count_shows INTEGER,
                    add_to_library BOOLEAN DEFAULT false
                )
            """)
            conn.execute(
                "INSERT INTO lists (list_id, source, user, owned_by_user, slug, name) VALUES ('simkl:custom:232374', 'simkl', 'Simon Miller', 1, 'simkl-tv-test-list', 'Simkl tv test list')"
            )
            conn.commit()

        self.assertTrue(init_lists_db(legacy_db))
        with sqlite3.connect(legacy_db) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(lists)").fetchall()}
            self.assertIn("media_type", cols)
            row = conn.execute("SELECT name, owned_by_user FROM lists WHERE list_id='simkl:custom:232374'").fetchone()
            self.assertEqual(row, ("Simkl tv test list", 1))

    @patch("resources.lib.simkl_list_sync.fetch_simkl_custom_list_items")
    @patch("resources.lib.simkl_list_sync.fetch_simkl_user_custom_lists")
    @patch("resources.lib.simkl_list_sync.update_simkl_generic_list_metadata")
    @patch("resources.lib.simkl_list_sync.simkl_get")
    def test_simkl_list_sync_repairs_watchlist_and_custom_list_metadata(
        self, mock_simkl_get, mock_generic_meta, mock_fetch_custom_lists, mock_fetch_custom_items
    ):
        # Seed legacy broken watchlist (owned_by_user=0) and unchanged custom list lacking media_type
        with sqlite3.connect(self.lists_db) as conn:
            conn.execute(
                """
                INSERT INTO lists (list_id, source, user, owned_by_user, slug, name, last_checked, add_to_library)
                VALUES ('simkl:watchlist', 'simkl', 'Simon Miller', 0, 'simkl-watchlist', 'Simkl Watchlist', '2026-11-20T00:00:00Z', 1)
                """
            )
            conn.execute(
                """
                INSERT INTO lists (list_id, source, user, owned_by_user, slug, name, last_checked, item_count_shows, add_to_library)
                VALUES ('simkl:custom:232374', 'simkl', 'Simon Miller', 1, 'simkl-tv-test-list', 'Simkl tv test list', '2026-11-20T00:00:00Z', 1, 1)
                """
            )
            conn.commit()

        # Activities unchanged -> watchlist skips re-fetch, must still repair owned_by_user=1
        mock_simkl_get.return_value = _mock_http_response(
            200,
            {"tv_shows": {"plantowatch": "2026-10-01T00:00:00Z"}, "movies": {"plantowatch": "2026-10-01T00:00:00Z"}},
        )
        mock_fetch_custom_lists.return_value = {
            "lists": [
                {
                    "id": 232374,
                    "name": "Simkl tv test list",
                    "slug": "simkl-tv-test-list",
                    "description": {"short": None, "full": ""},
                    "media_type": "tv",
                    "type": "regular",
                    "role": "owner",
                    "counts": {"items": 1},
                    "user": {"name": "Simon Miller"},
                    "updated_at": "2026-10-23T07:58:07Z",
                },
                {
                    "id": 300001,
                    "name": "Simkl Movies Custom",
                    "slug": "simkl-movies-custom",
                    "description": "Movies",
                    "media_type": "movies",
                    "type": "regular",
                    "role": "owner",
                    "counts": {"items": 0},
                    "user": {"name": "Simon Miller"},
                    "updated_at": "2026-11-21T00:00:00Z",
                },
                {
                    "id": 300002,
                    "name": "Simkl Auto Filter",
                    "slug": "simkl-auto-filter",
                    "media_type": "movies",
                    "type": "auto",
                    "role": "owner",
                    "counts": {"items": 50},
                    "user": {"name": "Simon Miller"},
                    "updated_at": "2026-11-21T00:00:00Z",
                },
                {
                    "id": 300003,
                    "name": "Friend Followed Anime",
                    "slug": "friend-followed-anime",
                    "media_type": "anime",
                    "type": "regular",
                    "role": "follower",
                    "counts": {"items": 12},
                    "user": {"name": "OtherUser"},
                    "updated_at": "2026-11-21T00:00:00Z",
                },
                {
                    "id": 300004,
                    "name": "Unsupported Manga List",
                    "slug": "manga-list",
                    "media_type": "manga",
                    "type": "regular",
                    "role": "owner",
                    "counts": {"items": 5},
                    "user": {"name": "Simon Miller"},
                    "updated_at": "2026-11-21T00:00:00Z",
                },
            ]
        }
        mock_fetch_custom_items.return_value = {"items": [], "counts": {"movies": 0, "shows": 0}, "meta": {"media_type": "movies"}}

        asyncio.run(
            simkl_list_sync_task(
                self.config_db,
                self.lists_db,
                None,
                None,
                self.movies_static_db,
                self.movies_dynamic_db,
                self.tvshows_static_db,
                self.tvshows_dynamic_db,
                self.update_queue_db,
            )
        )

        with sqlite3.connect(self.lists_db) as conn:
            rows = {
                r[0]: r
                for r in conn.execute(
                    "SELECT list_id, owned_by_user, media_type, add_to_library, item_count_shows FROM lists WHERE source = 'simkl'"
                ).fetchall()
            }

        self.assertEqual(rows["simkl:watchlist"][1], 1)
        self.assertEqual(rows["simkl:custom:232374"][1], 1)
        self.assertEqual(rows["simkl:custom:232374"][2], "show")
        self.assertEqual(rows["simkl:custom:300001"][1], 1)
        self.assertEqual(rows["simkl:custom:300001"][2], "movie")
        # auto and follower lists are read-only (owned_by_user=0, add_to_library=0)
        self.assertEqual(rows["simkl:custom:300002"][1], 0)
        self.assertEqual(rows["simkl:custom:300002"][3], 0)
        self.assertEqual(rows["simkl:custom:300003"][1], 0)
        self.assertEqual(rows["simkl:custom:300003"][2], "anime")
        self.assertEqual(rows["simkl:custom:300003"][4], 12)
        # unsupported manga list skipped
        self.assertNotIn("simkl:custom:300004", rows)

    def test_get_add_and_remove_options_filter_simkl_media_type(self):
        with sqlite3.connect(self.lists_db) as conn:
            conn.executemany(
                """
                INSERT INTO lists (list_id, source, user, owned_by_user, slug, name, media_type, item_count_movies, item_count_shows, add_to_library)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                """,
                [
                    ("simkl:watchlist", "simkl", "Simon Miller", 1, "simkl-watchlist", "Simkl Watchlist", None, 1),
                    ("simkl:custom:232374", "simkl", "Simon Miller", 1, "simkl-tv-test-list", "Simkl TV List", "show", 1),
                    ("simkl:custom:232375", "simkl", "Simon Miller", 1, "simkl-movie-list", "Simkl Movie List", "movie", 1),
                    ("simkl:custom:232376", "simkl", "Simon Miller", 1, "simkl-anime-list", "Simkl Anime List", "anime", 1),
                    ("simkl:custom:232377", "simkl", "Simon Miller", 0, "simkl-auto-list", "Simkl Auto List", "movie", 0),
                ],
            )
            conn.execute(
                "INSERT INTO list_items (list_id, media_type, trakt_id, tmdb_id) VALUES ('simkl:custom:232374', 'show', '222', '196322')"
            )
            conn.commit()

        movie_opts = get_add_options(self.lists_db, "movie", 680, self.movies_static_db, self.tvshows_static_db)
        movie_ids = {l["list_id"] for l in movie_opts}
        self.assertEqual(movie_ids, {"simkl:watchlist", "simkl:custom:232375", "simkl:custom:232376"})

        tv_add_opts = get_add_options(self.lists_db, "tvshow", 196322, self.movies_static_db, self.tvshows_static_db)
        tv_add_ids = {l["list_id"] for l in tv_add_opts}
        # 232374 already contains 196322; 232375 is movie-only; 232377 is auto (owned_by_user=0)
        self.assertEqual(tv_add_ids, {"simkl:watchlist", "simkl:custom:232376"})

        tv_rm_opts = get_remove_options(self.lists_db, "tvshow", 196322, self.movies_static_db, self.tvshows_static_db)
        self.assertEqual([l["list_id"] for l in tv_rm_opts], ["simkl:custom:232374"])

    def test_add_to_list_and_remove_from_list_simkl_validation_and_queue(self):
        with sqlite3.connect(self.lists_db) as conn:
            conn.executemany(
                """
                INSERT INTO lists (list_id, source, user, owned_by_user, slug, name, media_type, item_count_movies, item_count_shows, add_to_library)
                VALUES (?, 'simkl', 'Simon Miller', ?, ?, ?, ?, 0, 0, 1)
                """,
                [
                    ("simkl:custom:232374", 1, "simkl-tv-test-list", "Simkl tv test list", "show"),
                    ("simkl:custom:999000", 0, "simkl-auto-list", "Simkl Auto List", "movie"),
                ],
            )
            conn.commit()

        # Reject wrong media type (movie on show list)
        wrong_res = add_to_list(
            {
                "list_id": ["simkl:custom:232374"],
                "list_name": ["Simkl tv test list"],
                "user": ["Simon Miller"],
                "slug": ["simkl-tv-test-list"],
                "tmdb_id": ["680"],
                "item_type": ["movie"],
                "source": ["simkl"],
            },
            None,
            None,
            self.lists_db,
            self.movies_static_db,
            self.tvshows_static_db,
            self.update_queue_db,
        )
        self.assertEqual(wrong_res["status"], "error")

        # Reject read-only auto list
        ro_res = add_to_list(
            {
                "list_id": ["simkl:custom:999000"],
                "list_name": ["Simkl Auto List"],
                "user": ["Simon Miller"],
                "slug": ["simkl-auto-list"],
                "tmdb_id": ["680"],
                "item_type": ["movie"],
                "source": ["simkl"],
            },
            None,
            None,
            self.lists_db,
            self.movies_static_db,
            self.tvshows_static_db,
            self.update_queue_db,
        )
        self.assertEqual(ro_res["status"], "error")

        # Valid show add to custom TV list queues list_id + list_media_type + imdb_id
        ok_add = add_to_list(
            {
                "list_id": ["simkl:custom:232374"],
                "list_name": ["Simkl tv test list"],
                "user": ["Simon Miller"],
                "slug": ["simkl-tv-test-list"],
                "tmdb_id": ["196322"],
                "item_type": ["tvshow"],
                "source": ["simkl"],
            },
            None,
            None,
            self.lists_db,
            self.movies_static_db,
            self.tvshows_static_db,
            self.update_queue_db,
        )
        self.assertEqual(ok_add["status"], "success")

        ok_rm = remove_from_list(
            {
                "list_id": ["simkl:custom:232374"],
                "list_name": ["Simkl tv test list"],
                "user": ["Simon Miller"],
                "slug": ["simkl-tv-test-list"],
                "tmdb_id": ["196322"],
                "item_type": ["tvshow"],
                "source": ["simkl"],
            },
            None,
            None,
            self.lists_db,
            self.movies_static_db,
            self.tvshows_static_db,
            self.update_queue_db,
        )
        self.assertEqual(ok_rm["status"], "success")

        with sqlite3.connect(self.update_queue_db) as conn:
            q_rows = conn.execute("SELECT update_type, provider, payload FROM update_queue ORDER BY id ASC").fetchall()
        self.assertEqual(len(q_rows), 2)
        self.assertEqual(q_rows[0][0], "add_to_list")
        self.assertEqual(q_rows[0][1], "simkl")
        p_add = json.loads(q_rows[0][2])
        self.assertEqual(p_add["list_id"], "simkl:custom:232374")
        self.assertEqual(p_add["list_media_type"], "show")
        self.assertEqual(p_add["imdb_id"], "tt19231492")

        self.assertEqual(q_rows[1][0], "remove_from_list")
        p_rm = json.loads(q_rows[1][2])
        self.assertEqual(p_rm["list_id"], "simkl:custom:232374")

    @patch("resources.lib.simkl_api.simkl_post")
    def test_queue_worker_executes_simkl_custom_list_updates_and_retry_status(self, mock_post):
        worker = UpdateQueueWorker(
            self.update_queue_db,
            self.tvshows_static_db,
            None,
            None,
            DatabaseManager(),
            self.config_db,
            lists_db_path=self.lists_db,
        )

        # 1. Successful add + remove
        with sqlite3.connect(self.update_queue_db) as conn:
            conn.execute(
                "INSERT INTO update_queue (trakt_id, media_type, update_type, payload, status, provider) VALUES (?, ?, ?, ?, 'pending', 'simkl')",
                (
                    "Simon Miller",
                    "tvshow",
                    "add_to_list",
                    json.dumps({
                        "list_id": "simkl:custom:232374",
                        "list_name": "Simkl tv test list",
                        "list_media_type": "show",
                        "item_type": "tvshow",
                        "tmdb_id": 196322,
                        "imdb_id": "tt19231492",
                        "slug": "simkl-tv-test-list",
                        "source": "simkl",
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO update_queue (trakt_id, media_type, update_type, payload, status, provider) VALUES (?, ?, ?, ?, 'pending', 'simkl')",
                (
                    "Simon Miller",
                    "tvshow",
                    "remove_from_list",
                    json.dumps({
                        "list_id": "simkl:custom:232374",
                        "list_name": "Simkl tv test list",
                        "list_media_type": "show",
                        "item_type": "tvshow",
                        "tmdb_id": 196322,
                        "slug": "simkl-tv-test-list",
                        "source": "simkl",
                    }),
                ),
            )
            conn.commit()

        def _dispatch_post(url, **kwargs):
            if str(url).endswith("/items/remove"):
                return _mock_http_response(200, {"deleted": 1, "not_found": []})
            return _mock_http_response(201, {"added": 1, "updated": 0, "existing": 0, "not_found": [], "wrong_type": []})

        mock_post.side_effect = _dispatch_post
        worker.process_queue_once()

        with sqlite3.connect(self.update_queue_db) as conn:
            statuses = conn.execute("SELECT id, status, attempts FROM update_queue ORDER BY id ASC").fetchall()
        self.assertEqual([(r[1], r[2]) for r in statuses], [("done", 0), ("done", 0)])
        called_urls = {call.args[0] for call in mock_post.call_args_list}
        self.assertEqual(
            called_urls,
            {"https://api.simkl.com/lists/232374/items", "https://api.simkl.com/lists/232374/items/remove"},
        )

        # 2. Transient 503 -> retry with attempts incremented; 403 premium_only -> failed immediately
        mock_post.reset_mock()
        mock_post.side_effect = None
        with sqlite3.connect(self.update_queue_db) as conn:
            conn.execute("DELETE FROM update_queue")
            conn.execute(
                "INSERT INTO update_queue (id, trakt_id, media_type, update_type, payload, status, provider) VALUES (10, 'u', 'movie', 'add_to_list', ?, 'pending', 'simkl')",
                (json.dumps({"list_id": "simkl:custom:232374", "item_type": "movie", "tmdb_id": 680, "source": "simkl"}),),
            )
            conn.commit()

        mock_post.return_value = _mock_http_response(503, {"error": "unavailable"})
        worker.process_queue_once()
        with sqlite3.connect(self.update_queue_db) as conn:
            row_retry = conn.execute("SELECT status, attempts FROM update_queue WHERE id = 10").fetchone()
        self.assertEqual(row_retry, ("retry", 1))

        mock_post.return_value = _mock_http_response(403, {"error": "premium_only"})
        worker.process_queue_once()
        with sqlite3.connect(self.update_queue_db) as conn:
            row_failed = conn.execute("SELECT status FROM update_queue WHERE id = 10").fetchone()
        self.assertEqual(row_failed[0], "failed")


if __name__ == "__main__":
    unittest.main()
