# -*- coding: utf-8 -*-
"""Download a Synology FileStation folder recursively.

Credentials are read from environment variables so this script can be kept in
logs without storing passwords.
"""
from __future__ import annotations

import concurrent.futures as futures
import csv
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE_URL = os.environ.get("SYNO_BASE_URL", "http://192.168.31.245:5000").rstrip("/")
ACCOUNT = os.environ["SYNO_USER"]
PASSWORD = os.environ["SYNO_PASS"]
REMOTE_ROOT = os.environ.get("SYNO_REMOTE_ROOT", "/homes/bszheng/obu51/" + chr(0x957F) + chr(0x8679))
LOCAL_ROOT = Path(os.environ.get("SYNO_LOCAL_ROOT", "F:/" + chr(0x957F) + chr(0x8679)))
WORKERS = int(os.environ.get("SYNO_WORKERS", "4"))
LIMIT = int(os.environ.get("SYNO_LIST_LIMIT", "1000"))
LOG_DIR = Path(os.environ.get("SYNO_LOG_DIR", r"D:/revolution4s/obu/bootship/record"))
LOG_DIR.mkdir(parents=True, exist_ok=True)
TS = time.strftime("%Y%m%d_%H%M%S")
MANIFEST_PATH = LOG_DIR / f"synology_changhong_manifest_{TS}.csv"
RESULT_PATH = LOG_DIR / f"synology_changhong_download_result_{TS}.csv"
SUMMARY_PATH = LOG_DIR / f"synology_changhong_download_summary_{TS}.json"
PROGRESS_PATH = LOG_DIR / "synology_changhong_download_latest_progress.json"

print_lock = threading.Lock()
progress_lock = threading.Lock()

INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*]')
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_component(name: str) -> str:
    safe = INVALID_WIN_CHARS.sub("_", name).rstrip(" .")
    if not safe:
        safe = "_"
    if safe.upper() in RESERVED_NAMES:
        safe = safe + "_"
    return safe


def api_get(params: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
    url = BASE_URL + "/webapi/entry.cgi?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8"))


def login() -> str:
    resp = api_get(
        {
            "api": "SYNO.API.Auth",
            "version": "7",
            "method": "login",
            "account": ACCOUNT,
            "passwd": PASSWORD,
            "session": "FileStation",
            "format": "sid",
        },
        timeout=60,
    )
    if not resp.get("success"):
        raise RuntimeError(f"login failed: {resp.get('error')}")
    return resp["data"]["sid"]


def logout(sid: str) -> None:
    try:
        api_get({"api": "SYNO.API.Auth", "version": "7", "method": "logout", "session": "FileStation", "_sid": sid}, timeout=20)
    except Exception:
        pass


