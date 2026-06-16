#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
修正版：正确解析WAV头的PCM文件分析
"""
import os
import sys
import struct
import math

if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

FILE_PATH = r"F:\record\fw0508\长虹4\0509yc\002_20260507141351.pcm"
SAMPLE_RATE = 16000
NUM_CHANNELS = 8
FRAME_SIZE = 16

def read_wav_pcm(filepath):
    """Read WAV file, return audio data after header"""
    with open(filepath, 'rb') as f:
        riff = f.read(4)
        if riff != b'RIFF':
            # Raw PCM
            f.seek(0)
            return f.read()

        f.read(4)  # file size - 8
        wave = f.read(4)
        if wave != b'WAVE':
            f.seek(0)
            return f.read()

        # Parse chunks
        data_offset = 0
        data_size = 0
        while True:
            chunk_id = f.read(4)
            if len(chunk_id) < 4:
                break
            chunk_size = struct.unpack('<I', f.read(4))[0]
            if chunk_id == b'data':
                data_offset = f.tell()
                data_size = chunk_size
                break
            else:
                f.seek(chunk_size, 1)

        if data_size == 0:
            f.seek(data_offset)
            return f.read()

        f.seek(data_offset)
        return f.read(data_size)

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

def find_zero_regions(ch_data, min_consecutive=8000):
    """Find exactly-zero regions"""
    regions = []
    in_zero = False
    zero_start = 0
    for i, sample in enumerate(ch_data):
        is_zero = sample == 0
        if is_zero and not in_zero:
            in_zero = True
            zero_start = i
        elif not is_zero and in_zero:
            in_zero = False
            duration = i - zero_start
            if duration >= min_consecutive:
                regions.append({
                    'start': zero_start,
                    'end': i,
                    'duration_s': round(duration / SAMPLE_RATE, 3)
                })
    if in_zero:
        duration = len(ch_data) - zero_start
        if duration >= min_consecutive:
            regions.append({
                'start': zero_start,
                'end': len(ch_data),
                'duration_s': round(duration / SAMPLE_RATE, 3)
            })
    return regions

def main():
    print("=" * 80)
    print(f"WAV/PCM文件深度分析: {os.path.basename(FILE_PATH)}")
    print("=" * 80)

    file_size = os.path.getsize(FILE_PATH)

    # Check WAV header
    with open(FILE_PATH, 'rb') as f:
        head4 = f.read(4)

    is_wav = (head4 == b'RIFF')
    print(f"\n文件格式: {'WAV (带RIFF头)' if is_wav else 'Raw PCM'}")

    # Read audio data correctly
    data = read_wav_pcm(FILE_PATH)
    audio_size = len(data)
    total_frames = audio_size // FRAME_SIZE
    total_duration = total_frames / SAMPLE_RATE

    print(f"\n--- 音频数据基本信息 ---")
    print(f"  文件总大小: {file_size} bytes")
    print(f"  音频数据大小: {audio_size} bytes")
    print(f"  头大小: {file_size - audio_size} bytes")
    print(f"  音频帧数: {total_frames} (必须整除: {'[OK]' if audio_size % FRAME_SIZE == 0 else '[ERROR]!'})")
    print(f"  总时长: {total_duration:.3f} 秒")

    if audio_size % FRAME_SIZE != 0:
        print(f"  [ERROR] 音频数据非16字节对齐! 余数: {audio_size % FRAME_SIZE}")
        return

    # Extract channels from correct data
    channels = extract_channels(data)

    # Per-channel analysis
    print(f"\n--- 逐通道完整分析 ---")
    print(f"  {'通道':<8} {'RMS':>10} {'峰值':>10} {'均值':>10} {'零值%':>10} {'零值区域':>35}")
    print(f"  {'-'*90}")

    for ch_idx, ch_data in enumerate(channels):
        rms = compute_rms(ch_data)
        peak = max(abs(s) for s in ch_data) if ch_data else 0
        mean_val = sum(ch_data) / len(ch_data) if ch_data else 0
        zero_count = sum(1 for s in ch_data if s == 0)
        zero_pct = zero_count / len(ch_data) * 100 if ch_data else 0

        # Find continuous zero regions
        zeros = find_zero_regions(ch_data, min_consecutive=4000)  # 0.25s min
        zero_str = ""
        if zeros:
            parts = []
            for z in zeros[:4]:
                pos = "头" if z['start'] == 0 else ("尾" if z['end'] == len(ch_data) else f"中@{z['start']}")
                parts.append(f"{pos}:{z['duration_s']}s")
            zero_str = ", ".join(parts)
            if len(zeros) > 4:
                zero_str += f" (+{len(zeros)-4}处)"
        else:
            zero_str = "无零值段"

        print(f"  ch{ch_idx:<7} {rms:>10.2f} {peak:>10} {mean_val:>10.2f} {zero_pct:>9.2f}% {zero_str:>35}")

    # Channel consistency check per skill's expected pattern for 长虹
    print(f"\n--- 长虹预期通道形态校验 ---")
    print(f"  预期: ch0低电平, ch1高电平, ch2-ch3近似一致, ch4-ch7近似一致")

    # Check ch0 vs ch1
    ch0_rms = compute_rms(channels[0])
    ch1_rms = compute_rms(channels[1])
    ch0_ch1_same = abs(ch0_rms - ch1_rms) / max(ch0_rms, ch1_rms) < 0.05 if max(ch0_rms, ch1_rms) > 0 else False
    print(f"  ch0={ch0_rms:.1f} vs ch1={ch1_rms:.1f}: {'[WARN] 能量接近(疑似重复)' if ch0_ch1_same else '[OK] ch0<ch1 符合预期'}")

    # Check ch2 vs ch3
    ch2_rms = compute_rms(channels[2])
    ch3_rms = compute_rms(channels[3])
    ch2_ch3_same = abs(ch2_rms - ch3_rms) / max(ch2_rms, ch3_rms) < 0.05 if max(ch2_rms, ch3_rms) > 0 else False
    print(f"  ch2={ch2_rms:.1f} vs ch3={ch3_rms:.1f}: {'[OK] 近似一致' if ch2_ch3_same else '[WARN] 不一致!'}")

    # Check ch4-ch7 group 一致性
    ch4_rms = compute_rms(channels[4])
    ch5_rms = compute_rms(channels[5])
    ch6_rms = compute_rms(channels[6])
    ch7_rms = compute_rms(channels[7])

    group2_rms = [ch4_rms, ch5_rms, ch6_rms, ch7_rms]
    group2_range = max(group2_rms) - min(group2_rms)
    group2_avg = sum(group2_rms) / 4
    group2_consistent = group2_range / group2_avg < 0.3 if group2_avg > 0 else False

    print(f"  ch4-ch7: {[round(r,1) for r in group2_rms]}")
    print(f"  组内一致性: {'[OK] 近似一致' if group2_consistent else '[WARN] 组内差异大!'}")

    # Check if ch2-ch5 are all the same (abnormal)
    ch2_5_all_same = all(abs(compute_rms(channels[i]) - ch2_rms) / ch2_rms < 0.02 for i in range(2, 6))
    if ch2_5_all_same:
        print(f"  [ERROR] ch2-ch5 四个通道数据完全相同! (预期 ch2-ch3 一组, ch4-ch7 一组)")

    # Segment analysis
    print(f"\n--- 分段RMS (每5秒) ---")
    segment_size = SAMPLE_RATE * 5
    num_segments = len(channels[0]) // segment_size
    for seg_idx in range(num_segments):
        start_s = seg_idx * 5
        seg_start = seg_idx * segment_size
        seg_end = seg_start + segment_size
        rms_vals = [round(compute_rms(channels[c][seg_start:seg_end]), 1) for c in range(8)]
        low_chs = [i for i, r in enumerate(rms_vals) if r < 100]
        flag = f" [LOW: ch{low_chs}]" if low_chs else ""
        print(f"  [{start_s:>4}s-{start_s+5:>4}s] {rms_vals}{flag}")

    # Check if each channel has signal throughout or only in middle
    print(f"\n--- 通道信号持续性 ---")
    for ch_idx in range(NUM_CHANNELS):
        ch_data = channels[ch_idx]
        # Find first and last non-zero sample
        first_active = next((i for i, s in enumerate(ch_data) if abs(s) > 50), 0)
        last_active = len(ch_data) - 1 - next((i for i, s in enumerate(reversed(ch_data)) if abs(s) > 50), 0)
        active_duration = (last_active - first_active) / SAMPLE_RATE
        head_gap = first_active / SAMPLE_RATE
        tail_gap = (len(ch_data) - last_active) / SAMPLE_RATE
        print(f"  ch{ch_idx}: 活跃区间 [{head_gap:.2f}s - {total_duration-tail_gap:.2f}s], "
              f"活跃{active_duration:.1f}s, 头静音{head_gap:.2f}s, 尾静音{tail_gap:.2f}s")

    print("\n" + "=" * 80)

if __name__ == '__main__':
    main()
