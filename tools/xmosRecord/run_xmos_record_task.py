#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import serial
from serial.tools import list_ports


SAMPLE_RATE = 48000
CHANNELS = 8
BIT_DEPTH = 16
BYTES_PER_SAMPLE = 2
FULL_SCALE = float(2 ** (BIT_DEPTH - 1))
EXPECTED_DURATION_SECONDS = 60
DEFAULT_COMMAND = "tinyplay /data/sao.wav"


@dataclass
class SerialResult:
    ok: bool
    health_ok: bool
    play_ok: bool
    log: str
    error: str | None = None


def dbfs(value: float) -> float | None:
    if value <= 0:
        return None
    return 20.0 * math.log10(value / FULL_SCALE)


def read_serial_for(ser: serial.Serial, seconds: float, stop_text: str | None = None) -> str:
    deadline = time.monotonic() + seconds
    chunks: list[bytes] = []
    stop_seen_at: float | None = None
    while time.monotonic() < deadline:
        waiting = ser.in_waiting
        if waiting:
            chunks.append(ser.read(waiting))
        else:
            time.sleep(0.05)
        if stop_text and chunks:
            text = b"".join(chunks).decode("utf-8", errors="replace")
            if stop_text in text:
                if stop_seen_at is None:
                    stop_seen_at = time.monotonic()
                elif time.monotonic() - stop_seen_at >= 0.2:
                    break
    if chunks:
        return b"".join(chunks).decode("utf-8", errors="replace")
    return ""


def verify_serial_and_send(
    port_name: str,
    baudrate: int,
    command: str,
    tag: str,
    log_path: Path,
) -> SerialResult:
    append_text(log_path, f"\n===== {tag} serial =====\n")
    available = {port.device.upper() for port in list_ports.comports()}
    if port_name.upper() not in available:
        message = f"{port_name} not found; available={sorted(available)}"
        append_text(log_path, message + "\n")
        return SerialResult(False, False, False, message, message)

    marker = f"SERIAL_CHECK_{tag}"
    health_log = ""
    play_log = ""
    try:
        with serial.Serial(
            port=port_name,
            baudrate=baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.1,
            write_timeout=1.0,
        ) as ser:
            ser.dtr = True
            ser.rts = True
            time.sleep(0.2)
            ser.reset_input_buffer()
            ser.write(f"echo {marker}\r\n".encode("utf-8"))
            ser.flush()
            health_log = read_serial_for(ser, 3.0, marker)
            health_ok = marker in health_log

            ser.write(f"{command}\r\n".encode("utf-8"))
            ser.flush()
            play_log = read_serial_for(ser, 6.0, "Playing sample:")
            play_ok = "Playing sample:" in play_log
    except Exception as exc:  # Serial errors are test failures, not script crashes.
        text = f"ERROR: {exc}\n--- health log ---\n{health_log}\n--- play log ---\n{play_log}\n"
        append_text(log_path, text)
        return SerialResult(False, False, False, text, str(exc))

    text = (
        f"--- serial health check ---\n{health_log}"
        f"\n--- command ---\n{command}\n"
        f"--- command output ---\n{play_log}\n"
    )
    append_text(log_path, text)
    return SerialResult(health_ok and play_ok, health_ok, play_ok, text)