def list_folder(sid: str, folder_path: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    offset = 0
    while True:
        resp = api_get(
            {
                "api": "SYNO.FileStation.List",
                "version": "2",
                "method": "list",
                "folder_path": folder_path,
                "offset": offset,
                "limit": LIMIT,
                "additional": '["size","time","type"]',
                "_sid": sid,
            },
            timeout=120,
        )
        if not resp.get("success"):
            raise RuntimeError(f"list failed: {folder_path}: {resp}")
        data = resp.get("data", {})
        batch = data.get("files", [])
        entries.extend(batch)
        offset += len(batch)
        if offset >= int(data.get("total", 0)) or not batch:
            break
    return entries


def remote_to_local(remote_path: str) -> Path:
    rel = remote_path[len(REMOTE_ROOT) :].lstrip("/") if remote_path.startswith(REMOTE_ROOT) else remote_path.lstrip("/")
    parts = [safe_component(part) for part in rel.split("/") if part]
    return LOCAL_ROOT.joinpath(*parts)


def build_manifest(sid: str) -> tuple[list[str], list[dict[str, Any]]]:
    folders: list[str] = [REMOTE_ROOT]
    all_dirs: list[str] = []
    files: list[dict[str, Any]] = []
    while folders:
        folder = folders.pop()
        all_dirs.append(folder)
        for entry in list_folder(sid, folder):
            if entry.get("isdir"):
                folders.append(entry["path"])
            else:
                size = int(entry.get("additional", {}).get("size") or 0)
                mtime = entry.get("additional", {}).get("time", {}).get("mtime")
                files.append(
                    {
                        "remote_path": entry["path"],
                        "local_path": str(remote_to_local(entry["path"])),
                        "name": entry.get("name", ""),
                        "size": size,
                        "mtime": mtime if mtime is not None else "",
                    }
                )
    return all_dirs, files


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = list(rows[0].keys()) if rows else ["remote_path", "local_path", "size"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def download_one(sid: str, item: dict[str, Any]) -> dict[str, Any]:
    remote_path = item["remote_path"]
    local_path = Path(item["local_path"])
    expected = int(item["size"])
    local_path.parent.mkdir(parents=True, exist_ok=True)
    if local_path.exists() and local_path.stat().st_size == expected:
        return {**item, "status": "SKIP_EXISTS", "bytes": expected, "error": ""}
    tmp = local_path.with_name(local_path.name + ".part")
    for attempt in range(1, 4):
        try:
            if tmp.exists():
                tmp.unlink()
            params = {
                "api": "SYNO.FileStation.Download",
                "version": "2",
                "method": "download",
                "path": remote_path,
                "mode": "open",
                "_sid": sid,
            }
            url = BASE_URL + "/webapi/entry.cgi?" + urllib.parse.urlencode(params)
            read_bytes = 0
            with urllib.request.urlopen(url, timeout=300) as r, tmp.open("wb") as out:
                while True:
                    chunk = r.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    read_bytes += len(chunk)
            actual = tmp.stat().st_size if tmp.exists() else 0
            if actual != expected:
                raise RuntimeError(f"size mismatch expected={expected} actual={actual}")
            tmp.replace(local_path)
            mtime = item.get("mtime")
            if mtime not in (None, ""):
                try:
                    os.utime(local_path, (int(mtime), int(mtime)))
                except Exception:
                    pass
            return {**item, "status": "DOWNLOADED", "bytes": actual, "error": ""}
        except Exception as exc:
            last = exc
            time.sleep(min(10, 2 * attempt))
    try:
        if tmp.exists():
            tmp.unlink()
    except Exception:
        pass
    return {**item, "status": "FAILED", "bytes": 0, "error": str(last)}


def main() -> int:
    start = time.time()
    sid = login()
    results: list[dict[str, Any]] = []
    try:
        print(f"remote root: {REMOTE_ROOT}")
        print(f"local root : {LOCAL_ROOT}")
        LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
        dirs, files = build_manifest(sid)
        for d in dirs:
            if d == REMOTE_ROOT:
                LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
            else:
                remote_to_local(d).mkdir(parents=True, exist_ok=True)
        write_csv(MANIFEST_PATH, files)
        total_bytes = sum(int(f["size"]) for f in files)
        print(f"manifest: dirs={len(dirs)} files={len(files)} bytes={total_bytes} -> {MANIFEST_PATH}")
        state = {"total_files": len(files), "total_bytes": total_bytes, "done_files": 0, "done_bytes": 0, "failed_files": 0, "start_time": start}
        PROGRESS_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        with futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = [pool.submit(download_one, sid, item) for item in files]
            for idx, fut in enumerate(futures.as_completed(futs), 1):
                res = fut.result()
                results.append(res)
                done_bytes = sum(int(r.get("bytes") or 0) for r in results if r.get("status") != "FAILED")
                failed = sum(1 for r in results if r.get("status") == "FAILED")
                elapsed = max(0.001, time.time() - start)
                speed = done_bytes / elapsed
                with progress_lock:
                    state = {
                        "total_files": len(files),
                        "total_bytes": total_bytes,
                        "done_files": idx,
                        "done_bytes": done_bytes,
                        "failed_files": failed,
                        "speed_bytes_per_sec": speed,
                        "elapsed_sec": elapsed,
                        "latest_file": res.get("remote_path"),
                    }
                    PROGRESS_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                if idx == 1 or idx % 100 == 0 or failed or idx == len(files):
                    with print_lock:
                        pct = done_bytes / total_bytes * 100 if total_bytes else 100
                        print(f"progress files={idx}/{len(files)} bytes={done_bytes}/{total_bytes} ({pct:.2f}%) failed={failed} speed={speed/1024/1024:.2f} MB/s")
        write_csv(RESULT_PATH, results)
        failed_results = [r for r in results if r.get("status") == "FAILED"]
        downloaded = sum(1 for r in results if r.get("status") == "DOWNLOADED")
        skipped = sum(1 for r in results if r.get("status") == "SKIP_EXISTS")
        ok_bytes = sum(int(r.get("bytes") or 0) for r in results if r.get("status") != "FAILED")
        summary = {
            "remote_root": REMOTE_ROOT,
            "local_root": str(LOCAL_ROOT),
            "dir_count": len(dirs),
            "file_count": len(files),
            "total_bytes": total_bytes,
            "downloaded_files": downloaded,
            "skipped_files": skipped,
            "failed_files": len(failed_results),
            "ok_bytes": ok_bytes,
            "elapsed_sec": time.time() - start,
            "manifest_path": str(MANIFEST_PATH),
            "result_path": str(RESULT_PATH),
            "summary_path": str(SUMMARY_PATH),
            "failed": failed_results[:50],
        }
        SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        PROGRESS_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if not failed_results and ok_bytes == total_bytes else 2
    finally:
        logout(sid)


if __name__ == "__main__":
    raise SystemExit(main())
