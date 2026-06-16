#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import serial
from serial.tools import list_ports


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def append_log(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8", errors="replace") as file_obj:
        file_obj.write(text)
        file_obj.flush()


def read_for(ser: serial.Serial, seconds: float) -> str:
    deadline = time.monotonic() + seconds
    chunks: list[bytes] = []
    while time.monotonic() < deadline:
        waiting = ser.in_waiting
        if waiting:
            chunks.append(ser.read(waiting))
        time.sleep(0.05)
    return b"".join(chunks).decode("utf-8", errors="replace")


def write_line(ser: serial.Serial, log_path: Path, line: str, read_seconds: float = 1.0) -> str:
    append_log(log_path, f"\n[{now_text()}][HOST] >>> {line}\n")
    ser.write((line + "\r\n").encode("utf-8"))
    ser.flush()
    text = read_for(ser, read_seconds)
    if text:
        append_log(log_path, text)
    return text


def send_ctrl_c(ser: serial.Serial, log_path: Path, read_seconds: float = 3.0) -> str:
    append_log(log_path, f"\n[{now_text()}][HOST] >>> Ctrl+C\n")
    ser.write(b"\x03")
    ser.flush()
    text = read_for(ser, read_seconds)
    if text:
        append_log(log_path, text)
    return text


def wait_for_marker(ser: serial.Serial, log_path: Path, marker: str, timeout: float) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout
    chunks: list[str] = []
    while time.monotonic() < deadline:
        text = read_for(ser, 0.2)
        if text:
            chunks.append(text)
            append_log(log_path, text)
            if marker in "".join(chunks):
                return True, "".join(chunks)
    return False, "".join(chunks)


def parse_size(check_text: str, pcm_path: str) -> int | None:
    best: int | None = None
    for line in check_text.replace("\r", "\n").splitlines():
        if pcm_path not in line:
            continue
        match = re.match(r"\s*(\d+)\s+" + re.escape(pcm_path), line)
        if match:
            best = max(best or 0, int(match.group(1)))
            continue
        ls_match = re.search(r"\s(\d+)\s+\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}\s+" + re.escape(pcm_path), line)
        if ls_match:
            best = max(best or 0, int(ls_match.group(1)))
    return best


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def root_wrap(command: str) -> str:
    return "su 0 sh -c " + shell_quote(command)


def run_tinycap_sequence(
    ser: serial.Serial,
    host_log: Path,
    tool_log: Path,
    remote_pcm: str,
    remote_dir: str,
    play_command: str,
    tinycap_extra: str,
    duration: float,
    use_root: bool,
) -> dict[str, Any]:
    prefix = "root" if use_root else "shell"
    write_line(ser, host_log, root_wrap(f"mkdir -p {remote_dir}") if use_root else f"mkdir -p {remote_dir}", read_seconds=0.5)

    play_cmd = root_wrap(play_command) if use_root else play_command
    play_text = write_line(ser, host_log, play_cmd, read_seconds=0.8)

    tinycap_cmd = f"tinycap {remote_pcm} {tinycap_extra}"
    start_cmd = root_wrap(tinycap_cmd) if use_root else tinycap_cmd
    append_log(tool_log, f"[{now_text()}] start tinycap ({prefix}): {start_cmd}\n")
    start_text = write_line(ser, host_log, start_cmd, read_seconds=1.0)

    time.sleep(duration)
    append_log(tool_log, f"[{now_text()}] send Ctrl+C to stop tinycap ({prefix})\n")
    stop_text = send_ctrl_c(ser, host_log, read_seconds=4.0)
    return {
        "mode": prefix,
        "play_command": play_cmd,
        "tinycap_command": start_cmd,
        "play_detail_tail": play_text[-800:],
        "start_detail_tail": start_text[-800:],
        "stop_detail_tail": stop_text[-1200:],
        "captured_frames_seen": "Captured" in stop_text,
        "permission_issue_seen": any(token in (play_text + start_text + stop_text) for token in ("Permission denied", "Unable to open file")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Send tinyplay background command, record with tinycap, stop after delay, and check device file.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--host-port", default="COM48")
    parser.add_argument("--host-baud", type=int, default=115200)
    parser.add_argument("--duration", type=float, default=40.0)
    parser.add_argument("--remote-dir", default="/data/record")
    parser.add_argument("--play-command", default="tinyplay /data/sao.wav &")
    parser.add_argument("--tinycap-extra", default="-d 0 -c 8 -r 48000 -b 16 -p 512")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    task_name = args.task_name or f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_host_tinyplay_tinycap_once"
    task_dir = root / "record" / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    tool_log = task_dir / "tool.log"
    host_log = task_dir / f"{args.host_port}_上位机播音串口.log"
    summary_path = task_dir / "summary.json"

    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    remote_pcm = f"{args.remote_dir.rstrip('/')}/{timestamp}.pcm"
    expected_bytes = int(48000 * 8 * 2 * args.duration)
    errors: list[str] = []
    summary: dict[str, Any] = {
        "task_dir": str(task_dir),
        "host_port": f"{args.host_port}@{args.host_baud}",
        "remote_pcm": remote_pcm,
        "duration_s": args.duration,
        "expected_bytes_approx": expected_bytes,
        "logs": {"tool_log": str(tool_log), "host_log": str(host_log)},
    }
    tool_log.write_text(
        "bootship host tinyplay + tinycap once\n"
        f"started={now_text()}\n"
        f"remote_pcm={remote_pcm}\n"
        f"duration={args.duration}\n",
        encoding="utf-8",
    )
    host_log.write_text(f"Host serial log\nport={args.host_port}@{args.host_baud}\nstarted={now_text()}\n", encoding="utf-8")

    ports = {port.device.upper() for port in list_ports.comports()}
    if args.host_port.upper() not in ports:
        errors.append(f"missing host port {args.host_port}; available={sorted(ports)}")
        summary["ok"] = False
        summary["errors"] = errors
        write_json(summary_path, summary)
        print(json.dumps(summary, ensure_ascii=False))
        return 1

    try:
        with serial.Serial(args.host_port, args.host_baud, timeout=0.1, write_timeout=1.0) as ser:
            ser.dtr = True
            ser.rts = True
            time.sleep(0.3)
            ser.reset_input_buffer()

            marker = f"HOST_READY_{timestamp}"
            write_line(ser, host_log, f"echo {marker}", read_seconds=0.5)
            ready, ready_text = wait_for_marker(ser, host_log, marker, timeout=3.0)
            summary["host_ready"] = {"ok": ready, "detail_tail": ready_text[-500:]}

            sequence = run_tinycap_sequence(
                ser=ser,
                host_log=host_log,
                tool_log=tool_log,
                remote_pcm=remote_pcm,
                remote_dir=args.remote_dir,
                play_command=args.play_command,
                tinycap_extra=args.tinycap_extra,
                duration=args.duration,
                use_root=False,
            )
            summary["sequence"] = sequence

            check_marker = f"RECORD_CHECK_{timestamp}"
            check_cmd = f"ls -l {remote_pcm}; wc -c {remote_pcm}; echo {check_marker}"
            append_log(tool_log, f"[{now_text()}] check remote pcm: {check_cmd}\n")
            check_text = write_line(ser, host_log, check_cmd, read_seconds=2.0)
            marker_ok = check_marker in check_text
            if not marker_ok:
                marker_ok, extra_text = wait_for_marker(ser, host_log, check_marker, timeout=5.0)
                check_text += extra_text
            size_bytes = parse_size(check_text, remote_pcm)
            summary["remote_check"] = {
                "marker_ok": marker_ok,
                "size_bytes": size_bytes,
                "expected_bytes_approx": expected_bytes,
                "detail_tail": check_text[-1500:],
            }
            if not marker_ok:
                errors.append("remote file check marker not returned")
            if size_bytes is None:
                errors.append(f"could not parse remote file size for {remote_pcm}")
            elif size_bytes <= 0:
                errors.append(f"remote file size invalid: {size_bytes}")

            if errors or sequence["permission_issue_seen"]:
                retry_pcm = f"{args.remote_dir.rstrip('/')}/{timestamp}_su.pcm"
                append_log(tool_log, f"[{now_text()}] retry with su 0 due to errors/permission hints; remote_pcm={retry_pcm}\n")
                retry = run_tinycap_sequence(
                    ser=ser,
                    host_log=host_log,
                    tool_log=tool_log,
                    remote_pcm=retry_pcm,
                    remote_dir=args.remote_dir,
                    play_command=args.play_command,
                    tinycap_extra=args.tinycap_extra,
                    duration=args.duration,
                    use_root=True,
                )
                retry_marker = f"RECORD_CHECK_SU_{timestamp}"
                retry_check_cmd = f"ls -l {retry_pcm}; wc -c {retry_pcm}; echo {retry_marker}"
                retry_check_text = write_line(ser, host_log, retry_check_cmd, read_seconds=2.0)
                retry_marker_ok = retry_marker in retry_check_text
                if not retry_marker_ok:
                    retry_marker_ok, retry_extra = wait_for_marker(ser, host_log, retry_marker, timeout=5.0)
                    retry_check_text += retry_extra
                retry_size = parse_size(retry_check_text, retry_pcm)
                summary["root_retry"] = {
                    **retry,
                    "remote_pcm": retry_pcm,
                    "remote_check": {
                        "marker_ok": retry_marker_ok,
                        "size_bytes": retry_size,
                        "expected_bytes_approx": expected_bytes,
                        "detail_tail": retry_check_text[-1500:],
                    },
                }
                if retry_marker_ok and retry_size and retry_size > 0:
                    remote_pcm = retry_pcm
                    summary["remote_pcm"] = remote_pcm
                    summary["remote_check"] = summary["root_retry"]["remote_check"]
                    errors = []
    except Exception as exc:
        errors.append(str(exc))
        append_log(tool_log, f"[{now_text()}] ERROR {exc}\n")

    summary["ok"] = not errors
    summary["errors"] = errors
    write_json(summary_path, summary)
    if errors:
        (task_dir / "errRecord.txt").write_text(remote_pcm + "\t" + "; ".join(errors) + "\n", encoding="utf-8")
    print(json.dumps({"task_dir": str(task_dir), "ok": summary["ok"], "remote_pcm": remote_pcm, "errors": errors}, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
