from resources.lib.media_inspector import inspect_media_file
import ctypes
import os
import re
import string
import subprocess
import sys
import time
import mimetypes
from typing import Optional, List, Dict, Any
from resources.lib.db_utils import db_connect
from resources.lib.log_utils import log, LOGERROR, LOGINFO, LOGWARNING
from resources.lib.config_handler import get_config_value, update_config_values

SUPPORTED_VIDEO_EXTENSIONS = (
    '.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.webm',
    '.m4v', '.ts', '.m2ts', '.strm', '.iso', '.mpg', '.mpeg'
)

VALID_SCAN_MODES = ("15m", "6h", "24h", "manual")
SCAN_MODE_SECONDS = {
    "15m": 900,
    "6h": 21600,
    "24h": 86400,
    "manual": None,
}
_DRIVE_TYPE_CACHE: Dict[str, Dict[str, Any]] = {}


def _to_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off", ""):
        return False
    return default


def _normalize_title(text: Any) -> str:
    """Normalize a title string by stripping accents/punctuation and collapsing spaces."""
    if not text:
        return ""
    if isinstance(text, dict):
        text = text.get("title") or text.get("name") or ""
    elif not isinstance(text, str):
        text = str(text)
    text = text.lower()
    text = re.sub(r'[\'\"’“”\.\-_:;,/\\&()\[\]{}]', ' ', text)
    return ' '.join(text.split())


def _extract_tokens(text: Any) -> List[str]:
    """Extract clean words/tokens from title for matching."""
    norm = _normalize_title(text)
    if not norm:
        return []
    # Remove common stop words for matching robustness
    tokens = [w for w in norm.split() if len(w) > 0 and w not in ('the', 'a', 'an', 'and', 'of', 'in', 'on', 'to')]
    return tokens if tokens else norm.split()


def get_local_folders_config(config_db_path: str) -> Dict[str, Dict[str, Any]]:
    """Fetches configuration for all 5 local folder slots from config.db."""
    folders: Dict[str, Dict[str, Any]] = {}
    for slot in range(1, 6):
        s = str(slot)
        display_name = get_config_value(f"local_folder.{s}.display_name", config_db_path, default=f"Folder {s}")
        movies_dir = get_config_value(f"local_folder.{s}.movies_directory", config_db_path, default="none")
        tv_shows_dir = get_config_value(f"local_folder.{s}.tv_shows_directory", config_db_path, default="none")
        is_platter = _to_bool(get_config_value(f"local_folder.{s}.is_platter", config_db_path, default="false"))
        platter_user_set = _to_bool(get_config_value(f"local_folder.{s}.platter_user_set", config_db_path, default="false"))
        default_mode = "6h" if is_platter else "15m"
        raw_mode = (get_config_value(f"local_folder.{s}.scan_mode", config_db_path, default=default_mode) or default_mode).strip().lower()
        scan_mode = raw_mode if raw_mode in VALID_SCAN_MODES else default_mode
        raw_last_scan = get_config_value(f"local_folder.{s}.last_scan_ts", config_db_path, default="0")
        try:
            last_scan_ts = float(raw_last_scan or 0.0)
        except (ValueError, TypeError):
            last_scan_ts = 0.0
        folders[s] = {
            "display_name": display_name or f"Folder {s}",
            "movies_directory": movies_dir or "none",
            "tv_shows_directory": tv_shows_dir or "none",
            "is_platter": is_platter,
            "platter_user_set": platter_user_set,
            "scan_mode": scan_mode,
            "last_scan_ts": last_scan_ts,
        }
    return folders


