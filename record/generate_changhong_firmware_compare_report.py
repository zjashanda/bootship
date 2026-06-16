# -*- coding: utf-8 -*-
"""Generate a Changhong old/new firmware comparison HTML report.

Old dataset: F:\长虹 (before firmware update)
New dataset: F:\record\fw0508\长虹4\001-004 (after stress-test firmware update)

The report compares channel-shape/channel-disorder candidates and local
multi-channel data-loss candidates. It also renders waveform + spectrogram
examples for representative data-loss recordings.
"""
from __future__ import annotations

import csv
import html
import json
import math
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from scipy import signal

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

CWD = Path(os.environ.get("BOOTSHIP_CWD", r"D:\revolution4s\obu\bootship"))
RECORD_DIR = Path(os.environ.get("BOOTSHIP_RECORD_DIR", str(CWD / "record")))
PLAN_PATH = Path(os.environ.get("BOOTSHIP_PLAN", str(CWD / "plan.md")))
OLD_ROOT = Path(os.environ.get("OLD_CHANGHONG_ROOT", "F:/" + chr(0x957F) + chr(0x8679)))
NEW_ROOT = Path(os.environ.get("NEW_CHANGHONG_ROOT", "F:/record/fw0508/" + chr(0x957F) + chr(0x8679) + "4"))
OLD_DIRS = ["changhong1", "changhong2", "changhong3", "changhong4"]
NEW_DIRS = ["001", "002", "003", "004"]
TS = time.strftime("%Y%m%d_%H%M%S")
OUT_PREFIX = RECORD_DIR / f"changhong_firmware_compare_{TS}"
FIG_DIR = RECORD_DIR / f"changhong_firmware_compare_figs_{TS}"
PROGRESS_PATH = RECORD_DIR / "changhong_firmware_compare_latest_progress.json"

RECORD_DIR.mkdir(parents=True, exist_ok=True)
FIG_DIR.mkdir(parents=True, exist_ok=True)

CHANNELS = 8
BITS = 16
EXPECTED_SR = 16000
WINDOW_SEC = 0.1
TARGET_CHANNELS = list(range(2, 8))
EXACT_NZ_THRESHOLD = 0.001
NEAR_RMS_THRESHOLD = 20.0
MIN_RUN_SEC = 0.2
CTX_SEC = 0.6
CTX_MAX_TH = 1000.0
CTX_MED_TH = 100.0
MAX_SAMPLED_FRAMES = 80000


def append_plan(text: str) -> None:
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with PLAN_PATH.open("a", encoding="utf-8") as f:
            f.write(f"\n## 长虹新旧固件对比报告 {stamp}\n{text.strip()}\n")
    except Exception as exc:
        print(f"WARN plan update failed: {exc}", file=sys.stderr)


def progress(stage: str, **kwargs: Any) -> None:
    data = {"stage": stage, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), **kwargs}
    PROGRESS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(data, ensure_ascii=False), flush=True)


