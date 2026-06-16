# -*- coding: utf-8 -*-
"""Analyze G:\\fw0522\\0525 recordings for empty audio and missing channel data."""
from __future__ import annotations

import csv
import json
import math
import struct
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

PROJECT_ROOT = Path(r"D:\revolution4s\obu\bootship")
SOURCE_ROOT = Path(r"G:\fw0522\0525")
OUT_DIR = PROJECT_ROOT / "record"
CHANNELS = 8
BITS = 16
BYTES_PER_SAMPLE = 2
FRAME_BYTES = CHANNELS * BYTES_PER_SAMPLE
CW_TOP = "oburecord_cw"
WINDOW_SEC = 0.1
EXCLUDE_DIRS = {"errorData", "analysis_results", "errRecord", "errRecord_20260525", "异常", "异常音频", "yichang"}
AUDIO_EXTS = {".wav", ".pcm", ".raw"}


def expected_sr(top: str) -> int:
    return 48000 if top == CW_TOP else 16000


def device_group(top: str) -> str:
    return "创维" if top == CW_TOP else "其他"


def audio_files() -> list[Path]:
    files: list[Path] = []
    for path in SOURCE_ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTS:
            continue
        rel_parts = path.relative_to(SOURCE_ROOT).parts[:-1]
        if any(part in EXCLUDE_DIRS or part.startswith("errRecord") for part in rel_parts):
            continue
        files.append(path)
    return sorted(files, key=lambda p: str(p.relative_to(SOURCE_ROOT)).lower())


def parse_wave(path: Path) -> dict[str, Any] | None:
    size = path.stat().st_size
    if size < 12:
        return None
    with path.open("rb") as f:
        head = f.read(12)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            return None
        fmt: dict[str, Any] = {}
        data_offset = None
        data_size_declared = None
        pos = 12
        while pos + 8 <= size:
            f.seek(pos)
            chunk = f.read(8)
            if len(chunk) < 8:
                break
            cid = chunk[:4]
            csize = struct.unpack_from("<I", chunk, 4)[0]
            cdata = pos + 8
            if cid == b"fmt ":
                raw = f.read(min(csize, 40))
                if len(raw) >= 16:
                    fmt["audio_format"] = struct.unpack_from("<H", raw, 0)[0]
                    fmt["channels"] = struct.unpack_from("<H", raw, 2)[0]
                    fmt["sample_rate"] = struct.unpack_from("<I", raw, 4)[0]
                    fmt["byte_rate"] = struct.unpack_from("<I", raw, 8)[0]
                    fmt["block_align"] = struct.unpack_from("<H", raw, 12)[0]
                    fmt["bits_per_sample"] = struct.unpack_from("<H", raw, 14)[0]
            elif cid == b"data":
                data_offset = cdata
                data_size_declared = csize
                break
            pos = cdata + csize + (csize & 1)
        if data_offset is None:
            return None
        actual = max(0, size - data_offset)
        valid = min(actual, int(data_size_declared or 0))
        return {
            "format": "RIFF",
            "channels": int(fmt.get("channels", CHANNELS)),
            "bits_per_sample": int(fmt.get("bits_per_sample", BITS)),
            "sample_rate_header": int(fmt.get("sample_rate", 0)),
            "data_offset": int(data_offset),
            "data_size_declared": int(data_size_declared or 0),
            "actual_data_bytes": int(actual),
            "valid_data_bytes": int(valid),
            "data_size_missing_bytes": max(0, int(data_size_declared or 0) - actual),
        }


def parse_meta(path: Path, sr_default: int) -> dict[str, Any]:
    size = path.stat().st_size
    if size == 0:
        return {
            "format": "EMPTY_FILE",
            "channels": CHANNELS,
            "bits_per_sample": BITS,
            "sample_rate_header": sr_default,
            "data_offset": 0,
            "data_size_declared": 0,
            "actual_data_bytes": 0,
            "valid_data_bytes": 0,
            "data_size_missing_bytes": 0,
        }
    wav = parse_wave(path)
    if wav:
        return wav
    # No RIFF header: treat as raw little-endian 16-bit 8-channel data.
    return {
        "format": "RAW_OR_HEADERLESS",
        "channels": CHANNELS,
        "bits_per_sample": BITS,
        "sample_rate_header": sr_default,
        "data_offset": 0,
        "data_size_declared": size,
        "actual_data_bytes": size,
        "valid_data_bytes": size,
        "data_size_missing_bytes": 0,
    }


