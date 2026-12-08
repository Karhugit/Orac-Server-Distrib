# -*- coding: utf-8 -*-
"""Unified cloud storage & account info handler for all Orac-supported Debrid/Usenet services."""
from concurrent.futures import ThreadPoolExecutor
import re
from urllib.parse import quote
import requests
from resources.lib.config_handler import get_all_config, get_config_value
from resources.lib.log_utils import LOGERROR, LOGWARNING, log

USER_AGENT = "Liberator-Orac"
TIMEOUT = 20

VIDEO_EXTENSIONS = (
    ".mkv", ".mp4", ".avi", ".mov", ".wmv", ".m4v", ".ts", ".m2ts",
    ".mpg", ".mpeg", ".flv", ".webm", ".ogm", ".vob", ".divx", ".xvid",
)


def _is_video(filename):
    if not filename:
        return False
    low = str(filename).lower().replace(".lnk", "")
    return low.endswith(VIDEO_EXTENSIONS)


def _clean_tok(val):
    if not val or val == "empty_setting":
        return None
    return str(val).strip() or None


def _get_token(key, config_db_path):
    return _clean_tok(get_config_value(key, config_db_path))


def get_configured_services(config_db_path):
    """Returns metadata for every Debrid/Usenet service configured on Orac Server."""
    cfg = get_all_config(config_db_path) if config_db_path else {}
    specs = [
        ("realdebrid", "Real-Debrid", "realdebrid", "rd.token", "rd.enabled", True, True, True),
        ("premiumize", "Premiumize.me", "premiumize", "pm.token", "pm.enabled", True, True, True),
        ("torbox", "TorBox", "torbox", "tb.token", "tb.enabled", True, False, True),
        ("alldebrid", "AllDebrid", "alldebrid", "ad.token", "ad.enabled", True, False, True),
        ("offcloud", "Offcloud", "offcloud", "oc.token", "oc.enabled", True, False, True),
        ("easydebrid", "EasyDebrid", "easydebrid", "ed.token", "ed.enabled", False, False, True),
        ("easynews", "Easynews", "easynews", "easynews_user", "provider.easynews", False, False, True),
    ]
    services = []
    for svc_id, name, icon, tok_key, en_key, has_cloud, has_history, has_account in specs:
        tok = _clean_tok(cfg.get(tok_key))
        if svc_id == "easynews":
            pwd = _clean_tok(cfg.get("easynews_password"))
            configured = bool(tok and pwd)
        else:
            configured = bool(tok)
        enabled = configured and cfg.get(en_key, "true").lower() in ("true", "1")
        if configured:
            services.append({
                "id": svc_id,
                "name": name,
                "icon": icon,
                "configured": True,
                "enabled": enabled,
                "has_cloud": has_cloud,
                "has_history": has_history,
                "has_account": has_account,
            })
    return services


# =====================================================================
# REAL-DEBRID
# =====================================================================

