# -*- coding: utf-8 -*-
"""
memory_diagnostics.py
=====================
Lightweight runtime memory, thread, cache, and optional tracemalloc diagnostics
for Orac Server. Exposed via GET /api/debug/memory.
"""

from __future__ import annotations

import gc
import os
import re
import sys
import threading
import time
import tracemalloc
from collections import Counter, defaultdict
from typing import Any, Optional

_LARGE_CONTAINER_TYPES = (dict, list, set, tuple, str, bytes)
_MIN_LARGE_OBJECT_BYTES = 65536  # 64 KB shallow size
_THREAD_GROUP_RE = re.compile(r"[_-]\d+$")


def _get_process_memory_mb() -> dict[str, Any]:
    """Reads OS-level RSS/Working Set and private memory metrics in MB."""
    info: dict[str, Any] = {}
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                    ("PrivateUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.windll.psapi
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

            pmc = PROCESS_MEMORY_COUNTERS_EX()
            pmc.cb = ctypes.sizeof(pmc)
            if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                mb = 1024.0 * 1024.0
                info["working_set_mb"] = round(pmc.WorkingSetSize / mb, 2)
                info["peak_working_set_mb"] = round(pmc.PeakWorkingSetSize / mb, 2)
                info["private_mb"] = round(pmc.PrivateUsage / mb, 2)
                info["peak_private_mb"] = round(pmc.PeakPagefileUsage / mb, 2)
        except Exception as exc:
            info["error"] = str(exc)
    else:
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith(("VmRSS:", "VmHWM:", "VmSize:", "Threads:")):
                        parts = line.split()
                        if len(parts) >= 2:
                            key = parts[0].rstrip(":")
                            if key == "Threads":
                                info["proc_threads"] = int(parts[1])
                            else:
                                mb_val = round(int(parts[1]) / 1024.0, 2)
                                if key == "VmRSS":
                                    info["working_set_mb"] = mb_val
                                elif key == "VmHWM":
                                    info["peak_working_set_mb"] = mb_val
                                elif key == "VmSize":
                                    info["virtual_mb"] = mb_val
        except Exception as exc:
            info["error"] = str(exc)
    return info


def _get_thread_breakdown() -> dict[str, Any]:
    """Groups active Python threads by logical prefix."""
    threads = list(threading.enumerate())
    group_counts: dict[str, int] = defaultdict(int)
    details = []
    for t in threads:
        name = t.name or "unnamed"
        group = _THREAD_GROUP_RE.sub("", name) or name
        group_counts[group] += 1
        details.append({
            "name": name,
            "daemon": bool(t.daemon),
            "alive": bool(t.is_alive()),
        })
    sorted_groups = dict(sorted(group_counts.items(), key=lambda kv: (-kv[1], kv[0])))
    details.sort(key=lambda item: item["name"])
    return {
        "total": len(threads),
        "by_group": sorted_groups,
        "threads": details,
    }


def _get_cache_stats(app_state: Any) -> dict[str, Any]:
    """Inspects known Orac in-memory caches without side effects."""
    stats: dict[str, Any] = {}

    # 1. TVMaze client cache
    try:
        tvmaze = getattr(app_state, "tvmaze_client", None) if app_state is not None else None
        if tvmaze is None and "resources.lib.tvmaze_client" in sys.modules:
            tvmaze = getattr(sys.modules["resources.lib.tvmaze_client"], "_singleton_client", None)
        if tvmaze is not None:
            with tvmaze._cache_lock:
                ep_total = sum(
                    len(ep_map) for _, ep_map in tvmaze._episodes_cache.values()
                    if isinstance(ep_map, dict)
                )
                stats["tvmaze"] = {
                    "id_cache_entries": len(tvmaze._id_cache),
                    "episodes_cache_entries": len(tvmaze._episodes_cache),
                    "episodes_total_items": ep_total,
                }
        else:
            stats["tvmaze"] = {"initialized": False}
    except Exception as exc:
        stats["tvmaze"] = {"error": str(exc)}

    # 2. Recommendations engine cache
    try:
        rec_mod = sys.modules.get("resources.lib.recommendations_handler")
        engine = getattr(rec_mod, "_engine_instance", None) if rec_mod is not None else None
        if engine is not None:
            stats["recommendations"] = {
                "user_cache_entries": len(engine.cache),
                "runtime_cache_entries": len(engine.runtime_cache),
            }
        else:
            stats["recommendations"] = {"initialized": False}
    except Exception as exc:
        stats["recommendations"] = {"error": str(exc)}

    # 3. NextEpisodePrefetcher backoff map
    try:
        prefetcher = getattr(app_state, "nextep_prefetcher", None) if app_state is not None else None
        if prefetcher is not None and hasattr(prefetcher, "_no_match_backoff"):
            with prefetcher._status_lock:
                backoff_count = len(prefetcher._no_match_backoff)
            stats["prefetcher"] = {"no_match_backoff_entries": backoff_count}
        else:
            stats["prefetcher"] = {"initialized": False}
    except Exception as exc:
        stats["prefetcher"] = {"error": str(exc)}

    # 4. TorrentsDB short-TTL cache
    try:
        tdb_mod = sys.modules.get("resources.scrapers.torrentsdb")
        tdb_src = getattr(tdb_mod, "source", None) if tdb_mod is not None else None
        if tdb_src is not None and hasattr(tdb_src, "_response_cache"):
            with tdb_src._cache_lock:
                tdb_count = len(tdb_src._response_cache)
            stats["torrentsdb"] = {"response_cache_entries": tdb_count}
        else:
            stats["torrentsdb"] = {"initialized": False}
    except Exception as exc:
        stats["torrentsdb"] = {"error": str(exc)}

    # 5. Shared scraper thread pool
    try:
        tm_mod = sys.modules.get("resources.scrapers.thread_manager_opt")
        rm = getattr(tm_mod, "resource_manager", None) if tm_mod is not None else None
        if rm is not None:
            stats["scraper_pool"] = rm.get_stats()
        else:
            stats["scraper_pool"] = {"initialized": False}
    except Exception as exc:
        stats["scraper_pool"] = {"error": str(exc)}

    return stats


def _safe_preview(obj: Any) -> str:
    """Produces a short, safe preview string for a large container."""
    try:
        if isinstance(obj, dict):
            keys = []
            for i, k in enumerate(obj.keys()):
                if i >= 5:
                    break
                ks = repr(k)
                keys.append(ks[:40] + ("..." if len(ks) > 40 else ""))
            return "keys=[" + ", ".join(keys) + "]"
        if isinstance(obj, (list, tuple, set)):
            counts: Counter[str] = Counter()
            for i, item in enumerate(obj):
                if i >= 50:
                    break
                counts[type(item).__name__] += 1
            return "item_types=" + str(dict(counts.most_common(4)))
        if isinstance(obj, (str, bytes)):
            sample = repr(obj[:80])
            return sample[:100]
    except Exception:
        pass
    return ""


def _owner_hints(obj: Any, ignore_ids: set[int]) -> list[str]:
    """Best-effort short list of referrer type/module hints."""
    hints: list[str] = []
    referrers = None
    try:
        referrers = gc.get_referrers(obj)
        for ref in referrers:
            if id(ref) in ignore_ids:
                continue
            ref_type = type(ref).__name__
            if ref_type == "frame":
                continue
            if isinstance(ref, dict):
                name_val = ref.get("__name__")
                if isinstance(name_val, str) and name_val:
                    hints.append(f"module:{name_val}")
                else:
                    hints.append(f"dict(len={len(ref)})")
            else:
                mod = getattr(type(ref), "__module__", "")
                label = f"{mod}.{ref_type}" if mod else ref_type
                hints.append(label)
            if len(hints) >= 3:
                break
    except Exception:
        pass
    finally:
        del referrers
    return hints


def _get_heap_summary(top_n: int = 12) -> dict[str, Any]:
    """Summarizes Python heap objects by type and highlights large containers."""
    type_counts: dict[str, int] = defaultdict(int)
    type_bytes: dict[str, int] = defaultdict(int)
    large_candidates: list[tuple[int, Any]] = []

    current_frame = sys._getframe()
    ignore_ids = {
        id(type_counts),
        id(type_bytes),
        id(large_candidates),
        id(current_frame),
        id(current_frame.f_locals),
        id(globals()),
    }

    objects = gc.get_objects()
    ignore_ids.add(id(objects))
    total_objects = len(objects)
    mb = 1024.0 * 1024.0

    try:
        for obj in objects:
            oid = id(obj)
            if oid in ignore_ids:
                continue
            try:
                sz = sys.getsizeof(obj)
            except Exception:
                continue
            tname = type(obj).__name__
            type_counts[tname] += 1
            type_bytes[tname] += sz
            if sz >= _MIN_LARGE_OBJECT_BYTES and isinstance(obj, _LARGE_CONTAINER_TYPES):
                large_candidates.append((sz, obj))

        top_types = sorted(type_bytes.items(), key=lambda kv: kv[1], reverse=True)[:top_n]
        top_types_out = [
            {
                "type": tname,
                "count": type_counts[tname],
                "shallow_mb": round(total_b / mb, 3),
            }
            for tname, total_b in top_types
        ]

        large_candidates.sort(key=lambda item: item[0], reverse=True)
        large_out = []
        for sz, obj in large_candidates[: min(top_n, 10)]:
            try:
                obj_len = len(obj)
            except Exception:
                obj_len = None
            large_out.append({
                "type": type(obj).__name__,
                "len": obj_len,
                "shallow_mb": round(sz / mb, 3),
                "preview": _safe_preview(obj),
                "owner_hints": _owner_hints(obj, ignore_ids),
            })

        return {
            "total_tracked_objects": total_objects,
            "top_types_by_shallow_mb": top_types_out,
            "largest_containers": large_out,
        }
    finally:
        del large_candidates
        del objects
        del current_frame


def collect_memory_diagnostics(
    app_state: Any = None,
    run_gc: bool = False,
    tracemalloc_action: Optional[str] = None,
    top_n: int = 15,
) -> dict[str, Any]:
    """Builds a JSON-serializable snapshot of process memory, threads, caches, and heap."""
    top_n = max(1, min(int(top_n or 15), 50))

    if tracemalloc_action:
        action = str(tracemalloc_action).strip().lower()
        if action == "start":
            if not tracemalloc.is_tracing():
                tracemalloc.start(5)
        elif action == "stop":
            if tracemalloc.is_tracing():
                tracemalloc.stop()
        elif action == "reset":
            if tracemalloc.is_tracing():
                tracemalloc.clear_traces()

    mem_before = _get_process_memory_mb()
    gc_result = None
    if run_gc:
        collected = gc.collect()
        mem_after = _get_process_memory_mb()
        gc_result = {
            "collected_objects": collected,
            "before_mb": mem_before,
            "after_mb": mem_after,
        }
        process_mem = mem_after
    else:
        process_mem = mem_before

    tracemalloc_info: dict[str, Any] = {"active": tracemalloc.is_tracing()}
    if tracemalloc.is_tracing():
        mb = 1024.0 * 1024.0
        current_b, peak_b = tracemalloc.get_traced_memory()
        snap = tracemalloc.take_snapshot()
        stats = snap.statistics("lineno")[:top_n]
        allocs = []
        for stat in stats:
            frame = stat.traceback[0] if stat.traceback else None
            allocs.append({
                "file": frame.filename if frame else "<unknown>",
                "line": frame.lineno if frame else 0,
                "size_mb": round(stat.size / mb, 3),
                "count": stat.count,
            })
        tracemalloc_info["current_mb"] = round(current_b / mb, 3)
        tracemalloc_info["peak_mb"] = round(peak_b / mb, 3)
        tracemalloc_info["top_allocations"] = allocs
        del stats
        del snap

    report: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "pid": os.getpid(),
        "python_version": sys.version.split()[0],
        "process_memory_mb": process_mem,
        "threads": _get_thread_breakdown(),
        "caches": _get_cache_stats(app_state),
        "heap": _get_heap_summary(top_n=min(top_n, 15)),
        "tracemalloc": tracemalloc_info,
    }
    if gc_result is not None:
        report["gc_result"] = gc_result
    return report
