# -*- coding: utf-8 -*-
"""Deep quality recheck for the remaining fw0601 OBU/I2S audio files.

This script intentionally separates "known data loss" from channel disorder.
It looks for hidden quality issues in files that remain after deleting blank
audio and files with more than 10% data loss.
"""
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

ROOT = Path(r"H:\fw0528\0601")
OUT_DIR = Path(r"D:\revolution4s\obu\bootship\record")
CW_TOP = "oburecord_cw"
CHANNELS = 8
BITS = 16
FRAME_BYTES = CHANNELS * (BITS // 8)
MAX_SAMPLE_FRAMES = 240_000
AUDIO_EXTS = {".wav", ".pcm", ".raw"}
EXCLUDE_DIRS = {"errorData", "analysis_results", "record", "errRecord", "yichang", "异常", "异常音频"}


def expected_sr(top: str) -> int:
    return 48_000 if top == CW_TOP else 16_000


def replay_channels(top: str) -> list[int]:
    # 创维历史口径：ch2/ch3/ch5 为有效回采；其他 oburecord 目录：ch2-ch7 为回采。
    return [2, 3, 5] if top == CW_TOP else [2, 3, 4, 5, 6, 7]


def audio_files() -> list[Path]:
    out: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTS:
            continue
        rel_parts = path.relative_to(ROOT).parts[:-1]
        if any(part in EXCLUDE_DIRS or part.startswith("errRecord") for part in rel_parts):
            continue
        out.append(path)
    return sorted(out, key=lambda p: str(p.relative_to(ROOT)).lower())


def parse_wave(path: Path, sr_default: int) -> dict[str, Any]:
    size = path.stat().st_size
    if size == 0:
        return {
            "format": "EMPTY_FILE",
            "header_issues": ["EMPTY_FILE_0_BYTES"],
            "sample_rate": sr_default,
            "sample_rate_header": 0,
            "channels": CHANNELS,
            "bits": BITS,
            "data_offset": 0,
            "data_bytes": 0,
            "declared_data_bytes": 0,
            "missing_bytes": 0,
            "partial_bytes": 0,
        }
    with path.open("rb") as f:
        head = f.read(128 * 1024)
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        issues: list[str] = []
        riff_size = struct.unpack_from("<I", head, 4)[0]
        fmt: dict[str, Any] = {}
        data_offset: int | None = None
        data_size = 0
        pos = 12
        while pos + 8 <= len(head):
            cid = head[pos : pos + 4]
            csz = struct.unpack_from("<I", head, pos + 4)[0]
            cdata = pos + 8
            if cid == b"fmt " and csz >= 16 and cdata + 16 <= len(head):
                audio_format, channels, sr, byte_rate, block_align, bits = struct.unpack(
                    "<HHIIHH", head[cdata : cdata + 16]
                )
                fmt.update(
                    audio_format=audio_format,
                    channels=channels,
                    sample_rate=sr,
                    byte_rate=byte_rate,
                    block_align=block_align,
                    bits=bits,
                )
            elif cid == b"data":
                data_offset = cdata
                data_size = int(csz)
                break
            pos = cdata + csz + (csz & 1)
        if data_offset is None:
            data_offset = min(44, size)
            issues.append("MISSING_DATA_CHUNK")
        channels = int(fmt.get("channels", CHANNELS))
        bits = int(fmt.get("bits", BITS))
        sr = int(fmt.get("sample_rate", sr_default))
        frame_bytes = max(1, channels * max(1, bits // 8))
        actual = max(0, size - data_offset)
        valid = min(actual, data_size) if data_size else actual
        partial = valid % frame_bytes
        if int(fmt.get("audio_format", 1)) != 1:
            issues.append(f"AUDIO_FORMAT_{fmt.get('audio_format')}")
        if channels != CHANNELS:
            issues.append(f"CHANNELS_{channels}")
        if bits != BITS:
            issues.append(f"BITS_{bits}")
        if sr not in (16_000, 48_000):
            issues.append(f"SAMPLE_RATE_{sr}")
        if sr != sr_default:
            issues.append("SAMPLE_RATE_NOT_DIRECTORY_EXPECTED")
        if riff_size and abs((riff_size + 8) - size) > 1:
            issues.append("RIFF_SIZE_MISMATCH")
        if data_size and actual < data_size:
            issues.append("WAV_DATA_SIZE_TRUNCATED")
        if partial:
            issues.append("PARTIAL_FRAME_BYTES")
        return {
            "format": "RIFF",
            "header_issues": issues,
            "sample_rate": sr,
            "sample_rate_header": sr,
            "channels": channels,
            "bits": bits,
            "data_offset": int(data_offset),
            "data_bytes": int(valid - partial),
            "declared_data_bytes": int(data_size),
            "missing_bytes": max(0, int(data_size) - int(actual)) if data_size else 0,
            "partial_bytes": int(partial),
        }

    # A couple of files from this batch have a zeroed 44-byte header followed by valid PCM.
    if size >= 44 and head[:44] == b"\x00" * 44 and (size - 44) % FRAME_BYTES == 0:
        return {
            "format": "ZEROED_WAV_HEADER_RAW",
            "header_issues": ["ZEROED_WAV_HEADER"],
            "sample_rate": sr_default,
            "sample_rate_header": 0,
            "channels": CHANNELS,
            "bits": BITS,
            "data_offset": 44,
            "data_bytes": size - 44,
            "declared_data_bytes": size - 44,
            "missing_bytes": 0,
            "partial_bytes": 0,
        }
    partial = size % FRAME_BYTES
    return {
        "format": "RAW_OR_NON_RIFF",
        "header_issues": ["NON_RIFF_WAV_HEADER"] + (["PARTIAL_FRAME_BYTES"] if partial else []),
        "sample_rate": sr_default,
        "sample_rate_header": 0,
        "channels": CHANNELS,
        "bits": BITS,
        "data_offset": 0,
        "data_bytes": size - partial,
        "declared_data_bytes": size,
        "missing_bytes": 0,
        "partial_bytes": partial,
    }


def sample_audio(path: Path, meta: dict[str, Any]) -> np.ndarray:
    channels = int(meta["channels"])
    bits = int(meta["bits"])
    data_bytes = int(meta["data_bytes"])
    if channels != CHANNELS or bits != BITS or data_bytes < FRAME_BYTES:
        return np.zeros((0, CHANNELS), dtype=np.float64)
    frames = data_bytes // FRAME_BYTES
    mm = np.memmap(path, dtype="<i2", mode="r", offset=int(meta["data_offset"]), shape=(frames * channels,))
    arr = mm.reshape(frames, channels)
    if frames <= MAX_SAMPLE_FRAMES:
        return np.asarray(arr, dtype=np.float64)
    chunk = MAX_SAMPLE_FRAMES // 3
    mid = max(0, frames // 2 - chunk // 2)
    blocks = [
        np.asarray(arr[:chunk], dtype=np.float64),
        np.asarray(arr[mid : mid + chunk], dtype=np.float64),
        np.asarray(arr[-chunk:], dtype=np.float64),
    ]
    return np.vstack(blocks)


def corr(a: np.ndarray, b: np.ndarray) -> float:
    if a.size < 4 or b.size < 4:
        return 0.0
    a2 = a - float(np.mean(a))
    b2 = b - float(np.mean(b))
    den = float(np.sqrt(np.sum(a2 * a2) * np.sum(b2 * b2)))
    if den <= 1e-9:
        return 0.0
    return float(np.sum(a2 * b2) / den)


def analyze_one(path: Path) -> dict[str, Any]:
    rel = path.relative_to(ROOT)
    top = rel.parts[0] if rel.parts else ""
    sr_default = expected_sr(top)
    meta = parse_wave(path, sr_default)
    frames = int(meta["data_bytes"]) // FRAME_BYTES if int(meta["channels"]) == CHANNELS and int(meta["bits"]) == BITS else 0
    duration = frames / float(meta["sample_rate"]) if frames and int(meta["sample_rate"]) else 0.0
    data = sample_audio(path, meta)

    if data.size:
        rms = np.sqrt(np.mean(data * data, axis=0))
        mean = np.mean(data, axis=0)
        peak = np.max(np.abs(data), axis=0)
        zero = np.mean(data == 0, axis=0)
        clip = np.mean(np.abs(data) >= 32700, axis=0)
        near_clip = np.mean(np.abs(data) >= 32000, axis=0)
    else:
        rms = np.zeros(CHANNELS)
        mean = np.zeros(CHANNELS)
        peak = np.zeros(CHANNELS)
        zero = np.ones(CHANNELS)
        clip = np.zeros(CHANNELS)
        near_clip = np.zeros(CHANNELS)

    c23 = corr(data[:, 2], data[:, 3]) if data.size else 0.0
    c45 = corr(data[:, 4], data[:, 5]) if data.size else 0.0
    c46 = corr(data[:, 4], data[:, 6]) if data.size else 0.0
    c47 = corr(data[:, 4], data[:, 7]) if data.size else 0.0
    c56 = corr(data[:, 5], data[:, 6]) if data.size else 0.0
    c57 = corr(data[:, 5], data[:, 7]) if data.size else 0.0
    c67 = corr(data[:, 6], data[:, 7]) if data.size else 0.0

    active = replay_channels(top)
    replay_rms = [float(rms[ch]) for ch in active]
    replay_mean = [float(mean[ch]) for ch in active]
    replay_peak = [float(peak[ch]) for ch in active]
    replay_max_rms = max(replay_rms) if replay_rms else 0.0
    replay_min_rms = min(replay_rms) if replay_rms else 0.0
    replay_spread = (replay_max_rms - replay_min_rms) / max(1.0, replay_max_rms)

    issues: list[str] = []
    if meta["header_issues"]:
        issues.append("HEADER_OR_CONTAINER_ISSUE")
    if duration > 0 and duration < 3.0:
        issues.append("VERY_SHORT_RECORDING")
    if float(np.max(clip)) > 0:
        issues.append("DIGITAL_CLIPPING")
    elif float(np.max(near_clip)) > 0.001:
        issues.append("NEAR_CLIPPING_OVER_0_1P")

    # Ignore ch0/ch1 DC because they are marker/real-recording channels.  Check replay channels.
    if replay_mean and max(abs(x) for x in replay_mean) > 500:
        issues.append("REPLAY_DC_OFFSET_HIGH")
    if replay_peak and max(replay_peak) < 1000:
        issues.append("REPLAY_LEVEL_TOO_LOW")

    if top == CW_TOP:
        rel23 = abs(float(rms[2]) - float(rms[3])) / max(1.0, float(rms[2]), float(rms[3]))
        if c23 < 0.95 or rel23 > 0.10:
            issues.append("CW_CH2_CH3_CONSISTENCY_WEAK")
        # Do not flag ch4/ch6/ch7 silence for CW: that is the historical normal shape.
    else:
        rel23 = abs(float(rms[2]) - float(rms[3])) / max(1.0, float(rms[2]), float(rms[3]))
        group_corr_min = min(c45, c46, c47, c56, c57, c67)
        group_rms = [float(rms[ch]) for ch in (4, 5, 6, 7)]
        group_spread = (max(group_rms) - min(group_rms)) / max(1.0, max(group_rms))
        if c23 < 0.95 or rel23 > 0.10:
            issues.append("CH2_CH3_CONSISTENCY_WEAK")
        if group_corr_min < 0.95 or group_spread > 0.15:
            issues.append("CH4_7_GROUP_CONSISTENCY_WEAK")
        if float(rms[0]) > 1000 or float(rms[1]) < 10000:
            issues.append("CH0_CH1_MARKER_SHAPE_ATYPICAL")

    row: dict[str, Any] = {
        "relative_path": str(rel),
        "top": top,
        "format": meta["format"],
        "sample_rate": int(meta["sample_rate"]),
        "sample_rate_header": int(meta["sample_rate_header"]),
        "channels": int(meta["channels"]),
        "bits": int(meta["bits"]),
        "size_bytes": path.stat().st_size,
        "data_offset": int(meta["data_offset"]),
        "data_bytes": int(meta["data_bytes"]),
        "frames": frames,
        "duration_sec": round(duration, 6),
        "header_issues": "|".join(meta["header_issues"]),
        "clip_ratio_max": round(float(np.max(clip)), 8),
        "near_clip_ratio_max": round(float(np.max(near_clip)), 8),
        "replay_rms_min": round(replay_min_rms, 3),
        "replay_rms_max": round(replay_max_rms, 3),
        "replay_rms_spread": round(replay_spread, 6),
        "replay_abs_mean_max": round(max(abs(x) for x in replay_mean) if replay_mean else 0.0, 3),
        "corr_ch2_ch3": round(c23, 6),
        "corr_ch4_ch5": round(c45, 6),
        "corr_ch4_ch6": round(c46, 6),
        "corr_ch4_ch7": round(c47, 6),
        "corr_ch5_ch6": round(c56, 6),
        "corr_ch5_ch7": round(c57, 6),
        "corr_ch6_ch7": round(c67, 6),
        "hidden_issue": 1 if issues else 0,
        "issue_reasons": "|".join(dict.fromkeys(issues)),
    }
    for ch in range(CHANNELS):
        row[f"rms_ch{ch}"] = round(float(rms[ch]), 3)
        row[f"mean_ch{ch}"] = round(float(mean[ch]), 3)
        row[f"peak_ch{ch}"] = int(peak[ch])
        row[f"zero_ratio_ch{ch}"] = round(float(zero[ch]), 6)
    return row


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str] | None = None) -> None:
    if fieldnames is None:
        fieldnames = list(rows[0].keys()) if rows else ["relative_path"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def pct(num: int | float, den: int | float) -> str:
    return f"{(float(num) / float(den) * 100) if den else 0:.2f}%"


def make_report(summary: dict[str, Any], issue_rows: list[dict[str, Any]], prefix: Path) -> str:
    lines = [
        "# fw0601 剩余音频隐藏问题复查报告",
        "",
        f"- 源目录：`{ROOT}`",
        f"- 检查文件：{summary['total_files']:,} 个",
        f"- 隐藏问题候选：{summary['hidden_issue_files']:,} 个（{pct(summary['hidden_issue_files'], summary['total_files'])}）",
        f"- 削顶/饱和：{summary['clipping_files']:,} 个",
        f"- 回采通道 DC 偏置过高：{summary['dc_offset_files']:,} 个",
        f"- 通道一致性/标记位形态候选：{summary['consistency_or_marker_files']:,} 个",
        f"- 头/容器异常或短录音：{summary['header_or_short_files']:,} 个",
        "",
        "## 分目录统计",
        "",
        "| 目录 | 总数 | 候选 | 头/短录音 | 削顶 | DC 偏置 | 一致性/标记位 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for top, item in summary["by_top"].items():
        lines.append(
            f"| {top} | {item.get('total', 0):,} | {item.get('hidden', 0):,} | {item.get('header_or_short', 0):,} | "
            f"{item.get('clipping', 0):,} | {item.get('dc_offset', 0):,} | {item.get('consistency_or_marker', 0):,} |"
        )
    lines.extend(["", "## 候选样例", ""])
    if not issue_rows:
        lines.append("- 未发现额外隐藏问题候选。")
    else:
        for row in issue_rows[:80]:
            lines.append(
                f"- `{row['relative_path']}`：{row['issue_reasons']}，时长 {row['duration_sec']}s，"
                f"回采 RMS {row['replay_rms_min']}~{row['replay_rms_max']}，DC max {row['replay_abs_mean_max']}"
            )
        if len(issue_rows) > 80:
            lines.append(f"- 其余 {len(issue_rows) - 80:,} 条见 CSV。")
    lines.extend(
        [
            "",
            "## 输出文件",
            "",
            f"- 逐文件指标：`{prefix}_detail.csv`",
            f"- 候选清单：`{prefix}_issues.csv`",
            f"- 汇总 JSON：`{prefix}_summary.json`",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    started = time.time()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    files = audio_files()
    print(json.dumps({"stage": "scan", "files": len(files), "root": str(ROOT)}, ensure_ascii=False), flush=True)

    rows: list[dict[str, Any]] = []
    for idx, path in enumerate(files, 1):
        try:
            rows.append(analyze_one(path))
        except Exception as exc:  # noqa: BLE001
            rows.append(
                {
                    "relative_path": str(path.relative_to(ROOT)),
                    "top": path.relative_to(ROOT).parts[0] if path.relative_to(ROOT).parts else "",
                    "format": "ANALYZE_ERROR",
                    "sample_rate": 0,
                    "sample_rate_header": 0,
                    "channels": 0,
                    "bits": 0,
                    "size_bytes": path.stat().st_size if path.exists() else 0,
                    "data_offset": 0,
                    "data_bytes": 0,
                    "frames": 0,
                    "duration_sec": 0,
                    "header_issues": "ANALYZE_ERROR",
                    "clip_ratio_max": 0,
                    "near_clip_ratio_max": 0,
                    "replay_rms_min": 0,
                    "replay_rms_max": 0,
                    "replay_rms_spread": 0,
                    "replay_abs_mean_max": 0,
                    "corr_ch2_ch3": 0,
                    "corr_ch4_ch5": 0,
                    "corr_ch4_ch6": 0,
                    "corr_ch4_ch7": 0,
                    "corr_ch5_ch6": 0,
                    "corr_ch5_ch7": 0,
                    "corr_ch6_ch7": 0,
                    "hidden_issue": 1,
                    "issue_reasons": f"ANALYZE_ERROR:{exc!r}",
                    **{f"rms_ch{ch}": 0 for ch in range(CHANNELS)},
                    **{f"mean_ch{ch}": 0 for ch in range(CHANNELS)},
                    **{f"peak_ch{ch}": 0 for ch in range(CHANNELS)},
                    **{f"zero_ratio_ch{ch}": 1 for ch in range(CHANNELS)},
                }
            )
        if idx % 500 == 0 or idx == len(files):
            print(json.dumps({"stage": "progress", "done": idx, "total": len(files)}, ensure_ascii=False), flush=True)

    issue_rows = [row for row in rows if int(row["hidden_issue"])]
    by_top: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    reason_counter: Counter[str] = Counter()
    for row in rows:
        top = str(row["top"])
        by_top[top]["total"] += 1
        if int(row["hidden_issue"]):
            by_top[top]["hidden"] += 1
        reasons = str(row["issue_reasons"]).split("|")
        for reason in reasons:
            if reason:
                reason_counter[reason] += 1
        if any(x in reasons for x in ["HEADER_OR_CONTAINER_ISSUE", "VERY_SHORT_RECORDING"]):
            by_top[top]["header_or_short"] += 1
        if any(x in reasons for x in ["DIGITAL_CLIPPING", "NEAR_CLIPPING_OVER_0_1P"]):
            by_top[top]["clipping"] += 1
        if "REPLAY_DC_OFFSET_HIGH" in reasons:
            by_top[top]["dc_offset"] += 1
        if any("CONSISTENCY" in x or "MARKER" in x for x in reasons):
            by_top[top]["consistency_or_marker"] += 1

    summary = {
        "source_root": str(ROOT),
        "total_files": len(rows),
        "hidden_issue_files": len(issue_rows),
        "clipping_files": sum(1 for row in rows if "CLIPPING" in str(row["issue_reasons"])),
        "dc_offset_files": sum(1 for row in rows if "REPLAY_DC_OFFSET_HIGH" in str(row["issue_reasons"])),
        "consistency_or_marker_files": sum(
            1 for row in rows if "CONSISTENCY" in str(row["issue_reasons"]) or "MARKER" in str(row["issue_reasons"])
        ),
        "header_or_short_files": sum(
            1
            for row in rows
            if "HEADER_OR_CONTAINER_ISSUE" in str(row["issue_reasons"])
            or "VERY_SHORT_RECORDING" in str(row["issue_reasons"])
        ),
        "reason_counts": reason_counter.most_common(),
        "by_top": {k: dict(v) for k, v in sorted(by_top.items())},
        "elapsed_sec": round(time.time() - started, 3),
    }

    prefix = OUT_DIR / f"fw0601_hidden_quality_recheck_{ts}"
    detail_csv = Path(str(prefix) + "_detail.csv")
    issues_csv = Path(str(prefix) + "_issues.csv")
    summary_json = Path(str(prefix) + "_summary.json")
    report_md = Path(str(prefix) + "_report.md")
    write_csv(detail_csv, rows)
    write_csv(issues_csv, issue_rows, fieldnames=list(rows[0].keys()) if rows else None)
    summary.update(
        {
            "detail_csv": str(detail_csv),
            "issues_csv": str(issues_csv),
            "summary_json": str(summary_json),
            "report_md": str(report_md),
        }
    )
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    report_md.write_text(make_report(summary, issue_rows, prefix), encoding="utf-8")
    (OUT_DIR / "fw0601_hidden_quality_recheck_latest_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (OUT_DIR / "fw0601_hidden_quality_recheck_latest_report.md").write_text(
        make_report(summary, issue_rows, prefix), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
