#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
分析长虹4录音数据：检测通道错乱和通道中间数据丢失
录音格式：16kHz采样率, 16bit, 8通道, PCM interleaved
"""

import os
import sys
import struct

# Fix encoding for Windows
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
import glob
from collections import defaultdict

BASE_DIR = r"F:\record\fw0508\长虹4"
SAMPLE_RATE = 16000
BIT_DEPTH = 16
NUM_CHANNELS = 8
BYTES_PER_SAMPLE = BIT_DEPTH // 8
FRAME_SIZE = NUM_CHANNELS * BYTES_PER_SAMPLE  # 16 bytes per frame

def read_pcm_file(filepath):
    """Read PCM file and return raw bytes"""
    with open(filepath, 'rb') as f:
        return f.read()

def extract_channels(data, sample_offset=0, num_samples=None):
    """Extract interleaved 8-channel PCM data into separate channel arrays.
    Returns list of 8 lists, each containing 16-bit samples."""
    total_samples = len(data) // FRAME_SIZE
    if num_samples is None:
        num_samples = total_samples - sample_offset

    # Read all samples at once using struct
    start_byte = sample_offset * FRAME_SIZE
    end_byte = min(start_byte + num_samples * FRAME_SIZE, len(data))
    chunk = data[start_byte:end_byte]

    # Unpack all samples
    fmt = f"<{len(chunk)//2}h"
    all_samples = struct.unpack(fmt, chunk)

    # Deinterleave
    channels = [[] for _ in range(NUM_CHANNELS)]
    for i, s in enumerate(all_samples):
        channels[i % NUM_CHANNELS].append(s)

    return channels

def analyze_file_continuity(pcm_files):
    """Check if pcm files are continuous (no time gaps between files)"""
    if len(pcm_files) < 2:
        return []

    # Parse timestamps from filenames
    def parse_time(filename):
        basename = os.path.basename(filename).replace('.pcm', '')
        # Format: YYYYMMDDHHmmss
        from datetime import datetime
        return datetime.strptime(basename, '%Y%m%d%H%M%S')

    files_sorted = sorted(pcm_files, key=lambda f: os.path.basename(f))

    # Calculate expected duration per file based on average size
    total_size = 0
    for f in files_sorted:
        total_size += os.path.getsize(f)

    avg_samples_per_file = total_size / len(files_sorted) / FRAME_SIZE
    avg_duration_ms = (avg_samples_per_file / SAMPLE_RATE) * 1000

    gaps = []
    for i in range(len(files_sorted) - 1):
        t1 = parse_time(files_sorted[i])
        t2 = parse_time(files_sorted[i+1])
        expected_duration = os.path.getsize(files_sorted[i]) / FRAME_SIZE / SAMPLE_RATE
        gap = (t2 - t1).total_seconds() - expected_duration

        if abs(gap) > 0.5:  # More than 0.5 second gap
            gaps.append({
                'file1': os.path.basename(files_sorted[i]),
                'file2': os.path.basename(files_sorted[i+1]),
                'gap_seconds': round(gap, 3),
                'time1': str(t1),
                'time2': str(t2),
                'expected_duration': round(expected_duration, 3)
            })

    return gaps

def analyze_channel_silence(data, threshold=10, min_consecutive=16000):
    """Check each channel for long stretches of silence/data loss.
    threshold: amplitude below this is considered silence
    min_consecutive: minimum consecutive silent samples to flag (default 1 second = 16000 samples)
    Returns list of silence regions per channel."""

    channels = extract_channels(data)
    silent_regions = []

    for ch_idx, ch_data in enumerate(channels):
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
                    silent_regions.append({
                        'channel': ch_idx,
                        'start_sample': silence_start,
                        'end_sample': i,
                        'duration_samples': duration,
                        'duration_seconds': round(duration / SAMPLE_RATE, 3)
                    })
        # Check if file ends in silence
        if in_silence:
            duration = len(ch_data) - silence_start
            if duration >= min_consecutive:
                silent_regions.append({
                    'channel': ch_idx,
                    'start_sample': silence_start,
                    'end_sample': len(ch_data),
                    'duration_samples': duration,
                    'duration_seconds': round(duration / SAMPLE_RATE, 3)
                })

    return silent_regions

def analyze_channel_energy_comparison(data):
    """Compare energy levels across channels to detect channel disorder.
    If channels are swapped, we'll see unexpected energy patterns."""
    channels = extract_channels(data, num_samples=16000)  # Check first 1 second

    energy = []
    for ch_idx, ch_data in enumerate(channels):
        rms = (sum(s*s for s in ch_data) / len(ch_data)) ** 0.5
        energy.append({'channel': ch_idx, 'rms': round(rms, 2)})

    return energy