def parse_meta(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    with path.open("rb") as f:
        head = f.read(min(size, 4096))
    meta: dict[str, Any] = {"format": "RAW", "data_offset": 0, "channels": CHANNELS, "sample_rate": EXPECTED_SR, "bits_per_sample": BITS, "declared_data_bytes": "", "riff_size": ""}
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        meta["format"] = "RIFF"
        meta["riff_size"] = int.from_bytes(head[4:8], "little")
        pos = 12
        while pos + 8 <= len(head):
            cid = head[pos:pos+4]
            csz = int.from_bytes(head[pos+4:pos+8], "little")
            cdata = pos + 8
            if cid == b"fmt " and csz >= 16 and cdata + 16 <= len(head):
                meta["channels"] = int.from_bytes(head[cdata+2:cdata+4], "little")
                meta["sample_rate"] = int.from_bytes(head[cdata+4:cdata+8], "little")
                meta["bits_per_sample"] = int.from_bytes(head[cdata+14:cdata+16], "little")
            elif cid == b"data":
                meta["data_offset"] = cdata
                meta["declared_data_bytes"] = csz
                break
            pos = cdata + csz + (csz % 2)
        if meta["data_offset"] == 0:
            meta["data_offset"] = 44 if size >= 44 else size
    return meta


def audio_files(root: Path, dirs: list[str]) -> list[Path]:
    files: list[Path] = []
    for d in dirs:
        p = root / d
        if p.exists():
            files.extend(sorted(x for x in p.rglob("*") if x.is_file() and x.suffix.lower() in {".pcm", ".wav", ".raw"}))
    return sorted(files)


def rel(root: Path, path: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def safe_ratio(a: float, b: float) -> float:
    if b == 0:
        return math.inf if a else 1.0
    return a / b


def sample_block(path: Path, meta: dict[str, Any], frames: int, channels: int) -> np.ndarray:
    sample_frames = min(frames, MAX_SAMPLED_FRAMES)
    mmap = np.memmap(path, dtype="<i2", mode="r", offset=int(meta["data_offset"]), shape=(frames * channels,)).reshape(frames, channels)
    if frames <= sample_frames:
        return np.asarray(mmap, dtype=np.int32)
    idx = np.linspace(0, frames - 1, sample_frames, dtype=np.int64)
    return np.asarray(mmap[idx], dtype=np.int32)


def classify_shape(path: Path, root: Path) -> dict[str, Any]:
    size = path.stat().st_size
    meta = parse_meta(path)
    channels = int(meta["channels"] or CHANNELS)
    bits = int(meta["bits_per_sample"] or BITS)
    sr = int(meta["sample_rate"] or EXPECTED_SR)
    bps = max(1, bits // 8)
    frame_bytes = max(1, channels * bps)
    offset = int(meta["data_offset"])
    actual = max(0, size - offset)
    usable = (actual // frame_bytes) * frame_bytes
    frames = usable // frame_bytes
    duration = frames / sr if sr else 0.0
    parts = Path(rel(root, path)).parts
    device = parts[0] if parts else ""
    row: dict[str, Any] = {
        "relative_path": rel(root, path), "file": path.name, "device_dir": device,
        "size_bytes": size, "format": meta["format"], "sample_rate": sr, "channels": channels, "bits_per_sample": bits,
        "frames": frames, "duration_sec": round(duration, 6), "status": "OK", "reasons": "", "channel_reasons": "",
        "channel_shape_candidate": 0,
    }
    reasons: list[str] = []
    channel_reasons: list[str] = []
    if size == 0: reasons.append("EMPTY_FILE")
    if meta["format"] != "RIFF": reasons.append("RAW_OR_MISSING_WAV_HEADER")
    if actual != usable: reasons.append("TRAILING_PARTIAL_FRAME_BYTES")
    if channels != CHANNELS: reasons.append(f"CHANNEL_COUNT_{channels}")
    if bits != BITS: reasons.append(f"BITS_{bits}")
    if sr != EXPECTED_SR: reasons.append(f"SAMPLE_RATE_{sr}_EXPECTED_{EXPECTED_SR}")
    if frames <= 0: reasons.append("NO_PCM_FRAMES")
    elif not (45.0 <= duration <= 55.5): reasons.append(f"DURATION_OUTLIER_{duration:.3f}s")
    for i in range(CHANNELS):
        row[f"rms_ch{i}"] = ""; row[f"peak_ch{i}"] = ""; row[f"zero_ratio_ch{i}"] = ""
    row["diff_rms_2_3"] = ""; row["diff_rms_4_5"] = ""; row["diff_rms_4_6"] = ""; row["diff_rms_4_7"] = ""; row["rms_spread_ch4_7"] = ""
    if channels == CHANNELS and bits == BITS and frames > 0:
        block = sample_block(path, meta, frames, channels)
        block64 = block.astype(np.float64)
        rms = np.sqrt(np.mean(block64 * block64, axis=0))
        peak = np.max(np.abs(block), axis=0)
        zero = np.mean(block == 0, axis=0)
        for i in range(CHANNELS):
            row[f"rms_ch{i}"] = round(float(rms[i]), 3)
            row[f"peak_ch{i}"] = int(peak[i])
            row[f"zero_ratio_ch{i}"] = round(float(zero[i]), 6)
        if bool(np.all(peak == 0)) or bool(np.all(rms < 1.0)):
            reasons.append("ALL_CHANNELS_SILENT")
        d23 = block[:,2] - block[:,3]
        d45 = block[:,4] - block[:,5]
        d46 = block[:,4] - block[:,6]
        d47 = block[:,4] - block[:,7]
        diff23 = float(np.sqrt(np.mean(np.square(d23, dtype=np.float64))))
        diff45 = float(np.sqrt(np.mean(np.square(d45, dtype=np.float64))))
        diff46 = float(np.sqrt(np.mean(np.square(d46, dtype=np.float64))))
        diff47 = float(np.sqrt(np.mean(np.square(d47, dtype=np.float64))))
        row["diff_rms_2_3"] = round(diff23, 3); row["diff_rms_4_5"] = round(diff45, 3); row["diff_rms_4_6"] = round(diff46, 3); row["diff_rms_4_7"] = round(diff47, 3)
        group = rms[4:8]
        med47 = float(np.median(group))
        spread47 = float((group.max() - group.min()) / med47) if med47 else math.inf
        row["rms_spread_ch4_7"] = round(spread47, 6) if not math.isinf(spread47) else "inf"
        if rms[0] > 1000: channel_reasons.append("CH0_ENERGY_HIGH")
        if not (12000 <= rms[1] <= 23000): channel_reasons.append("CH1_LEVEL_OUTLIER")
        if not (2500 <= rms[2] <= 11000): channel_reasons.append("CH2_LEVEL_OUTLIER")
        if not (2500 <= rms[3] <= 11000): channel_reasons.append("CH3_LEVEL_OUTLIER")
        if not (4500 <= med47 <= 12000): channel_reasons.append("CH4_7_LEVEL_OUTLIER")
        if abs(safe_ratio(float(rms[2]), float(rms[3])) - 1.0) > 0.08: channel_reasons.append("CH2_CH3_RMS_MISMATCH")
        if diff23 > 250: channel_reasons.append("CH2_CH3_WAVEFORM_MISMATCH")
        if spread47 > 0.12: channel_reasons.append("CH4_7_RMS_SPREAD")
        if max(diff45, diff46, diff47) > 500: channel_reasons.append("CH4_7_WAVEFORM_MISMATCH")
    if channel_reasons:
        row["channel_shape_candidate"] = 1
        row["channel_reasons"] = "|".join(dict.fromkeys(channel_reasons))
        reasons.append("CHANNEL_DISORDER_OR_SHAPE_ABNORMAL")
    row["reasons"] = "|".join(dict.fromkeys(reasons))
    row["status"] = "ABNORMAL" if reasons else "OK"
    return row


def rms_range(arr: np.ndarray, sr: int, st: float, en: float) -> np.ndarray:
    s = max(0, int(round(st * sr))); e = min(arr.shape[0], int(round(en * sr)))
    if e <= s: return np.zeros(CHANNELS, dtype=np.float64)
    a = arr[s:e].astype(np.float64)
    return np.sqrt(np.mean(a * a, axis=0))


def analyze_dropout_file(path: Path, root: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    size = path.stat().st_size
    meta = parse_meta(path)
    channels = int(meta["channels"] or CHANNELS); bits = int(meta["bits_per_sample"] or BITS); sr = int(meta["sample_rate"] or EXPECTED_SR)
    bps = max(1, bits // 8); frame_bytes = max(1, channels * bps); offset = int(meta["data_offset"])
    frames = ((max(0, size - offset)) // frame_bytes)
    duration = frames / sr if sr else 0.0
    parts = Path(rel(root, path)).parts
    device = parts[0] if parts else ""
    summary = {"relative_path": rel(root, path), "file": path.name, "device_dir": device, "dropout_candidate": 0, "dropout_run_count": 0, "dropout_ranges": ""}
    runs: list[dict[str, Any]] = []
    if channels != CHANNELS or bits != BITS or frames <= 0:
        return summary, runs
    arr = np.memmap(path, dtype="<i2", mode="r", offset=offset, shape=(frames * channels,)).reshape(frames, channels)
    fpw = max(1, int(round(sr * WINDOW_SEC)))
    nwin = frames // fpw
    if nwin <= 0:
        return summary, runs
    data = np.asarray(arr[:nwin*fpw, :], dtype=np.int32).reshape(nwin, fpw, CHANNELS)
    target = data[:, :, TARGET_CHANNELS]
    peak = np.max(np.abs(target), axis=1)
    nz = np.mean(target != 0, axis=1)
    rms = np.sqrt(np.mean(np.square(target, dtype=np.float64), axis=1))
    exact_mask = (peak == 0) | (nz < EXACT_NZ_THRESHOLD)
    near_mask = rms < NEAR_RMS_THRESHOLD
    exact_counts = exact_mask.sum(axis=1)
    near_counts = near_mask.sum(axis=1)
    flags = (exact_counts >= 3) | (near_counts >= 6)
    idxs = np.flatnonzero(flags)
    merged: list[tuple[int,int]] = []
    if idxs.size:
        st = prev = int(idxs[0])
        for x0 in idxs[1:]:
            x = int(x0)
            if x == prev + 1:
                prev = x
            else:
                merged.append((st, prev)); st = prev = x
        merged.append((st, prev))
    for a,b in merged:
        st = a * WINDOW_SEC; en = (b + 1) * WINDOW_SEC; dur = round(en - st, 6)
        sl = slice(a, b+1)
        max_exact = int(exact_counts[sl].max()); max_near = int(near_counts[sl].max())
        exact_union = [TARGET_CHANNELS[i] for i in np.flatnonzero(exact_mask[sl].any(axis=0))]
        near_union = [TARGET_CHANNELS[i] for i in np.flatnonzero(near_mask[sl].any(axis=0))]
        pre = rms_range(arr, sr, max(0, st - CTX_SEC), st)
        post = rms_range(arr, sr, en, min(duration, en + CTX_SEC))
        pre_vals = pre[TARGET_CHANNELS]; post_vals = post[TARGET_CHANNELS]
        active = float(np.max(pre_vals)) > CTX_MAX_TH and float(np.max(post_vals)) > CTX_MAX_TH and float(np.median(pre_vals)) > CTX_MED_TH and float(np.median(post_vals)) > CTX_MED_TH
        if not (dur >= MIN_RUN_SEC and active):
            continue
        runs.append({
            "relative_path": rel(root, path), "file": path.name, "device_dir": device,
            "start_sec": round(st, 3), "end_sec": round(en, 3), "duration_sec": round(dur, 3),
            "max_exact_no_data_count": max_exact, "max_near_no_data_count": max_near,
            "exact_no_data_channels_union": ";".join(f"ch{x}" for x in exact_union),
            "near_no_data_channels_union": ";".join(f"ch{x}" for x in near_union),
        })
    if runs:
        summary["dropout_candidate"] = 1
        summary["dropout_run_count"] = len(runs)
        summary["dropout_ranges"] = " | ".join(f"{r['start_sec']:.1f}-{r['end_sec']:.1f}s exact={r['exact_no_data_channels_union'] or '-'} near={r['near_no_data_channels_union'] or '-'}" for r in runs)
    return summary, runs


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str] | None = None) -> None:
    if fields is None:
        fields = list(rows[0].keys()) if rows else ["relative_path"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader(); w.writerows(rows)


def summarize(rows: list[dict[str, Any]], dropout_runs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    by = defaultdict(lambda: {"audio_files": 0, "channel_shape_candidates": 0, "dropout_files": 0, "dropout_runs": 0})
    for r in rows:
        d = by[str(r.get("device_dir", ""))]
        d["audio_files"] += 1
        if int(r.get("channel_shape_candidate", 0) or 0): d["channel_shape_candidates"] += 1
        if int(r.get("dropout_candidate", 0) or 0):
            d["dropout_files"] += 1
            d["dropout_runs"] += int(r.get("dropout_run_count", 0) or 0)
    reason_counts = Counter()
    for r in rows:
        for x in str(r.get("channel_reasons", "")).split("|"):
            if x: reason_counts[x] += 1
    out = {
        "audio_files": len(rows),
        "channel_shape_candidates": sum(1 for r in rows if int(r.get("channel_shape_candidate", 0) or 0)),
        "dropout_files": sum(1 for r in rows if int(r.get("dropout_candidate", 0) or 0)),
        "dropout_runs": sum(int(r.get("dropout_run_count", 0) or 0) for r in rows),
        "by_device": dict(by),
        "channel_reason_counts": reason_counts.most_common(),
    }
    if dropout_runs is not None:
        exact = [r for r in dropout_runs if int(r.get("max_exact_no_data_count", 0)) >= 3]
        near = [r for r in dropout_runs if int(r.get("max_exact_no_data_count", 0)) < 3 and int(r.get("max_near_no_data_count", 0)) >= 6]
        out.update({
            "exact_dropout_files": len(set(r["relative_path"] for r in exact)),
            "exact_dropout_runs": len(exact),
            "near_dropout_files": len(set(r["relative_path"] for r in near)),
            "near_dropout_runs": len(near),
        })
    return out


def load_old_dropout() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    summary_files = sorted(RECORD_DIR.glob("changhong_local_dropout_summary_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    runs_files = sorted(RECORD_DIR.glob("changhong_local_dropout_candidate_runs_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not summary_files or not runs_files:
        return [], []
    with runs_files[0].open("r", encoding="utf-8-sig", newline="") as f:
        runs = list(csv.DictReader(f))
    # Create file-level rows from runs only; these already represent candidates.
    seen: dict[str, dict[str, Any]] = {}
    for r in runs:
        relp = r["relative_path"]
        if relp not in seen:
            seen[relp] = {"relative_path": relp, "device_dir": r.get("top_dir") or Path(relp).parts[0], "dropout_candidate": 1, "dropout_run_count": 0}
        seen[relp]["dropout_run_count"] += 1
    return list(seen.values()), runs


def render_loss_figure(root: Path, run: dict[str, Any], label: str, out_path: Path) -> str:
    path = root / Path(run["relative_path"])
    meta = parse_meta(path)
    sr = int(meta["sample_rate"] or EXPECTED_SR)
    channels = int(meta["channels"] or CHANNELS)
    bits = int(meta["bits_per_sample"] or BITS)
    size = path.stat().st_size
    frame_bytes = max(1, channels * max(1, bits // 8))
    frames = (max(0, size - int(meta["data_offset"])) // frame_bytes)
    arr = np.memmap(path, dtype="<i2", mode="r", offset=int(meta["data_offset"]), shape=(frames * channels,)).reshape(frames, channels)
    st = max(0.0, float(run["start_sec"]) - 0.7)
    en = min(frames / sr, float(run["end_sec"]) + 0.7)
    s = int(round(st * sr)); e = int(round(en * sr))
    seg = np.asarray(arr[s:e, :], dtype=np.int32)
    if seg.shape[0] < 10:
        return ""
    W, H = 1400, 950
    img = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    title = f"{label}: {run['relative_path']}  loss {float(run['start_sec']):.1f}-{float(run['end_sec']):.1f}s"
    draw.text((20, 12), title, fill=(20,20,20), font=font)
    # waveform panel
    left, top, width, track_h = 70, 50, 1260, 48
    times = np.linspace(st, en, seg.shape[0])
    ds = max(1, seg.shape[0] // width)
    tds = times[::ds]
    for ch in range(CHANNELS):
        y0 = top + ch * track_h
        draw.text((15, y0 + 14), f"ch{ch}", fill=(0,0,0), font=font)
        draw.line((left, y0 + track_h//2, left+width, y0 + track_h//2), fill=(220,220,220))
        vals = seg[::ds, ch].astype(np.float64)
        scale = max(1.0, np.percentile(np.abs(vals), 99) if vals.size else 1.0)
        pts = []
        for t, v in zip(tds, vals):
            x = left + int((t - st) / max(1e-9, en - st) * width)
            y = y0 + track_h//2 - int((v / scale) * (track_h//2 - 4))
            pts.append((x,y))
        if len(pts) > 1:
            draw.line(pts, fill=(35,90,170), width=1)
    # shade dropout interval in waveform
    x1 = left + int((float(run["start_sec"]) - st) / max(1e-9, en-st) * width)
    x2 = left + int((float(run["end_sec"]) - st) / max(1e-9, en-st) * width)
    draw.rectangle((x1, top, x2, top + CHANNELS*track_h), outline=(220,60,50), width=3)
    draw.text((left, top + CHANNELS*track_h + 8), "Waveform panel: red box is detected local data-loss interval", fill=(80,80,80), font=font)
    # spectrogram strips for ch2-ch7
    spec_top = top + CHANNELS*track_h + 40
    strip_h = 70
    draw.text((20, spec_top - 24), "Spectrogram strips (ch2-ch7, 0-8kHz). Dark vertical bands indicate missing/near-zero data.", fill=(20,20,20), font=font)
    for row_idx, ch in enumerate(TARGET_CHANNELS):
        y = spec_top + row_idx * strip_h
        draw.text((20, y + 24), f"ch{ch}", fill=(0,0,0), font=font)
        x = seg[:, ch].astype(np.float32)
        if np.max(np.abs(x)) <= 1:
            spec = np.zeros((64, 120), dtype=np.uint8)
        else:
            f, t, S = signal.spectrogram(x, fs=sr, nperseg=512, noverlap=384, scaling="spectrum", mode="magnitude")
            keep = f <= min(8000, sr/2)
            S = S[keep, :]
            S = np.log10(S + 1e-3)
            lo, hi = np.percentile(S, 5), np.percentile(S, 99)
            if hi <= lo: hi = lo + 1
            norm = np.clip((S - lo) / (hi - lo), 0, 1)
            # color: black->blue->yellow
            arrc = np.zeros((norm.shape[0], norm.shape[1], 3), dtype=np.uint8)
            arrc[...,0] = (np.clip((norm - 0.45) / 0.55, 0, 1) * 255).astype(np.uint8)
            arrc[...,1] = (np.clip(norm * 1.2, 0, 1) * 220).astype(np.uint8)
            arrc[...,2] = (np.clip(1.0 - norm * 0.4, 0, 1) * 120).astype(np.uint8)
            spec_img = Image.fromarray(arrc[::-1, :, :], "RGB")
            spec_img = spec_img.resize((width, strip_h-8))
            img.paste(spec_img, (left, y))
            # red interval overlay
            draw.rectangle((x1, y, x2, y + strip_h - 8), outline=(255,70,60), width=2)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return str(out_path)


def top_runs(runs: list[dict[str, Any]], n: int = 8) -> list[dict[str, Any]]:
    return sorted(runs, key=lambda r: float(r.get("duration_sec", 0)), reverse=True)[:n]


def html_table(rows: list[list[Any]], headers: list[str]) -> str:
    out = ["<table>", "<thead><tr>" + "".join(f"<th>{html.escape(str(h))}</th>" for h in headers) + "</tr></thead>", "<tbody>"]
    for row in rows:
        out.append("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in row) + "</tr>")
    out.append("</tbody></table>")
    return "\n".join(out)


def main() -> int:
    start = time.time()
    append_plan("- 对比报告脚本已启动：旧数据 `F:\\长虹`，新数据 `F:\\record\\fw0508\\长虹4`；将生成 HTML 对比报告和频谱/波形示例图。")
    old_files = audio_files(OLD_ROOT, OLD_DIRS)
    new_files = audio_files(NEW_ROOT, NEW_DIRS)
    progress("scan_done", old_files=len(old_files), new_files=len(new_files))
    old_shape_rows: list[dict[str, Any]] = []
    new_shape_rows: list[dict[str, Any]] = []
    for label, root, files, rows in [("old", OLD_ROOT, old_files, old_shape_rows), ("new", NEW_ROOT, new_files, new_shape_rows)]:
        for i, p in enumerate(files, 1):
            rows.append(classify_shape(p, root))
            if i == 1 or i % 500 == 0:
                progress(f"shape_{label}", processed=i, total=len(files), channel_candidates=sum(int(r.get("channel_shape_candidate",0) or 0) for r in rows), latest=rel(root,p))
    # Old dropout from existing analysis; new dropout from full current dataset.
    old_dropout_file_rows, old_dropout_runs = load_old_dropout()
    new_dropout_file_rows: list[dict[str, Any]] = []
    new_dropout_runs: list[dict[str, Any]] = []
    for i, p in enumerate(new_files, 1):
        fr, rr = analyze_dropout_file(p, NEW_ROOT)
        new_dropout_file_rows.append(fr); new_dropout_runs.extend(rr)
        if i == 1 or i % 200 == 0:
            progress("dropout_new", processed=i, total=len(new_files), dropout_files=sum(1 for r in new_dropout_file_rows if r["dropout_candidate"]), dropout_runs=len(new_dropout_runs), latest=rel(NEW_ROOT,p))
    # Merge dropout flags into shape rows for summaries.
    old_drop_by_rel = {r["relative_path"]: r for r in old_dropout_file_rows}
    new_drop_by_rel = {r["relative_path"]: r for r in new_dropout_file_rows}
    for r in old_shape_rows:
        d = old_drop_by_rel.get(r["relative_path"], {"dropout_candidate": 0, "dropout_run_count": 0, "dropout_ranges": ""})
        r.update(d)
    for r in new_shape_rows:
        d = new_drop_by_rel.get(r["relative_path"], {"dropout_candidate": 0, "dropout_run_count": 0, "dropout_ranges": ""})
        r.update(d)
    # Write CSVs.
    write_csv(Path(str(OUT_PREFIX) + "_old_file_summary.csv"), old_shape_rows)
    write_csv(Path(str(OUT_PREFIX) + "_new_file_summary.csv"), new_shape_rows)
    write_csv(Path(str(OUT_PREFIX) + "_old_dropout_runs.csv"), old_dropout_runs)
    write_csv(Path(str(OUT_PREFIX) + "_new_dropout_runs.csv"), new_dropout_runs)
    old_summary = summarize(old_shape_rows, old_dropout_runs)
    new_summary = summarize(new_shape_rows, new_dropout_runs)
    # Render figures.
    fig_entries: list[dict[str, str]] = []
    for label, root, runs in [("旧固件 F盘长虹", OLD_ROOT, old_dropout_runs), ("新固件 fw0508长虹4", NEW_ROOT, new_dropout_runs)]:
        for idx, run in enumerate(top_runs(runs, 8), 1):
            try:
                fig_path = FIG_DIR / f"{('old' if '旧' in label else 'new')}_{idx:02d}.png"
                render_loss_figure(root, run, label, fig_path)
                fig_entries.append({"label": label, "relative_path": run["relative_path"], "range": f"{run['start_sec']}-{run['end_sec']}s", "img": str(fig_path)})
            except Exception as exc:
                print(f"WARN figure failed {label} {run.get('relative_path')}: {exc}", file=sys.stderr)
    summary = {
        "old_root": str(OLD_ROOT), "new_root": str(NEW_ROOT),
        "old_summary": old_summary, "new_summary": new_summary,
        "fig_dir": str(FIG_DIR),
        "old_file_summary_csv": str(Path(str(OUT_PREFIX) + "_old_file_summary.csv")),
        "new_file_summary_csv": str(Path(str(OUT_PREFIX) + "_new_file_summary.csv")),
        "old_dropout_runs_csv": str(Path(str(OUT_PREFIX) + "_old_dropout_runs.csv")),
        "new_dropout_runs_csv": str(Path(str(OUT_PREFIX) + "_new_dropout_runs.csv")),
        "summary_json": str(Path(str(OUT_PREFIX) + "_summary.json")),
        "html_report": str(Path(str(OUT_PREFIX) + "_report.html")),
        "elapsed_sec": round(time.time() - start, 3),
    }
    Path(str(OUT_PREFIX) + "_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    # Build HTML.
    def dataset_rows(name: str, s: dict[str, Any]) -> list[Any]:
        return [name, s["audio_files"], s["channel_shape_candidates"], s["dropout_files"], s["dropout_runs"], s.get("exact_dropout_files", ""), s.get("near_dropout_files", "")]
    html_parts = [
        "<!doctype html><html><head><meta charset='utf-8'><title>长虹新旧固件录音异常对比报告</title>",
        "<style>body{font-family:'Microsoft YaHei',Segoe UI,sans-serif;margin:24px;background:#f7f4ed;color:#232323}h1{font-size:28px}h2{margin-top:28px}.card{background:#fff;border:1px solid #e2dccf;border-radius:14px;padding:18px;margin:16px 0;box-shadow:0 2px 10px #0000000d}table{border-collapse:collapse;width:100%;background:#fff}th,td{border:1px solid #ddd2c0;padding:8px;font-size:13px}th{background:#efe6d6}.warn{color:#b42318;font-weight:700}.ok{color:#137333;font-weight:700}.fig{max-width:100%;border:1px solid #ddd;border-radius:8px;background:#fff}.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}.small{font-size:12px;color:#666}</style></head><body>",
        "<h1>长虹新旧压测固件录音异常对比报告</h1>",
        f"<p>旧数据：<code>{html.escape(str(OLD_ROOT))}</code>；新数据：<code>{html.escape(str(NEW_ROOT))}</code>。主要变量：更新压测固件。</p>",
        "<div class='card'><h2>总览</h2>",
        html_table([
            dataset_rows("旧固件 / F:\\长虹", old_summary),
            dataset_rows("新固件 / fw0508长虹4", new_summary),
        ], ["数据集", "音频数", "通道错乱/形态异常候选", "中间丢数据文件", "中间丢数据段", "完全无数据型文件", "近无数据型文件"]),
        "<p class='small'>说明：通道错乱/形态异常为脚本候选，需要结合波形/听感复核；中间丢数据要求异常段前后仍有有效音频，排除开头/结尾静音。</p></div>",
        "<div class='card'><h2>分设备统计 - 旧固件</h2>",
        html_table([[k, v["audio_files"], v["channel_shape_candidates"], v["dropout_files"], v["dropout_runs"]] for k,v in sorted(old_summary["by_device"].items())], ["设备目录", "音频数", "通道候选", "丢数据文件", "丢数据段"]),
        "</div><div class='card'><h2>分设备统计 - 新固件</h2>",
        html_table([[k, v["audio_files"], v["channel_shape_candidates"], v["dropout_files"], v["dropout_runs"]] for k,v in sorted(new_summary["by_device"].items())], ["设备目录", "音频数", "通道候选", "丢数据文件", "丢数据段"]),
        "</div><div class='card'><h2>通道形态异常原因对比</h2>",
        "<div class='grid'><div><h3>旧固件</h3>" + html_table([[a,b] for a,b in old_summary["channel_reason_counts"][:20]], ["原因", "文件数"]) + "</div><div><h3>新固件</h3>" + html_table([[a,b] for a,b in new_summary["channel_reason_counts"][:20]], ["原因", "文件数"]) + "</div></div></div>",
        "<div class='card'><h2>中间丢数据可视化示例</h2><p>每张图上半部分是 8 通道波形，红框为检测到的丢数据区间；下半部分是 ch2-ch7 的频谱条带，暗色竖带对应丢失/近零数据。</p>",
    ]
    for ent in fig_entries:
        rel_img = os.path.relpath(ent["img"], Path(str(OUT_PREFIX) + "_report.html").parent)
        html_parts.append(f"<h3>{html.escape(ent['label'])}: {html.escape(ent['relative_path'])} ({html.escape(ent['range'])})</h3><img class='fig' src='{html.escape(rel_img)}'>")
    html_parts.extend([
        "</div><div class='card'><h2>输出文件</h2><ul>",
        f"<li>JSON 汇总：<code>{html.escape(summary['summary_json'])}</code></li>",
        f"<li>旧固件文件明细：<code>{html.escape(summary['old_file_summary_csv'])}</code></li>",
        f"<li>新固件文件明细：<code>{html.escape(summary['new_file_summary_csv'])}</code></li>",
        f"<li>旧固件丢数据段：<code>{html.escape(summary['old_dropout_runs_csv'])}</code></li>",
        f"<li>新固件丢数据段：<code>{html.escape(summary['new_dropout_runs_csv'])}</code></li>",
        "</ul></div></body></html>"
    ])
    Path(str(OUT_PREFIX) + "_report.html").write_text("\n".join(html_parts), encoding="utf-8")
    progress("done", html_report=str(Path(str(OUT_PREFIX) + "_report.html")), summary_json=str(Path(str(OUT_PREFIX) + "_summary.json")), elapsed_sec=summary["elapsed_sec"], old=old_summary, new=new_summary)
    append_plan(f"- 新旧固件对比报告完成：`{Path(str(OUT_PREFIX) + '_report.html')}`。旧数据丢数据 {old_summary['dropout_files']} 个文件，新数据丢数据 {new_summary['dropout_files']} 个文件；频谱/波形示例目录 `{FIG_DIR}`。")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
