# -*- coding: utf-8 -*-
"""生成邮件正文版长虹新旧固件 I2S 对比报告。

输出放到 htmlreport/temp，只保留正文报告，不带从邮件复制出来的发件人、
收件人、转发头等信息。报告内只嵌入一张 8 通道波形 + 单通道频谱图。
"""
from __future__ import annotations

import base64
import csv
import html
import json
import math
import struct
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from scipy import signal


ROOT = Path(r"D:\revolution4s\obu\bootship")
SUMMARY_PATH = ROOT / "record" / "changhong_firmware_compare_20260511_112011_summary.json"
NEW_RUNS_CSV = ROOT / "record" / "changhong_firmware_compare_20260511_112011_new_dropout_runs.csv"
OUT_DIR = ROOT / "htmlreport" / "temp"
SUBJECT = "【OBU-I2S稳定性压测】灵犀屏项目I2S声道错乱稳定性压测"
SUBTITLE = "长虹机顶盒新旧压测固件 I2S 录音通道形态与中间丢数据对比"
SR_DEFAULT = 16000
CHANNELS_DEFAULT = 8
BITS_DEFAULT = 16


def fmt_int(value: Any) -> str:
    return f"{int(value):,}"


def pct(num: int | float, den: int | float, digits: int = 2) -> str:
    if not den:
        return f"{0:.{digits}f}%"
    return f"{float(num) / float(den) * 100:.{digits}f}%"


def pct_float(num: int | float, den: int | float, digits: int = 2) -> float:
    if not den:
        return 0.0
    return round(float(num) / float(den) * 100, digits)


def parse_ch_list(text: str) -> list[int]:
    out: list[int] = []
    for part in (text or "").replace(",", ";").split(";"):
        part = part.strip().lower()
        if not part.startswith("ch"):
            continue
        try:
            ch = int(part[2:])
        except ValueError:
            continue
        if 0 <= ch < CHANNELS_DEFAULT:
            out.append(ch)
    return out


