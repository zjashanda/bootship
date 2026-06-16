# -*- coding: utf-8 -*-
"""Wait for Synology download, validate manifest, then analyze local audio dropouts.

This script is intentionally self-contained so it can run overnight in the
background.  It validates F:\长虹 against the Synology manifest and then scans
.pcm/.wav/.raw recordings with 100 ms windows for local multi-channel data loss.
"""
from __future__ import annotations

import csv
import ctypes
import json
import math
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

CWD = Path(os.environ.get("BOOTSHIP_CWD", r"D:\revolution4s\obu\bootship"))
RECORD_DIR = Path(os.environ.get("BOOTSHIP_RECORD_DIR", str(CWD / "record")))
PLAN_PATH = Path(os.environ.get("BOOTSHIP_PLAN", str(CWD / "plan.md")))
LOCAL_ROOT = Path(os.environ.get("CHANGHONG_LOCAL_ROOT", "F:/" + chr(0x957F) + chr(0x8679)))
DOWNLOAD_PID = int(os.environ.get("CHANGHONG_DOWNLOAD_PID", "0") or "0")
DOWNLOAD_SCRIPT_NAME = os.environ.get("CHANGHONG_DOWNLOAD_SCRIPT", "download_synology_changhong.py")
TS = time.strftime("%Y%m%d_%H%M%S")

RECORD_DIR.mkdir(parents=True, exist_ok=True)
PROGRESS_PATH = RECORD_DIR / "changhong_post_download_analysis_latest_progress.json"
VALIDATION_CSV = RECORD_DIR / f"changhong_download_validation_{TS}.csv"
ANALYSIS_RUNS_CSV = RECORD_DIR / f"changhong_local_dropout_candidate_runs_{TS}.csv"
ANALYSIS_WINDOWS_CSV = RECORD_DIR / f"changhong_local_dropout_candidate_windows_{TS}.csv"
ANALYSIS_FILE_SUMMARY_CSV = RECORD_DIR / f"changhong_local_dropout_file_summary_{TS}.csv"
ANALYSIS_SUMMARY_JSON = RECORD_DIR / f"changhong_local_dropout_summary_{TS}.json"
ANALYSIS_REPORT_MD = RECORD_DIR / f"changhong_local_dropout_report_{TS}.md"

CHANNELS = 8
BITS_PER_SAMPLE = 16
BYTES_PER_SAMPLE = 2
DEFAULT_SAMPLE_RATE = 16000
WINDOW_SEC = 0.1
PRE_POST_CONTEXT_SEC = 0.6
MIN_RUN_SEC = 0.2
EXACT_NONZERO_RATIO_THRESHOLD = 0.001
NEAR_RMS_THRESHOLD = 20.0
ACTIVE_TARGET_RMS_MAX_THRESHOLD = 1000.0
ACTIVE_TARGET_RMS_MEDIAN_THRESHOLD = 100.0
TARGET_CHANNELS = list(range(2, 8))


def append_plan(text: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with PLAN_PATH.open("a", encoding="utf-8") as f:
            f.write(f"\n## 长虹下载后自动校验分析 {stamp}\n{text.strip()}\n")
    except Exception as exc:
        print(f"WARN: failed to update plan.md: {exc}", file=sys.stderr)


def write_progress(stage: str, **kwargs: Any) -> None:
    data = {"stage": stage, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), **kwargs}
    PROGRESS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def wait_for_download() -> None:
    append_plan("- 后台后处理脚本已启动，正在等待 Synology 下载进程结束。")
    start = time.time()
    while DOWNLOAD_PID and is_pid_running(DOWNLOAD_PID):
        write_progress("waiting_download", download_pid=DOWNLOAD_PID, wait_sec=round(time.time() - start, 1))
        print(f"waiting download pid={DOWNLOAD_PID}, elapsed={time.time() - start:.1f}s", flush=True)
        time.sleep(60)
    write_progress("download_process_finished", download_pid=DOWNLOAD_PID, wait_sec=round(time.time() - start, 1))
    print("download process finished or not running", flush=True)