def check_channel_correlation(data, num_check_samples=32000):
    """Check cross-channel correlation to detect if channels are in wrong order.
    Two adjacent channels should have some correlation for multi-mic setups."""
    channels = extract_channels(data, num_samples=num_check_samples)

    correlations = []
    for i in range(NUM_CHANNELS):
        for j in range(i+1, NUM_CHANNELS):
            # Simple correlation coefficient
            n = len(channels[i])
            if n == 0:
                continue
            sum_xy = sum(channels[i][k] * channels[j][k] for k in range(n))
            sum_x = sum(channels[i])
            sum_y = sum(channels[j])
            sum_x2 = sum(channels[i][k]**2 for k in range(n))
            sum_y2 = sum(channels[j][k]**2 for k in range(n))

            numerator = n * sum_xy - sum_x * sum_y
            denominator = ((n * sum_x2 - sum_x**2) * (n * sum_y2 - sum_y**2)) ** 0.5

            if denominator == 0:
                corr = 0
            else:
                corr = numerator / denominator

            if abs(corr) > 0.3:  # Only report significant correlations
                correlations.append({
                    'ch_pair': f'{i}-{j}',
                    'correlation': round(corr, 4)
                })

    return sorted(correlations, key=lambda x: abs(x['correlation']), reverse=True)

