#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
深度分析单个PCM文件: 002_20260507141351.pcm
"""
import os
import sys
import struct
import math

if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

FILE_PATH = r"F:\record\fw0508\长虹4\0509yc\002_20260507141351.pcm"
SAMPLE_RATE = 16000
BIT_DEPTH = 16
NUM_CHANNELS = 8
BYTES_PER_SAMPLE = BIT_DEPTH // 8
FRAME_SIZE = NUM_CHANNELS * BYTES_PER_SAMPLE  # 16 bytes

def read_pcm_file(filepath):
    with open(filepath, 'rb') as f:
        return f.read()

def extract_channels(data, sample_offset=0, num_samples=None):
    total_samples = len(data) // FRAME_SIZE
    if num_samples is None:
        num_samples = total_samples - sample_offset

    start_byte = sample_offset * FRAME_SIZE
    end_byte = min(start_byte + num_samples * FRAME_SIZE, len(data))
    chunk = data[start_byte:end_byte]

    fmt = f"<{len(chunk)//2}h"
    all_samples = struct.unpack(fmt, chunk)

    channels = [[] for _ in range(NUM_CHANNELS)]
    for i, s in enumerate(all_samples):
        channels[i % NUM_CHANNELS].append(s)

    return channels

def compute_rms(data):
    if not data:
        return 0
    return math.sqrt(sum(s*s for s in data) / len(data))

def find_silence_regions(ch_data, threshold=50, min_consecutive=8000):
    """Find regions of silence (amplitude < threshold) lasting >= min_consecutive samples"""
    regions = []
    in_silence = False
    silence_start = 0
    for i, sample in enumerate(ch_data):
        is_silent = abs(sample) <= threshold
        if is_silent and not in_silence:
            in_silence = True
            silence_start = i
        elif not is_silent and in_silence:
            in_silence = False
            duration = i - silence_start
            if duration >= min_consecutive:
                regions.append({
                    'start_sample': silence_start,
                    'end_sample': i,
                    'duration_samples': duration,
                    'duration_seconds': round(duration / SAMPLE_RATE, 3)
                })
    if in_silence:
        duration = len(ch_data) - silence_start
        if duration >= min_consecutive:
            regions.append({
                'start_sample': silence_start,
                'end_sample': len(ch_data),
                'duration_samples': duration,
                'duration_seconds': round(duration / SAMPLE_RATE, 3)
            })
    return regions

def check_signal_dropout(ch_data, window_size=1600):
    """Check for sudden signal drops (RMS drop > 80% within one window)"""
    dropouts = []
    if len(ch_data) < window_size * 2:
        return dropouts

    for i in range(0, len(ch_data) - window_size * 2, window_size // 2):
        rms1 = compute_rms(ch_data[i:i+window_size])
        rms2 = compute_rms(ch_data[i+window_size:i+2*window_size])
        if rms1 > 100 and rms2 < rms1 * 0.2:  # Signal dropped by >80%
            dropouts.append({
                'sample': i + window_size,
                'time_seconds': round((i + window_size) / SAMPLE_RATE, 3),
                'rms_before': round(rms1, 1),
                'rms_after': round(rms2, 1)
            })
        elif rms2 > 100 and rms1 < rms2 * 0.2:  # Signal appeared from silence
            dropouts.append({
                'sample': i + window_size,
                'time_seconds': round((i + window_size) / SAMPLE_RATE, 3),
                'rms_before': round(rms1, 1),
                'rms_after': round(rms2, 1),
                'type': 'signal_appeared'
            })
    return dropouts

def main():
    print("=" * 80)
    print(f"PCM文件深度分析: {os.path.basename(FILE_PATH)}")
    print(f"参数: {SAMPLE_RATE}Hz, {BIT_DEPTH}bit, {NUM_CHANNELS}通道, PCM Interleaved")
    print("=" * 80)

    # 1. Basic file info
    file_size = os.path.getsize(FILE_PATH)
    total_frames = file_size // FRAME_SIZE
    total_duration = total_frames / SAMPLE_RATE

    print(f"\n--- 文件基本信息 ---")
    print(f"  文件大小: {file_size} bytes ({file_size/1024/1024:.2f} MB)")
    print(f"  总帧数: {total_frames}")
    print(f"  总时长: {total_duration:.3f} 秒")
    print(f"  期望每帧: {FRAME_SIZE} bytes (8ch x 2bytes)")
    print(f"  文件大小有效性: {'[OK] 16字节对齐' if file_size % FRAME_SIZE == 0 else '[ERROR] 非16字节对齐!'}")

    # 2. Read and extract channels
    data = read_pcm_file(FILE_PATH)

    print(f"\n--- 逐通道信号分析 ---")
    print(f"  {'通道':<8} {'RMS':>10} {'峰值':>10} {'最小值':>10} {'活跃样本%':>12} {'静音区域':>30}")
    print(f"  {'-'*80}")

    channels = extract_channels(data)

    for ch_idx, ch_data in enumerate(channels):
        rms = compute_rms(ch_data)
        peak = max(abs(s) for s in ch_data) if ch_data else 0
        min_val = min(ch_data) if ch_data else 0
        active = sum(1 for s in ch_data if abs(s) > 100)
        active_pct = active / len(ch_data) * 100 if ch_data else 0

        # Find silence regions
        silent = find_silence_regions(ch_data, threshold=80, min_consecutive=8000)
        silent_str = ""
        if silent:
            parts = []
            for s in silent[:3]:  # show first 3
                parts.append(f"{s['duration_seconds']}s@{s['start_sample']}")
            silent_str = ", ".join(parts)
            if len(silent) > 3:
                silent_str += f" ...(+{len(silent)-3})"
        else:
            silent_str = "无"

        print(f"  ch{ch_idx:<7} {rms:>10.2f} {peak:>10} {min_val:>10} {active_pct:>10.1f}% {silent_str:>30}")

    # 3. Signal dropout detection per channel
    print(f"\n--- 通道内信号骤变检测 (RMS窗口=0.1s) ---")
    any_dropouts = False
    for ch_idx, ch_data in enumerate(channels):
        dropouts = check_signal_dropout(ch_data)
        if dropouts:
            any_dropouts = True
            print(f"  ch{ch_idx}: 发现 {len(dropouts)} 个信号骤变点")
            for d in dropouts[:5]:
                t = d.get('type', 'dropout')
                print(f"    @{d['time_seconds']}s: RMS {d['rms_before']} -> {d['rms_after']} ({t})")
            if len(dropouts) > 5:
                print(f"    ... 还有 {len(dropouts)-5} 个")
    if not any_dropouts:
        print(f"  未发现信号骤变")

    # 4. Channel-by-channel signal segment RMS analysis
    print(f"\n--- 文件分段RMS分析 (每5秒一段) ---")
    segment_size = SAMPLE_RATE * 5  # 5 second segments

    num_segments = len(channels[0]) // segment_size
    print(f"  共 {num_segments} 段 x 5秒")

    for seg_idx in range(min(num_segments, 12)):  # Show first 12 segments (60s worth)
        start_s = seg_idx * 5
        end_s = start_s + 5
        seg_start = seg_idx * segment_size
        seg_end = min(seg_start + segment_size, len(channels[0]))

        rms_values = []
        for ch_idx in range(NUM_CHANNELS):
            seg_data = channels[ch_idx][seg_start:seg_end]
            rms = compute_rms(seg_data)
            rms_values.append(rms)

        # Check if any channel has zero/near-zero RMS
        zero_ch = [i for i, r in enumerate(rms_values) if r < 50]
        flag = ""
        if zero_ch:
            flag = f"  [LOW] 通道 {zero_ch} 极低能量"

        print(f"  [{start_s:>4}s-{end_s:>4}s] RMS: {[round(r,1) for r in rms_values]}{flag}")

    # Also show last segment
    if num_segments > 12:
        seg_idx = num_segments - 1
        start_s = seg_idx * 5
        seg_start = seg_idx * segment_size
        seg_end = len(channels[0])
        rms_values = []
        for ch_idx in range(NUM_CHANNELS):
            seg_data = channels[ch_idx][seg_start:seg_end]
            rms = compute_rms(seg_data)
            rms_values.append(rms)
        print(f"  ...")
        print(f"  [{start_s:>4}s-{total_duration:.0f}s] RMS: {[round(r,1) for r in rms_values]}")

    # 5. Check byte-order / endianness
    print(f"\n--- 字节序/数据格式检查 ---")
    # Read first few raw bytes
    raw = struct.unpack('<8h', data[:16])
    raw_be = struct.unpack('>8h', data[:16])
    print(f"  前16字节 (LE, 8ch): {raw}")
    print(f"  前16字节 (BE, 8ch): {raw_be}")
    print(f"  LE首帧8通道值范围: {min(raw)} ~ {max(raw)}")
    print(f"  BE首帧8通道值范围: {min(raw_be)} ~ {max(raw_be)}")

    # 6. Check for possible bit-depth issues
    print(f"\n--- 位深/量化检查 ---")
    # Sample first 10000 frames from ch0
    ch0_samples = channels[0][:10000]
    # Count unique values
    unique_vals = len(set(ch0_samples))
    print(f"  ch0 前10000样本唯一值: {unique_vals}/10000")
    # Check value range
    print(f"  ch0 值范围: {min(ch0_samples)} ~ {max(ch0_samples)}")
    # Check if it looks like 8bit in 16bit container
    eightbit_mask = sum(1 for s in ch0_samples if (s & 0xFF) == 0 or (s & 0xFF00) == 0)
    print(f"  ch0 低位/高位为零的样本: {eightbit_mask}/10000")

    print("\n" + "=" * 80)
    print("分析完成")
    print("=" * 80)

if __name__ == '__main__':
    main()
