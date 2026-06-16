# -*- coding: utf-8 -*-
"""生成长虹4当前测试数据 I2S 复核报告。

本报告在已有全量分析结果基础上，复核 59 个通道形态候选：
- 具备连续扫频回采且符合“1、2 通道信息跑到 7、8 通道”的，归为真实通道错乱候选。
- 回采通道整体缺失、时长过短、没有连续扫频回采信息的，归为不具备通道错乱分析条件。
"""
from __future__ import annotations

import base64
import csv
import html
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
from scipy import signal

from generate_changhong_mail_body_report import (
    CHANNELS_DEFAULT,
    ROOT,
    SUMMARY_PATH,
    draw_grid,
    fmt_int,
    get_font,
    pct,
    read_pcm_or_wave,
    spectrogram_color,
)


SUBJECT = "【OBU-I2S稳定性压测】灵犀屏项目I2S声道错乱稳定性压测"
CURRENT_ROOT = Path(r"F:\record\fw0508\长虹4")
OLD_ROOT = Path(r"F:\长虹")
OUT_DIR = ROOT / "htmlreport" / "temp"
NEW_FILE_SUMMARY = ROOT / "record" / "changhong_firmware_compare_20260511_112011_new_file_summary.csv"


def load_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_latest_chuangwei_summary() -> dict[str, Any] | None:
    files = sorted(
        (ROOT / "record").glob("fw0508_chuangwei_i2s_analysis_*_summary.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not files:
        return None
    data = json.loads(files[0].read_text(encoding="utf-8"))
    data["_summary_path"] = str(files[0])
    return data


def as_float(row: dict[str, str], key: str, default: float = 0.0) -> float:
    try:
        return float(row.get(key) or default)
    except ValueError:
        return default


def is_true_channel_disorder(row: dict[str, str]) -> bool:
    """判定 1、2 通道信息是否跑到 7、8 通道。

    正常口径：人看 1/2 通道（脚本 ch0/ch1）是标记信息和真实录音，
    人看 3-8 通道（脚本 ch2-ch7）是扫频回采。当前错乱典型表现为：
    ch6/ch7 出现原本 ch0/ch1 的低电平/高电平特征，ch0-ch5 出现连续扫频回采。
    """

    duration = as_float(row, "duration_sec")
    rms = [as_float(row, f"rms_ch{i}") for i in range(CHANNELS_DEFAULT)]
    active_0_5 = sum(1 for idx in range(6) if rms[idx] > 1000)
    return duration >= 10 and active_0_5 >= 5 and rms[6] < 300 and rms[7] > 15000


def classify_channel_candidates(rows: list[dict[str, str]], dropout_set: set[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for row in rows:
        if row.get("channel_shape_candidate") != "1":
            continue
        rel = row["relative_path"]
        duration = as_float(row, "duration_sec")
        rms = [as_float(row, f"rms_ch{i}") for i in range(CHANNELS_DEFAULT)]
        zero = [as_float(row, f"zero_ratio_ch{i}") for i in range(CHANNELS_DEFAULT)]
        active_0_5 = sum(1 for idx in range(6) if rms[idx] > 1000)
        active_return_2_7 = sum(1 for idx in range(2, 8) if rms[idx] > 1000)
        true_disorder = is_true_channel_disorder(row)
        if true_disorder:
            classification = "TRUE_CHANNEL_DISORDER"
            reason = "具备连续扫频回采；ch6/ch7 呈现原 1/2 通道低电平/高电平特征，ch0-ch5 出现扫频回采，符合 1、2 通道信息跑到 7、8 通道。"
        else:
            classification = "NOT_ANALYZABLE"
            if duration < 10:
                reason = "录音时长过短，且 3-8 扫频回采通道整体缺失或不连续，不能作为通道错乱判定依据。"
            elif active_return_2_7 < 4:
                reason = "3-8 扫频回采通道整体缺失，没有连续扫频回采信息，不能作为通道错乱判定依据。"
            else:
                reason = "通道形态异常但未满足真实通道错乱判据，需归入不具备自动定性条件。"
        results.append(
            {
                "relative_path": rel,
                "device_dir": row["device_dir"],
                "source_path": str(CURRENT_ROOT / Path(rel)),
                "file": row["file"],
                "duration_sec": f"{duration:.3f}",
                "format": row["format"],
                "classification": classification,
                "review_reason": reason,
                "overlap_middle_dropout": "1" if rel in dropout_set else "0",
                "active_channels_ch0_ch5": active_0_5,
                "active_return_channels_ch2_ch7": active_return_2_7,
                "rms_ch0_ch7": ";".join(f"{v:.1f}" for v in rms),
                "zero_ratio_ch0_ch7": ";".join(f"{v:.3f}" for v in zero),
                "channel_reasons": row.get("channel_reasons", ""),
            }
        )
    return results


def parse_channels(text: str) -> list[int]:
    channels: list[int] = []
    for part in (text or "").replace(",", ";").split(";"):
        part = part.strip().lower()
        if not part.startswith("ch"):
            continue
        try:
            ch = int(part[2:])
        except ValueError:
            continue
        if 0 <= ch < CHANNELS_DEFAULT:
            channels.append(ch)
    return channels


def choose_dropout_example(runs: list[dict[str, str]]) -> dict[str, str]:
    def score(row: dict[str, str]) -> tuple[int, int, float, float]:
        exact = int(float(row.get("max_exact_no_data_count") or 0))
        near = int(float(row.get("max_near_no_data_count") or 0))
        duration = float(row.get("duration_sec") or 0)
        return exact, near, -abs(duration - 0.6), duration

    return sorted(runs, key=score, reverse=True)[0]


def select_examples(review_rows: list[dict[str, Any]], dropout_runs: list[dict[str, str]]) -> dict[str, Any]:
    true_rows = [r for r in review_rows if r["classification"] == "TRUE_CHANNEL_DISORDER"]
    not_rows = [r for r in review_rows if r["classification"] == "NOT_ANALYZABLE"]
    true_example = max(true_rows, key=lambda r: float(r["duration_sec"]))
    not_example = max(not_rows, key=lambda r: float(r["duration_sec"]))
    dropout_example = choose_dropout_example(dropout_runs)
    return {
        "true_disorder": true_example,
        "not_analyzable": not_example,
        "dropout": dropout_example,
    }


def render_audio_figure(
    audio_path: Path,
    out_path: Path,
    title: str,
    subtitle: str,
    spec_ch: int,
    interval: tuple[float, float] | None = None,
    highlight_lanes: list[int] | None = None,
) -> None:
    data, sr, channels = read_pcm_or_wave(audio_path)
    if data.shape[0] == 0 or channels != CHANNELS_DEFAULT:
        raise RuntimeError(f"invalid audio for figure: {audio_path}")

    duration = data.shape[0] / sr
    width, height = 1280, 820
    left, right = 74, width - 28
    wave_top, wave_bottom = 74, 468
    spec_top, spec_bottom = 520, height - 58
    usable_w = right - left
    lane_h = (wave_bottom - wave_top) / CHANNELS_DEFAULT

    img = Image.new("RGB", (width, height), (0, 13, 12))
    draw = ImageDraw.Draw(img)
    title_font = get_font(20, bold=True)
    font = get_font(16)
    small = get_font(13)
    wave = (22, 205, 175)
    text = (204, 235, 226)
    muted = (118, 169, 158)
    red = (255, 64, 72)
    amber = (245, 170, 42)

    draw.text((24, 12), title, fill=text, font=title_font)
    draw.text((24, 42), subtitle, fill=muted, font=small)
    draw_grid(draw, (left, wave_top, right, wave_bottom), 12, 8)

    frames = data.shape[0]
    edges = np.linspace(0, frames, usable_w + 1, dtype=np.int64)
    scales = []
    for ch in range(CHANNELS_DEFAULT):
        vals = data[:, ch].astype(np.float32)
        scale = float(np.percentile(np.abs(vals), 99.6)) if vals.size else 1.0
        if scale < 20:
            scale = max(20.0, float(np.max(np.abs(vals))) if vals.size else 20.0)
        scales.append(scale)

    for ch in range(CHANNELS_DEFAULT):
        center = int(wave_top + lane_h * (ch + 0.5))
        amp = int(lane_h * 0.36)
        draw.text((24, center - 9), f"ch{ch}", fill=muted, font=small)
        draw.line((left, center, right, center), fill=(0, 91, 82), width=1)
        scale = scales[ch]
        for xi in range(usable_w):
            a = int(edges[xi])
            b = int(edges[xi + 1])
            if b <= a:
                b = min(frames, a + 1)
            vals = data[a:b, ch].astype(np.float32)
            mn = float(vals.min()) if vals.size else 0.0
            mx = float(vals.max()) if vals.size else 0.0
            y1 = center - int(max(-1.0, min(1.0, mx / scale)) * amp)
            y2 = center - int(max(-1.0, min(1.0, mn / scale)) * amp)
            x = left + xi
            if abs(y2 - y1) <= 1:
                draw.point((x, y1), fill=wave)
            else:
                draw.line((x, y1, x, y2), fill=wave, width=1)

    for t in np.arange(0, int(np.ceil(duration)) + 0.1, 5.0):
        x = left + int((t / duration) * usable_w)
        draw.line((x, wave_bottom, x, wave_bottom + 5), fill=muted, width=1)
        draw.text((x - 10, wave_bottom + 8), f"{t:.0f}", fill=muted, font=small)
    draw.text((right - 40, wave_bottom + 8), "sec", fill=muted, font=small)

    if highlight_lanes:
        for ch in highlight_lanes:
            y0 = int(wave_top + lane_h * ch)
            y1 = int(wave_top + lane_h * (ch + 1))
            draw.rectangle((left, y0 + 2, right, y1 - 2), outline=amber, width=2)

    if interval:
        start, end = interval
        x1 = left + int((start / duration) * usable_w)
        x2 = left + int((end / duration) * usable_w)
        draw.rectangle((x1 - 7, wave_top - 4, x2 + 7, wave_bottom + 2), outline=red, width=3)
        draw.text((x1 + 8, wave_top + 7), f"{start:.1f}-{end:.1f}s", fill=red, font=font)

    draw.text((24, spec_top - 28), f"ch{spec_ch} 频谱图（0-8kHz）", fill=text, font=font)
    draw_grid(draw, (left, spec_top, right, spec_bottom), 12, 6)
    spec_data = data[:, spec_ch].astype(np.float32)
    if np.max(np.abs(spec_data)) < 1:
        spec_img = Image.new("RGB", (usable_w, spec_bottom - spec_top), (0, 0, 8))
    else:
        freq, _times, spec = signal.spectrogram(
            spec_data,
            fs=sr,
            nperseg=512,
            noverlap=448,
            scaling="spectrum",
            mode="magnitude",
        )
        spec = spec[freq <= min(8000, sr / 2), :]
        spec = np.log10(spec + 1e-3)
        lo, hi = np.percentile(spec, 3), np.percentile(spec, 99.5)
        if hi <= lo:
            hi = lo + 1.0
        norm = np.clip((spec - lo) / (hi - lo), 0, 1)
        rgb = spectrogram_color(norm[::-1, :])
        resample = getattr(Image, "Resampling", Image).BILINEAR
        spec_img = Image.fromarray(rgb, "RGB").resize((usable_w, spec_bottom - spec_top), resample)
    img.paste(spec_img, (left, spec_top))
    if interval:
        start, end = interval
        x1 = left + int((start / duration) * usable_w)
        x2 = left + int((end / duration) * usable_w)
        draw.rectangle((x1 - 7, spec_top - 2, x2 + 7, spec_bottom + 2), outline=red, width=3)
    draw.text((24, height - 34), "说明：图中 ch0-ch7 对应人看 1-8 通道；完整清单以 CSV 明细为准。", fill=muted, font=small)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, optimize=True)


def b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        return
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def simple_table_rows(rows: list[dict[str, Any]], classification: str) -> str:
    selected = [r for r in rows if r["classification"] == classification]
    html_rows = []
    for idx, row in enumerate(selected, 1):
        html_rows.append(
            "<tr>"
            f"<td>{idx}</td>"
            f"<td class=\"device\">{html.escape(row['device_dir'])}</td>"
            f"<td class=\"mono\">{html.escape(row['relative_path'])}</td>"
            f"<td>{html.escape(row['duration_sec'])}</td>"
            f"<td>{'是' if row['overlap_middle_dropout'] == '1' else '否'}</td>"
            f"<td class=\"mono\">{html.escape(row['review_reason'])}</td>"
            "</tr>"
        )
    return "\n".join(html_rows)


def current_device_rows(summary: dict[str, Any], review_rows: list[dict[str, Any]], dropout_set: set[str]) -> str:
    true_by = Counter(r["device_dir"] for r in review_rows if r["classification"] == "TRUE_CHANNEL_DISORDER")
    na_by = Counter(r["device_dir"] for r in review_rows if r["classification"] == "NOT_ANALYZABLE")
    candidate_set_by_device = {
        dev: {r["relative_path"] for r in review_rows if r["device_dir"] == dev} for dev in summary["new_summary"]["by_device"]
    }
    rows = []
    for dev in sorted(summary["new_summary"]["by_device"]):
        item = summary["new_summary"]["by_device"][dev]
        total = int(item["audio_files"])
        dropout = int(item["dropout_files"])
        true_count = true_by[dev]
        not_count = na_by[dev]
        overlap = len(candidate_set_by_device[dev] & dropout_set)
        abnormal_unique = dropout + true_count + not_count - overlap
        normal = total - abnormal_unique
        rows.append(
            f"""
<tr>
  <td class="device">{html.escape(dev)}</td>
  <td>{fmt_int(total)}</td>
  <td><span class="pill normal">{fmt_int(normal)}</span></td>
  <td><span class="pill warn">{fmt_int(abnormal_unique)}</span></td>
  <td>{pct(abnormal_unique, total)}</td>
  <td>{fmt_int(dropout)}</td>
  <td><span class="pill danger">{fmt_int(true_count)}</span></td>
  <td>{fmt_int(not_count)}</td>
  <td>{fmt_int(overlap)}</td>
</tr>"""
        )
    return "\n".join(rows)


def reason_label(reason: str) -> str:
    labels = {
        "SAMPLE_RATE_16000": "采样率为 16kHz，不符合创维 48kHz 分析口径",
        "CH4_NOT_SILENT": "ch4 按创维口径应静音，但检测到有效数据",
        "CH6_NOT_SILENT": "ch6 按创维口径应静音，但检测到有效数据",
        "CH7_NOT_SILENT": "ch7 按创维口径应静音，但检测到有效数据",
        "CH0_ENERGY_HIGH": "ch0 低电平通道能量偏高",
    }
    return labels.get(reason, reason)


def chuangwei_session_rows(chuangwei: dict[str, Any]) -> str:
    rows = []
    for session, item in sorted(chuangwei.get("by_session", {}).items()):
        total = int(item.get("audio_files", 0))
        abnormal = int(item.get("abnormal_files", 0))
        dropout = int(item.get("dropout_files", 0))
        normal = total - abnormal
        rows.append(
            f"""
<tr>
  <td class="device">{html.escape(session)}</td>
  <td>{fmt_int(total)}</td>
  <td><span class="pill normal">{fmt_int(normal)}</span></td>
  <td><span class="pill warn">{fmt_int(abnormal)}</span></td>
  <td>{pct(abnormal, total)}</td>
  <td>{fmt_int(dropout)}</td>
</tr>"""
        )
    return "\n".join(rows)


def chuangwei_reason_rows(chuangwei: dict[str, Any]) -> str:
    rows = []
    for reason, count in chuangwei.get("reason_counts", []):
        rows.append(
            f"""
<tr>
  <td class="mono">{html.escape(str(reason))}</td>
  <td>{fmt_int(count)}</td>
  <td class="mono">{html.escape(reason_label(str(reason)))}</td>
</tr>"""
        )
    if not rows:
        return '<tr><td class="mono">无</td><td>0</td><td class="mono">未检测到异常原因</td></tr>'
    return "\n".join(rows)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    summary = json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))
    chuangwei = load_latest_chuangwei_summary()
    file_rows = load_csv(NEW_FILE_SUMMARY)
    dropout_runs = load_csv(Path(summary["new_dropout_runs_csv"]))
    dropout_set = {row["relative_path"] for row in dropout_runs}
    review_rows = classify_channel_candidates(file_rows, dropout_set)
    examples = select_examples(review_rows, dropout_runs)

    review_csv = ROOT / "record" / f"changhong4_i2s_channel_candidate_review_{timestamp}.csv"
    review_json = ROOT / "record" / f"changhong4_i2s_channel_candidate_review_{timestamp}.json"
    write_csv(review_csv, review_rows)

    true_rows = [r for r in review_rows if r["classification"] == "TRUE_CHANNEL_DISORDER"]
    not_rows = [r for r in review_rows if r["classification"] == "NOT_ANALYZABLE"]
    true_set = {r["relative_path"] for r in true_rows}
    not_set = {r["relative_path"] for r in not_rows}
    overlap_count = len((true_set | not_set) & dropout_set)

    current_total = int(summary["new_summary"]["audio_files"])
    data_loss_files = int(summary["new_summary"]["dropout_files"])
    current_abnormal_unique = data_loss_files + len(true_rows) + len(not_rows) - overlap_count
    current_normal = current_total - current_abnormal_unique

    old_total = int(summary["old_summary"]["audio_files"])
    old_true_disorder = int(summary["old_summary"]["channel_shape_candidates"])
    old_data_loss = int(summary["old_summary"]["dropout_files"])
    new_true_disorder = len(true_rows)

    # 三类各一张图，避免报告里堆很多频谱图。
    true_img = OUT_DIR / f"changhong_true_channel_disorder_{timestamp}.png"
    not_img = OUT_DIR / f"changhong_not_analyzable_{timestamp}.png"
    dropout_img = OUT_DIR / f"changhong_middle_dropout_{timestamp}.png"

    true_audio = Path(examples["true_disorder"]["source_path"])
    render_audio_figure(
        true_audio,
        true_img,
        "真实通道错乱样例：1、2 通道信息跑到 7、8 通道",
        f"样例：{examples['true_disorder']['relative_path']}；ch0-ch5 有扫频回采，ch6/ch7 呈现原 1/2 通道特征",
        spec_ch=2,
        highlight_lanes=[6, 7],
    )

    not_audio = Path(examples["not_analyzable"]["source_path"])
    render_audio_figure(
        not_audio,
        not_img,
        "不具备分析条件样例：3-8 扫频回采缺失或不连续",
        f"样例：{examples['not_analyzable']['relative_path']}；时长 {examples['not_analyzable']['duration_sec']}s，不能作为通道错乱判断依据",
        spec_ch=2,
        highlight_lanes=[2, 3, 4, 5],
    )

    dropout = examples["dropout"]
    dropout_audio = CURRENT_ROOT / Path(dropout["relative_path"])
    exact_channels = parse_channels(dropout.get("exact_no_data_channels_union", ""))
    spec_ch = exact_channels[0] if exact_channels else 2
    render_audio_figure(
        dropout_audio,
        dropout_img,
        "中间丢数据样例：红框内局部通道无数据",
        f"样例：{dropout['relative_path']}；区间 {float(dropout['start_sec']):.1f}-{float(dropout['end_sec']):.1f}s",
        spec_ch=spec_ch,
        interval=(float(dropout["start_sec"]), float(dropout["end_sec"])),
    )

    review_summary = {
        "current_root": str(CURRENT_ROOT),
        "old_root": str(OLD_ROOT),
        "current_total": current_total,
        "current_normal": current_normal,
        "current_abnormal_unique": current_abnormal_unique,
        "data_loss_files": data_loss_files,
        "true_channel_disorder_files": len(true_rows),
        "not_analyzable_files": len(not_rows),
        "overlap_channel_candidate_and_dropout": overlap_count,
        "old_true_channel_disorder_files": old_true_disorder,
        "old_data_loss_files": old_data_loss,
        "review_csv": str(review_csv),
        "figures": {
            "true_channel_disorder": str(true_img),
            "not_analyzable": str(not_img),
            "middle_dropout": str(dropout_img),
        },
    }
    review_json.write_text(json.dumps(review_summary, ensure_ascii=False, indent=2), encoding="utf-8")

    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    true_count_by_device = Counter(r["device_dir"] for r in true_rows)
    not_count_by_device = Counter(r["device_dir"] for r in not_rows)
    true_by_text = "，".join(f"{dev}={true_count_by_device[dev]}" for dev in sorted(true_count_by_device))
    not_by_text = "，".join(f"{dev}={not_count_by_device[dev]}" for dev in sorted(not_count_by_device))

    css = """
<style>
body { margin:0; padding:0; background:#f1f4ee; color:#1c302b; font-family:"Microsoft YaHei",微软雅黑,"PingFang SC","Noto Sans CJK SC",sans-serif; }
.qmbox .wrap { max-width:1120px; margin:0 auto; padding:28px 18px 44px; }
.qmbox .hero { background:linear-gradient(135deg,#143a34 0%,#1d6b5b 54%,#e5a63d 54%,#f2c36a 100%); border-radius:24px; padding:32px; color:#fff; box-shadow:0 18px 44px rgba(20,58,52,.18); }
.qmbox .hero h1 { margin:0 0 12px; font-size:30px; line-height:1.3; }
.qmbox .hero p { margin:6px 0; font-size:15px; line-height:1.75; max-width:920px; }
.qmbox .chips { margin-top:18px; }
.qmbox .chip { display:inline-block; background:rgba(255,255,255,.16); border:1px solid rgba(255,255,255,.35); color:#fff; border-radius:999px; padding:7px 12px; margin:4px 6px 0 0; font-size:13px; }
.qmbox .firmware-line { margin-top:10px; padding:10px 13px; border-radius:14px; background:rgba(20,58,52,.28); border:1px solid rgba(255,255,255,.28); color:#fff; font-size:14px; line-height:1.7; }
.qmbox .summary { display:grid; grid-template-columns:repeat(4,1fr); gap:14px; margin:18px 0; }
.qmbox .kpi { background:#fff; border-radius:18px; padding:18px; border:1px solid #dae5df; box-shadow:0 10px 28px rgba(28,48,43,.08); }
.qmbox .kpi .label { color:#66776f; font-size:13px; }
.qmbox .kpi .value { font-size:28px; font-weight:800; margin-top:7px; color:#12644f; }
.qmbox .kpi.warn .value { color:#ad7300; }
.qmbox .kpi.danger .value { color:#b3261e; }
.qmbox .section { background:#fff; border-radius:20px; padding:22px; margin-top:18px; border:1px solid #dae5df; box-shadow:0 10px 28px rgba(28,48,43,.07); }
.qmbox .section h2 { margin:0 0 14px; font-size:20px; color:#143a34; }
.qmbox .callout { border-radius:16px; padding:15px 17px; line-height:1.75; }
.qmbox .callout.important { border:2px solid #cf2e24; background:#fff0ee; color:#76140f; font-size:16px; }
.qmbox .callout.plan { border-left:5px solid #e5a63d; background:#fff8e8; color:#4f3a13; }
.qmbox table { width:100%; border-collapse:collapse; font-size:13px; }
.qmbox th { background:#143a34; color:#fff; text-align:left; padding:10px 9px; }
.qmbox td { border-bottom:1px solid #e4ebe7; padding:10px 9px; vertical-align:top; }
.qmbox td:not(.device):not(.mono), .qmbox th:not(:first-child) { text-align:right; }
.qmbox .device { font-weight:700; color:#143a34; white-space:nowrap; text-align:left !important; }
.qmbox .mono { font-family:Consolas,"Courier New",monospace; font-size:12px; color:#4f625b; text-align:left !important; }
.qmbox .pill { display:inline-block; min-width:38px; text-align:center; border-radius:999px; padding:3px 9px; font-weight:700; }
.qmbox .pill.normal { background:#dff4e5; color:#166534; }
.qmbox .pill.warn { background:#fff0b8; color:#8a5b00; }
.qmbox .pill.danger { background:#ffd9d5; color:#b3261e; border:1px solid #ef8d86; }
.qmbox .pill.info { background:#e6f0ff; color:#1d4ed8; }
.qmbox .list { margin:0; padding-left:18px; line-height:1.85; color:#465f58; }
.qmbox .figure { width:100%; border-radius:14px; border:1px solid #c9d8d1; box-shadow:0 10px 24px rgba(28,48,43,.12); display:block; }
.qmbox .caption { color:#536963; font-size:13px; line-height:1.7; margin-top:10px; }
.qmbox .footer { color:#6f817b; text-align:center; font-size:12px; margin-top:18px; }
@media (max-width:860px) { .qmbox .summary { grid-template-columns:1fr; } .qmbox .hero h1 { font-size:24px; } .qmbox .section { overflow-x:auto; } }
</style>
"""

    comparison_old_normal = old_total - old_data_loss
    comparison_new_normal = current_total - data_loss_files
    old_channel_rate = old_true_disorder / old_total * 100 if old_total else 0.0
    new_channel_rate = new_true_disorder / current_total * 100 if current_total else 0.0
    channel_rate_ratio = new_channel_rate / old_channel_rate if old_channel_rate else 0.0
    channel_rate_delta = new_channel_rate - old_channel_rate
    old_loss_rate = old_data_loss / old_total * 100 if old_total else 0.0
    new_loss_rate = data_loss_files / current_total * 100 if current_total else 0.0
    loss_rate_ratio = new_loss_rate / old_loss_rate if old_loss_rate else 0.0
    loss_rate_delta = new_loss_rate - old_loss_rate
    cw_total = 0
    cw_abnormal = 0
    cw_normal = 0
    cw_dropout = 0
    cw_copied = 0
    cw_copy_failed = 0
    chuangwei_device_row = ""
    chuangwei_chips = ""
    chuangwei_conclusion = ""
    chuangwei_section = ""
    chuangwei_output_items = ""
    if chuangwei:
        cw_total = int(chuangwei.get("audio_file_count", 0))
        cw_abnormal = int(chuangwei.get("abnormal_file_count", 0))
        cw_normal = cw_total - cw_abnormal
        cw_dropout = int(chuangwei.get("dropout_file_count", 0))
        cw_copied = int(chuangwei.get("copy_ok_files", 0))
        cw_copy_failed = int(chuangwei.get("copy_failed", 0))
        chuangwei_device_row = f"""
<tr>
  <td class="device">创维</td>
  <td>{fmt_int(cw_total)}</td>
  <td><span class="pill normal">{fmt_int(cw_normal)}</span></td>
  <td><span class="pill warn">{fmt_int(cw_abnormal)}</span></td>
  <td>{pct(cw_abnormal, cw_total)}</td>
  <td>{fmt_int(cw_dropout)}</td>
  <td><span class="pill danger">0</span></td>
  <td>0</td>
  <td>0</td>
</tr>"""
        chuangwei_chips = (
            f'<span class="chip">创维录音：{fmt_int(cw_total)}</span>'
            f'<span class="chip">创维异常：{fmt_int(cw_abnormal)}</span>'
        )
        chuangwei_output_items = f"""
        <li>创维补充分析汇总：<span class="mono">{html.escape(chuangwei.get('summary_json', chuangwei.get('_summary_path', '')))}</span></li>
        <li>创维异常明细：<span class="mono">{html.escape(chuangwei.get('anomalies_csv', ''))}</span></li>
        <li>创维异常复制映射：<span class="mono">{html.escape(chuangwei.get('copy_map_csv', ''))}</span></li>
        <li>创维异常音频归档目录：<span class="mono">F:\\record\\fw0508\\创维\\0509yc\\i2s</span></li>"""

    all_current_total = current_total + cw_total
    all_current_normal = current_normal + cw_normal
    all_current_abnormal = current_abnormal_unique + cw_abnormal
    all_data_loss = data_loss_files + cw_dropout
    html_doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(SUBJECT)}</title>
{css}
</head>
<body>
<div class="qmbox">
  <div class="wrap">
    <div class="hero">
      <h1>{html.escape(SUBJECT)}</h1>
      <p>长虹4 当前测试数据 I2S 通道复核报告。正确通道定义：<b>1、2 通道为标记信息和真实录音；3-8 通道为扫频录音回采数据</b>。</p>
      <p>统计范围：<b>F:\\record\\fw0508\\长虹4\\001-004</b>。本报告先给出当前测试数据正常/异常情况，再给出 <b>0430版本</b> 与 <b>0508版本</b> 的通道错乱和中间数据丢失比例对比。</p>
      <div class="chips">
        <span class="chip">生成时间：{generated_at}</span>
        <span class="chip">当前录音：{fmt_int(all_current_total)}</span>
        <span class="chip">当前正常：{fmt_int(all_current_normal)}</span>
        <span class="chip">当前异常：{fmt_int(all_current_abnormal)}</span>
        {chuangwei_chips}
      </div>
      <div class="firmware-line">本次测试 CSK 固件：<b>0508版本</b>；对比 CSK 固件：<b>0430版本</b></div>
    </div>

    <div class="summary">
      <div class="kpi"><div class="label">当前正常录音</div><div class="value">{fmt_int(all_current_normal)}</div></div>
      <div class="kpi warn"><div class="label">当前异常录音</div><div class="value">{fmt_int(all_current_abnormal)}</div></div>
      <div class="kpi danger"><div class="label">真实通道错乱候选</div><div class="value">{fmt_int(len(true_rows))}</div></div>
      <div class="kpi warn"><div class="label">中间数据丢失</div><div class="value">{fmt_int(all_data_loss)}</div></div>
    </div>

    <div class="section">
      <h2>重点结论</h2>
      <div class="callout important">
        当前测试数据共 <b>{fmt_int(all_current_total)}</b> 条录音，其中长虹 <b>{fmt_int(current_total)}</b> 条、创维 <b>{fmt_int(cw_total)}</b> 条；按“中间数据丢失 + 真实通道错乱候选 + 不具备通道错乱分析条件”去重后，异常录音 <b>{fmt_int(all_current_abnormal)}</b> 条，正常录音 <b>{fmt_int(all_current_normal)}</b> 条。长虹原始 59 个通道形态候选复核后，<b>{fmt_int(len(true_rows))}</b> 条符合真实通道错乱特征，<b>{fmt_int(len(not_rows))}</b> 条因回采通道缺失/非连续扫频而不具备通道错乱分析条件。
        <br><br><b>固件对比：</b>0508版本相对0430版本，通道错乱比例由 <b>{old_channel_rate:.3f}%</b> 上升到 <b>{new_channel_rate:.3f}%</b>，约为 <b>{channel_rate_ratio:.1f} 倍</b>，上升 <b>{channel_rate_delta:.3f} 个百分点</b>；中间数据丢失比例由 <b>{old_loss_rate:.2f}%</b> 上升到 <b>{new_loss_rate:.2f}%</b>，约为 <b>{loss_rate_ratio:.1f} 倍</b>，上升 <b>{loss_rate_delta:.2f} 个百分点</b>。
        <div id="rd-optimize-notice" style="margin-top:14px;padding:12px 14px;border:2px solid #b3261e;border-radius:12px;background:#ffecea;color:#76140f;font-weight:800;font-size:16px;line-height:1.7;">对比两个版本，0508版本更新后测试数据显示异常概率增加，请研发分析优化。</div>
        {chuangwei_conclusion}
      </div>
    </div>

    <div class="section">
      <h2>复核判定口径</h2>
      <div class="callout plan">
        正常录音应表现为：1、2 通道保留标记信息和真实录音，3-8 通道有连续扫频录音回采。真实通道错乱按当前观测表现判定为：原本 1、2 通道的信息出现在 7、8 通道，同时 1-6 通道出现扫频回采，等价于“1、2 通道跑到 7、8 通道”。如果 3-8 通道回采整体缺失、录音时长过短、或没有连续扫频回采信息，则不能拿来判断通道是否错乱，单独列为“不具备分析条件”。
      </div>
    </div>

    <div class="section">
      <h2>当前测试数据统计</h2>
      <table>
        <thead><tr><th>设备目录</th><th>录音总数</th><th>正常录音</th><th>异常去重</th><th>异常率</th><th>中间数据丢失</th><th>真实通道错乱候选</th><th>不具备分析条件</th><th>重叠计数</th></tr></thead>
        <tbody>
          {current_device_rows(summary, review_rows, dropout_set)}
          {chuangwei_device_row}
          <tr class="total-row"><td class="device">合计</td><td>{fmt_int(all_current_total)}</td><td><span class="pill normal">{fmt_int(all_current_normal)}</span></td><td><span class="pill warn">{fmt_int(all_current_abnormal)}</span></td><td>{pct(all_current_abnormal, all_current_total)}</td><td>{fmt_int(all_data_loss)}</td><td><span class="pill danger">{fmt_int(len(true_rows))}</span></td><td>{fmt_int(len(not_rows))}</td><td>{fmt_int(overlap_count)}</td></tr>
        </tbody>
      </table>
      <div class="caption">说明：中间数据丢失与真实通道错乱有 {fmt_int(overlap_count)} 条重叠，异常总数按文件去重统计。</div>
    </div>

    <div class="section">
      <h2>异常图示</h2>
      <p class="caption">本版报告仅按三类各放一张典型图，避免频谱图过多。</p>
      <h3>1. 真实通道错乱样例</h3>
      <img class="figure" alt="真实通道错乱样例" src="data:image/png;base64,{b64(true_img)}">
      <div class="caption">样例文件：<span class="mono">{html.escape(examples['true_disorder']['relative_path'])}</span>。黄色框标出 7、8 通道位置；可以看到原本 1、2 通道的标记/高电平特征出现在 7、8 通道，前 1-6 通道出现扫频回采。</div>
      <h3>2. 不具备分析条件样例</h3>
      <img class="figure" alt="不具备分析条件样例" src="data:image/png;base64,{b64(not_img)}">
      <div class="caption">样例文件：<span class="mono">{html.escape(examples['not_analyzable']['relative_path'])}</span>。该类文件 3-8 扫频回采缺失或不连续，不能用于判断通道错乱。</div>
      <h3>3. 中间数据丢失样例</h3>
      <img class="figure" alt="中间数据丢失样例" src="data:image/png;base64,{b64(dropout_img)}">
      <div class="caption">样例文件：<span class="mono">{html.escape(dropout['relative_path'])}</span>；红框为局部通道无数据区间。</div>
    </div>

    <div class="section">
      <h2>0430版本与0508版本对比</h2>
      <table>
        <thead><tr><th>数据批次</th><th>录音总数</th><th>通道错乱文件</th><th>通道错乱比例</th><th>中间数据丢失文件</th><th>中间数据丢失比例</th><th>仅按数据丢失未检出</th></tr></thead>
        <tbody>
          <tr><td class="device">0430版本 F:\\长虹</td><td>{fmt_int(old_total)}</td><td><span class="pill danger">{fmt_int(old_true_disorder)}</span></td><td>{pct(old_true_disorder, old_total, 3)}</td><td><span class="pill warn">{fmt_int(old_data_loss)}</span></td><td>{pct(old_data_loss, old_total)}</td><td>{fmt_int(comparison_old_normal)}</td></tr>
          <tr><td class="device">0508版本 F:\\record\\fw0508\\长虹4\\001-004</td><td>{fmt_int(current_total)}</td><td><span class="pill danger">{fmt_int(new_true_disorder)}</span></td><td>{pct(new_true_disorder, current_total, 3)}</td><td><span class="pill warn">{fmt_int(data_loss_files)}</span></td><td>{pct(data_loss_files, current_total)}</td><td>{fmt_int(comparison_new_normal)}</td></tr>
        </tbody>
      </table>
      <div class="caption">对比说明：0430版本 2 条通道形态候选均符合“1、2 通道跑到 7、8 通道”的真实通道错乱特征；0508版本 59 条通道形态候选中，27 条符合真实通道错乱特征，32 条不具备分析条件，不计入真实通道错乱比例。</div>
    </div>

    <div class="section">
      <h2>输出文件</h2>
      <ul class="list">
        <li>复核明细 CSV：<span class="mono">{html.escape(str(review_csv))}</span></li>
        <li>复核汇总 JSON：<span class="mono">{html.escape(str(review_json))}</span></li>
        <li>原始中间数据丢失明细：<span class="mono">{html.escape(summary['new_dropout_runs_csv'])}</span></li>
        <li>I2S 候选音频归档目录：<span class="mono">F:\\record\\fw0508\\长虹4\\0509yc\\i2s</span></li>
        {chuangwei_output_items}
      </ul>
    </div>

    <div class="footer">统计数据：record/changhong_firmware_compare_20260511_112011_summary.json；报告输出：htmlreport/temp</div>
  </div>
</div>
</body>
</html>
"""

    html_path = OUT_DIR / f"changhong_current_i2s_review_{timestamp}.html"
    latest_path = OUT_DIR / "changhong_current_i2s_review_latest.html"
    html_path.write_text(html_doc, encoding="utf-8")
    latest_path.write_text(html_doc, encoding="utf-8")

    result = {
        "html": str(html_path),
        "latest_html": str(latest_path),
        "review_csv": str(review_csv),
        "review_json": str(review_json),
        "current_total": current_total,
        "current_normal": current_normal,
        "current_abnormal_unique": current_abnormal_unique,
        "all_current_total": all_current_total,
        "all_current_normal": all_current_normal,
        "all_current_abnormal": all_current_abnormal,
        "true_channel_disorder": len(true_rows),
        "not_analyzable": len(not_rows),
        "data_loss_files": data_loss_files,
        "all_data_loss": all_data_loss,
        "chuangwei": chuangwei,
        "figures": review_summary["figures"],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
