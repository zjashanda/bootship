# -*- coding: utf-8 -*-
"""Analyze H:\\fw0528\\0601 audio for blank, lost data, and channel disorder.

The fw0528/0601 batch follows the local OBU/I2S convention:
- oburecord_cw is 48 kHz / 8 channels / 16-bit.
- Other oburecord* folders are 16 kHz / 8 channels / 16-bit.

For WAV files the script trusts and reports the RIFF/WAVE header first.  For
headerless files it falls back to the directory convention so they can still be
checked for all-zero data and channel metrics.
"""
from __future__ import annotations

import argparse
import csv
import json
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
DEFAULT_SOURCE_ROOT = Path(r"H:\fw0528\0601")
DEFAULT_OUT_DIR = PROJECT_ROOT / "record"

CHANNELS = 8
BITS = 16
BYTES_PER_SAMPLE = BITS // 8
FRAME_BYTES = CHANNELS * BYTES_PER_SAMPLE
CW_TOP = "oburecord_cw"
WINDOW_SEC = 0.1
SAMPLE_FRAMES = 120_000
AUDIO_EXTS = {".wav", ".pcm", ".raw"}
EXCLUDE_DIRS = {
    "errorData",
    "analysis_results",
    "record",
    "errRecord",
    "yichang",
    "异常",
    "异常音频",
}


def expected_sr(top: str) -> int:
    return 48_000 if top == CW_TOP else 16_000


def device_group(top: str) -> str:
    return "创维" if top == CW_TOP else "其他"


def active_channels(top: str) -> list[int]:
    return [2, 3, 5] if top == CW_TOP else [2, 3, 4, 5, 6, 7]


def audio_files(source_root: Path) -> list[Path]:
    files: list[Path] = []
    for path in source_root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTS:
            continue
        rel_parts = path.relative_to(source_root).parts[:-1]
        if any(part in EXCLUDE_DIRS or part.startswith("errRecord") for part in rel_parts):
            continue
        files.append(path)
    return sorted(files, key=lambda p: str(p.relative_to(source_root)).lower())