def sample_metrics(path: Path, meta: dict[str, Any], sample_frames: int = 120000) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    channels = int(meta["channels"])
    bits = int(meta["bits_per_sample"])
    valid_bytes = int(meta["valid_data_bytes"])
    data_offset = int(meta["data_offset"])
    if channels != CHANNELS or bits != BITS or valid_bytes < FRAME_BYTES:
        return np.zeros(CHANNELS), np.zeros(CHANNELS), np.ones(CHANNELS)
    frames = valid_bytes // FRAME_BYTES
    try:
        mm = np.memmap(path, dtype="<i2", mode="r", offset=data_offset, shape=(frames * channels,))
        arr = mm.reshape(frames, channels)
        if frames > sample_frames:
            idx = np.linspace(0, frames - 1, sample_frames, dtype=np.int64)
            data = np.asarray(arr[idx], dtype=np.float64)
        else:
            data = np.asarray(arr, dtype=np.float64)
        rms = np.sqrt(np.mean(data * data, axis=0))
        peak = np.max(np.abs(data), axis=0)
        zero = np.mean(data == 0, axis=0)
        return rms, peak, zero
    except Exception:
        return np.zeros(CHANNELS), np.zeros(CHANNELS), np.ones(CHANNELS)


def exact_has_nonzero(path: Path, meta: dict[str, Any]) -> bool:
    valid_bytes = int(meta["valid_data_bytes"])
    if valid_bytes <= 0:
        return False
    offset = int(meta["data_offset"])
    remain = valid_bytes
    chunk_size = 1024 * 1024
    with path.open("rb") as f:
        f.seek(offset)
        while remain > 0:
            chunk = f.read(min(chunk_size, remain))
            if not chunk:
                break
            if any(chunk):
                return True
            remain -= len(chunk)
    return False


def active_channels(top: str) -> list[int]:
    return [2, 3, 5] if top == CW_TOP else [2, 3, 4, 5, 6, 7]


def analyze_middle_loss(path: Path, meta: dict[str, Any], sr: int, channels_to_check: list[int]) -> list[dict[str, Any]]:
    channels = int(meta["channels"])
    bits = int(meta["bits_per_sample"])
    valid_bytes = int(meta["valid_data_bytes"])
    data_offset = int(meta["data_offset"])
    if channels != CHANNELS or bits != BITS or valid_bytes < FRAME_BYTES:
        return []
    frames = valid_bytes // FRAME_BYTES
    win = max(1, int(sr * WINDOW_SEC))
    nwin = frames // win
    if nwin < 8:
        return []
    usable = nwin * win
    try:
        mm = np.memmap(path, dtype="<i2", mode="r", offset=data_offset, shape=(frames * channels,))
        data = mm[: usable * channels].reshape(nwin, win, channels)
        target = np.asarray(data[:, :, channels_to_check], dtype=np.float32)
        peak = np.max(np.abs(target), axis=1)
        rms = np.sqrt(np.mean(target * target, axis=1))
        nonzero = np.count_nonzero(target, axis=1) / float(win)
    except Exception:
        return []

    # Per-channel zero/near-zero window. The pre/post context requirement prevents tail truncation from being counted.
    bad_ch = (peak == 0) | (nonzero < 0.001) | (rms < 20.0)
    ctx = max(1, int(0.6 / WINDOW_SEC))
    flagged = np.zeros_like(bad_ch, dtype=bool)
    for ci in range(len(channels_to_check)):
        idxs = np.flatnonzero(bad_ch[:, ci])
        for idx in idxs:
            pre = rms[max(0, idx - ctx): idx, ci]
            post = rms[idx + 1: min(nwin, idx + 1 + ctx), ci]
            if pre.size and post.size and float(pre.max()) > 300 and float(post.max()) > 300:
                flagged[idx, ci] = True

    # Merge adjacent flagged windows. Keep runs even if only one channel drops; channel list records scope.
    any_bad = flagged.any(axis=1)
    runs: list[dict[str, Any]] = []
    i = 0
    while i < nwin:
        if not any_bad[i]:
            i += 1
            continue
        start = i
        chset: set[int] = set()
        while i < nwin and any_bad[i]:
            for ci, ch in enumerate(channels_to_check):
                if flagged[i, ci]:
                    chset.add(ch)
            i += 1
        end = i
        # Require at least 0.1s; one window is already 0.1s.
        runs.append({
            "start_sec": round(start * WINDOW_SEC, 3),
            "end_sec": round(end * WINDOW_SEC, 3),
            "duration_sec": round((end - start) * WINDOW_SEC, 3),
            "channels": ";".join(f"ch{ch}" for ch in sorted(chset)),
            "channel_count": len(chset),
        })
    return runs


