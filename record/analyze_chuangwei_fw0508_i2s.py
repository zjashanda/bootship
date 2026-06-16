# -*- coding: utf-8 -*-
"""分析 F:\\record\\fw0508\\创维 的 I2S 录音并归档异常文件。

创维口径：48kHz、8通道、16bit；ch0 低电平，ch1 高电平，
ch2/ch3 为匹配回采，ch5 为活跃回采，ch4/ch6/ch7 应静音。
"""
from __future__ import annotations

import csv
import json
import shutil
import struct
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(r"D:\revolution4s\obu\bootship")
SOURCE_ROOT = Path(r"F:\record\fw0508\创维")
TARGET_DIR = SOURCE_ROOT / "0509yc" / "i2s"
EXPECTED_SR = 48000
FORCE_SR_48K = True
CHANNELS = 8
BITS = 16
ACTIVE_CHANNELS = [2, 3, 5]
SILENT_CHANNELS = [4, 6, 7]
EXCLUDE_DIRS = {"0509yc", "i2s", "异常", "yichang", "analysis_results", "errRecord"}


def scan_audio_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".pcm", ".wav", ".raw"}:
            continue
        rel_parts = set(path.relative_to(root).parts[:-1])
        if rel_parts & EXCLUDE_DIRS:
            continue
        files.append(path)
    return sorted(files)