def read_pcm_or_wave(path: Path) -> tuple[np.ndarray, int, int]:
    data = path.read_bytes()
    sr = SR_DEFAULT
    channels = CHANNELS_DEFAULT
    bits = BITS_DEFAULT
    data_offset = 0
    data_size = len(data)

    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        pos = 12
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            chunk_size = int.from_bytes(data[pos + 4 : pos + 8], "little", signed=False)
            cstart = pos + 8
            cend = min(cstart + chunk_size, len(data))
            if chunk_id == b"fmt " and chunk_size >= 16:
                fmt = data[cstart : cstart + 16]
                _audio_fmt, channels, sr, _byte_rate, _block_align, bits = struct.unpack("<HHIIHH", fmt)
            elif chunk_id == b"data":
                data_offset = cstart
                data_size = max(0, cend - cstart)
                break
            pos = cend + (chunk_size % 2)

    frame_bytes = max(1, channels * max(1, bits // 8))
    valid_size = data_size - (data_size % frame_bytes)
    raw = np.frombuffer(data[data_offset : data_offset + valid_size], dtype="<i2")
    if raw.size == 0:
        return np.zeros((0, CHANNELS_DEFAULT), dtype=np.int16), sr, channels
    frames = raw.size // channels
    return raw[: frames * channels].reshape(frames, channels), sr, channels


def get_font(size: int = 16, bold: bool = False) -> ImageFont.ImageFont:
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


def spectrogram_color(norm: np.ndarray) -> np.ndarray:
    # 近似音频工具常见深色频谱：黑/蓝紫 -> 红 -> 橙黄。
    stops = [
        (0.00, (0, 0, 8)),
        (0.18, (18, 0, 70)),
        (0.42, (96, 0, 130)),
        (0.68, (205, 25, 58)),
        (0.86, (255, 120, 30)),
        (1.00, (255, 232, 86)),
    ]
    lut = np.zeros((256, 3), dtype=np.uint8)
    for i in range(256):
        v = i / 255.0
        color = stops[-1][1]
        for (a, ca), (b, cb) in zip(stops, stops[1:]):
            if a <= v <= b:
                t = 0.0 if b == a else (v - a) / (b - a)
                color = tuple(int(ca[j] + (cb[j] - ca[j]) * t) for j in range(3))
                break
        lut[i] = color
    idx = np.clip(norm * 255, 0, 255).astype(np.uint8)
    return lut[idx]


def draw_grid(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], x_steps: int, y_steps: int) -> None:
    x0, y0, x1, y1 = box
    major = (0, 84, 74)
    minor = (0, 48, 44)
    for i in range(x_steps + 1):
        x = int(x0 + (x1 - x0) * i / x_steps)
        draw.line((x, y0, x, y1), fill=major if i % 2 == 0 else minor, width=1)
    for i in range(y_steps + 1):
        y = int(y0 + (y1 - y0) * i / y_steps)
        draw.line((x0, y, x1, y), fill=major if i % 2 == 0 else minor, width=1)


def render_audio_snapshot(audio_path: Path, run: dict[str, str], out_path: Path) -> str:
    data, sr, channels = read_pcm_or_wave(audio_path)
    if channels != CHANNELS_DEFAULT or data.shape[0] == 0:
        raise RuntimeError(f"audio not valid for rendering: {audio_path}")

    duration = data.shape[0] / sr
    start = float(run["start_sec"])
    end = float(run["end_sec"])
    exact_channels = parse_ch_list(run.get("exact_no_data_channels_union", ""))
    near_channels = parse_ch_list(run.get("near_no_data_channels_union", ""))
    spec_ch = exact_channels[0] if exact_channels else (near_channels[0] if near_channels else 4)

    width, height = 1280, 820
    img = Image.new("RGB", (width, height), (0, 13, 12))
    draw = ImageDraw.Draw(img)
    title_font = get_font(20, bold=True)
    font = get_font(16)
    small = get_font(13)
    wave = (14, 188, 160)
    wave_bright = (22, 205, 175)
    text = (204, 235, 226)
    muted = (118, 169, 158)
    red = (255, 64, 72)

    draw.text((24, 12), "8通道波形 + 单通道频谱示意（红框为中间丢数据区间）", fill=text, font=title_font)
    rel = run.get("relative_path", str(audio_path))
    draw.text((24, 42), f"样例：{rel}    丢数据：{start:.1f}-{end:.1f}s    频谱通道：ch{spec_ch}", fill=muted, font=small)

    left, right = 74, width - 28
    wave_top, wave_bottom = 74, 468
    spec_top, spec_bottom = 520, height - 58
    lane_h = (wave_bottom - wave_top) / CHANNELS_DEFAULT
    draw_grid(draw, (left, wave_top, right, wave_bottom), 12, 8)

    usable_w = right - left
    frame_count = data.shape[0]
    edges = np.linspace(0, frame_count, usable_w + 1, dtype=np.int64)
    channel_scale = []
    for ch in range(CHANNELS_DEFAULT):
        vals = data[:, ch].astype(np.float32)
        scale = float(np.percentile(np.abs(vals), 99.6)) if vals.size else 1.0
        if scale < 20:
            scale = max(20.0, float(np.max(np.abs(vals))) if vals.size else 20.0)
        channel_scale.append(scale)

    for ch in range(CHANNELS_DEFAULT):
        center = int(wave_top + lane_h * (ch + 0.5))
        amp = int(lane_h * 0.36)
        draw.text((24, center - 9), f"ch{ch}", fill=muted, font=small)
        draw.line((left, center, right, center), fill=(0, 91, 82), width=1)
        scale = channel_scale[ch]
        for xi in range(usable_w):
            a = int(edges[xi])
            b = int(edges[xi + 1])
            if b <= a:
                b = min(frame_count, a + 1)
            vals = data[a:b, ch].astype(np.float32)
            if vals.size == 0:
                mn = mx = 0.0
            else:
                mn = float(vals.min())
                mx = float(vals.max())
            y1 = center - int(max(-1.0, min(1.0, mx / scale)) * amp)
            y2 = center - int(max(-1.0, min(1.0, mn / scale)) * amp)
            x = left + xi
            if abs(y2 - y1) <= 1:
                draw.point((x, y1), fill=wave)
            else:
                draw.line((x, y1, x, y2), fill=wave_bright, width=1)

    for t in np.arange(0, math.ceil(duration) + 0.1, 5.0):
        x = left + int((t / duration) * usable_w)
        draw.line((x, wave_bottom, x, wave_bottom + 5), fill=muted, width=1)
        draw.text((x - 10, wave_bottom + 8), f"{t:.0f}", fill=muted, font=small)
    draw.text((right - 40, wave_bottom + 8), "sec", fill=muted, font=small)

    draw.text((24, spec_top - 28), f"ch{spec_ch} 频谱图（0-8kHz）：丢数据处出现暗色断层", fill=text, font=font)
    draw_grid(draw, (left, spec_top, right, spec_bottom), 12, 6)
    x = data[:, spec_ch].astype(np.float32)
    if np.max(np.abs(x)) < 1:
        spec_img = Image.new("RGB", (usable_w, spec_bottom - spec_top), (0, 0, 8))
    else:
        freq, _times, spec = signal.spectrogram(
            x,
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

    x1 = left + int((start / duration) * usable_w)
    x2 = left + int((end / duration) * usable_w)
    pad = 7
    draw.rectangle((x1 - pad, wave_top - 4, x2 + pad, wave_bottom + 2), outline=red, width=3)
    draw.rectangle((x1 - pad, spec_top - 2, x2 + pad, spec_bottom + 2), outline=red, width=3)
    draw.text((x1 + 8, wave_top + 7), f"{start:.1f}-{end:.1f}s", fill=red, font=font)
    draw.text((24, height - 34), "说明：本图仅展示一个典型样例；完整异常清单以 CSV 明细为准。", fill=muted, font=small)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, optimize=True)
    return f"ch{spec_ch}"


def load_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def choose_representative(runs: list[dict[str, str]]) -> dict[str, str]:
    def score(run: dict[str, str]) -> tuple[int, int, float, float]:
        exact = int(float(run.get("max_exact_no_data_count") or 0))
        near = int(float(run.get("max_near_no_data_count") or 0))
        duration = float(run.get("duration_sec") or 0)
        # 更偏向 0.5-0.8s 的清晰断层，类似用户截图里的红框宽度。
        return exact, near, -abs(duration - 0.6), duration

    return sorted(runs, key=score, reverse=True)[0]


def comparison_row(
    label: str,
    device_count: str,
    audio: int,
    channel_candidates: int,
    dropout_files: int,
    dropout_runs: int,
    exact_files: int,
    near_files: int,
) -> str:
    normal = audio - dropout_files
    return f"""
<tr>
  <td class="device">{html.escape(label)}</td>
  <td>{html.escape(device_count)}</td>
  <td>{fmt_int(audio)}</td>
  <td><span class="pill normal">{fmt_int(normal)}</span></td>
  <td><span class="pill warn">{fmt_int(dropout_files)}</span></td>
  <td>{pct(normal, audio)}</td>
  <td>{pct(dropout_files, audio)}</td>
  <td><span class="pill danger">{fmt_int(channel_candidates)}</span></td>
  <td>{fmt_int(dropout_runs)}</td>
  <td>{fmt_int(exact_files)}</td>
  <td>{fmt_int(near_files)}</td>
</tr>"""


def device_rows(by_device: dict[str, dict[str, Any]]) -> str:
    rows = []
    for dev in sorted(by_device):
        item = by_device[dev]
        audio = int(item["audio_files"])
        dropout = int(item["dropout_files"])
        normal = audio - dropout
        rows.append(
            f"""
<tr>
  <td class="device">{html.escape(dev)}</td>
  <td>{fmt_int(audio)}</td>
  <td><span class="pill normal">{fmt_int(normal)}</span></td>
  <td><span class="pill warn">{fmt_int(dropout)}</span></td>
  <td>{pct(dropout, audio)}</td>
  <td><span class="pill danger">{fmt_int(item["channel_shape_candidates"])}</span></td>
  <td>{fmt_int(item["dropout_runs"])}</td>
</tr>"""
        )
    return "\n".join(rows)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    summary = json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))
    old = summary["old_summary"]
    new = summary["new_summary"]
    runs = load_csv(NEW_RUNS_CSV)
    representative = choose_representative(runs)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    image_path = OUT_DIR / f"changhong_i2s_dropout_example_{timestamp}.png"
    audio_path = Path(summary["new_root"]) / Path(representative["relative_path"])
    spectrogram_channel = render_audio_snapshot(audio_path, representative, image_path)
    image_b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")

    old_audio = int(old["audio_files"])
    new_audio = int(new["audio_files"])
    old_dropout = int(old["dropout_files"])
    new_dropout = int(new["dropout_files"])
    old_channel = int(old["channel_shape_candidates"])
    new_channel = int(new["channel_shape_candidates"])
    old_rate = pct_float(old_dropout, old_audio)
    new_rate = pct_float(new_dropout, new_audio)
    multiple = (new_rate / old_rate) if old_rate else 0.0
    old_normal = old_audio - old_dropout
    new_normal = new_audio - new_dropout

    old_label = r"旧固件 F:\长虹"
    new_label = r"新压测固件 F:\record\fw0508\长虹4"
    old_row = comparison_row(
        old_label,
        "4",
        old_audio,
        old_channel,
        old_dropout,
        int(old["dropout_runs"]),
        int(old["exact_dropout_files"]),
        int(old["near_dropout_files"]),
    )
    new_row = comparison_row(
        new_label,
        "001-004",
        new_audio,
        new_channel,
        new_dropout,
        int(new["dropout_runs"]),
        int(new["exact_dropout_files"]),
        int(new["near_dropout_files"]),
    )
    new_device_rows = device_rows(new["by_device"])
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rep_interval = f"{float(representative['start_sec']):.1f}-{float(representative['end_sec']):.1f}s"

    css = """
<style>
body { margin:0; padding:0; background:#f1f4ee; color:#1c302b; font-family:"Microsoft YaHei",微软雅黑,"PingFang SC","Noto Sans CJK SC",sans-serif; }
.qmbox .wrap { max-width:1120px; margin:0 auto; padding:28px 18px 44px; }
.qmbox .hero { background:linear-gradient(135deg,#143a34 0%,#1d6b5b 54%,#e5a63d 54%,#f2c36a 100%); border-radius:24px; padding:32px; color:#fff; box-shadow:0 18px 44px rgba(20,58,52,.18); }
.qmbox .hero h1 { margin:0 0 12px; font-size:30px; line-height:1.3; }
.qmbox .hero p { margin:6px 0; font-size:15px; line-height:1.75; max-width:900px; }
.qmbox .chips { margin-top:18px; }
.qmbox .chip { display:inline-block; background:rgba(255,255,255,.16); border:1px solid rgba(255,255,255,.35); color:#fff; border-radius:999px; padding:7px 12px; margin:4px 6px 0 0; font-size:13px; }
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
.qmbox .list { margin:0; padding-left:18px; line-height:1.85; color:#465f58; }
.qmbox .figure { width:100%; border-radius:14px; border:1px solid #c9d8d1; box-shadow:0 10px 24px rgba(28,48,43,.12); display:block; }
.qmbox .caption { color:#536963; font-size:13px; line-height:1.7; margin-top:10px; }
.qmbox .footer { color:#6f817b; text-align:center; font-size:12px; margin-top:18px; }
@media (max-width:860px) { .qmbox .summary { grid-template-columns:1fr; } .qmbox .hero h1 { font-size:24px; } .qmbox .section { overflow-x:auto; } }
</style>
"""

    doc = f"""<!doctype html>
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
      <p>{html.escape(SUBTITLE)}。本版只保留报告正文，不包含从邮件复制带来的发件人、收件人、转发头等邮件头信息。</p>
      <p>对比对象：旧固件数据 <b>F:\\长虹</b>；新压测固件数据 <b>F:\\record\\fw0508\\长虹4\\001-004</b>。两批数据均按长虹 16kHz、8 通道、16bit 口径分析。</p>
      <div class="chips">
        <span class="chip">生成时间：{generated_at}</span>
        <span class="chip">旧固件录音：{fmt_int(old_audio)}</span>
        <span class="chip">新固件录音：{fmt_int(new_audio)}</span>
        <span class="chip">异常图：1 张</span>
      </div>
    </div>

    <div class="summary">
      <div class="kpi"><div class="label">旧固件中间丢数据</div><div class="value">{fmt_int(old_dropout)}</div></div>
      <div class="kpi danger"><div class="label">新固件中间丢数据</div><div class="value">{fmt_int(new_dropout)}</div></div>
      <div class="kpi warn"><div class="label">新固件丢数据占比</div><div class="value">{pct(new_dropout, new_audio)}</div></div>
      <div class="kpi warn"><div class="label">新/旧比例</div><div class="value">{multiple:.1f}x</div></div>
    </div>

    <div class="section">
      <h2>重点结论</h2>
      <div class="callout important">
        <b>本次对比显示：</b>更新压测固件后，新数据中间丢数据候选为 <b>{fmt_int(new_dropout)}</b> 个文件 / <b>{fmt_int(new["dropout_runs"])}</b> 段，占比 <b>{pct(new_dropout, new_audio)}</b>；旧数据为 <b>{fmt_int(old_dropout)}</b> 个文件 / <b>{fmt_int(old["dropout_runs"])}</b> 段，占比 <b>{pct(old_dropout, old_audio)}</b>。按当前检测口径，新固件丢数据比例约为旧固件的 <b>{multiple:.1f} 倍</b>。
      </div>
    </div>

    <div class="section">
      <h2>测试与判定口径</h2>
      <div class="callout plan">
        通道形态/疑似错乱：按长虹固定形态检查 ch0 低电平、ch1 高电平、ch2-ch3 一致、ch4-ch7 一致；该项为脚本候选，需人工复核后才能定性为真实通道错乱。中间丢数据：按 100ms 短时窗扫描 ch2-ch7，若同一窗口出现多通道完全无数据或 ch2-ch7 全部近无数据，并且异常段前后仍有有效音频，则判为中间局部丢数据候选。
      </div>
    </div>

    <div class="section">
      <h2>新旧固件对比</h2>
      <table>
        <thead><tr><th>数据批次</th><th>设备数/目录</th><th>录音总数</th><th>未检出中间丢数据</th><th>中间丢数据文件</th><th>正常率</th><th>丢数据率</th><th>通道形态/错乱候选</th><th>丢数据段数</th><th>完全无数据型</th><th>近无数据型</th></tr></thead>
        <tbody>
          {old_row}
          {new_row}
        </tbody>
      </table>
    </div>

    <div class="section">
      <h2>新固件分设备统计</h2>
      <table>
        <thead><tr><th>设备目录</th><th>录音总数</th><th>未检出中间丢数据</th><th>中间丢数据文件</th><th>丢数据率</th><th>通道形态/错乱候选</th><th>丢数据段数</th></tr></thead>
        <tbody>{new_device_rows}</tbody>
      </table>
    </div>

    <div class="section">
      <h2>中间丢数据图示</h2>
      <img class="figure" alt="I2S 8通道波形与频谱示意图" src="data:image/png;base64,{image_b64}">
      <div class="caption">
        图示样例文件：<span class="mono">{html.escape(representative["relative_path"])}</span>；检测区间：<b>{rep_interval}</b>；频谱通道：<b>{spectrogram_channel}</b>。红框为算法识别的中间局部丢数据位置。为了避免报告过长，本版只放 1 张典型示意图；完整文件清单见 CSV 明细。
      </div>
    </div>

    <div class="section">
      <h2>I2S 通道形态候选归档</h2>
      <ul class="list">
        <li>新固件通道形态/疑似错乱候选：<b>{fmt_int(new_channel)}</b> 个，已复制到 <span class="mono">F:\\record\\fw0508\\长虹4\\0509yc\\i2s</span>。</li>
        <li>分设备：001=24，002=21，003=5，004=9；文件名前缀已加设备目录和录音会话，便于回溯。</li>
      </ul>
    </div>

    <div class="section">
      <h2>明细文件</h2>
      <ul class="list">
        <li>汇总 JSON：<span class="mono">{html.escape(summary["summary_json"])}</span></li>
        <li>新固件丢数据明细：<span class="mono">{html.escape(summary["new_dropout_runs_csv"])}</span></li>
        <li>旧固件丢数据明细：<span class="mono">{html.escape(summary["old_dropout_runs_csv"])}</span></li>
        <li>本报告图片文件：<span class="mono">{html.escape(str(image_path))}</span></li>
      </ul>
    </div>

    <div class="section">
      <h2>说明</h2>
      <ul class="list">
        <li><span class="pill warn">中间丢数据</span> 表示录音中段 ch2-ch7 出现局部多通道零数据/近零数据，不包含开头结尾自然静音。</li>
        <li><span class="pill danger">通道形态/错乱候选</span> 是脚本按通道能量和一致性给出的候选项，不等同于人工确认的真实 I2S 通道错乱。</li>
        <li>统计范围已排除异常归档目录，仅对原始录音目录进行汇总。</li>
      </ul>
    </div>

    <div class="footer">数据来源：record/changhong_firmware_compare_20260511_112011_summary.json；报告输出目录：htmlreport/temp</div>
  </div>
</div>
</body>
</html>
"""

    html_path = OUT_DIR / f"changhong_i2s_firmware_compare_mail_{timestamp}.html"
    latest_path = OUT_DIR / "changhong_i2s_firmware_compare_mail_latest.html"
    html_path.write_text(doc, encoding="utf-8")
    latest_path.write_text(doc, encoding="utf-8")

    result = {
        "html": str(html_path),
        "latest_html": str(latest_path),
        "image": str(image_path),
        "representative_audio": str(audio_path),
        "representative_interval": rep_interval,
        "spectrogram_channel": spectrogram_channel,
        "old_dropout_files": old_dropout,
        "new_dropout_files": new_dropout,
        "old_normal": old_normal,
        "new_normal": new_normal,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