def rd_cloud(config_db_path):
    tok = _get_token("rd.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Real-Debrid not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        resp = requests.get("https://api.real-debrid.com/rest/1.0/torrents?limit=500", headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        raw = resp.json() if isinstance(resp.json(), list) else []
        items = [
            {
                "id": str(i.get("id", "")),
                "name": i.get("filename") or "Folder",
                "size": i.get("bytes") or 0,
                "type": "folder",
                "added": i.get("added") or "",
            }
            for i in raw
            if i.get("status") == "downloaded"
        ]
        return 200, {"status": "success", "items": items}
    except Exception as exc:
        log(f"[Cloud:RD] Error fetching torrents: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def rd_cloud_folder(folder_id, config_db_path):
    tok = _get_token("rd.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Real-Debrid not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        resp = requests.get(f"https://api.real-debrid.com/rest/1.0/torrents/info/{folder_id}", headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        data = resp.json() or {}
        selected_files = [f for f in (data.get("files") or []) if f.get("selected") == 1]
        links = data.get("links") or []
        items = []
        for idx, fobj in enumerate(selected_files):
            path = fobj.get("path") or ""
            if not _is_video(path):
                continue
            link = links[idx] if idx < len(links) else ""
            if not link:
                continue
            name = path.rsplit("/", 1)[-1] if "/" in path else path
            items.append({
                "id": str(fobj.get("id", idx)),
                "name": name,
                "size": fobj.get("bytes") or 0,
                "link": link,
                "type": "file",
                "needs_unrestrict": True,
            })
        items.sort(key=lambda x: x["name"].lower())
        return 200, {"status": "success", "items": items}
    except Exception as exc:
        log(f"[Cloud:RD] Error browsing folder {folder_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def rd_downloads(config_db_path):
    tok = _get_token("rd.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Real-Debrid not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        resp = requests.get("https://api.real-debrid.com/rest/1.0/downloads?limit=500", headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        raw = resp.json() if isinstance(resp.json(), list) else []
        items = []
        for i in raw:
            dl = i.get("download") or ""
            fname = i.get("filename") or ""
            if not (_is_video(fname) or _is_video(dl)):
                continue
            items.append({
                "id": str(i.get("id", "")),
                "name": fname or dl.rsplit("/", 1)[-1],
                "size": i.get("filesize") or 0,
                "date": str(i.get("generated") or "")[:10],
                "link": dl,
                "type": "download",
                "needs_unrestrict": False,
            })
        return 200, {"status": "success", "items": items}
    except Exception as exc:
        log(f"[Cloud:RD] Error fetching downloads: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def rd_unrestrict(link, config_db_path):
    tok = _get_token("rd.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Real-Debrid not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        resp = requests.post("https://api.real-debrid.com/rest/1.0/unrestrict/link", data={"link": link}, headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        data = resp.json() or {}
        url = data.get("download")
        if not url:
            return 400, {"status": "error", "message": "Failed to unrestrict link"}
        return 200, {"status": "success", "url": url}
    except Exception as exc:
        log(f"[Cloud:RD] Error unrestricting link: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def rd_delete(item_id, item_type, config_db_path):
    tok = _get_token("rd.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Real-Debrid not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        endpoint = "downloads/delete" if item_type == "download" else "torrents/delete"
        resp = requests.delete(f"https://api.real-debrid.com/rest/1.0/{endpoint}/{item_id}", headers=headers, timeout=TIMEOUT)
        if resp.status_code in (200, 204):
            return 200, {"status": "success"}
        return resp.status_code, {"status": "error", "message": resp.text}
    except Exception as exc:
        log(f"[Cloud:RD] Error deleting {item_type} {item_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def rd_account_info(config_db_path):
    tok = _get_token("rd.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Real-Debrid not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        resp = requests.get("https://api.real-debrid.com/rest/1.0/user", headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        return 200, {"status": "success", "data": resp.json()}
    except Exception as exc:
        log(f"[Cloud:RD] Error fetching account info: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


# =====================================================================
# TORBOX
# =====================================================================

def tb_cloud(config_db_path):
    tok = _get_token("tb.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "TorBox not authorised"}
    headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}

    def _fetch(kind):
        ep = "torrents/mylist" if kind == "torrent" else "usenet/mylist"
        try:
            r = requests.get(f"https://api.torbox.app/v1/api/{ep}", headers=headers, timeout=TIMEOUT)
            if r.status_code == 200:
                data = r.json().get("data") or []
                return [
                    {
                        "id": str(i.get("id", "")),
                        "name": i.get("name") or "Folder",
                        "size": i.get("size") or 0,
                        "type": "folder",
                        "media_type": kind,
                        "updated_at": i.get("updated_at") or "",
                    }
                    for i in data
                    if i.get("download_finished")
                ]
        except Exception as err:
            log(f"[Cloud:TorBox] Error fetching {ep}: {err}", level=LOGWARNING)
        return []

    with ThreadPoolExecutor(max_workers=2) as ex:
        t_items, u_items = list(ex.map(_fetch, ("torrent", "usenet")))
    items = t_items + u_items
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return 200, {"status": "success", "items": items}


def tb_cloud_folder(folder_id, media_type, config_db_path):
    tok = _get_token("tb.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "TorBox not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        ep = "usenet/mylist" if media_type == "usenet" else "torrents/mylist"
        resp = requests.get(f"https://api.torbox.app/v1/api/{ep}", params={"id": folder_id}, headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        data = resp.json().get("data") or {}
        if isinstance(data, list):
            data = data[0] if data else {}
        files = data.get("files") or []
        items = []
        for fobj in files:
            sname = fobj.get("short_name") or fobj.get("name") or ""
            if not _is_video(sname):
                continue
            items.append({
                "id": str(fobj.get("id", "")),
                "folder_id": str(folder_id),
                "name": sname.replace(".lnk", ""),
                "size": fobj.get("size") or 0,
                "media_type": media_type or "torrent",
                "type": "file",
                "needs_unrestrict": True,
            })
        items.sort(key=lambda x: x["name"].lower())
        return 200, {"status": "success", "items": items}
    except Exception as exc:
        log(f"[Cloud:TorBox] Error browsing folder {folder_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def tb_unrestrict(folder_id, file_id, media_type, config_db_path):
    tok = _get_token("tb.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "TorBox not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        if media_type == "usenet":
            ep = "usenet/requestdl"
            params = {"token": tok, "usenet_id": folder_id, "file_id": file_id}
        else:
            ep = "torrents/requestdl"
            params = {"token": tok, "torrent_id": folder_id, "file_id": file_id}
        resp = requests.get(f"https://api.torbox.app/v1/api/{ep}", params=params, headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        url = resp.json().get("data")
        if not url:
            return 400, {"status": "error", "message": "Failed to resolve TorBox stream"}
        return 200, {"status": "success", "url": url}
    except Exception as exc:
        log(f"[Cloud:TorBox] Error unrestricting {folder_id}/{file_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def tb_delete(folder_id, media_type, config_db_path):
    tok = _get_token("tb.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "TorBox not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        fid = int(folder_id) if str(folder_id).isdigit() else folder_id
        if media_type == "usenet":
            ep = "usenet/controlusenetdownload"
            body = {"usenet_id": fid, "operation": "delete"}
        else:
            ep = "torrents/controltorrent"
            body = {"torrent_id": fid, "operation": "delete"}
        resp = requests.post(f"https://api.torbox.app/v1/api/{ep}", json=body, headers=headers, timeout=TIMEOUT)
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("success", True):
            return 200, {"status": "success"}
        return resp.status_code, {"status": "error", "message": data.get("detail") or resp.text}
    except Exception as exc:
        log(f"[Cloud:TorBox] Error deleting {folder_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def tb_account_info(config_db_path):
    tok = _get_token("tb.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "TorBox not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        resp = requests.get("https://api.torbox.app/v1/api/user/me", headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        return 200, {"status": "success", "data": resp.json().get("data") or {}}
    except Exception as exc:
        log(f"[Cloud:TorBox] Error fetching account info: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


# =====================================================================
# ALLDEBRID
# =====================================================================

def _flatten_ad_files(nodes, out):
    for node in nodes or []:
        if isinstance(node, dict):
            if node.get("e"):
                _flatten_ad_files(node["e"], out)
            elif node.get("l"):
                out.append({
                    "name": node.get("n") or "Video",
                    "size": node.get("s") or 0,
                    "link": node.get("l") or "",
                })


def ad_cloud(config_db_path):
    tok = _get_token("ad.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "AllDebrid not authorised"}
    try:
        resp = requests.get(
            "https://api.alldebrid.com/v4/magnet/status",
            params={"agent": USER_AGENT, "apikey": tok},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        magnets = (resp.json().get("data") or {}).get("magnets") or []
        if isinstance(magnets, dict):
            magnets = list(magnets.values())
        items = [
            {
                "id": str(m.get("id", "")),
                "name": m.get("filename") or "Folder",
                "size": m.get("size") or 0,
                "type": "folder",
            }
            for m in magnets
            if m.get("statusCode") == 4
        ]
        return 200, {"status": "success", "items": items}
    except Exception as exc:
        log(f"[Cloud:AD] Error fetching magnets: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def ad_cloud_folder(folder_id, config_db_path):
    tok = _get_token("ad.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "AllDebrid not authorised"}
    try:
        resp = requests.get(
            "https://api.alldebrid.com/v4/magnet/status",
            params={"agent": USER_AGENT, "apikey": tok, "id": folder_id},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        magnet = (resp.json().get("data") or {}).get("magnets") or {}
        if isinstance(magnet, list):
            magnet = magnet[0] if magnet else {}
        raw_files = []
        if magnet.get("links"):
            for lk in magnet["links"]:
                raw_files.append({
                    "name": lk.get("filename") or "Video",
                    "size": lk.get("size") or 0,
                    "link": lk.get("link") or "",
                })
        elif magnet.get("files"):
            _flatten_ad_files(magnet["files"], raw_files)
        items = [
            {
                "id": str(idx),
                "name": f["name"],
                "size": f["size"],
                "link": f["link"],
                "type": "file",
                "needs_unrestrict": True,
            }
            for idx, f in enumerate(raw_files)
            if f.get("link") and _is_video(f.get("name"))
        ]
        items.sort(key=lambda x: x["name"].lower())
        return 200, {"status": "success", "items": items}
    except Exception as exc:
        log(f"[Cloud:AD] Error browsing folder {folder_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def ad_unrestrict(link, config_db_path):
    tok = _get_token("ad.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "AllDebrid not authorised"}
    try:
        resp = requests.get(
            "https://api.alldebrid.com/v4/link/unlock",
            params={"agent": USER_AGENT, "apikey": tok, "link": link},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        url = (resp.json().get("data") or {}).get("link")
        if not url:
            return 400, {"status": "error", "message": "Failed to unlock AllDebrid link"}
        return 200, {"status": "success", "url": url}
    except Exception as exc:
        log(f"[Cloud:AD] Error unlocking link: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def ad_delete(folder_id, config_db_path):
    tok = _get_token("ad.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "AllDebrid not authorised"}
    try:
        resp = requests.get(
            "https://api.alldebrid.com/v4/magnet/delete",
            params={"agent": USER_AGENT, "apikey": tok, "id": folder_id},
            timeout=TIMEOUT,
        )
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("status") == "success":
            return 200, {"status": "success"}
        return resp.status_code, {"status": "error", "message": resp.text}
    except Exception as exc:
        log(f"[Cloud:AD] Error deleting {folder_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def ad_account_info(config_db_path):
    tok = _get_token("ad.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "AllDebrid not authorised"}
    try:
        resp = requests.get(
            "https://api.alldebrid.com/v4/user",
            params={"agent": USER_AGENT, "apikey": tok},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        return 200, {"status": "success", "data": (resp.json().get("data") or {}).get("user") or {}}
    except Exception as exc:
        log(f"[Cloud:AD] Error fetching account info: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


# =====================================================================
# OFFCLOUD
# =====================================================================

def oc_cloud(config_db_path):
    tok = _get_token("oc.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Offcloud not authorised"}
    try:
        resp = requests.get("https://offcloud.com/api/cloud/history", params={"key": tok}, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        raw = resp.json() if isinstance(resp.json(), list) else []
        items = []
        for i in raw:
            if i.get("status") != "downloaded":
                continue
            req_id = str(i.get("requestId", ""))
            fname = i.get("fileName") or "Item"
            is_dir = bool(i.get("isDirectory"))
            server = i.get("server") or ""
            entry = {
                "id": req_id,
                "name": fname,
                "size": i.get("fileSize") or 0,
                "type": "folder" if is_dir else "file",
                "needs_unrestrict": False,
            }
            if not is_dir and server:
                entry["link"] = f"https://{server}.offcloud.com/cloud/download/{req_id}/{quote(fname)}"
            items.append(entry)
        return 200, {"status": "success", "items": items}
    except Exception as exc:
        log(f"[Cloud:OC] Error fetching history: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def oc_cloud_folder(folder_id, config_db_path):
    tok = _get_token("oc.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Offcloud not authorised"}
    try:
        resp = requests.get(f"https://offcloud.com/api/cloud/explore/{folder_id}", params={"key": tok}, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        raw = resp.json() if isinstance(resp.json(), list) else []
        items = []
        for idx, url in enumerate(raw):
            if not isinstance(url, str) or not _is_video(url):
                continue
            name = url.rsplit("/", 1)[-1]
            items.append({
                "id": str(idx),
                "name": name,
                "size": 0,
                "link": requests.utils.requote_uri(url),
                "type": "file",
                "needs_unrestrict": False,
            })
        items.sort(key=lambda x: x["name"].lower())
        return 200, {"status": "success", "items": items}
    except Exception as exc:
        log(f"[Cloud:OC] Error exploring {folder_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def oc_delete(folder_id, config_db_path):
    tok = _get_token("oc.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Offcloud not authorised"}
    try:
        resp = requests.get(f"https://offcloud.com/cloud/remove/{folder_id}", params={"key": tok}, timeout=TIMEOUT)
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("success", True):
            return 200, {"status": "success"}
        return resp.status_code, {"status": "error", "message": resp.text}
    except Exception as exc:
        log(f"[Cloud:OC] Error deleting {folder_id}: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def oc_account_info(config_db_path):
    tok = _get_token("oc.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Offcloud not authorised"}
    try:
        resp = requests.get("https://offcloud.com/api/account/stats", params={"key": tok}, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        return 200, {"status": "success", "data": resp.json()}
    except Exception as exc:
        log(f"[Cloud:OC] Error fetching account info: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


# =====================================================================
# EASYDEBRID & EASYNEWS
# =====================================================================

def ed_account_info(config_db_path):
    tok = _get_token("ed.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "EasyDebrid not authorised"}
    try:
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
        resp = requests.get("https://easydebrid.com/api/v1/user/details", headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return resp.status_code, {"status": "error", "message": resp.text}
        return 200, {"status": "success", "data": resp.json()}
    except Exception as exc:
        log(f"[Cloud:ED] Error fetching account info: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def _strip_tags(html_str):
    return re.sub(r"<[^>]+>", "", html_str or "").strip()


def en_account_info(config_db_path):
    user = _get_token("easynews_user", config_db_path)
    pwd = _get_token("easynews_password", config_db_path)
    if not user or not pwd:
        return 401, {"status": "error", "message": "Easynews not authorised"}
    try:
        auth = (user, pwd)
        headers = {"User-Agent": USER_AGENT}
        acc_resp = requests.get("https://account.easynews.com/editinfo.php", auth=auth, headers=headers, timeout=TIMEOUT)
        use_resp = requests.get("https://account.easynews.com/usageview.php", auth=auth, headers=headers, timeout=TIMEOUT)
        if acc_resp.status_code != 200:
            return acc_resp.status_code, {"status": "error", "message": f"Easynews HTTP {acc_resp.status_code}"}

        acc_tds = [_strip_tags(m) for m in re.findall(r"<td[^>]*>(.*?)</td>", acc_resp.text, re.S | re.I)]
        acc_vals = acc_tds[0:11][1::3] if len(acc_tds) >= 11 else []

        use_tds = [_strip_tags(m) for m in re.findall(r"<td[^>]*>(.*?)</td>", use_resp.text, re.S | re.I)]
        use_vals = use_tds[0:11][1::3] if len(use_tds) >= 11 else []

        data = {
            "username": acc_vals[0] if len(acc_vals) > 0 else user,
            "account": acc_vals[1] if len(acc_vals) > 1 else "",
            "expires": acc_vals[2] if len(acc_vals) > 2 else "",
            "status": acc_vals[3] if len(acc_vals) > 3 else "Active",
            "data_used": use_vals[0].replace("Gigs", "GB") if len(use_vals) > 0 else "",
            "data_remaining": use_vals[1].replace("Gigs", "GB") if len(use_vals) > 1 else "",
            "subscription": use_vals[2] if len(use_vals) > 2 else "",
        }
        return 200, {"status": "success", "data": data}
    except Exception as exc:
        log(f"[Cloud:EN] Error fetching account info: {exc}", level=LOGERROR)
        return 500, {"status": "error", "message": str(exc)}


def pm_delete(item_id, item_type, config_db_path):
    """Deletes a folder, item, or transfer from Premiumize.me cloud storage."""
    tok = _get_token("pm.token", config_db_path)
    if not tok:
        return 401, {"status": "error", "message": "Premiumize not authorised"}

    headers = {"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT}
    if item_type == "folder":
        endpoints = ("folder/delete", "item/delete", "transfer/delete")
    elif item_type == "transfer":
        endpoints = ("transfer/delete",)
    else:
        endpoints = ("item/delete", "folder/delete", "transfer/delete")

    last_status, last_msg = 500, "Premiumize delete failed"
    for endpoint in endpoints:
        try:
            resp = requests.post(
                f"https://www.premiumize.me/api/{endpoint}",
                data={"id": item_id},
                headers=headers,
                timeout=TIMEOUT,
            )
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and data.get("status") == "success":
                return 200, {"status": "success"}
            last_status = resp.status_code
            last_msg = data.get("message") or resp.text
        except Exception as exc:
            last_status = 500
            last_msg = str(exc)
            log(f"[Cloud:PM] Error calling {endpoint} for {item_id}: {exc}", level=LOGERROR)

    return last_status, {"status": "error", "message": last_msg}


def delete_cloud_item(service, item_id, config_db_path, file_type="folder"):
    """Unified cloud item deletion dispatcher used by DownloadManager."""
    svc = (service or "").strip().lower()
    if svc in ("tb", "torbox"):
        return tb_delete(item_id, "torrent", config_db_path)
    if svc in ("rd", "realdebrid", "real-debrid"):
        return rd_delete(item_id, "torrent", config_db_path)
    if svc in ("ad", "alldebrid"):
        return ad_delete(item_id, config_db_path)
    if svc in ("oc", "offcloud"):
        return oc_delete(item_id, config_db_path)
    if svc in ("pm", "premiumize", "premiumize.me"):
        return pm_delete(item_id, file_type, config_db_path)
    return 404, {"status": "error", "message": f"Delete not supported for {service}"}
