# -*- coding: utf-8 -*-
"""Analyze fw0511 OBU/I2S recordings and generate a comparison HTML report.

This follows the local obulxp analysis口径 for this batch:
- F:\record\fw0511\oburecord_cw is 48 kHz, 8ch, 16bit.
- Other fw0511 directories are 16 kHz, 8ch, 16bit.
- Tail/incomplete duration is not treated as an anomaly for this batch.
- Main checks: channel disorder/shape abnormality, then middle channel data loss.
"""
from __future__ import annotations

import csv
import html
import json
import math
import re
import shutil
import struct
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont


try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


PROJECT_ROOT = Path(r"D:\revolution4s\obu\bootship")
SOURCE_ROOT = Path(r"F:\record\fw0511")
OLD_REPORT = PROJECT_ROOT / "htmlreport" / "0508.html"
OUT_RECORD = PROJECT_ROOT / "record"
OUT_HTML = PROJECT_ROOT / "htmlreport" / "temp"
ERROR_ROOT = SOURCE_ROOT / "errorData"
CW_TOP = "oburecord_cw"
CHANNELS = 8
BITS = 16
BYTES_PER_SAMPLE = 2
FRAME_BYTES = CHANNELS * BYTES_PER_SAMPLE
WINDOW_SEC = 0.1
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
    return 48000 if top == CW_TOP else 16000


def device_group(top: str) -> str:
    return "创维" if top == CW_TOP else "其他"