def save_local_folder_config(config_db_path: str, folder_id: Any, data: Dict[str, Any]) -> bool:
    """Saves configuration for a specific folder slot (1-5) into config.db."""
    slot = str(folder_id).lower().replace("folder", "").strip()
    if slot not in ("1", "2", "3", "4", "5"):
        return False
    prev_is_platter = _to_bool(get_config_value(f"local_folder.{slot}.is_platter", config_db_path, default="false"))
    updates: Dict[str, str] = {}
    if "display_name" in data:
        updates[f"local_folder.{slot}.display_name"] = str(data["display_name"] or "").strip() or f"Folder {slot}"
    if "movies_directory" in data:
        val = str(data["movies_directory"] or "").strip()
        updates[f"local_folder.{slot}.movies_directory"] = val or "none"
    if "tv_shows_directory" in data:
        val = str(data["tv_shows_directory"] or "").strip()
        updates[f"local_folder.{slot}.tv_shows_directory"] = val or "none"

    new_is_platter = prev_is_platter
    if "is_platter" in data:
        new_is_platter = _to_bool(data["is_platter"], default=False)
        updates[f"local_folder.{slot}.is_platter"] = "true" if new_is_platter else "false"
    if "platter_user_set" in data:
        updates[f"local_folder.{slot}.platter_user_set"] = "true" if _to_bool(data["platter_user_set"]) else "false"

    explicit_mode = str(data.get("scan_mode") or "").strip().lower()
    if not prev_is_platter and new_is_platter and explicit_mode not in ("manual", "24h"):
        updates[f"local_folder.{slot}.scan_mode"] = "6h"
    elif explicit_mode in VALID_SCAN_MODES:
        updates[f"local_folder.{slot}.scan_mode"] = explicit_mode
    elif prev_is_platter and not new_is_platter and "scan_mode" not in data:
        cur_mode = (get_config_value(f"local_folder.{slot}.scan_mode", config_db_path, default="6h") or "6h").strip().lower()
        if cur_mode == "6h":
            updates[f"local_folder.{slot}.scan_mode"] = "15m"

    if updates:
        update_config_values(updates, config_db_path)
    return True


def get_platter_folder_slots(config_db_path: str) -> set:
    """Returns set of slot IDs ('1'..'5') configured as Platter / Sleeping Drives."""
    if not config_db_path:
        return set()
    cfg = get_local_folders_config(config_db_path)
    return {slot for slot, info in cfg.items() if info.get("is_platter")}


def is_path_on_platter_slot(file_path: str, config_db_path: str) -> bool:
    """Returns True if file_path resides under any local folder slot marked as a platter drive."""
    if not file_path or not config_db_path:
        return False
    norm_file = os.path.normcase(os.path.normpath(file_path))
    cfg = get_local_folders_config(config_db_path)
    for info in cfg.values():
        if not info.get("is_platter"):
            continue
        for key in ("movies_directory", "tv_shows_directory"):
            base = info.get(key) or "none"
            if base.lower() in ("none", "empty_setting", ""):
                continue
            norm_base = os.path.normcase(os.path.normpath(base))
            if norm_file == norm_base or norm_file.startswith(norm_base.rstrip("\\/") + os.sep):
                return True
    return False


def get_slot_scan_interval_seconds(folder_cfg: Dict[str, Any], default_standard_interval: int = 900) -> Optional[int]:
    """Returns background scan interval in seconds for a folder slot, or None for manual-only."""
    mode = str(folder_cfg.get("scan_mode") or "").strip().lower()
    if mode in SCAN_MODE_SECONDS:
        if mode == "15m" and not folder_cfg.get("is_platter") and default_standard_interval:
            return int(default_standard_interval)
        return SCAN_MODE_SECONDS[mode]
    return 21600 if folder_cfg.get("is_platter") else int(default_standard_interval or 900)