def compute_metrics(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    usable_bytes = size - (size % (CHANNELS * BYTES_PER_SAMPLE))
    raw = np.memmap(path, dtype="<i2", mode="r", shape=(usable_bytes // BYTES_PER_SAMPLE,))
    frames = raw.size // CHANNELS
    data = raw[: frames * CHANNELS].reshape(frames, CHANNELS).astype(np.float64)

    mins = data.min(axis=0)
    maxs = data.max(axis=0)
    means = data.mean(axis=0)
    rms = np.sqrt(np.mean(data * data, axis=0))
    ac_rms = np.sqrt(np.mean((data - means) * (data - means), axis=0))
    peaks = np.maximum(np.abs(mins), np.abs(maxs))
    clips = np.sum((data >= 32760) | (data <= -32760), axis=0)

    active = active_window(data[:, 2:8], threshold_dbfs=-40.0)
    return {
        "path": str(path),
        "size_bytes": int(size),
        "frames": int(frames),
        "duration_s": frames / SAMPLE_RATE,
        "channel_stats": [
            {
                "channel": index + 1,
                "min": int(mins[index]),
                "max": int(maxs[index]),
                "mean_dc": float(means[index]),
                "rms": float(rms[index]),
                "rms_dbfs": dbfs(float(rms[index])),
                "ac_rms": float(ac_rms[index]),
                "ac_rms_dbfs": dbfs(float(ac_rms[index])),
                "peak_abs": int(peaks[index]),
                "peak_dbfs": dbfs(float(peaks[index])),
                "clip_samples": int(clips[index]),
            }
            for index in range(CHANNELS)
        ],
        "active_ch3_8_minus40dbfs_100ms": active,
    }


def active_window(data: np.ndarray, threshold_dbfs: float) -> dict[str, Any]:
    win = SAMPLE_RATE // 10
    count = data.shape[0] // win
    active_indexes: list[int] = []
    for index in range(count):
        block = data[index * win : (index + 1) * win, :]
        block = block - block.mean(axis=0, keepdims=True)
        rms = math.sqrt(float(np.mean(block * block)))
        value = dbfs(rms)
        if value is not None and value > threshold_dbfs:
            active_indexes.append(index)
    if not active_indexes:
        return {"duration_s": 0.0, "first_s": None, "last_s": None, "count_windows": 0}
    return {
        "duration_s": round(len(active_indexes) * 0.1, 3),
        "first_s": round(active_indexes[0] * 0.1, 3),
        "last_s": round((active_indexes[-1] + 1) * 0.1, 3),
        "count_windows": len(active_indexes),
    }


def ratio_ok(value: float, template: float, low: float, high: float) -> bool:
    if template == 0:
        return abs(value) < 1.0
    ratio = value / template
    return low <= ratio <= high


def compare_with_template(metrics: dict[str, Any], template: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    expected_bytes = SAMPLE_RATE * CHANNELS * BYTES_PER_SAMPLE * EXPECTED_DURATION_SECONDS
    if metrics["size_bytes"] != expected_bytes:
        reasons.append(f"size {metrics['size_bytes']} != expected {expected_bytes}")
    if abs(metrics["duration_s"] - EXPECTED_DURATION_SECONDS) > 0.01:
        reasons.append(f"duration {metrics['duration_s']:.3f}s != 60s")

    stats = metrics["channel_stats"]
    tmpl = template["channel_stats"]
    if stats[0]["clip_samples"] != 0:
        reasons.append("CH1 has clipped samples")
    if not ratio_ok(stats[0]["mean_dc"], tmpl[0]["mean_dc"], 0.9, 1.1):
        reasons.append(f"CH1 reference mean mismatch: {stats[0]['mean_dc']:.1f}")
    if not ratio_ok(stats[0]["rms"], tmpl[0]["rms"], 0.9, 1.1):
        reasons.append(f"CH1 reference rms mismatch: {stats[0]['rms']:.1f}")

    # CH2 is a normal microphone/recording channel and should stay low/noisy,
    # not silent, saturated, or as strong as the loopback channels.
    ch2 = stats[1]
    if ch2["clip_samples"] != 0:
        reasons.append("CH2 has clipped samples")
    if not (20.0 <= ch2["rms"] <= 2000.0):
        reasons.append(f"CH2 rms out of expected range: {ch2['rms']:.1f}")
    if ch2["peak_abs"] > 15000:
        reasons.append(f"CH2 peak too high: {ch2['peak_abs']}")

    for idx in range(2, 8):
        ch = stats[idx]
        base = tmpl[idx]
        label = f"CH{idx + 1}"
        if ch["clip_samples"] != 0:
            reasons.append(f"{label} has clipped samples")
        if idx in (2, 3):
            if not ratio_ok(ch["rms"], base["rms"], 0.45, 1.6):
                reasons.append(f"{label} rms mismatch: {ch['rms']:.1f} vs template {base['rms']:.1f}")
            if ch["peak_abs"] < 15000 or ch["peak_abs"] > 30000:
                reasons.append(f"{label} peak out of expected range: {ch['peak_abs']}")
        else:
            if not ratio_ok(ch["rms"], base["rms"], 0.70, 1.30):
                reasons.append(f"{label} rms mismatch: {ch['rms']:.1f} vs template {base['rms']:.1f}")
            if ch["peak_abs"] < 20000 or ch["peak_abs"] > 30000:
                reasons.append(f"{label} peak out of expected range: {ch['peak_abs']}")

    active = metrics["active_ch3_8_minus40dbfs_100ms"]
    tmpl_active = template["active_ch3_8_minus40dbfs_100ms"]
    if active["first_s"] is None:
        reasons.append("CH3-CH8 have no active loopback window")
    else:
        # The serial health check can move playback later than the template;
        # validate the active duration and plausible timing instead of absolute
        # start/end equality.
        if not (0.5 <= active["first_s"] <= 8.0):
            reasons.append(f"loopback start out of expected range: {active['first_s']}s")
        if not (25.0 <= active["last_s"] <= 40.0):
            reasons.append(f"loopback end out of expected range: {active['last_s']}s")
        if abs(active["duration_s"] - tmpl_active["duration_s"]) > 1.0:
            reasons.append(f"loopback duration mismatch: {active['duration_s']}s")
    return reasons


def analyze_recording(pcm_path: Path, template_metrics: dict[str, Any]) -> dict[str, Any]:
    try:
        metrics = compute_metrics(pcm_path)
        reasons = compare_with_template(metrics, template_metrics)
        result = {"ok": not reasons, "reasons": reasons, "metrics": metrics}
    except Exception as exc:
        result = {"ok": False, "reasons": [f"analysis failed: {exc}"], "metrics": None}
    return result


def start_recording(record_script: Path, output_pcm: Path, tool_log: Path, duration: int, tag: str) -> subprocess.Popen:
    append_text(tool_log, f"\n===== {tag} recorder =====\n")
    stdout = tool_log.open("a", encoding="utf-8", errors="replace")
    try:
        return subprocess.Popen(
            [
                sys.executable,
                "-X",
                "utf8",
                str(record_script),
                "--duration",
                str(duration),
                "-o",
                str(output_pcm),
            ],
            cwd=str(record_script.parents[2]),
            stdout=stdout,
            stderr=subprocess.STDOUT,
        )
    finally:
        # Popen inherited the descriptors; close parent handles promptly.
        stdout.close()


def append_text(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8", errors="replace") as file_obj:
        file_obj.write(text)


def compact_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        "size_bytes": metrics["size_bytes"],
        "duration_s": round(metrics["duration_s"], 3),
        "active_ch3_8": metrics["active_ch3_8_minus40dbfs_100ms"],
        "channels": [
            {
                "ch": item["channel"],
                "rms": round(item["rms"], 1),
                "peak_abs": item["peak_abs"],
                "mean_dc": round(item["mean_dc"], 1),
                "clip_samples": item["clip_samples"],
            }
            for item in metrics["channel_stats"]
        ],
    }


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run repeated XMOS ASIO recordings with serial playback and template checks.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--template", default=None, help="Template PCM path. Defaults to record/20260424_153045.pcm under root.")
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--duration", type=int, default=60)
    parser.add_argument("--port", default="COM10")
    parser.add_argument("--baudrate", type=int, default=115200)
    parser.add_argument("--command", default=DEFAULT_COMMAND)
    parser.add_argument("--task-name", default=None)
    args = parser.parse_args()

    root = Path(args.root).resolve()
    record_script = root / "tools" / "xmosRecord" / "record_asio_pcm.py"
    if not record_script.exists():
        raise SystemExit(f"record script missing: {record_script}")

    template_path = Path(args.template) if args.template else root / "record" / "20260424_153045.pcm"
    if not template_path.exists():
        raise SystemExit(f"template missing: {template_path}")
    template_metrics = compute_metrics(template_path)

    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_sao_10"
    task_dir = root / "record" / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    tool_log = task_dir / "tool.log"
    serial_log = task_dir / "serial.log"
    tool_log.write_text(
        "XMOS recording task\n"
        f"task={task_name}\n"
        f"template={template_path}\n"
        f"count={args.count}\n"
        f"duration={args.duration}\n"
        f"command={args.command}\n"
        f"template_compact={json.dumps(compact_metrics(template_metrics), ensure_ascii=False)}\n",
        encoding="utf-8",
    )
    serial_log.write_text(
        "XMOS serial task log\n"
        f"task={task_name}\n"
        f"port={args.port}\n"
        f"baudrate={args.baudrate}\n"
        f"command={args.command}\n",
        encoding="utf-8",
    )

    summaries: list[dict[str, Any]] = []
    analysis_futures: list[tuple[int, Path, dict[str, Any], concurrent.futures.Future]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        for index in range(1, args.count + 1):
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            stem = f"{index:02d}_{timestamp}"
            pcm_path = task_dir / f"{stem}.pcm"

            proc = start_recording(record_script, pcm_path, tool_log, args.duration, stem)
            time.sleep(1.5)
            serial_result = verify_serial_and_send(args.port, args.baudrate, args.command, stem, serial_log)

            timed_out = False
            try:
                exit_code = proc.wait(timeout=args.duration + 30)
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                exit_code = proc.wait(timeout=10)

            meta = {
                "index": index,
                "timestamp": timestamp,
                "pcm": str(pcm_path),
                "duration": args.duration,
                "serial_port": args.port,
                "baudrate": args.baudrate,
                "command": args.command,
                "serial_ok": serial_result.ok,
                "serial_health_ok": serial_result.health_ok,
                "serial_play_ok": serial_result.play_ok,
                "serial_error": serial_result.error,
                "recorder_exit_code": exit_code,
                "recorder_timed_out": timed_out,
                "serial_log": str(serial_log),
                "tool_log": str(tool_log),
            }

            future = executor.submit(analyze_recording, pcm_path, template_metrics)
            analysis_futures.append((index, pcm_path, meta, future))
            append_text(
                tool_log,
                f"meta={json.dumps(meta, ensure_ascii=False)}\n",
            )
            print(f"[{index}/{args.count}] recorded {pcm_path.name}; serial_ok={serial_result.ok}; exit={exit_code}", flush=True)

        for index, pcm_path, meta, future in analysis_futures:
            result = future.result()
            reasons = list(result.get("reasons", []))
            if not meta["serial_ok"]:
                reasons.append("serial check/play failed")
            if meta["recorder_exit_code"] != 0:
                reasons.append(f"recorder exit code {meta['recorder_exit_code']}")
            if meta["recorder_timed_out"]:
                reasons.append("recorder timed out")
            ok = not reasons
            metrics = result.get("metrics")
            append_text(
                tool_log,
                "\n"
                f"===== {pcm_path.stem} analysis =====\n"
                f"ok={ok}\n"
                f"reasons={json.dumps(reasons, ensure_ascii=False)}\n"
                f"compact_metrics={json.dumps(compact_metrics(metrics), ensure_ascii=False) if metrics else 'null'}\n",
            )
            summaries.append(
                {
                    "index": index,
                    "pcm": str(pcm_path),
                    "ok": ok,
                    "reasons": reasons,
                    "serial_ok": meta["serial_ok"],
                    "recorder_exit_code": meta["recorder_exit_code"],
                    "metrics": compact_metrics(metrics) if metrics else None,
                }
            )

    write_json(task_dir / "summary.json", summaries)
    errors = [item for item in summaries if not item["ok"]]
    err_path = task_dir / "errRecord.txt"
    if errors:
        lines = []
        for item in errors:
            lines.append(f"{item['pcm']}\t" + "; ".join(item["reasons"]))
        err_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    elif err_path.exists():
        err_path.unlink()

    print(json.dumps({"task_dir": str(task_dir), "count": len(summaries), "errors": len(errors)}, ensure_ascii=False))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