def parse_meta(path: Path, sr_default: int) -> dict[str, Any]:
    size = path.stat().st_size
    with path.open("rb") as f:
        head = f.read(min(size, 4096))
    meta: dict[str, Any] = {
        "format": "RAW",
        "data_offset": 0,
        "channels": CHANNELS,
        "sample_rate_header": sr_default,
        "bits_per_sample": BITS,
        "declared_data_bytes": "",
        "actual_data_bytes": size,
        "trailing_partial_bytes": 0,
    }
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        meta["format"] = "RIFF"
        pos = 12
        while pos + 8 <= len(head):
            cid = head[pos : pos + 4]
            csz = int.from_bytes(head[pos + 4 : pos + 8], "little", signed=False)
            cstart = pos + 8
            if cid == b"fmt " and csz >= 16 and cstart + 16 <= len(head):
                _fmt, channels, sr, _byte_rate, _block_align, bits = struct.unpack(
                    "<HHIIHH", head[cstart : cstart + 16]
                )
                meta["channels"] = int(channels)
                meta["sample_rate_header"] = int(sr)
                meta["bits_per_sample"] = int(bits)
            elif cid == b"data":
                meta["data_offset"] = cstart
                meta["declared_data_bytes"] = int(csz)
                meta["actual_data_bytes"] = max(0, min(int(csz), size - cstart))
                break
            pos = cstart + csz + (csz % 2)
        if meta["data_offset"] == 0:
            meta["data_offset"] = 44 if size >= 44 else size
            meta["actual_data_bytes"] = max(0, size - int(meta["data_offset"]))

    frame_bytes = max(1, int(meta["channels"] or CHANNELS) * max(1, int(meta["bits_per_sample"] or BITS) // 8))
    meta["valid_data_bytes"] = int(meta["actual_data_bytes"]) - (int(meta["actual_data_bytes"]) % frame_bytes)
    meta["trailing_partial_bytes"] = int(meta["actual_data_bytes"]) - int(meta["valid_data_bytes"])
    meta["frames"] = int(meta["valid_data_bytes"]) // frame_bytes
    return meta


def audio_files() -> list[Path]:
    files: list[Path] = []
    for path in SOURCE_ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".pcm", ".wav", ".raw"}:
            continue
        rel_parts = path.relative_to(SOURCE_ROOT).parts
        if not rel_parts:
            continue
        if any(part in EXCLUDE_DIRS or part.startswith("errRecord") for part in rel_parts):
            continue
        files.append(path)
    return sorted(files, key=lambda p: str(p.relative_to(SOURCE_ROOT)))


def sample_metrics(path: Path, meta: dict[str, Any], sample_frames: int = 80000) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    channels = int(meta["channels"])
    frames = int(meta["frames"])
    if channels != CHANNELS or int(meta["bits_per_sample"]) != BITS or frames <= 0:
        return np.zeros(CHANNELS), np.zeros(CHANNELS), np.ones(CHANNELS)
    mm = np.memmap(path, dtype="<i2", mode="r", offset=int(meta["data_offset"]), shape=(frames * channels,))
    arr2 = mm.reshape(frames, channels)
    if frames > sample_frames:
        idx = np.linspace(0, frames - 1, sample_frames, dtype=np.int64)
        data = np.asarray(arr2[idx], dtype=np.float64)
    else:
        data = np.asarray(arr2, dtype=np.float64)
    rms = np.sqrt(np.mean(data * data, axis=0))
    peak = np.max(np.abs(data), axis=0)
    zero = np.mean(data == 0, axis=0)
    return rms, peak, zero


def classify_shape(top: str, duration: float, rms: np.ndarray, peak: np.ndarray) -> tuple[bool, bool, bool, list[str]]:
    """Return (shape_candidate, true_disorder_like, whole_channel_loss, reasons)."""
    reasons: list[str] = []
    is_cw = top == CW_TOP
    true_disorder = False
    whole_loss = False

    if is_cw:
        if rms[0] > 500:
            reasons.append("CW_CH0_ENERGY_HIGH")
        if rms[1] < 10000:
            reasons.append("CW_CH1_LEVEL_LOW")
        if rms[2] < 500 or rms[3] < 500:
            reasons.append("CW_CH2_CH3_INACTIVE")
            whole_loss = True
        rel23 = abs(rms[2] - rms[3]) / max(1.0, rms[2], rms[3])
        if rel23 > 0.08:
            reasons.append("CW_CH2_CH3_MISMATCH")
        if rms[5] < 1000:
            reasons.append("CW_CH5_INACTIVE")
            whole_loss = True
        for ch in (4, 6, 7):
            if rms[ch] > 100 or peak[ch] > 1000:
                reasons.append(f"CW_CH{ch}_NOT_SILENT")
        if duration >= 5 and rms[6] < 500 and rms[7] > 10000 and sum(1 for i in range(6) if rms[i] > 1000) >= 4:
            true_disorder = True
            reasons.append("TRUE_DISORDER_LIKE_1_2_TO_7_8")
    else:
        if sum(1 for i in range(6) if rms[i] > 1000) >= 5 and rms[6] < 500 and rms[7] > 10000:
            # This batch has many short/tail-incomplete recordings; do not suppress
            # an otherwise clear channel-disorder shape only because duration < 5s.
            true_disorder = True
            reasons.append("TRUE_DISORDER_LIKE_1_2_TO_7_8")
        if rms[0] > 1000:
            reasons.append("CH0_ENERGY_HIGH")
        if rms[1] < 10000:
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

    shape = bool(reasons)
    return shape, true_disorder, whole_loss, reasons


def analyze_middle_dropout(path: Path, meta: dict[str, Any], sr: int, active_channels: list[int]) -> list[dict[str, Any]]:
    channels = int(meta["channels"])
    frames = int(meta["frames"])
    if channels != CHANNELS or int(meta["bits_per_sample"]) != BITS or frames <= 0:
        return []
    win = max(1, int(sr * WINDOW_SEC))
    nwin = frames // win
    if nwin < 12:
        return []
    usable_frames = nwin * win
    mm = np.memmap(path, dtype="<i2", mode="r", offset=int(meta["data_offset"]), shape=(frames * channels,))
    data = mm[: usable_frames * channels].reshape(nwin, win, channels)
    target = np.asarray(data[:, :, active_channels], dtype=np.float32)
    peak = np.max(np.abs(target), axis=1)
    rms = np.sqrt(np.mean(target * target, axis=1))
    nonzero = np.count_nonzero(target, axis=1) / float(win)
    exact_flags = (peak == 0) | (nonzero < 0.001)
    near_flags = rms < 20.0
    exact_count = exact_flags.sum(axis=1)
    near_count = near_flags.sum(axis=1)
    active_max = rms.max(axis=1)
    exact_th = 2 if len(active_channels) >= 2 else 1
    near_th = 3 if len(active_channels) >= 3 else len(active_channels)
    raw_bad = (exact_count >= exact_th) | (near_count >= near_th)

    ctx = max(1, int(0.6 / WINDOW_SEC))
    bad = np.zeros(nwin, dtype=bool)
    bad_indices = np.flatnonzero(raw_bad)
    for idx in bad_indices:
        pre = active_max[max(0, idx - ctx) : idx]
        post = active_max[idx + 1 : min(nwin, idx + 1 + ctx)]
        if pre.size and post.size and float(pre.max()) > 300 and float(post.max()) > 300:
            bad[idx] = True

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
            for pos, flag in enumerate(exact_flags[idx]):
                if flag:
                    exact_union.add(active_channels[pos])
            for pos, flag in enumerate(near_flags[idx]):
                if flag:
                    near_union.add(active_channels[pos])
            max_exact = max(max_exact, int(exact_count[idx]))
            max_near = max(max_near, int(near_count[idx]))
            idx += 1
        end = idx
        if (end - start) * WINDOW_SEC >= 0.1:
            runs.append(
                {
                    "start_sec": round(start * WINDOW_SEC, 3),
                    "end_sec": round(end * WINDOW_SEC, 3),
                    "duration_sec": round((end - start) * WINDOW_SEC, 3),
                    "max_exact_no_data_count": max_exact,
                    "max_near_no_data_count": max_near,
                    "exact_no_data_channels_union": ";".join(f"ch{x}" for x in sorted(exact_union)),
                    "near_no_data_channels_union": ";".join(f"ch{x}" for x in sorted(near_union)),
                }
            )
    return runs


def analyze_one(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rel = str(path.relative_to(SOURCE_ROOT))
    top = path.relative_to(SOURCE_ROOT).parts[0]
    group = device_group(top)
    sr = expected_sr(top)
    meta = parse_meta(path, sr)
    frames = int(meta["frames"])
    duration = frames / float(sr) if sr and frames else 0.0
    row: dict[str, Any] = {
        "relative_path": rel,
        "top": top,
        "device_group": group,
        "sample_rate_expected": sr,
        "sample_rate_header": int(meta["sample_rate_header"] or 0),
        "format": meta["format"],
        "channels": int(meta["channels"] or 0),
        "bits_per_sample": int(meta["bits_per_sample"] or 0),
        "size_bytes": path.stat().st_size,
        "data_offset": int(meta["data_offset"]),
        "actual_data_bytes": int(meta["actual_data_bytes"]),
        "valid_data_bytes": int(meta["valid_data_bytes"]),
        "trailing_partial_bytes_ignored": int(meta["trailing_partial_bytes"]),
        "frames": frames,
        "duration_sec": round(duration, 6),
    }
    reasons: list[str] = []
    if int(meta["channels"]) != CHANNELS:
        reasons.append(f"CHANNELS_{meta['channels']}")
    if int(meta["bits_per_sample"]) != BITS:
        reasons.append(f"BITS_{meta['bits_per_sample']}")
    if frames <= 0:
        reasons.append("NO_PCM_FRAMES")

    rms, peak, zero = sample_metrics(path, meta)
    for ch in range(CHANNELS):
        row[f"rms_ch{ch}"] = round(float(rms[ch]), 3)
        row[f"peak_ch{ch}"] = int(peak[ch])
        row[f"zero_ratio_ch{ch}"] = round(float(zero[ch]), 6)

    shape, true_disorder, whole_loss, shape_reasons = classify_shape(top, duration, rms, peak)
    active_channels = [2, 3, 5] if top == CW_TOP else [2, 3, 4, 5, 6, 7]
    dropout_runs = analyze_middle_dropout(path, meta, sr, active_channels)
    if shape:
        reasons.append("CHANNEL_SHAPE_ABNORMAL")
    if true_disorder:
        reasons.append("TRUE_DISORDER_LIKE")
    if whole_loss:
        reasons.append("WHOLE_CHANNEL_AUDIO_LOSS")
    if dropout_runs:
        reasons.append("MIDDLE_CHANNEL_AUDIO_LOSS")

    row["channel_shape_candidate"] = 1 if shape else 0
    row["true_disorder_like"] = 1 if true_disorder else 0
    row["whole_channel_audio_loss"] = 1 if whole_loss else 0
    row["middle_dropout"] = 1 if dropout_runs else 0
    row["dropout_run_count"] = len(dropout_runs)
    row["dropout_ranges"] = ";".join(f"{r['start_sec']:.1f}-{r['end_sec']:.1f}s" for r in dropout_runs)
    row["shape_reasons"] = "|".join(shape_reasons)
    row["reasons"] = "|".join(dict.fromkeys(reasons))
    row["status"] = "ABNORMAL" if reasons else "OK"

    run_rows = []
    for run in dropout_runs:
        run_rows.append({"relative_path": rel, "top": top, "device_group": group, **run})
    return row, run_rows


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fieldnames is None:
        fieldnames = list(rows[0].keys()) if rows else ["relative_path"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def copy_anomalies(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if ERROR_ROOT.exists():
        # Only remove files from the controlled errorData output tree.
        for old in ERROR_ROOT.rglob("*"):
            if old.is_file():
                old.unlink()
    copy_rows: list[dict[str, Any]] = []
    ok = 0
    failed = 0
    bytes_ok = 0
    for row in rows:
        rel = Path(row["relative_path"])
        src = SOURCE_ROOT / rel
        group = str(row["device_group"])
        if group == "创维":
            dest_rel = Path(*rel.parts[1:]) if len(rel.parts) > 1 else Path(rel.name)
            dest = ERROR_ROOT / "创维" / dest_rel
        else:
            dest = ERROR_ROOT / "其他" / rel
        status = "PENDING"
        src_size = src.stat().st_size if src.exists() else None
        dest_size = None
        try:
            if not src.exists():
                status = "MISSING_SOURCE"
                failed += 1
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                dest_size = dest.stat().st_size
                if src_size == dest_size:
                    ok += 1
                    bytes_ok += int(dest_size)
                    status = "OK"
                else:
                    failed += 1
                    status = "SIZE_MISMATCH"
        except Exception as exc:  # noqa: BLE001
            failed += 1
            status = f"COPY_ERROR:{exc}"
        copy_rows.append(
            {
                "source": str(src),
                "relative_path": row["relative_path"],
                "device_group": group,
                "destination": str(dest),
                "source_size": src_size,
                "destination_size": dest_size,
                "status": status,
                "reasons": row["reasons"],
                "shape_reasons": row["shape_reasons"],
            }
        )
    return copy_rows, {"copy_total": len(copy_rows), "copy_ok_files": ok, "copy_failed": failed, "copy_ok_bytes": bytes_ok}


def summarize(rows: list[dict[str, Any]], dropout_runs: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    tops: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    reason_counter: Counter[str] = Counter()
    shape_reason_counter: Counter[str] = Counter()
    for row in rows:
        for target in (groups[row["device_group"]], tops[row["top"]]):
            target["total"] += 1
            target["normal"] += 1 if row["status"] == "OK" else 0
            target["abnormal"] += 1 if row["status"] != "OK" else 0
            target["shape"] += int(row["channel_shape_candidate"])
            target["true_disorder_like"] += int(row["true_disorder_like"])
            target["middle_dropout"] += int(row["middle_dropout"])
            target["whole_channel_loss"] += int(row["whole_channel_audio_loss"])
        for reason in str(row["reasons"]).split("|"):
            if reason:
                reason_counter[reason] += 1
        for reason in str(row["shape_reasons"]).split("|"):
            if reason:
                shape_reason_counter[reason] += 1
    total = len(rows)
    abnormal = sum(1 for row in rows if row["status"] != "OK")
    return {
        "source_root": str(SOURCE_ROOT),
        "old_report": str(OLD_REPORT),
        "total_files": total,
        "normal_files": total - abnormal,
        "abnormal_files": abnormal,
        "channel_shape_files": sum(1 for row in rows if row["channel_shape_candidate"]),
        "true_disorder_like_files": sum(1 for row in rows if row["true_disorder_like"]),
        "middle_dropout_files": sum(1 for row in rows if row["middle_dropout"]),
        "middle_dropout_runs": len(dropout_runs),
        "whole_channel_audio_loss_files": sum(1 for row in rows if row["whole_channel_audio_loss"]),
        "by_group": {k: dict(v) for k, v in sorted(groups.items())},
        "by_top": {k: dict(v) for k, v in sorted(tops.items())},
        "reason_counts": reason_counter.most_common(),
        "shape_reason_counts": shape_reason_counter.most_common(),
    }


def pct(num: int | float, den: int | float, digits: int = 2) -> str:
    if not den:
        return f"{0:.{digits}f}%"
    return f"{float(num) / float(den) * 100:.{digits}f}%"


def fmt_int(value: Any) -> str:
    return f"{int(value):,}"


def extract_old_summary() -> dict[str, Any]:
    fallback = {
        "total": 9787,
        "normal": 8620,
        "abnormal": 1167,
        "true_disorder": 27,
        "middle_dropout": 1109,
    }
    if not OLD_REPORT.exists():
        return fallback
    text = OLD_REPORT.read_text(encoding="utf-8", errors="ignore")
    values = dict(fallback)
    pairs = {
        "normal": r"当前正常录音</div><div class=\"value\">([0-9,]+)</div>",
        "abnormal": r"当前异常录音</div><div class=\"value\">([0-9,]+)</div>",
        "true_disorder": r"真实通道错乱</div><div class=\"value\">([0-9,]+)</div>",
        "middle_dropout": r"中间数据丢失</div><div class=\"value\">([0-9,]+)</div>",
        "total": r"当前测试数据共 <b>([0-9,]+)</b> 条录音",
    }
    for key, pattern in pairs.items():
        m = re.search(pattern, text)
        if m:
            values[key] = int(m.group(1).replace(",", ""))
    return values


def get_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ]
    for item in candidates:
        try:
            return ImageFont.truetype(item, size=size)
        except Exception:
            pass
    return ImageFont.load_default()


def render_wave_example(row: dict[str, Any], out_path: Path) -> bool:
    try:
        audio = SOURCE_ROOT / Path(row["relative_path"])
        sr = int(row["sample_rate_expected"])
        meta = parse_meta(audio, sr)
        channels = int(meta["channels"])
        frames = int(meta["frames"])
        if channels != CHANNELS or frames <= 0:
            return False
        width, height = 1280, 720
        left, right = 80, width - 36
        top, bottom = 92, height - 62
        lane_h = (bottom - top) / CHANNELS
        img = Image.new("RGB", (width, height), (250, 252, 248))
        draw = ImageDraw.Draw(img)
        title_font = get_font(21, True)
        font = get_font(14)
        small = get_font(12)
        draw.text((28, 18), "fw0511 异常录音示例：8通道波形", fill=(20, 58, 52), font=title_font)
        draw.text((28, 52), str(row["relative_path"]), fill=(78, 96, 90), font=small)
        mm = np.memmap(audio, dtype="<i2", mode="r", offset=int(meta["data_offset"]), shape=(frames * channels,))
        data = mm.reshape(frames, channels)
        usable_w = right - left
        edges = np.linspace(0, frames, usable_w + 1, dtype=np.int64)
        for ch in range(CHANNELS):
            center = int(top + lane_h * (ch + 0.5))
            draw.text((24, center - 8), f"ch{ch}", fill=(70, 95, 88), font=font)
            draw.line((left, center, right, center), fill=(210, 225, 218), width=1)
            scale = max(50.0, float(row.get(f"rms_ch{ch}", 0)) * 4.0, float(row.get(f"peak_ch{ch}", 0)) * 0.65)
            amp = int(lane_h * 0.35)
            pts = []
            for xi in range(usable_w):
                a = int(edges[xi])
                b = int(edges[xi + 1])
                if b <= a:
                    b = min(frames, a + 1)
                vals = data[a:b, ch]
                if vals.size == 0:
                    y = center
                else:
                    y = center - int(float(np.mean(vals)) / scale * amp)
                pts.append((left + xi, max(int(top), min(int(bottom), y))))
            if len(pts) > 1:
                draw.line(pts, fill=(20, 142, 122), width=1)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"WARN figure failed: {exc}", file=sys.stderr)
        return False


def table_rows_by_top(summary: dict[str, Any]) -> str:
    rows = []
    for top, item in summary["by_top"].items():
        total = int(item.get("total", 0))
        abnormal = int(item.get("abnormal", 0))
        rows.append(
            f"""
<tr>
  <td class="device">{html.escape(top)}</td>
  <td>{fmt_int(total)}</td>
  <td>{fmt_int(item.get('normal', 0))}</td>
  <td>{fmt_int(abnormal)}</td>
  <td>{pct(abnormal, total)}</td>
  <td>{fmt_int(item.get('shape', 0))}</td>
  <td>{fmt_int(item.get('true_disorder_like', 0))}</td>
  <td>{fmt_int(item.get('middle_dropout', 0))}</td>
  <td>{fmt_int(item.get('whole_channel_loss', 0))}</td>
</tr>"""
        )
    return "\n".join(rows)


def write_html_report(
    summary: dict[str, Any],
    old: dict[str, Any],
    paths: dict[str, str],
    example_b64: str,
    timestamp: str,
) -> Path:
    total = int(summary["total_files"])
    abnormal = int(summary["abnormal_files"])
    normal = int(summary["normal_files"])
    shape = int(summary["channel_shape_files"])
    true_disorder = int(summary["true_disorder_like_files"])
    dropout = int(summary["middle_dropout_files"])
    old_total = int(old["total"])
    old_true = int(old["true_disorder"])
    old_dropout = int(old["middle_dropout"])
    old_true_rate = old_true / old_total * 100 if old_total else 0.0
    new_true_rate = true_disorder / total * 100 if total else 0.0
    old_dropout_rate = old_dropout / old_total * 100 if old_total else 0.0
    new_dropout_rate = dropout / total * 100 if total else 0.0
    css = """
<style>
body{margin:0;background:#f1f4ee;color:#1c302b;font-family:"Microsoft YaHei",微软雅黑,Arial,sans-serif}
.wrap{max-width:1120px;margin:0 auto;padding:28px 18px 44px}
.hero{background:linear-gradient(135deg,#143a34 0%,#1d6b5b 58%,#e5a63d 58%,#f2c36a 100%);border-radius:24px;padding:32px;color:#fff;box-shadow:0 18px 44px rgba(20,58,52,.18)}
.hero h1{margin:0 0 12px;font-size:30px;line-height:1.35}.hero p{line-height:1.75;margin:6px 0}.chip{display:inline-block;background:rgba(255,255,255,.16);border:1px solid rgba(255,255,255,.35);border-radius:999px;padding:7px 12px;margin:10px 6px 0 0;font-size:13px}
.summary{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin:18px 0}.kpi{background:#fff;border-radius:18px;padding:18px;border:1px solid #dae5df;box-shadow:0 10px 28px rgba(28,48,43,.08)}.kpi .label{color:#66776f;font-size:13px}.kpi .value{font-size:28px;font-weight:800;margin-top:7px;color:#12644f}.warn .value{color:#ad7300}.danger .value{color:#b3261e}
.section{background:#fff;border-radius:20px;padding:22px;margin-top:18px;border:1px solid #dae5df;box-shadow:0 10px 28px rgba(28,48,43,.07)}h2{margin:0 0 14px;font-size:20px;color:#143a34}.callout{border-radius:16px;padding:15px 17px;line-height:1.8}.important{border:2px solid #cf2e24;background:#fff0ee;color:#76140f}.plan{border-left:5px solid #e5a63d;background:#fff8e8;color:#4f3a13}
table{width:100%;border-collapse:collapse;font-size:13px}th{background:#143a34;color:#fff;text-align:left;padding:10px 9px}td{border-bottom:1px solid #e4ebe7;padding:10px 9px;text-align:right}.device{text-align:left!important;font-weight:700;color:#143a34}.mono{text-align:left!important;font-family:Consolas,"Courier New",monospace;color:#4f625b;font-size:12px}.figure{width:100%;border-radius:14px;border:1px solid #c9d8d1}.caption{color:#536963;font-size:13px;line-height:1.7;margin-top:10px}.footer{text-align:center;color:#6f817b;font-size:12px;margin-top:18px}
@media(max-width:860px){.summary{grid-template-columns:1fr}.section{overflow-x:auto}}
</style>
"""
    fig_html = ""
    if example_b64:
        fig_html = f"""
    <div class="section">
      <h2>异常图示</h2>
      <img class="figure" alt="fw0511异常录音示例" src="data:image/png;base64,{example_b64}">
      <div class="caption">本报告仅放 1 张典型异常 8 通道波形图；完整异常清单见 CSV。</div>
    </div>"""

    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>【OBU-I2S稳定性压测】fw0511 I2S录音通道错乱与通道丢失分析报告</title>{css}</head>
<body><div class="wrap">
  <div class="hero">
    <h1>【OBU-I2S稳定性压测】fw0511 I2S录音通道错乱与通道丢失分析报告</h1>
    <p>统计范围：<b>F:\\record\\fw0511</b>。采样率口径：<b>oburecord_cw 为 48kHz</b>，其他 oburecord 目录为 <b>16kHz</b>；均按 <b>8通道/16bit</b> 解析。</p>
    <p>本批录音普遍存在录音未完整结束的情况，因此<b>尾部不完整、时长不足不作为异常</b>；本报告重点统计通道错乱/通道形态异常，其次统计通道音频中间丢失。</p>
    <span class="chip">生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</span>
    <span class="chip">异常归档：F:\\record\\fw0511\\errorData</span>
  </div>
  <div class="summary">
    <div class="kpi"><div class="label">正常录音</div><div class="value">{fmt_int(normal)}</div></div>
    <div class="kpi warn"><div class="label">异常录音</div><div class="value">{fmt_int(abnormal)}</div></div>
    <div class="kpi danger"><div class="label">通道错乱/形态异常</div><div class="value">{fmt_int(shape)}</div></div>
    <div class="kpi warn"><div class="label">中间通道丢失</div><div class="value">{fmt_int(dropout)}</div></div>
  </div>
  <div class="section"><h2>重点结论</h2><div class="callout important">
    本次 fw0511 共分析 <b>{fmt_int(total)}</b> 条录音，正常 <b>{fmt_int(normal)}</b> 条，异常 <b>{fmt_int(abnormal)}</b> 条，异常率 <b>{pct(abnormal,total)}</b>。其中通道错乱/形态异常 <b>{fmt_int(shape)}</b> 条，符合“1、2 通道跑到 7、8 通道”特征的通道错乱候选 <b>{fmt_int(true_disorder)}</b> 条；中间通道音频丢失 <b>{fmt_int(dropout)}</b> 条。<br><br>
    <b>与 0508 报告对比：</b>通道错乱强疑似比例由 <b>{old_true_rate:.3f}%</b> 变为 <b>{new_true_rate:.3f}%</b>；中间数据丢失比例由 <b>{old_dropout_rate:.2f}%</b> 变为 <b>{new_dropout_rate:.2f}%</b>。
  </div></div>
  <div class="section"><h2>判定口径</h2><div class="callout plan">
    通道错乱优先按 8 通道能量/通道组形态判断；长虹/其他目录按 ch0 低电平、ch1 高电平、ch2/ch3 匹配、ch4-ch7 匹配为正常形态；创维按 ch0 低电平、ch1 高电平、ch2/ch3 匹配、ch5 活跃、ch4/ch6/ch7 静音为正常形态。中间通道丢失只统计前后仍有有效音频、录音中段局部通道为零/近零的情况，不把录音尾部截断计入异常。
  </div></div>
  <div class="section"><h2>本次数据分目录统计</h2><table>
    <thead><tr><th>目录</th><th>总数</th><th>正常</th><th>异常</th><th>异常率</th><th>通道形态异常</th><th>通道错乱候选</th><th>中间丢失</th><th>整通道缺失</th></tr></thead>
    <tbody>{table_rows_by_top(summary)}</tbody></table>
  </div>
  <div class="section"><h2>0508 与 fw0511 对比</h2><table>
    <thead><tr><th>批次</th><th>录音总数</th><th>异常录音</th><th>通道错乱候选</th><th>通道错乱比例</th><th>中间数据丢失</th><th>中间数据丢失比例</th></tr></thead>
    <tbody>
      <tr><td class="device">0508 报告</td><td>{fmt_int(old_total)}</td><td>{fmt_int(old['abnormal'])}</td><td>{fmt_int(old_true)}</td><td>{old_true_rate:.3f}%</td><td>{fmt_int(old_dropout)}</td><td>{old_dropout_rate:.2f}%</td></tr>
      <tr><td class="device">fw0511 本次</td><td>{fmt_int(total)}</td><td>{fmt_int(abnormal)}</td><td>{fmt_int(true_disorder)}</td><td>{new_true_rate:.3f}%</td><td>{fmt_int(dropout)}</td><td>{new_dropout_rate:.2f}%</td></tr>
    </tbody></table>
  </div>
  {fig_html}
  <div class="section"><h2>输出文件</h2><ul>
    <li>逐文件分析：<span class="mono">{html.escape(paths['file_summary_csv'])}</span></li>
    <li>异常明细：<span class="mono">{html.escape(paths['anomalies_csv'])}</span></li>
    <li>中间丢失段明细：<span class="mono">{html.escape(paths['dropout_runs_csv'])}</span></li>
    <li>异常复制映射：<span class="mono">{html.escape(paths['copy_map_csv'])}</span></li>
    <li>异常音频目录：<span class="mono">F:\\record\\fw0511\\errorData\\创维</span>、<span class="mono">F:\\record\\fw0511\\errorData\\其他</span></li>
  </ul></div>
  <div class="footer">统计数据：record/fw0511_i2s_analysis_{timestamp}_summary.json；对比基准：htmlreport/0508.html</div>
</div></body></html>"""

    OUT_HTML.mkdir(parents=True, exist_ok=True)
    html_path = OUT_HTML / f"fw0511_i2s_analysis_{timestamp}_report.html"
    latest = OUT_HTML / "fw0511_i2s_analysis_latest.html"
    html_path.write_text(doc, encoding="utf-8")
    latest.write_text(doc, encoding="utf-8")
    return html_path


def main() -> int:
    start = time.time()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    OUT_RECORD.mkdir(parents=True, exist_ok=True)
    files = audio_files()
    print(json.dumps({"stage": "scan_done", "files": len(files)}, ensure_ascii=False), flush=True)

    rows: list[dict[str, Any]] = []
    dropout_runs: list[dict[str, Any]] = []
    for idx, path in enumerate(files, 1):
        try:
            row, runs = analyze_one(path)
        except Exception as exc:  # noqa: BLE001
            rel = str(path.relative_to(SOURCE_ROOT))
            top = path.relative_to(SOURCE_ROOT).parts[0]
            row = {
                "relative_path": rel,
                "top": top,
                "device_group": device_group(top),
                "status": "ABNORMAL",
                "reasons": f"ANALYZE_ERROR:{exc}",
                "channel_shape_candidate": 0,
                "true_disorder_like": 0,
                "whole_channel_audio_loss": 0,
                "middle_dropout": 0,
                "dropout_run_count": 0,
                "shape_reasons": "",
                "size_bytes": path.stat().st_size if path.exists() else 0,
            }
            runs = []
        rows.append(row)
        dropout_runs.extend(runs)
        if idx == 1 or idx % 500 == 0 or idx == len(files):
            print(
                json.dumps(
                    {
                        "stage": "analyze",
                        "processed": idx,
                        "total": len(files),
                        "abnormal": sum(1 for x in rows if x["status"] != "OK"),
                        "shape": sum(int(x.get("channel_shape_candidate", 0)) for x in rows),
                        "dropout": sum(int(x.get("middle_dropout", 0)) for x in rows),
                        "latest": str(path.relative_to(SOURCE_ROOT)),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    anomalies = [row for row in rows if row["status"] != "OK"]
    copy_rows, copy_summary = copy_anomalies(anomalies)
    summary = summarize(rows, dropout_runs)
    summary.update(copy_summary)
    summary["error_root"] = str(ERROR_ROOT)
    summary["elapsed_sec"] = round(time.time() - start, 3)

    prefix = OUT_RECORD / f"fw0511_i2s_analysis_{timestamp}"
    file_summary_csv = Path(str(prefix) + "_file_summary.csv")
    anomalies_csv = Path(str(prefix) + "_anomalies.csv")
    dropout_runs_csv = Path(str(prefix) + "_dropout_runs.csv")
    copy_map_csv = Path(str(prefix) + "_copy_to_errorData.csv")
    summary_json = Path(str(prefix) + "_summary.json")
    write_csv(file_summary_csv, rows)
    write_csv(anomalies_csv, anomalies)
    write_csv(dropout_runs_csv, dropout_runs, [
        "relative_path", "top", "device_group", "start_sec", "end_sec", "duration_sec",
        "max_exact_no_data_count", "max_near_no_data_count", "exact_no_data_channels_union", "near_no_data_channels_union",
    ])
    write_csv(copy_map_csv, copy_rows)
    summary.update(
        {
            "file_summary_csv": str(file_summary_csv),
            "anomalies_csv": str(anomalies_csv),
            "dropout_runs_csv": str(dropout_runs_csv),
            "copy_map_csv": str(copy_map_csv),
            "summary_json": str(summary_json),
        }
    )
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    example_b64 = ""
    example_rows = sorted(anomalies, key=lambda r: (int(r.get("true_disorder_like", 0)), int(r.get("middle_dropout", 0)), int(r.get("channel_shape_candidate", 0))), reverse=True)
    if example_rows:
        fig_path = Path(str(prefix) + "_example.png")
        if render_wave_example(example_rows[0], fig_path):
            import base64
            example_b64 = base64.b64encode(fig_path.read_bytes()).decode("ascii")
            summary["example_figure"] = str(fig_path)

    old = extract_old_summary()
    html_path = write_html_report(
        summary,
        old,
        {
            "file_summary_csv": str(file_summary_csv),
            "anomalies_csv": str(anomalies_csv),
            "dropout_runs_csv": str(dropout_runs_csv),
            "copy_map_csv": str(copy_map_csv),
        },
        example_b64,
        timestamp,
    )
    summary["html_report"] = str(html_path)
    summary["latest_html"] = str(OUT_HTML / "fw0511_i2s_analysis_latest.html")
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