def _detect_windows_drive(clean_path: str) -> Dict[str, Any]:
    if clean_path.startswith("\\\\"):
        parts = [p for p in clean_path.lstrip("\\").split("\\") if p]
        unc_prefix = "\\\\".join(parts[:2]).lower()
        cache_key = f"win:unc:{unc_prefix}"
        cached = _DRIVE_TYPE_CACHE.get(cache_key)
        if cached:
            return dict(cached)
        res = {"drive_type": "network", "label": "Network Share", "suggested_platter": False}
        _DRIVE_TYPE_CACHE[cache_key] = res
        return dict(res)

    drive_match = re.match(r'^([a-zA-Z]):', clean_path)
    if not drive_match:
        return {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}

    letter = drive_match.group(1).upper()
    cache_key = f"win:drive:{letter}"
    cached = _DRIVE_TYPE_CACHE.get(cache_key)
    if cached:
        return dict(cached)

    k32 = ctypes.windll.kernel32
    drive_type_code = k32.GetDriveTypeW(f"{letter}:\\")
    if drive_type_code == 4:  # DRIVE_REMOTE
        res = {"drive_type": "network", "label": "Network Share", "suggested_platter": False}
        _DRIVE_TYPE_CACHE[cache_key] = res
        return dict(res)

    class _STORAGE_PROPERTY_QUERY(ctypes.Structure):
        _fields_ = [
            ("PropertyId", ctypes.c_uint32),
            ("QueryType", ctypes.c_uint32),
            ("AdditionalParameters", ctypes.c_byte * 1),
        ]

    class _DEVICE_SEEK_PENALTY_DESCRIPTOR(ctypes.Structure):
        _fields_ = [
            ("Version", ctypes.c_uint32),
            ("Size", ctypes.c_uint32),
            ("IncursSeekPenalty", ctypes.c_ubyte),
        ]

    res = {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}
    handle = k32.CreateFileW(f"\\\\.\\{letter}:", 0, 3, None, 3, 0, None)
    invalid_handle = ctypes.c_void_p(-1).value
    if handle and handle != invalid_handle:
        try:
            query = _STORAGE_PROPERTY_QUERY(7, 0)  # StorageDeviceSeekPenaltyProperty
            out = _DEVICE_SEEK_PENALTY_DESCRIPTOR()
            returned = ctypes.c_uint32(0)
            ok = k32.DeviceIoControl(
                handle,
                0x2D1400,  # IOCTL_STORAGE_QUERY_PROPERTY
                ctypes.byref(query),
                ctypes.sizeof(query),
                ctypes.byref(out),
                ctypes.sizeof(out),
                ctypes.byref(returned),
                None,
            )
            if ok:
                if bool(out.IncursSeekPenalty):
                    res = {"drive_type": "hdd", "label": "Platter HDD", "suggested_platter": True}
                else:
                    res = {"drive_type": "ssd", "label": "SSD", "suggested_platter": False}
        finally:
            k32.CloseHandle(handle)

    _DRIVE_TYPE_CACHE[cache_key] = res
    return dict(res)


def _detect_linux_drive(clean_path: str) -> Dict[str, Any]:
    abs_path = os.path.abspath(clean_path)
    best_mount = None
    best_dev = ""
    best_fs = ""
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                dev, mnt, fstype = parts[0], parts[1].replace("\\040", " "), parts[2]
                if abs_path == mnt or abs_path.startswith(mnt.rstrip("/") + "/") or mnt == "/":
                    if best_mount is None or len(mnt) > len(best_mount):
                        best_mount, best_dev, best_fs = mnt, dev, fstype
    except OSError:
        return {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}

    if best_mount is None:
        return {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}

    cache_key = f"linux:{best_mount}:{best_dev}"
    cached = _DRIVE_TYPE_CACHE.get(cache_key)
    if cached:
        return dict(cached)

    res = {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}
    if best_fs.lower() in ("cifs", "smb3", "nfs", "nfs4", "sshfs", "fuse.sshfs", "davfs"):
        res = {"drive_type": "network", "label": "Network Share", "suggested_platter": False}
    elif best_dev.startswith("/dev/"):
        dev_name = os.path.basename(best_dev)
        if dev_name.startswith(("nvme", "mmcblk")):
            base_dev = re.sub(r'p\d+$', '', dev_name)
        else:
            base_dev = re.sub(r'\d+$', '', dev_name)
        rot_path = f"/sys/block/{base_dev}/queue/rotational"
        try:
            with open(rot_path, "r", encoding="utf-8") as rfh:
                val = rfh.read().strip()
            if val == "1":
                res = {"drive_type": "hdd", "label": "Platter HDD", "suggested_platter": True}
            elif val == "0":
                res = {"drive_type": "ssd", "label": "SSD", "suggested_platter": False}
        except OSError:
            pass

    _DRIVE_TYPE_CACHE[cache_key] = res
    return dict(res)


def _detect_darwin_drive(clean_path: str) -> Dict[str, Any]:
    abs_path = os.path.abspath(clean_path)
    cache_key = f"darwin:{abs_path}"
    cached = _DRIVE_TYPE_CACHE.get(cache_key)
    if cached:
        return dict(cached)
    res = {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}
    try:
        proc = subprocess.run(
            ["diskutil", "info", abs_path],
            capture_output=True,
            text=True,
            timeout=3,
        )
        out = proc.stdout or ""
        if re.search(r"Solid State:\s*Yes", out, re.IGNORECASE):
            res = {"drive_type": "ssd", "label": "SSD", "suggested_platter": False}
        elif re.search(r"Solid State:\s*No", out, re.IGNORECASE):
            res = {"drive_type": "hdd", "label": "Platter HDD", "suggested_platter": True}
    except Exception:
        pass
    _DRIVE_TYPE_CACHE[cache_key] = res
    return dict(res)