def compare_channels_across_dirs(data_001, data_002, data_003, data_004):
    """Compare the same time period across 4 channel directories to detect disorder"""
    results = {}

    # Check if all have the same number of samples
    samples_001 = len(data_001) // FRAME_SIZE
    samples_002 = len(data_002) // FRAME_SIZE
    samples_003 = len(data_003) // FRAME_SIZE
    samples_004 = len(data_004) // FRAME_SIZE

    results['sample_counts'] = {
        '001': samples_001,
        '002': samples_002,
        '003': samples_003,
        '004': samples_004,
        'all_equal': samples_001 == samples_002 == samples_003 == samples_004
    }

    # Extract channels from each
    channels_all = {}
    for label, data in [('001', data_001), ('002', data_002), ('003', data_003), ('004', data_004)]:
        channels_all[label] = extract_channels(data, num_samples=min(16000, len(data)//FRAME_SIZE))

    # Compare channel energies between same-ch indexed channels
    energy_comparisons = []
    for ch_idx in range(NUM_CHANNELS):
        energies = {}
        for label in ['001', '002', '003', '004']:
            ch_data = channels_all[label][ch_idx]
            rms = (sum(s*s for s in ch_data) / len(ch_data)) ** 0.5 if ch_data else 0
            energies[label] = round(rms, 2)
        energy_comparisons.append({'channel': ch_idx, 'energies': energies})

    results['energy_per_channel'] = energy_comparisons

    return results

def main():
    print("=" * 80)
    print("长虹4录音数据分析: 通道错乱和数据丢失检测")
    print(f"参数: {SAMPLE_RATE}Hz, {BIT_DEPTH}bit, {NUM_CHANNELS}通道, PCM Interleaved")
    print("=" * 80)

    channels_dirs = ['001', '002', '003', '004']

    # Step 1: Check timestamp directory alignment
    print("\n[Step 1] 时间戳目录对齐检查")
    print("-" * 60)

    all_ts_dirs = {}
    for ch in channels_dirs:
        ch_path = os.path.join(BASE_DIR, ch)
        all_ts_dirs[ch] = sorted(os.listdir(ch_path))

    # Show aligned directories
    common_dirs = set(all_ts_dirs['001']) & set(all_ts_dirs['002']) & set(all_ts_dirs['003']) & set(all_ts_dirs['004'])
    print(f"  完全对齐的时间戳目录数: {len(common_dirs)}/{len(all_ts_dirs['001'])}")

    for i, ts in enumerate(sorted(common_dirs)):
        print(f"  [{i+1}] {ts} [OK] 四通道对齐")

    # Check for unaligned ones
    for ch in channels_dirs:
        unaligned = set(all_ts_dirs[ch]) - common_dirs
        if unaligned:
            print(f"\n  [WARN] {ch} 有未对齐目录: {sorted(unaligned)}")

    # Also show per-channel directory counts
    print(f"\n  各通道时间戳目录数: {', '.join(f'{ch}: {len(all_ts_dirs[ch])}' for ch in channels_dirs)}")

    # Step 2: Per-timestamp-dir PCM file continuity analysis
    print("\n[Step 2] PCM文件时间连续性分析 (检测丢段)")
    print("-" * 60)

    total_gaps = 0
    for ts_dir in sorted(common_dirs):
        for ch in channels_dirs:
            pcm_dir = os.path.join(BASE_DIR, ch, ts_dir)
            pcm_files = sorted(glob.glob(os.path.join(pcm_dir, '*.pcm')))

            if len(pcm_files) >= 2:
                gaps = analyze_file_continuity(pcm_files)
                if gaps:
                    print(f"\n  [WARN] [{ts_dir}/{ch}] 发现 {len(gaps)} 个疑似断点:")
                    for g in gaps:
                        print(f"    {g['file1']} -> {g['file2']}: 间隔 {g['gap_seconds']}s (预期 {g['expected_duration']}s)")
                        total_gaps += 1

    if total_gaps == 0:
        print("  [OK] 未发现明显断点")

    # Step 3: Sample-based analysis - check signal in each channel
    print("\n[Step 3] 通道信号完整性分析 (检测通道内静音/数据丢失)")
    print("-" * 60)

    # Take one aligned timestamp directory and analyze thoroughly
    ts_sample = sorted(common_dirs)[0] if common_dirs else sorted(all_ts_dirs['001'])[0]
    print(f"  深度分析时间戳: {ts_sample}")

    for ch in channels_dirs:
        pcm_dir = os.path.join(BASE_DIR, ch, ts_sample)
        pcm_files = sorted(glob.glob(os.path.join(pcm_dir, '*.pcm')))

        if not pcm_files:
            continue

        # Analyze first file
        first_file = pcm_files[0]
        data = read_pcm_file(first_file)
        silent = analyze_channel_silence(data)

        if silent:
            print(f"  [WARN] [{ch}/{os.path.basename(first_file)}] 发现通道静音区域:")
            for s in silent:
                print(f"    通道{s['channel']}: 静音 {s['duration_seconds']}s @sample {s['start_sample']}-{s['end_sample']}")
        else:
            print(f"  [OK] [{ch}/{os.path.basename(first_file)}] 8通道均无异常静音")

    # Step 4: Energy and correlation analysis for channel disorder detection
    print("\n[Step 4] 通道能量分布和相关性分析 (检测通道错乱)")
    print("-" * 60)

    # Read all four channels' data for same time period
    channel_data = {}
    for ch in channels_dirs:
        pcm_dir = os.path.join(BASE_DIR, ch, ts_sample)
        pcm_files = sorted(glob.glob(os.path.join(pcm_dir, '*.pcm')))
        if pcm_files:
            channel_data[ch] = read_pcm_file(pcm_files[0])

    if len(channel_data) == 4:
        print(f"\n  同时段4路录音能量对比 (前1秒RMS):")

        # Check energies across all 8 PCM channels for each of the 4 directory channels
        print(f"\n  {'通道':>6} {'001-dir':>10} {'002-dir':>10} {'003-dir':>10} {'004-dir':>10} {'是否一致':>10}")
        print(f"  {'-'*50}")

        for ch_idx in range(NUM_CHANNELS):
            energies = []
            for dir_label in ['001', '002', '003', '004']:
                ch_data = extract_channels(channel_data[dir_label], num_samples=16000)[ch_idx]
                rms = (sum(s*s for s in ch_data) / len(ch_data)) ** 0.5
                energies.append(round(rms, 2))

            # Check if all 4 directories have similar energy for this channel
            energy_range = max(energies) - min(energies)
            consistent = "[OK]" if energy_range < 100 else "[WARN] 差异大"
            print(f"  PCM-ch{ch_idx:>2}: {energies[0]:>10.2f} {energies[1]:>10.2f} {energies[2]:>10.2f} {energies[3]:>10.2f} {consistent:>10}")

        # Per-directory channel energy pattern
        print(f"\n  各通道目录内8个PCM通道的能量分布模式:")
        for dir_label in ['001', '002', '003', '004']:
            energies = []
            for ch_idx in range(NUM_CHANNELS):
                ch_data = extract_channels(channel_data[dir_label], num_samples=16000)[ch_idx]
                rms = (sum(s*s for s in ch_data) / len(ch_data)) ** 0.5
                energies.append(round(rms, 2))
            print(f"  {dir_label}: {energies}")

    # Step 5: Check channel correlation within a single file
    print(f"\n  单个PCM文件内8通道互相关性 (通道{channels_dirs[0]}/{ts_sample}/首个文件):")
    data = read_pcm_file(glob.glob(os.path.join(BASE_DIR, channels_dirs[0], ts_sample, '*.pcm'))[0])
    correlations = check_channel_correlation(data)
    for c in correlations[:10]:
        print(f"    通道{c['ch_pair']}: r={c['correlation']}")

    if not correlations:
        print("    无显著相关性 (可能所有通道独立录音)")

    # Step 6: Total file count and size summary
    print("\n[Step 5] 数据量统计")
    print("-" * 60)

    for ch in channels_dirs:
        total_files = 0
        total_size = 0
        ch_path = os.path.join(BASE_DIR, ch)
        for ts_dir in os.listdir(ch_path):
            ts_path = os.path.join(ch_path, ts_dir)
            if os.path.isdir(ts_path):
                for f in os.listdir(ts_path):
                    if f.endswith('.pcm'):
                        total_files += 1
                        total_size += os.path.getsize(os.path.join(ts_path, f))

        total_duration = total_size / (SAMPLE_RATE * BIT_DEPTH // 8 * NUM_CHANNELS)
        print(f"  {ch}: {total_files}文件, {total_size/1024/1024:.1f}MB, 约{total_duration/3600:.1f}小时录音")

    print("\n" + "=" * 80)
    print("分析完成")
    print("=" * 80)

if __name__ == '__main__':
    main()