def parse_wave(path: Path) -> dict[str, Any] | None:
    size = path.stat().st_size
    if size < 12:
        return None

    with path.open("rb") as f:
        head = f.read(128 * 1024)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None

    riff_declared_size = struct.unpack_from("<I", head, 4)[0]
    fmt: dict[str, Any] = {}
    data_offset: int | None = None
    data_size_declared = 0
    issues: list[str] = []
    pos = 12
    while pos + 8 <= len(head):
        cid = head[pos : pos + 4]
        csize = struct.unpack_from("<I", head, pos + 4)[0]
        cdata = pos + 8
        if cid == b"fmt ":
            raw = head[cdata : cdata + min(csize, 40)]
            if len(raw) >= 16:
                (
                    fmt["audio_format"],
                    fmt["channels"],
                    fmt["sample_rate"],
                    fmt["byte_rate"],
                    fmt["block_align"],
                    fmt["bits_per_sample"],
                ) = struct.unpack_from("<HHIIHH", raw, 0)
        elif cid == b"data":
            data_offset = cdata
            data_size_declared = int(csize)
            break
        next_pos = cdata + csize + (csize & 1)
        if next_pos <= pos:
            break
        pos = next_pos

    if not fmt:
        issues.append("MISSING_FMT_CHUNK")
    if data_offset is None:
        issues.append("MISSING_DATA_CHUNK")
        data_offset = min(44, size)

    channels = int(fmt.get("channels", CHANNELS) or CHANNELS)
    bits = int(fmt.get("bits_per_sample", BITS) or BITS)
    sample_rate = int(fmt.get("sample_rate", 0) or 0)
    block_align = int(fmt.get("block_align", 0) or 0)
    byte_rate = int(fmt.get("byte_rate", 0) or 0)
    audio_format = int(fmt.get("audio_format", 0) or 0)
    frame_bytes = max(1, channels * max(1, bits // 8))

    actual_data_bytes = max(0, size - int(data_offset))
    data_bytes_for_audio = min(actual_data_bytes, data_size_declared) if data_size_declared else actual_data_bytes
    valid_data_bytes = data_bytes_for_audio - (data_bytes_for_audio % frame_bytes)

    if audio_format and audio_format != 1:
        issues.append(f"AUDIO_FORMAT_{audio_format}")
    if channels != CHANNELS:
        issues.append(f"CHANNELS_{channels}")
    if bits != BITS:
        issues.append(f"BITS_{bits}")
    if sample_rate not in (16_000, 48_000):
        issues.append(f"SAMPLE_RATE_{sample_rate}")
    if block_align and block_align != frame_bytes:
        issues.append("BLOCK_ALIGN_MISMATCH")
    expected_byte_rate = sample_rate * frame_bytes if sample_rate else 0
    if byte_rate and expected_byte_rate and byte_rate != expected_byte_rate:
        issues.append("BYTE_RATE_MISMATCH")
    if data_size_declared and actual_data_bytes < data_size_declared:
        issues.append("WAV_DATA_SIZE_TRUNCATED")
    if data_size_declared and data_size_declared % frame_bytes:
        issues.append("DECLARED_DATA_NOT_FRAME_ALIGNED")
    if data_bytes_for_audio % frame_bytes:
        issues.append("ACTUAL_DATA_NOT_FRAME_ALIGNED")
    # RIFF size is file size minus 8.  tinycap normally writes this correctly.
    if riff_declared_size and abs((riff_declared_size + 8) - size) > 1:
        issues.append("RIFF_SIZE_MISMATCH")

    return {
        "format": "RIFF",
        "header_issues": issues,
        "audio_format": audio_format,
        "channels": channels,
        "bits_per_sample": bits,
        "sample_rate_header": sample_rate,
        "sample_rate_effective": sample_rate,
        "byte_rate": byte_rate,
        "block_align": block_align,
        "riff_declared_size": riff_declared_size,
        "data_offset": int(data_offset),
        "data_size_declared": int(data_size_declared),
        "actual_data_bytes": int(actual_data_bytes),
        "valid_data_bytes": int(valid_data_bytes),
        "extra_data_bytes_after_declared": max(0, actual_data_bytes - data_size_declared) if data_size_declared else 0,
        "data_size_missing_bytes": max(0, data_size_declared - actual_data_bytes) if data_size_declared else 0,
        "trailing_partial_bytes": int(data_bytes_for_audio - valid_data_bytes),
        "sample_rate_source": "header",
    }


def parse_meta(path: Path, sr_default: int) -> dict[str, Any]:
    size = path.stat().st_size
    if size == 0:
        return {
            "format": "EMPTY_FILE",
            "header_issues": ["EMPTY_FILE_0_BYTES"],
            "audio_format": 0,
            "channels": CHANNELS,
            "bits_per_sample": BITS,
            "sample_rate_header": 0,
            "sample_rate_effective": sr_default,
            "byte_rate": 0,
            "block_align": FRAME_BYTES,
            "riff_declared_size": 0,
            "data_offset": 0,
            "data_size_declared": 0,
            "actual_data_bytes": 0,
            "valid_data_bytes": 0,
            "extra_data_bytes_after_declared": 0,
            "data_size_missing_bytes": 0,
            "trailing_partial_bytes": 0,
            "sample_rate_source": "directory_default",
        }

    wav = parse_wave(path)
    if wav:
        return wav

    with path.open("rb") as f:
        first44 = f.read(44)
    if size >= 44 and first44 == b"\x00" * 44 and (size - 44) % FRAME_BYTES == 0:
        data_offset = 44
        fmt = "ZEROED_WAV_HEADER_RAW"
        issues = ["ZEROED_WAV_HEADER"]
    else:
        data_offset = 0
        fmt = "RAW_OR_NON_RIFF"
        issues = ["NON_RIFF_WAV_HEADER"]

    actual_data_bytes = max(0, size - data_offset)
    valid_data_bytes = actual_data_bytes - (actual_data_bytes % FRAME_BYTES)
    if actual_data_bytes % FRAME_BYTES:
        issues.append("ACTUAL_DATA_NOT_FRAME_ALIGNED")

    return {
        "format": fmt,
        "header_issues": issues,
        "audio_format": 0,
        "channels": CHANNELS,
        "bits_per_sample": BITS,
        "sample_rate_header": 0,
        "sample_rate_effective": sr_default,
        "byte_rate": 0,
        "block_align": FRAME_BYTES,
        "riff_declared_size": 0,
        "data_offset": data_offset,
        "data_size_declared": actual_data_bytes,
        "actual_data_bytes": actual_data_bytes,
        "valid_data_bytes": valid_data_bytes,
        "extra_data_bytes_after_declared": 0,
        "data_size_missing_bytes": 0,
        "trailing_partial_bytes": actual_data_bytes - valid_data_bytes,
        "sample_rate_source": "directory_default",
    }


def sample_metrics(path: Path, meta: dict[str, Any], sample_frames: int = SAMPLE_FRAMES) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    channels = int(meta["channels"])
    bits = int(meta["bits_per_sample"])
    valid_bytes = int(meta["valid_data_bytes"])
    data_offset = int(meta["data_offset"])
    frame_bytes = channels * max(1, bits // 8)
    if channels != CHANNELS or bits != BITS or valid_bytes < frame_bytes:
        return np.zeros(CHANNELS), np.zeros(CHANNELS), np.ones(CHANNELS)
    frames = valid_bytes // frame_bytes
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
    remain = valid_bytes
    chunk_size = 1024 * 1024
    with path.open("rb") as f:
        f.seek(int(meta["data_offset"]))
        while remain > 0:
            chunk = f.read(min(chunk_size, remain))
            if not chunk:
                break
            if any(chunk):
                return True
            remain -= len(chunk)
    return False


def analyze_middle_loss(path: Path, meta: dict[str, Any], sr: int, channels_to_check: list[int]) -> list[dict[str, Any]]:
    channels = int(meta["channels"])
    bits = int(meta["bits_per_sample"])
    valid_bytes = int(meta["valid_data_bytes"])
    if channels != CHANNELS or bits != BITS or valid_bytes < FRAME_BYTES:
        return []

    frames = valid_bytes // FRAME_BYTES
    win = max(1, int(sr * WINDOW_SEC))
    nwin = frames // win
    if nwin < 8:
        return []
    usable_frames = nwin * win

    try:
        mm = np.memmap(path, dtype="<i2", mode="r", offset=int(meta["data_offset"]), shape=(frames * channels,))
        data = mm[: usable_frames * channels].reshape(nwin, win, channels)
        target = np.asarray(data[:, :, channels_to_check], dtype=np.float32)
        peak = np.max(np.abs(target), axis=1)
        rms = np.sqrt(np.mean(target * target, axis=1))
        nonzero = np.count_nonzero(target, axis=1) / float(win)
    except Exception:
        return []

    # A window is suspicious when a channel becomes exact/near zero, but only if
    # the same channel has active audio before and after the window.
    bad_ch = (peak == 0) | (nonzero < 0.001) | (rms < 20.0)
    ctx = max(1, int(0.6 / WINDOW_SEC))
    flagged = np.zeros_like(bad_ch, dtype=bool)
    for ci in range(len(channels_to_check)):
        idxs = np.flatnonzero(bad_ch[:, ci])
        for idx in idxs:
            pre = rms[max(0, idx - ctx) : idx, ci]
            post = rms[idx + 1 : min(nwin, idx + 1 + ctx), ci]
            if pre.size and post.size and float(pre.max()) > 300 and float(post.max()) > 300:
                flagged[idx, ci] = True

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
        runs.append(
            {
                "start_sec": round(start * WINDOW_SEC, 3),
                "end_sec": round(end * WINDOW_SEC, 3),
                "duration_sec": round((end - start) * WINDOW_SEC, 3),
                "channels": ";".join(f"ch{ch}" for ch in sorted(chset)),
                "channel_count": len(chset),
            }
        )
    return runs


def classify_shape(top: str, duration: float, rms: np.ndarray, peak: np.ndarray) -> tuple[bool, bool, bool, list[str]]:
    """Return (shape_candidate, true_disorder_like, whole_channel_loss, reasons)."""
    reasons: list[str] = []
    true_disorder = False
    whole_loss = False

    if top == CW_TOP:
        if rms[0] > 500:
            reasons.append("CW_CH0_ENERGY_HIGH")
        if rms[1] < 10_000:
            reasons.append("CW_CH1_LEVEL_LOW")
        if rms[2] < 500 or rms[3] < 500:
            reasons.append("CW_CH2_CH3_INACTIVE")
            whole_loss = True
        rel23 = abs(rms[2] - rms[3]) / max(1.0, rms[2], rms[3])
        if rel23 > 0.08:
            reasons.append("CW_CH2_CH3_MISMATCH")
        if rms[5] < 1_000:
            reasons.append("CW_CH5_INACTIVE")
            whole_loss = True
        for ch in (4, 6, 7):
            if rms[ch] > 100 or peak[ch] > 1_000:
                reasons.append(f"CW_CH{ch}_NOT_SILENT")
        if duration >= 5 and rms[6] < 500 and rms[7] > 10_000 and sum(1 for i in range(6) if rms[i] > 1_000) >= 4:
            true_disorder = True
            reasons.append("TRUE_DISORDER_LIKE_1_2_TO_7_8")
    else:
        if sum(1 for i in range(6) if rms[i] > 1_000) >= 5 and rms[6] < 500 and rms[7] > 10_000:
            true_disorder = True
            reasons.append("TRUE_DISORDER_LIKE_1_2_TO_7_8")
        if rms[0] > 1_000:
            reasons.append("CH0_ENERGY_HIGH")
        if rms[1] < 10_000:
            reasons.append("CH1_LEVEL_LOW")
        if rms[2] < 500 or rms[3] < 500:
            reasons.append("CH2_CH3_INACTIVE")
            whole_loss = True
        rel23 = abs(rms[2] - rms[3]) / max(1.0, rms[2], rms[3])
        if rel23 > 0.08:
            reasons.append("CH2_CH3_RMS_MISMATCH")
        group = rms[4:8]
        if np.any(group < 500):
            reasons.append("CH4_7_LEVEL_LOW_OR_MISSING")
            whole_loss = True
        spread = float(np.max(group) - np.min(group)) / max(1.0, float(np.max(group)))
        if spread > 0.15:
            reasons.append("CH4_7_RMS_SPREAD")

    return bool(reasons), true_disorder, whole_loss, reasons


def analyze_one(path: Path, source_root: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rel_path = path.relative_to(source_root)
    rel = str(rel_path)
    top = rel_path.parts[0] if rel_path.parts else ""
    sr_default = expected_sr(top)
    meta = parse_meta(path, sr_default)
    sr = int(meta["sample_rate_effective"] or sr_default)
    frame_bytes = int(meta["channels"]) * max(1, int(meta["bits_per_sample"]) // 8)
    frames = int(meta["valid_data_bytes"]) // frame_bytes if frame_bytes else 0
    duration = frames / float(sr) if sr and frames else 0.0

    reasons: list[str] = []
    categories: set[str] = set()
    header_issues = list(meta.get("header_issues", []))
    if header_issues:
        reasons.extend(header_issues)
        categories.add("header_issue")
    if int(meta["sample_rate_header"] or 0) and int(meta["sample_rate_header"]) != sr_default:
        reasons.append("SAMPLE_RATE_HEADER_NOT_DIRECTORY_EXPECTED")
        categories.add("header_issue")

    if frames <= 0:
        reasons.append("NO_PCM_FRAMES")
        categories.add("empty_audio")
    if int(meta["data_size_missing_bytes"]) > 0:
        reasons.append("WAV_DATA_SIZE_TRUNCATED")
        categories.add("data_missing")
    if int(meta["trailing_partial_bytes"]) > 0:
        reasons.append("PARTIAL_FRAME_BYTES")
        categories.add("data_missing")

    rms, peak, zero = sample_metrics(path, meta)
    all_zero_exact = False
    max_rms = float(np.max(rms))
    max_peak = float(np.max(peak))
    if frames > 0 and max_peak <= 0.0:
        all_zero_exact = not exact_has_nonzero(path, meta)
        if all_zero_exact:
            reasons.append("ALL_ZERO_AUDIO")
            categories.add("empty_audio")
    elif frames > 0 and max_rms <= 20.0:
        # Normal files in this batch are separated by a large energy gap
        # (active channels are normally thousands to ~20k RMS).  <=20 RMS is
        # treated as no effective recorded audio even if there are tiny spikes.
        reasons.append("LOW_ENERGY_NO_EFFECTIVE_AUDIO")
        categories.add("empty_audio")

    whole_loss_channels: list[int] = []
    middle_runs: list[dict[str, Any]] = []
    shape = False
    true_disorder = False
    whole_loss_shape = False
    shape_reasons: list[str] = []
    if "empty_audio" not in categories and frames > 0:
        for ch in active_channels(top):
            if float(peak[ch]) <= 10.0 or float(rms[ch]) <= 1.0 or float(zero[ch]) > 0.999:
                whole_loss_channels.append(ch)
        if whole_loss_channels:
            reasons.append("WHOLE_ACTIVE_CHANNEL_LOSS")
            categories.add("data_missing")
        middle_runs = analyze_middle_loss(path, meta, sr, active_channels(top))
        if middle_runs:
            reasons.append("MIDDLE_DATA_LOSS")
            categories.add("data_missing")
        shape, true_disorder, whole_loss_shape, shape_reasons = classify_shape(top, duration, rms, peak)
        if shape:
            reasons.append("CHANNEL_SHAPE_ABNORMAL")
            categories.add("channel_shape")
        if true_disorder:
            reasons.append("TRUE_DISORDER_LIKE")
            categories.add("channel_disorder")
        if whole_loss_shape and "WHOLE_ACTIVE_CHANNEL_LOSS" not in reasons:
            reasons.append("WHOLE_CHANNEL_AUDIO_LOSS_BY_SHAPE")
            categories.add("data_missing")

    row: dict[str, Any] = {
        "relative_path": rel,
        "top": top,
        "device_group": device_group(top),
        "format": meta["format"],
        "sample_rate_expected_by_dir": sr_default,
        "sample_rate_header": int(meta["sample_rate_header"] or 0),
        "sample_rate_effective": sr,
        "sample_rate_source": meta["sample_rate_source"],
        "channels": int(meta["channels"]),
        "bits_per_sample": int(meta["bits_per_sample"]),
        "size_bytes": path.stat().st_size,
        "riff_declared_size": int(meta["riff_declared_size"] or 0),
        "data_offset": int(meta["data_offset"]),
        "data_size_declared": int(meta["data_size_declared"]),
        "actual_data_bytes": int(meta["actual_data_bytes"]),
        "valid_data_bytes": int(meta["valid_data_bytes"]),
        "data_size_missing_bytes": int(meta["data_size_missing_bytes"]),
        "extra_data_bytes_after_declared": int(meta["extra_data_bytes_after_declared"]),
        "trailing_partial_bytes": int(meta["trailing_partial_bytes"]),
        "frames": frames,
        "duration_sec": round(duration, 6),
        "empty_audio": 1 if "empty_audio" in categories else 0,
        "header_issue": 1 if "header_issue" in categories else 0,
        "data_missing": 1 if "data_missing" in categories else 0,
        "whole_channel_loss": 1 if whole_loss_channels or whole_loss_shape else 0,
        "whole_loss_channels": ";".join(f"ch{ch}" for ch in whole_loss_channels),
        "middle_data_loss": 1 if middle_runs else 0,
        "middle_loss_run_count": len(middle_runs),
        "middle_loss_ranges": ";".join(f"{r['start_sec']:.1f}-{r['end_sec']:.1f}s({r['channels']})" for r in middle_runs),
        "channel_shape_candidate": 1 if shape else 0,
        "true_disorder_like": 1 if true_disorder else 0,
        "header_issues": "|".join(header_issues),
        "shape_reasons": "|".join(shape_reasons),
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


def summarize(rows: list[dict[str, Any]], run_rows: list[dict[str, Any]], source_root: Path) -> dict[str, Any]:
    by_top: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_sample_rate: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    reason_counter: Counter[str] = Counter()
    shape_reason_counter: Counter[str] = Counter()
    header_reason_counter: Counter[str] = Counter()
    total_bytes = 0
    for row in rows:
        total_bytes += int(row["size_bytes"])
        top = str(row["top"])
        target = by_top[top]
        target["total"] += 1
        target["normal"] += 1 if row["status"] == "OK" else 0
        target["abnormal"] += 1 if row["status"] != "OK" else 0
        target["empty_audio"] += int(row["empty_audio"])
        target["header_issue"] += int(row["header_issue"])
        target["data_missing"] += int(row["data_missing"])
        target["whole_channel_loss"] += int(row["whole_channel_loss"])
        target["middle_data_loss"] += int(row["middle_data_loss"])
        target["channel_shape_candidate"] += int(row["channel_shape_candidate"])
        target["true_disorder_like"] += int(row["true_disorder_like"])
        target[f"sr_{row['sample_rate_effective']}"] += 1
        sr_key = f"{row['sample_rate_effective']}_{row['sample_rate_source']}"
        by_sample_rate[top][sr_key] += 1
        for reason in str(row["reasons"]).split("|"):
            if reason:
                reason_counter[reason] += 1
        for reason in str(row["shape_reasons"]).split("|"):
            if reason:
                shape_reason_counter[reason] += 1
        for reason in str(row["header_issues"]).split("|"):
            if reason:
                header_reason_counter[reason] += 1

    total = len(rows)
    abnormal = sum(1 for r in rows if r["status"] != "OK")
    return {
        "source_root": str(source_root),
        "total_files": total,
        "total_bytes": total_bytes,
        "normal_files": total - abnormal,
        "abnormal_files": abnormal,
        "empty_audio_files": sum(int(r["empty_audio"]) for r in rows),
        "header_issue_files": sum(int(r["header_issue"]) for r in rows),
        "data_missing_files": sum(int(r["data_missing"]) for r in rows),
        "whole_channel_loss_files": sum(int(r["whole_channel_loss"]) for r in rows),
        "middle_data_loss_files": sum(int(r["middle_data_loss"]) for r in rows),
        "middle_data_loss_runs": len(run_rows),
        "channel_shape_candidate_files": sum(int(r["channel_shape_candidate"]) for r in rows),
        "true_disorder_like_files": sum(int(r["true_disorder_like"]) for r in rows),
        "by_top": {k: dict(v) for k, v in sorted(by_top.items())},
        "sample_rate_by_top": {k: dict(v) for k, v in sorted(by_sample_rate.items())},
        "reason_counts": reason_counter.most_common(),
        "shape_reason_counts": shape_reason_counter.most_common(),
        "header_issue_counts": header_reason_counter.most_common(),
    }


def pct(num: int | float, den: int | float, digits: int = 2) -> str:
    return f"{(float(num) / float(den) * 100) if den else 0:.{digits}f}%"


def make_markdown(summary: dict[str, Any], rows: list[dict[str, Any]], prefix: Path) -> str:
    lines: list[str] = []
    total = int(summary["total_files"])
    lines.append("# fw0601 音频空白/丢失/通道错乱分析报告")
    lines.append("")
    lines.append(f"- 源目录：`{summary['source_root']}`")
    lines.append(f"- 分析文件数：{total:,} 个，合计 {int(summary['total_bytes']):,} 字节")
    lines.append(f"- 正常：{int(summary['normal_files']):,} 个；异常去重：{int(summary['abnormal_files']):,} 个（{pct(summary['abnormal_files'], total)}）")
    lines.append(f"- 空白/近空白录音：{int(summary['empty_audio_files']):,} 个")
    lines.append(f"- 音频丢失/缺失：{int(summary['data_missing_files']):,} 个；其中中间数据丢失 {int(summary['middle_data_loss_files']):,} 个 / {int(summary['middle_data_loss_runs']):,} 段，整通道缺失 {int(summary['whole_channel_loss_files']):,} 个")
    lines.append(f"- 通道错乱候选：{int(summary['true_disorder_like_files']):,} 个；通道形态异常候选：{int(summary['channel_shape_candidate_files']):,} 个")
    lines.append(f"- WAV 头/格式异常：{int(summary['header_issue_files']):,} 个")
    lines.append("")

    lines.append("## 采样率结论")
    lines.append("")
    lines.append("- 从有效 WAV 头看：`oburecord_cw` 为 48 kHz / 8ch / 16bit；其他 `oburecord*` 目录为 16 kHz / 8ch / 16bit。")
    lines.append("- 对少量无有效 WAV 头文件，报告中按目录口径推定采样率：`oburecord_cw` 推定 48 kHz，其余推定 16 kHz；这些文件已单独计入头/格式异常。")
    lines.append("")
    lines.append("| 目录 | 总数 | 16k | 48k | 头/格式异常 | 空白 | 音频丢失 | 通道错乱候选 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for top, item in summary["by_top"].items():
        lines.append(
            f"| {top} | {item.get('total', 0):,} | {item.get('sr_16000', 0):,} | {item.get('sr_48000', 0):,} | "
            f"{item.get('header_issue', 0):,} | {item.get('empty_audio', 0):,} | {item.get('data_missing', 0):,} | {item.get('true_disorder_like', 0):,} |"
        )
    lines.append("")

    def add_examples(title: str, subset: list[dict[str, Any]], limit: int = 40) -> None:
        lines.append(f"## {title}")
        lines.append("")
        if not subset:
            lines.append("- 无")
            lines.append("")
            return
        for row in subset[:limit]:
            lines.append(
                f"- `{row['relative_path']}`：{row['reasons']}，时长 {row['duration_sec']}s，"
                f"sr={row['sample_rate_effective']}，size={int(row['size_bytes']):,}"
            )
        if len(subset) > limit:
            lines.append(f"- 其余 {len(subset) - limit:,} 条见 CSV 明细。")
        lines.append("")

    add_examples("空白/近空白录音清单", [r for r in rows if int(r["empty_audio"])])
    add_examples("音频丢失/缺失清单", [r for r in rows if int(r["data_missing"])])
    add_examples("通道错乱候选清单", [r for r in rows if int(r["true_disorder_like"])])
    add_examples("头/格式异常清单", [r for r in rows if int(r["header_issue"])])

    lines.append("## 输出文件")
    lines.append("")
    lines.append(f"- 逐文件明细：`{prefix}_file_detail.csv`")
    lines.append(f"- 异常清单：`{prefix}_anomalies.csv`")
    lines.append(f"- 中间丢失段：`{prefix}_middle_loss_runs.csv`")
    lines.append(f"- 汇总 JSON：`{prefix}_summary.json`")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(DEFAULT_SOURCE_ROOT), help="Audio root to scan")
    parser.add_argument("--out", default=str(DEFAULT_OUT_DIR), help="Output directory")
    parser.add_argument("--prefix", default="fw0601_audio_analysis", help="Output file prefix")
    args = parser.parse_args()

    source_root = Path(args.root)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    files = audio_files(source_root)
    print(json.dumps({"stage": "scan", "source_root": str(source_root), "files": len(files)}, ensure_ascii=False), flush=True)

    rows: list[dict[str, Any]] = []
    run_rows: list[dict[str, Any]] = []
    for idx, path in enumerate(files, 1):
        try:
            row, runs = analyze_one(path, source_root)
        except Exception as exc:  # noqa: BLE001
            rel = str(path.relative_to(source_root))
            top = path.relative_to(source_root).parts[0] if path.relative_to(source_root).parts else ""
            row = {
                "relative_path": rel,
                "top": top,
                "device_group": device_group(top),
                "format": "ANALYZE_ERROR",
                "sample_rate_expected_by_dir": expected_sr(top),
                "sample_rate_header": 0,
                "sample_rate_effective": expected_sr(top),
                "sample_rate_source": "directory_default",
                "channels": CHANNELS,
                "bits_per_sample": BITS,
                "size_bytes": path.stat().st_size if path.exists() else 0,
                "riff_declared_size": 0,
                "data_offset": 0,
                "data_size_declared": 0,
                "actual_data_bytes": 0,
                "valid_data_bytes": 0,
                "data_size_missing_bytes": 0,
                "extra_data_bytes_after_declared": 0,
                "trailing_partial_bytes": 0,
                "frames": 0,
                "duration_sec": 0,
                "empty_audio": 0,
                "header_issue": 1,
                "data_missing": 1,
                "whole_channel_loss": 0,
                "whole_loss_channels": "",
                "middle_data_loss": 0,
                "middle_loss_run_count": 0,
                "middle_loss_ranges": "",
                "channel_shape_candidate": 0,
                "true_disorder_like": 0,
                "header_issues": "ANALYZE_ERROR",
                "shape_reasons": "",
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

    summary = summarize(rows, run_rows, source_root)
    prefix = out_dir / f"{args.prefix}_{ts}"
    detail_csv = Path(str(prefix) + "_file_detail.csv")
    anomalies_csv = Path(str(prefix) + "_anomalies.csv")
    middle_csv = Path(str(prefix) + "_middle_loss_runs.csv")
    empty_csv = Path(str(prefix) + "_empty_files.csv")
    disorder_csv = Path(str(prefix) + "_channel_disorder_candidates.csv")
    summary_json = Path(str(prefix) + "_summary.json")
    report_md = Path(str(prefix) + "_report.md")

    write_csv(detail_csv, rows)
    write_csv(anomalies_csv, [r for r in rows if r["status"] != "OK"], fieldnames=list(rows[0].keys()) if rows else None)
    write_csv(middle_csv, run_rows)
    write_csv(empty_csv, [r for r in rows if int(r["empty_audio"])], fieldnames=list(rows[0].keys()) if rows else None)
    write_csv(disorder_csv, [r for r in rows if int(r["true_disorder_like"])], fieldnames=list(rows[0].keys()) if rows else None)

    summary.update(
        {
            "elapsed_sec": round(time.time() - started, 3),
            "detail_csv": str(detail_csv),
            "anomalies_csv": str(anomalies_csv),
            "middle_loss_runs_csv": str(middle_csv),
            "empty_files_csv": str(empty_csv),
            "channel_disorder_candidates_csv": str(disorder_csv),
            "summary_json": str(summary_json),
            "report_md": str(report_md),
        }
    )
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    report_md.write_text(make_markdown(summary, rows, prefix), encoding="utf-8")
    (out_dir / f"{args.prefix}_latest_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / f"{args.prefix}_latest_report.md").write_text(make_markdown(summary, rows, prefix), encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