def detect_drive_type(path: Optional[str]) -> Dict[str, Any]:
    """Detects whether path resides on an HDD, SSD, network share, or unknown device without spinning up disks."""
    clean = (path or "").strip()
    if not clean or clean.lower() in ("none", "empty_setting"):
        return {"drive_type": "unknown", "label": "Not Configured", "suggested_platter": False}
    try:
        if os.name == "nt":
            return _detect_windows_drive(clean)
        if sys.platform.startswith("linux"):
            return _detect_linux_drive(clean)
        if sys.platform == "darwin":
            return _detect_darwin_drive(clean)
    except Exception as exc:
        log(f"[Orac] Drive type detection error for '{clean}': {exc}", LOGWARNING)
    return {"drive_type": "unknown", "label": "Unknown", "suggested_platter": False}


def detect_slot_drive_type(folder_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Detects drive type for a local folder slot using movies_directory then tv_shows_directory."""
    for key in ("movies_directory", "tv_shows_directory"):
        val = (folder_cfg.get(key) or "").strip()
        if val and val.lower() not in ("none", "empty_setting"):
            return detect_drive_type(val)
    return {"drive_type": "unknown", "label": "Not Configured", "suggested_platter": False}


def prepare_local_file(file_path: str, config_db_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Wakes a sleeping drive and warms the OS page cache by reading the first 64 KB
    and last 64 KB of the target video file. Prunes stale DB rows if FileNotFoundError.
    """
    t0 = time.monotonic()
    ext = os.path.splitext(file_path)[-1].lower()
    if ext not in SUPPORTED_VIDEO_EXTENSIONS:
        return {
            "ready": False,
            "exists": False,
            "permitted": False,
            "error": "File format not permitted",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    try:
        with open(file_path, "rb") as fh:
            fh.read(65536)
            file_size = os.fstat(fh.fileno()).st_size
            if file_size > 131072:
                fh.seek(max(0, file_size - 65536))
                fh.read(65536)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ready": True,
            "exists": True,
            "permitted": True,
            "size": file_size,
            "elapsed_ms": elapsed_ms,
        }
    except FileNotFoundError:
        if config_db_path and os.path.isfile(config_db_path):
            try:
                norm = os.path.normpath(file_path)
                with db_connect(config_db_path) as conn:
                    conn.execute(
                        "DELETE FROM local_media_library WHERE path = ? OR path = ?",
                        (file_path, norm),
                    )
                    conn.commit()
            except Exception as db_exc:
                log(f"[Orac] Failed to prune missing local file row '{file_path}': {db_exc}", LOGWARNING)
        return {
            "ready": False,
            "exists": False,
            "permitted": True,
            "error": "Media file not found",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    except OSError as exc:
        return {
            "ready": False,
            "exists": False,
            "permitted": True,
            "error": str(exc),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }


def browse_system_dir(path: Optional[str] = None) -> Dict[str, Any]:
    """
    Lists system drives or directories inside the specified path.
    Supports local drives and UNC network paths on Windows.
    """
    clean_path = (path or "").strip()
    
    # Root level (no path specified): enumerate system drives on Windows, or root on Unix
    if not clean_path:
        if os.name == "nt":
            drives = []
            for letter in string.ascii_uppercase:
                drive_root = f"{letter}:\\"
                try:
                    if os.path.exists(drive_root):
                        drives.append({
                            "name": f"Local Disk ({letter}:)",
                            "path": drive_root,
                            "is_dir": True,
                            "is_drive": True
                        })
                except Exception:
                    pass
            return {
                "success": True,
                "current_path": "",
                "parent_path": "",
                "directories": drives,
                "drives": drives
            }
        else:
            clean_path = "/"

    # Normalize the path
    norm_path = os.path.normpath(clean_path)
    # Ensure Windows drive roots have trailing slash
    if re.match(r'^[a-zA-Z]:$', norm_path):
        norm_path += "\\"

    if not os.path.exists(norm_path):
        return {
            "success": False,
            "error": f"Path does not exist: {norm_path}",
            "current_path": norm_path,
            "parent_path": "",
            "directories": []
        }

    if not os.path.isdir(norm_path):
        return {
            "success": False,
            "error": f"Path is not a directory: {norm_path}",
            "current_path": norm_path,
            "parent_path": "",
            "directories": []
        }

    # Determine parent path
    parent_path = os.path.dirname(norm_path)
    if parent_path == norm_path or not parent_path or re.match(r'^[a-zA-Z]:\\?$', norm_path):
        parent_path = ""

    directories = []
    try:
        with os.scandir(norm_path) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        name = entry.name
                        # Skip system and hidden metadata directories
                        if name.startswith('$') or name in ("System Volume Information", ".git", ".cache", "AppData"):
                            continue
                        directories.append({
                            "name": name,
                            "path": entry.path,
                            "is_dir": True,
                            "is_drive": False
                        })
                except (PermissionError, OSError):
                    continue
    except (PermissionError, OSError) as e:
        return {
            "success": False,
            "error": f"Access denied: {e}",
            "current_path": norm_path,
            "parent_path": parent_path,
            "directories": []
        }

    directories.sort(key=lambda x: x["name"].lower())

    return {
        "success": True,
        "current_path": norm_path,
        "parent_path": parent_path,
        "directories": directories
    }


def scan_local_media_folders(
    config_db_path: str,
    folder_id: Optional[str] = None,
    media_type: str = "movie",
    title: str = "",
    year: Optional[Any] = None,
    season: Optional[Any] = None,
    episode: Optional[Any] = None,
    aliases: Optional[List[Any]] = None
) -> List[Dict[str, Any]]:
    """
    Scans configured Orac local media folders for video files matching the requested movie or episode.
    Returns a list of matching file records with paths and sizes.
    """
    if not title:
        return []

    def _to_int(val):
        if val is None or val == "" or str(val).lower() == "none":
            return None
        try:
            return int(val)
        except (ValueError, TypeError):
            return None

    year_int = _to_int(year)
    season_int = _to_int(season)
    episode_int = _to_int(episode)

    target_slots = []
    if folder_id:
        slot = str(folder_id).lower().replace("folder", "").strip()
        if slot in ("1", "2", "3", "4", "5"):
            target_slots.append(slot)
    if not target_slots:
        target_slots = ["1", "2", "3", "4", "5"]

    # Collect configured slots without hitting disk (is_dir checks are deferred until fallback walk)
    folders_cfg = get_local_folders_config(config_db_path)
    platter_slots = {slot for slot in target_slots if folders_cfg.get(slot, {}).get("is_platter")}
    dir_key_suffix = "movies_directory" if media_type == "movie" else "tv_shows_directory"
    configured_dirs: List[tuple] = []
    for slot in target_slots:
        dir_val = folders_cfg.get(slot, {}).get(dir_key_suffix, "none")
        if dir_val and dir_val.lower() not in ("none", "empty_setting", ""):
            configured_dirs.append((slot, os.path.normpath(dir_val)))

    if not configured_dirs:
        return []

    title_tokens = _extract_tokens(title)
    if not title_tokens:
        return []

    # Prepare alias tokens
    alias_token_sets = []
    if aliases:
        for alias in aliases:
            if isinstance(alias, dict):
                alias_str = alias.get("title") or alias.get("name") or ""
            else:
                alias_str = str(alias) if alias is not None else ""
            if alias_str:
                a_tokens = _extract_tokens(alias_str)
                if a_tokens:
                    alias_token_sets.append(a_tokens)
    results = []
    seen_paths = set()
    target_slot_set = set(target_slots)

    # Fast-path: Match in SQLite FIRST before any filesystem stat calls
    if config_db_path and os.path.isfile(config_db_path):
        try:
            with db_connect(config_db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='local_media_library'")
                if cursor.fetchone():
                    if media_type == "movie":
                        cursor.execute("""
                            SELECT path, folder_slot, file_size, parsed_title, parsed_year,
                                   video_codec, audio_codec, resolution, width, height
                            FROM local_media_library
                            WHERE media_type = 'movie'
                        """)
                        for r_path, r_slot, r_size, r_title, r_year, r_vcodec, r_acodec, r_res, r_w, r_h in cursor.fetchall():
                            slot_str = str(r_slot)
                            if slot_str not in target_slot_set:
                                continue
                            if year_int and r_year and abs(r_year - year_int) > 1:
                                continue
                            r_tokens = _extract_tokens(f"{r_title} {os.path.basename(r_path)}")
                            if not (_match_tokens(r_tokens, title_tokens) or any(_match_tokens(r_tokens, a) for a in alias_token_sets)):
                                continue
                            slot_is_platter = slot_str in platter_slots
                            if not slot_is_platter and not os.path.isfile(r_path):
                                continue
                            if r_path not in seen_paths:
                                seen_paths.add(r_path)
                                rec = {
                                    "name": os.path.basename(r_path),
                                    "path": r_path,
                                    "size": r_size or 0,
                                    "size_gb": round((r_size or 0) / (1024 ** 3), 2),
                                    "slot": f"folder{slot_str}",
                                    "folder_slot": slot_str,
                                    "is_platter": slot_is_platter,
                                    "quality": r_res or "SD",
                                    "video_codec": r_vcodec or "",
                                    "audio_codec": r_acodec or "",
                                    "width": r_w or 0,
                                    "height": r_h or 0,
                                }
                                parts = [p for p in (rec["quality"], rec["video_codec"], rec["audio_codec"]) if p and p != "SD"]
                                rec["extraInfo"] = " | ".join(parts)
                                results.append(rec)
                    else:
                        if season_int is not None and episode_int is not None:
                            cursor.execute("""
                                SELECT path, folder_slot, file_size, parsed_title, parsed_year,
                                       video_codec, audio_codec, resolution, width, height
                                FROM local_media_library
                                WHERE media_type IN ('show', 'episode') AND season = ? AND episode = ?
                            """, (season_int, episode_int))
                            for r_path, r_slot, r_size, r_title, r_year, r_vcodec, r_acodec, r_res, r_w, r_h in cursor.fetchall():
                                slot_str = str(r_slot)
                                if slot_str not in target_slot_set:
                                    continue
                                r_tokens = _extract_tokens(f"{r_title} {os.path.basename(r_path)}")
                                if not (_match_tokens(r_tokens, title_tokens) or any(_match_tokens(r_tokens, a) for a in alias_token_sets)):
                                    continue
                                slot_is_platter = slot_str in platter_slots
                                if not slot_is_platter and not os.path.isfile(r_path):
                                    continue
                                if r_path not in seen_paths:
                                    seen_paths.add(r_path)
                                    rec = {
                                        "name": os.path.basename(r_path),
                                        "path": r_path,
                                        "size": r_size or 0,
                                        "size_gb": round((r_size or 0) / (1024 ** 3), 2),
                                        "slot": f"folder{slot_str}",
                                        "folder_slot": slot_str,
                                        "is_platter": slot_is_platter,
                                        "quality": r_res or "SD",
                                        "video_codec": r_vcodec or "",
                                        "audio_codec": r_acodec or "",
                                        "width": r_w or 0,
                                        "height": r_h or 0,
                                    }
                                    parts = [p for p in (rec["quality"], rec["video_codec"], rec["audio_codec"]) if p and p != "SD"]
                                    rec["extraInfo"] = " | ".join(parts)
                                    results.append(rec)
        except Exception as e:
            log(f"[Orac] Error querying local_media_library table: {e}", LOGWARNING)

    if results:
        return results

    # Live filesystem walk fallback ONLY for non-platter slots
    scan_targets = [
        (slot, norm_dir)
        for slot, norm_dir in configured_dirs
        if slot not in platter_slots and os.path.isdir(norm_dir)
    ]
    for slot, base_dir in scan_targets:
        try:
            if media_type == "movie":
                _scan_movie_dir(
                    base_dir=base_dir,
                    slot=slot,
                    title_tokens=title_tokens,
                    alias_token_sets=alias_token_sets,
                    year=year_int,
                    results=results,
                    seen_paths=seen_paths
                )
            else:
                _scan_tv_dir(
                    base_dir=base_dir,
                    slot=slot,
                    title_tokens=title_tokens,
                    alias_token_sets=alias_token_sets,
                    season=season_int,
                    episode=episode_int,
                    results=results,
                    seen_paths=seen_paths
                )
        except Exception as e:
            log(f"[Orac] Error scanning local folder {slot} ({base_dir}): {e}", LOGERROR)

    return results


def _match_tokens(name_tokens: List[str], required_tokens: List[str]) -> bool:
    """Checks if all required tokens appear in name_tokens in sequence or set."""
    if not required_tokens:
        return False
    name_set = set(name_tokens)
    return all(tok in name_set for tok in required_tokens)


def _build_file_record(fname: str, full_path: str, slot: str) -> Dict[str, Any]:
    try:
        size_bytes = os.path.getsize(full_path)
    except OSError:
        size_bytes = 0

    record = {
        "name": fname,
        "path": full_path,
        "size": size_bytes,
        "size_gb": round(size_bytes / (1024 ** 3), 2),
        "slot": f"folder{slot}",
        "folder_slot": slot
    }
    try:
        media_info = inspect_media_file(full_path)
        if media_info:
            if media_info.get("quality"):
                record["quality"] = media_info["quality"]
            if media_info.get("width"):
                record["width"] = media_info["width"]
            if media_info.get("height"):
                record["height"] = media_info["height"]
            if media_info.get("video_codec"):
                record["video_codec"] = media_info["video_codec"]
            if media_info.get("audio_codec"):
                record["audio_codec"] = media_info["audio_codec"]
            if media_info.get("extraInfo"):
                record["extraInfo"] = media_info["extraInfo"]
    except Exception:
        pass
    return record


def _scan_movie_dir(
    base_dir: str,
    slot: str,
    title_tokens: List[str],
    alias_token_sets: List[List[str]],
    year: Optional[int],
    results: List[Dict[str, Any]],
    seen_paths: set
):
    """Walks the movie directory searching for matching video files."""
    for root, dirs, files in os.walk(base_dir, followlinks=False):
        # Check files in current directory
        for fname in files:
            ext = os.path.splitext(fname)[-1].lower()
            if ext not in SUPPORTED_VIDEO_EXTENSIONS:
                continue

            full_path = os.path.join(root, fname)
            if full_path in seen_paths:
                continue

            file_norm = _normalize_title(fname)
            file_tokens = _extract_tokens(fname)
            parent_norm = _normalize_title(os.path.basename(root))
            parent_tokens = _extract_tokens(os.path.basename(root))

            combined_tokens = file_tokens + parent_tokens

            # Title match check
            matched = _match_tokens(combined_tokens, title_tokens)
            if not matched:
                for a_tokens in alias_token_sets:
                    if _match_tokens(combined_tokens, a_tokens):
                        matched = True
                        break

            if not matched:
                continue

            # Year check if specified
            if year:
                try:
                    y_int = int(year)
                except (ValueError, TypeError):
                    y_int = None
                if y_int:
                    years_found = [int(y) for y in re.findall(r'\b(19\d\d|20\d\d)\b', f"{fname} {os.path.basename(root)}")]
                    if years_found:
                        if not any(abs(y - y_int) <= 1 for y in years_found):
                            continue
            seen_paths.add(full_path)
            results.append(_build_file_record(fname, full_path, slot))


def _scan_tv_dir(
    base_dir: str,
    slot: str,
    title_tokens: List[str],
    alias_token_sets: List[List[str]],
    season: Optional[int],
    episode: Optional[int],
    results: List[Dict[str, Any]],
    seen_paths: set
):
    """Walks the TV directory searching for matching episode video files."""
    if season is None or episode is None:
        return

    # Season and episode pattern regex
    # Matches S01E02, 1x02, S1E2, Ep02, Episode 02, etc.
    try:
        s_num = int(season)
        e_num = int(episode)
    except (ValueError, TypeError):
        return
    ep_pattern = re.compile(
        rf'(?:s0*{s_num}[\.\-_ ]*e0*{e_num}\b|\b{s_num}x0*{e_num}\b|\bs0*{s_num}[\.\-_ ]*ep0*{e_num}\b)',
        re.IGNORECASE
    )

    for root, dirs, files in os.walk(base_dir, followlinks=False):
        for fname in files:
            ext = os.path.splitext(fname)[-1].lower()
            if ext not in SUPPORTED_VIDEO_EXTENSIONS:
                continue

            full_path = os.path.join(root, fname)
            if full_path in seen_paths:
                continue

            # Check season & episode match
            if not ep_pattern.search(fname):
                continue

            # Check show title in file name or directory ancestors
            rel_path = os.path.relpath(full_path, base_dir)
            path_tokens = _extract_tokens(rel_path)

            matched = _match_tokens(path_tokens, title_tokens)
            if not matched:
                for a_tokens in alias_token_sets:
                    if _match_tokens(path_tokens, a_tokens):
                        matched = True
                        break

            if not matched:
                continue

            seen_paths.add(full_path)
            results.append(_build_file_record(fname, full_path, slot))