def analyze_one(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rel = str(path.relative_to(SOURCE_ROOT))
    top = path.relative_to(SOURCE_ROOT).parts[0] if path.relative_to(SOURCE_ROOT).parts else ""
    sr = expected_sr(top)
    meta = parse_meta(path, sr)
    frames = int(meta["valid_data_bytes"]) // FRAME_BYTES if int(meta["channels"]) == CHANNELS and int(meta["bits_per_sample"]) == BITS else 0
    duration = frames / sr if sr and frames else 0.0
    rms, peak, zero = sample_metrics(path, meta)
    active = active_channels(top)
    reasons: list[str] = []
    category: list[str] = []

    if path.stat().st_size == 0:
        reasons.append("EMPTY_FILE_0_BYTES")
        category.append("empty_audio")
    if int(meta["valid_data_bytes"]) <= 0 or frames <= 0:
        reasons.append("NO_PCM_FRAMES")
        if "empty_audio" not in category:
            category.append("empty_audio")
    if int(meta["data_size_missing_bytes"]) > 0:
        reasons.append("WAV_DATA_SIZE_TRUNCATED")
        category.append("data_missing")
    if int(meta["valid_data_bytes"]) % FRAME_BYTES:
        reasons.append("PARTIAL_FRAME_BYTES")
        category.append("data_missing")

    all_zero_exact = False
    if frames > 0 and float(np.max(peak)) <= 0.0:
        all_zero_exact = not exact_has_nonzero(path, meta)
        if all_zero_exact:
            reasons.append("ALL_ZERO_AUDIO")
            category.append("empty_audio")
    elif frames > 0 and float(np.max(peak)) <= 10.0 and float(np.max(rms)) <= 1.0:
        reasons.append("NEAR_ZERO_AUDIO")
        category.append("empty_audio")

    whole_loss_channels: list[int] = []
    if frames > 0 and "empty_audio" not in category:
        for ch in active:
            if float(peak[ch]) <= 10.0 or float(rms[ch]) <= 1.0 or float(zero[ch]) > 0.999:
                whole_loss_channels.append(ch)
        if whole_loss_channels:
            reasons.append("WHOLE_ACTIVE_CHANNEL_LOSS")
            category.append("data_missing")

    middle_runs = [] if "empty_audio" in category else analyze_middle_loss(path, meta, sr, active)
    if middle_runs:
        reasons.append("MIDDLE_DATA_LOSS")
        category.append("data_missing")

    row: dict[str, Any] = {
        "relative_path": rel,
        "top": top,
        "device_group": device_group(top),
        "format": meta["format"],
        "sample_rate_expected": sr,
        "sample_rate_header": meta["sample_rate_header"],
        "channels": meta["channels"],
        "bits_per_sample": meta["bits_per_sample"],
        "size_bytes": path.stat().st_size,
        "data_offset": meta["data_offset"],
        "data_size_declared": meta["data_size_declared"],
        "actual_data_bytes": meta["actual_data_bytes"],
        "valid_data_bytes": meta["valid_data_bytes"],
        "data_size_missing_bytes": meta["data_size_missing_bytes"],
        "frames": frames,
        "duration_sec": round(duration, 6),
        "empty_audio": 1 if "empty_audio" in category else 0,
        "data_missing": 1 if "data_missing" in category else 0,
        "whole_channel_loss": 1 if whole_loss_channels else 0,
        "whole_loss_channels": ";".join(f"ch{ch}" for ch in whole_loss_channels),
        "middle_data_loss": 1 if middle_runs else 0,
        "middle_loss_run_count": len(middle_runs),
        "middle_loss_ranges": ";".join(f"{r['start_sec']:.1f}-{r['end_sec']:.1f}s({r['channels']})" for r in middle_runs),
        "reasons": "|".join(dict.fromkeys(reasons)),
        "status": "ABNORMAL" if reasons else "OK",
    }
    for ch in range(CHANNELS):
        row[f"rms_ch{ch}"] = round(float(rms[ch]), 3)
        row[f"peak_ch{ch}"] = int(peak[ch])
        row[f"zero_ratio_ch{ch}"] = round(float(zero[ch]), 6)

    run_rows = []
    for run in middle_runs:
        run_rows.append({"relative_path": rel, "top": top, "device_group": device_group(top), **run})
    return row, run_rows


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fieldnames is None:
        fieldnames = list(rows[0].keys()) if rows else ["relative_path"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def summarize(rows: list[dict[str, Any]], run_rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_top: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    reason_counter: Counter[str] = Counter()
    for row in rows:
        target = by_top[row["top"]]
        target["total"] += 1
        target["normal"] += 1 if row["status"] == "OK" else 0
        target["abnormal"] += 1 if row["status"] != "OK" else 0
        target["empty_audio"] += int(row["empty_audio"])
        target["data_missing"] += int(row["data_missing"])
        target["whole_channel_loss"] += int(row["whole_channel_loss"])
        target["middle_data_loss"] += int(row["middle_data_loss"])
        for reason in str(row["reasons"]).split("|"):
            if reason:
                reason_counter[reason] += 1
    total = len(rows)
    abnormal = sum(1 for r in rows if r["status"] != "OK")
    return {
        "source_root": str(SOURCE_ROOT),
        "total_files": total,
        "normal_files": total - abnormal,
        "abnormal_files": abnormal,
        "empty_audio_files": sum(int(r["empty_audio"]) for r in rows),
        "data_missing_files": sum(int(r["data_missing"]) for r in rows),
        "whole_channel_loss_files": sum(int(r["whole_channel_loss"]) for r in rows),
        "middle_data_loss_files": sum(int(r["middle_data_loss"]) for r in rows),
        "middle_data_loss_runs": len(run_rows),
        "by_top": {k: dict(v) for k, v in sorted(by_top.items())},
        "reason_counts": reason_counter.most_common(),
    }


def main() -> int:
    start = time.time()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    files = audio_files()
    print(json.dumps({"stage": "scan", "files": len(files)}, ensure_ascii=False), flush=True)
    rows: list[dict[str, Any]] = []
    run_rows: list[dict[str, Any]] = []
    for idx, path in enumerate(files, 1):
        try:
            row, runs = analyze_one(path)
        except Exception as exc:  # noqa: BLE001
            rel = str(path.relative_to(SOURCE_ROOT))
            top = path.relative_to(SOURCE_ROOT).parts[0] if path.relative_to(SOURCE_ROOT).parts else ""
            row = {
                "relative_path": rel,
                "top": top,
                "device_group": device_group(top),
                "format": "ERROR",
                "sample_rate_expected": expected_sr(top),
                "sample_rate_header": "",
                "channels": "",
                "bits_per_sample": "",
                "size_bytes": path.stat().st_size if path.exists() else 0,
                "data_offset": "",
                "data_size_declared": "",
                "actual_data_bytes": "",
                "valid_data_bytes": "",
                "data_size_missing_bytes": "",
                "frames": 0,
                "duration_sec": 0,
                "empty_audio": 0,
                "data_missing": 1,
                "whole_channel_loss": 0,
                "whole_loss_channels": "",
                "middle_data_loss": 0,
                "middle_loss_run_count": 0,
                "middle_loss_ranges": "",
                "reasons": f"ANALYZE_ERROR:{exc!r}",
                "status": "ABNORMAL",
            }
            for ch in range(CHANNELS):
                row[f"rms_ch{ch}"] = 0
                row[f"peak_ch{ch}"] = 0
                row[f"zero_ratio_ch{ch}"] = 1
            runs = []
        rows.append(row)
        run_rows.extend(runs)
        if idx % 500 == 0 or idx == len(files):
            print(json.dumps({"stage": "progress", "done": idx, "total": len(files)}, ensure_ascii=False), flush=True)
    summary = summarize(rows, run_rows)
    prefix = OUT_DIR / f"fw0525_empty_loss_analysis_{ts}"
    detail_csv = Path(str(prefix) + "_file_detail.csv")
    anomalies_csv = Path(str(prefix) + "_anomalies.csv")
    middle_csv = Path(str(prefix) + "_middle_loss_runs.csv")
    summary_json = Path(str(prefix) + "_summary.json")
    write_csv(detail_csv, rows)
    write_csv(anomalies_csv, [r for r in rows if r["status"] != "OK"], fieldnames=list(rows[0].keys()) if rows else None)
    write_csv(middle_csv, run_rows)
    summary.update({
        "elapsed_sec": round(time.time() - start, 3),
        "detail_csv": str(detail_csv),
        "anomalies_csv": str(anomalies_csv),
        "middle_loss_runs_csv": str(middle_csv),
        "summary_json": str(summary_json),
    })
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    latest = OUT_DIR / "fw0525_empty_loss_analysis_latest_summary.json"
    latest.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