def parse_audio(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    meta = {
        "format": "RAW",
        "sample_rate": EXPECTED_SR,
        "header_sample_rate": EXPECTED_SR,
        "channels": CHANNELS,
        "bits_per_sample": BITS,
        "data_offset": 0,
        "actual_data_bytes": len(data),
        "riff_data_size": None,
    }
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        meta["format"] = "RIFF"
        pos = 12
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            chunk_size = int.from_bytes(data[pos + 4 : pos + 8], "little", signed=False)
            cstart = pos + 8
            cend = min(cstart + chunk_size, len(data))
            if chunk_id == b"fmt " and chunk_size >= 16:
                fmt = data[cstart : cstart + 16]
                _audio_fmt, ch, sr, _byte_rate, _block_align, bits = struct.unpack("<HHIIHH", fmt)
                meta["header_sample_rate"] = int(sr)
                meta["sample_rate"] = EXPECTED_SR if FORCE_SR_48K else int(sr)
                meta["channels"] = int(ch)
                meta["bits_per_sample"] = int(bits)
            elif chunk_id == b"data":
                meta["data_offset"] = cstart
                meta["riff_data_size"] = int(chunk_size)
                meta["actual_data_bytes"] = max(0, cend - cstart)
                break
            pos = cend + (chunk_size % 2)
    return {"bytes": data, "meta": meta}


def to_frames(data: bytes, meta: dict[str, Any]) -> tuple[np.ndarray, int, int]:
    channels = int(meta["channels"] or CHANNELS)
    bits = int(meta["bits_per_sample"] or BITS)
    frame_bytes = channels * max(1, bits // 8)
    start = int(meta["data_offset"])
    size = int(meta["actual_data_bytes"])
    valid_size = size - (size % frame_bytes) if frame_bytes else 0
    if bits != 16 or channels <= 0 or valid_size <= 0:
        return np.zeros((0, max(1, channels)), dtype=np.int16), valid_size, size - valid_size
    raw = np.frombuffer(data[start : start + valid_size], dtype="<i2")
    frames = raw.size // channels
    return raw[: frames * channels].reshape(frames, channels), valid_size, size - valid_size


def rms(vals: np.ndarray) -> float:
    if vals.size == 0:
        return 0.0
    x = vals.astype(np.float64)
    return float(np.sqrt(np.mean(x * x)))


def analyze_dropout(frames: np.ndarray, sr: int) -> list[dict[str, Any]]:
    if frames.shape[0] == 0:
        return []
    win = max(1, int(sr * 0.1))
    nwin = frames.shape[0] // win
    if nwin <= 0:
        return []
    exact_flags: list[list[int]] = []
    near_flags: list[list[int]] = []
    active_rms_max: list[float] = []
    for idx in range(nwin):
        seg = frames[idx * win : (idx + 1) * win, :]
        exact: list[int] = []
        near: list[int] = []
        rms_values: list[float] = []
        for ch in ACTIVE_CHANNELS:
            vals = seg[:, ch]
            peak = int(np.max(np.abs(vals))) if vals.size else 0
            nonzero_ratio = float(np.count_nonzero(vals)) / float(vals.size) if vals.size else 0.0
            ch_rms = rms(vals)
            rms_values.append(ch_rms)
            if peak == 0 or nonzero_ratio < 0.001:
                exact.append(ch)
            if ch_rms < 20.0:
                near.append(ch)
        exact_flags.append(exact)
        near_flags.append(near)
        active_rms_max.append(max(rms_values) if rms_values else 0.0)

    bad = []
    for idx in range(nwin):
        exact_count = len(exact_flags[idx])
        near_count = len(near_flags[idx])
        is_bad = exact_count >= 2 or near_count >= 3
        if not is_bad:
            bad.append(False)
            continue
        pre = active_rms_max[max(0, idx - 6) : idx]
        post = active_rms_max[idx + 1 : min(nwin, idx + 7)]
        # 避免把开头/结尾自然无声或全段无效误判为中间掉数。
        has_context = bool(pre and post and max(pre) > 300 and max(post) > 300)
        bad.append(has_context)

    runs: list[dict[str, Any]] = []
    idx = 0
    while idx < nwin:
        if not bad[idx]:
            idx += 1
            continue
        start = idx
        exact_union: set[int] = set()
        near_union: set[int] = set()
        max_exact = 0
        max_near = 0
        while idx < nwin and bad[idx]:
            exact_union.update(exact_flags[idx])
            near_union.update(near_flags[idx])
            max_exact = max(max_exact, len(exact_flags[idx]))
            max_near = max(max_near, len(near_flags[idx]))
            idx += 1
        end = idx
        runs.append(
            {
                "start_sec": round(start * 0.1, 3),
                "end_sec": round(end * 0.1, 3),
                "duration_sec": round((end - start) * 0.1, 3),
                "max_exact_no_data_count": max_exact,
                "max_near_no_data_count": max_near,
                "exact_no_data_channels_union": ";".join(f"ch{x}" for x in sorted(exact_union)),
                "near_no_data_channels_union": ";".join(f"ch{x}" for x in sorted(near_union)),
            }
        )
    return runs


def analyze_one(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rel = str(path.relative_to(SOURCE_ROOT))
    session = path.relative_to(SOURCE_ROOT).parts[0]
    parsed = parse_audio(path)
    meta = parsed["meta"]
    frames, valid_data_bytes, trailing_bytes = to_frames(parsed["bytes"], meta)
    sr = EXPECTED_SR if FORCE_SR_48K else int(meta["sample_rate"] or EXPECTED_SR)
    header_sr = int(meta.get("header_sample_rate") or sr)
    channels = int(meta["channels"] or CHANNELS)
    bits = int(meta["bits_per_sample"] or BITS)
    duration = float(frames.shape[0]) / float(sr) if sr and frames.shape[0] else 0.0
    reasons: list[str] = []
    if meta["format"] != "RIFF":
        reasons.append("RAW_OR_MISSING_WAV_HEADER")
    # 创维按 48kHz 口径强制分析；部分文件头历史写成 16kHz 时不直接作为异常原因。
    if channels != CHANNELS:
        reasons.append(f"CHANNELS_{channels}")
    if bits != BITS:
        reasons.append(f"BITS_{bits}")
    if frames.shape[0] == 0:
        reasons.append("NO_PCM_FRAMES")
    if trailing_bytes:
        reasons.append("TRAILING_PARTIAL_FRAME_BYTES")
    if duration and not (45.0 <= duration <= 55.0):
        reasons.append(f"DURATION_OUTLIER_{duration:.3f}s")

    row: dict[str, Any] = {
        "relative_path": rel,
        "file": path.name,
        "session": session,
        "size_bytes": path.stat().st_size,
        "format": meta["format"],
        "sample_rate": sr,
        "header_sample_rate": header_sr,
        "channels": channels,
        "bits_per_sample": bits,
        "actual_data_bytes": int(meta["actual_data_bytes"]),
        "frames": int(frames.shape[0]),
        "duration_sec": round(duration, 6),
    }
    if frames.shape[0] > 0 and channels == CHANNELS:
        # 全量指标；单文件约 38MB，内存可控。
        for ch in range(CHANNELS):
            vals = frames[:, ch]
            row[f"rms_ch{ch}"] = round(rms(vals), 3)
            row[f"peak_ch{ch}"] = int(np.max(np.abs(vals))) if vals.size else 0
            row[f"zero_ratio_ch{ch}"] = round(float(np.count_nonzero(vals == 0)) / float(vals.size), 6)
        diff23 = abs(float(row["rms_ch2"]) - float(row["rms_ch3"]))
        row["diff_rms_2_3"] = round(diff23, 3)
        row["diff_rms_4_6"] = round(abs(float(row["rms_ch4"]) - float(row["rms_ch6"])), 3)
        row["diff_rms_4_7"] = round(abs(float(row["rms_ch4"]) - float(row["rms_ch7"])), 3)

        if float(row["rms_ch0"]) > 500:
            reasons.append("CH0_ENERGY_HIGH")
        if float(row["rms_ch1"]) < 10000:
            reasons.append("CH1_LEVEL_LOW")
        if float(row["rms_ch2"]) < 500 or float(row["rms_ch3"]) < 500:
            reasons.append("CH2_CH3_INACTIVE")
        rel_diff23 = diff23 / max(1.0, float(row["rms_ch2"]), float(row["rms_ch3"]))
        if rel_diff23 > 0.05:
            reasons.append("CH2_CH3_RMS_MISMATCH")
        if float(row["rms_ch5"]) < 1000:
            reasons.append("CH5_INACTIVE")
        for ch in SILENT_CHANNELS:
            if float(row[f"rms_ch{ch}"]) > 100 or int(row[f"peak_ch{ch}"]) > 1000:
                reasons.append(f"CH{ch}_NOT_SILENT")
    else:
        for ch in range(CHANNELS):
            row[f"rms_ch{ch}"] = 0.0
            row[f"peak_ch{ch}"] = 0
            row[f"zero_ratio_ch{ch}"] = 1.0
        row["diff_rms_2_3"] = 0.0
        row["diff_rms_4_6"] = 0.0
        row["diff_rms_4_7"] = 0.0

    dropout_runs = analyze_dropout(frames, sr) if channels == CHANNELS and bits == BITS and sr == EXPECTED_SR else []
    if dropout_runs:
        reasons.append("LOCAL_ACTIVE_CHANNEL_DROPOUT")

    row["dropout_run_count"] = len(dropout_runs)
    row["dropout_ranges"] = ";".join(f"{r['start_sec']:.1f}-{r['end_sec']:.1f}s" for r in dropout_runs)
    row["status"] = "ABNORMAL" if reasons else "OK"
    row["reasons"] = "|".join(reasons)

    run_rows: list[dict[str, Any]] = []
    for run in dropout_runs:
        run_rows.append(
            {
                "relative_path": rel,
                "file": path.name,
                "session": session,
                **run,
            }
        )
    return row, run_rows


def unique_destination(rel: str) -> Path:
    rel_path = Path(rel)
    session = rel_path.parts[0] if len(rel_path.parts) > 1 else "root"
    name = f"{session}_{rel_path.name}"
    dest = TARGET_DIR / name
    idx = 1
    while dest.exists():
        dest = TARGET_DIR / f"{dest.stem}_dup{idx}{dest.suffix}"
        idx += 1
    return dest


def main() -> None:
    start_time = time.time()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    files = scan_audio_files(SOURCE_ROOT)
    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    # 该目录仅用于本轮创维 I2S 异常归档，重跑时清掉旧结果避免残留误导。
    if TARGET_DIR.resolve() == (SOURCE_ROOT / "0509yc" / "i2s").resolve():
        for old_file in TARGET_DIR.iterdir():
            if old_file.is_file():
                old_file.unlink()

    file_rows: list[dict[str, Any]] = []
    dropout_rows: list[dict[str, Any]] = []
    copy_rows: list[dict[str, Any]] = []
    for idx, path in enumerate(files, 1):
        row, runs = analyze_one(path)
        file_rows.append(row)
        dropout_rows.extend(runs)
        if idx == 1 or idx % 50 == 0 or idx == len(files):
            print(json.dumps({"stage": "analyze_chuangwei", "processed": idx, "total": len(files), "abnormal": sum(1 for r in file_rows if r["status"] != "OK")}, ensure_ascii=False), flush=True)

    abnormal_rows = [r for r in file_rows if r["status"] != "OK"]
    copy_ok = 0
    copy_failed = 0
    copy_bytes = 0
    for row in abnormal_rows:
        src = SOURCE_ROOT / Path(row["relative_path"])
        dest = unique_destination(row["relative_path"])
        status = "PENDING"
        src_size = src.stat().st_size if src.exists() else None
        dest_size = None
        try:
            if not src.exists():
                status = "MISSING_SOURCE"
                copy_failed += 1
            else:
                shutil.copy2(src, dest)
                dest_size = dest.stat().st_size
                if src_size == dest_size:
                    status = "OK"
                    copy_ok += 1
                    copy_bytes += int(dest_size)
                else:
                    status = "SIZE_MISMATCH"
                    copy_failed += 1
        except Exception as exc:  # noqa: BLE001
            status = f"COPY_ERROR:{exc}"
            copy_failed += 1
        copy_rows.append(
            {
                "source": str(src),
                "relative_path": row["relative_path"],
                "destination": str(dest),
                "source_size": src_size,
                "destination_size": dest_size,
                "status": status,
                "reasons": row["reasons"],
            }
        )

    prefix = ROOT / "record" / f"fw0508_chuangwei_i2s_analysis_{timestamp}"
    file_summary_csv = Path(str(prefix) + "_file_summary.csv")
    anomalies_csv = Path(str(prefix) + "_anomalies.csv")
    dropout_runs_csv = Path(str(prefix) + "_dropout_runs.csv")
    copy_csv = Path(str(prefix) + "_copy_to_i2s.csv")
    summary_json = Path(str(prefix) + "_summary.json")
    report_md = Path(str(prefix) + "_report.md")

    def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str] | None = None) -> None:
        if fieldnames is None:
            fieldnames = list(rows[0].keys()) if rows else ["relative_path"]
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    write_csv(file_summary_csv, file_rows)
    write_csv(anomalies_csv, abnormal_rows, list(file_rows[0].keys()) if file_rows else None)
    write_csv(dropout_runs_csv, dropout_rows, ["relative_path", "file", "session", "start_sec", "end_sec", "duration_sec", "max_exact_no_data_count", "max_near_no_data_count", "exact_no_data_channels_union", "near_no_data_channels_union"])
    write_csv(copy_csv, copy_rows, ["source", "relative_path", "destination", "source_size", "destination_size", "status", "reasons"])

    by_session: dict[str, dict[str, int]] = defaultdict(lambda: {"audio_files": 0, "abnormal_files": 0, "dropout_files": 0})
    for row in file_rows:
        sess = row["session"]
        by_session[sess]["audio_files"] += 1
        if row["status"] != "OK":
            by_session[sess]["abnormal_files"] += 1
        if int(row["dropout_run_count"]) > 0:
            by_session[sess]["dropout_files"] += 1

    reason_counter: Counter[str] = Counter()
    for row in abnormal_rows:
        for reason in str(row["reasons"]).split("|"):
            if reason:
                reason_counter[reason] += 1

    status_counts = Counter(str(row["status"]) for row in file_rows)
    dropout_file_count = sum(1 for row in file_rows if int(row["dropout_run_count"]) > 0)
    summary = {
        "root": str(SOURCE_ROOT),
        "target_dir": str(TARGET_DIR),
        "audio_file_count": len(file_rows),
        "abnormal_file_count": len(abnormal_rows),
        "dropout_file_count": dropout_file_count,
        "dropout_run_count": len(dropout_rows),
        "status_counts": dict(status_counts),
        "reason_counts": reason_counter.most_common(),
        "by_session": dict(sorted(by_session.items())),
        "copied": len(copy_rows),
        "copy_ok_files": copy_ok,
        "copy_failed": copy_failed,
        "copy_ok_bytes": copy_bytes,
        "file_summary_csv": str(file_summary_csv),
        "anomalies_csv": str(anomalies_csv),
        "dropout_runs_csv": str(dropout_runs_csv),
        "copy_map_csv": str(copy_csv),
        "summary_json": str(summary_json),
        "report_md": str(report_md),
        "elapsed_sec": round(time.time() - start_time, 3),
    }
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# fw0508 创维 I2S 录音补充分析报告",
        "",
        f"- 分析目录：`{SOURCE_ROOT}`",
        f"- 排除目录：`0509yc/i2s` 等归档目录",
        f"- 音频总数：{len(file_rows)}",
        f"- 异常文件：{len(abnormal_rows)}",
        f"- 局部活跃通道掉数文件：{dropout_file_count}",
        f"- 复制到 i2s 目录：{copy_ok} 个，失败 {copy_failed} 个",
        f"- 目标目录：`{TARGET_DIR}`",
        f"- 明细：`{file_summary_csv}`",
    ]
    report_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
