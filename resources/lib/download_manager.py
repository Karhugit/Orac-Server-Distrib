import os
import re
import time
import uuid
import threading
from urllib.parse import urlparse, unquote
from typing import Optional, Dict, Any, List

import requests

from resources.lib.log_utils import log, LOGINFO, LOGERROR, LOGWARNING, LOGDEBUG
from resources.lib.db_utils import db_connect
from resources.lib.config_handler import get_all_config, get_config_value
from resources.lib.debrid_resolver import (
    resolve_for_download,
    check_cloud_transfer_status,
    VIDEO_EXTENSIONS,
)
from resources.lib.media_inspector import inspect_media_file


INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_fs_name(name: str, fallback: str = "download") -> str:
    cleaned = INVALID_FS_CHARS.sub(" ", str(name or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    return cleaned or fallback


def _infer_filename(preferred: str, release_name: str, stream_url: str, title: str, year: Any, season: Any, episode: Any) -> str:
    """Derives a clean video filename with a valid video extension."""
    candidates = [preferred]
    if stream_url:
        try:
            url_base = unquote(os.path.basename(urlparse(stream_url).path or ""))
            if url_base:
                candidates.append(url_base)
        except Exception:
            pass
    if release_name:
        candidates.append(release_name)

    chosen = ""
    for c in candidates:
        c = str(c or "").strip()
        if not c:
            continue
        base = os.path.basename(c.replace("\\", "/"))
        if any(base.lower().endswith(ext) for ext in VIDEO_EXTENSIONS):
            chosen = base
            break
        if not chosen:
            chosen = base

    if not chosen:
        if season is not None and episode is not None:
            chosen = f"{title} S{int(season):02d}E{int(episode):02d}.mkv"
        elif year:
            chosen = f"{title} ({year}).mkv"
        else:
            chosen = f"{title or 'video'}.mkv"

    root, ext = os.path.splitext(chosen)
    if ext.lower() not in VIDEO_EXTENSIONS:
        ext = ".mkv"
    safe_root = sanitize_fs_name(root, fallback=sanitize_fs_name(title, "video"))
    # Keep filename reasonable length for Windows MAX_PATH safety
    if len(safe_root) > 160:
        safe_root = safe_root[:160].rstrip(". ")
    return f"{safe_root}{ext.lower()}"


def _service_key_from_provider(provider: str) -> Optional[str]:
    p = (provider or "").lower()
    if "premiumize" in p or p == "pm":
        return "pm"
    if "real-debrid" in p or "realdebrid" in p or p == "rd":
        return "rd"
    if "torbox" in p or p == "tb":
        return "tb"
    if "alldebrid" in p or p == "ad":
        return "ad"
    if "offcloud" in p or p == "oc":
        return "oc"
    return None


class DownloadManager:
    """Manages background Debrid cloud + local file downloads with pause/resume/cancel and library auto-indexing."""

    def __init__(self, config_db_path: str, local_library_watcher=None, max_concurrent: int = 2):
        self.config_db_path = config_db_path
        self.local_library_watcher = local_library_watcher
        self.max_concurrent = max(1, int(max_concurrent or 2))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._active_workers: Dict[str, threading.Thread] = {}
        self._job_signals: Dict[str, Dict[str, threading.Event]] = {}
        self._live_stats: Dict[str, Dict[str, Any]] = {}

        self._init_db()
        self._recover_interrupted_jobs()

        self._dispatcher = threading.Thread(target=self._dispatch_loop, name="OracDownloadDispatcher", daemon=True)
        self._dispatcher.start()
        log("[DownloadManager] Initialized.", level=LOGINFO)

    def stop(self):
        self._stop_event.set()
        self._wake_event.set()
        with self._lock:
            for sig in self._job_signals.values():
                sig["pause"].set()

    def _init_db(self):
        with db_connect(self.config_db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS downloads (
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    year INTEGER,
                    media_type TEXT,
                    tmdb_id INTEGER,
                    season INTEGER,
                    episode INTEGER,
                    provider TEXT,
                    release_name TEXT,
                    quality TEXT,
                    magnet TEXT,
                    info_hash TEXT,
                    mode TEXT DEFAULT 'cloud_and_local',
                    keep_in_cloud INTEGER DEFAULT 1,
                    cloud_id TEXT,
                    cloud_progress REAL DEFAULT 0,
                    stream_url TEXT,
                    folder_slot TEXT,
                    dest_dir TEXT,
                    dest_path TEXT,
                    status TEXT DEFAULT 'queued',
                    total_bytes INTEGER DEFAULT 0,
                    downloaded_bytes INTEGER DEFAULT 0,
                    speed_bps REAL DEFAULT 0,
                    error TEXT,
                    created_at REAL,
                    updated_at REAL,
                    completed_at REAL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_downloads_status ON downloads(status);")
            conn.commit()

    def _recover_interrupted_jobs(self):
        now = time.time()
        with db_connect(self.config_db_path) as conn:
            conn.execute(
                "UPDATE downloads SET status = 'paused', speed_bps = 0, updated_at = ? WHERE status IN ('downloading', 'resolving')",
                (now,),
            )
            conn.execute(
                "UPDATE downloads SET status = 'queued', speed_bps = 0, updated_at = ? WHERE status = 'cloud_pending'",
                (now,),
            )
            conn.commit()

    def _row_to_dict(self, row) -> Dict[str, Any]:
        d = dict(row)
        live = self._live_stats.get(d["id"])
        if live:
            d.update(live)
        total = int(d.get("total_bytes") or 0)
        done = int(d.get("downloaded_bytes") or 0)
        if d.get("status") == "completed":
            d["progress"] = 100.0
        elif d.get("status") == "cloud_pending":
            d["progress"] = round(float(d.get("cloud_progress") or 0.0), 1)
        elif total > 0:
            d["progress"] = round(min(100.0, (done / total) * 100.0), 1)
        else:
            d["progress"] = 0.0

        speed = float(d.get("speed_bps") or 0.0)
        if d.get("status") == "downloading" and total > done and speed > 0:
            d["eta_seconds"] = int((total - done) / speed)
        else:
            d["eta_seconds"] = None
        return d

    def get_destinations(self) -> List[Dict[str, Any]]:
        """Returns configured Orac Local Folder slots (1..5) for destination selection."""
        slots = []
        for slot in range(1, 6):
            s = str(slot)
            name = get_config_value(f"local_folder.{s}.display_name", self.config_db_path, default=f"Folder {s}") or f"Folder {s}"
            m_dir = get_config_value(f"local_folder.{s}.movies_directory", self.config_db_path, default="none") or "none"
            tv_dir = get_config_value(f"local_folder.{s}.tv_shows_directory", self.config_db_path, default="none") or "none"
            m_valid = m_dir.lower() not in ("none", "empty_setting", "")
            tv_valid = tv_dir.lower() not in ("none", "empty_setting", "")
            if m_valid or tv_valid:
                slots.append({
                    "slot": s,
                    "display_name": name,
                    "movies_directory": m_dir if m_valid else "",
                    "tv_shows_directory": tv_dir if tv_valid else "",
                })
        return slots

    def _resolve_dest_dir(self, media_type: str, folder_slot: Optional[str], custom_dest_dir: Optional[str]) -> Optional[str]:
        if custom_dest_dir and custom_dest_dir.strip() and custom_dest_dir.strip().lower() != "none":
            return os.path.normpath(custom_dest_dir.strip())
        if folder_slot:
            key = f"local_folder.{folder_slot}.movies_directory" if media_type == "movie" else f"local_folder.{folder_slot}.tv_shows_directory"
            val = get_config_value(key, self.config_db_path, default="none")
            if val and val.lower() not in ("none", "empty_setting", ""):
                return os.path.normpath(val)
        # Fallback: first configured slot matching media_type
        for s in self.get_destinations():
            candidate = s["movies_directory"] if media_type == "movie" else s["tv_shows_directory"]
            if candidate:
                return os.path.normpath(candidate)
        return None

    def _build_target_path(self, base_dir: str, media_type: str, title: str, year: Any, season: Any, episode: Any, filename: str) -> str:
        safe_title = sanitize_fs_name(title, fallback="Unknown")
        folder_label = f"{safe_title} ({year})" if year and str(year).isdigit() and int(year) > 0 else safe_title
        if media_type == "movie":
            target_dir = os.path.join(base_dir, folder_label)
        else:
            s_num = int(season) if season is not None and str(season).isdigit() else 1
            target_dir = os.path.join(base_dir, folder_label, f"Season {s_num:02d}")
        os.makedirs(target_dir, exist_ok=True)
        return os.path.join(target_dir, filename)

    def start_download(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        provider = (payload.get("provider") or payload.get("debrid") or payload.get("cache_provider") or "").strip()
        magnet = (payload.get("magnet") or payload.get("url") or "").strip()
        info_hash = (payload.get("info_hash") or payload.get("hash") or "").strip()
        stream_url = (payload.get("stream_url") or "").strip()

        if not magnet and info_hash:
            magnet = f"magnet:?xt=urn:btih:{info_hash}"

        if not provider:
            return {"success": False, "error": "provider is required"}
        if not magnet and not stream_url:
            return {"success": False, "error": "magnet, hash, or stream_url is required"}

        media_type = (payload.get("media_type") or "movie").lower()
        if media_type in ("tv", "show", "tvshow"):
            media_type = "episode"
        title = (payload.get("title") or payload.get("release_name") or "Unknown").strip()
        year = payload.get("year")
        try:
            year = int(year) if year not in (None, "", "N/A") else None
        except (ValueError, TypeError):
            year = None

        tmdb_id = payload.get("tmdb_id")
        try:
            tmdb_id = int(tmdb_id) if tmdb_id not in (None, "") else None
        except (ValueError, TypeError):
            tmdb_id = None

        season = payload.get("season")
        episode = payload.get("episode")
        try:
            season = int(season) if season not in (None, "") else None
        except (ValueError, TypeError):
            season = None
        try:
            episode = int(episode) if episode not in (None, "") else None
        except (ValueError, TypeError):
            episode = None

        mode = payload.get("mode") or "cloud_and_local"
        if mode not in ("cloud_and_local", "cloud_only"):
            mode = "cloud_and_local"

        keep_in_cloud = 1 if payload.get("keep_in_cloud", True) else 0
        folder_slot = str(payload.get("folder_slot") or "").strip() or None
        custom_dest_dir = (payload.get("dest_dir") or "").strip() or None

        dest_dir = None
        if mode == "cloud_and_local":
            dest_dir = self._resolve_dest_dir(media_type, folder_slot, custom_dest_dir)
            if not dest_dir:
                return {
                    "success": False,
                    "error": "No local download destination configured. Choose a folder or configure Local Folders in Services.",
                }

        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        release_name = (payload.get("release_name") or title).strip()
        quality = (payload.get("quality") or "").strip()

        with db_connect(self.config_db_path) as conn:
            conn.execute(
                """
                INSERT INTO downloads (
                    id, title, year, media_type, tmdb_id, season, episode,
                    provider, release_name, quality, magnet, info_hash,
                    mode, keep_in_cloud, stream_url, folder_slot, dest_dir,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    job_id, title, year, media_type, tmdb_id, season, episode,
                    provider, release_name, quality, magnet, info_hash,
                    mode, keep_in_cloud, stream_url or None, folder_slot, dest_dir,
                    now, now,
                ),
            )
            conn.commit()

        log(f"[DownloadManager] Queued job {job_id}: {title} ({provider}, mode={mode})", level=LOGINFO)
        self._wake_event.set()
        return {"success": True, "job": self.get_download(job_id)}

    def list_downloads(self) -> List[Dict[str, Any]]:
        with db_connect(self.config_db_path) as conn:
            conn.row_factory = lambda c, r: {col[0]: r[i] for i, col in enumerate(c.description)}
            rows = conn.execute("SELECT * FROM downloads ORDER BY created_at DESC LIMIT 100").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_download(self, job_id: str) -> Optional[Dict[str, Any]]:
        with db_connect(self.config_db_path) as conn:
            conn.row_factory = lambda c, r: {col[0]: r[i] for i, col in enumerate(c.description)}
            row = conn.execute("SELECT * FROM downloads WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def _update_job(self, job_id: str, **fields):
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields.keys())
        vals = list(fields.values()) + [job_id]
        with db_connect(self.config_db_path) as conn:
            conn.execute(f"UPDATE downloads SET {cols} WHERE id = ?", vals)
            conn.commit()

    def pause_download(self, job_id: str) -> Dict[str, Any]:
        job = self.get_download(job_id)
        if not job:
            return {"success": False, "error": "Download not found"}
        if job["status"] in ("completed", "cancelled"):
            return {"success": False, "error": f"Cannot pause job in status '{job['status']}'"}
        with self._lock:
            sig = self._job_signals.get(job_id)
            if sig:
                sig["pause"].set()
        self._update_job(job_id, status="paused", speed_bps=0)
        return {"success": True, "job": self.get_download(job_id)}

    def resume_download(self, job_id: str) -> Dict[str, Any]:
        job = self.get_download(job_id)
        if not job:
            return {"success": False, "error": "Download not found"}
        if job["status"] not in ("paused", "failed"):
            return {"success": False, "error": f"Cannot resume job in status '{job['status']}'"}
        self._update_job(job_id, status="queued", error=None, speed_bps=0)
        self._wake_event.set()
        return {"success": True, "job": self.get_download(job_id)}

    def retry_download(self, job_id: str) -> Dict[str, Any]:
        job = self.get_download(job_id)
        if not job:
            return {"success": False, "error": "Download not found"}
        self._update_job(job_id, status="queued", error=None, stream_url=None, speed_bps=0)
        self._wake_event.set()
        return {"success": True, "job": self.get_download(job_id)}

    def cancel_download(self, job_id: str) -> Dict[str, Any]:
        job = self.get_download(job_id)
        if not job:
            return {"success": False, "error": "Download not found"}
        with self._lock:
            sig = self._job_signals.get(job_id)
            if sig:
                sig["cancel"].set()
        self._update_job(job_id, status="cancelled", speed_bps=0)
        # Clean up any partial file if not actively held by worker
        dest_path = job.get("dest_path")
        if dest_path:
            part_path = dest_path + ".part"
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except OSError:
                    pass
        return {"success": True, "job": self.get_download(job_id)}

    def delete_download(self, job_id: str, delete_file: bool = False) -> Dict[str, Any]:
        job = self.get_download(job_id)
        if not job:
            return {"success": False, "error": "Download not found"}
        if job["status"] in ("downloading", "resolving", "cloud_pending"):
            self.cancel_download(job_id)
        if delete_file and job.get("dest_path") and os.path.exists(job["dest_path"]):
            try:
                os.remove(job["dest_path"])
            except OSError as e:
                log(f"[DownloadManager] Could not delete file {job['dest_path']}: {e}", level=LOGWARNING)
        with db_connect(self.config_db_path) as conn:
            conn.execute("DELETE FROM downloads WHERE id = ?", (job_id,))
            conn.commit()
        self._live_stats.pop(job_id, None)
        return {"success": True}

    def clear_completed(self) -> int:
        with db_connect(self.config_db_path) as conn:
            cur = conn.execute("DELETE FROM downloads WHERE status IN ('completed', 'cancelled', 'failed')")
            count = cur.rowcount
            conn.commit()
        return count

    # ------------------------------------------------------------------
    # WORKER DISPATCH & EXECUTION
    # ------------------------------------------------------------------

    def _dispatch_loop(self):
        while not self._stop_event.is_set():
            try:
                with self._lock:
                    finished = [jid for jid, t in self._active_workers.items() if not t.is_alive()]
                    for jid in finished:
                        self._active_workers.pop(jid, None)
                        self._job_signals.pop(jid, None)
                        self._live_stats.pop(jid, None)

                    available_slots = self.max_concurrent - len(self._active_workers)

                if available_slots > 0:
                    with db_connect(self.config_db_path) as conn:
                        conn.row_factory = lambda c, r: {col[0]: r[i] for i, col in enumerate(c.description)}
                        queued = conn.execute(
                            "SELECT id FROM downloads WHERE status = 'queued' ORDER BY created_at ASC LIMIT ?",
                            (available_slots,),
                        ).fetchall()

                    for row in queued:
                        jid = row["id"]
                        with self._lock:
                            if jid in self._active_workers:
                                continue
                            self._job_signals[jid] = {
                                "pause": threading.Event(),
                                "cancel": threading.Event(),
                            }
                            t = threading.Thread(target=self._run_job, args=(jid,), name=f"OracDL-{jid}", daemon=True)
                            self._active_workers[jid] = t
                            t.start()
            except Exception as e:
                log(f"[DownloadManager] Dispatcher error: {e}", level=LOGERROR)

            self._wake_event.wait(timeout=2.0)
            self._wake_event.clear()

    def _is_interrupted(self, job_id: str) -> Optional[str]:
        if self._stop_event.is_set():
            return "paused"
        sig = self._job_signals.get(job_id)
        if not sig:
            return None
        if sig["cancel"].is_set():
            return "cancelled"
        if sig["pause"].is_set():
            return "paused"
        return None

    def _sleep_interruptible(self, job_id: str, seconds: float) -> Optional[str]:
        end = time.time() + seconds
        while time.time() < end:
            st = self._is_interrupted(job_id)
            if st:
                return st
            time.sleep(0.5)
        return self._is_interrupted(job_id)

    def _run_job(self, job_id: str):
        try:
            job = self.get_download(job_id)
            if not job or job["status"] != "queued":
                return

            cfg = get_all_config(self.config_db_path)
            stream_url = job.get("stream_url")
            cloud_id = job.get("cloud_id")
            preferred_filename = ""

            # Step 1: Resolve / Add to Debrid Cloud
            if not stream_url or job.get("mode") == "cloud_only":
                self._update_job(job_id, status="resolving", error=None)
                if cloud_id:
                    res = check_cloud_transfer_status(
                        job["provider"],
                        cloud_id,
                        magnet_url=job.get("magnet") or "",
                        season=job.get("season"),
                        episode=job.get("episode"),
                        cfg=cfg,
                    )
                else:
                    res = resolve_for_download(
                        job["provider"],
                        job.get("magnet") or "",
                        info_hash=job.get("info_hash"),
                        title=job.get("title") or "",
                        season=job.get("season"),
                        episode=job.get("episode"),
                        cfg=cfg,
                        keep_in_cloud=bool(job.get("keep_in_cloud", 1)),
                    )

                if not res.get("success"):
                    self._update_job(job_id, status="failed", error=res.get("error") or "Debrid resolve failed")
                    return

                cloud_id = res.get("cloud_id") or cloud_id
                if cloud_id:
                    self._update_job(job_id, cloud_id=str(cloud_id))

                # Poll cloud if uncached
                while res.get("status") == "cloud_pending":
                    prog = float(res.get("cloud_progress") or 0.0)
                    self._update_job(job_id, status="cloud_pending", cloud_progress=prog)
                    interrupted = self._sleep_interruptible(job_id, 8.0)
                    if interrupted:
                        self._update_job(job_id, status=interrupted, speed_bps=0)
                        return
                    res = check_cloud_transfer_status(
                        job["provider"],
                        str(cloud_id),
                        magnet_url=job.get("magnet") or "",
                        season=job.get("season"),
                        episode=job.get("episode"),
                        cfg=cfg,
                    )
                    if not res.get("success"):
                        self._update_job(job_id, status="failed", error=res.get("error") or "Cloud transfer failed")
                        return

                stream_url = res.get("stream_url")
                preferred_filename = res.get("filename") or ""
                cloud_id = res.get("cloud_id") or cloud_id
                self._update_job(job_id, cloud_id=str(cloud_id) if cloud_id else None, cloud_progress=100.0, stream_url=stream_url)

                if job.get("mode") == "cloud_only":
                    self._update_job(job_id, status="completed", completed_at=time.time(), speed_bps=0)
                    log(f"[DownloadManager] Cloud-only job {job_id} completed ({job['title']}).", level=LOGINFO)
                    return

            if not stream_url:
                self._update_job(job_id, status="failed", error="No direct download URL returned by provider")
                return

            # Step 2: Determine destination path
            dest_path = job.get("dest_path")
            if not dest_path:
                fname = _infer_filename(
                    preferred_filename,
                    job.get("release_name") or "",
                    stream_url,
                    job.get("title") or "video",
                    job.get("year"),
                    job.get("season"),
                    job.get("episode"),
                )
                dest_path = self._build_target_path(
                    job["dest_dir"],
                    job.get("media_type") or "movie",
                    job.get("title") or "Unknown",
                    job.get("year"),
                    job.get("season"),
                    job.get("episode"),
                    fname,
                )
                self._update_job(job_id, dest_path=dest_path)

            part_path = dest_path + ".part"
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)

            # Step 3: Streamed Resumable HTTP Download
            self._update_job(job_id, status="downloading", error=None)
            existing_bytes = os.path.getsize(part_path) if os.path.exists(part_path) else 0
            req_headers = {"User-Agent": "OracServer/1.5"}
            if existing_bytes > 0:
                req_headers["Range"] = f"bytes={existing_bytes}-"

            with requests.get(stream_url, headers=req_headers, stream=True, timeout=(20, 60), allow_redirects=True) as resp:
                if resp.status_code == 416 and existing_bytes > 0:
                    # Range not satisfiable -> restart cleanly
                    existing_bytes = 0
                    resp.close()
                    resp = requests.get(stream_url, headers={"User-Agent": "OracServer/1.5"}, stream=True, timeout=(20, 60), allow_redirects=True)

                if resp.status_code not in (200, 206):
                    self._update_job(job_id, status="failed", error=f"HTTP {resp.status_code} from CDN", speed_bps=0)
                    return

                if resp.status_code == 206:
                    file_mode = "ab"
                    content_len = int(resp.headers.get("Content-Length") or 0)
                    total_bytes = existing_bytes + content_len if content_len > 0 else int(job.get("total_bytes") or 0)
                else:
                    file_mode = "wb"
                    existing_bytes = 0
                    total_bytes = int(resp.headers.get("Content-Length") or 0)

                downloaded = existing_bytes
                self._update_job(job_id, total_bytes=total_bytes, downloaded_bytes=downloaded)

                last_tick = time.time()
                bytes_since_tick = 0
                speed_bps = 0.0
                chunk_size = 1024 * 1024  # 1 MB chunks

                with open(part_path, file_mode) as f:
                    for chunk in resp.iter_content(chunk_size=chunk_size):
                        interrupted = self._is_interrupted(job_id)
                        if interrupted:
                            f.flush()
                            f.close()
                            if interrupted == "cancelled":
                                try:
                                    if os.path.exists(part_path):
                                        os.remove(part_path)
                                except OSError:
                                    pass
                            self._update_job(job_id, status=interrupted, downloaded_bytes=downloaded, speed_bps=0)
                            return

                        if not chunk:
                            continue
                        f.write(chunk)
                        n = len(chunk)
                        downloaded += n
                        bytes_since_tick += n

                        now = time.time()
                        dt = now - last_tick
                        if dt >= 1.0:
                            speed_bps = bytes_since_tick / dt
                            self._live_stats[job_id] = {
                                "downloaded_bytes": downloaded,
                                "total_bytes": total_bytes,
                                "speed_bps": speed_bps,
                            }
                            self._update_job(job_id, downloaded_bytes=downloaded, total_bytes=total_bytes, speed_bps=speed_bps)
                            last_tick = now
                            bytes_since_tick = 0

            # Finalize atomically
            os.replace(part_path, dest_path)
            final_size = os.path.getsize(dest_path)
            self._update_job(
                job_id,
                status="completed",
                total_bytes=final_size,
                downloaded_bytes=final_size,
                speed_bps=0,
                completed_at=time.time(),
            )
            log(f"[DownloadManager] Completed job {job_id} -> {dest_path} ({final_size} bytes)", level=LOGINFO)

            # Optional: remove from Debrid cloud if user unchecked keep_in_cloud
            if not job.get("keep_in_cloud", 1) and cloud_id:
                self._try_remove_from_cloud(job["provider"], str(cloud_id), cfg)

            # Auto-index into Orac local_media_library so Liberator 2 immediately sees it
            self._auto_index_local_file(job, dest_path, final_size)

        except Exception as e:
            log(f"[DownloadManager] Job {job_id} error: {e}", level=LOGERROR)
            self._update_job(job_id, status="failed", error=str(e), speed_bps=0)
        finally:
            self._live_stats.pop(job_id, None)
            self._wake_event.set()

    def _try_remove_from_cloud(self, provider: str, cloud_id: str, cfg: Dict[str, Any]):
        svc = _service_key_from_provider(provider)
        if not svc:
            return
        try:
            from resources.lib.cloud_handler import delete_cloud_item
            delete_cloud_item(svc, cloud_id, cfg, file_type="folder")
            log(f"[DownloadManager] Removed cloud item {cloud_id} from {provider}.", level=LOGINFO)
        except Exception as e:
            log(f"[DownloadManager] Could not remove cloud item {cloud_id} from {provider}: {e}", level=LOGWARNING)

    def _auto_index_local_file(self, job: Dict[str, Any], dest_path: str, file_size: int):
        """Inserts the downloaded file into local_media_library immediately and triggers a watcher refresh."""
        try:
            media_info = inspect_media_file(dest_path) or {}
            mtime = os.path.getmtime(dest_path)
            mtype = "movie" if job.get("media_type") == "movie" else "episode"
            slot = str(job.get("folder_slot") or "1")
            with db_connect(self.config_db_path) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO local_media_library (
                        path, media_type, folder_slot, file_size, mtime,
                        parsed_title, parsed_year, season, episode,
                        tmdb_id, trakt_id, video_codec, audio_codec,
                        resolution, width, height, last_scanned
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        os.path.normpath(dest_path),
                        mtype,
                        slot,
                        file_size,
                        mtime,
                        job.get("title") or "",
                        job.get("year"),
                        job.get("season"),
                        job.get("episode"),
                        job.get("tmdb_id"),
                        None,
                        media_info.get("video_codec", ""),
                        media_info.get("audio_codec", ""),
                        media_info.get("resolution", ""),
                        media_info.get("width", 0),
                        media_info.get("height", 0),
                        time.time(),
                    ),
                )
                conn.commit()
            log(f"[DownloadManager] Auto-indexed {dest_path} into local_media_library.", level=LOGINFO)
            if self.local_library_watcher and hasattr(self.local_library_watcher, "trigger_scan"):
                self.local_library_watcher.trigger_scan()
        except Exception as e:
            log(f"[DownloadManager] Auto-index warning for {dest_path}: {e}", level=LOGWARNING)