def latest_manifest() -> Path:
    manifests = sorted(RECORD_DIR.glob("synology_changhong_manifest_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not manifests:
        raise FileNotFoundError("No synology_changhong_manifest_*.csv found")
    return manifests[0]


def read_manifest(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            row["size"] = int(row.get("size") or 0)
            rows.append(row)
    return rows


def validate_download(manifest_rows: list[dict[str, Any]]) -> dict[str, Any]:
    problems: list[dict[str, Any]] = []
    ok_files = 0
    ok_bytes = 0
    total_bytes = sum(int(r["size"]) for r in manifest_rows)
    for idx, row in enumerate(manifest_rows, 1):
        p = Path(row["local_path"])
        expected = int(row["size"])
        if not p.exists():
            problems.append({**row, "status": "MISSING", "actual_size": ""})
        else:
            actual = p.stat().st_size
            if actual != expected:
                problems.append({**row, "status": "SIZE_MISMATCH", "actual_size": actual})
            else:
                ok_files += 1
                ok_bytes += actual
        if idx % 1000 == 0:
            write_progress(
                "validating_download",
                checked_files=idx,
                total_files=len(manifest_rows),
                ok_files=ok_files,
                problem_files=len(problems),
                ok_bytes=ok_bytes,
                total_bytes=total_bytes,
            )
    fields = ["remote_path", "local_path", "name", "size", "mtime", "status", "actual_size"]
    with VALIDATION_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in problems:
            writer.writerow({k: row.get(k, "") for k in fields})
    summary = {
        "manifest_files": len(manifest_rows),
        "manifest_bytes": total_bytes,
        "ok_files": ok_files,
        "ok_bytes": ok_bytes,
        "problem_files": len(problems),
        "validation_csv": str(VALIDATION_CSV),
    }
    write_progress("download_validation_done", **summary)
    return summary


def parse_audio_meta(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    with path.open("rb") as f:
        header = f.read(min(size, 4096))
    meta = {
        "format": "RAW",
        "data_offset": 0,
        "channels": CHANNELS,
        "sample_rate": DEFAULT_SAMPLE_RATE,
        "bits_per_sample": BITS_PER_SAMPLE,
        "declared_data_bytes": "",
    }
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        meta["format"] = "RIFF"
        pos = 12
        while pos + 8 <= len(header):
            chunk_id = header[pos : pos + 4]
            chunk_size = int.from_bytes(header[pos + 4 : pos + 8], "little", signed=False)
            chunk_data = pos + 8
            if chunk_id == b"fmt " and chunk_size >= 16 and chunk_data + 16 <= len(header):
                meta["channels"] = int.from_bytes(header[chunk_data + 2 : chunk_data + 4], "little")
                meta["sample_rate"] = int.from_bytes(header[chunk_data + 4 : chunk_data + 8], "little")
                meta["bits_per_sample"] = int.from_bytes(header[chunk_data + 14 : chunk_data + 16], "little")
            elif chunk_id == b"data":
                meta["data_offset"] = chunk_data
                meta["declared_data_bytes"] = chunk_size
                break
            pos = chunk_data + chunk_size + (chunk_size % 2)
        if meta["data_offset"] == 0:
            meta["data_offset"] = 44 if size >= 44 else size
    return meta


def rms_for_range(arr: np.ndarray, sample_rate: int, start_sec: float, end_sec: float) -> np.ndarray:
    start = max(0, int(round(start_sec * sample_rate)))
    end = min(arr.shape[0], int(round(end_sec * sample_rate)))
    if end <= start:
        return np.zeros(CHANNELS, dtype=np.float64)
    block = arr[start:end].astype(np.float64)
    return np.sqrt(np.mean(block * block, axis=0))


def rel_path(path: Path) -> str:
    try:
        return str(path.relative_to(LOCAL_ROOT))
    except ValueError:
        return str(path)


def analyze_one_audio(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    size = path.stat().st_size
    meta = parse_audio_meta(path)
    channels = int(meta["channels"] or CHANNELS)
    bits = int(meta["bits_per_sample"] or BITS_PER_SAMPLE)
    sample_rate = int(meta["sample_rate"] or DEFAULT_SAMPLE_RATE)
    bytes_per_sample = max(1, bits // 8)
    frame_bytes = max(1, channels * bytes_per_sample)
    data_offset = int(meta["data_offset"])
    actual_data_bytes = max(0, size - data_offset)
    usable_data_bytes = (actual_data_bytes // frame_bytes) * frame_bytes
    frames = usable_data_bytes // frame_bytes
    duration_sec = frames / sample_rate if sample_rate else 0.0
    file_row: dict[str, Any] = {
        "relative_path": rel_path(path),
        "file": path.name,
        "top_dir": rel_path(path).split("\\")[0] if "\\" in rel_path(path) else rel_path(path).split("/")[0],
        "size_bytes": size,
        "format": meta["format"],
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": bits,
        "frames": frames,
        "duration_sec": round(duration_sec, 6),
        "candidate_run_count": 0,
        "candidate_total_sec": 0.0,
        "max_exact_no_data_count": 0,
        "max_near_no_data_count": 0,
        "candidate_ranges": "",
        "status": "OK",
        "reasons": "",
    }
    reasons: list[str] = []
    run_rows: list[dict[str, Any]] = []
    window_rows: list[dict[str, Any]] = []
    if size == 0:
        reasons.append("EMPTY_FILE")
    if channels != CHANNELS:
        reasons.append(f"CHANNEL_COUNT_{channels}")
    if bits != BITS_PER_SAMPLE:
        reasons.append(f"BITS_{bits}")
    if frames <= 0:
        reasons.append("NO_PCM_FRAMES")
    if actual_data_bytes != usable_data_bytes:
        reasons.append("TRAILING_PARTIAL_FRAME_BYTES")
    if reasons or channels != CHANNELS or bits != BITS_PER_SAMPLE or frames <= 0:
        file_row["status"] = "FORMAT_OR_DATA_ABNORMAL"
        file_row["reasons"] = "|".join(dict.fromkeys(reasons))
        return file_row, run_rows, window_rows

    arr = np.memmap(path, dtype="<i2", mode="r", offset=data_offset, shape=(frames * channels,)).reshape(frames, channels)
    frames_per_window = max(1, int(round(sample_rate * WINDOW_SEC)))
    nwin = frames // frames_per_window
    if nwin <= 0:
        file_row["status"] = "TOO_SHORT"
        file_row["reasons"] = "NO_FULL_WINDOW"
        return file_row, run_rows, window_rows

    # Materialize one file at a time so window metrics can be vectorized.
    data = np.asarray(arr[: nwin * frames_per_window, :], dtype=np.int32).reshape(nwin, frames_per_window, channels)
    target = data[:, :, TARGET_CHANNELS]
    target_peak = np.max(np.abs(target), axis=1)
    target_nz = np.mean(target != 0, axis=1)
    target_rms = np.sqrt(np.mean(np.square(target, dtype=np.float64), axis=1))
    exact_mask = (target_peak == 0) | (target_nz < EXACT_NONZERO_RATIO_THRESHOLD)
    near_mask = target_rms < NEAR_RMS_THRESHOLD
    exact_counts = exact_mask.sum(axis=1)
    near_counts = near_mask.sum(axis=1)
    strict_flags = (exact_counts >= 3) | (near_counts >= 6)
    flagged_indices = np.flatnonzero(strict_flags)

    merged: list[tuple[int, int]] = []
    if flagged_indices.size:
        start = prev = int(flagged_indices[0])
        for wi in flagged_indices[1:]:
            wi = int(wi)
            if wi == prev + 1:
                prev = wi
            else:
                merged.append((start, prev))
                start = prev = wi
        merged.append((start, prev))

    candidate_ranges = []
    for run_start_wi, run_end_wi in merged:
        start_sec = run_start_wi * WINDOW_SEC
        end_sec = (run_end_wi + 1) * WINDOW_SEC
        run_duration = round(end_sec - start_sec, 6)
        idx = slice(run_start_wi, run_end_wi + 1)
        max_exact = int(exact_counts[idx].max())
        max_near = int(near_counts[idx].max())
        exact_union = [TARGET_CHANNELS[i] for i in np.flatnonzero(exact_mask[idx].any(axis=0))]
        near_union = [TARGET_CHANNELS[i] for i in np.flatnonzero(near_mask[idx].any(axis=0))]
        pre_rms = rms_for_range(arr, sample_rate, max(0.0, start_sec - PRE_POST_CONTEXT_SEC), start_sec)
        post_rms = rms_for_range(arr, sample_rate, end_sec, min(duration_sec, end_sec + PRE_POST_CONTEXT_SEC))
        pre_target_max = float(np.max(pre_rms[TARGET_CHANNELS]))
        post_target_max = float(np.max(post_rms[TARGET_CHANNELS]))
        pre_target_median = float(np.median(pre_rms[TARGET_CHANNELS]))
        post_target_median = float(np.median(post_rms[TARGET_CHANNELS]))
        active_context = (
            pre_target_max > ACTIVE_TARGET_RMS_MAX_THRESHOLD
            and post_target_max > ACTIVE_TARGET_RMS_MAX_THRESHOLD
            and pre_target_median > ACTIVE_TARGET_RMS_MEDIAN_THRESHOLD
            and post_target_median > ACTIVE_TARGET_RMS_MEDIAN_THRESHOLD
        )
        candidate = run_duration >= MIN_RUN_SEC and active_context
        if not candidate:
            continue
        run_row = {
            "relative_path": rel_path(path),
            "file": path.name,
            "top_dir": file_row["top_dir"],
            "start_sec": round(start_sec, 3),
            "end_sec": round(end_sec, 3),
            "duration_sec": round(run_duration, 3),
            "max_exact_no_data_count": max_exact,
            "max_near_no_data_count": max_near,
            "exact_no_data_channels_union": ";".join(f"ch{ch}" for ch in exact_union),
            "near_no_data_channels_union": ";".join(f"ch{ch}" for ch in near_union),
            "pre_target_rms_max": round(pre_target_max, 3),
            "post_target_rms_max": round(post_target_max, 3),
            "pre_target_rms_median": round(pre_target_median, 3),
            "post_target_rms_median": round(post_target_median, 3),
        }
        run_rows.append(run_row)
        candidate_ranges.append(
            f"{start_sec:.1f}-{end_sec:.1f}s exactMax={max_exact} nearMax={max_near} exact={run_row['exact_no_data_channels_union'] or '-'}"
        )
        # Store per-window metrics only for candidate runs.
        for wi in range(run_start_wi, run_end_wi + 1):
            block = data[wi]
            block_rms = np.sqrt(np.mean(np.square(block.astype(np.float64), dtype=np.float64), axis=0))
            block_peak = np.max(np.abs(block), axis=0)
            block_nz = np.mean(block != 0, axis=0)
            exact_channels = [TARGET_CHANNELS[i] for i in np.flatnonzero(exact_mask[wi])]
            near_channels = [TARGET_CHANNELS[i] for i in np.flatnonzero(near_mask[wi])]
            wrow: dict[str, Any] = {
                "relative_path": rel_path(path),
                "file": path.name,
                "start_sec": round(wi * WINDOW_SEC, 3),
                "end_sec": round((wi + 1) * WINDOW_SEC, 3),
                "exact_no_data_channels": ";".join(f"ch{ch}" for ch in exact_channels),
                "near_no_data_channels": ";".join(f"ch{ch}" for ch in near_channels),
            }
            for ch in range(CHANNELS):
                wrow[f"ch{ch}_rms"] = round(float(block_rms[ch]), 3)
                wrow[f"ch{ch}_peak"] = int(block_peak[ch])
                wrow[f"ch{ch}_nonzero_ratio"] = round(float(block_nz[ch]), 6)
            window_rows.append(wrow)

    if run_rows:
        file_row["status"] = "LOCAL_DROPOUT_CANDIDATE"
        file_row["candidate_run_count"] = len(run_rows)
        file_row["candidate_total_sec"] = round(sum(float(r["duration_sec"]) for r in run_rows), 3)
        file_row["max_exact_no_data_count"] = max(int(r["max_exact_no_data_count"]) for r in run_rows)
        file_row["max_near_no_data_count"] = max(int(r["max_near_no_data_count"]) for r in run_rows)
        file_row["candidate_ranges"] = " | ".join(candidate_ranges)
        file_row["reasons"] = "LOCAL_MULTI_CHANNEL_DROPOUT"
    return file_row, run_rows, window_rows


def audio_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in {".pcm", ".wav", ".raw"})


def write_header_csv(path: Path, fields: list[str]) -> csv.DictWriter:
    f = path.open("w", encoding="utf-8-sig", newline="")
    writer = csv.DictWriter(f, fieldnames=fields)
    writer.writeheader()
    writer._file_handle = f  # type: ignore[attr-defined]
    return writer


def close_writer(writer: csv.DictWriter) -> None:
    handle = getattr(writer, "_file_handle", None)
    if handle:
        handle.close()


def write_report(summary: dict[str, Any], candidate_runs: list[dict[str, Any]]) -> None:
    exact_runs = [r for r in candidate_runs if int(r["max_exact_no_data_count"]) >= 3]
    near_only_runs = [r for r in candidate_runs if int(r["max_exact_no_data_count"]) < 3 and int(r["max_near_no_data_count"]) >= 6]
    lines: list[str] = []
    lines.append("# 长虹录音局部多通道掉数分析报告")
    lines.append("")
    lines.append(f"- 本地目录：`{LOCAL_ROOT}`")
    lines.append(f"- 音频文件数：{summary['audio_file_count']}")
    lines.append(f"- 候选异常文件数：{summary['candidate_file_count']}")
    lines.append(f"- 候选异常段数：{summary['candidate_run_count']}")
    lines.append("- 判定口径：100ms 短时窗；ch2-ch7 中同一窗口 >=3 个通道完全无数据（peak=0 或非零比例 <0.1%），或 ch2-ch7 全部近无数据（RMS<20）；连续窗口合并；异常段前后 0.6s 仍有有效能量。")
    lines.append("- 通道编号：下表使用 0-based 通道号；人工第 1-8 通道需要 +1。")
    lines.append("")
    lines.append("## 分目录统计")
    lines.append("")
    lines.append("| 目录 | 音频数 | 候选文件数 | 候选段数 |")
    lines.append("|---|---:|---:|---:|")
    for top, item in sorted(summary["by_top_dir"].items()):
        lines.append(f"| {top} | {item['audio_files']} | {item['candidate_files']} | {item['candidate_runs']} |")
    lines.append("")
    lines.append("## 完全无数据型候选")
    lines.append("")
    lines.append("| 文件 | 异常区间 | 时长(s) | 完全无数据通道 | 最大完全无数据通道数 | 最大近无数据通道数 |")
    lines.append("|---|---:|---:|---|---:|---:|")
    for r in exact_runs[:500]:
        lines.append(
            f"| `{r['relative_path']}` | {float(r['start_sec']):.1f}-{float(r['end_sec']):.1f}s | {float(r['duration_sec']):.1f} | {r['exact_no_data_channels_union'] or '-'} | {r['max_exact_no_data_count']} | {r['max_near_no_data_count']} |"
        )
    if len(exact_runs) > 500:
        lines.append(f"| ... | 仅预览前 500 段，完整见 CSV |  |  |  |  |")
    lines.append("")
    lines.append("## 近无数据型补充候选")
    lines.append("")
    lines.append("| 文件 | 异常区间 | 时长(s) | 完全无数据通道 | 最大完全无数据通道数 | 最大近无数据通道数 |")
    lines.append("|---|---:|---:|---|---:|---:|")
    for r in near_only_runs[:300]:
        lines.append(
            f"| `{r['relative_path']}` | {float(r['start_sec']):.1f}-{float(r['end_sec']):.1f}s | {float(r['duration_sec']):.1f} | {r['exact_no_data_channels_union'] or '-'} | {r['max_exact_no_data_count']} | {r['max_near_no_data_count']} |"
        )
    if len(near_only_runs) > 300:
        lines.append(f"| ... | 仅预览前 300 段，完整见 CSV |  |  |  |  |")
    lines.append("")
    lines.append("## 输出文件")
    lines.append("")
    lines.append(f"- 候选异常段：`{ANALYSIS_RUNS_CSV}`")
    lines.append(f"- 候选窗口明细：`{ANALYSIS_WINDOWS_CSV}`")
    lines.append(f"- 文件级汇总：`{ANALYSIS_FILE_SUMMARY_CSV}`")
    lines.append(f"- JSON 汇总：`{ANALYSIS_SUMMARY_JSON}`")
    ANALYSIS_REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")


def analyze_all_audio() -> dict[str, Any]:
    files = audio_files(LOCAL_ROOT)
    append_plan(f"- 下载校验通过，开始扫描 `{LOCAL_ROOT}` 下 {len(files)} 个音频文件的局部通道掉数。")
    file_fields = [
        "relative_path", "file", "top_dir", "size_bytes", "format", "sample_rate", "channels", "bits_per_sample", "frames", "duration_sec",
        "candidate_run_count", "candidate_total_sec", "max_exact_no_data_count", "max_near_no_data_count", "candidate_ranges", "status", "reasons",
    ]
    run_fields = [
        "relative_path", "file", "top_dir", "start_sec", "end_sec", "duration_sec", "max_exact_no_data_count", "max_near_no_data_count",
        "exact_no_data_channels_union", "near_no_data_channels_union", "pre_target_rms_max", "post_target_rms_max", "pre_target_rms_median", "post_target_rms_median",
    ]
    win_fields = ["relative_path", "file", "start_sec", "end_sec", "exact_no_data_channels", "near_no_data_channels"]
    for ch in range(CHANNELS):
        win_fields += [f"ch{ch}_rms", f"ch{ch}_peak", f"ch{ch}_nonzero_ratio"]
    file_writer = write_header_csv(ANALYSIS_FILE_SUMMARY_CSV, file_fields)
    run_writer = write_header_csv(ANALYSIS_RUNS_CSV, run_fields)
    win_writer = write_header_csv(ANALYSIS_WINDOWS_CSV, win_fields)
    start = time.time()
    candidate_runs_all: list[dict[str, Any]] = []
    by_top: dict[str, dict[str, int]] = defaultdict(lambda: {"audio_files": 0, "candidate_files": 0, "candidate_runs": 0})
    status_counter: Counter[str] = Counter()
    try:
        for idx, path in enumerate(files, 1):
            try:
                file_row, run_rows, window_rows = analyze_one_audio(path)
            except Exception as exc:
                file_row = {
                    "relative_path": rel_path(path), "file": path.name, "top_dir": rel_path(path).split("\\")[0], "size_bytes": path.stat().st_size,
                    "format": "", "sample_rate": "", "channels": "", "bits_per_sample": "", "frames": "", "duration_sec": "",
                    "candidate_run_count": 0, "candidate_total_sec": 0, "max_exact_no_data_count": 0, "max_near_no_data_count": 0,
                    "candidate_ranges": "", "status": "ANALYSIS_ERROR", "reasons": str(exc),
                }
                run_rows = []
                window_rows = []
            file_writer.writerow({k: file_row.get(k, "") for k in file_fields})
            for r in run_rows:
                run_writer.writerow({k: r.get(k, "") for k in run_fields})
                candidate_runs_all.append(r)
            for w in window_rows:
                win_writer.writerow({k: w.get(k, "") for k in win_fields})
            top = str(file_row.get("top_dir") or "")
            by_top[top]["audio_files"] += 1
            if run_rows:
                by_top[top]["candidate_files"] += 1
                by_top[top]["candidate_runs"] += len(run_rows)
            status_counter[str(file_row.get("status"))] += 1
            if idx == 1 or idx % 100 == 0 or run_rows:
                elapsed = time.time() - start
                write_progress(
                    "analyzing_audio",
                    processed_files=idx,
                    total_audio_files=len(files),
                    candidate_files=sum(v["candidate_files"] for v in by_top.values()),
                    candidate_runs=len(candidate_runs_all),
                    elapsed_sec=round(elapsed, 1),
                    latest_file=rel_path(path),
                )
                print(f"analyze {idx}/{len(files)} candidates={sum(v['candidate_files'] for v in by_top.values())} runs={len(candidate_runs_all)} latest={rel_path(path)}", flush=True)
    finally:
        close_writer(file_writer)
        close_writer(run_writer)
        close_writer(win_writer)
    summary = {
        "local_root": str(LOCAL_ROOT),
        "audio_file_count": len(files),
        "candidate_file_count": sum(v["candidate_files"] for v in by_top.values()),
        "candidate_run_count": len(candidate_runs_all),
        "status_counts": dict(status_counter),
        "by_top_dir": dict(by_top),
        "window_sec": WINDOW_SEC,
        "rule": "100ms; ch2-ch7 >=3 exact no-data channels (peak=0 or nonzero<0.1%) OR all ch2-ch7 RMS<20; merged runs >=0.2s with active 0.6s pre/post context",
        "analysis_runs_csv": str(ANALYSIS_RUNS_CSV),
        "analysis_windows_csv": str(ANALYSIS_WINDOWS_CSV),
        "analysis_file_summary_csv": str(ANALYSIS_FILE_SUMMARY_CSV),
        "analysis_summary_json": str(ANALYSIS_SUMMARY_JSON),
        "analysis_report_md": str(ANALYSIS_REPORT_MD),
        "elapsed_sec": round(time.time() - start, 3),
    }
    ANALYSIS_SUMMARY_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    write_report(summary, candidate_runs_all)
    write_progress("analysis_done", **summary)
    return summary


def main() -> int:
    overall_start = time.time()
    try:
        wait_for_download()
        manifest = latest_manifest()
        rows = read_manifest(manifest)
        append_plan(f"- 下载进程结束，开始按 manifest 校验：`{manifest}`，文件数 {len(rows)}。")
        validation = validate_download(rows)
        if validation["problem_files"]:
            append_plan(
                f"- 下载校验失败：问题文件 {validation['problem_files']} 个；详见 `{VALIDATION_CSV}`。未启动音频分析，避免基于不完整数据出结论。"
            )
            return 2
        append_plan(
            f"- 下载校验通过：{validation['ok_files']} 个文件，{validation['ok_bytes']} 字节；开始全量局部掉数分析。"
        )
        summary = analyze_all_audio()
        append_plan(
            "- 全量局部掉数分析完成："
            f"音频 {summary['audio_file_count']} 个，候选异常文件 {summary['candidate_file_count']} 个，候选异常段 {summary['candidate_run_count']} 个。\n"
            f"- 报告：`{ANALYSIS_REPORT_MD}`。\n"
            f"- 明细：`{ANALYSIS_RUNS_CSV}`、`{ANALYSIS_WINDOWS_CSV}`、`{ANALYSIS_FILE_SUMMARY_CSV}`。"
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        return 0
    except Exception as exc:
        write_progress("failed", error=str(exc), elapsed_sec=round(time.time() - overall_start, 3))
        append_plan(f"- 后台校验/分析任务失败：{exc}")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
